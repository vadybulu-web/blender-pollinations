"""Клиент реального API Pollinations (gen.pollinations.ai).

Источник правды: https://github.com/pollinations/pollinations/blob/main/APIDOCS.md

img2img:
  1. POST {api_base}/v1/images/edits  (multipart: image, prompt, model, size, ...)
     Authorization: Bearer <POLLINATIONS_API_KEY>
  2. fallback: GET {api_base}/image/{prompt}?model=...&image=<публичный URL>
     (кадр сначала заливается POST {media_base}/upload -> https://media.pollinations.ai/<id>,
      либо используется готовый публичный URL, если его передали)
txt2img:
  GET {api_base}/image/{prompt}?model=...

Ключ берётся только из окружения (см. config.py) и уходит только в заголовок Authorization.
"""

from __future__ import annotations

import base64
import io
import logging
import os
import re
import threading
import time
from typing import Optional, Tuple
from urllib.parse import quote

import requests

try:  # fcntl есть только на Linux/macOS (в GitHub Actions ubuntu — есть). На Windows — только потоковая блокировка.
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - зависит от ОС
    fcntl = None  # type: ignore

from .config import Config

log = logging.getLogger("pollinations_proxy.backend")

RETRY_STATUSES = {429, 502, 503, 504}
MAX_GET_PROMPT_CHARS = 1500  # путь URL не должен быть бесконечным


