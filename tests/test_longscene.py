import json
import os
import shutil
import subprocess
import sys

import pytest

from longscene import costs, media
from longscene.manifest import Manifest
from longscene.pollinations import Client
from longscene.schema import PlanError, normalize_plan, validate_plan, load_plan
from longscene.stages import (Deadline, GateError, StageError, apply_redo, stage_assemble, stage_clips, stage_keyframes,
                              stage_plan)
from longscene_fake import API_KEY, FakePollinations, make_png

pytestmark = pytest.mark.skipif(not media.have_ffmpeg(), reason="нужен ffmpeg")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRICES = costs.Prices(video_per_second=0.01, image_per_image=0.005, source="default")
W, H, FPS = 320, 180, 12


@pytest.fixture()
def fake():
    f = FakePollinations(video_size=(854, 480), video_seconds=4.0, polls_needed=2).start()
    yield f
    f.stop()


@pytest.fixture()
def client(fake):
    sleeps = []
    c = Client(API_KEY, api_base=fake.base, media_base=fake.base, sleep=sleeps.append, poll_interval=0, max_retries=5)
    c.sleeps = sleeps
    return c


def write_png(path, text="ref"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(make_png(64, 36, text))


def make_plan(tmp_path, modes=("kenburns", "ai_video", "kenburns", "ai_video", "still", "kenburns"), duration=4, **extra):
    src = tmp_path / "src"
    write_png(str(src / "refs" / "hero.png"), "hero")
    write_png(str(src / "refs" / "style.png"), "style")
    motions = ["zoom_in", "zoom_out", "pan_left", "pan_right"]
    shots = []
    for i, mode in enumerate(modes, 1):
        s = {"id": f"s{i:02d}", "scene": "a" if i <= 4 else "b", "mode": mode, "duration": duration,
             "keyframe_prompt": f"frame {i} of the story", "character_refs": ["hero"]}
        if mode == "ai_video":
            s["prompt"] = f"hero moves in shot {i}"
        if mode == "kenburns":
            s["motion"] = motions[i % 4]
        shots.append(s)
    plan = {"version": 1, "title": "Test Scene", "style": "flat colors", "negative": "text",
            "settings": {"width": W, "height": H, "fps": FPS, "video_model": "test/video", "max_refs": 6},
            "character_sheet": [{"id": "hero", "ref": "refs/hero.png", "description": "a hero in a red coat"}],
            "style_refs": ["refs/style.png"], "shots": shots}
    plan.update(extra)
    path = src / "shots.json"
    path.write_text(json.dumps(plan))
    return str(path)


def planned(tmp_path, **kw):
    shots = make_plan(tmp_path, **kw)
    manifest_path = str(tmp_path / "work" / "manifest.json")
    m, report, warnings = stage_plan(shots, manifest_path, "req1")
    return m, shots


def run_keyframes(m, client, approve=True, **kw):
    return stage_keyframes(m, client, PRICES, max_parallel=2, approve=approve, **kw)


# ----------------------------------------------------------------------------- schema / plan
def test_schema_collects_all_errors():
    bad = {"shots": [
        {"id": "a b", "mode": "video", "keyframe_prompt": "x"},
        {"id": "s2", "mode": "ai_video", "keyframe_prompt": "x"},                       # нет prompt
        {"id": "s2", "mode": "kenburns", "motion": "spin", "keyframe_prompt": "x"},     # дубликат id, плохой motion
        {"id": "s4", "mode": "ai_video", "prompt": "p", "keyframe_prompt": "x", "duration": 7},  # wan-2.2-fast = 5 с
        {"id": "s5", "mode": "still"},                                                  # нет keyframe_prompt
    ]}
    with pytest.raises(PlanError) as exc:
        validate_plan(bad)
    text = " | ".join(exc.value.errors)
    for needle in ("id должен", "mode должен", "нужен prompt", "дубликат", "motion должен", "умеет 5..5", "нужен keyframe_prompt"):
        assert needle in text, needle


def test_end_frame_resolution():
    plan, _ = validate_plan({"settings": {"video_model": "x"}, "shots": [
        {"id": "a", "scene": "s1", "mode": "ai_video", "prompt": "p", "keyframe_prompt": "k"},
        {"id": "b", "scene": "s1", "mode": "ai_video", "prompt": "p", "keyframe_prompt": "k"},
        {"id": "c", "scene": "s2", "mode": "ai_video", "prompt": "p", "keyframe_prompt": "k", "end_keyframe_prompt": "e"},
        {"id": "d", "scene": "s3", "mode": "ai_video", "prompt": "p", "keyframe_prompt": "k"},
        {"id": "e", "scene": "s3", "mode": "kenburns", "keyframe_prompt": "k"},
    ]})
    assert [s["end_frame"] for s in plan["shots"]] == ["next", "none", "own", "next", "none"]


def test_example_plan_cost_estimate(tmp_path):
    example = os.path.join(ROOT, "longscene", "examples", "shots_example_3min.json")
    m, report, warnings = stage_plan(example, str(tmp_path / "w" / "manifest.json"), "ex")
    assert len(m.shots) == 36 and sum(s["duration"] for s in m.shots) == 180
    est = costs.estimate(m.data, PRICES)
    assert est["ai_video_clips"] == 12 and est["kenburns_clips"] == 20 and est["still_clips"] == 4
    assert est["keyframe_images"] == 36 and est["ai_video_seconds"] == 60
    assert est["base_total"] == pytest.approx(0.78)           # 36*0.005 + 60*0.01
    assert est["expected_with_retries"] == pytest.approx(0.78 + 0.18 * 0.30 + 0.60 * 0.25)
    assert report["missing_refs"] == ["refs/mira.png", "refs/style.png"]


def test_live_prices_parsed_with_fallback():
    class Resp:
        def __init__(self, code, data): self.status_code, self._d = code, data
        def json(self): return self._d

    class Sess:
        def get(self, url, headers=None, timeout=0):
            if url.endswith("/video/models"):
                return Resp(200, [{"name": "alibaba/wan-2.2-fast", "pricing": {"completionVideoSeconds": "0.02"}}])
            return Resp(500, {})

    p = costs.fetch_live_prices("http://x", "k", "alibaba/wan-2.2-fast", "black-forest-labs/flux.2-klein-4b", session=Sess())
    assert p.video_per_second == 0.02 and p.image_per_image == 0.005 and p.source == "live-partial"


def test_manifest_write_is_atomic(tmp_path, monkeypatch):
    m, _ = planned(tmp_path)
    before = open(m.path, "rb").read()
    monkeypatch.setattr(os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("disk died")))
    with pytest.raises(OSError):
        m.update("s01", error="boom")
    assert open(m.path, "rb").read() == before
    json.loads(before)  # не повреждён
    assert not [f for f in os.listdir(os.path.dirname(m.path)) if f.startswith(".tmp-")]


