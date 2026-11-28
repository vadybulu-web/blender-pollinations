"""Тесты coze/longscene_generate.py (генерация внутри Coze) на фейковых Pollinations и GitHub contents API."""

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "coze"))
import longscene_control as lc  # noqa: E402
import longscene_generate as lg  # noqa: E402
from fake_github import FakeGitHubContents, GH_TOKEN  # noqa: E402
from longscene import stages  # noqa: E402
from longscene.manifest import Manifest  # noqa: E402
from longscene_fake import API_KEY, FakePollinations, make_png  # noqa: E402

RID = "r1"


def small_plan():
    def kb(i, scene, refs=("hero",)):
        return {"id": f"s{i}", "scene": scene, "mode": "kenburns", "duration": 5, "keyframe_prompt": f"frame {i}", "motion": "zoom_in", "character_refs": list(refs)}
    return {"title": "gen test", "style": "flat", "negative": "text", "settings": {"width": 320, "height": 180, "fps": 12, "seed": 7},
            "character_sheet": [{"id": "hero", "ref": "refs/hero.png", "description": "hero in red"}], "style_refs": ["refs/style.png"],
            "shots": [kb(1, "a"),
                      {"id": "s2", "scene": "a", "mode": "ai_video", "duration": 5, "keyframe_prompt": "frame 2", "prompt": "hero walks", "character_refs": ["hero"]},
                      kb(3, "a"),
                      {"id": "s4", "scene": "b", "mode": "ai_video", "duration": 5, "keyframe_prompt": "frame 4", "prompt": "hero jumps",
                       "end_keyframe_prompt": "hero landed", "character_refs": ["hero"]},
                      {"id": "s5", "scene": "b", "mode": "still", "duration": 5, "keyframe_prompt": "frame 5", "character_refs": []},
                      {"id": "s6", "scene": "b", "mode": "ai_video", "duration": 5, "keyframe_prompt": "frame 6", "prompt": "hero waves", "character_refs": ["hero"]}]}


def seed_repo(gh, tmp_path, plan=None, rid=RID):
    d = tmp_path / "seed"
    (d / "refs").mkdir(parents=True)
    (d / "refs" / "hero.png").write_bytes(make_png(64, 36, "hero"))
    (d / "refs" / "style.png").write_bytes(make_png(64, 36, "style"))
    (d / "shots.json").write_text(json.dumps(plan or small_plan()))
    out = d / "out"
    m, _, _ = stages.stage_plan(str(d / "shots.json"), str(out / "manifest.json"), rid)
    for rel in ("refs/hero.png", "refs/style.png"):
        gh.put(f"results/{rid}/{rel}", (out / rel).read_bytes())
    gh.put(f"results/{rid}/manifest.json", (out / "manifest.json").read_bytes())
    return m


@pytest.fixture()
def env(tmp_path):
    fake = FakePollinations(video_size=(854, 480), video_seconds=5.0, polls_needed=2).start()
    gh = FakeGitHubContents()
    seed_repo(gh, tmp_path)
    yield fake, gh
    fake.stop()
    gh.stop()


def gp(env, **kw):
    fake, gh = env
    p = {"github_token": GH_TOKEN, "scenes_repo": "o/scenes", "request_id": RID, "poll_key": API_KEY, "api_base": fake.base,
         "media_base": fake.base, "github_api_base": gh.base, "time_budget_s": 30, "poll_interval": 0.05}
    p.update(kw)
    return p


def loop(env, max_calls=30, **kw):
    out = None
    for _ in range(max_calls):
        out = lg.run(gp(env, **kw))
        assert out["ok"], out
        if not out["continue"]:
            return out
    raise AssertionError("не завершилось за %d вызовов: %s" % (max_calls, out))


def approve(env):
    fake, gh = env
    out = lc.run({"github_token": GH_TOKEN, "scenes_repo": "o/scenes", "repo": "o/code", "request_id": RID, "action": "approve",
                   "mode": "coze", "api_base": gh.base})
    assert out["ok"], out


