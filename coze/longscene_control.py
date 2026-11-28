"""Coze Code-нода (Python): управление длинной сценой — запуск workflow long-scene.yml, статус, одобрение.

Каждый вызов короткий (несколько HTTP-запросов, таймаут 12 с каждый, итого заведомо < 30 с): подходит под лимиты
Code-ноды Coze и шлюза (callTimeoutSec ~170 с). Ожидания нет — Coze опрашивает action=status сам.

Два режима генерации (параметр `mode`), состояние общее — manifest.json в приватном репозитории:
  mode="actions" (по умолчанию) — генерирует GitHub Actions (секрет POLLINATIONS_API_KEY в репо); start/approve запускают workflow.
  mode="coze" — генерирует Coze-нода coze/longscene_generate.py (ключ остаётся в Coze); Actions делает только plan и assemble БЕЗ ключа
                (workflow запускается с generate=false). approve в этом режиме пишет ворота прямо в manifest (без запуска Actions).

Действия (параметр `action`):
  start    — запустить workflow. mode=actions: stage "all" (ключевые кадры и СТОП У ВОРОТ, видео не тратится).
             mode=coze: stage "plan" (проверка, смета, manifest) — дальше вызывайте longscene_generate (цикл) до awaiting_approval.
  status   — прочитать manifest из приватного репозитория и последний запуск workflow: счётчики, потрачено, ворота, превью
             ключевых кадров, клипы (generated/в полёте), проблемные кадры, next_step.
  approve  — одобрить ключевые кадры. mode=actions: workflow stage="all", approve=true. mode=coze: gate=approved в manifest.
  redo     — отклонить ключевые кадры redo_shots="s05,s09": сброс (запуск workflow stage=plan/keyframes с redo); ворота закрываются.
  assemble — mode=coze (и вообще): workflow stage="assemble" без ключа: скачивает кадры/клипы по URL из manifest, рисует
             kenburns/still, склеивает; audio_path, allow_fallback поддерживаются.

Токены НЕ хранятся в коде: передавайте входными параметрами ноды (из секретов Coze).
  github_token  fine-grained PAT на публичный репозиторий кода: Actions = Read and write (+ Metadata: Read)
  scenes_token  PAT на приватный репозиторий сцен: Contents = Read (если пусто — используется github_token)

Минимальные входные параметры:
  start:   github_token, repo ("vadybulu-web/blender-pollinations"), scenes_repo ("vadybulu-web/blender-scenes"), request_id, shots_path
  status:  github_token (или scenes_token), repo, scenes_repo, request_id
  approve: как start, без shots_path (manifest уже в приватном репозитории); в mode=coze токену нужен Contents: Read and write на scenes_repo
Необязательные: scenes_ref (main), ref (ветка с workflow, main), stage, max_parallel, audio_path, allow_fallback,
  upload_artifact, push_results (по умолчанию true), redo_shots, preview_limit (12), mode (actions|coze), workflow_file, api_base.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import time
from typing import Any, Dict, List, Optional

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


DEFAULT_API = "https://api.github.com"
DEFAULT_WORKFLOW = "long-scene.yml"
HTTP_TIMEOUT = 12
STAGES = ("plan", "keyframes", "clips", "assemble", "all")
MODES = ("actions", "coze")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
PATH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


class ControlError(RuntimeError):
    pass


def _bool(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "y", "да")


def _headers(token: str, raw: bool = False) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "coze-longscene"}


def _clean(text: str, *secrets: str) -> str:
    for s in secrets:
        if s and len(s) >= 4:
            text = text.replace(s, "***")
    return re.sub(r"(ghp_|github_pat_|gho_|ghs_)[A-Za-z0-9_]{10,}", "***", text)


def _call(method: str, url: str, token: str, raw: bool = False, **kwargs: Any) -> Resp:
    try:
        return http(method, url, headers=_headers(token, raw), timeout=HTTP_TIMEOUT, **kwargs)
    except NetError as exc:
        raise ControlError(_clean(f"сеть: {exc}", token)) from exc


def _need(params: Dict[str, Any], *names: str) -> None:
    missing = [n for n in names if not params.get(n)]
    if missing:
        raise ControlError("не хватает параметров: " + ", ".join(missing))


def _validate_common(p: Dict[str, Any]) -> None:
    _need(p, "repo", "scenes_repo", "request_id")
    if not REPO_RE.match(p["repo"]) or not REPO_RE.match(p["scenes_repo"]):
        raise ControlError("repo и scenes_repo должны быть вида owner/name")
    if not ID_RE.match(p["request_id"]):
        raise ControlError("request_id: только A-Za-z0-9._- (до 64 символов)")
    for key in ("shots_path", "audio_path"):
        v = p.get(key)
        if v and (v.startswith("/") or ".." in v or not PATH_RE.match(v)):
            raise ControlError(f"{key}: относительный путь без '..'")
    if p.get("redo_shots") and not re.fullmatch(r"[A-Za-z0-9_,-]+", p["redo_shots"]):
        raise ControlError("redo_shots: id кадров через запятую")


def build_inputs(p: Dict[str, Any], stage: str, approve: bool, redo: str = "", generate: bool = True) -> Dict[str, str]:
    inputs = {
        "request_id": p["request_id"], "scenes_repo": p["scenes_repo"], "scenes_ref": p.get("scenes_ref", "main"),
        "shots_path": p.get("shots_path", ""), "stage": stage, "approve": "true" if approve else "false",
        "redo_shots": redo, "generate": "true" if generate else "false", "max_parallel": str(p.get("max_parallel", 4)), "audio_path": p.get("audio_path", ""),
        "allow_fallback": "true" if _bool(p.get("allow_fallback", False)) else "false",
        "upload_artifact": "true" if _bool(p.get("upload_artifact", False)) else "false",
        "push_results": "true" if _bool(p.get("push_results", True)) else "false",
    }
    return inputs


def dispatch(p: Dict[str, Any], inputs: Dict[str, str]) -> None:
    api = p.get("api_base", DEFAULT_API)
    url = f"{api}/repos/{p['repo']}/actions/workflows/{p.get('workflow_file', DEFAULT_WORKFLOW)}/dispatches"
    resp = _call("POST", url, p["github_token"], json_body={"ref": p.get("ref", "main"), "inputs": inputs})
    if resp.status_code != 204:
        raise ControlError(_clean(f"dispatch: HTTP {resp.status_code}: {resp.text[:200]}", p["github_token"]))


def find_run(p: Dict[str, Any], attempts: int = 1, delay: float = 2.0) -> Optional[Dict[str, Any]]:
    api = p.get("api_base", DEFAULT_API)
    url = f"{api}/repos/{p['repo']}/actions/workflows/{p.get('workflow_file', DEFAULT_WORKFLOW)}/runs"
    prefix = f"LongScene {p['request_id']} "
    for i in range(max(1, attempts)):
        resp = _call("GET", url, p["github_token"], params={"event": "workflow_dispatch", "per_page": 20})
        if resp.status_code == 200:
            for run in resp.json().get("workflow_runs", []):
                if str(run.get("display_title", "")).startswith(prefix):
                    return run
        elif resp.status_code in (401, 403, 404):
            raise ControlError(_clean(f"runs: HTTP {resp.status_code} (проверьте github_token и repo)", p["github_token"]))
        if i + 1 < attempts:
            time.sleep(delay)
    return None


def _run_info(run: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not run:
        return {"found": False}
    return {"found": True, "run_id": run.get("id"), "status": run.get("status"), "conclusion": run.get("conclusion"),
            "title": run.get("display_title"), "url": run.get("html_url"), "created_at": run.get("created_at")}


def fetch_manifest(p: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    api = p.get("api_base", DEFAULT_API)
    token = p.get("scenes_token") or p["github_token"]
    path = f"results/{p['request_id']}/manifest.json"
    resp = _call("GET", f"{api}/repos/{p['scenes_repo']}/contents/{path}", token, raw=True, params={"ref": p.get("scenes_ref", "main")})
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise ControlError(_clean(f"manifest: HTTP {resp.status_code} (нужен scenes_token с Contents: Read)", token))
    try:
        return resp.json()
    except ValueError:
        raise ControlError("manifest: ответ не JSON")


def approve_in_manifest(p: Dict[str, Any]) -> Dict[str, Any]:
    """mode=coze: ворота одобрения пишутся прямо в manifest.json (contents API, PUT с sha). Без запуска Actions."""
    api = p.get("api_base", DEFAULT_API)
    token = p.get("scenes_token") or p["github_token"]
    url = f"{api}/repos/{p['scenes_repo']}/contents/results/{p['request_id']}/manifest.json"
    for attempt in range(3):
        resp = _call("GET", url, token, params={"ref": p.get("scenes_ref", "main")})
        if resp.status_code == 404:
            raise ControlError("manifest не найден: сначала action=start (plan)")
        if resp.status_code != 200:
            raise ControlError(_clean(f"manifest: HTTP {resp.status_code} (нужен токен с Contents: Read and write)", token))
        body = resp.json()
        try:
            data = json.loads(base64.b64decode(body["content"]).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ControlError("manifest: не удалось прочитать содержимое") from exc
        pending = [s["id"] for s in data.get("shots", []) if s.get("keyframe_status") != "done"]
        pending += [s["id"] + "_end" for s in data.get("shots", []) if s.get("mode") == "ai_video" and s.get("end_frame") == "own"
                    and not s.get("urls", {}).get("end_keyframe") and not s.get("files", {}).get("end_keyframe")]
        if pending:
            raise ControlError("нельзя одобрить: ключевые кадры не готовы: " + ", ".join(pending[:12]))
        data["gate"] = {"keyframes": "approved", "approved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        data["updated"] = data["gate"]["approved_at"]
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        put = _call("PUT", url, token, json_body={"message": f"longscene {p['request_id']}: keyframes approved",
                                              "content": base64.b64encode(payload.encode("utf-8")).decode(), "sha": body["sha"],
                                              "branch": p.get("scenes_ref", "main")})
        if put.status_code in (200, 201):
            return {"gate": "approved"}
        if put.status_code in (409, 422) and attempt < 2:
            continue
        raise ControlError(_clean(f"manifest PUT: HTTP {put.status_code} (нужен Contents: Read and write)", token))
    raise ControlError("manifest менялся во время записи, повторите")


def summarize_manifest(p: Dict[str, Any], manifest: Dict[str, Any]) -> Dict[str, Any]:
    shots = manifest.get("shots", [])
    counts: Dict[str, int] = {}
    spent = 0.0
    for s in shots:
        counts[s.get("status", "pending")] = counts.get(s.get("status", "pending"), 0) + 1
        spent += float(s.get("cost", {}).get("keyframe", 0) or 0) + float(s.get("cost", {}).get("clip", 0) or 0)
    total = len(shots)
    done, failed, flagged = counts.get("done", 0), counts.get("failed", 0), counts.get("flagged", 0)
    limit = int(p.get("preview_limit", 12))
    previews: List[Dict[str, Any]] = []
    blob = f"https://github.com/{p['scenes_repo']}/blob/{p.get('scenes_ref', 'main')}/results/{p['request_id']}/"
    for s in shots:
        if (s.get("files", {}).get("keyframe") or s.get("urls", {}).get("keyframe")) and len(previews) < limit:
            previews.append({"id": s["id"], "mode": s["mode"], "image_url": s.get("urls", {}).get("keyframe"),
                             "repo_link": (blob + s["files"]["keyframe"]) if s.get("files", {}).get("keyframe") else None,
                             "prompt": s.get("keyframe_prompt")})
    problems = [{"id": s["id"], "status": s["status"], "error": (s.get("error") or "")[:200], "attempts": s.get("attempts", {}).get("clip", 0)}
                for s in shots if s.get("status") in ("failed", "flagged")]
    assembly = manifest.get("assembly", {}) or {}
    ai = [s for s in shots if s.get("mode") == "ai_video"]
    clips = {"ai_total": len(ai), "generated_or_done": sum(1 for s in ai if s.get("clip_status") in ("generated", "done")),
             "in_flight": sum(1 for s in ai if s.get("clip_status") == "submitted"),
             "pending": sum(1 for s in ai if s.get("clip_status") in (None, "pending", "")),
             "failed": sum(1 for s in ai if s.get("clip_status") in ("failed", "flagged"))}
    return {
        "clips": clips, "generator": manifest.get("generator"),
        "total_shots": total, "done": done, "failed": failed, "flagged": flagged,
        "pending": total - done - failed - flagged, "by_status": counts,
        "keyframes_done": sum(1 for s in shots if s.get("keyframe_status") == "done"),
        "gate": (manifest.get("gate") or {}).get("keyframes", "pending"),
        "cost_spent": round(spent, 4), "cost_note": "оценка по тарифу (pollen), не выписка биллинга",
        "keyframe_previews": previews, "problems": problems,
        "final_video": (blob + assembly["output"]) if assembly.get("status") == "done" and assembly.get("output") else None,
        "final_duration_s": assembly.get("duration"), "updated": manifest.get("updated"),
        "next_step": _next_step(counts, total, manifest),
    }


def _next_step(counts: Dict[str, int], total: int, manifest: Dict[str, Any]) -> str:
    gate = (manifest.get("gate") or {}).get("keyframes")
    shots = manifest.get("shots", [])
    ai = [s for s in shots if s.get("mode") == "ai_video"]
    if (manifest.get("assembly") or {}).get("status") == "done":
        return "готово: видео собрано (final_video)"
    kf = sum(1 for s in shots if s.get("keyframe_status") == "done")
    if kf < total:
        return "ключевые кадры ещё не готовы: вызывайте longscene_generate (mode=coze) в цикле или дождитесь запуска Actions"
    if gate != "approved":
        return "ключевые кадры ждут одобрения: покажите превью пользователю, затем action=approve (или redo с redo_shots)"
    if any(s.get("clip_status") in ("failed", "flagged") for s in ai):
        return "есть проблемные клипы: longscene_generate с retry_failed=true (или action=assemble с allow_fallback=true)"
    if any(s.get("clip_status") in (None, "pending", "", "submitted") for s in ai):
        return "клипы генерируются/ждут отправки: продолжайте longscene_generate (mode=coze) или опрашивайте status (Actions)"
    return "все ИИ-клипы готовы: action=assemble (Actions скачает кадры/клипы по URL и склеит; ключ не нужен)"


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Чистая функция (без Coze-обвязки) — удобна для тестов."""
    p = {k: ("" if v is None else v) for k, v in dict(params or {}).items()}
    token = str(p.get("github_token", ""))
    try:
        action = p.get("action", "status")
        if action not in ("start", "status", "approve", "redo", "assemble"):
            raise ControlError("action должен быть start | status | approve | redo | assemble")
        if not token and not (action == "status" and p.get("scenes_token")):
            raise ControlError("не задан github_token")
        _validate_common(p)
        mode = p.get("mode") or "actions"
        if mode not in MODES:
            raise ControlError("mode должен быть actions | coze")
        if action == "status":
            out: Dict[str, Any] = {"ok": True, "action": "status", "request_id": p["request_id"]}
            if token:
                try:
                    out["run"] = _run_info(find_run(p))
                except ControlError as exc:   # нет прав на Actions не мешает прочитать manifest
                    out["run"] = {"found": False, "error": _clean(str(exc), token)}
            manifest = fetch_manifest(p) if (p.get("scenes_token") or token) else None
            if manifest is None:
                out.update({"manifest": "not_found", "message": "manifest ещё не создан (запуск идёт или не стартовал)"})
            else:
                out["manifest"] = "ok"
                out.update(summarize_manifest(p, manifest))
            return out
        # --- действия ---
        generate = mode == "actions"
        if action == "approve" and mode == "coze":
            res = approve_in_manifest(p)
            return {"ok": True, "action": "approve", "mode": mode, "request_id": p["request_id"], "gate": res["gate"],
                    "message": "ключевые кадры одобрены (manifest); теперь вызывайте longscene_generate (phase=auto) для видео-клипов"}
        if action == "start":
            _need(p, "shots_path")
            stage = p.get("stage") or ("all" if generate else "plan")
            inputs = build_inputs(p, stage, approve=False, generate=generate)
        elif action == "approve":
            stage = p.get("stage") or "all"
            inputs = build_inputs(p, stage, approve=True, generate=generate)
        elif action == "assemble":
            stage = "assemble"
            inputs = build_inputs(p, stage, approve=False, generate=False)   # сборка по URL из manifest: ключ в запуск не передаётся
        else:  # redo
            _need(p, "redo_shots")
            stage = "keyframes" if generate else "plan"   # в coze-режиме Actions только сбрасывает кадры (бесплатно), заново делает Coze
            inputs = build_inputs(p, stage, approve=False, redo=p["redo_shots"], generate=generate)
        if stage not in STAGES:
            raise ControlError("stage должен быть одним из: " + ", ".join(STAGES))
        dispatch(p, inputs)
        run = find_run(p, attempts=int(p.get("find_attempts", 3)), delay=float(p.get("find_delay", 2.0)))
        msgs = {"start": "запущено; после остановки у ворот проверьте status и покажите превью ключевых кадров" if generate
                else "plan запущен (проверка и manifest, бесплатно); дальше longscene_generate в цикле",
                "approve": "ключевые кадры одобрены, запущена генерация клипов и склейка (платная часть)",
                "redo": "перегенерация отклонённых ключевых кадров запущена; затем снова status и approve" if generate
                else "кадры сброшены (после завершения запуска plan вызовите longscene_generate: перегенерирует их с новым seed), затем status и approve",
                "assemble": "сборка запущена (Actions, без ключа): скачивание по URL из manifest, kenburns/still, склейка; смотрите status"}
        return {"ok": True, "action": action, "mode": mode, "request_id": p["request_id"], "stage": stage, "run": _run_info(run), "message": msgs[action]}
    except ControlError as exc:
        return {"ok": False, "error": _clean(str(exc), token, str(p.get("scenes_token", ""))), "message": _clean(str(exc), token)}


