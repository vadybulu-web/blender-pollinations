"""Прогон shell-шагов workflow на локальной машине (GitHub Actions здесь недоступен).

Берёт `run:` блоки из .github/workflows/blender-ai-render.yml и выполняет их через bash с теми же
переменными окружения, что дал бы GitHub. Проверяет: валидацию входов (в т.ч. отказ на плохих данных),
сборку видео FFmpeg и пуш результатов в (локальный bare) «приватный» репозиторий сцен.
Запуск:  python tests/simulate_workflow.py   (нужен ffmpeg, git; вход — готовый output/ из render.py)
"""

import os
import shutil
import subprocess
import sys
import tempfile

import yaml
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
wf = yaml.safe_load(open(os.path.join(ROOT, ".github/workflows/blender-ai-render.yml"), encoding="utf-8"))
STEPS = {s["name"]: s for s in wf["jobs"]["render"]["steps"]}


def run_step(name, env, cwd, expect_ok=True):
    script = STEPS[name]["run"]
    genv = os.path.join(cwd, ".github_env")
    full = dict(os.environ, GITHUB_ENV=genv, GITHUB_RUN_ID="777", GITHUB_STEP_SUMMARY=os.path.join(cwd, "summary.md"),
                GITHUB_SERVER_URL="https://github.com", GITHUB_REPOSITORY="me/blender-pollinations", **env)
    r = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=cwd, env=full, capture_output=True, text=True)
    ok = r.returncode == 0
    print(f"[{'ok' if ok else 'fail'}] {name} (expected {'ok' if expect_ok else 'fail'})")
    if ok != expect_ok:
        print(r.stdout, r.stderr)
        sys.exit(1)
    return r


good = dict(REQUEST_ID_IN="r-1", SCENES_REPO="", SCENES_REF="main", SCENE_FILE="demo", FRAME_START="1", FRAME_END="3",
            STYLIZE="true", PUSH_RESULTS="false", HAS_SCENES_TOKEN="false", HAS_POLL_KEY="true")
