"""Стадии пайплайна: plan -> keyframes (ворота одобрения) -> clips -> assemble."""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import media
from .manifest import Manifest, sync_plan
from .pollinations import Client, JobFailed, JobGone, PollinationsError, fetch_public
from .schema import PlanError, load_plan, validate_plan
from .util import atomic_write_bytes, now_iso

log = logging.getLogger("longscene.stages")

MAX_ATTEMPTS = 3  # 1 попытка + максимум 2 повтора


class StageError(RuntimeError):
    pass


class GateError(StageError):
    """Ключевые кадры ещё не одобрены."""


class Deadline:
    def __init__(self, minutes: Optional[float]):
        self.until = time.monotonic() + minutes * 60 if minutes else None

    def expired(self) -> bool:
        return self.until is not None and time.monotonic() >= self.until


# ---------------------------------------------------------------------------- plan
def _copy_ref(spec: str, base: str, workdir: str, missing: List[str]) -> str:
    """URL оставляем как есть; локальный файл копируем в workdir/refs/ и возвращаем относительный путь."""
    if re.match(r"^https?://", spec):
        return spec
    src = spec if os.path.isabs(spec) else os.path.join(base, spec)
    if not os.path.isfile(src):
        missing.append(spec)
        return spec
    rel = os.path.join("refs", os.path.basename(src))
    dst = os.path.join(workdir, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.abspath(src) != os.path.abspath(dst):
        shutil.copyfile(src, dst)
    return rel.replace(os.sep, "/")


def stage_plan(shots_path: str, manifest_path: str, request_id: str) -> Tuple[Manifest, Dict[str, Any], List[str]]:
    plan, warnings = validate_plan(load_plan(shots_path))
    workdir = os.path.dirname(os.path.abspath(manifest_path)) or "."
    os.makedirs(workdir, exist_ok=True)
    base = os.path.dirname(os.path.abspath(shots_path))
    missing: List[str] = []
    sheet = {c["id"]: c for c in plan["character_sheet"]}
    for ch in plan["character_sheet"]:
        if ch.get("ref"):
            ch["ref"] = _copy_ref(ch["ref"], base, workdir, missing)
    plan["style_refs"] = [_copy_ref(r, base, workdir, missing) for r in plan["style_refs"]]
    shot_refs: Dict[str, List[str]] = {}
    for shot in plan["shots"]:
        refs = list(plan["style_refs"])
        for c in shot["character_refs"]:
            if c in sheet:
                if sheet[c].get("ref"):
                    refs.append(sheet[c]["ref"])
            else:
                refs.append(_copy_ref(c, base, workdir, missing))
        shot_refs[shot["id"]] = list(dict.fromkeys(refs))
        if shot.get("keyframe_image"):
            shot["keyframe_image"] = _copy_ref(shot["keyframe_image"], base, workdir, missing)
    for spec in dict.fromkeys(missing):
        warnings.append(f"файл референса не найден: {spec} (стадия keyframes завершится ошибкой, пока его нет)")
    existing = Manifest.load(manifest_path) if Manifest.exists(manifest_path) else None
    report = sync_plan(existing, manifest_path, plan, request_id, shot_refs)
    manifest: Manifest = report.pop("manifest")
    report["missing_refs"] = list(dict.fromkeys(missing))
    # копия плана рядом с манифестом (для истории), если исходный файл лежит не здесь
    dst = os.path.join(workdir, "shots.json")
    if os.path.abspath(dst) != os.path.abspath(shots_path):
        shutil.copyfile(shots_path, dst)
    with open(os.path.join(workdir, ".gitignore"), "w", encoding="utf-8") as fh:
        fh.write("norm/\n.tmp-*\n.concat.txt\n")
    return manifest, report, warnings


def apply_redo(manifest: Manifest, ids: Sequence[str]) -> List[str]:
    """Сбрасывает ключевые кадры (и зависимые клипы) указанных кадров — для перегенерации после отклонения."""
    touched: List[str] = []
    with manifest.lock:
        for sid in ids:
            idx = manifest.index_of(sid)
            shot = manifest.shots[idx]
            for key in ("keyframe", "end_keyframe"):
                shot["files"].pop(key, None)
                shot["urls"].pop(key, None)
            shot["keyframe_status"] = "pending"
            shot["attempts"]["keyframe"] = 0
            shot["attempts"]["end_keyframe"] = 0
            shot["attempts"]["kf_fail"] = shot["attempts"]["kf_end_fail"] = 0
            # новый seed: иначе тот же seed+запрос вернул бы тот же кэшированный кадр, и «переделка» ничего бы не меняла
            shot["attempts"]["kf_variation"] = int(shot["attempts"].get("kf_variation", 0)) + 1
            shot["cost"]["keyframe"] = 0.0
            affected = [idx] + ([idx - 1] if idx > 0 and manifest.shots[idx - 1]["end_frame"] == "next" else [])
            for j in affected:
                s = manifest.shots[j]
                s["clip_status"], s["job_id"], s["error"], s["qc"] = "pending", None, None, None
                s["files"].pop("clip", None)
                s["files"].pop("raw", None)
                s["urls"].pop("clip", None)
                s["attempts"]["clip"] = 0
                s["status"] = Manifest.derive_status(s)
            touched.append(sid)
        if touched:
            manifest.data["gate"] = {"keyframes": "pending", "approved_at": None}
            manifest.data["assembly"] = {"status": "pending"}
        manifest.save()
    return touched


# ---------------------------------------------------------------------------- keyframes
def _kf_rel(shot_id: str, kind: str) -> str:
    return f"keyframes/{shot_id}.png" if kind == "start" else f"keyframes/{shot_id}_end.png"


def _load_ref_bytes(m: Manifest, client: Client, spec: str) -> Tuple[str, bytes]:
    if re.match(r"^https?://", spec):
        return "ref.png", client.download(spec)
    path = m.path_of(spec)
    if not os.path.isfile(path):
        raise StageError(f"файл референса не найден: {spec}")
    with open(path, "rb") as fh:
        return os.path.basename(path), fh.read()


def _build_keyframe_prompt(m: Manifest, shot: Dict[str, Any], kind: str) -> str:
    style = shot.get("style") or m.data.get("style") or ""
    text = shot["keyframe_prompt"] if kind == "start" else shot["end_keyframe_prompt"]
    chars = {c["id"]: c for c in m.data.get("character_sheet", [])}
    desc = [chars[c]["description"] for c in shot.get("character_refs", []) if c in chars and chars[c].get("description")]
    parts = [text.strip().rstrip(".")]
    if desc:
        parts.append("Characters: " + "; ".join(d.strip().rstrip(".") for d in desc))
    if style:
        parts.append("Style: " + style.strip().rstrip("."))
    parts.append("Keep the characters and art style identical to the reference images")
    if m.data.get("negative"):
        parts.append("Avoid: " + m.data["negative"].strip().rstrip("."))
    return ". ".join(parts) + "."


def _continuity_refs(m: Manifest, idx: int, kind: str) -> List[str]:
    shots = m.shots
    shot = shots[idx]
    if kind == "end":
        own = shot["files"].get("keyframe")
        return [own] if own else []
    if idx > 0 and shots[idx - 1]["scene"] == shot["scene"] and shots[idx - 1]["files"].get("keyframe"):
        return [shots[idx - 1]["files"]["keyframe"]]
    anchor = shots[0]["files"].get("keyframe")
    if idx > 0 and anchor:
        return [anchor]  # начало новой сцены: держим стиль/героя по самому первому кадру
    return []


def stage_keyframes(m: Manifest, client: Client, prices: Any, max_parallel: int = 3, approve: bool = False,
                    deadline: Optional[Deadline] = None) -> Dict[str, Any]:
    if not media.have_ffmpeg():
        raise StageError("ffmpeg/ffprobe не найдены в PATH")
    st = m.settings
    width, height = st["width"], st["height"]
    os.makedirs(m.path_of("keyframes"), exist_ok=True)
    materialize_keyframes(m)  # кадры, уже сгенерированные снаружи (Coze), не создаём заново — берём по URL
    abort = threading.Event()
    generated = [0]
    errors: List[str] = []
    counter_lock = threading.Lock()

    def one(idx: int, kind: str) -> None:
        shot = m.shots[idx]
        sid = shot["id"]
        key = "keyframe" if kind == "start" else "end_keyframe"
        rel = _kf_rel(sid, kind)
        already = shot["keyframe_status"] == "done" if kind == "start" else bool(shot["files"].get("end_keyframe"))
        if already and os.path.isfile(m.path_of(rel)):
            return
        if abort.is_set() or (deadline and deadline.expired()):
            return
        dst = m.path_of(rel)
        if kind == "start" and shot.get("keyframe_image"):
            src = shot["keyframe_image"]
            if re.match(r"^https?://", src):
                tmp = dst + ".src"
                atomic_write_bytes(tmp, client.download(src))
                src = tmp
            else:
                src = m.path_of(src)
            media.to_png(src, dst, width, height)
            m.update(sid, keyframe_status="done", files={"keyframe": rel}, error=None)
            return
        last_err: Optional[str] = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if abort.is_set() or (deadline and deadline.expired()):
                return
            try:
                refs_specs = list(shot.get("resolved_refs", []))
                cont = _continuity_refs(m, idx, kind)
                limit = max(1, int(st.get("max_refs", 6)) - len(cont))
                refs_specs = refs_specs[:limit] + cont
                refs = [_load_ref_bytes(m, client, spec) for spec in refs_specs]
                prompt = _build_keyframe_prompt(m, shot, kind)
                seed = shot.get("seed")
                seed = st.get("seed") if seed is None else seed
                if seed is not None:
                    seed = int(seed) + int(shot["attempts"].get("kf_variation", 0)) * 100
                if seed is not None and attempt > 1:
                    seed = int(seed) + attempt - 1  # другой seed на повторе (модель клейна seed поддерживает по документации)
                data = client.generate_image(prompt, st["keyframe_model"], (width, height), seed, refs)
                tmp = dst + ".raw"
                atomic_write_bytes(tmp, data)
                media.to_png(tmp, dst, width, height)
                os.unlink(tmp)
                cost = prices.image_per_image
                shot_cost = float(shot["cost"].get("keyframe", 0) or 0) + cost
                url = None
                try:
                    with open(dst, "rb") as fh:
                        url = client.upload(fh.read(), os.path.basename(dst), "image/png")
                except PollinationsError as exc:
                    log.warning("[%s] загрузка кадра не удалась (повторим при необходимости): %s", sid, exc)
                fields: Dict[str, Any] = {"files": {key: rel}, "cost": {"keyframe": shot_cost}, "error": None,
                                          "attempts": {key: shot["attempts"].get(key, 0) + 1}}
                if url:
                    fields["urls"] = {key: url}
                if kind == "start":
                    fields["keyframe_status"] = "done"
                m.update(sid, **fields)
                with counter_lock:
                    generated[0] += 1
                log.info("[%s] ключевой кадр (%s) готов", sid, kind)
                return
            except PollinationsError as exc:
                last_err = str(exc)
                m.update(sid, attempts={key: shot["attempts"].get(key, 0) + 1}, error=f"keyframe {kind}: {last_err}")
                if exc.fatal:
                    abort.set()
                    errors.append(f"[{sid}] {last_err}")
                    return
                log.warning("[%s] ключевой кадр (%s), попытка %d/%d: %s", sid, kind, attempt, MAX_ATTEMPTS, last_err)
            except (StageError, media.MediaError) as exc:
                last_err = str(exc)
                m.update(sid, error=f"keyframe {kind}: {last_err}")
                break
        if kind == "start":
            m.update(sid, keyframe_status="failed", error=f"keyframe {kind}: {last_err}")
        errors.append(f"[{sid}] {last_err}")

    def tasks_for(idx_list: Sequence[int]) -> None:
        for idx in idx_list:
            one(idx, "start")
            if m.shots[idx]["mode"] == "ai_video" and m.shots[idx]["end_frame"] == "own":
                one(idx, "end")

    order: Dict[str, List[int]] = {}
    for i, shot in enumerate(m.shots):
        order.setdefault(shot["scene"], []).append(i)
    # 1) самый первый кадр — якорь стиля для остальных сцен
    first = order[m.shots[0]["scene"]]
    one(0, "start")
    if m.shots[0]["mode"] == "ai_video" and m.shots[0]["end_frame"] == "own":
        one(0, "end")
    # 2) сцены параллельно, кадры внутри сцены — последовательно (каждый опирается на предыдущий)
    groups = [[i for i in idxs if i != 0] for idxs in order.values()]
    with ThreadPoolExecutor(max_workers=max(1, max_parallel)) as pool:
        list(pool.map(tasks_for, [g for g in groups if g]))

    missing = [s["id"] for s in m.shots if s["keyframe_status"] != "done"]
    missing += [s["id"] + "_end" for s in m.shots if s["mode"] == "ai_video" and s["end_frame"] == "own"
                and not s["files"].get("end_keyframe")]
    result = {"generated": generated[0], "missing": missing, "errors": errors, "aborted": abort.is_set(),
              "stopped_by_deadline": bool(deadline and deadline.expired())}
    if not missing:
        if approve:
            m.set_gate("approved")
        elif generated[0] or m.gate.get("keyframes") != "approved":
            m.set_gate("awaiting_approval")
    result["gate"] = m.gate.get("keyframes")
    return result


# ---------------------------------------------------------------------------- materialize (без ключа Pollinations)
def _clip_ok(m: Manifest, shot: Dict[str, Any]) -> bool:
    rel = shot["files"].get("clip")
    return shot["clip_status"] == "done" and bool(rel) and os.path.isfile(m.path_of(rel))


def materialize_keyframes(m: Manifest, ids: Optional[Sequence[str]] = None, fetch: Any = None) -> Dict[str, List[str]]:
    """Скачивает по URL из manifest ключевые кадры, которые сгенерированы снаружи (Coze) и ещё не лежат файлом.
    Ключ Pollinations не нужен: URL публичные (media.pollinations.ai). ids=None — все кадры."""
    fetch = fetch or fetch_public
    st = m.settings
    got: List[str] = []
    errors: List[str] = []
    for shot in m.shots:
        if ids is not None and shot["id"] not in ids:
            continue
        for kind, key in (("start", "keyframe"), ("end", "end_keyframe")):
            url = shot["urls"].get(key)
            rel = _kf_rel(shot["id"], kind)
            have = os.path.isfile(m.path_of(rel)) and shot["files"].get(key) == rel
            if have or not url:
                continue
            if kind == "start" and shot["keyframe_status"] != "done":
                continue
            try:
                os.makedirs(m.path_of("keyframes"), exist_ok=True)
                tmp = m.path_of(rel) + ".raw"
                atomic_write_bytes(tmp, fetch(url))
                media.to_png(tmp, m.path_of(rel), st["width"], st["height"])
                os.unlink(tmp)
                m.update(shot["id"], files={key: rel})
                got.append(shot["id"] + ("" if kind == "start" else "_end"))
            except (PollinationsError, media.MediaError) as exc:
                errors.append(f"[{shot['id']}] скачивание ключевого кадра ({kind}): {exc}")
    return {"fetched": got, "errors": errors}


def materialize_clips(m: Manifest, fetch: Any = None) -> Dict[str, List[str]]:
    """Клипы со статусом generated (URL в manifest) -> скачать, QC, нормализация -> done. Не провал QC -> новый вариант."""
    fetch = fetch or fetch_public
    st = m.settings
    width, height, fps = st["width"], st["height"], st["fps"]
    got: List[str] = []
    errors: List[str] = []
    for shot in m.shots:
        if shot["mode"] != "ai_video":
            continue
        url = shot["urls"].get("clip")
        needs = shot["clip_status"] == "generated" or (shot["clip_status"] == "done" and not _clip_ok(m, shot))
        if not (needs and url):
            continue
        sid = shot["id"]
        raw_rel, rel = f"clips/{sid}_raw.mp4", f"clips/{sid}.mp4"
        try:
            os.makedirs(m.path_of("clips"), exist_ok=True)
            atomic_write_bytes(m.path_of(raw_rel), fetch(url))
            ok, reason, info = media.qc_clip(m.path_of(raw_rel), shot["duration"], width, height)
            if ok:
                media.normalize_clip(m.path_of(raw_rel), m.path_of(rel), shot["duration"], width, height, fps)
                m.update(sid, clip_status="done", job_id=None, files={"clip": rel, "raw": raw_rel}, error=None,
                         qc={"ok": True, "source": {k: info.get(k) for k in ("width", "height", "duration", "fps")}})
                got.append(sid)
            else:
                variation = int(shot["attempts"].get("variation", 0)) + 1
                exhausted = variation >= MAX_ATTEMPTS
                shot["urls"].pop("clip", None)
                m.update(sid, clip_status="flagged" if exhausted else "pending", job_id=None, error=f"QC: {reason}",
                         qc={"ok": False, "reason": reason}, attempts={"variation": variation})
                errors.append(f"[{sid}] QC: {reason}")
        except (PollinationsError, media.MediaError) as exc:
            errors.append(f"[{sid}] скачивание/обработка клипа: {exc}")  # остаётся generated — повторим в следующий раз
    return {"fetched": got, "errors": errors}


def render_locals(m: Manifest, workers: int = 2) -> Dict[str, List[str]]:
    """kenburns/still -> клипы локальным ffmpeg по файлам ключевых кадров (бесплатно, ключ не нужен)."""
    done: List[str] = []
    errors: List[str] = []
    todo = [s for s in m.shots if s["mode"] != "ai_video" and not _clip_ok(m, s)]
    lock = threading.Lock()

    def one(shot: Dict[str, Any]) -> None:
        kf = shot["files"].get("keyframe")
        if not kf or not os.path.isfile(m.path_of(kf)):
            with lock:
                errors.append(f"[{shot['id']}] нет ключевого кадра (статус {shot['keyframe_status']})")
            return
        try:
            _render_local(m, shot)
            with lock:
                done.append(shot["id"])
        except (media.MediaError, KeyError) as exc:
            m.update(shot["id"], clip_status="failed", error=f"{shot['mode']}: {exc}")
            with lock:
                errors.append(f"[{shot['id']}] {exc}")

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(one, todo))
    return {"rendered": done, "errors": errors}