# ------------------------------------------------------------------------------------------------ Coze-обвязка
INFRA_KEYS = {"github_token", "scenes_token", "repo", "scenes_repo", "scenes_ref", "ref", "api_base", "workflow_file", "poll_key"}
TEXT_KEYS = {"action", "request_id", "mode", "stage", "shots_path", "redo_shots", "audio_path", "allow_fallback", "max_parallel",
             "preview_limit", "upload_artifact", "push_results"}


def parse_command(q: str) -> Dict[str, str]:
    """`[LONGSCENE start mira-1 scripts/mira/shots.json mode=coze]`, `[LONGSCENE redo mira-1 s05,s09]`, `[LONGSCENE status mira-1]`."""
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
    if pos:
        out["action"] = pos[0].lower()
    if len(pos) > 1:
        out["request_id"] = pos[1]
    if len(pos) > 2:
        out["redo_shots" if out.get("action") == "redo" else "shots_path"] = pos[2]
    return out


def render_answer(r: Dict[str, Any]) -> str:
    if not r.get("ok"):
        return "[LongScene] Ошибка: " + str(r.get("error") or r.get("message") or "неизвестно")
    lines = [f"[LongScene] {r.get('action', 'status')} «{r.get('request_id')}»: {r.get('message') or ''}".strip()]
    if r.get("run"):
        run = r["run"]
        lines.append("Запуск Actions: " + (f"{run.get('status')}/{run.get('conclusion')} {run.get('url')}" if run.get("found") else "не найден" + (f" ({run.get('error')})" if run.get("error") else "")))
    if r.get("action") == "status" and r.get("manifest") == "ok":
        c = r.get("clips", {})
        lines.append(f"Кадры: готово {r['done']}/{r['total_shots']}, ключевых кадров {r['keyframes_done']}; ворота: {r['gate']}; "
                     f"ИИ-клипы: готово {c.get('generated_or_done')}/{c.get('ai_total')}, в работе {c.get('in_flight')}, ошибок {c.get('failed')}; "
                     f"потрачено ~{r['cost_spent']} pollen")
        for pv in r.get("keyframe_previews", [])[:12]:
            lines.append(f"  {pv['id']} ({pv['mode']}): {pv.get('image_url') or pv.get('repo_link')}")
        for pr in r.get("problems", [])[:8]:
            lines.append(f"  ! {pr['id']} {pr['status']}: {pr.get('error')}")
        if r.get("final_video"):
            lines.append("Итоговое видео (приватный репозиторий): " + r["final_video"])
        lines.append("Дальше: " + str(r.get("next_step")))
    return "\n".join(lines)


