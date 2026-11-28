"""Оценка стоимости. 1 pollen = $1 (по условию задачи). Живые цены — из публичных списков моделей
(GET /video/models, GET /image/models), если есть ключ и сеть; иначе значения по умолчанию.

Цена картинки берётся из pricing.completionImageTokens (для flux.2-klein-4b — за изображение, по списку моделей),
цена видео — pricing.completionVideoSeconds (за секунду).
Допущения буфера (повторы) задаются параметрами и явно печатаются — это НЕ измеренные значения.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

import requests

DEFAULT_VIDEO_PER_SECOND = {"alibaba/wan-2.2-fast": 0.01}
DEFAULT_IMAGE_PER_IMAGE = {"black-forest-labs/flux.2-klein-4b": 0.005}
FALLBACK_VIDEO = 0.01
FALLBACK_IMAGE = 0.005


@dataclass
class Prices:
    video_per_second: float
    image_per_image: float
    source: str  # "default" | "live" | "live-partial"


def default_prices(video_model: str, image_model: str) -> Prices:
    return Prices(DEFAULT_VIDEO_PER_SECOND.get(video_model, FALLBACK_VIDEO),
                  DEFAULT_IMAGE_PER_IMAGE.get(image_model, FALLBACK_IMAGE), "default")


def fetch_live_prices(api_base: str, api_key: str, video_model: str, image_model: str,
                      session: Optional[requests.Session] = None, timeout: float = 15.0) -> Prices:
    http = session or requests.Session()
    prices = default_prices(video_model, image_model)
    found = 0
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    for path, model, kind in (("/video/models", video_model, "video"), ("/image/models", image_model, "image")):
        try:
            resp = http.get(api_base.rstrip("/") + path, headers=headers, timeout=timeout)
            if resp.status_code != 200:
                continue
            for entry in resp.json():
                if entry.get("name") != model and model not in (entry.get("aliases") or []):
                    continue
                pricing = entry.get("pricing") or {}
                if kind == "video" and "completionVideoSeconds" in pricing:
                    prices.video_per_second = float(pricing["completionVideoSeconds"]); found += 1
                if kind == "image" and "completionImageTokens" in pricing:
                    prices.image_per_image = float(pricing["completionImageTokens"]); found += 1
        except (requests.RequestException, ValueError, TypeError):
            continue
    prices.source = "live" if found == 2 else ("live-partial" if found else "default")
    return prices


def estimate(manifest_data: Dict[str, Any], prices: Prices, clip_retry_rate: float = 0.25,
             keyframe_retry_rate: float = 0.30, remaining_only: bool = False) -> Dict[str, Any]:
    """Оценка для манифеста. remaining_only=True считает только невыполненное (для продолжения)."""
    kf_images = 0
    ai_seconds = 0.0
    ai_clips = 0
    kenburns = still = 0
    for shot in manifest_data["shots"]:
        need_kf = not (remaining_only and shot.get("keyframe_status") == "done")
        if shot.get("keyframe_image"):
            need_kf = False
        if need_kf:
            kf_images += 1
        if shot.get("end_frame") == "own" and shot["mode"] == "ai_video":
            if not (remaining_only and shot.get("files", {}).get("end_keyframe")):
                kf_images += 1
        if shot["mode"] == "ai_video":
            ai_clips += 1
            if not (remaining_only and shot.get("clip_status") == "done"):
                ai_seconds += float(shot["duration"])
        elif shot["mode"] == "kenburns":
            kenburns += 1
        else:
            still += 1
    kf_cost = kf_images * prices.image_per_image
    clip_cost = ai_seconds * prices.video_per_second
    base = kf_cost + clip_cost
    buffer = kf_cost * keyframe_retry_rate + clip_cost * clip_retry_rate
    worst_clip = clip_cost * 3  # 1 + максимум 2 повтора
    return {
        "shots": len(manifest_data["shots"]),
        "ai_video_clips": ai_clips, "kenburns_clips": kenburns, "still_clips": still,
        "keyframe_images": kf_images, "ai_video_seconds": ai_seconds,
        "price_source": prices.source,
        "price_video_per_second": prices.video_per_second, "price_image": prices.image_per_image,
        "keyframes_cost": round(kf_cost, 4), "clips_cost": round(clip_cost, 4),
        "base_total": round(base, 4),
        "assumed_clip_retry_rate": clip_retry_rate, "assumed_keyframe_retry_rate": keyframe_retry_rate,
        "expected_with_retries": round(base + buffer, 4),
        "worst_case": round(kf_cost * (1 + keyframe_retry_rate) + worst_clip, 4),
        "currency": "pollen (1 pollen = $1 по условию)",
    }


def format_estimate(est: Dict[str, Any]) -> str:
    return "\n".join([
        "Оценка стоимости (цены: %s; ai_video %.4f/с, картинка %.4f):" % (est["price_source"], est["price_video_per_second"], est["price_image"]),
        f"  кадров: {est['shots']} (ai_video {est['ai_video_clips']}, kenburns {est['kenburns_clips']}, still {est['still_clips']})",
        f"  ключевые кадры: {est['keyframe_images']} шт = {est['keyframes_cost']:.3f}",
        f"  ИИ-видео: {est['ai_video_seconds']:.0f} с = {est['clips_cost']:.3f}",
        f"  БАЗА: {est['base_total']:.3f} pollen (~${est['base_total']:.2f})",
        f"  с допущением повторов (клипы {est['assumed_clip_retry_rate']:.0%}, ключевые {est['assumed_keyframe_retry_rate']:.0%} — допущение, не измерение): {est['expected_with_retries']:.3f}",
        f"  худший случай (клипы ×3, ключевые +{est['assumed_keyframe_retry_rate']:.0%}): {est['worst_case']:.3f}",
    ])
