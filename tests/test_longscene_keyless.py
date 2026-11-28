"""Сборка в Actions БЕЗ ключа Pollinations: кадры и клипы, сгенерированные Coze-нодой, берутся по URL из manifest."""

import json
import os
import subprocess
import sys

import pytest

from fake_github import FakeGitHubContents, GH_TOKEN
from longscene import media, stages
from longscene.manifest import Manifest
from longscene_fake import API_KEY, FakePollinations
from test_longscene_generate import RID, approve, gp, loop, seed_repo, lg

pytestmark = pytest.mark.skipif(not media.have_ffmpeg(), reason="нужен ffmpeg")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def env(tmp_path):
    fake = FakePollinations(video_size=(854, 480), video_seconds=5.0, polls_needed=1).start()
    gh = FakeGitHubContents()
    seed_repo(gh, tmp_path)
    yield fake, gh
    fake.stop()
    gh.stop()


def checkout(gh, tmp_path, name="work"):
    """Как actions/checkout приватного репо: results/<id>/ с manifest и refs."""
    d = tmp_path / name
    for rel, data in gh.files.items():
        if rel.startswith(f"results/{RID}/"):
            dst = d / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
    return d / "results" / RID


def cli(args, tmp_env=None):
    env = {k: v for k, v in os.environ.items() if k not in ("POLLINATIONS_API_KEY", "POLL_KEY")}
    env.update(PYTHONPATH=ROOT, **(tmp_env or {}))
    return subprocess.run([sys.executable, "-m", "longscene", *args], env=env, capture_output=True, text=True, cwd=ROOT)


def generate_all(env):
    loop(env, max_units=4)
    approve(env)
    return loop(env, max_submit=4, max_inflight=4)


def test_assemble_without_key_from_coze_manifest(env, tmp_path):
    fake, gh = env
    out = generate_all(env)
    assert out["state"] == "clips_done"
    wd = checkout(gh, tmp_path)
    before = len(fake.log)
    r = cli(["assemble", "--manifest", str(wd / "manifest.json")])
    assert r.returncode == 0, r.stdout + r.stderr
    final = [f for f in os.listdir(wd / "final")][0]
    info = media.probe(str(wd / "final" / final))
    assert abs(info["duration"] - 30.0) < 0.3 and (info["width"], info["height"]) == (320, 180)
    # всё скачано по публичным URL без Authorization и без ключа в URL
    new = fake.log[before:]
    assert new and all(r["path"].startswith("/media/") and r["auth"] is None and not r["query"] for r in new)
    m = Manifest.load(str(wd / "manifest.json"))
    assert all(s["status"] == "done" for s in m.shots) and m.data["assembly"]["status"] == "done"
    assert os.path.isfile(wd / "keyframes" / "s1.png") and os.path.isfile(wd / "clips" / "s2.mp4")
    assert API_KEY not in (wd / "manifest.json").read_text()


def test_generation_stages_without_key_are_refused_but_all_assembles(env, tmp_path):
    fake, gh = env
    generate_all(env)
    wd = checkout(gh, tmp_path)
    for stage in ("keyframes", "clips"):
        r = cli([stage, "--manifest", str(wd / "manifest.json")])
        assert r.returncode == 4 and "генерация в Actions отключена" in r.stderr
    r = cli(["all", "--manifest", str(wd / "manifest.json")])
    assert r.returncode == 0 and "ключа Pollinations нет" in r.stdout and os.listdir(wd / "final")


def test_assemble_without_key_reports_missing_clips(env, tmp_path):
    fake, gh = env
    loop(env, max_units=4)           # только ключевые кадры, клипов нет
    wd = checkout(gh, tmp_path)
    r = cli(["assemble", "--manifest", str(wd / "manifest.json")])
    assert r.returncode == 4 and "не все клипы готовы" in r.stderr and "s2" in r.stderr
    r = cli(["assemble", "--manifest", str(wd / "manifest.json"), "--allow-fallback"])      # Ken Burns вместо ИИ-клипов
    assert r.returncode == 0, r.stdout + r.stderr


def test_qc_failure_on_download_returns_clip_to_coze_with_new_variation(env, tmp_path):
    fake, gh = env
    fake.short_clip_until_variation = {"hero walks"}      # первый вариант клипа s2 короткий -> QC в Actions не пройдёт
    generate_all(env)
    wd = checkout(gh, tmp_path)
    r = cli(["assemble", "--manifest", str(wd / "manifest.json")])
    assert r.returncode == 4
    m = Manifest.load(str(wd / "manifest.json"))
    s2 = m.shot("s2")
    assert s2["clip_status"] == "pending" and s2["attempts"]["variation"] == 1 and "clip" not in s2["urls"] and s2["error"].startswith("QC")
    gh.files[f"results/{RID}/manifest.json"] = (wd / "manifest.json").read_bytes()         # Actions закоммитил manifest
    out = loop(env, max_submit=4)
    assert out["state"] == "clips_done"
    prompts = [r["path"] for r in fake.requests_to("/video/")]
    assert any("variation%202" in p for p in prompts)
    wd2 = checkout(gh, tmp_path, "work2")
    r = cli(["assemble", "--manifest", str(wd2 / "manifest.json")])
    assert r.returncode == 0, r.stdout + r.stderr


def test_dead_clip_url_blocks_assembly_cleanly(env, tmp_path):
    fake, gh = env
    generate_all(env)
    fake.media.clear()                                     # URL истекли
    wd = checkout(gh, tmp_path)
    r = cli(["assemble", "--manifest", str(wd / "manifest.json")])
    assert r.returncode == 4 and "не все клипы готовы" in r.stderr


def test_python_keyframes_stage_reuses_coze_keyframes_instead_of_paying_again(env, tmp_path):
    fake, gh = env
    loop(env, max_units=4)
    wd = checkout(gh, tmp_path)
    m = Manifest.load(str(wd / "manifest.json"))
    from longscene.pollinations import Client
    from longscene import costs
    client = Client(API_KEY, api_base=fake.base, media_base=fake.base, poll_interval=0)
    n_before = len(fake.requests_to("/v1/images/edits"))
    res = stages.stage_keyframes(m, client, costs.default_prices("alibaba/wan-2.2-fast", "black-forest-labs/flux.2-klein-4b"))
    assert res["generated"] == 0 and not res["missing"] and len(fake.requests_to("/v1/images/edits")) == n_before
    assert os.path.isfile(wd / "keyframes" / "s1.png")


def test_workflow_yaml_passes_key_only_in_run_step_and_only_when_generate():
    import yaml
    wf = yaml.safe_load(open(os.path.join(ROOT, ".github/workflows/long-scene.yml"), encoding="utf-8"))
    steps = wf["jobs"]["long-scene"]["steps"]
    # значение секрета попадает в env только шага Run stage (в Validate — лишь булево «секрет задан»)
    holders = [s["name"] for s in steps for v in s.get("env", {}).values()
               if "secrets.POLLINATIONS_API_KEY" in str(v) and "!= ''" not in str(v)]
    assert holders == ["Run stage"]
    assert "secrets.POLLINATIONS_API_KEY" not in json.dumps([s.get("with", {}) for s in steps]) and \
        "secrets.POLLINATIONS_API_KEY" not in " ".join(str(s.get("run", "")) for s in steps)
    key_expr = next(s for s in steps if s["name"] == "Run stage")["env"]["POLLINATIONS_API_KEY"]
    assert "inputs.generate" in key_expr
