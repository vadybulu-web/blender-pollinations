import json
import os
import subprocess
import tempfile

import pytest

from longscene import media
from longscene_fake import API_KEY, FakePollinations, make_png
from longscene_workflow_sim import STEPS, Sim

pytestmark = pytest.mark.skipif(not media.have_ffmpeg(), reason="нужен ffmpeg")

GOOD = dict(REQUEST_ID_IN="r-1", SCENES_REPO="o/r", SCENES_REF="main", SHOTS_PATH="scripts/x/shots.json", STAGE="all",
            REDO_SHOTS="", MAX_PARALLEL_IN="4", AUDIO_PATH="", HAS_SCENES_TOKEN="true", HAS_POLL_KEY="true", GENERATE="true")


def small_plan():
    shots = []
    modes = ["kenburns", "ai_video", "kenburns", "still"]
    for i, mode in enumerate(modes, 1):
        s = {"id": f"s{i}", "scene": "a", "mode": mode, "duration": 3, "keyframe_prompt": f"frame {i}", "character_refs": ["hero"]}
        if mode == "ai_video":
            s["prompt"] = "hero moves"
        if mode == "kenburns":
            s["motion"] = "zoom_in"
        shots.append(s)
    return {"title": "wf test", "style": "flat", "settings": {"width": 320, "height": 180, "fps": 12, "video_model": "test/video"},
            "character_sheet": [{"id": "hero", "ref": "refs/hero.png", "description": "hero"}], "style_refs": ["refs/style.png"], "shots": shots}


def test_validate_inputs_rejects_bad_values(tmp_path):
    fake = FakePollinations().start()
    try:
        sim = Sim(str(tmp_path), fake.base)
        job = sim.new_job()
        sim.step("Validate inputs", GOOD, job)
        assert "REQUEST_ID=r-1" in open(os.path.join(job, ".github_env")).read()
        bad_cases = [dict(REQUEST_ID_IN="a b;rm -rf /"), dict(REQUEST_ID_IN="x$(id)"), dict(SCENES_REPO="notarepo"),
                     dict(SCENES_REPO="o/r;ls"), dict(HAS_SCENES_TOKEN="false"), dict(SHOTS_PATH="../x.json"),
                     dict(SHOTS_PATH="/etc/x.json"), dict(SHOTS_PATH="a.txt"), dict(SHOTS_PATH="a b.json"),
                     dict(AUDIO_PATH="../a.mp3"), dict(AUDIO_PATH="/a.mp3"), dict(REDO_SHOTS="s1;ls"), dict(MAX_PARALLEL_IN="0"),
                     dict(MAX_PARALLEL_IN="99"), dict(MAX_PARALLEL_IN="x"), dict(STAGE="keyframes", HAS_POLL_KEY="false"),
                     dict(STAGE="clips", HAS_POLL_KEY="false"), dict(STAGE="clips", GENERATE="false"), dict(STAGE="keyframes", GENERATE="false"), dict(SCENES_REF="main; rm -rf")]
        for bad in bad_cases:
            sim.step("Validate inputs", dict(GOOD, **bad), job, expect_ok=False)
        sim.step("Validate inputs", dict(GOOD, STAGE="plan", HAS_POLL_KEY="false"), job)   # plan не требует ключа
        sim.step("Validate inputs", dict(GOOD, STAGE="assemble", HAS_POLL_KEY="false"), job)
        sim.step("Validate inputs", dict(GOOD, STAGE="all", HAS_POLL_KEY="false"), job)     # all без ключа: сборка по URL
        sim.step("Validate inputs", dict(GOOD, STAGE="all", GENERATE="false"), job)
    finally:
        fake.stop()


def test_workflow_end_to_end_with_gate_and_resume(tmp_path):
    fake = FakePollinations(video_size=(854, 480), video_seconds=3.0).start()
    try:
        sim = Sim(str(tmp_path), fake.base)
        sim.seed_file("scripts/x/shots.json", json.dumps(small_plan()).encode())
        sim.seed_file("scripts/x/refs/hero.png", make_png(64, 36, "hero"))
        sim.seed_file("scripts/x/refs/style.png", make_png(64, 36, "style"))
        sim.seed_commit()
        # 1) plan: без ключа, без трат
        sim.dispatch(sim.new_job(), "plan", shots_path="scripts/x/shots.json")
        assert fake.log == []
        # 2) keyframes: стоп у ворот
        sim.dispatch(sim.new_job(), "keyframes", shots_path="scripts/x/shots.json")
        res = sim.clone_results()
        manifest = json.load(open(os.path.join(res, "results/scene-1/manifest.json")))
        assert manifest["gate"]["keyframes"] == "awaiting_approval"
        assert len([f for f in os.listdir(os.path.join(res, "results/scene-1/keyframes")) if f.endswith(".png")]) == 4
        # 3) clips без одобрения -> шаг падает (код 3), видео не заказаны, но commit выполняется
        sim.dispatch(sim.new_job(), "clips", expect_run_ok=False)
        assert [r for r in fake.requests_to("/video/") if r["path"] != "/video/models"] == []
        # 4) all с approve (shots_path не нужен: manifest уже в приватном репо) -> итоговое видео
        sim.dispatch(sim.new_job(), "all", approve=True)
        res = sim.clone_results()
        final = os.path.join(res, "results/scene-1/final/wf_test.mp4")
        assert media.probe(final)["duration"] == pytest.approx(12.0, abs=0.15)
        assert os.path.isfile(os.path.join(res, "results/scene-1/clips/s2_raw.mp4"))       # сырой клип сохранён для продолжения
        assert not os.path.exists(os.path.join(res, "results/scene-1/norm"))               # промежуточное не коммитится
        videos_before = len([r for r in fake.requests_to("/video/") if r["path"] != "/video/models"])
        # 5) повторный запуск (новый раннер): ничего не пересчитывается, платных запросов нет
        sim.dispatch(sim.new_job(), "all", approve=True)
        assert len([r for r in fake.requests_to("/video/") if r["path"] != "/video/models"]) == videos_before
        assert all("key" not in r["query"] and r["auth"] in (None, f"Bearer {API_KEY}") for r in fake.log)
    finally:
        fake.stop()
