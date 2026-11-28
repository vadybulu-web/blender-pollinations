"""Pollinations proxy (Flask).

Эндпоинты:
  GET  /health                 — состояние, наличие ключа, размер кэша
  POST /stylize                — multipart: image (файл), prompt, [model, seed, width, height, quality,
                                 negative_prompt, image_url] -> image/png
  POST /sdapi/v1/img2img       — A1111-совместимый JSON (для Dream Textures, опционально)
  POST /sdapi/v1/txt2img       — то же для txt2img

Запуск:
  локально:   python -m pollinations_proxy.server           (Flask, один процесс)
  gunicorn:   gunicorn -w 1 --threads 4 -b 127.0.0.1:7860 pollinations_proxy.server:app
Используйте ровно 1 worker: общий rate limit и кэш рассчитаны на один процесс (потоки — можно).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

from flask import Flask, Response, jsonify, request
from flask_cors import CORS

from . import __version__
from .backend import PollinationsBackend, PollinationsError
from .config import Config, load_config

log = logging.getLogger("pollinations_proxy")


class DiskCache:
    """Простой файловый кэш PNG с TTL и ограничением по размеру."""

    def __init__(self, directory: Path, ttl_hours: float, max_mb: float):
        self.dir = Path(directory)
        self.ttl = ttl_hours * 3600
        self.max_bytes = int(max_mb * 1024 * 1024)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.dir / f"{key}.png"

    def get(self, key: str) -> Optional[bytes]:
        p = self._path(key)
        try:
            if self.ttl and time.time() - p.stat().st_mtime > self.ttl:
                p.unlink(missing_ok=True)
                return None
            return p.read_bytes()
        except FileNotFoundError:
            return None

    def put(self, key: str, data: bytes) -> None:
        tmp = self.dir / f".{key}.tmp"
        tmp.write_bytes(data)
        os.replace(tmp, self._path(key))
        self._evict()

    def stats(self) -> dict:
        files = list(self.dir.glob("*.png"))
        return {"files": len(files), "size_mb": round(sum(f.stat().st_size for f in files) / 1048576, 3)}

    def _evict(self) -> None:
        files = sorted(self.dir.glob("*.png"), key=lambda f: f.stat().st_mtime)
        total = sum(f.stat().st_size for f in files)
        while files and total > self.max_bytes:
            victim = files.pop(0)
            total -= victim.stat().st_size
            victim.unlink(missing_ok=True)


def _pixel_digest(image: bytes) -> bytes:
    """Хэш по пикселям, а не по байтам файла: Blender пишет в PNG метаданные (время рендера),
    из-за чего одинаковые кадры отличаются побайтно и кэш бы никогда не срабатывал."""
    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(image)) as im:
            rgba = im.convert("RGBA")
            return repr(rgba.size).encode() + rgba.tobytes()
    except Exception:  # не картинка — хэшируем как есть, дальше upstream вернёт ошибку
        return image


def _cache_key(image: bytes, prompt: str, model: str, size, seed, quality, url) -> str:
    h = hashlib.sha256()
    h.update(_pixel_digest(image))
    h.update(repr((prompt, model, size, seed, quality, url)).encode())
    return h.hexdigest()


def _combine_prompt(prompt: str, negative: str) -> str:
    # У edits/GET API Pollinations нет отдельного negative_prompt: добавляем в текст.
    prompt = (prompt or "").strip()
    negative = (negative or "").strip()
    return f"{prompt}. Avoid: {negative}" if negative else prompt


def _opt_int(value) -> Optional[int]:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def create_app(cfg: Optional[Config] = None, backend: Optional[PollinationsBackend] = None) -> Flask:
    cfg = cfg or load_config()
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = cfg.max_upload_mb * 1024 * 1024
    CORS(app, origins=[o.strip() for o in cfg.cors_origins.split(",") if o.strip()])
    cache = DiskCache(cfg.cache_dir, cfg.cache_ttl_hours, cfg.cache_max_size_mb)
    be = backend or PollinationsBackend(cfg)
    app.extensions["pp_cfg"] = cfg
    app.extensions["pp_cache"] = cache
    app.extensions["pp_backend"] = be

    def png_response(data: bytes, hit: bool, via: str) -> Response:
        resp = Response(data, mimetype="image/png")
        resp.headers["X-Cache"] = "HIT" if hit else "MISS"
        resp.headers["X-Via"] = via
        return resp

    def run_img2img(image: bytes, prompt: str, model: str, size: Optional[Tuple[int, int]], seed, quality, image_url):
        key = _cache_key(image, prompt, model, size, seed, quality, image_url)
        cached = cache.get(key)
        if cached is not None:
            return cached, True, "cache"
        out, via = be.img2img(image, prompt, model=model, size=size, seed=seed, quality=quality, image_url=image_url)
        cache.put(key, out)
        return out, False, via

    @app.errorhandler(413)
    def too_large(_e):
        return jsonify(error=f"payload too large (limit {cfg.max_upload_mb} MB)"), 413

    @app.get("/health")
    def health():
        return jsonify(status="ok", version=__version__, has_key=cfg.has_key, api_base=cfg.api_base,
                       default_model=cfg.default_model, cache=cache.stats())

    @app.post("/stylize")
    def stylize():
        f = request.files.get("image")
        if f is None:
            return jsonify(error="multipart field 'image' is required"), 400
        image = f.read()
        if not image:
            return jsonify(error="empty image"), 400
        prompt = _combine_prompt(request.form.get("prompt", ""), request.form.get("negative_prompt", ""))
        if not prompt:
            return jsonify(error="'prompt' is required"), 400
        model = request.form.get("model") or cfg.default_model
        w, h = _opt_int(request.form.get("width")), _opt_int(request.form.get("height"))
        size = (w, h) if w and h else None
        try:
            out, hit, via = run_img2img(image, prompt, model, size, _opt_int(request.form.get("seed")),
                                        request.form.get("quality") or None, request.form.get("image_url") or None)
        except PollinationsError as exc:
            log.error("stylize failed: %s", exc)
            code = exc.status if exc.status in (400, 401, 402, 403, 429) else 502
            return jsonify(error=str(exc)), code
        return png_response(out, hit, via)

    # ---- A1111-совместимые маршруты (для опционального бэкенда Dream Textures) ----
    @app.post("/sdapi/v1/img2img")
    def sd_img2img():
        body = request.get_json(silent=True) or {}
        imgs = body.get("init_images") or []
        if not imgs:
            return jsonify(error="init_images is required"), 400
        try:
            image = base64.b64decode(imgs[0])
            size = (int(body["width"]), int(body["height"])) if body.get("width") and body.get("height") else None
            prompt = _combine_prompt(body.get("prompt", ""), body.get("negative_prompt", ""))
            out, _hit, _via = run_img2img(image, prompt, body.get("model") or cfg.default_model, size,
                                          _opt_int(body.get("seed")), None, None)
        except PollinationsError as exc:
            return jsonify(error=str(exc)), 502
        except (ValueError, TypeError) as exc:
            return jsonify(error=f"bad request: {exc}"), 400
        return jsonify(images=[base64.b64encode(out).decode()])

    @app.post("/sdapi/v1/txt2img")
    def sd_txt2img():
        body = request.get_json(silent=True) or {}
        prompt = _combine_prompt(body.get("prompt", ""), body.get("negative_prompt", ""))
        if not prompt:
            return jsonify(error="prompt is required"), 400
        size = (int(body["width"]), int(body["height"])) if body.get("width") and body.get("height") else None
        try:
            out = be.txt2img(prompt, model=body.get("model") or cfg.default_model, size=size, seed=_opt_int(body.get("seed")))
        except PollinationsError as exc:
            return jsonify(error=str(exc)), 502
        return jsonify(images=[base64.b64encode(out).decode()])

    return app


# Для gunicorn: pollinations_proxy.server:app
app = create_app()


def run_server(host: Optional[str] = None, port: Optional[int] = None) -> None:
    """Запуск. USE_GUNICORN=true -> exec gunicorn (если установлен), иначе встроенный Flask."""
    cfg = app.extensions["pp_cfg"]
    host, port = host or cfg.host, port or cfg.port
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if cfg.use_gunicorn:
        try:
            import gunicorn  # noqa: F401
        except ImportError:
            log.warning("gunicorn is not installed, falling back to Flask dev server")
        else:
            os.execvp(sys.executable, [sys.executable, "-m", "gunicorn", "-w", str(cfg.workers), "--threads", "4",
                                       "--timeout", "300", "-b", f"{host}:{port}", "pollinations_proxy.server:app"])
    app.run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    run_server()