# ------------------------------------------------------------------------------------------------ ключевые кадры
def test_keyframes_loop_reaches_gate_without_files_or_key_leaks(env):
    fake, gh = env
    out = loop(env, max_units=2)
    assert out["state"] == "awaiting_approval" and not out["continue"]
    m = gh.manifest(RID)
    assert m["gate"]["keyframes"] == "awaiting_approval"
    for s in m["shots"]:
        assert s["keyframe_status"] == "done" and s["urls"]["keyframe"].startswith(fake.base + "/media/")
        assert "keyframe" not in s.get("files", {})
    assert m["shots"][3]["urls"]["end_keyframe"]
    n_units = 7   # 6 стартовых + 1 конечный (s4)
    assert len(fake.requests_to("/v1/images/edits")) == n_units
    assert abs(out["cost_spent"] - n_units * 0.005) < 1e-9 and out["progress"]["keyframes_done"] == n_units
    # ключ: только в заголовке, никогда в URL / manifest / ответе
    for r in fake.log:
        assert "key" not in r["query"]
        if r["path"].startswith("/media/"):
            assert r["auth"] is None            # публичные URL скачиваются без ключа
    blob = json.dumps(out) + json.dumps(m) + "".join(c for c in gh.commits)
    assert API_KEY not in blob and GH_TOKEN not in blob
    assert all(r["path"] != "/video" for r in fake.log) and not fake.requests_to("/video/")


def test_first_shot_is_style_anchor_and_scene_order(env):
    fake, gh = env
    first = lg.run(gp(env, max_units=1))
    assert first["completed"] == ["s1"]                      # якорь стиля первым
    order_before = [r["fields"]["prompt"] for r in fake.requests_to("/v1/images/edits")]
    second = lg.run(gp(env, max_units=2))
    assert set(second["completed"]) == {"s2", "s4"}          # по одному кадру на сцену за раунд; s3/s5 ждут предыдущих
    assert "frame 1" in order_before[0]
    third = lg.run(gp(env, max_units=10))
    assert {"s3", "s5", "s6"} <= set(third["completed"])


def test_prompts_refs_and_seed_match_python_pipeline(env, tmp_path):
    fake, gh = env
    loop(env, max_units=3)
    data = gh.manifest(RID)
    m = Manifest("x", json.loads(json.dumps(data)))
    for s in m.shots:                                         # для сверки с Python-версией эмулируем файлы по URL
        s["files"] = {"keyframe": "F:" + s["id"]}
    url_of = {"F:" + s["id"]: s["urls"]["keyframe"] for s in m.shots}
    for idx, shot in enumerate(m.shots):
        assert lg.build_prompt(data, shot, "start") == stages._build_keyframe_prompt(m, shot, "start")
        py_cont = [url_of[f] for f in stages._continuity_refs(m, idx, "start")]
        assert lg.continuity_urls(data, idx, "start") == py_cont
        assert lg.keyframe_seed(data["settings"], shot, "start") == 7
    edits = fake.requests_to("/v1/images/edits")
    sent = [r["fields"] for r in edits if "fields" in r]
    assert sent and all(f["model"] == "black-forest-labs/flux.2-klein-4b" and f["size"] == "320x180" and f["seed"] == "7" for f in sent)
    # s2: style + hero + предыдущий кадр сцены = 3 референса; s1 (якорь): style + hero
    by_prompt = {f["prompt"]: f["images"] for f in sent}
    assert by_prompt[lg.build_prompt(data, data["shots"][0], "start")] == 2
    assert by_prompt[lg.build_prompt(data, data["shots"][1], "start")] == 3


def test_keyframe_error_retry_then_failed_and_retry_failed(env):
    fake, gh = env
    fake.image_failures = 10
    out = lg.run(gp(env, max_units=1))
    assert out["ok"] and out["errors"] and gh.manifest(RID)["shots"][0]["attempts"]["kf_fail"] == 1
    for _ in range(2):
        out = lg.run(gp(env, max_units=1))
    m = gh.manifest(RID)
    assert m["shots"][0]["keyframe_status"] == "failed" and out["state"] == "failed_shots" and not out["continue"]
    fake.image_failures = 0
    out = lg.run(gp(env, max_units=1))
    assert out["state"] == "failed_shots"                     # без retry_failed кадр не трогаем
    out = loop(env, max_units=3, retry_failed=True)
    assert out["state"] == "awaiting_approval"
    assert gh.manifest(RID)["shots"][0]["attempts"]["kf_fail"] == 0


def test_rate_limit_is_transient_and_keeps_attempts(env):
    fake, gh = env
    fake.rate_limit_next = 50
    out = lg.run(gp(env, max_units=2))
    assert out["ok"] and out["state"] == "rate_limited" and out["continue"]
    assert gh.manifest(RID)["shots"][0]["attempts"].get("kf_fail", 0) == 0
    fake.rate_limit_next = 0
    assert lg.run(gp(env, max_units=1))["completed"] == ["s1"]


