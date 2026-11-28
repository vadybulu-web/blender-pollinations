"""Coze Code-нода (Python): запускает GitHub Actions workflow blender-ai-render.yml и следит за статусом.

Использует только `requests`. Токены НЕ хранятся в коде: передавайте их входными параметрами ноды
(значение берите из переменных/секретов Coze).

Три режима (параметр `action`):
  trigger — запустить workflow и сразу вернуть request_id (+ run_id/run_url, если успел найтись);
  status  — один раз опросить статус по request_id (или run_id);
  run     — trigger + опрос до завершения, но не дольше `wait_seconds`.

ВАЖНО про лимиты: Code-нода Coze и шлюз (callTimeoutSec ~170 с) не рассчитаны на долгое ожидание.
Рендер длится минуты, поэтому в Coze лучше: нода №1 action=trigger -> (пауза/цикл) -> нода action=status,
пока status != "completed". `run` годится для коротких задач (wait_seconds по умолчанию 45).

Токен GitHub (fine-grained PAT) для запуска: репозиторий с кодом, права Actions: Read and write
(+ Metadata: Read). Для ссылок/скачивания результатов из приватного репо — отдельный токен с Contents: Read.

Минимальные входные параметры:
  github_token, repo ("owner/blender-pollinations"), prompt
Остальные необязательны: scenes_repo, scenes_ref, scene_file, render_profile, product, negative_prompt,
  frame_start, frame_end, seed, model, fps, stylize, push_results, upload_artifact, request_id,
  ref (ветка с workflow, по умолчанию main), workflow_file, api_base.
"""

from __future__ import annotations

import re
import sys
import time
import uuid
from typing import Any, Dict, List, Optional

import requests

DEFAULT_API = "https://api.github.com"
DEFAULT_WORKFLOW = "blender-ai-render.yml"
INPUT_KEYS = ["request_id", "scenes_repo", "scenes_ref", "scene_file", "render_profile", "product", "prompt",
              "negative_prompt", "frame_start", "frame_end", "seed", "model", "fps", "stylize", "push_results",
              "upload_artifact"]


class TriggerError(RuntimeError):
    pass