def stage_prepare(m: Manifest, allow_fallback: bool = False, fetch: Any = None) -> Dict[str, Any]:
    """Всё, что нужно для сборки и не требует ключа: скачать кадры/клипы из manifest, отрисовать kenburns/still."""
    if not media.have_ffmpeg():
        raise StageError("ffmpeg/ffprobe не найдены в PATH")
    clips = materialize_clips(m, fetch)
    need = [s["id"] for s in m.shots if not _clip_ok(m, s) and (s["mode"] != "ai_video" or allow_fallback)]
    kfs = materialize_keyframes(m, need, fetch)
    loc = render_locals(m)
    return {"clips_fetched": clips["fetched"], "keyframes_fetched": kfs["fetched"], "rendered": loc["rendered"],
            "errors": clips["errors"] + kfs["errors"] + loc["errors"]}


# ---------------------------------------------------------------------------- clips
def _ensure_url(m: Manifest, client: Client, sid: str, key: str) -> str:
    shot = m.shot(sid)
    url = shot["urls"].get(key)
    if url:
        return url
    rel = shot["files"].get(key)
    if not rel or not os.path.isfile(m.path_of(rel)):
        raise StageError(f"[{sid}] нет файла {key}: сначала выполните стадию keyframes")
    with open(m.path_of(rel), "rb") as fh:
        url = client.upload(fh.read(), os.path.basename(rel), "image/png")
    m.update(sid, urls={key: url})
    return url