def test_budget_cap_blocks_keyframes(env):
    fake, gh = env
    out = lg.run(gp(env, max_units=3, budget_cap=0.007))
    assert out["completed"] == ["s1"] and out["cost_spent"] == 0.005
    out = lg.run(gp(env, max_units=3, budget_cap=0.007))
    assert out["state"] == "budget_blocked" and len(fake.requests_to("/v1/images/edits")) == 1


def test_link_header_avoids_upload(env):
    fake, gh = env
    fake.image_link_header = True
    lg.run(gp(env, max_units=1))
    assert not fake.requests_to("/upload")
    assert gh.manifest(RID)["shots"][0]["urls"]["keyframe"].startswith(fake.base + "/media/")


# ------------------------------------------------------------------------------------------------ клипы
def test_clips_wait_for_gate_and_never_spend_before_approval(env):
    fake, gh = env
    loop(env, max_units=3)
    out = lg.run(gp(env, phase="clips"))
    assert out["state"] == "gate_waiting" and not out["continue"]
    assert not fake.requests_to("/video/")


def test_clips_full_flow_async_jobs_and_cost(env):
    fake, gh = env
    loop(env, max_units=3)
    approve(env)
    assert gh.manifest(RID)["gate"]["keyframes"] == "approved"
    out = loop(env, max_submit=2, max_inflight=2)
    assert out["state"] == "clips_done" and not out["continue"]
    m = gh.manifest(RID)
    ai = [s for s in m["shots"] if s["mode"] == "ai_video"]
    assert [s["clip_status"] for s in ai] == ["generated"] * 3
    for s in ai:
        assert s["urls"]["clip"].startswith(fake.base + "/media/") and "key=" not in s["urls"]["clip"] and s["job_id"] is None
        assert s["cost"]["clip"] == 0.05 and s["attempts"]["clip"] == 1 and s["status"] == "generated"
    assert abs(out["cost_spent"] - (7 * 0.005 + 3 * 0.05)) < 1e-9
    vids = [r for r in fake.requests_to("/video/")]
    assert len(vids) == 3 and all(r["prefer"] == "respond-async" and r["auth"] == f"Bearer {API_KEY}" and "key" not in r["query"] for r in vids)
    q = {r["path"]: r["query"] for r in vids}
    imgs = [v["image"] for v in q.values()]
    kf = {s["id"]: s["urls"] for s in m["shots"]}
    assert any(i == kf["s2"]["keyframe"] + "|" + kf["s3"]["keyframe"] for i in imgs)       # end_frame next
    assert any(i == kf["s4"]["keyframe"] + "|" + kf["s4"]["end_keyframe"] for i in imgs)   # own end keyframe
    assert any(i == kf["s6"]["keyframe"] for i in imgs)                                    # без конечного кадра
    assert API_KEY not in json.dumps(m) and API_KEY not in json.dumps(out)


def test_max_submit_and_inflight_limits_and_job_resume_without_duplicates(env):
    fake, gh = env
    fake.polls_needed = 1000          # задачи «висят»
    loop(env, max_units=3)
    approve(env)
    out = lg.run(gp(env, max_submit=2, max_inflight=2, time_budget_s=1))
    assert out["submitted"] == ["s2", "s4"] and out["progress"]["clips_inflight"] == 2
    ids = {s["id"]: s["job_id"] for s in gh.manifest(RID)["shots"] if s.get("job_id")}
    assert len(ids) == 2
    out = lg.run(gp(env, max_submit=2, max_inflight=2, time_budget_s=1))      # места нет: ничего нового, старые не дублируются
    assert out["submitted"] == [] and len(fake.requests_to("/video/")) == 2
    fake.polls_needed = 1
    out = lg.run(gp(env, max_submit=2, max_inflight=2, time_budget_s=1))
    assert set(out["completed"]) == {"s2", "s4"} and out["submitted"] == ["s6"]
    assert len(fake.requests_to("/video/")) == 3


def test_failed_job_is_resubmitted_then_marked_failed(env):
    fake, gh = env
    fake.fail_job_once = {"hero walks"}
    fake.always_fail = {"hero jumps"}
    loop(env, max_units=3)
    approve(env)
    for _ in range(14):
        out = lg.run(gp(env, max_submit=4, max_inflight=4))
        if not out["continue"]:
            break
    m = {s["id"]: s for s in gh.manifest(RID)["shots"]}
    assert m["s2"]["clip_status"] == "generated" and m["s2"]["attempts"]["clip"] == 2      # один сбой, второй раз успех
    assert m["s4"]["clip_status"] == "failed" and m["s4"]["attempts"]["clip"] == 3
    assert out["state"] == "failed_shots" and m["s4"]["status"] == "failed"
    n = len(fake.requests_to("/video/"))
    lg.run(gp(env))
    assert len(fake.requests_to("/video/")) == n        # исчерпанные попытки не повторяются сами


