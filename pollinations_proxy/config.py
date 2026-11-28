"""Конфигурация прокси. Всё берётся из переменных окружения (секреты — только оттуда)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Config:
    # --- сервер ---
    host: str = field(default_factory=lambda: os.environ.get("PROXY_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("PROXY_PORT", 7860))
    use_gunicorn: bool = field(default_factory=lambda: _env_bool("USE_GUNICORN", False))
    workers: int = field(default_factory=lambda: _env_int("WORKERS", 1))

    # --- Pollinations ---
    # Ключ ТОЛЬКО из окружения (GitHub Secrets -> POLLINATIONS_API_KEY). Никогда не хардкодить.
    api_key: str = field(default_factory=lambda: os.environ.get("POLLINATIONS_API_KEY", "").strip())
    api_base: str = field(default_factory=lambda: os.environ.get("POLLINATIONS_API_BASE", "https://gen.pollinations.ai").rstrip("/"))
    media_base: str = field(default_factory=lambda: os.environ.get("POLLINATIONS_MEDIA_BASE", "https://media.pollinations.ai").rstrip("/"))
    default_model: str = field(default_factory=lambda: os.environ.get("POLLINATIONS_MODEL", "black-forest-labs/flux.1-kontext-pro"))
    request_timeout: float = field(default_factory=lambda: _env_float("POLLINATIONS_TIMEOUT", 120.0))
    max_retries: int = field(default_factory=lambda: _env_int("POLLINATIONS_MAX_RETRIES", 4))
    # Минимальная пауза между запросами к Pollinations (общая для всех воркеров, секунды).
    min_interval: float = field(default_factory=lambda: _env_float("POLLINATIONS_MIN_INTERVAL", 1.0))

    # --- кэш ---
    cache_dir: Path = field(default_factory=lambda: Path(os.environ.get("CACHE_DIR", "") or (Path(__file__).resolve().parent / "cache")))
    cache_ttl_hours: float = field(default_factory=lambda: _env_float("CACHE_TTL_HOURS", 24))
    cache_max_size_mb: float = field(default_factory=lambda: _env_float("CACHE_MAX_SIZE_MB", 2048))

    # --- прочее ---
    max_upload_mb: int = field(default_factory=lambda: _env_int("MAX_UPLOAD_MB", 25))  # лимит Pollinations на файл
    cors_origins: str = field(default_factory=lambda: os.environ.get("CORS_ORIGINS", "http://127.0.0.1,http://localhost"))

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)


def load_config() -> Config:
    return Config()
