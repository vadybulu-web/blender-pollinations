"""Wan 2.2 TI2V-5B image-to-video on Modal (no content filter in pipeline).

Usage (from repo root, PC CLI):
  modal run modal/wan_video.py::download            # one-time: weights -> Volume (CPU only)
  modal run modal/wan_video.py --shots shots.json --kf-dir DIR --out-dir DIR
All clips are generated in ONE GPU container call; each finished clip is
written to the Volume immediately so a timeout keeps partial results.
"""
import json
import os
import time
from pathlib import Path

import modal

APP_NAME = "wan-video"
MODEL_ID = "Wan-AI/Wan2.2-TI2V-5B-Diffusers"
MODEL_DIR = "/models/wan22-ti2v-5b"
GPU = os.environ.get("WAN_GPU", "L40S")
GPU_TIMEOUT = int(os.environ.get("WAN_TIMEOUT", "1200"))  # hard cap on GPU seconds per call
SOFT_BUDGET_S = int(os.environ.get("WAN_SOFT_BUDGET", "960"))  # don't start a new clip after this

app = modal.App(APP_NAME)
vol = modal.Volume.from_name("wan-weights", create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("ffmpeg")
    .pip_install(
        "torch==2.6.0",
        "diffusers>=0.35.1",
        "transformers>=4.51,<5",
        "accelerate",
        "safetensors",
        "sentencepiece",
        "ftfy",
        "imageio",
        "imageio-ffmpeg",
        "huggingface_hub[hf_transfer]",
        "pillow",
        "numpy<2.3",
    )
    .env({"HF_HUB_ENABLE_HF_TRANSFER": "1"})
)


@app.function(image=image, volumes={"/models": vol}, cpu=4, memory=4096, timeout=1800)
def download():
    from huggingface_hub import snapshot_download

    t = time.time()
    snapshot_download(
        MODEL_ID,
        local_dir=MODEL_DIR,
        allow_patterns=["*.json", "*.safetensors", "tokenizer/*", "scheduler/*"],
    )
    vol.commit()
    size = sum(p.stat().st_size for p in Path(MODEL_DIR).rglob("*") if p.is_file())
    print(f"downloaded {size/1e9:.1f} GB in {time.time()-t:.0f}s")


@app.function(
    image=image,
    gpu=GPU,
    volumes={"/models": vol},
    timeout=GPU_TIMEOUT,
    scaledown_window=60,
    memory=32768,
)
def generate(shots: list, keyframes: dict, run_id: str, steps: int = 30, guidance: float = 5.0,
             width: int = 832, height: int = 480, num_frames: int = 121, fps: int = 24):
    import io

    import torch
    from diffusers import AutoencoderKLWan, WanImageToVideoPipeline
    from diffusers.utils import export_to_video
    from PIL import Image

    t0 = time.time()
    vae = AutoencoderKLWan.from_pretrained(MODEL_DIR, subfolder="vae", torch_dtype=torch.float32)
    pipe = WanImageToVideoPipeline.from_pretrained(MODEL_DIR, vae=vae, torch_dtype=torch.bfloat16)
    pipe.to("cuda")
    # no safety checker exists in this pipeline; nothing filters prompts or frames
    print(f"[load] {time.time()-t0:.0f}s", flush=True)

    out_dir = Path("/models/outputs") / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    results = {}
    neg = ("blurry, low quality, distorted, deformed hands, extra limbs, cartoon, anime, "
           "text, watermark, static frame, frozen, jpeg artifacts")
    cur_steps = steps
    for s in shots:
        el = time.time() - t0
        if el > SOFT_BUDGET_S:
            print(f"[skip] {s['id']} soft budget reached at {el:.0f}s", flush=True)
            results[s["id"]] = {"skipped": True}
            continue
        img = Image.open(io.BytesIO(keyframes[s["id"]])).convert("RGB").resize((width, height))
        t = time.time()
        frames = pipe(
            image=img,
            prompt=s["prompt"],
            negative_prompt=neg,
            height=height,
            width=width,
            num_frames=num_frames,
            num_inference_steps=cur_steps,
            guidance_scale=guidance,
            generator=torch.Generator("cuda").manual_seed(s.get("seed", 777)),
        ).frames[0]
        p = out_dir / f"{s['id']}_raw.mp4"
        export_to_video(frames, str(p), fps=fps)
        vol.commit()
        dt = time.time() - t
        print(f"[clip] {s['id']} {dt:.0f}s steps={cur_steps}", flush=True)
        results[s["id"]] = {"seconds": round(dt), "steps": cur_steps, "bytes": p.read_bytes()}
        # adapt steps if the first clip was slow so the rest fit the budget
        remaining = len([x for x in shots if x["id"] not in results])
        if remaining and dt * remaining > (SOFT_BUDGET_S - (time.time() - t0)) and cur_steps > 20:
            cur_steps = 20
            print("[adapt] steps -> 20", flush=True)
    results["_total_s"] = round(time.time() - t0)
    return results


@app.local_entrypoint()
def main(shots: str, kf_dir: str, out_dir: str, run_id: str = "nyc-modal-1", steps: int = 30):
    data = json.loads(Path(shots).read_text(encoding="utf-8"))
    kfs = {s["id"]: (Path(kf_dir) / f"{s['id']}.png").read_bytes() for s in data["shots"]}
    t = time.time()
    res = generate.remote(data["shots"], kfs, run_id, steps=steps)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    meta = {}
    for k, v in res.items():
        if k.startswith("_"):
            meta[k] = v
            continue
        b = v.pop("bytes", None)
        if b:
            (out / f"{k}_raw.mp4").write_bytes(b)
        meta[k] = v
    meta["_wall_s"] = round(time.time() - t)
    (out / "modal_run.json").write_text(json.dumps(meta, indent=1))
    print(json.dumps(meta))