tmp = tempfile.mkdtemp()
try:
    run_step("Validate inputs", good, tmp)
    assert "REQUEST_ID=r-1" in open(os.path.join(tmp, ".github_env")).read()
    run_step("Validate inputs", dict(good, REQUEST_ID_IN=""), tmp)
    assert "REQUEST_ID=777" in open(os.path.join(tmp, ".github_env")).read()
    for bad in (dict(REQUEST_ID_IN="a b;rm -rf /"), dict(SCENE_FILE="../x.blend"), dict(SCENE_FILE="/etc/x.blend"),
                dict(SCENE_FILE="a.txt"), dict(SCENES_REPO="notarepo"), dict(SCENES_REPO="o/r", HAS_SCENES_TOKEN="false"),
                dict(PUSH_RESULTS="true"), dict(FRAME_END="0"), dict(FRAME_START="x"), dict(HAS_POLL_KEY="false")):
        run_step("Validate inputs", dict(good, **bad), tmp, expect_ok=False)
    run_step("Validate inputs", dict(good, HAS_POLL_KEY="false", STYLIZE="false"), tmp)
    run_step("Validate inputs", dict(good, SCENES_REPO="o/r", HAS_SCENES_TOKEN="true", PUSH_RESULTS="true"), tmp)

    # --- FFmpeg + push в локальный bare-репозиторий ---
    work = os.path.join(tmp, "job")
    os.makedirs(os.path.join(work, "output", "stylized"))
    for i, n in enumerate((5, 6, 7)):  # frame_start = 5: проверяем -start_number
        Image.new("RGB", (101, 75), (i * 60, 20, 90)).save(os.path.join(work, "output", "stylized", f"frame_{n:04d}.png"))
    import json
    json.dump({"fps": 12}, open(os.path.join(work, "output", "metadata.json"), "w"))
    run_step("Assemble video (FFmpeg)", dict(FRAME_START="5", FPS_IN="0", STYLIZE="true"), work)
    probe = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height,nb_read_frames", "-of", "csv=p=0", os.path.join(work, "output/video.mp4")],
                           capture_output=True, text=True).stdout.strip()
    print("video:", probe)
    assert probe == "100,74,3", probe  # нечётный размер 101x75 приведён к чётному

    bare = os.path.join(tmp, "scenes.git")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True)
    seed = os.path.join(tmp, "seed")
    subprocess.run(["git", "clone", "-q", bare, seed], check=True, capture_output=True)
    open(os.path.join(seed, "README"), "w").write("scenes")
    for c in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], ["push", "-q", "origin", "HEAD:main"]):
        subprocess.run(["git", "-C", seed] + c, check=True, capture_output=True)
    subprocess.run(["git", "clone", "-q", bare, os.path.join(work, "scenes")], check=True, capture_output=True)
    # конкурентный коммит другим «раннером» — шаг push обязан сделать rebase и всё равно запушить
    open(os.path.join(seed, "other.txt"), "w").write("x")
    for c in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "other"], ["push", "-q", "origin", "HEAD:main"]):
        subprocess.run(["git", "-C", seed] + c, check=True, capture_output=True)
    with open(os.path.join(work, ".github_env"), "w") as f:
        f.write("REQUEST_ID=req-9\n")
    run_step("Push results to PRIVATE scenes repository",
             dict(REQUEST_ID="req-9", SCENES_REF="main", STYLIZE="true"), work)
    check = os.path.join(tmp, "check")
    subprocess.run(["git", "clone", "-q", bare, check], check=True, capture_output=True)
    files = sorted(os.listdir(os.path.join(check, "results", "req-9")))
    print("pushed:", files, sorted(os.listdir(os.path.join(check, "results/req-9/stylized"))))
    assert files == ["metadata.json", "stylized", "video.mp4"]
    assert os.path.exists(os.path.join(check, "other.txt"))
    run_step("Job summary", dict(REQUEST_ID="req-9", SCENES_REPO="me/blender-scenes", SCENES_REF="main",
                                 PUSH_RESULTS="true", UPLOAD="true"), work)
    summary = open(os.path.join(work, "summary.md")).read()
    assert "me/blender-scenes/tree/main/results/req-9" in summary
    print("SIMULATION (shell steps) PASSED")

    if os.environ.get("BLENDER"):  # --- полный прогон: Prepare scene -> Start proxy -> Render -> Assemble ---
        import time
        job = os.path.join(tmp, "full")
        shutil.copytree(ROOT, job, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "cache", "output", "work"))
        bdir = os.path.dirname(os.environ["BLENDER"])
        os.environ["PATH"] = bdir + os.pathsep + os.environ["PATH"]
        os.environ.setdefault("BLENDER_BIN_DIR", bdir)
        fake = subprocess.Popen([sys.executable, "tests/fake_pollinations.py", "19099"], cwd=job,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        extra = dict(POLLINATIONS_API_BASE="http://127.0.0.1:19099", POLLINATIONS_MEDIA_BASE="http://127.0.0.1:19099",
                     POLLINATIONS_MIN_INTERVAL="0", POLLINATIONS_API_KEY="test-key")
        try:
            run_step("Prepare scene", dict(SCENE_FILE="demo", SCENES_REPO="", FRAME_END="3"), job)
            env_file = open(os.path.join(job, ".github_env")).read()
            assert "SCENE_PATH=work/demo.blend" in env_file
            run_step("Start Pollinations proxy", dict(PROXY_HOST="127.0.0.1", PROXY_PORT="7860", USE_GUNICORN="true",
                                                      WORKERS="1", CACHE_TTL_HOURS="24", CACHE_MAX_SIZE_MB="2048", **extra), job)
            run_step("Render scene (Blender) and stylize frames",
                     dict(PROFILE="animation", PRODUCT="oil_painting", PROMPT='a "quoted" prompt; $(echo injected)',
                          NEGATIVE="", FRAME_START="1", FRAME_END="3", SEED="5", MODEL="", STYLIZE="true",
                          SCENE_PATH="work/demo.blend"), job)
            run_step("Assemble video (FFmpeg)", dict(FRAME_START="1", FPS_IN="0", STYLIZE="true"), job)
            meta = json.load(open(os.path.join(job, "output/metadata.json")))
            assert 'a "quoted" prompt; $(echo injected)' in meta["prompt"], meta["prompt"]  # без инъекции в shell
            assert os.path.getsize(os.path.join(job, "output/video.mp4")) > 1000
            print("FULL SIMULATION PASSED (prepare -> proxy -> blender -> ffmpeg), prompt:", meta["prompt"])
        finally:
            subprocess.run(["pkill", "-f", "pollinations_proxy.server"])
            fake.terminate()
finally:
    shutil.rmtree(tmp, ignore_errors=True)
