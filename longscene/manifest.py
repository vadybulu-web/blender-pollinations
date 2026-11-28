"""manifest.json — состояние выполнения. Потокобезопасный внутри процесса, атомарная запись на диск.

Между процессами блокировок нет (lock-free): единственный писатель на request_id обеспечивает
`concurrency` в GitHub Actions; запись атомарна (os.replace), поэтому читатель/упавший процесс
никогда не видят полу-файл.

Поля кадра (кроме полей плана): status, keyframe_status, clip_status, attempts{keyframe,end_keyframe,clip},
job_id, urls{keyframe,end_keyframe,clip}, files{keyframe,end_keyframe,clip,raw}, cost{keyframe,clip}, error, qc.
status кадра: pending -> keyframe_done -> generated (клип сгенерирован Coze-генератором, ждёт скачивания в Actions)
-> done | flagged (не прошёл QC после повторов) | failed.
Поля, которые пишет Coze-генератор (coze/longscene_generate.py): urls{keyframe,end_keyframe,clip}, keyframe_status, clip_status
(submitted/generated), job_id, cost, attempts{keyframe,end_keyframe,clip,variation}, error. Файлов (files) он не создаёт:
их скачивает Actions по URL (stages.materialize_*), поэтому ключ Pollinations Actions не нужен.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from typing import Any, Dict, List, Optional

from .util import atomic_write_json, now_iso, stable_hash

MANIFEST_VERSION = 1
PLAN_FIELDS = ["scene", "mode", "duration", "motion", "keyframe_prompt", "keyframe_image", "end_keyframe_prompt",
               "prompt", "character_refs", "style", "transition", "transition_duration", "end_frame", "seed"]


def _blank_state() -> Dict[str, Any]:
    return {
        "status": "pending",
        "keyframe_status": "pending",
        "clip_status": "pending",
        "attempts": {"keyframe": 0, "end_keyframe": 0, "clip": 0},
        "job_id": None,
        "urls": {},
        "files": {},
        "cost": {"keyframe": 0.0, "clip": 0.0},
        "error": None,
        "qc": None,
    }


class Manifest:
    def __init__(self, path: str, data: Optional[Dict[str, Any]] = None):
        self.path = path
        self.workdir = os.path.dirname(os.path.abspath(path)) or "."
        self.lock = threading.RLock()
        self.data: Dict[str, Any] = data if data is not None else {}

    # ------------------------------------------------------------------ io
    @classmethod
    def load(cls, path: str) -> "Manifest":
        with open(path, "r", encoding="utf-8") as fh:
            return cls(path, json.load(fh))

    @classmethod
    def exists(cls, path: str) -> bool:
        return os.path.isfile(path)

    def save(self) -> None:
        with self.lock:
            self.data["updated"] = now_iso()
            atomic_write_json(self.path, self.data)

    # ------------------------------------------------------------------ access
    @property
    def shots(self) -> List[Dict[str, Any]]:
        return self.data["shots"]

    @property
    def settings(self) -> Dict[str, Any]:
        return self.data["settings"]

    def shot(self, shot_id: str) -> Dict[str, Any]:
        for shot in self.shots:
            if shot["id"] == shot_id:
                return shot
        raise KeyError(shot_id)

    def index_of(self, shot_id: str) -> int:
        for i, shot in enumerate(self.shots):
            if shot["id"] == shot_id:
                return i
        raise KeyError(shot_id)

    def update(self, shot_id: str, **fields: Any) -> None:
        """Обновляет поля кадра (словари urls/files/cost/attempts сливаются) и сразу сохраняет."""
        with self.lock:
            shot = self.shot(shot_id)
            for key, value in fields.items():
                if key in ("urls", "files", "cost", "attempts") and isinstance(value, dict):
                    shot.setdefault(key, {}).update(value)
                else:
                    shot[key] = value
            shot["status"] = self.derive_status(shot)
            self.save()

    @staticmethod
    def derive_status(shot: Dict[str, Any]) -> str:
        clip, kf = shot.get("clip_status"), shot.get("keyframe_status")
        if clip == "done":
            return "done"
        if clip == "flagged":
            return "flagged"
        if clip == "generated":  # клип сгенерирован снаружи (Coze), URL в manifest, файл ещё не скачан
            return "generated"
        if kf == "failed" or clip == "failed":
            return "failed"
        if kf == "done":
            return "keyframe_done"
        return "pending"

    def path_of(self, rel: str) -> str:
        return os.path.join(self.workdir, rel)

    # ------------------------------------------------------------------ gate
    @property
    def gate(self) -> Dict[str, Any]:
        return self.data.setdefault("gate", {"keyframes": "pending", "approved_at": None})

    def set_gate(self, state: str) -> None:
        with self.lock:
            self.gate["keyframes"] = state
            self.gate["approved_at"] = now_iso() if state == "approved" else None
            self.save()

    # ------------------------------------------------------------------ summary
    def summary(self) -> Dict[str, Any]:
        with self.lock:
            counts: Dict[str, int] = {}
            by_mode: Dict[str, int] = {}
            kf_done = 0
            cost_kf = cost_clip = 0.0
            for shot in self.shots:
                counts[shot["status"]] = counts.get(shot["status"], 0) + 1
                by_mode[shot["mode"]] = by_mode.get(shot["mode"], 0) + 1
                kf_done += 1 if shot.get("keyframe_status") == "done" else 0
                cost_kf += float(shot.get("cost", {}).get("keyframe", 0) or 0)
                cost_clip += float(shot.get("cost", {}).get("clip", 0) or 0)
            total = len(self.shots)
            return {
                "request_id": self.data.get("request_id"),
                "title": self.data.get("title"),
                "total_shots": total,
                "by_status": counts,
                "by_mode": by_mode,
                "done": counts.get("done", 0),
                "flagged": counts.get("flagged", 0),
                "failed": counts.get("failed", 0),
                "pending": total - counts.get("done", 0) - counts.get("flagged", 0) - counts.get("failed", 0),
                "keyframes_done": kf_done,
                "gate": self.gate.get("keyframes"),
                "cost_spent": round(cost_kf + cost_clip + float(self.data.get("assembly", {}).get("cost", 0) or 0), 4),
                "cost_note": "оценка по тарифу (pollen), не выписка биллинга",
                "assembly": self.data.get("assembly", {}),
                "updated": self.data.get("updated"),
            }


def kf_identity(shot: Dict[str, Any], settings: Dict[str, Any], plan: Dict[str, Any], refs: List[str]) -> str:
    return stable_hash("kf", shot.get("keyframe_prompt"), shot.get("keyframe_image"), shot.get("style") or plan.get("style"),
                       plan.get("negative"), refs, shot.get("seed", settings.get("seed")), settings.get("keyframe_model"),
                       settings["width"], settings["height"])


def end_kf_identity(shot: Dict[str, Any], settings: Dict[str, Any], plan: Dict[str, Any], refs: List[str], start_id: str) -> str:
    return stable_hash("kfend", shot.get("end_keyframe_prompt"), shot.get("style") or plan.get("style"), plan.get("negative"),
                       refs, start_id, settings.get("keyframe_model"), settings["width"], settings["height"])


def sync_plan(manifest: Optional[Manifest], manifest_path: str, plan: Dict[str, Any], request_id: str,
              shot_refs: Dict[str, List[str]]) -> Dict[str, Any]:
    """Создаёт manifest из плана или сливает изменения плана в существующий. Возвращает отчёт {'reset_keyframes': [...], ...}.

    Кадры, чьи хеши (ключевой кадр / клип) не изменились, сохраняют статус и файлы — это основа
    продолжения после сбоя. Изменился ключевой кадр -> сбрасываются он и клип; изменился только клип -> только клип.
    """
    report: Dict[str, Any] = {"created": manifest is None, "reset_keyframes": [], "reset_clips": [], "added": [], "removed": []}
    settings = plan["settings"]
    old_by_id = {s["id"]: s for s in (manifest.shots if manifest else [])}
    new_shots: List[Dict[str, Any]] = []
    kf_ids: Dict[str, str] = {}
    for shot in plan["shots"]:
        kf_ids[shot["id"]] = kf_identity(shot, settings, plan, shot_refs.get(shot["id"], []))
    for i, shot in enumerate(plan["shots"]):
        entry: Dict[str, Any] = {"id": shot["id"]}
        for field in PLAN_FIELDS:
            entry[field] = copy.deepcopy(shot.get(field))
        entry["resolved_refs"] = shot_refs.get(shot["id"], [])
        entry["kf_hash"] = kf_ids[shot["id"]]
        end_part = None
        if shot["mode"] == "ai_video" and shot["end_frame"] == "next":
            end_part = kf_ids[plan["shots"][i + 1]["id"]]
        elif shot["mode"] == "ai_video" and shot["end_frame"] == "own":
            end_part = end_kf_identity(shot, settings, plan, shot_refs.get(shot["id"], []), kf_ids[shot["id"]])
        entry["end_kf_hash"] = end_part if shot["end_frame"] == "own" else None
        entry["clip_hash"] = stable_hash("clip", shot["mode"], shot.get("prompt"), shot.get("motion"), shot["duration"],
                                         settings["video_model"], settings["width"], settings["height"], settings["fps"],
                                         shot["end_frame"], end_part, kf_ids[shot["id"]])
        old = old_by_id.get(shot["id"])
        state = _blank_state()
        if old is None:
            if manifest is not None:
                report["added"].append(shot["id"])
        else:
            state = {k: copy.deepcopy(old.get(k, v)) for k, v in _blank_state().items()}
            if old.get("kf_hash") != entry["kf_hash"]:
                state = _blank_state()
                report["reset_keyframes"].append(shot["id"])
            elif old.get("end_kf_hash") != entry["end_kf_hash"]:
                state["files"].pop("end_keyframe", None)
                state["urls"].pop("end_keyframe", None)
                state["attempts"]["end_keyframe"] = 0
                report["reset_keyframes"].append(shot["id"] + "_end")
                state["clip_status"], state["job_id"], state["error"], state["qc"] = "pending", None, None, None
                state["files"].pop("clip", None); state["files"].pop("raw", None); state["urls"].pop("clip", None)
                state["attempts"]["clip"] = 0
            elif old.get("clip_hash") != entry["clip_hash"]:
                state["clip_status"], state["job_id"], state["error"], state["qc"] = "pending", None, None, None
                state["files"].pop("clip", None); state["files"].pop("raw", None); state["urls"].pop("clip", None)
                state["attempts"]["clip"] = 0
                state["cost"]["clip"] = 0.0
                report["reset_clips"].append(shot["id"])
        entry.update(state)
        entry["status"] = Manifest.derive_status(entry)
        new_shots.append(entry)
    report["removed"] = [sid for sid in old_by_id if sid not in {s["id"] for s in new_shots}]

    data = {
        "version": MANIFEST_VERSION,
        "request_id": request_id,
        "title": plan["title"],
        "created": (manifest.data.get("created") if manifest else None) or now_iso(),
        "settings": settings,
        "style": plan["style"],
        "negative": plan["negative"],
        "character_sheet": plan["character_sheet"],
        "style_refs": plan["style_refs"],
        "gate": (manifest.data.get("gate") if manifest else None) or {"keyframes": "pending", "approved_at": None},
        "shots": new_shots,
        "assembly": (manifest.data.get("assembly") if manifest else None) or {"status": "pending"},
    }
    if report["reset_keyframes"] or report["added"]:
        data["gate"] = {"keyframes": "pending", "approved_at": None}
    if report["reset_clips"] or report["reset_keyframes"] or report["added"] or report["removed"]:
        data["assembly"] = {"status": "pending"}
    if manifest is None:
        manifest = Manifest(manifest_path, data)
    else:
        manifest.data = data
    manifest.save()
    report["manifest"] = manifest
    return report
