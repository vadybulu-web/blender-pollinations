"""Coze Code-нода (Python): ГЕНЕРАЦИЯ длинной сцены внутри Coze — ключ Pollinations остаётся в Coze.

Один вызов = небольшой шаг (по умолчанию ≤ ~30 с, жёсткий потолок 55 с — таймаут Code-ноды Coze 60 с; шлюз 170 с). Вызывайте повторно
(цикл Coze или «продолжай») пока в ответе `continue = true`. Состояние — manifest.json в приватном репозитории сцен
(results/<request_id>/manifest.json, его создаёт стадия plan в Actions). Скрипт читает его через GitHub contents API,
отправляет задачи Pollinations, опрашивает ранее отправленные и записывает в manifest ТОЛЬКО URL, id задач, статусы и стоимость.
Файлы кадров/клипов скачивает и собирает GitHub Actions (stage=assemble) по URL из manifest — ключ Pollinations им не нужен.

Фазы (phase): auto (по умолчанию) | keyframes | clips
  keyframes — ключевые кадры flux.2-klein-4b (референс стиля + персонажи + предыдущий кадр). В конце ворота -> awaiting_approval.
  clips     — только ПОСЛЕ одобрения ворот (gate=approved; одобряет longscene_control.py action=approve): ИИ-видео
              wan-2.2-fast асинхронно (Prefer: respond-async), опрос задач, URL готового клипа в manifest.
  auto      — keyframes, пока есть неготовые кадры; затем (если ворота одобрены) clips; иначе ждёт одобрения.

Безопасность:
  * ключ берётся из параметра ноды poll_key (подставьте ту же переменную/ключ, что у Code_1) или из переменной окружения
    POLLINATIONS_API_KEY / POLL_KEY; уходит ТОЛЬКО в заголовок Authorization и никогда — в URL, manifest, ответ или лог;
  * в ответе/ошибках ключ и токены вырезаются; в manifest не пишется ничего секретного;
  * бюджет: budget_cap (pollen) — новые платные запросы не отправляются, если потрачено + «в полёте» + цена запроса > лимита;
  * ворота: клипы не отправляются, пока gate != approved;
  * идемпотентно: повторный вызов не создаёт дублей (job_id сохраняется сразу после отправки; нет ключевого кадра — нет повторной оплаты
    уже готового); dry_run=true — только показать, что было бы сделано (без запросов к Pollinations).

Параметры ноды:
  github_token*   fine-grained PAT на приватный репозиторий сцен: Contents = Read and write
  request_id*     id сцены (как в plan)
  poll_key*       ключ Pollinations (sk_…), см. выше
  scenes_repo     по умолчанию vadybulu-web/blender-scenes;  scenes_ref (main)
  phase           auto | keyframes | clips
  max_units (3)   сколько ключевых кадров за вызов;  max_submit (4) — сколько НОВЫХ видео-задач за вызов;  max_inflight (4) — всего в полёте
  budget_cap      лимит трат по manifest в pollen (по умолчанию settings.budget_cap из manifest, иначе 2.5)
  time_budget_s   (30) мягкий предел времени вызова;  hard_limit_s (55) — жёсткий потолок (поднимайте вместе с таймаутом ноды);  poll_interval (5);  retry_failed (false) — повторить кадры/клипы, исчерпавшие попытки
  dry_run         (false);  price_image (0.005), price_video_s (0.01) — тарифы для учёта (pollen за картинку / секунду видео)
  api_base, media_base, github_api_base — для тестов/зеркал
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

# ------------------------------------------------------------------------------------------------ HTTP (requests, а если его нет — urllib)
try:  # в Code-ноде Coze requests может отсутствовать — тогда работает запасной путь на urllib (стандартная библиотека)
    import requests as _rq
except Exception:  # noqa: BLE001
    _rq = None


class NetError(Exception):
    """Сетевая ошибка (таймаут, нет соединения)."""


class _CI(dict):
    def get(self, key, default=None):  # заголовки регистронезависимы
        return super().get(str(key).lower(), default)


class Resp:
    def __init__(self, status_code: int, headers: Dict[str, str], content: bytes):
        self.status_code = status_code
        self.headers = _CI({str(k).lower(): v for k, v in headers.items()})
        self.content = content

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8"))


def _multipart(form: Dict[str, str], files: List[Tuple[str, str, bytes, str]]) -> Tuple[bytes, str]:
    boundary = "----ls" + os.urandom(12).hex()
    out = b""
    for k, v in form.items():
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
    for field, fname, data, ctype in files:
        out += (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{fname}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n").encode("utf-8") + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


def http(method: str, url: str, headers: Optional[Dict[str, str]] = None, params: Optional[Dict[str, str]] = None,
         json_body: Any = None, raw_body: Optional[str] = None, form: Optional[Dict[str, str]] = None,
         files: Optional[List[Tuple[str, str, bytes, str]]] = None, timeout: float = 30.0) -> Resp:
    """files — список (поле, имя файла, байты, content-type). Ключи/токены передавайте только в headers."""
    headers = dict(headers or {})
    if _rq is not None:
        kw: Dict[str, Any] = {"headers": headers, "params": params, "timeout": timeout}
        if json_body is not None:
            kw["json"] = json_body
        elif raw_body is not None:
            kw["data"] = raw_body
        elif files is not None or form is not None:
            kw["data"] = form or {}
            if files:
                kw["files"] = [(f, (n, d, c)) for f, n, d, c in files]
        try:
            r = _rq.request(method, url, **kw)
        except _rq.RequestException as exc:
            raise NetError(type(exc).__name__) from exc
        return Resp(r.status_code, dict(r.headers), r.content)
    import urllib.error
    import urllib.parse
    import urllib.request
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    body: Optional[bytes] = None
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    elif raw_body is not None:
        body = raw_body.encode("utf-8")
    elif files is not None or form is not None:
        body, ctype = _multipart(form or {}, files or [])
        headers["Content-Type"] = ctype
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — URL контролируются кодом/проверками выше
            return Resp(r.status, dict(r.headers.items()), r.read())
    except urllib.error.HTTPError as exc:
        return Resp(exc.code, dict(exc.headers.items()) if exc.headers else {}, exc.read() if hasattr(exc, "read") else b"")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise NetError(type(exc).__name__) from exc


GEN_API = "https://gen.pollinations.ai"
MEDIA_API = "https://media.pollinations.ai"
GH_API = "https://api.github.com"
DEFAULT_SCENES_REPO = "vadybulu-web/blender-scenes"
MAX_ATTEMPTS = 3
HARD_LIMIT_S = 55.0   # потолок одного вызова; таймаут Code-ноды Coze по умолчанию 60 с (poll: hard_limit_s=140, если подняли таймаут ноды)
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SECRET_RE = re.compile(r"\b(sk_[A-Za-z0-9]{8,}|pk_[A-Za-z0-9]{8,}|ghp_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|gho_[A-Za-z0-9]{10,})")


class GenError(RuntimeError):
    def __init__(self, message: str, fatal: bool = False, transient: bool = False, code: Optional[int] = None):
        super().__init__(message)
        self.fatal = fatal          # 401/402/403 Pollinations: дальше не пытаться
        self.transient = transient  # 429/сеть: попытка не считается использованной
        self.code = code


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Ctx:
    """Параметры, секреты, таймер. Все тексты наружу проходят через clean()."""

    def __init__(self, p: Dict[str, Any]):
        self.p = p
        self.t0 = time.monotonic()
        self.key = str(p.get("poll_key") or os.environ.get("POLLINATIONS_API_KEY") or os.environ.get("POLL_KEY") or "")
        self.gh_token = str(p.get("github_token") or "")
        self.rid = str(p.get("request_id") or "")
        self.repo = str(p.get("scenes_repo") or DEFAULT_SCENES_REPO)
        self.ref = str(p.get("scenes_ref") or "main")
        self.gen_api = str(p.get("api_base") or GEN_API).rstrip("/")
        self.media_api = str(p.get("media_base") or MEDIA_API).rstrip("/")
        self.gh_api = str(p.get("github_api_base") or GH_API).rstrip("/")
        self.time_budget = float(p.get("time_budget_s") or 30)
        self.hard_limit = float(p.get("hard_limit_s") or HARD_LIMIT_S)
        self.poll_interval = float(p.get("poll_interval") or 5)
        self.price_image = float(p.get("price_image") or 0.005)
        self.price_video_s = float(p.get("price_video_s") or 0.01)
        self.dry_run = _bool(p.get("dry_run"))
        self.retry_failed = _bool(p.get("retry_failed"))

    def elapsed(self) -> float:
        return time.monotonic() - self.t0

    def left_hard(self) -> float:
        return self.hard_limit - self.elapsed()

    def left_soft(self) -> float:
        return self.time_budget - self.elapsed()

    def clean(self, text: Any) -> str:
        out = str(text)
        for s in (self.key, self.gh_token, str(self.p.get("scenes_token") or "")):
            if s and len(s) >= 4:
                out = out.replace(s, "***")
        return SECRET_RE.sub("***", out)


def _bool(v: Any) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "y", "да")


def _int(v: Any, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------------------------------------ GitHub (manifest store)
def derive_status(shot: Dict[str, Any]) -> str:
    clip, kf = shot.get("clip_status"), shot.get("keyframe_status")
    if clip == "done":
        return "done"
    if clip == "flagged":
        return "flagged"
    if clip == "generated":
        return "generated"
    if kf == "failed" or clip == "failed":
        return "failed"
    if kf == "done":
        return "keyframe_done"
    return "pending"


def apply_op(data: Dict[str, Any], op: Dict[str, Any]) -> None:
    """Применяет одну запись к manifest. Операции — приращения/слияния, поэтому безопасно переигрываются на свежей версии."""
    if op["k"] == "gate":
        data["gate"] = {"keyframes": op["state"], "approved_at": now_iso() if op["state"] == "approved" else None}
    elif op["k"] == "generator":
        gen = data.setdefault("generator", {})
        gen.update(op["set"])
        gen["calls"] = int(gen.get("calls", 0)) + 1
    elif op["k"] == "shot":
        shot = next((s for s in data.get("shots", []) if s["id"] == op["id"]), None)
        if shot is None:
            return
        shot.update(op.get("set", {}))
        shot.setdefault("urls", {}).update(op.get("urls", {}))
        for k in op.get("pop_urls", []):
            shot["urls"].pop(k, None)
        for k, v in op.get("cost_add", {}).items():
            shot.setdefault("cost", {})[k] = round(float(shot["cost"].get(k, 0) or 0) + float(v), 6)
        att = shot.setdefault("attempts", {})
        for k, v in op.get("attempts_add", {}).items():
            att[k] = int(att.get(k, 0)) + int(v)
        att.update(op.get("attempts_set", {}))
        shot["status"] = derive_status(shot)
    data["updated"] = now_iso()


class Store:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.path = f"results/{ctx.rid}/manifest.json"
        self.data: Dict[str, Any] = {}
        self.sha: Optional[str] = None
        self.pending: List[Dict[str, Any]] = []
        self.lock = threading.RLock()
        self.saves = 0

    def _url(self, path: str) -> str:
        return f"{self.ctx.gh_api}/repos/{self.ctx.repo}/contents/{quote(path)}"

    def _hdr(self, raw: bool = False) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.ctx.gh_token}", "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "coze-longscene-generate"}

    def _http(self, method: str, url: str, **kw: Any) -> Resp:
        try:
            return http(method, url, timeout=max(5.0, min(25.0, self.ctx.left_hard() - 5)), **kw)
        except NetError as exc:
            raise GenError(self.ctx.clean(f"GitHub: сеть ({exc})"), transient=True) from exc

    def load(self) -> None:
        resp = self._http("GET", self._url(self.path), headers=self._hdr(), params={"ref": self.ctx.ref})
        if resp.status_code == 404:
            raise GenError("manifest не найден: сначала запустите action=start (stage plan) в longscene_control", fatal=True)
        if resp.status_code in (401, 403):
            raise GenError(f"GitHub HTTP {resp.status_code}: проверьте github_token (Contents: Read and write на {self.ctx.repo})", fatal=True)
        if resp.status_code != 200:
            raise GenError(self.ctx.clean(f"GitHub HTTP {resp.status_code}: {resp.text[:150]}"), transient=True)
        body = resp.json()
        self.sha = body["sha"]
        if body.get("content") and body.get("encoding") == "base64":
            raw = base64.b64decode(body["content"])
        else:  # файл > 1 МБ: contents отдаёт его только в raw-режиме
            r2 = self._http("GET", self._url(self.path), headers=self._hdr(raw=True), params={"ref": self.ctx.ref})
            if r2.status_code != 200:
                raise GenError(f"GitHub raw HTTP {r2.status_code}", transient=True)
            raw = r2.content
        self.data = json.loads(raw.decode("utf-8"))

    def record(self, op: Dict[str, Any]) -> None:
        with self.lock:
            apply_op(self.data, op)
            self.pending.append(op)

    def save(self, message: str) -> None:
        """PUT с sha (оптимистичная блокировка). При конфликте — перечитать и переиграть накопленные записи."""
        with self.lock:
            if not self.pending:
                return
            for attempt in range(4):
                payload = json.dumps(self.data, ensure_ascii=False, indent=2) + "\n"
                body = {"message": message[:120], "content": base64.b64encode(payload.encode("utf-8")).decode(), "sha": self.sha, "branch": self.ctx.ref}
                resp = self._http("PUT", self._url(self.path), headers=self._hdr(), json_body=body)
                if resp.status_code in (200, 201):
                    self.sha = resp.json()["content"]["sha"]
                    self.pending = []
                    self.saves += 1
                    return
                if resp.status_code in (409, 422) and attempt < 3:
                    pend = list(self.pending)
                    self.load()
                    for op in pend:
                        apply_op(self.data, op)
                    self.pending = pend
                    continue
                raise GenError(self.ctx.clean(f"GitHub PUT HTTP {resp.status_code}: {resp.text[:150]}"),
                               fatal=resp.status_code in (401, 403, 404))

    def read_repo_file(self, rel: str) -> bytes:
        rel = rel.lstrip("/")
        if ".." in rel.split("/"):
            raise GenError(f"недопустимый путь референса: {rel}", fatal=True)
        resp = self._http("GET", self._url(f"results/{self.ctx.rid}/{rel}"), headers=self._hdr(raw=True), params={"ref": self.ctx.ref})
        if resp.status_code != 200:
            raise GenError(f"файл не найден в репозитории: results/{self.ctx.rid}/{rel} (HTTP {resp.status_code})")
        return resp.content


# ------------------------------------------------------------------------------------------------ Pollinations
def _is_public_media(ctx: Ctx, url: str) -> bool:
    if not url or "key=" in url.lower() or SECRET_RE.search(url):
        return False
    for base in (ctx.media_api, MEDIA_API):
        if url.startswith(base + "/") and not url[len(base) + 1:].startswith("v1/"):   # пути API (v1/jobs/…) требуют ключ — не публичные
            return True
    return False


class Pollinations:
    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        if not ctx.key:
            raise GenError("не задан ключ Pollinations (параметр poll_key или переменная POLLINATIONS_API_KEY/POLL_KEY)", fatal=True)

    def _hdr(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        h = {"Authorization": f"Bearer {self.ctx.key}"}   # ключ — только в заголовке
        h.update(extra or {})
        return h

    def req(self, method: str, url: str, ok: Tuple[int, ...] = (200,), **kw: Any) -> Resp:
        if "key=" in url.lower() and "?" in url:
            raise GenError("внутренняя ошибка: ключ в URL запрещён", fatal=True)
        for attempt in range(3):
            if self.ctx.left_hard() < 8:
                raise GenError("не хватило времени вызова", transient=True)
            try:
                resp = http(method, url, timeout=max(5.0, min(60.0, self.ctx.left_hard() - 6)), **kw)
            except NetError as exc:
                raise GenError(f"Pollinations: сеть ({exc})", transient=True) from exc
            if resp.status_code in ok:
                return resp
            msg = self.ctx.clean(f"HTTP {resp.status_code}: {resp.text[:200]}")
            if resp.status_code in (401, 402, 403):
                raise GenError(("ключ отвергнут" if resp.status_code != 402 else "бюджет/баланс исчерпан") + f" ({msg})", fatal=True, code=resp.status_code)
            if resp.status_code in (429, 503):
                try:
                    wait = float(resp.headers.get("Retry-After", "3"))
                except ValueError:
                    wait = 3.0
                if wait <= 8 and attempt < 2 and self.ctx.left_hard() > wait + 12:
                    time.sleep(wait)
                    continue
                raise GenError(f"лимит запросов Pollinations (повторите позже): {msg}", transient=True, code=resp.status_code)
            raise GenError(msg, code=resp.status_code)
        raise GenError("Pollinations: повторы исчерпаны", transient=True)

    def upload(self, data: bytes, name: str, ctype: str) -> str:
        resp = self.req("POST", f"{self.ctx.media_api}/upload", headers=self._hdr(), files=[("file", name, data, ctype)])
        try:
            url = resp.json()["url"]
        except Exception as exc:
            raise GenError("upload: неожиданный ответ") from exc
        if not _is_public_media(self.ctx, url) and "://" not in url:
            raise GenError("upload: неожиданный URL")
        return url

    def public_get(self, url: str) -> bytes:
        u = urlparse(url)
        if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")):
            raise GenError("референс: допустим только https URL")
        try:
            resp = http("GET", url, timeout=max(5.0, min(45.0, self.ctx.left_hard() - 6)))   # без Authorization
        except NetError as exc:
            raise GenError(f"скачивание референса: сеть ({exc})", transient=True) from exc
        if resp.status_code != 200 or not resp.content:
            raise GenError(f"скачивание референса: HTTP {resp.status_code}")
        return resp.content

    def image_edit(self, prompt: str, model: str, size: Tuple[int, int], seed: Optional[int], refs: List[Tuple[str, bytes]]) -> Tuple[Optional[str], Optional[bytes]]:
        """Возвращает (url готового кадра, байты) — url, если Pollinations уже сохранил файл в media, иначе байты."""
        size_s = f"{size[0]}x{size[1]}"
        if refs:
            data = {"prompt": prompt, "model": model, "n": "1", "size": size_s, "response_format": "b64_json"}
            if seed is not None and seed >= 0:
                data["seed"] = str(seed)
            files = [("image", n, b, "image/png" if n.endswith(".png") else "image/jpeg") for n, b in refs]
            resp = self.req("POST", f"{self.ctx.gen_api}/v1/images/edits", headers=self._hdr(), form=data, files=files)
        else:
            payload: Dict[str, Any] = {"prompt": prompt, "model": model, "n": 1, "size": size_s, "response_format": "b64_json"}
            if seed is not None and seed >= 0:
                payload["seed"] = seed
            resp = self.req("POST", f"{self.ctx.gen_api}/v1/images/generations", headers=self._hdr({"Content-Type": "application/json"}), raw_body=json.dumps(payload))
        link = re.search(r"<([^>]+)>\s*;\s*rel=\"?enclosure", resp.headers.get("Link", ""))
        try:
            item = resp.json()["data"][0]
        except Exception as exc:
            raise GenError("images: неожиданный ответ") from exc
        if item.get("b64_json"):
            png = base64.b64decode(item["b64_json"])
            return (link.group(1) if link and _is_public_media(self.ctx, link.group(1)) else None), png
        if item.get("url") and _is_public_media(self.ctx, item["url"]):
            return item["url"], None
        raise GenError("images: в ответе нет b64_json/публичного url")

    def submit_video(self, prompt: str, model: str, duration: int, start_url: str, end_url: Optional[str], w: int, h: int) -> Tuple[Optional[str], Optional[bytes]]:
        images = start_url + (f"|{end_url}" if end_url else "")
        text = " ".join(prompt.split())[:1200]
        params = {"model": model, "duration": str(duration), "image": images, "width": str(w), "height": str(h)}
        resp = self.req("GET", f"{self.ctx.gen_api}/video/{quote(text, safe='')}", ok=(200, 202), headers=self._hdr({"Prefer": "respond-async"}), params=params)
        ctype = resp.headers.get("Content-Type", "")
        if resp.status_code == 200 and (ctype.startswith("video/") or "octet-stream" in ctype):
            return None, resp.content
        try:
            return str(resp.json()["id"]), None
        except Exception as exc:
            raise GenError("video: ответ без id задачи") from exc

    def job(self, jid: str) -> Dict[str, Any]:
        resp = self.req("GET", f"{self.ctx.gen_api}/v1/jobs/{quote(jid, safe='')}", headers=self._hdr())   # 404 -> GenError(code=404)
        return resp.json()

    def clip_url(self, jid: str, status: Dict[str, Any]) -> str:
        """Публичный URL готового клипа. result_url из статуса, если это media-URL без ключа; иначе качаем результат с ключом и выкладываем в media."""
        for k in ("result_url", "resultUrl", "url"):
            url = status.get(k)
            if isinstance(url, str) and _is_public_media(self.ctx, url):
                return url
        resp = self.req("GET", f"{self.ctx.gen_api}/v1/jobs/{quote(jid, safe='')}/result", headers=self._hdr())
        link = re.search(r"<([^>]+)>\s*;\s*rel=\"?enclosure", resp.headers.get("Link", ""))
        if link and _is_public_media(self.ctx, link.group(1)):
            return link.group(1)
        return self.upload(resp.content, f"{jid[:16]}.mp4", "video/mp4")


# ------------------------------------------------------------------------------------------------ планирование
def spent_total(data: Dict[str, Any]) -> float:
    return sum(float(s.get("cost", {}).get("keyframe", 0) or 0) + float(s.get("cost", {}).get("clip", 0) or 0) for s in data["shots"])


def kf_units(data: Dict[str, Any]) -> List[Tuple[int, str]]:
    units: List[Tuple[int, str]] = []
    for i, s in enumerate(data["shots"]):
        units.append((i, "start"))
        if s["mode"] == "ai_video" and s.get("end_frame") == "own":
            units.append((i, "end"))
    return units


def unit_done(shot: Dict[str, Any], kind: str) -> bool:
    if kind == "start":
        return shot.get("keyframe_status") == "done" and bool(shot.get("urls", {}).get("keyframe"))
    return bool(shot.get("urls", {}).get("end_keyframe"))


def unit_failed(shot: Dict[str, Any], kind: str, retry: bool) -> bool:
    if retry:
        return False
    if kind == "start":
        return shot.get("keyframe_status") == "failed" or int(shot.get("attempts", {}).get("kf_fail", 0)) >= MAX_ATTEMPTS
    return int(shot.get("attempts", {}).get("kf_end_fail", 0)) >= MAX_ATTEMPTS


def unit_eligible(data: Dict[str, Any], idx: int, kind: str) -> bool:
    shots = data["shots"]
    shot = shots[idx]
    if kind == "end":
        return unit_done(shot, "start")
    if idx == 0:
        return True
    if not unit_done(shots[0], "start"):
        return False                       # самый первый кадр — якорь стиля
    prev = shots[idx - 1]
    if prev["scene"] == shot["scene"]:
        return unit_done(prev, "start")    # внутри сцены — последовательно (опора на предыдущий кадр)
    return True


def build_prompt(data: Dict[str, Any], shot: Dict[str, Any], kind: str) -> str:
    """Копия longscene.stages._build_keyframe_prompt (тест сверяет совпадение)."""
    style = shot.get("style") or data.get("style") or ""
    text = shot["keyframe_prompt"] if kind == "start" else shot["end_keyframe_prompt"]
    chars = {c["id"]: c for c in data.get("character_sheet", [])}
    desc = [chars[c]["description"] for c in shot.get("character_refs", []) if c in chars and chars[c].get("description")]
    parts = [text.strip().rstrip(".")]
    if desc:
        parts.append("Characters: " + "; ".join(d.strip().rstrip(".") for d in desc))
    if style:
        parts.append("Style: " + style.strip().rstrip("."))
    parts.append("Keep the characters and art style identical to the reference images")
    if data.get("negative"):
        parts.append("Avoid: " + data["negative"].strip().rstrip("."))
    return ". ".join(parts) + "."


def continuity_urls(data: Dict[str, Any], idx: int, kind: str) -> List[str]:
    """Копия longscene.stages._continuity_refs, но в виде URL ключевых кадров."""
    shots = data["shots"]
    shot = shots[idx]
    if kind == "end":
        u = shot["urls"].get("keyframe")
        return [u] if u else []
    if idx > 0 and shots[idx - 1]["scene"] == shot["scene"] and shots[idx - 1]["urls"].get("keyframe"):
        return [shots[idx - 1]["urls"]["keyframe"]]
    anchor = shots[0]["urls"].get("keyframe")
    if idx > 0 and anchor:
        return [anchor]
    return []


def keyframe_seed(settings: Dict[str, Any], shot: Dict[str, Any], kind: str) -> Optional[int]:
    seed = shot.get("seed")
    seed = settings.get("seed") if seed is None else seed
    if seed is None:
        return None
    att = shot.get("attempts", {})
    fails = int(att.get("kf_fail" if kind == "start" else "kf_end_fail", 0))
    return int(seed) + int(att.get("kf_variation", 0)) * 100 + fails


def end_url_for(data: Dict[str, Any], idx: int) -> Optional[str]:
    shot = data["shots"][idx]
    if shot.get("end_frame") == "next":
        return data["shots"][idx + 1]["urls"].get("keyframe")
    if shot.get("end_frame") == "own":
        return shot["urls"].get("end_keyframe")
    return None


# ------------------------------------------------------------------------------------------------ фаза keyframes
def run_keyframes(ctx: Ctx, store: Store, pol: Optional[Pollinations], report: Dict[str, Any], max_units: int, cap: float) -> str:
    data = store.data
    st = data["settings"]
    size = (int(st["width"]), int(st["height"]))
    ref_cache: Dict[str, bytes] = {}
    ref_lock = threading.Lock()

    def ref_bytes(spec: str) -> Tuple[str, bytes]:
        with ref_lock:
            if spec in ref_cache:
                return os.path.basename(urlparse(spec).path) or "ref.png", ref_cache[spec]
        raw = pol.public_get(spec) if re.match(r"^https?://", spec) else store.read_repo_file(spec)
        with ref_lock:
            ref_cache[spec] = raw
        return os.path.basename(urlparse(spec).path) or "ref.png", raw

    def one(idx: int, kind: str) -> Dict[str, Any]:
        shot = data["shots"][idx]
        sid = shot["id"]
        key = "keyframe" if kind == "start" else "end_keyframe"
        try:
            if kind == "start" and shot.get("keyframe_image"):
                src = shot["keyframe_image"]
                url = src if re.match(r"^https?://", src) and not SECRET_RE.search(src) else pol.upload(ref_bytes(src)[1], f"{sid}.png", "image/png")
                store.record({"k": "shot", "id": sid, "set": {"keyframe_status": "done", "error": None}, "urls": {key: url}})
                return {"id": sid, "kind": kind, "ok": True, "cost": 0.0}
            cont = continuity_urls(data, idx, kind)
            limit = max(1, int(st.get("max_refs", 6)) - len(cont))
            specs = list(shot.get("resolved_refs", []))[:limit] + cont
            refs = [ref_bytes(sp) for sp in specs]
            prompt = build_prompt(data, shot, kind)
            seed = keyframe_seed(st, shot, kind)
            url, png = pol.image_edit(prompt, st["keyframe_model"], size, seed, refs)
            billed = ctx.price_image
            if not url:
                try:
                    url = pol.upload(png, f"{sid}{'' if kind == 'start' else '_end'}.png", "image/png")
                except GenError as exc:
                    if exc.fatal:
                        raise
                    store.record({"k": "shot", "id": sid, "set": {"error": f"upload: {ctx.clean(exc)}"}, "cost_add": {"keyframe": billed}})
                    return {"id": sid, "kind": kind, "ok": False, "error": f"upload: {ctx.clean(exc)}", "cost": billed}
            ops: Dict[str, Any] = {"k": "shot", "id": sid, "set": {"error": None}, "urls": {key: url}, "cost_add": {"keyframe": billed},
                                   "attempts_add": {key: 1}, "attempts_set": {"kf_fail" if kind == "start" else "kf_end_fail": 0}}
            if kind == "start":
                ops["set"]["keyframe_status"] = "done"
            store.record(ops)
            return {"id": sid, "kind": kind, "ok": True, "cost": billed}
        except GenError as exc:
            if exc.fatal:
                raise
            fail_key = "kf_fail" if kind == "start" else "kf_end_fail"
            if exc.transient:
                store.record({"k": "shot", "id": sid, "set": {"error": ctx.clean(f"keyframe {kind}: {exc}")}})
                return {"id": sid, "kind": kind, "ok": False, "error": ctx.clean(exc), "transient": True, "cost": 0.0}
            fails = int(data["shots"][idx].get("attempts", {}).get(fail_key, 0)) + 1
            op: Dict[str, Any] = {"k": "shot", "id": sid, "set": {"error": ctx.clean(f"keyframe {kind}: {exc}")}, "attempts_add": {key: 1},
                                  "attempts_set": {fail_key: fails}}
            if fails >= MAX_ATTEMPTS and kind == "start":
                op["set"]["keyframe_status"] = "failed"
            store.record(op)
            return {"id": sid, "kind": kind, "ok": False, "error": ctx.clean(exc), "cost": 0.0}

    processed = 0
    state = "working"
    while processed < max_units:
        units = [(i, k) for (i, k) in kf_units(data)
                 if not unit_done(data["shots"][i], k) and not unit_failed(data["shots"][i], k, ctx.retry_failed) and unit_eligible(data, i, k)]
        if ctx.retry_failed:  # сбросить счётчик подряд идущих ошибок у повторяемых
            for i, k in units:
                fk = "kf_fail" if k == "start" else "kf_end_fail"
                if int(data["shots"][i].get("attempts", {}).get(fk, 0)) >= MAX_ATTEMPTS:
                    store.record({"k": "shot", "id": data["shots"][i]["id"], "attempts_set": {fk: 0},
                                  "set": {"keyframe_status": "pending"} if k == "start" else {}})
        if not units:
            if any(unit_failed(data["shots"][i], k, False) and not unit_done(data["shots"][i], k) for i, k in kf_units(data)):
                state = "failed_shots"   # остальные кадры ждут упавший (якорь/предыдущий в сцене)
            break
        if ctx.left_soft() < 18 and processed > 0:
            state = "time"
            break
        room = max_units - processed
        batch: List[Tuple[int, str]] = []
        seen_scene = set()
        for i, k in units:   # в одном раунде — не больше одного кадра на сцену (они зависят друг от друга)
            sc = data["shots"][i]["scene"]
            if sc in seen_scene and k == "start":
                continue
            seen_scene.add(sc)
            batch.append((i, k))
            if len(batch) >= room:
                break
        # бюджет
        if spent_total(data) + ctx.price_image * len(batch) > cap + 1e-9:
            allowed = int((cap - spent_total(data)) / ctx.price_image + 1e-9)
            if allowed <= 0:
                state = "budget_blocked"
                break
            batch = batch[:allowed]
        if ctx.dry_run:
            report["would_generate"] = report.get("would_generate", []) + [f"{data['shots'][i]['id']}{'' if k == 'start' else '_end'}" for i, k in batch]
            processed += len(batch)
            # в dry-run не двигаемся дальше (зависимости не выполнятся)
            state = "dry_run"
            break
        results: List[Dict[str, Any]] = []
        errors_fatal: List[GenError] = []
        with ThreadPoolExecutor(max_workers=max(1, len(batch))) as pool:
            futs = [pool.submit(one, i, k) for i, k in batch]
            for f in futs:
                try:
                    results.append(f.result())
                except GenError as exc:
                    errors_fatal.append(exc)
        store.save(f"longscene {ctx.rid}: keyframes +{sum(1 for r in results if r['ok'])}")
        for r in results:
            report.setdefault("completed" if r["ok"] else "errors", []).append(
                f"{r['id']}{'' if r['kind'] == 'start' else '_end'}" if r["ok"] else f"{r['id']}: {r.get('error')}")
        processed += len(batch)
        if errors_fatal:
            raise errors_fatal[0]
        if any(r.get("transient") for r in results):
            state = "rate_limited"
            break
        if ctx.left_soft() < 18:
            state = "time"
            break
    if state == "working" and not ctx.dry_run:
        left = [(i, k) for (i, k) in kf_units(data) if not unit_done(data["shots"][i], k)]
        if left and not any(not unit_failed(data["shots"][i], k, ctx.retry_failed) and unit_eligible(data, i, k) for i, k in left):
            state = "failed_shots"   # дальше идти некуда: оставшиеся кадры ждут упавший
    return state


# ------------------------------------------------------------------------------------------------ фаза clips
def run_clips(ctx: Ctx, store: Store, pol: Optional[Pollinations], report: Dict[str, Any], max_submit: int, max_inflight: int, cap: float) -> str:
    data = store.data
    st = data["settings"]
    clip_cost = lambda s: float(s["duration"]) * ctx.price_video_s  # noqa: E731
    ai = [i for i, s in enumerate(data["shots"]) if s["mode"] == "ai_video"]
    submitted_total = 0
    state = "working"
    send_error = False

    def poll_one(i: int) -> Optional[Dict[str, Any]]:
        shot = data["shots"][i]
        sid, jid = shot["id"], shot.get("job_id")
        try:
            status = pol.job(jid)
        except GenError as exc:
            if exc.code == 404:   # задача истекла/неизвестна — отправим заново
                store.record({"k": "shot", "id": sid, "set": {"clip_status": "pending", "job_id": None, "error": "job expired (404): resubmit"}})
                return {"id": sid, "event": "gone"}
            if exc.fatal:
                raise
            return {"id": sid, "event": "poll_error", "error": ctx.clean(exc)}
        s = str(status.get("status", "")).lower()
        if s in ("succeeded", "completed", "success"):
            try:
                url = pol.clip_url(jid, status)
            except GenError as exc:
                if exc.fatal:
                    raise
                return {"id": sid, "event": "poll_error", "error": ctx.clean(exc)}
            store.record({"k": "shot", "id": sid, "set": {"clip_status": "generated", "job_id": None, "error": None}, "urls": {"clip": url},
                          "cost_add": {"clip": clip_cost(shot)}})
            return {"id": sid, "event": "generated"}
        if s in ("failed", "error", "cancelled", "canceled"):
            err = status.get("error")
            err = err.get("message") if isinstance(err, dict) else err
            att = int(shot.get("attempts", {}).get("clip", 0))
            store.record({"k": "shot", "id": sid, "set": {"clip_status": "failed" if att >= MAX_ATTEMPTS else "pending", "job_id": None,
                                                          "error": ctx.clean(f"job failed: {err or s}")}})
            return {"id": sid, "event": "failed", "error": ctx.clean(err or s)}
        return None

    def submit_one(i: int) -> Dict[str, Any]:
        shot = data["shots"][i]
        sid = shot["id"]
        start_url = shot["urls"].get("keyframe")
        if not start_url:
            store.record({"k": "shot", "id": sid, "set": {"error": "нет URL ключевого кадра (сгенерируйте кадры в Coze или стадией keyframes)"}})
            return {"id": sid, "event": "no_keyframe"}
        end_url = end_url_for(data, i)
        if shot.get("end_frame") in ("next", "own") and not end_url:
            store.record({"k": "shot", "id": sid, "set": {"error": "нет URL конечного ключевого кадра"}})
            return {"id": sid, "event": "no_keyframe"}
        var = int(shot.get("attempts", {}).get("variation", 0))
        prompt = shot["prompt"] if var == 0 else f"{shot['prompt']} (variation {var + 1})"
        jid, data_bytes = pol.submit_video(prompt, st["video_model"], int(shot["duration"]), start_url, end_url, int(st["width"]), int(st["height"]))
        if jid:
            store.record({"k": "shot", "id": sid, "set": {"clip_status": "submitted", "job_id": jid, "error": None}, "attempts_add": {"clip": 1}})
            return {"id": sid, "event": "submitted"}
        url = pol.upload(data_bytes, f"{sid}.mp4", "video/mp4")   # результат был в кэше (HTTP 200)
        store.record({"k": "shot", "id": sid, "set": {"clip_status": "generated", "job_id": None, "error": None}, "urls": {"clip": url},
                      "attempts_add": {"clip": 1}, "cost_add": {"clip": clip_cost(shot)}})
        return {"id": sid, "event": "generated"}

    while True:
        changed = False
        # 1) опрос отправленных ранее
        inflight = [i for i in ai if data["shots"][i].get("clip_status") == "submitted" and data["shots"][i].get("job_id")]
        if inflight and not ctx.dry_run:
            fatal: List[GenError] = []
            with ThreadPoolExecutor(max_workers=min(8, len(inflight))) as pool:
                futs = [pool.submit(poll_one, i) for i in inflight]
                for f in futs:
                    try:
                        r = f.result()
                    except GenError as exc:
                        fatal.append(exc)
                        continue
                    if r:
                        changed = True
                        if r["event"] == "generated":
                            report.setdefault("completed", []).append(r["id"])
                        elif r["event"] in ("failed", "poll_error"):
                            report.setdefault("errors", []).append(f"{r['id']}: {r.get('error')}")
            if changed:
                store.save(f"longscene {ctx.rid}: clips poll")
            if fatal:
                raise fatal[0]
        # 2) новые отправки
        inflight_n = sum(1 for i in ai if data["shots"][i].get("clip_status") == "submitted")
        todo = [i for i in ai if data["shots"][i].get("clip_status") in (None, "pending", "")
                or (ctx.retry_failed and data["shots"][i].get("clip_status") in ("failed", "flagged"))]
        if ctx.retry_failed:
            for i in todo:
                if data["shots"][i].get("clip_status") in ("failed", "flagged"):
                    store.record({"k": "shot", "id": data["shots"][i]["id"], "set": {"clip_status": "pending"}, "attempts_set": {"clip": 0}})
        todo = [i for i in todo if int(data["shots"][i].get("attempts", {}).get("clip", 0)) < MAX_ATTEMPTS or ctx.retry_failed]
        slots = min(max_submit - submitted_total, max_inflight - inflight_n)
        to_send: List[int] = []
        committed = sum(clip_cost(data["shots"][i]) for i in ai if data["shots"][i].get("clip_status") == "submitted")
        for i in todo:
            if len(to_send) >= slots:
                break
            if spent_total(data) + committed + clip_cost(data["shots"][i]) > cap + 1e-9:
                state = "budget_blocked"
                break
            committed += clip_cost(data["shots"][i])
            to_send.append(i)
        if to_send and ctx.dry_run:
            report["would_submit"] = [data["shots"][i]["id"] for i in to_send]
            return "dry_run"
        if to_send:
            fatal2: List[GenError] = []
            with ThreadPoolExecutor(max_workers=min(4, len(to_send))) as pool:
                futs = [pool.submit(submit_one, i) for i in to_send]
                for f in futs:
                    try:
                        r = f.result()
                    except GenError as exc:
                        if exc.fatal:
                            fatal2.append(exc)
                        else:   # 429/сеть/5xx на одной отправке не должны ронять вызов: запомнить и выйти из цикла
                            state = "rate_limited" if exc.transient or exc.code in (429, 503) else "submit_error"
                            send_error = True
                            report.setdefault("errors", []).append(ctx.clean(exc))
                        continue
                    if r["event"] in ("submitted", "generated"):
                        submitted_total += 1
                        report.setdefault("submitted", []).append(r["id"])
                    else:
                        report.setdefault("errors", []).append(f"{r['id']}: {r['event']}")
            store.save(f"longscene {ctx.rid}: clips submit +{submitted_total}")   # job_id сохраняем СРАЗУ
            changed = True
            if fatal2:
                raise fatal2[0]
        inflight_n = sum(1 for i in ai if data["shots"][i].get("clip_status") == "submitted")
        if send_error or (state in ("rate_limited", "budget_blocked") and not inflight_n):
            break
        waiting = [i for i in ai if data["shots"][i].get("clip_status") in (None, "pending", "")
                   and int(data["shots"][i].get("attempts", {}).get("clip", 0)) < MAX_ATTEMPTS]
        if not inflight_n and (not waiting or submitted_total >= max_submit):
            break
        if ctx.dry_run or ctx.left_soft() < ctx.poll_interval + 3:
            break
        if state == "rate_limited":
            break
        time.sleep(ctx.poll_interval)
    return state


# ------------------------------------------------------------------------------------------------ сводка
def progress(data: Dict[str, Any], retry: bool = False) -> Dict[str, Any]:
    shots = data["shots"]
    units = kf_units(data)
    ai = [s for s in shots if s["mode"] == "ai_video"]
    cs = lambda s: s.get("clip_status")  # noqa: E731
    return {
        "shots": len(shots), "keyframes_done": sum(1 for i, k in units if unit_done(shots[i], k)), "keyframes_total": len(units),
        "keyframes_failed": sum(1 for i, k in units if unit_failed(shots[i], k, False) and not unit_done(shots[i], k)),
        "ai_total": len(ai), "clips_ready": sum(1 for s in ai if cs(s) in ("generated", "done")),
        "clips_inflight": sum(1 for s in ai if cs(s) == "submitted"),
        "clips_pending": sum(1 for s in ai if cs(s) in (None, "pending", "")),
        "clips_failed": sum(1 for s in ai if cs(s) in ("failed", "flagged")),
        "local_shots": sum(1 for s in shots if s["mode"] != "ai_video"),
    }


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    p = {k: ("" if v is None else v) for k, v in dict(params or {}).items()}
    ctx = Ctx(p)
    try:
        if not ID_RE.match(ctx.rid):
            raise GenError("request_id: только A-Za-z0-9._- (до 64 символов)", fatal=True)
        if not REPO_RE.match(ctx.repo):
            raise GenError("scenes_repo должен быть вида owner/name", fatal=True)
        if not ctx.gh_token:
            raise GenError("не задан github_token (Contents: Read and write на репозиторий сцен)", fatal=True)
        phase = str(p.get("phase") or "auto")
        if phase not in ("auto", "keyframes", "clips"):
            raise GenError("phase: auto | keyframes | clips", fatal=True)
        pol = None if ctx.dry_run and not ctx.key else Pollinations(ctx)
        store = Store(ctx)
        store.load()
        data = store.data
        cap = float(p.get("budget_cap") or data.get("settings", {}).get("budget_cap") or 2.5)
        report: Dict[str, Any] = {}
        start_spent = spent_total(data)
        pr = progress(data, ctx.retry_failed)
        gate = (data.get("gate") or {}).get("keyframes", "pending")
        if phase == "auto":
            phase = "keyframes" if pr["keyframes_done"] + pr["keyframes_failed"] < pr["keyframes_total"] or (pr["keyframes_failed"] and ctx.retry_failed) else "clips"
        state = "working"
        if phase == "keyframes":
            state = run_keyframes(ctx, store, pol, report, max(1, _int(p.get("max_units"), 3)), cap)
            pr = progress(data, ctx.retry_failed)
            if pr["keyframes_done"] == pr["keyframes_total"] and not ctx.dry_run:
                if (data.get("gate") or {}).get("keyframes") != "approved":
                    store.record({"k": "gate", "state": "awaiting_approval"})
                state = "awaiting_approval" if (data.get("gate") or {}).get("keyframes") != "approved" else "keyframes_done"
        else:
            if gate != "approved":
                state = "gate_waiting"
            elif pr["keyframes_done"] < pr["keyframes_total"]:
                state = "need_keyframes"
            else:
                state = run_clips(ctx, store, pol, report, max(1, _int(p.get("max_submit"), 4)), max(1, _int(p.get("max_inflight"), 4)), cap)
            pr = progress(data, ctx.retry_failed)
            if state == "working" and pr["ai_total"] == pr["clips_ready"]:
                state = "clips_done"
        if not ctx.dry_run:
            store.record({"k": "generator", "set": {"by": "coze", "last_call": now_iso(), "phase": phase, "state": state}})
            store.save(f"longscene {ctx.rid}: {phase} {state}")
        return finish(ctx, data, phase, state, report, cap, start_spent, store)
    except GenError as exc:
        return {"ok": False, "error": ctx.clean(exc), "fatal": exc.fatal, "continue": bool(exc.transient and not exc.fatal),
                "message": ctx.clean(exc)}
    except Exception as exc:  # noqa: BLE001 — Coze-нода не должна падать без ответа
        return {"ok": False, "error": ctx.clean(f"{type(exc).__name__}: {exc}"), "continue": False}


MESSAGES = {
    "awaiting_approval": ("Ключевые кадры готовы. Покажите превью (longscene_control status) и одобрите: action=approve, либо action=redo redo_shots=…", False),
    "keyframes_done": ("Ключевые кадры готовы и одобрены — продолжайте (phase=auto) для видео-клипов.", True),
    "gate_waiting": ("Ворота не одобрены: видео не отправляется. Сначала longscene_control action=approve.", False),
    "need_keyframes": ("Не все ключевые кадры готовы — вызовите phase=keyframes.", True),
    "clips_done": ("Все ИИ-клипы сгенерированы. Запустите сборку: longscene_control action=assemble (Actions, без ключа).", False),
    "budget_blocked": ("Достигнут budget_cap — новые платные запросы не отправлены. Увеличьте budget_cap, если это ожидаемо.", False),
    "rate_limited": ("Pollinations просит подождать (429/503). Повторите вызов через минуту.", True),
    "time": ("Остановка по времени вызова — повторите вызов.", True),
    "dry_run": ("dry_run: запросов к Pollinations не было.", False),
    "failed_shots": ("Часть кадров/клипов не удалась после повторов: retry_failed=true повторит их (клипы: либо assemble с allow_fallback).", False),
    "submit_error": ("Pollinations вернул ошибку при отправке (временная?) — повторите вызов.", True),
    "working": ("Работа идёт — повторите вызов.", True),
}


def finish(ctx: Ctx, data: Dict[str, Any], phase: str, state: str, report: Dict[str, Any], cap: float, start_spent: float, store: Store) -> Dict[str, Any]:
    pr = progress(data, ctx.retry_failed)
    msg, cont = MESSAGES.get(state, ("", False))
    problems = [{"id": s["id"], "status": s["status"], "error": (s.get("error") or "")[:160]}
                for s in data["shots"] if s.get("status") in ("failed", "flagged") or (s.get("error") and s.get("status") != "done" and s.get("clip_status") != "generated")][:20]
    if state == "working" and pr["clips_inflight"] == 0 and phase == "clips" and pr["clips_pending"] == 0 and pr["clips_failed"]:
        state, msg, cont = "failed_shots", "Часть клипов не удалась после повторов: retry_failed=true повторит их или собирайте с allow_fallback.", False
    if state == "working" and phase == "keyframes" and pr["keyframes_failed"] and pr["keyframes_done"] + pr["keyframes_failed"] == pr["keyframes_total"]:
        state, msg, cont = "failed_shots", "Часть ключевых кадров не удалась после повторов: retry_failed=true повторит их.", False
    spent = spent_total(data)
    out = {
        "ok": True, "phase": phase, "state": state, "continue": cont, "message": msg, "request_id": ctx.rid,
        "progress": pr, "gate": (data.get("gate") or {}).get("keyframes", "pending"),
        "cost_spent": round(spent, 4), "cost_this_call": round(spent - start_spent, 4), "budget_cap": cap,
        "cost_note": "расчёт по тарифу (pollen), не выписка биллинга",
        "submitted": report.get("submitted", []), "completed": report.get("completed", []), "errors": report.get("errors", [])[:10],
        "problems": problems, "elapsed_s": round(ctx.elapsed(), 1), "manifest_saves": store.saves, "dry_run": ctx.dry_run,
    }
    for k in ("would_generate", "would_submit"):
        if k in report:
            out[k] = report[k]
    return out


INFRA_KEYS = {"github_token", "scenes_token", "poll_key", "scenes_repo", "scenes_ref", "api_base", "media_base", "github_api_base"}
TEXT_KEYS = {"request_id", "phase", "max_units", "max_submit", "max_inflight", "budget_cap", "time_budget_s", "poll_interval",
             "retry_failed", "dry_run"}


def parse_command(q: str) -> Dict[str, str]:
    """`[LONGSCENE generate mira-1 phase=keyframes max_units=2]` — первое слово generate, второе request_id."""
    m = re.search(r"\[LONGSCENE\s+([^\]]*)\]", q or "", re.I)
    if not m:
        return {}
    out: Dict[str, str] = {}
    pos: List[str] = []
    for tok in m.group(1).split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            if k in TEXT_KEYS:
                out[k] = v
        else:
            pos.append(tok)
    if len(pos) > 1:
        out["request_id"] = pos[1]
    return out


def render_answer(r: Dict[str, Any]) -> str:
    if not r.get("ok"):
        return "[LongScene/generate] Ошибка: " + str(r.get("error") or "неизвестно") + (" (повторите вызов)" if r.get("continue") else "")
    pr = r.get("progress", {})
    lines = [f"[LongScene/generate] {r['phase']} → {r['state']}: {r.get('message')}",
             f"Ключевые кадры {pr.get('keyframes_done')}/{pr.get('keyframes_total')}; ИИ-клипы готово {pr.get('clips_ready')}/{pr.get('ai_total')}, "
             f"в работе {pr.get('clips_inflight')}, ожидают {pr.get('clips_pending')}, ошибок {pr.get('clips_failed')}; "
             f"потрачено ~{r.get('cost_spent')} из {r.get('budget_cap')} pollen (за вызов {r.get('cost_this_call')})"]
    if r.get("completed"):
        lines.append("Готово в этом вызове: " + ", ".join(r["completed"]))
    if r.get("submitted"):
        lines.append("Отправлено: " + ", ".join(r["submitted"]))
    for e in r.get("errors", [])[:5]:
        lines.append("  ! " + str(e))
    lines.append("Нужен ещё вызов: " + ("ДА (напишите «продолжай» / повторите [LONGSCENE generate …])" if r.get("continue") else "нет"))
    return "\n".join(lines)


async def main(args):
    """Точка входа Code-ноды Coze. Входы ноды: q (USER_INPUT), github_token, poll_key, scenes_repo, request_id [, budget_cap ...].
    Выходы (объявите в ноде): answer (String), cont (Boolean), state (String), result_json (String)."""
    params = dict(getattr(args, "params", {}) or {})
    cmd = parse_command(str(params.pop("q", "") or ""))
    merged = dict(params)
    merged.update({k: v for k, v in cmd.items() if k in TEXT_KEYS and k not in INFRA_KEYS})
    res = run(merged)
    return {"answer": render_answer(res), "cont": bool(res.get("continue")), "state": str(res.get("state") or ("error" if not res.get("ok") else "")),
            "result_json": json.dumps(res, ensure_ascii=False)}