# ----------------------------------------------------------------------------- keyframes + gate
def test_keyframes_stop_at_gate_and_use_refs(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    res = run_keyframes(m, client, approve=False)
    assert res["missing"] == [] and res["gate"] == "awaiting_approval"
    for s in m.shots:
        info = media.probe(m.path_of(s["files"]["keyframe"]))
        assert (info["width"], info["height"]) == (W, H)
        assert s["urls"]["keyframe"].startswith(fake.base + "/media/")
    edits = fake.requests_to("/v1/images/edits")
    assert len(edits) == 6 and all(r["auth"] == f"Bearer {API_KEY}" and "key" not in r["query"] for r in edits)
    by_prompt = {r["fields"]["prompt"]: r["fields"]["images"] for r in edits}
    first = next(v for k, v in by_prompt.items() if "frame 1 of" in k)
    second = next(v for k, v in by_prompt.items() if "frame 2 of" in k)
    fifth = next(v for k, v in by_prompt.items() if "frame 5 of" in k)   # начало сцены b: ссылки + якорь (первый кадр)
    assert first == 2            # стиль + герой
    assert second == 3           # + предыдущий кадр
    assert fifth == 3            # + якорь первой сцены
    assert all(r["fields"]["model"] == "black-forest-labs/flux.2-klein-4b" for r in edits)
    assert "a hero in a red coat" in edits[0]["fields"]["prompt"] and "Avoid: text" in edits[0]["fields"]["prompt"]
    assert m.summary()["cost_spent"] == pytest.approx(6 * 0.005)


def test_clips_refuse_without_approval(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    run_keyframes(m, client, approve=False)
    with pytest.raises(GateError):
        stage_clips(m, client, PRICES, approve=False)
    assert fake.requests_to("/video/") == []


def test_clips_need_keyframes_first(tmp_path, client):
    m, _ = planned(tmp_path)
    with pytest.raises(StageError, match="keyframes"):
        stage_clips(m, client, PRICES, approve=True)


def test_missing_ref_file_reports_error(tmp_path, client):
    m, _ = planned(tmp_path)
    os.unlink(m.path_of("refs/hero.png"))
    res = run_keyframes(m, client)
    assert res["missing"] and any("не найден" in e for e in res["errors"])


def test_fatal_401_aborts_without_retry_storm(tmp_path, fake):
    m, _ = planned(tmp_path)
    bad = Client("wrong-key", api_base=fake.base, media_base=fake.base, sleep=lambda s: None, poll_interval=0)
    res = run_keyframes(m, bad)
    assert res["aborted"] and res["generated"] == 0
    assert len(fake.requests_to("/v1/images")) <= 2   # первый кадр + возможный параллельный запрос; шторма повторов нет


# ----------------------------------------------------------------------------- clips
def full_to_clips(m, client, **kw):
    run_keyframes(m, client, approve=True)
    return stage_clips(m, client, PRICES, max_parallel=2, approve=True, **kw)


def test_ai_clips_async_flow_and_local_clips(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    res = full_to_clips(m, client)
    assert res["not_done"] == [] and m.gate["keyframes"] == "approved"
    videos = fake.requests_to("/video/")
    assert len(videos) == 2
    for r in videos:
        assert r["prefer"] == "respond-async" and r["auth"] == f"Bearer {API_KEY}" and "key" not in r["query"]
        assert all(u.startswith(fake.base + "/media/") for u in r["query"]["image"].split("|"))
        assert r["query"]["duration"] == "4" and r["query"]["model"] == "test/video"
    # s02: image = start|end (ключевой кадр s03); s04 — последний в сцене => только стартовый кадр (end_frame=none)
    s2, s3, s4, s5 = (m.shot(i) for i in ("s02", "s03", "s04", "s05"))
    q = {r["query"]["image"] for r in videos}
    assert f"{s2['urls']['keyframe']}|{s3['urls']['keyframe']}" in q
    assert s2["end_frame"] == "next" and s4["end_frame"] == "none" and s4["urls"]["keyframe"] in q
    assert len(fake.requests_to("/v1/jobs/")) >= 4  # опрос статусов + результаты
    for s in m.shots:
        info = media.probe(m.path_of(s["files"]["clip"]))
        assert (info["width"], info["height"], round(info["fps"])) == (W, H, FPS), s["id"]
        assert info["duration"] == pytest.approx(4.0, abs=0.1), s["id"]
        assert s["status"] == "done" and s["clip_status"] == "done"
    assert m.shot("s02")["cost"]["clip"] == pytest.approx(0.04) and m.shot("s01")["cost"]["clip"] == 0


def test_rate_limit_429_retry_after(tmp_path, fake, client):
    m, _ = planned(tmp_path, modes=("kenburns", "ai_video", "kenburns"))
    run_keyframes(m, client)
    fake.rate_limit_next = 4
    res = stage_clips(m, client, PRICES, max_parallel=1, approve=True)
    assert res["not_done"] == []
    assert len(client.sleeps) >= 4 and 0.0 in client.sleeps       # ждали Retry-After: 0


def test_5xx_on_images_is_retried(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    fake.image_failures = 3
    res = run_keyframes(m, client)
    assert res["missing"] == [] and res["errors"] == []


def test_failed_job_is_resubmitted_once(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    fake.fail_job_once.add("hero moves in shot 2")
    res = full_to_clips(m, client)
    assert res["not_done"] == []
    s2 = m.shot("s02")
    assert s2["attempts"]["clip"] == 2 and s2["status"] == "done"
    assert s2["cost"]["clip"] == pytest.approx(0.04)    # провалившаяся задача не оплачивается (допущение: сбой провайдера)


def test_qc_failure_rerolls_with_variation(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    fake.short_clip_until_variation.add("hero moves in shot 4")
    res = full_to_clips(m, client)
    assert res["not_done"] == []
    s4 = m.shot("s04")
    assert s4["attempts"]["clip"] == 2
    assert s4["cost"]["clip"] == pytest.approx(0.08)    # плохой клип был сгенерирован => считаем оплаченным
    prompts = [r["path"] for r in fake.requests_to("/video/") if "shot%204" in r["path"]]
    assert any("variation" in p for p in prompts) and len(prompts) == 2


def test_flagged_after_max_retries_blocks_assemble_unless_fallback(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    fake.short_always.add("hero moves in shot 2")
    res = full_to_clips(m, client)
    assert res["not_done"] == ["s02"]
    s2 = m.shot("s02")
    assert s2["status"] == "flagged" and s2["attempts"]["clip"] == 3 and "QC" in s2["error"]   # 1 + 2 повтора
    with pytest.raises(StageError, match="s02"):
        stage_assemble(m)
    out = stage_assemble(m, allow_fallback=True)
    assert out["fallback_kenburns"] == ["s02"] and out["duration"] == pytest.approx(24.0, abs=0.2)


def test_all_attempts_failing_marks_failed(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    fake.always_fail.add("hero moves in shot 4")
    res = full_to_clips(m, client)
    assert res["not_done"] == ["s04"] and m.shot("s04")["status"] == "failed"
    assert m.shot("s04")["attempts"]["clip"] == 3


def test_fatal_402_style_error_aborts_clips(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    run_keyframes(m, client)
    fake.fatal_401 = True
    res = stage_clips(m, client, PRICES, max_parallel=2, approve=True)
    assert res["aborted"] and set(res["not_done"]) >= {"s02", "s04"}
    assert len(fake.requests_to("/video/")) <= 2


# ----------------------------------------------------------------------------- resume
def test_resume_does_nothing_when_done(tmp_path, fake, client):
    m, shots = planned(tmp_path)
    full_to_clips(m, client)
    n_img, n_vid = len(fake.requests_to("/v1/images")), len(fake.requests_to("/video/"))
    m2, report, _ = stage_plan(shots, m.path, "req1")           # повторный plan из того же файла
    assert not any(report[k] for k in ("reset_keyframes", "reset_clips", "added", "removed"))
    r1 = run_keyframes(m2, client)
    r2 = stage_clips(m2, client, PRICES, approve=False)          # ворота уже одобрены
    assert r1["generated"] == 0 and r2["not_done"] == []
    assert (len(fake.requests_to("/v1/images")), len(fake.requests_to("/video/"))) == (n_img, n_vid)


def test_resume_only_reprocesses_unfinished(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    full_to_clips(m, client)
    # имитируем сбой: s02 осталась «отправленной» (job известен), s04 потерян вместе с клипом
    s2 = m.shot("s02")
    job_id = next(iter(fake.jobs))
    os.unlink(m.path_of(s2["files"]["clip"]))
    m.update("s02", clip_status="submitted", job_id=[j for j, v in fake.jobs.items() if "shot 2" in v["prompt"]][0], files={"clip": None})
    s4 = m.shot("s04")
    os.unlink(m.path_of(s4["files"]["clip"]))
    m.update("s04", clip_status="pending", job_id=None)
    kenburns_before = {s["id"]: os.path.getmtime(m.path_of(s["files"]["clip"])) for s in m.shots if s["mode"] == "kenburns"}
    vid_before = len(fake.requests_to("/video/"))
    res = stage_clips(m, Client(API_KEY, api_base=fake.base, media_base=fake.base, sleep=lambda s: None, poll_interval=0), PRICES, approve=False)
    assert res["not_done"] == []
    assert len(fake.requests_to("/video/")) == vid_before + 1                  # только s04 отправлена заново; s02 продолжила опрос старой задачи
    assert all(os.path.getmtime(m.path_of(s["files"]["clip"])) == kenburns_before[s["id"]] for s in m.shots if s["mode"] == "kenburns")


def test_expired_job_is_resubmitted(tmp_path, fake, client):
    m, _ = planned(tmp_path, modes=("kenburns", "ai_video", "kenburns"))
    run_keyframes(m, client)
    stage_clips(m, client, PRICES, approve=True)
    os.unlink(m.path_of(m.shot("s02")["files"]["clip"]))
    m.update("s02", clip_status="submitted", job_id=list(fake.jobs)[0], files={"clip": None})
    fake.expire_jobs_once = True
    before = len(fake.requests_to("/video/"))
    res = stage_clips(m, client, PRICES, approve=False)
    assert res["not_done"] == [] and len(fake.requests_to("/video/")) == before + 1


def test_deadline_leaves_job_for_next_run(tmp_path, fake, client):
    m, _ = planned(tmp_path, modes=("kenburns", "ai_video", "kenburns"))
    run_keyframes(m, client)
    fake.polls_needed = 10**6
    calls = {"n": 0}

    class Stop(Deadline):
        def expired(self):
            calls["n"] += 1
            return calls["n"] > 6     # дедлайн наступает посреди ожидания
    res = stage_clips(m, client, PRICES, approve=True, deadline=Stop(None))
    s2 = m.shot("s02")
    assert res["not_done"] == ["s02"] and s2["clip_status"] == "submitted" and s2["job_id"]
    # следующий запуск продолжает ту же задачу и не создаёт новую
    fake.polls_needed = 1
    n_videos = len(fake.requests_to("/video/"))
    res = stage_clips(m, client, PRICES, approve=False)
    assert res["not_done"] == [] and len(fake.requests_to("/video/")) == n_videos


def test_plan_changes_reset_only_affected(tmp_path, fake, client):
    m, shots = planned(tmp_path)
    full_to_clips(m, client)
    plan = json.load(open(shots))
    plan["shots"][1]["prompt"] = "hero does something else"            # s02: только клип
    plan["shots"][2]["keyframe_prompt"] = "another frame 3"            # s03: ключевой кадр => и клип s02 (end_frame=next)
    json.dump(plan, open(shots, "w"))
    m2, report, _ = stage_plan(shots, m.path, "req1")
    assert report["reset_keyframes"] == ["s03"]
    assert set(report["reset_clips"]) == {"s02"} or "s02" in report["reset_clips"] + report["reset_keyframes"]
    assert m2.shot("s03")["keyframe_status"] == "pending" and m2.shot("s02")["clip_status"] == "pending"
    assert all(m2.shot(i)["status"] == "done" for i in ("s01", "s04", "s05", "s06"))
    assert m2.gate["keyframes"] == "pending"


def test_redo_resets_keyframe_and_gate(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    full_to_clips(m, client)
    apply_redo(m, ["s03"])
    assert m.shot("s03")["keyframe_status"] == "pending" and m.shot("s02")["clip_status"] == "pending"
    assert m.gate["keyframes"] == "pending"
    res = run_keyframes(m, client, approve=False)
    assert res["generated"] == 1 and res["gate"] == "awaiting_approval"


# ----------------------------------------------------------------------------- ffmpeg
@pytest.mark.parametrize("motion", ["zoom_in", "zoom_out", "pan_left", "pan_right"])
def test_kenburns_motion_changes_frame(tmp_path, motion):
    img = str(tmp_path / "k.png")
    open(img, "wb").write(make_png(832, 480, "x"))
    out = str(tmp_path / f"{motion}.mp4")
    media.render_kenburns(img, out, motion, 2, W, H, FPS)
    info = media.probe(out)
    assert (info["width"], info["height"], round(info["fps"])) == (W, H, FPS)
    assert info["duration"] == pytest.approx(2.0, abs=0.05)

    def frame_md5(n):
        return subprocess.run(["ffmpeg", "-loglevel", "error", "-i", out, "-vf", f"select=eq(n\\,{n})", "-frames:v", "1", "-f", "md5", "-"],
                              capture_output=True, text=True).stdout.strip()
    assert frame_md5(0) != frame_md5(FPS * 2 - 1)      # камера реально двигалась


def test_assemble_hard_cut_duration_and_crossfade(tmp_path, fake, client):
    m, _ = planned(tmp_path)
    full_to_clips(m, client)
    out = stage_assemble(m)
    assert out["duration"] == pytest.approx(24.0, abs=0.1) and out["expected_duration"] == 24.0
    assert (out["width"], out["height"]) == (W, H) and not out["has_audio"]
    # crossfade на двух кадрах: длительность уменьшается на сумму переходов
    m.shot("s03")["transition"], m.shot("s03")["transition_duration"] = "crossfade", 1.0
    m.shot("s04")["transition"], m.shot("s04")["transition_duration"] = "crossfade", 0.5
    m.save()
    out2 = stage_assemble(m)
    assert out2["crossfade_total"] == 1.5 and out2["expected_duration"] == pytest.approx(22.5, abs=0.01)
    assert out2["duration"] == pytest.approx(22.5, abs=0.15)


def test_assemble_audio_loop_and_trim(tmp_path, fake, client):
    m, _ = planned(tmp_path, modes=("kenburns", "still", "kenburns"))
    full_to_clips(m, client)
    tone = str(tmp_path / "tone.wav")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=5", tone], check=True)
    tone2 = str(tmp_path / "tone2.wav")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=660:duration=30", tone2], check=True)
    out = stage_assemble(m, audios=[tone, tone2], audio_volume=0.5)      # 12 с видео: короткая дорожка зациклена, длинная обрезана
    final = media.probe(m.path_of(out["output"]))
    assert out["has_audio"] and final["has_audio"]
    assert final["duration"] == pytest.approx(12.0, abs=0.15)
    with pytest.raises(StageError):
        stage_assemble(m, audios=[str(tmp_path / "missing.wav")])


# ----------------------------------------------------------------------------- CLI
def cli(args, env=None):
    e = dict(os.environ, PYTHONPATH=ROOT)
    e.pop("POLLINATIONS_API_KEY", None)
    e.update(env or {})
    return subprocess.run([sys.executable, "-m", "longscene", *args], capture_output=True, text=True, cwd=ROOT, env=e)


def test_cli_plan_prints_estimate_without_key(tmp_path):
    shots = make_plan(tmp_path)
    r = cli(["plan", "--manifest", str(tmp_path / "w" / "manifest.json"), "--shots", shots])
    assert r.returncode == 0, r.stderr
    assert "БАЗА" in r.stdout and "ключевые кадры: 6" in r.stdout


def test_cli_requires_key_for_spend_and_never_prints_it(tmp_path):
    shots = make_plan(tmp_path)
    r = cli(["keyframes", "--manifest", str(tmp_path / "w" / "manifest.json"), "--shots", shots])
    assert r.returncode == 4 and "POLLINATIONS_API_KEY" in r.stderr


def test_cli_all_gate_then_approve(tmp_path, fake):
    shots = make_plan(tmp_path)
    mp = str(tmp_path / "w" / "manifest.json")
    env = {"POLLINATIONS_API_KEY": API_KEY, "POLLINATIONS_API_BASE": fake.base, "POLLINATIONS_MEDIA_BASE": fake.base, "POLL_INTERVAL": "0"}
    r = cli(["all", "--manifest", mp, "--shots", shots, "--max-parallel", "2"], env)
    assert r.returncode == 0 and "СТОП У ВОРОТ" in r.stdout, r.stdout + r.stderr
    assert [x for x in fake.requests_to("/video/") if x["path"] != "/video/models"] == []   # видео не заказывалось
    r = cli(["clips", "--manifest", mp], env)
    assert r.returncode == 3 and "ВОРОТА" in r.stderr
    r = cli(["all", "--manifest", mp, "--approve", "--max-parallel", "2"], env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "assemble:" in r.stdout and API_KEY not in r.stdout + r.stderr
    assert media.probe(str(tmp_path / "w" / "final" / "Test_Scene.mp4"))["duration"] == pytest.approx(24.0, abs=0.15)
    s = json.loads(cli(["summary", "--manifest", mp]).stdout)
    assert s["done"] == 6 and s["gate"] == "approved"
