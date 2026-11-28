import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import trigger_render


class FakeGitHub:
    """Мини-имитация GitHub REST: dispatches -> runs -> run -> artifacts."""

    def __init__(self):
        self.dispatch_bodies = []
        self.auth = []
        self.run_polls = 0
        self.runs_visible_after = 1   # сколько раз список runs отдаётся пустым
        self.runs_calls = 0
        self.final = "success"
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=None):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                data = json.dumps(body).encode() if body is not None else b""
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                outer.auth.append(self.headers.get("Authorization"))
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/dispatches"):
                    outer.dispatch_bodies.append((self.path, body))
                    return self._send(204)
                self._send(404, {})

            def do_GET(self):
                outer.auth.append(self.headers.get("Authorization"))
                if "/workflows/" in self.path and "/runs" in self.path:
                    outer.runs_calls += 1
                    rid = outer.dispatch_bodies[-1][1]["inputs"]["request_id"]
                    runs = [] if outer.runs_calls <= outer.runs_visible_after else [
                        {"id": 4242, "display_title": f"Render {rid}", "status": "queued", "html_url": "https://x/run/4242"},
                        {"id": 1, "display_title": "Render other", "status": "completed"}]
                    return self._send(200, {"workflow_runs": runs})
                if self.path.endswith("/artifacts"):
                    return self._send(200, {"artifacts": [{"name": "blender-render-x", "id": 9, "size_in_bytes": 123,
                                                           "archive_download_url": "https://api/zip"}]})
                if "/actions/runs/4242" in self.path:
                    outer.run_polls += 1
                    done = outer.run_polls >= 2
                    return self._send(200, {"id": 4242, "html_url": "https://x/run/4242",
                                            "status": "completed" if done else "in_progress",
                                            "conclusion": outer.final if done else None})
                self._send(404, {})

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()


@pytest.fixture()
def gh():
    g = FakeGitHub()
    yield g
    g.stop()


def base(gh, **kw):
    p = {"github_token": "TESTTOKEN", "repo": "me/blender-pollinations", "api_base": gh.url, "prompt": "anime",
         "find_delay": 0.01, "poll_interval": 0.01, "wait_seconds": 5}
    p.update(kw)
    return p


def test_trigger_dispatch_body_and_run_lookup(gh):
    out = trigger_render.main(base(gh, scenes_repo="me/blender-scenes", scene_file="a.blend", frame_end=3,
                                   stylize=True, push_results=True, request_id="req-1", empty=""))
    path, body = gh.dispatch_bodies[0]
    assert path == "/repos/me/blender-pollinations/actions/workflows/blender-ai-render.yml/dispatches"
    assert body["ref"] == "main"
    assert body["inputs"] == {"request_id": "req-1", "scenes_repo": "me/blender-scenes", "scene_file": "a.blend",
                              "prompt": "anime", "frame_end": "3", "stylize": "true", "push_results": "true"}
    assert all(isinstance(v, str) for v in body["inputs"].values())
    assert set(gh.auth) == {"Bearer TESTTOKEN"}
    assert out["ok"] and out["run_id"] == 4242 and out["status"] == "queued" and out["run_url"] == "https://x/run/4242"


def test_status_until_completed_returns_links(gh):
    p = base(gh, scenes_repo="me/blender-scenes", push_results=True, request_id="req-2")
    trigger_render.main(dict(p, action="trigger"))
    st = trigger_render.main(dict(p, action="status", run_id=4242))
    assert st["status"] == "in_progress"
    st = trigger_render.main(dict(p, action="status", run_id=4242))
    assert st["status"] == "completed" and st["ok"] and st["conclusion"] == "success"
    assert st["results_url"] == "https://github.com/me/blender-scenes/tree/main/results/req-2"
    assert st["video_api_url"].endswith("/repos/me/blender-scenes/contents/results/req-2/video.mp4?ref=main")
    assert st["artifacts"][0]["name"] == "blender-render-x"


def test_run_mode_polls_to_completion(gh):
    out = trigger_render.main(base(gh, action="run", request_id="req-3"))
    assert out["status"] == "completed" and out["ok"] and out["artifacts"]


def test_failed_run_reports_not_ok(gh):
    gh.final = "failure"
    out = trigger_render.main(base(gh, action="run", request_id="req-4"))
    assert out["status"] == "completed" and out["ok"] is False and "failure" in out["message"]


def test_errors_are_clear_and_do_not_leak_token(gh):
    out = trigger_render.main({"github_token": "", "repo": "a/b", "prompt": "x"})
    assert out["ok"] is False and "github_token" in out["error"]
    out = trigger_render.main(base(gh, repo="bad repo"))
    assert out["ok"] is False
    out = trigger_render.main(base(gh, prompt=""))
    assert out["ok"] is False and "prompt" in out["error"]
    out = trigger_render.main(base(gh, request_id="bad id!"))
    assert out["ok"] is False
    out = trigger_render.main(base(gh, repo="me/missing", api_base="http://127.0.0.1:1"))
    assert out["ok"] is False and "TESTTOKEN" not in json.dumps(out)


def test_generated_request_id_matches_workflow_rule(gh):
    out = trigger_render.main(base(gh))
    import re
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,64}", out["request_id"])