def test_expired_job_404_is_resubmitted(env):
    fake, gh = env
    loop(env, max_units=3)
    approve(env)
    fake.polls_needed = 1000
    lg.run(gp(env, max_submit=1, time_budget_s=1))
    fake.expire_jobs_once = True
    fake.polls_needed = 1
    out = loop(env, max_calls=20)
    assert out["state"] == "clips_done"


def test_result_url_via_api_is_reuploaded_to_public_media(env):
    fake, gh = env
    fake.result_url_mode = "api"
    loop(env, max_units=3)
    approve(env)
    loop(env)
    for s in gh.manifest(RID)["shots"]:
        if s["mode"] == "ai_video":
            assert s["urls"]["clip"].startswith(fake.base + "/media/")
    results = [r for r in fake.log if r["path"].endswith("/result")]
    assert results and all(r["auth"] == f"Bearer {API_KEY}" for r in results)


def test_result_url_with_key_in_it_is_never_stored(env):
    fake, gh = env
    fake.result_url_mode = "keyed"
    loop(env, max_units=3)
    approve(env)
    loop(env)
    blob = json.dumps(gh.manifest(RID))
    assert API_KEY not in blob and "key=" not in blob


def test_video_5xx_does_not_crash_call(env):
    fake, gh = env
    loop(env, max_units=3)
    approve(env)
    fake.video_failures = 1
    out = lg.run(gp(env, max_submit=3))
    assert out["ok"] and out["state"] == "submit_error" and out["continue"] and out["errors"]
    out = loop(env)
    assert out["state"] == "clips_done"


def test_budget_cap_blocks_clips(env):
    fake, gh = env
    loop(env, max_units=3)
    approve(env)
    cap = 7 * 0.005 + 0.05 + 0.01          # хватает на один клип
    out = lg.run(gp(env, max_submit=4, budget_cap=cap, time_budget_s=1))
    assert out["submitted"] == ["s2"] and len(fake.requests_to("/video/")) == 1
    out = loop(env, budget_cap=cap, max_calls=10)
    assert out["state"] == "budget_blocked" and len(fake.requests_to("/video/")) == 1


def test_keyframes_after_approval_continue_to_clips_in_auto_mode(env):
    fake, gh = env
    approve_err = lc.run({"github_token": GH_TOKEN, "scenes_repo": "o/scenes", "repo": "o/code", "request_id": RID, "action": "approve",
                           "mode": "coze", "api_base": gh.base})
    assert not approve_err["ok"] and "не готовы" in approve_err["error"]        # нельзя одобрить, пока кадров нет
    loop(env, max_units=3)
    approve(env)
    out = lg.run(gp(env, max_submit=1))
    assert out["phase"] == "clips"


# ------------------------------------------------------------------------------------------------ прочее
def test_dry_run_makes_no_requests_and_no_commits(env):
    fake, gh = env
    out = lg.run(gp(env, dry_run=True, max_units=3))
    assert out["ok"] and out["dry_run"] and out["would_generate"] == ["s1"]
    assert fake.log == [] and gh.commits == []


def test_fatal_401_and_402_abort_cleanly(env):
    fake, gh = env
    out = lg.run(gp(env, poll_key="wrong-key-1234"))
    assert not out["ok"] and out["fatal"] and "wrong-key-1234" not in json.dumps(out)
    assert not gh.commits


def test_missing_manifest_missing_key_and_bad_params(env):
    fake, gh = env
    assert "manifest не найден" in lg.run(gp(env, request_id="nope"))["error"]
    assert not lg.run(gp(env, poll_key=""))["ok"]
    assert not lg.run(gp(env, request_id="a b"))["ok"]
    assert not lg.run(gp(env, scenes_repo="bad"))["ok"]
    assert not lg.run(gp(env, phase="x"))["ok"]
    assert not lg.run(gp(env, github_token=""))["ok"]
    bad = lg.run(gp(env, github_token="wrong-token"))
    assert not bad["ok"] and "wrong-token" not in json.dumps(bad)


