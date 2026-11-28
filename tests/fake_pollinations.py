"""Локальная имитация API Pollinations для тестов (никаких реальных запросов и ключей).

Повторяет форму ответов из APIDOCS.md: POST /v1/images/edits (multipart -> {"data":[{"b64_json":..}]}),
POST /upload (media), GET /image/{prompt}?image=<url>. "Стилизация" — инверсия цветов + рамка,
чтобы в тестах было видно, что кадр реально прошёл через прокси.
"""

from __future__ import annotations

import base64
import io
import threading
from typing import Any, Dict

from flask import Flask, Response, jsonify, request
from PIL import Image, ImageOps
from werkzeug.serving import make_server


def _stylize(data: bytes, size=None) -> bytes:
    im = Image.open(io.BytesIO(data)).convert("RGB")
    im = ImageOps.invert(im)
    im = ImageOps.expand(im, border=4, fill=(255, 0, 255))
    if size:
        im = im.resize(size)  # имитируем модель, отдающую другой размер (прокси обязан привести к нужному)
    out = io.BytesIO()
    im.save(out, format="PNG")
    return out.getvalue()


def create_fake(state: Dict[str, Any]) -> Flask:
    app = Flask("fake_pollinations")
    media: Dict[str, bytes] = {}
    state.setdefault("calls", [])
    state.setdefault("edits_fail", 0)      # сколько раз вернуть 500 на edits (для fallback)
    state.setdefault("edits_429", 0)       # сколько раз вернуть 429 перед успехом
    state.setdefault("output_size", None)

    def need_key():
        if request.headers.get("Authorization") != f"Bearer {state.get('expected_key', 'test-key')}":
            return jsonify(error="unauthorized"), 401
        return None

    @app.post("/v1/images/edits")
    def edits():
        state["calls"].append(("edits", dict(request.form), request.headers.get("Authorization")))
        bad = need_key()
        if bad:
            return bad
        if state["edits_429"] > 0:
            state["edits_429"] -= 1
            resp = jsonify(error="rate limited")
            resp.status_code = 429
            resp.headers["Retry-After"] = "0"
            return resp
        if state["edits_fail"] == -1 or state["edits_fail"] > 0:
            if state["edits_fail"] > 0:
                state["edits_fail"] -= 1
            return jsonify(error="boom"), 500
        data = request.files["image"].read()
        out = _stylize(data, state["output_size"])
        return jsonify(created=1, data=[{"b64_json": base64.b64encode(out).decode(), "media_type": "image/png"}],
                       usage={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2})

    @app.post("/upload")
    def upload():
        state["calls"].append(("upload", {}, request.headers.get("Authorization")))
        bad = need_key()
        if bad:
            return bad
        mid = f"m{len(media)}"
        media[mid] = request.files["file"].read()
        return jsonify(url=f"{state['base_url']}/media/{mid}")

    @app.get("/media/<mid>")
    def get_media(mid):
        return Response(media[mid], mimetype="image/png")

    @app.get("/image/<path:prompt>")
    def image(prompt):
        state["calls"].append(("get-image", dict(request.args) | {"_prompt": prompt}, request.headers.get("Authorization")))
        src = request.args.get("image")
        if src:
            import requests

            return Response(_stylize(requests.get(src, timeout=10).content, state["output_size"]), mimetype="image/png")
        im = Image.new("RGB", (int(request.args.get("width", 64)), int(request.args.get("height", 64))), (10, 200, 10))
        out = io.BytesIO()
        im.save(out, format="PNG")
        return Response(out.getvalue(), mimetype="image/png")

    return app


class FakeServer:
    """Запускает фейк в потоке; base_url доступен после start()."""

    def __init__(self, port: int = 0, **state):
        self.state: Dict[str, Any] = dict(state)
        self.app = create_fake(self.state)
        self.srv = make_server("127.0.0.1", port, self.app, threaded=True)
        self.port = self.srv.server_port
        self.state["base_url"] = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return self.state["base_url"]

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.srv.shutdown()


if __name__ == "__main__":  # python tests/fake_pollinations.py 9099  — для ручных/e2e тестов
    import sys

    fs = FakeServer(port=int(sys.argv[1]) if len(sys.argv) > 1 else 9099).start()
    print("fake pollinations on", fs.base_url, flush=True)
    fs.thread.join()
