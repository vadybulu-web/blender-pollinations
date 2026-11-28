"""Прогон shell-шагов .github/workflows/long-scene.yml локально (GitHub Actions здесь недоступен).

`run:` блоки берутся из YAML и выполняются через bash с теми же env, что дал бы GitHub. «Приватный» репозиторий сцен —
локальный bare-репозиторий; Pollinations — фейковый сервер; ffmpeg/ffprobe — настоящие.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF = yaml.safe_load(open(os.path.join(ROOT, ".github/workflows/long-scene.yml"), encoding="utf-8"))
STEPS = {s["name"]: s for s in WF["jobs"]["long-scene"]["steps"]}


def git(*args: str, cwd: Optional[str] = None) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class Sim:
    def __init__(self, tmp: str, fake_base: str, key: str = "test-key-123456"):
        self.tmp = tmp
        self.fake_base = fake_base
        self.key = key
        self.bare = os.path.join(tmp, "scenes.git")
        git("init", "-q", "--bare", "-b", "main", self.bare)
        self.seed = os.path.join(tmp, "seed")
        git("clone", "-q", self.bare, self.seed)

    def seed_file(self, rel: str, data: bytes) -> None:
        path = os.path.join(self.seed, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)

    def seed_pull(self) -> None:
        git("pull", "-q", "--rebase", "origin", "main", cwd=self.seed)

    def seed_commit(self, msg: str = "seed") -> None:
        git("add", "-A", cwd=self.seed)
        git("commit", "-qm", msg, cwd=self.seed)
        git("push", "-q", "origin", "HEAD:main", cwd=self.seed)

    def new_job(self) -> str:
        """Свежий «раннер»: каталог с клоном приватного репозитория в scenes/ (как actions/checkout)."""
        job = tempfile.mkdtemp(dir=self.tmp)
        git("clone", "-q", self.bare, os.path.join(job, "scenes"))
        open(os.path.join(job, ".github_env"), "w").close()
        return job

    def step(self, name: str, env: Dict[str, str], cwd: str, expect_ok: bool = True) -> subprocess.CompletedProcess:
        script = STEPS[name]["run"]
        genv = os.path.join(cwd, ".github_env")
        path = os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")
        full = dict(os.environ, PATH=path, PYTHONPATH=ROOT, GITHUB_ENV=genv, GITHUB_RUN_ID="777",
                    GITHUB_STEP_SUMMARY=os.path.join(cwd, "summary.md"), GITHUB_SERVER_URL="https://github.com",
                    GITHUB_REPOSITORY="me/blender-pollinations", POLLINATIONS_API_BASE=self.fake_base,
                    POLLINATIONS_MEDIA_BASE=self.fake_base, POLL_INTERVAL="0", **env)
        full.pop("POLLINATIONS_API_KEY", None) if "POLLINATIONS_API_KEY" not in env else None
        r = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=cwd, env=full, capture_output=True, text=True)
        ok = r.returncode == 0
        print(f"[{'ok' if ok else 'rc=%d' % r.returncode}] {name} (ожидалось {'ok' if expect_ok else 'сбой'})")
        if ok != expect_ok:
            print(r.stdout[-3000:], r.stderr[-3000:])
            raise AssertionError(f"шаг {name!r}: неожиданный результат")
        return r

    def dispatch(self, job: str, stage: str, request_id: str = "scene-1", shots_path: str = "", approve: bool = False,
                 extra: Optional[Dict[str, str]] = None, expect_run_ok: bool = True, push: bool = True,
                 generate: bool = True, has_key: bool = True, expect_validate_ok: bool = True):
        """Validate -> (checkout уже сделан new_job) -> Run stage -> Commit; возвращает результат шага Run stage."""
        base = dict(REQUEST_ID_IN=request_id, SCENES_REPO="me/blender-scenes", SCENES_REF="main", SHOTS_PATH=shots_path,
                    STAGE=stage, REDO_SHOTS="", MAX_PARALLEL_IN="4", AUDIO_PATH="", HAS_SCENES_TOKEN="true",
                    HAS_POLL_KEY="true" if has_key else "false", GENERATE="true" if generate else "false")
        base.update(extra or {})
        self.step("Validate inputs", base, job, expect_ok=expect_validate_ok)
        if not expect_validate_ok:
            return None
        genv = dict(l.split("=", 1) for l in open(os.path.join(job, ".github_env")).read().split("\n") if "=" in l)
        run_env = dict(genv, STAGE=stage, APPROVE="true" if approve else "false", REDO_SHOTS=base["REDO_SHOTS"],
                       SHOTS_PATH=shots_path, AUDIO_PATH=base["AUDIO_PATH"], ALLOW_FALLBACK=base.get("ALLOW_FALLBACK", "false"))
        if stage != "plan" and generate and has_key:   # как выражение в YAML: inputs.generate && secrets.KEY || ''
            run_env["POLLINATIONS_API_KEY"] = self.key
        res = self.step("Run stage", run_env, job, expect_ok=expect_run_ok)
        if push:
            self.step("Commit results to PRIVATE repo", dict(genv, SCENES_REF="main"), job)
        return res

    def clone_results(self) -> str:
        dst = tempfile.mkdtemp(dir=self.tmp)
        git("clone", "-q", self.bare, dst)
        return dst
