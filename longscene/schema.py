"""Схема shots.json: загрузка, значения по умолчанию, проверка.

shots.json описывает ПЛАН (то, что пишет человек/LLM). Состояние выполнения (status, attempts, job_id,
urls, cost, файлы) хранится в manifest.json — см. manifest.py.

Верхний уровень:
{
  "version": 1,
  "title": "…",
  "style": "общий стиль для всех кадров (английский)",
  "negative": "что исключить (необязательно)",
  "settings": {"width": 832, "height": 480, "fps": 24, "seed": 42,
               "keyframe_model": "black-forest-labs/flux.2-klein-4b", "video_model": "alibaba/wan-2.2-fast",
               "max_refs": 6},
  "character_sheet": [{"id": "hero", "ref": "refs/hero.png", "description": "…"}],
  "style_refs": ["refs/style.png"],
  "shots": [ … ]
}

Кадр (shot):
  id                 строка [A-Za-z0-9_-]{1,32}, уникальная
  scene              id сцены (по умолчанию "main"); end_frame="next" допустим только внутри сцены
  mode               "ai_video" | "kenburns" | "still"
  duration           секунды (по умолчанию 5; для wan-2.2-fast ровно 5)
  keyframe_prompt    описание стартового кадра (английский)  — обязателен, если нет keyframe_image
  keyframe_image     готовая картинка вместо генерации (путь/URL, необязательно)
  prompt             движение для ai_video (английский)      — обязателен для ai_video
  motion             для kenburns: zoom_in | zoom_out | pan_left | pan_right (по умолчанию zoom_in)
  character_refs     список id из character_sheet либо путей/URL картинок
  style              переопределить общий стиль для кадра (необязательно)
  transition         переход В этот кадр: "cut" (по умолчанию) | "crossfade"
  transition_duration  секунды перехода crossfade (по умолчанию 0.5)
  end_frame          "next" | "own" | "none" (по умолчанию: "own", если задан end_keyframe_prompt;
                     иначе "next", если следующий кадр в той же сцене; иначе "none")
  end_keyframe_prompt  описание конечного кадра (для end_frame="own")
  seed               seed кадра (необязательно; для keyframe-модели)
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Tuple

MODES = ("ai_video", "kenburns", "still")
MOTIONS = ("zoom_in", "zoom_out", "pan_left", "pan_right")
TRANSITIONS = ("cut", "crossfade")
END_FRAMES = ("next", "own", "none")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

DEFAULT_SETTINGS: Dict[str, Any] = {
    "width": 832,
    "height": 480,
    "fps": 24,
    "seed": 42,
    "keyframe_model": "black-forest-labs/flux.2-klein-4b",
    "video_model": "alibaba/wan-2.2-fast",
    "max_refs": 6,
}

# Известные ограничения моделей по документации Pollinations (/video/models, 28.11.2026).
# Для неизвестных моделей длительность не проверяется.
VIDEO_MODEL_DURATIONS: Dict[str, Tuple[int, int]] = {
    "alibaba/wan-2.2-fast": (5, 5),
}

SHOT_DEFAULTS: Dict[str, Any] = {
    "scene": "main",
    "mode": "kenburns",
    "duration": 5,
    "motion": "zoom_in",
    "character_refs": [],
    "transition": "cut",
    "transition_duration": 0.5,
}


class PlanError(ValueError):
    def __init__(self, errors: List[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def load_plan(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        try:
            return json.load(fh)
        except json.JSONDecodeError as exc:
            raise PlanError([f"{path}: некорректный JSON: {exc}"]) from exc


def resolve_end_frame(shots: List[Dict[str, Any]], index: int) -> str:
    shot = shots[index]
    explicit = shot.get("end_frame")
    if explicit in END_FRAMES:
        value = explicit
    elif shot.get("end_keyframe_prompt"):
        value = "own"
    elif index + 1 < len(shots) and shots[index + 1].get("scene") == shot.get("scene"):
        value = "next"
    else:
        value = "none"
    if value == "next" and index + 1 >= len(shots):
        value = "none"
    return value


def normalize_plan(plan: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """Возвращает (план с заполненными значениями, ошибки, предупреждения). Вход не изменяется."""
    errors: List[str] = []
    warnings: List[str] = []
    if not isinstance(plan, dict):
        return {}, ["shots.json: корень должен быть объектом"], warnings

    out: Dict[str, Any] = {
        "version": plan.get("version", 1),
        "title": str(plan.get("title") or "scene"),
        "style": str(plan.get("style") or ""),
        "negative": str(plan.get("negative") or ""),
        "settings": dict(DEFAULT_SETTINGS),
        "character_sheet": [],
        "style_refs": [],
        "shots": [],
    }
    settings = plan.get("settings") or {}
    if not isinstance(settings, dict):
        errors.append("settings должен быть объектом")
        settings = {}
    out["settings"].update(settings)
    st = out["settings"]
    for key in ("width", "height", "fps", "max_refs"):
        if not isinstance(st.get(key), int) or st[key] <= 0:
            errors.append(f"settings.{key} должен быть положительным целым")
    if isinstance(st.get("width"), int) and isinstance(st.get("height"), int):
        if st["width"] % 2 or st["height"] % 2:
            errors.append("settings.width/height должны быть чётными (требование yuv420p)")

    sheet = plan.get("character_sheet") or []
    char_ids = set()
    if not isinstance(sheet, list):
        errors.append("character_sheet должен быть списком")
        sheet = []
    for ch in sheet:
        if not isinstance(ch, dict) or not ch.get("id"):
            errors.append("character_sheet: каждый элемент — объект с полем id")
            continue
        if ch["id"] in char_ids:
            errors.append(f"character_sheet: дубликат id {ch['id']}")
        char_ids.add(ch["id"])
        out["character_sheet"].append({"id": str(ch["id"]), "ref": ch.get("ref") or "", "description": str(ch.get("description") or "")})
    refs = plan.get("style_refs") or []
    if not isinstance(refs, list):
        errors.append("style_refs должен быть списком")
        refs = []
    out["style_refs"] = [str(r) for r in refs]

    shots = plan.get("shots")
    if not isinstance(shots, list) or not shots:
        errors.append("shots: нужен непустой список")
        return out, errors, warnings

    seen = set()
    for idx, raw in enumerate(shots):
        label = f"shots[{idx}]"
        if not isinstance(raw, dict):
            errors.append(f"{label}: должен быть объектом")
            continue
        shot = dict(SHOT_DEFAULTS)
        shot.update({k: v for k, v in raw.items() if v is not None})
        sid = str(shot.get("id", ""))
        label = f"shot {sid or idx}"
        if not ID_RE.match(sid):
            errors.append(f"{label}: id должен соответствовать [A-Za-z0-9_-]{{1,32}}")
        elif sid in seen:
            errors.append(f"{label}: дубликат id")
        seen.add(sid)
        shot["id"] = sid
        shot["scene"] = str(shot.get("scene") or "main")
        mode = shot.get("mode")
        if mode not in MODES:
            errors.append(f"{label}: mode должен быть одним из {MODES}")
        try:
            duration = float(shot.get("duration"))
            if not 0.5 <= duration <= 60:
                raise ValueError
            shot["duration"] = int(duration) if duration == int(duration) else duration
        except (TypeError, ValueError):
            errors.append(f"{label}: duration должен быть числом 0.5..60")
            duration = 5
        if not shot.get("keyframe_prompt") and not shot.get("keyframe_image"):
            errors.append(f"{label}: нужен keyframe_prompt (или keyframe_image)")
        if mode == "ai_video":
            if not shot.get("prompt"):
                errors.append(f"{label}: для ai_video нужен prompt (описание движения)")
            limits = VIDEO_MODEL_DURATIONS.get(st["video_model"])
            if limits and not (limits[0] <= duration <= limits[1]):
                errors.append(f"{label}: {st['video_model']} умеет {limits[0]}..{limits[1]} с, а duration={duration}")
        if mode == "kenburns" and shot.get("motion") not in MOTIONS:
            errors.append(f"{label}: motion должен быть одним из {MOTIONS}")
        if shot.get("transition") not in TRANSITIONS:
            errors.append(f"{label}: transition должен быть cut | crossfade")
        try:
            td = float(shot.get("transition_duration"))
            if shot.get("transition") == "crossfade" and not (0.1 <= td <= min(2.0, duration / 2)):
                errors.append(f"{label}: transition_duration должен быть 0.1..min(2, duration/2)")
            shot["transition_duration"] = td
        except (TypeError, ValueError):
            errors.append(f"{label}: transition_duration должен быть числом")
        if shot.get("end_frame") not in (None, *END_FRAMES):
            errors.append(f"{label}: end_frame должен быть next | own | none")
        if shot.get("end_frame") == "own" and not shot.get("end_keyframe_prompt"):
            errors.append(f"{label}: end_frame=own требует end_keyframe_prompt")
        crefs = shot.get("character_refs") or []
        if not isinstance(crefs, list):
            errors.append(f"{label}: character_refs должен быть списком")
            crefs = []
        shot["character_refs"] = [str(c) for c in crefs]
        for c in shot["character_refs"]:
            if c not in char_ids and not re.match(r"^(https?://|[\w./-]+\.(png|jpe?g|webp)$)", c):
                warnings.append(f"{label}: character_refs '{c}' не найден в character_sheet и не похож на путь/URL")
        out["shots"].append(shot)

    if out["shots"]:
        first = out["shots"][0]
        if first.get("transition") == "crossfade":
            warnings.append("первый кадр: transition=crossfade игнорируется")
        for i, shot in enumerate(out["shots"]):
            shot["end_frame"] = resolve_end_frame(out["shots"], i)
            if shot["mode"] != "ai_video":
                shot["end_frame"] = "none"  # конечный кадр нужен только ИИ-видео
        ai = sum(1 for s in out["shots"] if s["mode"] == "ai_video")
        if ai * 2 > len(out["shots"]):
            warnings.append(f"ai_video в {ai} из {len(out['shots'])} кадров (>50%): дорого и медленно — проверьте, что движение действительно нужно")
    return out, errors, warnings


def validate_plan(plan: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    normalized, errors, warnings = normalize_plan(plan)
    if errors:
        raise PlanError(errors)
    return normalized, warnings


def plan_total_duration(plan: Dict[str, Any]) -> float:
    return float(sum(s["duration"] for s in plan["shots"]))


def base_dir_of(path: str) -> str:
    return os.path.dirname(os.path.abspath(path))
