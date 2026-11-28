"""Клиент Pollinations для longscene. Источник правды: APIDOCS.md (gen.pollinations.ai).

  * Картинки с референсами: POST /v1/images/edits (multipart, поле image можно повторять — до 10 для
    flux.2-klein-4b), без референсов: POST /v1/images/generations (JSON). Ответ: data[0].b64_json | url.
  * Видео: GET /video/{prompt}?model=…&duration=…&image=<start>|<end>&width=…&height=… с заголовком
    `Prefer: respond-async` -> 202 {id,status,status_url} | 200 (результат был в кэше).
    Опрос: GET /v1/jobs/{id} (status: pending | succeeded | failed), файл: GET /v1/jobs/{id}/result (409, пока не готово).
    Одинаковый запрос присоединяется к той же генерации и оплачивается один раз.
  * Загрузка референсов/кадров: POST https://media.pollinations.ai/upload (multipart file) -> {id,url,contentType}.
  * 401 = ключ отсутствует/неверен, 402 = баланс/бюджет, 429/503 — ждать Retry-After, 502 — обычно временно.

Ключ берётся ТОЛЬКО из окружения (POLLINATIONS_API_KEY) и уходит только в заголовок Authorization.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

from .util import redact

log = logging.getLogger("longscene.api")

DEFAULT_API = "https://gen.pollinations.ai"
DEFAULT_MEDIA = "https://media.pollinations.ai"
RETRY_STATUSES = {429, 502, 503, 504}
MAX_PROMPT_CHARS = 1200  # prompt идёт в путь URL


class PollinationsError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None, fatal: bool = False):
        super().__init__(message)
        self.status = status
        self.fatal = fatal  # 401/402: повторять бессмысленно


class JobFailed(PollinationsError):
    pass


class JobGone(PollinationsError):
    """Задача неизвестна/истекла (404) — её надо отправить заново."""


def fetch_public(url: str, retries: int = 3, timeout: float = 90.0, sleep: Callable[[float], None] = time.sleep) -> bytes:
    """Скачивание по ПУБЛИЧНОМУ URL (media.pollinations.ai и т.п.) БЕЗ ключа и без заголовка Authorization.
    Допускается только https (http — только для localhost, нужно тестам)."""
    from urllib.parse import urlparse
    u = urlparse(url)
    if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")):
        raise PollinationsError(f"download: недопустимый URL (нужен https): {url[:60]}")
    last = ""
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, timeout=timeout)
        except requests.RequestException as exc:
            last = f"network error: {type(exc).__name__}"
        else:
            if resp.status_code == 200 and resp.content:
                return resp.content
            last = f"HTTP {resp.status_code}"
            if resp.status_code in (400, 401, 403, 404, 410):
                break  # повторять бессмысленно (URL истёк/недоступен)
        sleep(min(20.0, 2.0 ** attempt))
    raise PollinationsError(f"download {u.scheme}://{u.netloc}{u.path[:40]}: {last}")


def trim_prompt(text: str, limit: int = MAX_PROMPT_CHARS) -> str:
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut or text[:limit]


class Client:
    def __init__(self, api_key: str, api_base: str = DEFAULT_API, media_base: str = DEFAULT_MEDIA,
                 session: Optional[requests.Session] = None, sleep: Callable[[float], None] = time.sleep,
                 max_retries: int = 5, timeout: float = 120.0, poll_interval: float = 5.0):
        self.api_key = api_key or ""
        self.api_base = api_base.rstrip("/")
        self.media_base = media_base.rstrip("/")
        self.http = session or requests.Session()
        self.sleep = sleep
        self.max_retries = max_retries
        self.timeout = timeout
        self.poll_interval = poll_interval

    @classmethod
    def from_env(cls, **kwargs: Any) -> "Client":
        return cls(os.environ.get("POLLINATIONS_API_KEY", ""),
                   api_base=os.environ.get("POLLINATIONS_API_BASE", DEFAULT_API),
                   media_base=os.environ.get("POLLINATIONS_MEDIA_BASE", DEFAULT_MEDIA), **kwargs)

    # ------------------------------------------------------------------ http
    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        if extra:
            headers.update(extra)
        return headers

    def _err(self, resp: requests.Response) -> str:
        return redact(f"HTTP {resp.status_code}: {resp.text[:300]}", [self.api_key])

    @staticmethod
    def _retry_after(resp: requests.Response, attempt: int) -> float:
        try:
            return min(120.0, max(0.0, float(resp.headers.get("Retry-After", ""))))
        except ValueError:
            return min(60.0, 2.0 ** attempt)

    def request(self, method: str, url: str, make_kwargs: Optional[Callable[[], Dict[str, Any]]] = None,
                ok: Tuple[int, ...] = (200,), **kwargs: Any) -> requests.Response:
        """HTTP с повторами на 429/502/503/504 и сетевые ошибки (учитывает Retry-After).
        make_kwargs пересоздаёт тело (multipart) перед каждой попыткой."""
        last: Optional[str] = None
        for attempt in range(self.max_retries + 1):
            try:
                kw = make_kwargs() if make_kwargs else kwargs
                resp = self.http.request(method, url, timeout=self.timeout, **kw)
            except requests.RequestException as exc:
                last = f"network error: {type(exc).__name__}"
                log.warning("%s (попытка %d)", last, attempt + 1)
                self.sleep(min(60.0, 2.0 ** attempt))
                continue
            if resp.status_code in ok:
                return resp
            if resp.status_code in RETRY_STATUSES and attempt < self.max_retries:
                wait = self._retry_after(resp, attempt)
                log.warning("HTTP %s, повтор через %.1f с", resp.status_code, wait)
                self.sleep(wait)
                last = self._err(resp)
                continue
            fatal = resp.status_code in (401, 402, 403)
            raise PollinationsError(self._err(resp), resp.status_code, fatal=fatal)
        raise PollinationsError(last or "request failed after retries")

    # ------------------------------------------------------------------ media store
    def upload(self, data: bytes, name: str, content_type: str) -> str:
        resp = self.request("POST", f"{self.media_base}/upload", headers=self._headers(),
                            make_kwargs=lambda: {"headers": self._headers(), "files": {"file": (name, data, content_type)}})
        try:
            url = resp.json()["url"]
        except Exception as exc:
            raise PollinationsError("upload: неожиданный ответ " + redact(resp.text[:200], [self.api_key])) from exc
        return url

    def download(self, url: str) -> bytes:
        resp = self.request("GET", url, headers={}, ok=(200,))
        return resp.content

    # ------------------------------------------------------------------ images
    def generate_image(self, prompt: str, model: str, size: Tuple[int, int], seed: Optional[int],
                       refs: List[Tuple[str, bytes]]) -> bytes:
        """refs — список (имя файла, байты PNG/JPEG). Возвращает байты изображения (любого формата)."""
        size_str = f"{size[0]}x{size[1]}"
        if refs:
            def make() -> Dict[str, Any]:
                data = {"prompt": prompt, "model": model, "n": "1", "size": size_str, "response_format": "b64_json"}
                if seed is not None and seed >= 0:
                    data["seed"] = str(seed)
                files = [("image", (name, body, "image/png" if name.endswith(".png") else "image/jpeg")) for name, body in refs]
                return {"headers": self._headers(), "data": data, "files": files}
            resp = self.request("POST", f"{self.api_base}/v1/images/edits", make_kwargs=make)
        else:
            payload: Dict[str, Any] = {"prompt": prompt, "model": model, "n": 1, "size": size_str, "response_format": "b64_json"}
            if seed is not None and seed >= 0:
                payload["seed"] = seed
            resp = self.request("POST", f"{self.api_base}/v1/images/generations",
                                headers=self._headers({"Content-Type": "application/json"}), data=json.dumps(payload))
        try:
            item = resp.json()["data"][0]
        except Exception as exc:
            raise PollinationsError("images: неожиданный ответ " + redact(resp.text[:200], [self.api_key])) from exc
        if item.get("b64_json"):
            return base64.b64decode(item["b64_json"])
        if item.get("url"):
            return self.download(item["url"])
        raise PollinationsError("images: в ответе нет b64_json/url")

    # ------------------------------------------------------------------ video jobs
    def submit_video(self, prompt: str, model: str, duration: int, start_url: str, end_url: Optional[str],
                     width: int, height: int) -> Tuple[Optional[str], Optional[bytes]]:
        """Возвращает (job_id, None) для 202 или (None, bytes) если результат уже в кэше (HTTP 200)."""
        images = start_url + (f"|{end_url}" if end_url else "")
        params = {"model": model, "duration": str(duration), "image": images, "width": str(width), "height": str(height)}
        url = f"{self.api_base}/video/{quote(trim_prompt(prompt), safe='')}"
        resp = self.request("GET", url, ok=(200, 202), headers=self._headers({"Prefer": "respond-async"}), params=params)
        ctype = resp.headers.get("Content-Type", "")
        if resp.status_code == 200:
            if ctype.startswith("video/") or "octet-stream" in ctype:
                return None, resp.content
            # некоторые развёртывания отвечают 200 + JSON с id
        try:
            body = resp.json()
            return str(body["id"]), None
        except Exception as exc:
            raise PollinationsError("video: ответ без id задачи: " + redact(resp.text[:200], [self.api_key])) from exc

    def job_status(self, job_id: str) -> Dict[str, Any]:
        url = f"{self.api_base}/v1/jobs/{quote(job_id, safe='')}"
        try:
            resp = self.request("GET", url, headers=self._headers())
        except PollinationsError as exc:
            if exc.status == 404:
                raise JobGone("job not found/expired", 404) from exc
            raise
        try:
            return resp.json()
        except ValueError as exc:
            raise PollinationsError("jobs: ответ не JSON") from exc

    def job_result(self, job_id: str) -> bytes:
        url = f"{self.api_base}/v1/jobs/{quote(job_id, safe='')}/result"
        resp = self.request("GET", url, headers=self._headers())
        return resp.content

    def wait_job(self, job_id: str, timeout: float = 1200.0, should_stop: Optional[Callable[[], bool]] = None) -> Optional[bytes]:
        """Ждёт завершения. Возвращает байты видео; None, если прервано should_stop (задача остаётся на стороне сервиса)."""
        waited = 0.0
        while True:
            if should_stop and should_stop():
                return None
            status = self.job_status(job_id)
            state = str(status.get("status", "")).lower()
            if state in ("succeeded", "completed", "success"):
                return self.job_result(job_id)
            if state in ("failed", "error", "cancelled", "canceled"):
                err = status.get("error")
                if isinstance(err, dict):
                    err = err.get("message") or json.dumps(err)[:200]
                raise JobFailed(redact(f"job {job_id} failed: {err or state}", [self.api_key]))
            if waited >= timeout:
                raise PollinationsError(f"job {job_id}: таймаут ожидания {timeout:.0f} с")
            self.sleep(self.poll_interval)
            waited += self.poll_interval