def _as_str(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _headers(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "coze-blender-pollinations"}


def _call(method: str, url: str, token: str, **kwargs) -> requests.Response:
    try:
        resp = requests.request(method, url, headers=_headers(token), timeout=30, **kwargs)
    except requests.RequestException as exc:
        raise TriggerError(f"network error calling GitHub: {type(exc).__name__}") from exc
    if resp.status_code == 401:
        raise TriggerError("GitHub: 401 Unauthorized — проверьте github_token")
    if resp.status_code == 404:
        raise TriggerError("GitHub: 404 — неверный repo/workflow или у токена нет доступа к репозиторию")
    if resp.status_code == 403:
        raise TriggerError(f"GitHub: 403 — нет прав (нужен Actions: write) или лимит API: {resp.text[:200]}")
    if resp.status_code == 422:
        raise TriggerError(f"GitHub: 422 — некорректные inputs либо ref без workflow: {resp.text[:300]}")
    if resp.status_code >= 400:
        raise TriggerError(f"GitHub: HTTP {resp.status_code}: {resp.text[:300]}")
    return resp


def build_inputs(params: Dict[str, Any], request_id: str) -> Dict[str, str]:
    """Только непустые значения; всё приводится к строкам (так требует REST API workflow_dispatch)."""
    inputs = {}
    for key in INPUT_KEYS:
        value = params.get(key)
        if value is None or value == "":
            continue
        inputs[key] = _as_str(value)
    inputs["request_id"] = request_id
    return inputs


def dispatch(params: Dict[str, Any], request_id: str) -> None:
    api = params.get("api_base", DEFAULT_API).rstrip("/")
    wf = params.get("workflow_file", DEFAULT_WORKFLOW)
    url = f"{api}/repos/{params['repo']}/actions/workflows/{wf}/dispatches"
    body = {"ref": params.get("ref", "main"), "inputs": build_inputs(params, request_id)}
    resp = _call("POST", url, params["github_token"], json=body)
    if resp.status_code not in (200, 204):
        raise TriggerError(f"unexpected dispatch status {resp.status_code}")


def find_run(params: Dict[str, Any], request_id: str, attempts: int = 8, delay: float = 2.5) -> Optional[Dict[str, Any]]:
    """Ищет запуск по run-name 'Render <request_id>' (workflow задаёт run-name именно так)."""
    api = params.get("api_base", DEFAULT_API).rstrip("/")
    wf = params.get("workflow_file", DEFAULT_WORKFLOW)
    url = f"{api}/repos/{params['repo']}/actions/workflows/{wf}/runs"
    for i in range(attempts):
        runs = _call("GET", url, params["github_token"], params={"event": "workflow_dispatch", "per_page": 30}).json()
        for run in runs.get("workflow_runs", []):
            if (run.get("display_title") or run.get("name") or "") == f"Render {request_id}":
                return run
        if i < attempts - 1:
            time.sleep(delay)
    return None


def get_run(params: Dict[str, Any], run_id: int) -> Dict[str, Any]:
    api = params.get("api_base", DEFAULT_API).rstrip("/")
    return _call("GET", f"{api}/repos/{params['repo']}/actions/runs/{run_id}", params["github_token"]).json()


def list_artifacts(params: Dict[str, Any], run_id: int) -> List[Dict[str, Any]]:
    api = params.get("api_base", DEFAULT_API).rstrip("/")
    data = _call("GET", f"{api}/repos/{params['repo']}/actions/runs/{run_id}/artifacts", params["github_token"]).json()
    return [{"name": a["name"], "id": a["id"], "size_bytes": a.get("size_in_bytes"), "expired": a.get("expired"),
             # скачивание требует токена: GET <url> с Authorization (отдаёт 302 на zip)
             "download_api_url": a.get("archive_download_url")} for a in data.get("artifacts", [])]


def results_links(params: Dict[str, Any], request_id: str) -> Dict[str, str]:
    """Детерминированные ссылки на результат в приватном репо (если workflow пушил результаты)."""
    scenes = params.get("scenes_repo")
    push = params.get("push_results") in (True, "true", "True", "1", 1)
    if not (scenes and push):
        return {}
    ref = params.get("scenes_ref") or "main"
    api = params.get("api_base", DEFAULT_API).rstrip("/")
    return {
        "results_url": f"https://github.com/{scenes}/tree/{ref}/results/{request_id}",
        "video_url": f"https://github.com/{scenes}/blob/{ref}/results/{request_id}/video.mp4",
        # приватный файл: GET с Authorization: Bearer <токен с Contents: Read> и Accept: application/vnd.github.raw
        "video_api_url": f"{api}/repos/{scenes}/contents/results/{request_id}/video.mp4?ref={ref}",
    }


def _summarize(params: Dict[str, Any], request_id: str, run: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"ok": True, "request_id": request_id, "repo": params["repo"]}
    if run is None:
        out.update(status="queued", conclusion="", run_id=0, run_url="",
                   message="Запуск отправлен, но run ещё не появился в списке — повторите status через несколько секунд.")
        return out
    out.update(status=run.get("status", ""), conclusion=run.get("conclusion") or "", run_id=run.get("id", 0),
               run_url=run.get("html_url", ""))
    if run.get("status") == "completed":
        if run.get("conclusion") == "success":
            out["artifacts"] = list_artifacts(params, run["id"])
            out.update(results_links(params, request_id))
            out["message"] = "Готово. Результат: см. results_url (приватный репо) и/или artifacts."
        else:
            out["ok"] = False
            out["message"] = f"Workflow завершился с результатом {run.get('conclusion')}: см. run_url"
    else:
        out["message"] = "Рендер ещё идёт."
    return out


def _normalize(params: Dict[str, Any]) -> Dict[str, Any]:
    p = dict(params or {})
    for key in ("github_token", "repo"):
        if not p.get(key):
            raise TriggerError(f"параметр {key} обязателен")
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", p["repo"]):
        raise TriggerError("repo должен быть в формате owner/name")
    return p


def main(params: Dict[str, Any]) -> Dict[str, Any]:
    """Чистая функция (без Coze-обвязки) — удобна для тестов."""
    try:
        p = _normalize(params)
        action = p.get("action", "trigger")
        if action == "status":
            request_id = p.get("request_id", "")
            if p.get("run_id"):
                return _summarize(p, request_id, get_run(p, int(p["run_id"])))
            if not request_id:
                raise TriggerError("для status нужен request_id или run_id")
            return _summarize(p, request_id, find_run(p, request_id, attempts=1))
        if action not in ("trigger", "run"):
            raise TriggerError("action должен быть trigger | status | run")
        if not p.get("prompt") and not p.get("allow_empty_prompt"):
            raise TriggerError("параметр prompt обязателен")
        request_id = p.get("request_id") or f"coze-{int(time.time())}-{uuid.uuid4().hex[:6]}"
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", request_id):
            raise TriggerError("request_id: только A-Za-z0-9._- (до 64 символов)")
        dispatch(p, request_id)
        run = find_run(p, request_id, attempts=int(p.get("find_attempts", 8)), delay=float(p.get("find_delay", 2.5)))
        if action == "trigger" or run is None:
            return _summarize(p, request_id, run)
        deadline = time.time() + float(p.get("wait_seconds", 45))
        interval = float(p.get("poll_interval", 5))
        while run.get("status") != "completed" and time.time() < deadline:
            time.sleep(interval)
            run = get_run(p, run["id"])
        return _summarize(p, request_id, run)
    except TriggerError as exc:
        return {"ok": False, "status": "error", "error": str(exc), "message": str(exc)}


async def handler(args):  # сигнатура Code-ноды Coze: args.params — входные параметры ноды
    return main(dict(getattr(args, "params", {}) or {}))


if __name__ == "__main__":  # ручной запуск: GITHUB_TOKEN=... python trigger_render.py owner/repo "prompt"
    import json
    import os

    if len(sys.argv) < 3:
        sys.exit("usage: GITHUB_TOKEN=... python trigger_render.py owner/repo 'prompt' [trigger|status|run]")
    print(json.dumps(main({"github_token": os.environ.get("GITHUB_TOKEN", ""), "repo": sys.argv[1],
                           "prompt": sys.argv[2], "action": sys.argv[3] if len(sys.argv) > 3 else "trigger"}),
                     ensure_ascii=False, indent=2))