def _end_key(m: Manifest, idx: int) -> Optional[Tuple[str, str]]:
    """(id кадра-владельца файла, ключ) конечного кадра для ИИ-видео или None."""
    shot = m.shots[idx]
    if shot["end_frame"] == "next":
        return m.shots[idx + 1]["id"], "keyframe"
    if shot["end_frame"] == "own":
        return shot["id"], "end_keyframe"
    return None


def _render_local(m: Manifest, shot: Dict[str, Any]) -> None:
    st = m.settings
    sid = shot["id"]
    src = m.path_of(shot["files"]["keyframe"])
    rel = f"clips/{sid}.mp4"
    os.makedirs(m.path_of("clips"), exist_ok=True)
    if shot["mode"] == "kenburns":
        media.render_kenburns(src, m.path_of(rel), shot["motion"], shot["duration"], st["width"], st["height"], st["fps"])
    else:
        media.render_still(src, m.path_of(rel), shot["duration"], st["width"], st["height"], st["fps"])
    m.update(sid, clip_status="done", files={"clip": rel}, error=None, cost={"clip": 0.0})


def stage_clips(m: Manifest, client: Client, prices: Any, max_parallel: int = 4, approve: bool = False,
                deadline: Optional[Deadline] = None, job_timeout: float = 1200.0) -> Dict[str, Any]:
    if not media.have_ffmpeg():
        raise StageError("ffmpeg/ffprobe не найдены в PATH")
    gate = m.gate.get("keyframes")
    if gate != "approved":
        if not approve:
            raise GateError("ключевые кадры не одобрены: посмотрите keyframes/ и запустите с approve=true "
                            "(или --approve)")
    materialize_keyframes(m)
    materialize_clips(m)  # клипы, готовые снаружи (generated), превращаем в done без повторной оплаты
    needed = [s["id"] for s in m.shots if s["keyframe_status"] != "done" or not s["files"].get("keyframe")]
    needed += [s["id"] + "_end" for s in m.shots if s["mode"] == "ai_video" and s["end_frame"] == "own" and not s["files"].get("end_keyframe")]
    if needed:
        raise StageError("не готовы ключевые кадры: " + ", ".join(needed) + " — запустите стадию keyframes")
    if gate != "approved":
        m.set_gate("approved")

    st = m.settings
    width, height, fps = st["width"], st["height"], st["fps"]
    os.makedirs(m.path_of("clips"), exist_ok=True)
    abort = threading.Event()
    errors: List[str] = []
    stop = lambda: bool(abort.is_set() or (deadline and deadline.expired()))  # noqa: E731

    def clip_ok(shot: Dict[str, Any]) -> bool:
        rel = shot["files"].get("clip")
        return shot["clip_status"] == "done" and bool(rel) and os.path.isfile(m.path_of(rel))

    def local(shot: Dict[str, Any]) -> None:
        if stop():
            return
        try:
            _render_local(m, shot)
            log.info("[%s] %s готов", shot["id"], shot["mode"])
        except (media.MediaError, KeyError) as exc:
            m.update(shot["id"], clip_status="failed", error=f"{shot['mode']}: {exc}")
            errors.append(f"[{shot['id']}] {exc}")

    def ai(shot: Dict[str, Any]) -> None:
        sid = shot["id"]
        idx = m.index_of(sid)
        prompt_base = shot["prompt"]
        qc_failures = int(shot["attempts"].get("variation", 0))
        last_error: Optional[str] = None
        last_kind = "failed"
        for _ in range(MAX_ATTEMPTS):
            if stop():
                return
            try:
                start_url = _ensure_url(m, client, sid, "keyframe")
                end_spec = _end_key(m, idx)
                end_url = _ensure_url(m, client, end_spec[0], end_spec[1]) if end_spec else None
                # Другой текст запроса => новая генерация (одинаковый запрос вернул бы тот же кэшированный результат).
                prompt = prompt_base if qc_failures == 0 else f"{prompt_base} (variation {qc_failures + 1})"
                cur = m.shot(sid)
                job_id = cur.get("job_id")
                data: Optional[bytes] = None
                if job_id and cur["clip_status"] == "submitted":
                    log.info("[%s] продолжаю ожидание задачи %s", sid, job_id[:12])
                else:
                    job_id, data = client.submit_video(prompt, st["video_model"], int(shot["duration"]), start_url, end_url, width, height)
                    m.update(sid, clip_status="submitted", job_id=job_id, attempts={"clip": cur["attempts"].get("clip", 0) + 1})
                    log.info("[%s] задача отправлена: %s", sid, (job_id or "из кэша")[:12])
                if data is None:
                    try:
                        data = client.wait_job(job_id, timeout=job_timeout, should_stop=stop)
                    except JobGone:
                        m.update(sid, job_id=None, clip_status="pending")
                        log.warning("[%s] задача %s не найдена — отправляю заново", sid, (job_id or "")[:12])
                        continue
                    if data is None:
                        return  # остановка по дедлайну/ошибке: job_id сохранён, продолжим в следующем запуске
                raw_rel = f"clips/{sid}_raw.mp4"
                atomic_write_bytes(m.path_of(raw_rel), data)
                ok, reason, info = media.qc_clip(m.path_of(raw_rel), shot["duration"], width, height)
                cost = float(shot["duration"]) * prices.video_per_second
                total = float(m.shot(sid)["cost"].get("clip", 0) or 0) + cost
                if ok:
                    rel = f"clips/{sid}.mp4"
                    media.normalize_clip(m.path_of(raw_rel), m.path_of(rel), shot["duration"], width, height, fps)
                    m.update(sid, clip_status="done", job_id=None, files={"clip": rel, "raw": raw_rel}, error=None,
                             qc={"ok": True, "source": {k: info.get(k) for k in ("width", "height", "duration", "fps")}},
                             cost={"clip": total})
                    log.info("[%s] ИИ-клип готов (исходник %sx%s, %.2f с)", sid, info.get("width"), info.get("height"), info.get("duration", 0))
                    return
                qc_failures += 1
                last_error, last_kind = f"QC: {reason}", "flagged"
                m.update(sid, clip_status="pending", job_id=None, error=last_error, qc={"ok": False, "reason": reason}, cost={"clip": total},
                         attempts={"variation": qc_failures})
                log.warning("[%s] %s", sid, last_error)
            except JobFailed as exc:
                last_error, last_kind = str(exc), "failed"
                m.update(sid, job_id=None, clip_status="pending", error=last_error)
                log.warning("[%s] %s", sid, last_error)
            except PollinationsError as exc:
                last_error, last_kind = str(exc), "failed"
                if exc.fatal:
                    abort.set()
                    m.update(sid, clip_status="pending", job_id=None, error=last_error)
                    errors.append(f"[{sid}] {last_error}")
                    return
                m.update(sid, job_id=None, clip_status="pending", error=last_error)
                log.warning("[%s] %s", sid, last_error)
            except (StageError, media.MediaError) as exc:
                last_error, last_kind = str(exc), "failed"
                break
        if stop() and last_error is None:
            return
        m.update(sid, clip_status=last_kind, job_id=None, error=last_error)
        errors.append(f"[{sid}] {last_error}")

    todo_ai = [s for s in m.shots if s["mode"] == "ai_video" and not clip_ok(s)]
    todo_local = [s for s in m.shots if s["mode"] != "ai_video" and not clip_ok(s)]
    # Статус "flagged/failed" прошлых запусков пробуем заново (в новом запуске счёт попыток новый).
    log.info("к обработке: ИИ-видео %d, локальных (ffmpeg) %d", len(todo_ai), len(todo_local))
    with ThreadPoolExecutor(max_workers=max(1, max_parallel)) as ai_pool, ThreadPoolExecutor(max_workers=2) as local_pool:
        futures = [ai_pool.submit(ai, s) for s in todo_ai] + [local_pool.submit(local, s) for s in todo_local]
        for fut in futures:
            fut.result()

    not_done = [s["id"] for s in m.shots if not clip_ok(s)]
    return {"errors": errors, "not_done": not_done, "aborted": abort.is_set(),
            "stopped_by_deadline": bool(deadline and deadline.expired()),
            "ai_total": len([s for s in m.shots if s["mode"] == "ai_video"])}


