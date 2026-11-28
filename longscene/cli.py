"""CLI: python -m longscene plan|keyframes|clips|assemble|all|summary --manifest PATH [--shots shots.json] [--approve]

Коды выхода: 0 — успех (или штатная остановка у ворот одобрения при `all`), 2 — ошибка плана/параметров,
3 — ворота одобрения не пройдены (clips без approve), 4 — стадия не завершена (ошибки, дедлайн, нет ключа/баланса).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from typing import Any, Dict, List, Optional

from . import costs
from .manifest import Manifest
from .pollinations import Client
from .schema import PlanError
from .stages import (Deadline, GateError, StageError, apply_redo, stage_assemble, stage_clips, stage_keyframes,
                     stage_plan)

log = logging.getLogger("longscene")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="longscene", description="Длинная сцена из коротких клипов (Pollinations + FFmpeg)")
    p.add_argument("command", choices=["plan", "keyframes", "clips", "assemble", "all", "summary"])
    p.add_argument("--manifest", required=True, help="путь к manifest.json (рядом лягут keyframes/, clips/, final/)")
    p.add_argument("--shots", help="shots.json (обязателен, если manifest ещё не создан; повторный plan сливает изменения)")
    p.add_argument("--request-id", default=os.environ.get("REQUEST_ID", ""), help="id запроса (по умолчанию имя каталога манифеста)")
    p.add_argument("--approve", action="store_true", help="одобрить ключевые кадры и разрешить траты на видео")
    p.add_argument("--redo", default="", help="id кадров через запятую: перегенерировать их ключевые кадры (отклонены)")
    p.add_argument("--max-parallel", type=int, default=int(os.environ.get("MAX_PARALLEL", "4") or 4))
    p.add_argument("--max-minutes", type=float, default=float(os.environ.get("MAX_MINUTES", "0") or 0),
                   help="мягкий дедлайн: после него новые задачи не стартуют, состояние сохраняется (0 = без лимита)")
    p.add_argument("--audio", action="append", default=[], help="аудиофайл (можно несколько) — подкладывается при assemble")
    p.add_argument("--audio-volume", type=float, default=0.8)
    p.add_argument("--allow-fallback", action="store_true", help="assemble: заменить недоступный ИИ-клип Ken Burns по его ключевому кадру")
    p.add_argument("--offline", action="store_true", help="не запрашивать живые цены (использовать значения по умолчанию)")
    p.add_argument("--poll-interval", type=float, default=float(os.environ.get("POLL_INTERVAL", "5") or 5))
    p.add_argument("--job-timeout", type=float, default=1200.0, help="сколько ждать одну видео-задачу, секунд")
    p.add_argument("--clip-retry-rate", type=float, default=0.25, help="допущение для оценки: доля повторов клипов")
    p.add_argument("--keyframe-retry-rate", type=float, default=0.30, help="допущение для оценки: доля повторов ключевых кадров")
    p.add_argument("--json", action="store_true", help="plan/summary: печатать JSON")
    p.add_argument("--log-level", default="INFO")
    return p


def _prices(args: argparse.Namespace, m: Manifest, client: Client) -> costs.Prices:
    st = m.settings
    if args.offline or not client.api_key:
        return costs.default_prices(st["video_model"], st["keyframe_model"])
    return costs.fetch_live_prices(client.api_base, client.api_key, st["video_model"], st["keyframe_model"])


def _print_plan(m: Manifest, report: Dict[str, Any], warnings: List[str], prices: costs.Prices, args: argparse.Namespace) -> Dict[str, Any]:
    est = costs.estimate(m.data, prices, args.clip_retry_rate, args.keyframe_retry_rate)
    rem = costs.estimate(m.data, prices, args.clip_retry_rate, args.keyframe_retry_rate, remaining_only=True)
    total = sum(float(s["duration"]) for s in m.shots)
    print(f"План: {m.data['title']} — {len(m.shots)} кадров, {total:.0f} с, {m.settings['width']}x{m.settings['height']} @ {m.settings['fps']} fps")
    for w in warnings:
        print("  ВНИМАНИЕ:", w)
    if report.get("reset_keyframes") or report.get("reset_clips") or report.get("added") or report.get("removed"):
        print("  изменения плана:", {k: report[k] for k in ("reset_keyframes", "reset_clips", "added", "removed") if report.get(k)})
    print(costs.format_estimate(est))
    if rem["base_total"] != est["base_total"]:
        print(f"  осталось потратить (база): {rem['base_total']:.3f} pollen")
    return est


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO), format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    manifest_path = os.path.abspath(args.manifest)
    request_id = args.request_id or os.path.basename(os.path.dirname(manifest_path)) or "scene"
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", request_id):
        print("ошибка: request_id: только A-Za-z0-9._- (до 64 символов)", file=sys.stderr)
        return 2
    client = Client.from_env(poll_interval=args.poll_interval)
    deadline = Deadline(args.max_minutes) if args.max_minutes else None
    try:
        if args.command == "summary":
            if not Manifest.exists(manifest_path):
                print("ошибка: manifest не найден", file=sys.stderr)
                return 2
            print(json.dumps(Manifest.load(manifest_path).summary(), ensure_ascii=False, indent=2))
            return 0

        # --- plan (создание/слияние) ---
        if args.shots:
            m, report, warnings = stage_plan(args.shots, manifest_path, request_id)
        elif Manifest.exists(manifest_path):
            m, report, warnings = Manifest.load(manifest_path), {}, []
        else:
            print("ошибка: manifest не найден; передайте --shots shots.json", file=sys.stderr)
            return 2
        if args.redo:
            ids = [x.strip() for x in args.redo.split(",") if x.strip()]
            touched = apply_redo(m, ids)
            print("сброшены ключевые кадры:", ", ".join(touched))
        prices = _prices(args, m, client)
        if args.command == "plan":
            est = _print_plan(m, report, warnings, prices, args)
            if args.json:
                print(json.dumps({"summary": m.summary(), "estimate": est, "warnings": warnings}, ensure_ascii=False, indent=2))
            if report.get("missing_refs"):
                print("ВНИМАНИЕ: нет файлов референсов:", ", ".join(report["missing_refs"]))
            return 0

        generate = bool(client.api_key)
        if args.command in ("keyframes", "clips") and not generate:
            print("ошибка: не задан POLLINATIONS_API_KEY — генерация в Actions отключена. Генерируйте в Coze "
                  "(coze/longscene_generate.py), здесь выполняются plan и assemble (без ключа).", file=sys.stderr)
            return 4
        if args.command == "all" and not generate:
            print("ключа Pollinations нет: генерация пропущена, выполняю сборку по URL из manifest (скачивание, kenburns/still, склейка)")
        if args.command in ("keyframes", "clips", "all") and generate:
            _print_plan(m, report, warnings, prices, args)
        rc = 0
        if args.command in ("keyframes", "all") and generate:
            res = stage_keyframes(m, client, prices, max_parallel=max(1, min(args.max_parallel, 6)), approve=args.approve, deadline=deadline)
            print(f"keyframes: создано {res['generated']}, не готово {len(res['missing'])}, ворота: {res['gate']}")
            for e in res["errors"]:
                print("  ошибка:", e)
            if res["missing"] or res["aborted"] or res["stopped_by_deadline"]:
                return 4
            if res["gate"] != "approved":
                print("СТОП У ВОРОТ: ключевые кадры лежат в keyframes/. Посмотрите их и запустите с approve=true "
                      "(--approve); отклонённые перегенерируйте через redo_shots / --redo id1,id2.")
                if args.command == "all":
                    return 0
        if args.command in ("clips", "all") and generate:
            res = stage_clips(m, client, prices, max_parallel=max(1, args.max_parallel), approve=args.approve, deadline=deadline,
                              job_timeout=args.job_timeout)
            print(f"clips: не готово {len(res['not_done'])} из {len(m.shots)}")
            for e in res["errors"]:
                print("  ошибка:", e)
            if res["not_done"]:
                print("  не готовы:", ", ".join(res["not_done"]))
                return 4
        if args.command in ("assemble", "all"):
            out = stage_assemble(m, args.audio, args.audio_volume, args.allow_fallback)
            print(f"assemble: {out['output']} — {out['duration']:.2f} с (ожидалось {out['expected_duration']:.2f}), "
                  f"{out['width']}x{out['height']} @ {out['fps']} fps, звук: {out['has_audio']}")
        s = m.summary()
        print(f"итог: готово {s['done']}/{s['total_shots']}, потрачено ~{s['cost_spent']:.3f} pollen ({s['cost_note']})")
        return rc
    except PlanError as exc:
        print("ошибка плана:", file=sys.stderr)
        for e in exc.errors:
            print("  -", e, file=sys.stderr)
        return 2
    except GateError as exc:
        print("ВОРОТА:", exc, file=sys.stderr)
        return 3
    except StageError as exc:
        print("ошибка:", exc, file=sys.stderr)
        return 4
