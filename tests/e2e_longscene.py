"""E2E без интернета: пример на 36 кадров (3:00) через шаги workflow long-scene.yml. Настоящий ffmpeg/ffprobe, фейковые Pollinations и GitHub.

Режимы:
  actions — генерация в Actions (секрет-ключ, стадии keyframes/all), как раньше;
  coze    — генерация в Coze-ноде coze/longscene_generate.py (ключ только у неё), Actions делает plan и assemble БЕЗ ключа;
  both    — оба (по умолчанию).
Запуск:  python tests/e2e_longscene.py [actions|coze|both]
Фейковый «wan-2.2-fast» отдаёт 854x480 @16 fps — допущение; реальный формат проверяется только пилотом с живым ключом.
"""

import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "coze"))

import longscene_control as lc  # noqa: E402
import longscene_generate as lg  # noqa: E402
from fake_github import GH_TOKEN, FakeGitHubContents  # noqa: E402
from longscene import media  # noqa: E402
from longscene_fake import API_KEY, FakePollinations, make_png  # noqa: E402
from longscene_workflow_sim import Sim  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RID = "mira-1"


def new_env(tmp):
    fake = FakePollinations(image_size=(1024, 576), video_size=(854, 480), video_seconds=5.0, polls_needed=2).start()
    sim = Sim(tmp, fake.base)
    example = os.path.join(ROOT, "longscene", "examples", "shots_example_3min.json")
    sim.seed_file("scripts/mira/shots.json", open(example, "rb").read())
    sim.seed_file("scripts/mira/refs/mira.png", make_png(256, 144, "mira"))
    sim.seed_file("scripts/mira/refs/style.png", make_png(256, 144, "style"))
    sim.seed_commit()
    return fake, sim


def verify(sim, fake, label, expect_video_requests=12):
    res = sim.clone_results()
    base = os.path.join(res, "results", RID)
    manifest = json.load(open(os.path.join(base, "manifest.json")))
    final = os.path.join(base, manifest["assembly"]["output"])
    info = media.probe(final)
    summary = {
        "mode": label,
        "shots": len(manifest["shots"]), "ai_video": sum(1 for s in manifest["shots"] if s["mode"] == "ai_video"),
        "all_done": all(s["status"] == "done" for s in manifest["shots"]),
        "video_requests": len([r for r in fake.requests_to("/video/") if r["path"] != "/video/models"]), "image_requests": len(fake.requests_to("/v1/images")),
        "final": {"duration_s": round(info["duration"], 3), "size": f"{info['width']}x{info['height']}", "fps": round(info["fps"], 2),
                  "codec": info["codec"], "mb": round(info["size"] / 1e6, 1)},
        "cost_spent_pollen": round(sum(s["cost"]["keyframe"] + s["cost"]["clip"] for s in manifest["shots"]), 3),
    }
    assert summary["shots"] == 36 and summary["ai_video"] == 12 and summary["all_done"], summary
    assert summary["video_requests"] == expect_video_requests and summary["image_requests"] == 36, summary
    assert abs(info["duration"] - 180.0) < 0.2, info
    assert (info["width"], info["height"]) == (832, 480)
    assert API_KEY not in open(os.path.join(base, "manifest.json")).read()
    keep = os.environ.get("LONGSCENE_E2E_KEEP")
    if keep:
        os.makedirs(keep, exist_ok=True)
        shutil.copy(final, os.path.join(keep, f"final_{label}.mp4"))
        shutil.copy(os.path.join(base, "manifest.json"), os.path.join(keep, f"manifest_{label}.json"))
    shutil.rmtree(res, ignore_errors=True)
    return summary


def e2e_actions(tmp):
    fake, sim = new_env(tmp)
    t0 = time.time()
    try:
        sim.dispatch(sim.new_job(), "plan", request_id=RID, shots_path="scripts/mira/shots.json")
        sim.dispatch(sim.new_job(), "keyframes", request_id=RID, shots_path="scripts/mira/shots.json")
        sim.dispatch(sim.new_job(), "clips", request_id=RID, expect_run_ok=False)   # ворота: без approve нельзя
        sim.dispatch(sim.new_job(), "all", request_id=RID, approve=True)
        out = verify(sim, fake, "actions")
        out["wall_seconds"] = round(time.time() - t0, 1)
        return out
    finally:
        fake.stop()


def e2e_coze(tmp):
    fake, sim = new_env(tmp)
    gh = FakeGitHubContents()
    t0 = time.time()
    calls = {"keyframes": 0, "clips": 0}
    try:
        # 1) Actions: только plan (без ключа)
        sim.dispatch(sim.new_job(), "plan", request_id=RID, shots_path="scripts/mira/shots.json", generate=False, has_key=False)
        res = sim.clone_results()
        base = os.path.join(res, "results", RID)
        for dp, _, fns in os.walk(base):
            for fn in fns:
                full = os.path.join(dp, fn)
                gh.put(("results/" + RID + "/" + os.path.relpath(full, base)).replace(os.sep, "/"), open(full, "rb").read())
        shutil.rmtree(res, ignore_errors=True)

        # 2) Coze: ключевые кадры циклом, ворота, клипы циклом (ключ только здесь)
        def gparams(**kw):
            p = {"github_token": GH_TOKEN, "scenes_repo": "me/blender-scenes", "request_id": RID, "poll_key": API_KEY, "api_base": fake.base,
                 "media_base": fake.base, "github_api_base": gh.base, "time_budget_s": 40, "poll_interval": 0.05}
            p.update(kw)
            return p

        def loop(**kw):
            for _ in range(60):
                out = lg.run(gparams(**kw))
                assert out["ok"], out
                calls[out["phase"]] += 1
                if not out["continue"]:
                    return out
            raise AssertionError("цикл генерации не завершился")

        out = loop(max_units=6)
        assert out["state"] == "awaiting_approval", out
        denied = lg.run(gparams(phase="clips"))
        assert denied["state"] == "gate_waiting" and not fake.requests_to("/video/")
        ap = lc.run({"github_token": GH_TOKEN, "scenes_repo": "me/blender-scenes", "repo": "me/code", "request_id": RID, "action": "approve",
                      "mode": "coze", "api_base": gh.base})
        assert ap["ok"], ap
        out = loop(max_submit=4, max_inflight=4)
        assert out["state"] == "clips_done", out

        # 3) вернуть manifest в «приватный репозиторий» (в реальности он там и лежит) и собрать в Actions БЕЗ ключа
        sim.seed_pull()
        sim.seed_file(f"results/{RID}/manifest.json", gh.files[f"results/{RID}/manifest.json"])
        sim.seed_commit("coze generation state")
        sim.dispatch(sim.new_job(), "assemble", request_id=RID, generate=False, has_key=False)
        out = verify(sim, fake, "coze")
        out["coze_calls"] = calls
        out["wall_seconds"] = round(time.time() - t0, 1)
        return out
    finally:
        fake.stop()
        gh.stop()


def main() -> int:
    which = sys.argv[1] if len(sys.argv) > 1 else "both"
    results = []
    for name, fn in (("actions", e2e_actions), ("coze", e2e_coze)):
        if which in (name, "both"):
            tmp = tempfile.mkdtemp(prefix=f"longscene-e2e-{name}-")
            try:
                results.append(fn(tmp))
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    print(json.dumps(results, indent=2, ensure_ascii=False))
    print("E2E OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