# ---------------------------------------------------------------------------- assemble
def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:48] or "scene"


def stage_assemble(m: Manifest, audios: Sequence[str] = (), audio_volume: float = 0.8, allow_fallback: bool = False,
                   fetch: Any = None) -> Dict[str, Any]:
    if not media.have_ffmpeg():
        raise StageError("ffmpeg/ffprobe не найдены в PATH")
    prep = stage_prepare(m, allow_fallback, fetch)  # без ключа: скачать по URL из manifest, отрисовать kenburns/still
    for e in prep["errors"]:
        log.warning("prepare: %s", e)
    st = m.settings
    width, height, fps = st["width"], st["height"], st["fps"]
    clips: List[str] = []
    fallbacks: List[str] = []
    blockers: List[str] = []
    for shot in m.shots:
        rel = shot["files"].get("clip")
        if shot["clip_status"] == "done" and rel and os.path.isfile(m.path_of(rel)):
            clips.append(m.path_of(rel))
            continue
        if allow_fallback and shot["mode"] == "ai_video" and shot["files"].get("keyframe") and os.path.isfile(m.path_of(shot["files"]["keyframe"])):
            fb = m.path_of(f"clips/{shot['id']}_fallback.mp4")
            os.makedirs(os.path.dirname(fb), exist_ok=True)
            media.render_kenburns(m.path_of(shot["files"]["keyframe"]), fb, "zoom_in", shot["duration"], width, height, fps)
            clips.append(fb)
            fallbacks.append(shot["id"])
            continue
        blockers.append(f"{shot['id']} ({shot['status']})")
    if blockers:
        raise StageError("не все клипы готовы: " + ", ".join(blockers) + " — выполните стадию clips (или assemble с allow_fallback)")

    norm = m.path_of("norm")
    os.makedirs(norm, exist_ok=True)
    # Группируем подряд идущие crossfade-переходы в «серии»; серии склеиваются xfade, затем все — жёсткой склейкой без перекодирования.
    runs: List[List[int]] = []
    for i, shot in enumerate(m.shots):
        if i > 0 and shot.get("transition") == "crossfade":
            runs[-1].append(i)
        else:
            runs.append([i])
    run_files: List[str] = []
    expected = 0.0
    fades_total = 0.0
    for r, idxs in enumerate(runs):
        if len(idxs) == 1:
            run_files.append(clips[idxs[0]])
            expected += float(m.shots[idxs[0]]["duration"])
            continue
        fades = [float(m.shots[i]["transition_duration"]) for i in idxs[1:]]
        out = os.path.join(norm, f"run_{r:03d}.mp4")
        expected += media.xfade_chain([clips[i] for i in idxs], [float(m.shots[i]["duration"]) for i in idxs], fades, out, fps)
        fades_total += sum(fades)
        run_files.append(out)

    os.makedirs(m.path_of("final"), exist_ok=True)
    base_name = _slug(m.data.get("title") or m.data.get("request_id") or "scene")
    silent = os.path.join(norm, "video_silent.mp4") if audios else m.path_of(f"final/{base_name}.mp4")
    if len(run_files) == 1:
        shutil.copyfile(run_files[0], silent)
    else:
        media.concat_copy(run_files, silent, m.workdir)
    final = m.path_of(f"final/{base_name}.mp4")
    audio_paths: List[str] = []
    if audios:
        for a in audios:
            if not os.path.isfile(a):
                raise StageError(f"аудиофайл не найден: {a}")
            audio_paths.append(a)
        media.mix_audio(silent, audio_paths, final, expected, volume=audio_volume)
    info = media.probe(final)
    m.data["assembly"] = {
        "status": "done", "output": os.path.relpath(final, m.workdir).replace(os.sep, "/"),
        "duration": round(info["duration"], 3), "expected_duration": round(expected, 3),
        "crossfade_total": round(fades_total, 3), "fallback_kenburns": fallbacks, "has_audio": info["has_audio"],
        "width": info["width"], "height": info["height"], "fps": round(info["fps"], 3), "created": now_iso(), "cost": 0.0,
    }
    m.save()
    return m.data["assembly"]
