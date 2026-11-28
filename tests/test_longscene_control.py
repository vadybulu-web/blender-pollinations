"""Тесты coze/longscene_control.py на фейковом GitHub API (локальный HTTP-сервер)."""

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "coze"))
import longscene_control as lc  # noqa: E402

TOKEN = "ghp_" + "A" * 30
STOKEN = "github_pat_" + "B" * 30


class FakeGitHub:
    def __init__(self):
        self.dispatches = []
        self.requests = []
        self.manifest = None
        self.runs = []
        self.dispatch_status = 204
        self.runs_status = 200
        self.manifest_status = None
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=b"", ctype="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.requests.append(("POST", self.path, self.headers.get("Authorization")))
                if self.path.endswith("/dispatches"):
                    if outer.dispatch_status == 204:
                        outer.dispatches.append((self.path, body))
                        # как GitHub: запуск появляется с заголовком из run-name
                        i = body["inputs"]
                        outer.runs.insert(0, {"id": 100 + len(outer.dispatches), "status": "queued", "conclusion": None,
                                              "display_title": f"LongScene {i['request_id']} [{i['stage']}]",
                                              "html_url": "https://github.com/o/r/actions/runs/1", "created_at": "2026-11-28T00:00:00Z"})
                        return self._send(204)
                    return self._send(outer.dispatch_status, b'{"message":"nope"}')
                self._send(404)

            def do_GET(self):
                outer.requests.append(("GET", self.path, self.headers.get("Authorization")))
                path = self.path.split("?")[0]
                if path.endswith("/runs"):
                    if outer.runs_status != 200:
                        return self._send(outer.runs_status, b"{}")
                    return self._send(200, json.dumps({"workflow_runs": outer.runs}).encode())
                if "/contents/results/" in path:
                    if outer.manifest_status:
                        return self._send(outer.manifest_status, b"{}")
                    if outer.manifest is None:
                        return self._send(404, b'{"message":"Not Found"}')
                    assert "raw" in self.headers.get("Accept", "")
                    return self._send(200, json.dumps(outer.manifest).encode())
                self._send(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()


@pytest.fixture()
def gh():
    g = FakeGitHub()
    yield g
    g.stop()


def params(gh, **kw):
    p = {"github_token": TOKEN, "repo": "o/code", "scenes_repo": "o/scenes", "request_id": "mira-1",
         "shots_path": "scripts/mira/shots.json", "api_base": gh.base, "find_delay": 0.01}
    p.update(kw)
    return p


def make_manifest(statuses, gate="pending", assembly=None):
    shots = []
    for i, st in enumerate(statuses):
        kf = st != "pending"
        shots.append({"id": f"s{i+1:02d}", "mode": "ai_video" if i % 3 == 0 else "kenburns", "status": st,
                      "keyframe_status": "done" if kf else "pending", "keyframe_prompt": f"p{i}",
                      "files": {"keyframe": f"keyframes/s{i+1:02d}.png"} if kf else {},
                      "urls": {"keyframe": f"https://media.example/{i}"} if kf else {},
                      "cost": {"keyframe": 0.005 if kf else 0, "clip": 0.05 if st == "done" and i % 3 == 0 else 0},
                      "attempts": {"clip": 1}, "error": "boom" if st in ("failed", "flagged") else None})
    return {"shots": shots, "gate": {"keyframes": gate}, "assembly": assembly or {"status": "pending"}, "updated": "t"}


def test_start_dispatches_all_with_no_approve(gh):
    out = lc.run(params(gh, action="start"))
    assert out["ok"] and out["stage"] == "all" and out["run"]["found"]
    path, body = gh.dispatches[0]
    assert path.endswith("/repos/o/code/actions/workflows/long-scene.yml/dispatches")
    assert body["ref"] == "main"
    i = body["inputs"]
    assert i["approve"] == "false" and i["stage"] == "all" and i["request_id"] == "mira-1" and i["push_results"] == "true"
    assert i["scenes_repo"] == "o/scenes" and all(isinstance(v, str) for v in i.values())
    assert out["run"]["title"].startswith("LongScene mira-1 ")
    assert TOKEN not in json.dumps(out)


def test_start_plan_only_and_validation(gh):
    assert lc.run(params(gh, action="start", stage="plan"))["stage"] == "plan"
    for bad in ({"stage": "evil"}, {"request_id": "a b"}, {"repo": "nope"}, {"shots_path": "../x"}, {"shots_path": "/etc/x"},
                {"audio_path": "a;b"}, {"shots_path": ""}):
        n = len(gh.dispatches)
        out = lc.run(params(gh, action="start", **bad))
        assert not out["ok"], bad
        assert len(gh.dispatches) == n


def test_approve_sets_flag_and_no_shots_path_needed(gh):
    p = params(gh, action="approve")
    p.pop("shots_path")
    out = lc.run(p)
    assert out["ok"]
    assert gh.dispatches[-1][1]["inputs"]["approve"] == "true"
    assert gh.dispatches[-1][1]["inputs"]["stage"] == "all"


def test_redo_requires_ids_and_does_not_approve(gh):
    assert not lc.run(params(gh, action="redo"))["ok"]
    out = lc.run(params(gh, action="redo", redo_shots="s05,s09"))
    i = gh.dispatches[-1][1]["inputs"]
    assert out["ok"] and i["stage"] == "keyframes" and i["approve"] == "false" and i["redo_shots"] == "s05,s09"
    assert not lc.run(params(gh, action="redo", redo_shots="s05;rm"))["ok"]


def test_dispatch_error_redacts_token(gh):
    gh.dispatch_status = 403
    out = lc.run(params(gh, action="start"))
    assert not out["ok"] and "403" in out["error"] and TOKEN not in json.dumps(out)


def test_status_not_found_and_run_info(gh):
    gh.runs = [{"id": 5, "status": "in_progress", "conclusion": None, "display_title": "LongScene mira-1 [all]", "html_url": "u"},
               {"id": 4, "status": "completed", "conclusion": "success", "display_title": "LongScene other [all]", "html_url": "u2"}]
    out = lc.run(params(gh, action="status"))
    assert out["ok"] and out["manifest"] == "not_found" and out["run"]["run_id"] == 5 and out["run"]["status"] == "in_progress"


def test_status_gate_waiting(gh):
    gh.manifest = make_manifest(["keyframe_done"] * 36, "awaiting_approval")
    for sh in gh.manifest["shots"]:
        sh["status"] = "pending"
    out = lc.run(params(gh, action="status", preview_limit=5))
    assert out["manifest"] == "ok" and out["total_shots"] == 36 and out["keyframes_done"] == 36
    assert out["gate"] == "awaiting_approval" and out["pending"] == 36
    assert len(out["keyframe_previews"]) == 5 and out["keyframe_previews"][0]["image_url"].startswith("https://media.example/")
    assert out["keyframe_previews"][0]["repo_link"].endswith("/results/mira-1/keyframes/s01.png")
    assert "одобрения" in out["next_step"]


def test_status_problems_and_done(gh):
    gh.manifest = make_manifest(["done", "done", "failed", "flagged", "pending"], gate="approved")
    out = lc.run(params(gh, action="status"))
    assert (out["done"], out["failed"], out["flagged"], out["pending"]) == (2, 1, 1, 1)
    assert [p["id"] for p in out["problems"]] == ["s03", "s04"] and out["cost_spent"] > 0
    assert out["final_video"] is None
    gh.manifest = make_manifest(["done"] * 3, "approved", {"status": "done", "output": "final/x.mp4", "duration": 15.0})
    out = lc.run(params(gh, action="status"))
    assert out["final_video"].endswith("/results/mira-1/final/x.mp4") and out["final_duration_s"] == 15.0
    assert out["next_step"].startswith("готово")


def test_status_uses_scenes_token_for_manifest(gh):
    gh.manifest = make_manifest(["done"])
    lc.run(params(gh, action="status", scenes_token=STOKEN))
    contents = [r for r in gh.requests if "/contents/" in r[1]]
    assert contents and contents[0][2] == f"Bearer {STOKEN}"
    runs = [r for r in gh.requests if r[1].split("?")[0].endswith("/runs")]
    assert runs[0][2] == f"Bearer {TOKEN}"


def test_status_only_scenes_token(gh):
    gh.manifest = make_manifest(["done"])
    p = params(gh, action="status", scenes_token=STOKEN, github_token="")
    out = lc.run(p)
    assert out["ok"] and out["manifest"] == "ok" and "run" not in out


def test_status_errors(gh):
    gh.manifest_status = 403
    out = lc.run(params(gh, action="status"))
    assert not out["ok"] and "403" in out["error"] and TOKEN not in json.dumps(out)
    gh.manifest_status = None
    gh.runs_status = 404
    out = lc.run(params(gh, action="status"))     # нет доступа к запускам не мешает прочитать manifest
    assert out["ok"] and out["run"]["found"] is False and "404" in out["run"]["error"] and out["manifest"] == "not_found"


def test_missing_token_and_bad_action(gh):
    assert not lc.run(params(gh, action="start", github_token=""))["ok"]
    assert not lc.run(params(gh, action="explode"))["ok"]


def test_network_error_is_clean():
    out = lc.run({"github_token": TOKEN, "action": "status", "repo": "o/code", "scenes_repo": "o/scenes", "request_id": "r",
                   "api_base": "http://127.0.0.1:9"})
    assert not out["ok"] and TOKEN not in json.dumps(out)


def test_coze_entrypoint_parses_text_command_and_ignores_secrets_in_text(gh):
    args = SimpleNamespace(params=dict(github_token=TOKEN, repo="o/code", scenes_repo="o/scenes", api_base=gh.base, find_delay=0.01,
                                       q="[LONGSCENE start mira-1 scripts/mira/shots.json mode=coze github_token=evil repo=x/y]"))
    out = asyncio.run(lc.main(args))
    assert set(out) == {"answer", "state", "result_json"} and out["state"] == "start"
    res = json.loads(out["result_json"])
    assert res["ok"] and res["stage"] == "plan" and res["mode"] == "coze"
    path, body = gh.dispatches[-1]
    assert "/repos/o/code/" in path and body["inputs"]["request_id"] == "mira-1" and body["inputs"]["shots_path"] == "scripts/mira/shots.json"
    assert TOKEN not in json.dumps(out)


def test_parse_command_variants():
    pc = lc.parse_command
    assert pc("blah [LONGSCENE redo r-2 s05,s09] bye") == {"action": "redo", "request_id": "r-2", "redo_shots": "s05,s09"}
    assert pc("[longscene STATUS r-3 preview_limit=3]") == {"action": "status", "request_id": "r-3", "preview_limit": "3"}
    assert pc("[LONGSCENE approve r github_token=zzz poll_key=zzz]") == {"action": "approve", "request_id": "r"}
    assert pc("no command") == {}


def test_urllib_fallback_when_requests_missing(gh, monkeypatch):
    monkeypatch.setattr(lc, "_rq", None)
    gh.manifest = make_manifest(["done", "done"], gate="approved")
    out = lc.run(params(gh, action="status"))
    assert out["ok"] and out["manifest"] == "ok" and out["done"] == 2
    assert lc.run(params(gh, action="start"))["ok"] and gh.dispatches


def test_call_time_budget(gh):
    import time
    t = time.time()
    lc.run(params(gh, action="start"))
    assert time.time() - t < 5


# ------------------------------------------------------------------ режим coze (генерация в Coze, Actions без ключа)
def test_actions_mode_dispatch_has_generate_true(gh):
    lc.run(params(gh, action="start"))
    assert gh.dispatches[-1][1]["inputs"]["generate"] == "true"


def test_coze_mode_start_is_plan_only_without_key(gh):
    out = lc.run(params(gh, action="start", mode="coze"))
    i = gh.dispatches[-1][1]["inputs"]
    assert out["ok"] and out["stage"] == "plan" and i["stage"] == "plan" and i["generate"] == "false" and i["approve"] == "false"
    assert "longscene_generate" in out["message"]


def test_coze_mode_redo_only_resets_in_actions(gh):
    out = lc.run(params(gh, action="redo", mode="coze", redo_shots="s05"))
    i = gh.dispatches[-1][1]["inputs"]
    assert out["ok"] and i["stage"] == "plan" and i["generate"] == "false" and i["redo_shots"] == "s05" and i["approve"] == "false"


def test_assemble_action_never_enables_generation(gh):
    for mode in ("actions", "coze"):
        out = lc.run(params(gh, action="assemble", mode=mode, audio_path="music/a.mp3", allow_fallback="true"))
        i = gh.dispatches[-1][1]["inputs"]
        assert out["ok"] and i["stage"] == "assemble" and i["generate"] == "false" and i["approve"] == "false"
        assert i["audio_path"] == "music/a.mp3" and i["allow_fallback"] == "true"


def test_bad_mode_rejected(gh):
    assert not lc.run(params(gh, action="start", mode="evil"))["ok"]


def test_next_step_variants():
    ns = lc._next_step
    ready = {"shots": [{"mode": "ai_video", "clip_status": "generated", "keyframe_status": "done"}], "gate": {"keyframes": "approved"}}
    assert "assemble" in ns({}, 1, ready)
    waiting = {"shots": [{"mode": "ai_video", "clip_status": "submitted", "keyframe_status": "done"}], "gate": {"keyframes": "approved"}}
    assert "генерир" in ns({}, 1, waiting)
    nokf = {"shots": [{"mode": "kenburns", "keyframe_status": "pending"}], "gate": {"keyframes": "pending"}}
    assert "longscene_generate" in ns({}, 1, nokf)
