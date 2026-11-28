#!/usr/bin/env python3
"""Рендер кадров Blender + img2img-стилизация через Pollinations-прокси.

Запуск (внутри Blender, поэтому ТОЛЬКО stdlib — ни requests, ни PIL, ни PyYAML там нет):

  blender --background --python-exit-code 1 --python blender_scripts/render.py -- \
      --scene-file scene.blend --profile fast --frame-start 1 --frame-end 3 \
      --prompt "anime style" --proxy-url http://127.0.0.1:7860 --output-dir ./output

Для каждого кадра:
  1) обычный рендер Blender            -> output/raw/frame_0001.png
  2) POST {proxy}/stylize (img2img)    -> output/stylized/frame_0001.png
Затем workflow собирает output/stylized/*.png в output/video.mp4 через FFmpeg.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

try:
    import bpy  # type: ignore
except ImportError:  # позволяет импортировать модуль для тестов вне Blender
    bpy = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import profiles  # noqa: E402


def parse_args(argv=None):
    if argv is None:
        argv = sys.argv
        argv = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(description="Blender render + Pollinations img2img")
    p.add_argument("--scene-file", required=True)
    p.add_argument("--profile", default="quality")
    p.add_argument("--product", default="", help="ключ из config/product_config.yaml")
    p.add_argument("--frame-start", type=int, default=1)
    p.add_argument("--frame-end", type=int, default=1)
    p.add_argument("--prompt", default="beautiful scene")
    p.add_argument("--negative-prompt", default="")
    p.add_argument("--model", default="", help="перекрывает model из профиля")
    p.add_argument("--seed", type=int, default=42, help="один seed на все кадры = стабильнее стиль")
    p.add_argument("--proxy-url", default="http://127.0.0.1:7860")
    p.add_argument("--output-dir", default="./output")
    p.add_argument("--config-dir", default="")
    p.add_argument("--no-stylize", action="store_true", help="только рендер, без Pollinations")
    p.add_argument("--allow-fallback", action="store_true",
                   help="если стилизация кадра не удалась — взять сырой кадр вместо ошибки")
    p.add_argument("--save-blend", action="store_true", help="сохранить result.blend в output (большой файл)")
    p.add_argument("--timeout", type=float, default=600.0, help="таймаут одного запроса к прокси, сек")
    return p.parse_args(argv)


def apply_profile(scene, prof):
    scene.render.resolution_x = int(prof["width"])
    scene.render.resolution_y = int(prof["height"])
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGB"
    engine = str(prof.get("engine", "CYCLES")).upper()
    scene.render.engine = engine
    if engine == "CYCLES":
        scene.cycles.device = "CPU"
        scene.cycles.samples = int(prof.get("samples", 32))
    return engine


def build_multipart(fields, file_field, file_name, file_bytes):
    boundary = "----pp" + uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        if value is None or value == "":
            continue
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{file_name}"\r\n'
                  "Content-Type: image/png\r\n\r\n").encode() + file_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def stylize_via_proxy(proxy_url, png_path, fields, timeout, retries=2):
    """POST кадра на прокси, вернуть (png_bytes, via, cache). Бросает RuntimeError при ошибке."""
    with open(png_path, "rb") as fh:
        data = fh.read()
    body, ctype = build_multipart(fields, "image", os.path.basename(png_path), data)
    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(proxy_url.rstrip("/") + "/stylize", data=body, method="POST",
                                     headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(), resp.headers.get("X-Via", ""), resp.headers.get("X-Cache", "")
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "replace")
            last = f"HTTP {exc.code}: {detail}"
            if exc.code < 500 and exc.code != 429:
                break
        except (urllib.error.URLError, OSError) as exc:
            last = f"connection error: {exc}"
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"stylize failed for {png_path}: {last}")


def compose_prompt(args, product):
    prompt = f"{product.get('prompt_prefix', '')}{args.prompt}{product.get('prompt_suffix', '')}"
    negative = args.negative_prompt or product.get("negative_prompt", "")
    return prompt, negative


def render_frames(args):
    if bpy is None:
        raise RuntimeError("render.py must run inside Blender (blender --background --python ...)")
    if not os.path.exists(args.scene_file):
        raise FileNotFoundError(f"Scene file not found: {args.scene_file}")
    if args.frame_end < args.frame_start:
        raise ValueError("--frame-end must be >= --frame-start")

    prof = profiles.load_profile(args.profile, args.config_dir)
    product = profiles.load_product(args.product, args.config_dir)
    model = args.model or prof.get("model", "")
    prompt, negative = compose_prompt(args, product)

    bpy.ops.wm.open_mainfile(filepath=os.path.abspath(args.scene_file))
    scene = bpy.context.scene
    if scene.camera is None:
        raise RuntimeError("Scene has no active camera")
    engine = apply_profile(scene, prof)
    scene.frame_start, scene.frame_end = args.frame_start, args.frame_end

    raw_dir = os.path.join(args.output_dir, "raw")
    sty_dir = os.path.join(args.output_dir, "stylized")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(sty_dir, exist_ok=True)

    report = []
    total = args.frame_end - args.frame_start + 1
    for i, frame in enumerate(range(args.frame_start, args.frame_end + 1), 1):
        name = f"frame_{frame:04d}.png"
        raw_path, sty_path = os.path.join(raw_dir, name), os.path.join(sty_dir, name)
        scene.frame_set(frame)
        scene.render.filepath = raw_path
        print(f"[{i}/{total}] render frame {frame} ({engine}, {scene.render.resolution_x}x{scene.render.resolution_y})")
        bpy.ops.render.render(write_still=True)
        entry = {"frame": frame, "raw": raw_path}
        if args.no_stylize:
            entry["stylized"] = None
        else:
            fields = {"prompt": prompt, "negative_prompt": negative, "model": model, "seed": args.seed,
                      "width": scene.render.resolution_x, "height": scene.render.resolution_y,
                      "quality": prof.get("quality", "")}
            try:
                png, via, cache = stylize_via_proxy(args.proxy_url, raw_path, fields, args.timeout)
                with open(sty_path, "wb") as fh:
                    fh.write(png)
                entry.update(stylized=sty_path, via=via, cache=cache)
                print(f"    stylized via={via} cache={cache}")
            except RuntimeError as exc:
                if not args.allow_fallback:
                    raise
                print(f"    WARNING: {exc}; using raw frame")
                with open(raw_path, "rb") as src, open(sty_path, "wb") as dst:
                    dst.write(src.read())
                entry.update(stylized=sty_path, via="raw-fallback", error=str(exc))
        report.append(entry)

    if args.save_blend:
        bpy.ops.wm.save_as_mainfile(filepath=os.path.join(args.output_dir, "result.blend"), copy=True)

    metadata = {
        "scene_file": args.scene_file, "profile": args.profile, "product": args.product,
        "engine": engine, "width": scene.render.resolution_x, "height": scene.render.resolution_y,
        "fps": prof.get("fps", 24), "model": model, "seed": args.seed, "prompt": prompt,
        "negative_prompt": negative, "frame_start": args.frame_start, "frame_end": args.frame_end,
        "stylized": not args.no_stylize, "frames": report,
    }
    with open(os.path.join(args.output_dir, "metadata.json"), "w", encoding="utf-8") as fh:
        json.dump(metadata, fh, indent=2, ensure_ascii=False)
    print(f"Render complete. Output: {args.output_dir}")


def main():
    args = parse_args()
    print("=" * 50)
    print(f"Scene: {args.scene_file} | profile: {args.profile} | frames {args.frame_start}-{args.frame_end}")
    print(f"Proxy: {args.proxy_url} | stylize: {not args.no_stylize} | output: {args.output_dir}")
    print("=" * 50)
    try:
        render_frames(args)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