async def main(args):
    """Точка входа Code-ноды Coze. Входы ноды: q (USER_INPUT), github_token, repo, scenes_repo [, scenes_token, mode, ...].
    Выходы (объявите в ноде): answer (String), state (String), result_json (String)."""
    params = dict(getattr(args, "params", {}) or {})
    cmd = parse_command(str(params.pop("q", "") or ""))
    merged = dict(params)
    merged.update({k: v for k, v in cmd.items() if k in TEXT_KEYS and k not in INFRA_KEYS})
    res = run(merged)
    return {"answer": render_answer(res), "state": str(res.get("action") or "error") if res.get("ok") else "error",
            "result_json": json.dumps(res, ensure_ascii=False)}


if __name__ == "__main__":  # ручной запуск: GITHUB_TOKEN=... python longscene_control.py status owner/code owner/scenes req-1
    import os

    if len(sys.argv) < 5:
        sys.exit("usage: GITHUB_TOKEN=... python longscene_control.py start|status|approve|redo owner/code owner/scenes request_id [shots_path]")
    print(json.dumps(run({"github_token": os.environ.get("GITHUB_TOKEN", ""), "action": sys.argv[1], "repo": sys.argv[2],
                           "scenes_repo": sys.argv[3], "request_id": sys.argv[4], "shots_path": sys.argv[5] if len(sys.argv) > 5 else ""}),
                     ensure_ascii=False, indent=2))
