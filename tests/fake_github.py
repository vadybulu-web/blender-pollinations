"""Фейковый GitHub contents API (для coze/longscene_generate.py и longscene_control.py): GET/PUT файлов с sha."""

import base64
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import unquote, urlparse

GH_TOKEN = "ghp_" + "Q" * 30


class FakeGitHubContents:
    def __init__(self, token: str = GH_TOKEN):
        self.token = token
        self.files: Dict[str, bytes] = {}
        self.log: List[Dict[str, Any]] = []
        self.lock = threading.Lock()
        self.before_put: Optional[Callable[["FakeGitHubContents"], None]] = None   # хук: сымитировать параллельную запись
        self.put_status_override: Optional[int] = None
        self.commits: List[str] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code: int, body: bytes = b"", ctype: str = "application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _path(self) -> Optional[str]:
                parsed = urlparse(self.path)
                marker = "/contents/"
                if marker not in parsed.path:
                    return None
                return unquote(parsed.path.split(marker, 1)[1])

            @staticmethod
            def sha_of(data: bytes) -> str:
                return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()

            def _auth_ok(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {outer.token}":
                    self._send(401, b'{"message":"Bad credentials"}')
                    return False
                return True

            def do_GET(self):
                outer.log.append({"method": "GET", "path": self.path})
                if not self._auth_ok():
                    return
                rel = self._path()
                data = outer.files.get(rel) if rel else None
                if data is None:
                    return self._send(404, b'{"message":"Not Found"}')
                if "raw" in self.headers.get("Accept", ""):
                    return self._send(200, data, "application/octet-stream")
                body = {"name": rel.rsplit("/", 1)[-1], "path": rel, "sha": self.sha_of(data), "encoding": "base64",
                        "content": base64.encodebytes(data).decode()}
                self._send(200, json.dumps(body).encode())

            def do_PUT(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.log.append({"method": "PUT", "path": self.path, "message": body.get("message")})
                if not self._auth_ok():
                    return
                if outer.put_status_override:
                    return self._send(outer.put_status_override, b'{"message":"forced"}')
                if outer.before_put:
                    hook, outer.before_put = outer.before_put, None
                    hook(outer)
                rel = self._path()
                cur = outer.files.get(rel)
                if cur is not None and body.get("sha") != self.sha_of(cur):
                    return self._send(409, b'{"message":"sha does not match"}')
                if cur is None and body.get("sha"):
                    return self._send(422, b'{"message":"sha for missing file"}')
                data = base64.b64decode(body["content"])
                outer.files[rel] = data
                outer.commits.append(body.get("message", ""))
                self._send(200, json.dumps({"content": {"sha": self.sha_of(data), "path": rel}}).encode())

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    # --- helpers
    def put(self, rel: str, data: bytes) -> None:
        self.files[rel] = data

    def manifest(self, rid: str) -> Dict[str, Any]:
        return json.loads(self.files[f"results/{rid}/manifest.json"].decode("utf-8"))

    def set_manifest(self, rid: str, data: Dict[str, Any]) -> None:
        self.files[f"results/{rid}/manifest.json"] = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
