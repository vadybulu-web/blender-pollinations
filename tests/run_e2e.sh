#!/usr/bin/env bash
# E2E без интернета: Blender (headless) -> render.py -> proxy (gunicorn) -> фейк Pollinations -> FFmpeg.
# Использование: BLENDER=/path/to/blender tests/run_e2e.sh   (нужен venv с зависимостями прокси)
set -euo pipefail
cd "$(dirname "$0")/.."
BLENDER="${BLENDER:-blender}"
PY="${PYTHON:-python}"
WORK="$(mktemp -d)"; export CACHE_DIR="$WORK/cache"
FAKE_PORT=19099; PROXY_PORT=17860
pids=()
cleanup() { for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done; rm -rf "$WORK"; }
trap cleanup EXIT

"$PY" tests/fake_pollinations.py $FAKE_PORT >"$WORK/fake.log" 2>&1 & pids+=($!)
POLLINATIONS_API_KEY=test-key POLLINATIONS_API_BASE=http://127.0.0.1:$FAKE_PORT POLLINATIONS_MEDIA_BASE=http://127.0.0.1:$FAKE_PORT \
PROXY_HOST=127.0.0.1 PROXY_PORT=$PROXY_PORT USE_GUNICORN=true WORKERS=1 POLLINATIONS_MIN_INTERVAL=0 \
  "$PY" -m pollinations_proxy.server >"$WORK/proxy.log" 2>&1 & pids+=($!)
for _ in $(seq 1 30); do curl -fsS "http://127.0.0.1:$PROXY_PORT/health" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "http://127.0.0.1:$PROXY_PORT/health"; echo
grep -q gunicorn "$WORK/proxy.log" && echo "OK: proxy runs under gunicorn"

echo "== make test scene"
"$BLENDER" --background --python-exit-code 1 --python blender_scripts/make_test_scene.py -- --output "$WORK/demo.blend" --frames 3

echo "== render + stylize (profile fast, product anime, 3 frames)"
"$BLENDER" --background --python-exit-code 1 --python blender_scripts/render.py -- \
  --scene-file "$WORK/demo.blend" --profile fast --product anime --frame-start 1 --frame-end 3 \
  --prompt "a red cube and a blue ball" --seed 7 --proxy-url "http://127.0.0.1:$PROXY_PORT" \
  --output-dir "$WORK/output" --config-dir ./config

echo "== ffmpeg"
ffmpeg -loglevel error -y -framerate 12 -start_number 1 -i "$WORK/output/stylized/frame_%04d.png" \
  -vf "scale=trunc(iw/2)*2:trunc(ih/2)*2" -c:v libx264 -pix_fmt yuv420p -movflags +faststart "$WORK/output/video.mp4"
ffprobe -v error -count_frames -select_streams v:0 -show_entries stream=codec_name,width,height,nb_read_frames -of default=nw=1 "$WORK/output/video.mp4"

echo "== verify"
"$PY" - "$WORK" <<'PY'
import json, sys
from PIL import Image, ImageChops
w = sys.argv[1]
meta = json.load(open(f"{w}/output/metadata.json"))
assert meta["width"] == meta["height"] == 512 and meta["engine"] == "CYCLES", meta
assert meta["model"] == "black-forest-labs/flux.2-klein-4b" and meta["seed"] == 7
assert meta["prompt"].startswith("Anime style illustration, a red cube"), meta["prompt"]
for f in meta["frames"]:
    raw, sty = Image.open(f["raw"]), Image.open(f["stylized"])
    assert raw.size == sty.size == (512, 512), (raw.size, sty.size)
    # фейк инвертирует цвета: stylized[центр] должен быть инверсией raw[центр]
    r, s = raw.convert("RGB").getpixel((256, 300)), sty.convert("RGB").getpixel((256, 300))
    assert all(abs((255 - a) - b) <= 3 for a, b in zip(r, s)), (r, s)
    assert f["via"] == "edits", f
# кадры анимации различаются (куб вращается)
a, b = Image.open(meta["frames"][0]["raw"]).convert("RGB"), Image.open(meta["frames"][2]["raw"]).convert("RGB")
assert ImageChops.difference(a, b).getbbox() is not None
print("OK: sizes equal, stylized == inverted raw via proxy, animation frames differ, metadata correct")
PY

echo "== second run must hit proxy cache"
"$BLENDER" --background --python-exit-code 1 --python blender_scripts/render.py -- \
  --scene-file "$WORK/demo.blend" --profile fast --product anime --frame-start 1 --frame-end 1 \
  --prompt "a red cube and a blue ball" --seed 7 --proxy-url "http://127.0.0.1:$PROXY_PORT" \
  --output-dir "$WORK/output2" --config-dir ./config >"$WORK/run2.log" 2>&1
grep -q "cache=HIT" "$WORK/run2.log" && echo "OK: cache HIT" || { echo "FAIL: no cache HIT"; exit 1; }

echo "== failure: proxy unreachable must fail (exit != 0), --allow-fallback must succeed"
if "$BLENDER" --background --python-exit-code 1 --python blender_scripts/render.py -- \
  --scene-file "$WORK/demo.blend" --profile fast --frame-end 1 --proxy-url http://127.0.0.1:1 --timeout 3 \
  --output-dir "$WORK/output3" --config-dir ./config >"$WORK/fail.log" 2>&1; then echo "FAIL: expected non-zero exit"; exit 1; fi
echo "OK: failed as expected"
"$BLENDER" --background --python-exit-code 1 --python blender_scripts/render.py -- \
  --scene-file "$WORK/demo.blend" --profile fast --frame-end 1 --proxy-url http://127.0.0.1:1 --timeout 3 --allow-fallback \
  --output-dir "$WORK/output4" --config-dir ./config >/dev/null 2>&1
grep -q raw-fallback "$WORK/output4/metadata.json" && echo "OK: allow-fallback copied raw frame"

echo "== no-stylize"
"$BLENDER" --background --python-exit-code 1 --python blender_scripts/render.py -- \
  --scene-file "$WORK/demo.blend" --profile fast --frame-end 1 --no-stylize --output-dir "$WORK/output5" --config-dir ./config >/dev/null 2>&1
test -f "$WORK/output5/raw/frame_0001.png" && echo "OK: no-stylize"
echo "E2E PASSED"
