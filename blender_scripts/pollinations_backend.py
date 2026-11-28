"""ОПЦИОНАЛЬНЫЙ бэкенд Dream Textures, отправляющий генерацию в Pollinations-прокси.

CI/workflow от этого файла НЕ зависит: render.py работает без Dream Textures.

Реальный интерфейс Dream Textures (api/backend/backend.py, 0.4.x): класс-наследник
`dream_textures.api.Backend` (bpy.types.PropertyGroup) с методами
  list_models(context) -> List[Model], list_schedulers(context), generate(arguments, step_callback, callback).
Файл можно:
  * использовать как аддон-надстройку внутри Blender с установленным Dream Textures
    (см. install_dream_textures.py) — тогда определяется класс PollinationsBackend(Backend);
  * импортировать вне Dream Textures — доступны только stylize_array()/proxy_stylize().

ВНИМАНИЕ: часть, зависящая от самого Dream Textures (класс Backend), проверена только по исходникам
API, но не запускалась с настоящим аддоном (его нет на тестовой машине). stylize_array() — проверена.
Только stdlib + numpy + bpy (всё это есть в Blender).
"""

from __future__ import annotations

import os
import sys
import tempfile
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PROXY_URL = os.environ.get("POLLINATIONS_PROXY_URL", "http://127.0.0.1:7860")
DEFAULT_MODEL = os.environ.get("POLLINATIONS_MODEL", "black-forest-labs/flux.1-kontext-pro")


def _multipart(fields: dict, png: bytes):
    boundary = "----pp" + uuid.uuid4().hex
    body = b""
    for k, v in fields.items():
        if v not in (None, ""):
            body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="in.png"\r\n'
             "Content-Type: image/png\r\n\r\n").encode() + png + b"\r\n" + f"--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def proxy_stylize(png: bytes, prompt: str, negative: str = "", model: str = "", seed: int = 42,
                  width: int = 0, height: int = 0, proxy_url: str = "", timeout: float = 600.0) -> bytes:
    body, ctype = _multipart({"prompt": prompt, "negative_prompt": negative, "model": model or DEFAULT_MODEL,
                              "seed": seed, "width": width or "", "height": height or ""}, png)
    req = urllib.request.Request((proxy_url or PROXY_URL).rstrip("/") + "/stylize", data=body, method="POST",
                                 headers={"Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"proxy HTTP {exc.code}: {exc.read()[:300].decode('utf-8', 'replace')}") from exc


def _array_to_png(arr) -> bytes:
    """numpy (h, w, 3|4), float 0..1 или uint8, строки сверху вниз -> PNG-байты (через bpy.data.images)."""
    import bpy
    import numpy as np

    a = np.asarray(arr)
    if a.dtype != np.float32:
        a = a.astype(np.float32) / (255.0 if a.dtype == np.uint8 else 1.0)
    h, w = a.shape[:2]
    rgba = np.ones((h, w, 4), dtype=np.float32)
    rgba[..., : a.shape[2]] = a[..., :4]
    img = bpy.data.images.new("pp_tmp", w, h, alpha=True)
    try:
        img.pixels.foreach_set(np.flipud(rgba).ravel())  # Blender хранит строки снизу вверх
        img.filepath_raw = os.path.join(tempfile.gettempdir(), f"pp_{uuid.uuid4().hex}.png")
        img.file_format = "PNG"
        img.save()
        with open(img.filepath_raw, "rb") as fh:
            data = fh.read()
        os.unlink(img.filepath_raw)
        return data
    finally:
        bpy.data.images.remove(img)


def _png_to_array(png: bytes):
    import bpy
    import numpy as np

    path = os.path.join(tempfile.gettempdir(), f"pp_{uuid.uuid4().hex}.png")
    with open(path, "wb") as fh:
        fh.write(png)
    img = bpy.data.images.load(path)
    try:
        w, h = img.size
        px = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(px)
        return np.flipud(px.reshape(h, w, 4))[..., :3].copy()
    finally:
        bpy.data.images.remove(img)
        os.unlink(path)


def stylize_array(image, prompt: str, negative: str = "", model: str = "", seed: int = 42, proxy_url: str = ""):
    """img2img для numpy-картинки через прокси; возвращает numpy float32 (h, w, 3), строки сверху вниз."""
    h, w = image.shape[:2]
    return _png_to_array(proxy_stylize(_array_to_png(image), prompt, negative, model, seed, w, h, proxy_url))


# --------------------------------------------------------------------------- Dream Textures
def _import_dt_api():
    """Пробуем разные имена модуля (legacy-аддон и extension Blender 4.2+)."""
    import importlib

    for name in ("dream_textures.api", "bl_ext.user_default.dream_textures.api",
                 "bl_ext.blender_org.dream_textures.api"):
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    return None


_api = _import_dt_api()
PollinationsBackend = None

if _api is not None:  # определяем класс только если Dream Textures реально установлен
    class _PollinationsBackend(_api.Backend):  # type: ignore[misc, name-defined]
        """Бэкенд «Pollinations Cloud» для Dream Textures (генерация идёт в облаке, GPU не нужен)."""

        def list_models(self, context):
            ids = [DEFAULT_MODEL, "black-forest-labs/flux.2-klein-4b", "black-forest-labs/flux.2-pro"]
            return [_api.Model(name=i, description="Pollinations", id=i) for i in ids]

        def list_schedulers(self, context):
            return ["default"]

        def draw_prompt(self, layout, context):
            layout.label(text="Pollinations proxy: " + PROXY_URL)

        def generate(self, arguments, step_callback, callback):
            try:
                task = arguments.task
                image = getattr(task, "image", None)
                if image is None:
                    raise NotImplementedError("Only image-to-image tasks are supported by this backend")
                w, h = arguments.size or (image.shape[1], image.shape[0])
                results = []
                for i in range(max(1, arguments.iterations)):
                    out = stylize_array(image, arguments.prompt.positive, arguments.prompt.negative or "",
                                        arguments.model, arguments.seed + i)
                    results.append(_api.GenerationResult(progress=1, total=1, seed=arguments.seed + i, image=out))
                step_callback(results)
                callback(results)
            except Exception as exc:  # noqa: BLE001 - DT ожидает исключение в callback
                callback(exc)

    _PollinationsBackend.__name__ = "PollinationsBackend"
    PollinationsBackend = _PollinationsBackend
