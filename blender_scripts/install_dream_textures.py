#!/usr/bin/env python3
"""ОПЦИОНАЛЬНАЯ установка аддона Dream Textures + регистрация бэкенда Pollinations.

В CI не нужна и по умолчанию ничего не делает. Запуск:

  DREAM_TEXTURES_ZIP=/path/dream_textures.zip \
  blender --background --python blender_scripts/install_dream_textures.py

Zip берите из релизов https://github.com/carson-katri/dream-textures/releases (платформенный вариант).
Скрипт никогда не падает с ошибкой (exit 0): отсутствие аддона — не повод ронять рендер.
"""

import os
import sys

try:
    import bpy  # type: ignore
except ImportError:
    bpy = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    if bpy is None:
        print("[dream-textures] bpy not available, skip")
        return 0
    zip_path = os.environ.get("DREAM_TEXTURES_ZIP", "").strip()
    if not zip_path:
        print("[dream-textures] DREAM_TEXTURES_ZIP not set — optional step skipped")
        return 0
    if not os.path.isfile(zip_path):
        print(f"[dream-textures] zip not found: {zip_path} — skipped")
        return 0
    try:
        bpy.ops.preferences.addon_install(filepath=zip_path, overwrite=True)
        bpy.ops.preferences.addon_enable(module="dream_textures")
        bpy.ops.wm.save_userpref()
        print("[dream-textures] addon installed and enabled")
    except Exception as exc:  # noqa: BLE001
        print(f"[dream-textures] install failed (ignored): {exc}")
        return 0
    try:
        import pollinations_backend

        if pollinations_backend.PollinationsBackend is None:
            print("[dream-textures] Dream Textures API not importable; backend not registered")
        else:
            bpy.utils.register_class(pollinations_backend.PollinationsBackend)
            print("[dream-textures] Pollinations backend registered for this session")
    except Exception as exc:  # noqa: BLE001
        print(f"[dream-textures] backend registration failed (ignored): {exc}")
    return 0


if __name__ == "__main__":
    main()