class PollinationsError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class RateLimiter:
    """Минимальный интервал между запросами. Общий для потоков и (на Linux) для процессов.

    Для корректного общего лимита всё равно запускайте gunicorn с -w 1 (потоки допустимы).
    """

    def __init__(self, min_interval: float, lock_path: str):
        self.min_interval = max(0.0, min_interval)
        self.lock_path = lock_path
        self._tlock = threading.Lock()

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._tlock:
            if fcntl is None:
                self._wait_local()
                return
            os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
            with open(self.lock_path, "a+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX)
                try:
                    fh.seek(0)
                    try:
                        last = float(fh.read().strip() or 0)
                    except ValueError:
                        last = 0.0
                    delay = last + self.min_interval - time.time()
                    if delay > 0:
                        time.sleep(delay)
                    fh.seek(0)
                    fh.truncate()
                    fh.write(str(time.time()))
                    fh.flush()
                finally:
                    fcntl.flock(fh, fcntl.LOCK_UN)

    _last_local = 0.0

    def _wait_local(self) -> None:
        delay = self._last_local + self.min_interval - time.time()
        if delay > 0:
            time.sleep(delay)
        self._last_local = time.time()


def _retry_after(resp: requests.Response, attempt: int) -> float:
    header = resp.headers.get("Retry-After", "")
    try:
        return min(60.0, max(0.5, float(header)))
    except ValueError:
        return min(30.0, 2.0 ** attempt)


def _image_size(data: bytes) -> Optional[Tuple[int, int]]:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:
        return None


def _normalize_png(data: bytes, size: Optional[Tuple[int, int]]) -> bytes:
    """Приводит результат к PNG нужного размера (ffmpeg требует одинаковый размер кадров)."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGB")
        if size and im.size != tuple(size):
            im = im.resize(tuple(size), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, format="PNG")
        return out.getvalue()


class PollinationsBackend:
    """Тонкий клиент Pollinations: edits -> (fallback) GET image=<url>."""

    def __init__(self, cfg: Config, session: Optional[requests.Session] = None):
        self.cfg = cfg
        self.http = session or requests.Session()
        lock_path = os.path.join(str(cfg.cache_dir), ".ratelimit")
        self.limiter = RateLimiter(cfg.min_interval, lock_path)

    # ------------------------------------------------------------------ helpers
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.cfg.api_key}"} if self.cfg.has_key else {}

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        """HTTP-запрос с rate limit и повторами на 429/502/503/504 и сетевые ошибки."""
        last_exc: Optional[Exception] = None
        for attempt in range(self.cfg.max_retries + 1):
            self.limiter.wait()
            try:
                # multipart-файлы — это file-like объекты/байты; для повтора пересоздаём их из kwargs
                resp = self.http.request(method, url, timeout=self.cfg.request_timeout, **self._fresh(kwargs))
            except requests.RequestException as exc:
                last_exc = exc
                log.warning("network error (%s), attempt %d", type(exc).__name__, attempt + 1)
                time.sleep(min(30.0, 2.0 ** attempt))
                continue
            if resp.status_code in RETRY_STATUSES and attempt < self.cfg.max_retries:
                wait = _retry_after(resp, attempt)
                log.warning("HTTP %s from %s, retry in %.1fs", resp.status_code, _safe_url(url), wait)
                time.sleep(wait)
                continue
            return resp
        raise PollinationsError(f"network error: {last_exc}")

    @staticmethod
    def _fresh(kwargs: dict) -> dict:
        out = dict(kwargs)
        files = kwargs.get("files")
        if files:
            fresh = {}
            for key, (name, content, ctype) in files.items():
                fresh[key] = (name, content, ctype)  # content — bytes, повторное чтение безопасно
            out["files"] = fresh
        return out

    @staticmethod
    def _error_text(resp: requests.Response) -> str:
        text = resp.text[:300].replace(os.environ.get("POLLINATIONS_API_KEY", "\0"), "***")
        return f"HTTP {resp.status_code}: {text}"

    # ------------------------------------------------------------------ img2img
    def edit_via_edits(self, image: bytes, prompt: str, model: str, size: Optional[Tuple[int, int]],
                       seed: Optional[int], quality: Optional[str] = None) -> bytes:
        if not self.cfg.has_key:
            raise PollinationsError("POLLINATIONS_API_KEY is not set (required for /v1/images/edits)", 401)
        data = {"prompt": prompt, "model": model, "n": "1", "response_format": "b64_json"}
        if size:
            data["size"] = f"{size[0]}x{size[1]}"
        if seed is not None and seed >= 0:
            data["seed"] = str(seed)
        if quality:
            data["quality"] = quality
        resp = self._request(
            "POST", f"{self.cfg.api_base}/v1/images/edits",
            headers=self._headers(), data=data,
            files={"image": ("frame.png", image, "image/png")},
        )
        if resp.status_code != 200:
            raise PollinationsError("edits failed: " + self._error_text(resp), resp.status_code)
        try:
            item = resp.json()["data"][0]
        except Exception as exc:
            raise PollinationsError(f"edits: unexpected response: {resp.text[:200]}") from exc
        if item.get("b64_json"):
            return base64.b64decode(item["b64_json"])
        if item.get("url"):
            dl = self._request("GET", item["url"])
            if dl.status_code == 200:
                return dl.content
            raise PollinationsError("edits: could not download result url: " + self._error_text(dl), dl.status_code)
        raise PollinationsError("edits: response has neither b64_json nor url")

    def upload_media(self, image: bytes) -> str:
        """POST {media_base}/upload -> публичный URL (нужен для fallback GET ...?image=)."""
        if not self.cfg.has_key:
            raise PollinationsError("POLLINATIONS_API_KEY is not set (required for media upload)", 401)
        resp = self._request("POST", f"{self.cfg.media_base}/upload", headers=self._headers(),
                             files={"file": ("frame.png", image, "image/png")})
        if resp.status_code != 200:
            raise PollinationsError("upload failed: " + self._error_text(resp), resp.status_code)
        try:
            body = resp.json()
        except ValueError as exc:
            raise PollinationsError("upload: not json") from exc
        url = body.get("url") or (f"{self.cfg.media_base}/{body['id']}" if body.get("id") else None)
        if not url:
            raise PollinationsError(f"upload: no url in response: {str(body)[:200]}")
        return url

    def edit_via_get(self, image_url: str, prompt: str, model: str, size: Optional[Tuple[int, int]],
                     seed: Optional[int]) -> bytes:
        params = {"model": model, "image": image_url}
        if size:
            params["width"], params["height"] = size
        if seed is not None and seed >= 0:
            params["seed"] = seed
        return self._get_image(prompt, params)

    def _get_image(self, prompt: str, params: dict) -> bytes:
        path = quote(prompt[:MAX_GET_PROMPT_CHARS], safe="")
        resp = self._request("GET", f"{self.cfg.api_base}/image/{path}", headers=self._headers(), params=params)
        if resp.status_code != 200:
            raise PollinationsError("GET image failed: " + self._error_text(resp), resp.status_code)
        if not resp.headers.get("Content-Type", "").lower().startswith("image/"):
            raise PollinationsError(f"GET image: unexpected content-type {resp.headers.get('Content-Type')}")
        return resp.content

    def img2img(self, image: bytes, prompt: str, model: Optional[str] = None,
                size: Optional[Tuple[int, int]] = None, seed: Optional[int] = None,
                quality: Optional[str] = None, image_url: Optional[str] = None) -> Tuple[bytes, str]:
        """Возвращает (png-байты нужного размера, способ: 'edits' | 'get-image')."""
        model = model or self.cfg.default_model
        size = size or _image_size(image)
        errors = []
        statuses = []
        raw: Optional[bytes] = None
        via = ""
        if not image_url:
            try:
                raw, via = self.edit_via_edits(image, prompt, model, size, seed, quality), "edits"
            except PollinationsError as exc:
                errors.append(f"edits: {exc}")
                statuses.append(exc.status)
                log.warning("edits failed, trying GET fallback: %s", exc)
        if raw is None:
            try:
                url = image_url or self.upload_media(image)
                raw, via = self.edit_via_get(url, prompt, model, size, seed), "get-image"
            except PollinationsError as exc:
                errors.append(f"get-image: {exc}")
                statuses.append(exc.status)
        if raw is None:
            # если все попытки упали с одним и тем же HTTP-статусом (напр. 401 — нет/неверный ключ), отдаём его
            same = statuses[0] if statuses and all(x == statuses[0] for x in statuses) else None
            raise PollinationsError("; ".join(errors), same)
        try:
            return _normalize_png(raw, size), via
        except Exception as exc:
            raise PollinationsError(f"result is not a valid image: {exc}") from exc

    # ------------------------------------------------------------------ txt2img
    def txt2img(self, prompt: str, model: Optional[str] = None, size: Optional[Tuple[int, int]] = None,
                seed: Optional[int] = None) -> bytes:
        params = {"model": model or self.cfg.default_model}
        if size:
            params["width"], params["height"] = size
        if seed is not None and seed >= 0:
            params["seed"] = seed
        return _normalize_png(self._get_image(prompt, params), size)


def _safe_url(url: str) -> str:
    return re.sub(r"([?&]key=)[^&]+", r"\1***", url)
