"""Фейковый Pollinations для тестов longscene (без интернета и без ключа).

Эмулирует: POST /v1/images/edits (multipart), POST /v1/images/generations, POST /upload (+GET /media/<id>),
GET /video/<prompt> с Prefer: respond-async -> 202, GET /v1/jobs/<id>, GET /v1/jobs/<id>/result.
Умеет ломаться по сценарию: 429 с Retry-After, упавшая задача, слишком короткий клип, истёкшая задача (404).
Запросы пишутся в FakePollinations.log для проверок.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import subprocess
import tempfile
import threading
import zlib
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

API_KEY = "test-key-123456"


def make_png(width: int, height: int, seed_text: str) -> bytes:
    h = hashlib.sha1(seed_text.encode()).digest()
    base = (h[0] | 0x40, h[1] | 0x40, h[2] | 0x40)
    inv = tuple(255 - c for c in base)
    stripe = 64
    rows = []
    for y in range(height):
        shade = y * 60 // max(1, height)
        a = bytes(min(255, c + shade) for c in base)
        b = bytes(max(0, c - shade) for c in inv)
        row = bytearray([0])
        x = 0
        k = 0
        while x < width:
            n = min(stripe, width - x)
            row += (a if k % 2 == 0 else b) * n
            x += n
            k += 1
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 3)) + chunk(b"IEND", b""))


_mp4_cache: Dict[Tuple[int, int, float, int], bytes] = {}
_mp4_lock = threading.Lock()


def make_mp4(width: int, height: int, duration: float, fps: int = 16) -> bytes:
    key = (width, height, duration, fps)
    with _mp4_lock:
        if key not in _mp4_cache:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "v.mp4")
                subprocess.run(
                    ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}:duration={duration}",
                     "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-movflags", "+faststart", path],
                    capture_output=True, check=True)
                with open(path, "rb") as fh:
                    _mp4_cache[key] = fh.read()
        return _mp4_cache[key]


class FakePollinations:
    def __init__(self, image_size: Tuple[int, int] = (832, 480), video_size: Tuple[int, int] = (854, 480),
                 video_seconds: float = 5.0, polls_needed: int = 2):
        self.image_size = image_size
        self.video_size = video_size
        self.video_seconds = video_seconds
        self.polls_needed = polls_needed
        self.log: List[Dict[str, Any]] = []
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.media: Dict[str, bytes] = {}
        self.lock = threading.Lock()
        # сценарии сбоев
        self.rate_limit_next = 0               # сколько ближайших запросов (любых) ответить 429 Retry-After: 0
        self.fail_job_once: set = set()        # подстроки prompt: первая задача падает (failed)
        self.short_clip_until_variation: set = set()  # подстроки prompt: без "(variation" клип 2 с
        self.short_always: set = set()         # подстроки prompt: клип всегда слишком короткий (QC не проходит)
        self.always_fail: set = set()          # подстроки prompt: задачи падают всегда
        self.expire_jobs_once = False          # первый опрос любого job -> 404
        self.fatal_401 = False
        self.image_failures = 0                # столько запросов картинок подряд -> 502
        self.result_url_mode = "media"         # статус успешной задачи: "media" (result_url публичный) | "api" (URL API, нужен ключ) | "keyed" (url с key=) | "none"
        self.image_link_header = False         # ответ картинок с Link: <media-url>; rel="enclosure"
        self.video_failures = 0                # столько ближайших отправок видео -> 502
        self._failed_once: set = set()
        self.port = 0
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.api_calls = 0

    # ------------------------------------------------------------ helpers for tests
    def requests_to(self, prefix: str) -> List[Dict[str, Any]]:
        return [r for r in self.log if r["path"].startswith(prefix)]

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "FakePollinations":
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, code: int, body: bytes = b"", ctype: str = "application/json", headers: Optional[Dict[str, str]] = None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code: int, obj: Any, headers: Optional[Dict[str, str]] = None):
                self._send(code, json.dumps(obj).encode(), headers=headers)

            def _common(self, method: str) -> Optional[Dict[str, Any]]:
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                entry = {"method": method, "path": parsed.path, "query": {k: v[0] for k, v in parse_qs(parsed.query).items()},
                         "auth": self.headers.get("Authorization"), "prefer": self.headers.get("Prefer"),
                         "ctype": self.headers.get("Content-Type", ""), "body": body}
                with outer.lock:
                    outer.log.append(entry)
                if parsed.path.startswith("/media/"):
                    return entry
                if outer.fatal_401 or entry["auth"] != f"Bearer {API_KEY}":
                    if not parsed.path.startswith("/media/"):
                        self._json(401, {"success": False, "error": {"message": "A valid API key is required", "code": "UNAUTHORIZED"}})
                        return None
                if "key" in entry["query"]:
                    self._json(400, {"error": "key must not be sent in the URL"})
                    return None
                with outer.lock:
                    if outer.rate_limit_next > 0:
                        outer.rate_limit_next -= 1
                        self._json(429, {"error": "slow down"}, headers={"Retry-After": "0"})
                        return None
                return entry

            def do_GET(self):
                e = self._common("GET")
                if e is None:
                    return
                path = e["path"]
                if path.startswith("/media/"):
                    data = outer.media.get(path.rsplit("/", 1)[1])
                    return self._send(200, data, "video/mp4" if data[4:8] == b"ftyp" else "image/png") if data else self._json(404, {})
                if path.startswith("/video/"):
                    return self._video(e)
                if path.startswith("/v1/jobs/"):
                    return self._jobs(e)
                self._json(404, {"error": "not found"})

            def do_POST(self):
                e = self._common("POST")
                if e is None:
                    return
                path = e["path"]
                if path == "/upload":
                    msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + e["ctype"].encode() + b"\r\n\r\n" + e["body"])
                    data = next((p.get_payload(decode=True) for p in msg.iter_parts() if p.get_param("name", header="content-disposition") == "file"), b"")
                    mid = hashlib.sha1(data + str(len(outer.media)).encode()).hexdigest()[:16]
                    outer.media[mid] = data
                    return self._json(200, {"id": mid, "url": f"{outer.base}/media/{mid}", "contentType": "image/png"})
                if path in ("/v1/images/edits", "/v1/images/generations"):
                    return self._images(e)
                self._json(404, {"error": "not found"})

            def _images(self, e: Dict[str, Any]):
                with outer.lock:
                    if outer.image_failures > 0:
                        outer.image_failures -= 1
                        return self._json(502, {"error": "upstream"})
                if e["path"].endswith("/edits"):
                    msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + e["ctype"].encode() + b"\r\n\r\n" + e["body"])
                    fields: Dict[str, Any] = {"images": 0}
                    for part in msg.iter_parts():
                        name = part.get_param("name", header="content-disposition")
                        if name == "image":
                            fields["images"] += 1
                        else:
                            fields[name] = part.get_payload(decode=True).decode()
                    e["fields"] = fields
                    prompt = fields.get("prompt", "")
                else:
                    payload = json.loads(e["body"] or b"{}")
                    e["fields"] = {"images": 0, **payload}
                    prompt = payload.get("prompt", "")
                w, h = outer.image_size
                png = make_png(w, h, prompt)
                hdrs = None
                if outer.image_link_header:
                    mid = hashlib.sha1(png).hexdigest()[:16]
                    outer.media[mid] = png
                    hdrs = {"Link": f'<{outer.base}/media/{mid}>; rel="enclosure"'}
                self._json(200, {"data": [{"b64_json": base64.b64encode(png).decode()}]}, headers=hdrs)

            def _video(self, e: Dict[str, Any]):
                prompt = unquote(e["path"][len("/video/"):])
                q = e["query"]
                if any(s in prompt for s in outer.always_fail):
                    fail = True
                else:
                    fail = False
                    for s in outer.fail_job_once:
                        if s in prompt and (s not in outer._failed_once):
                            outer._failed_once.add(s)
                            fail = True
                short = (any(s in prompt for s in outer.short_clip_until_variation) and "(variation" not in prompt) or any(s in prompt for s in outer.short_always)
                jid = hashlib.sha256((prompt + json.dumps(q, sort_keys=True)).encode()).hexdigest()
                with outer.lock:
                    job = outer.jobs.get(jid)
                    if job is None or (job["fail"] and not fail and job["state"] == "failed"):
                        job = {"id": jid, "prompt": prompt, "query": q, "polls": 0, "fail": fail, "short": short, "state": "pending"}
                        outer.jobs[jid] = job
                with outer.lock:
                    if outer.video_failures > 0:
                        outer.video_failures -= 1
                        return self._json(502, {"error": "upstream"})
                if e["prefer"] and "respond-async" in e["prefer"]:
                    return self._json(202, {"id": jid, "status": "pending", "status_url": f"/v1/jobs/{jid}"}, headers={"Retry-After": "0"})
                return self._send(200, outer._video_bytes(job), "video/mp4")

            def _jobs(self, e: Dict[str, Any]):
                rest = e["path"][len("/v1/jobs/"):]
                jid, _, tail = rest.partition("/")
                job = outer.jobs.get(jid)
                if job is None:
                    return self._json(404, {"error": "unknown job"})
                if tail == "result":
                    if job["state"] != "succeeded":
                        return self._json(409, {"error": "not ready"})
                    return self._send(200, outer._video_bytes(job), "video/mp4")
                with outer.lock:
                    if outer.expire_jobs_once:
                        outer.expire_jobs_once = False
                        del outer.jobs[jid]
                        return self._json(404, {"error": "expired"})
                    job["polls"] += 1
                    if job["polls"] >= outer.polls_needed:
                        job["state"] = "failed" if job["fail"] else "succeeded"
                body: Dict[str, Any] = {"id": jid, "status": job["state"]}
                if job["state"] == "succeeded":
                    if outer.result_url_mode == "media":
                        mid = jid[:16]
                        outer.media[mid] = outer._video_bytes(job)
                        body["result_url"] = f"{outer.base}/media/{mid}"
                    elif outer.result_url_mode == "api":
                        body["result_url"] = f"{outer.base}/v1/jobs/{jid}/result"
                    elif outer.result_url_mode == "keyed":
                        body["result_url"] = f"{outer.base}/media/{jid[:16]}?key={API_KEY}"
                if job["state"] == "failed":
                    body["error"] = {"message": "provider error (fake)"}
                self._json(200, body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def _video_bytes(self, job: Dict[str, Any]) -> bytes:
        w, h = self.video_size
        return make_mp4(w, h, 2.0 if job["short"] else self.video_seconds)

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