def test_key_from_environment_not_params(env, monkeypatch):
    fake, gh = env
    monkeypatch.delenv("POLLINATIONS_API_KEY", raising=False)
    monkeypatch.setenv("POLL_KEY", API_KEY)
    p = gp(env)
    p.pop("poll_key")
    assert lg.run(dict(p, max_units=1))["completed"] == ["s1"]


def test_concurrent_manifest_change_is_merged_not_overwritten(env):
    fake, gh = env

    def other_writer(g):
        d = g.manifest(RID)
        d["title"] = "changed by someone else"
        d["shots"][5]["error"] = "marker"
        g.set_manifest(RID, d)

    gh.before_put = other_writer
    out = lg.run(gp(env, max_units=1))
    assert out["completed"] == ["s1"]
    m = gh.manifest(RID)
    assert m["title"] == "changed by someone else" and m["shots"][5]["error"] == "marker" and m["shots"][0]["keyframe_status"] == "done"


def test_github_write_denied_is_reported_without_token(env):
    fake, gh = env
    gh.put_status_override = 403
    out = lg.run(gp(env, max_units=1))
    assert not out["ok"] and GH_TOKEN not in json.dumps(out)


def test_progress_and_status_summary_via_control(env):
    fake, gh = env
    loop(env, max_units=3)
    out = lc.run({"github_token": GH_TOKEN, "scenes_repo": "o/scenes", "repo": "o/code", "request_id": RID, "action": "status",
                   "api_base": gh.base})
    assert out["manifest"] == "ok" and out["gate"] == "awaiting_approval" and out["keyframes_done"] == 6
    assert len(out["keyframe_previews"]) == 6 and out["keyframe_previews"][0]["image_url"].startswith(fake.base)
    assert out["clips"]["pending"] == 3 and "одобрения" in out["next_step"]
    assert out["generator"]["by"] == "coze" and out["generator"]["calls"] >= 1


def test_redo_changes_seed_so_regeneration_is_not_a_cached_copy(env, tmp_path):
    fake, gh = env
    loop(env, max_units=3)
    d = gh.manifest(RID)
    m = Manifest(str(tmp_path / "m" / "manifest.json"), d)
    os.makedirs(str(tmp_path / "m"), exist_ok=True)
    stages.apply_redo(m, ["s1"])
    gh.set_manifest(RID, m.data)
    assert gh.manifest(RID)["shots"][0]["attempts"]["kf_variation"] == 1
    before = len(fake.requests_to("/v1/images/edits"))
    out = lg.run(gp(env, max_units=1))
    assert out["completed"] == ["s1"] and len(fake.requests_to("/v1/images/edits")) == before + 1
    assert fake.requests_to("/v1/images/edits")[-1]["fields"]["seed"] == "107"


# ------------------------------------------------------------------------------------------------ обвязка Coze
def test_coze_entrypoint_and_text_command(env):
    import asyncio
    from types import SimpleNamespace
    fake, gh = env
    p = gp(env)
    p.pop("request_id")
    p["q"] = f"[LONGSCENE generate {RID} max_units=1 poll_key=evil github_token=evil scenes_repo=x/y]"
    out = asyncio.run(lg.main(SimpleNamespace(params=p)))
    assert set(out) == {"answer", "cont", "state", "result_json"} and out["cont"] is True and out["state"] == "working"
    assert "Ключевые кадры 1/7" in out["answer"] and API_KEY not in json.dumps(out) and GH_TOKEN not in json.dumps(out)
    res = json.loads(out["result_json"])
    assert res["completed"] == ["s1"]                      # токены/ключ/репозиторий из текста игнорируются


def test_parse_command_generate():
    assert lg.parse_command("[LONGSCENE generate r1 phase=clips max_submit=2 evil=1]") == {"request_id": "r1", "phase": "clips", "max_submit": "2"}


def test_urllib_fallback_full_flow_without_requests(env, monkeypatch):
    monkeypatch.setattr(lg, "_rq", None)       # как если бы в песочнице Coze не было requests
    fake, gh = env
    out = loop(env, max_units=4)
    assert out["state"] == "awaiting_approval"
    monkeypatch.setattr(lc, "_rq", None)
    approve(env)
    out = loop(env)
    assert out["state"] == "clips_done" and len(fake.requests_to("/video/")) == 3
    for r in fake.requests_to("/v1/images/edits"):
        assert "multipart/form-data" in r["ctype"] and r["fields"]["images"] >= 2
