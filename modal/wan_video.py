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


# ---------------------------------------------------------------------------
# Blender-guided stage (replaces Pollinations in the pipeline's AI step).
# Wan2.1-VACE-14B restyles a Blender control render (depth/mist pass, near = white)
# into photoreal footage, keeping the Blender camera and motion blocking; an optional
# reference image keeps the heroine's look identical across shots. lightx2v
# step-distill LoRA -> 8 steps without CFG, so a 4 s 480p clip costs ~1-2 GPU minutes.
# ---------------------------------------------------------------------------
VACE_ID = "Wan-AI/Wan2.1-VACE-14B-diffusers"
VACE_DIR = "/models/wan21-vace-14b"
VACE_BF16 = "/models/wan21-vace-14b/transformer-bf16"
LORA_REPO = "Kijai/WanVideo_comfy"
LORA_FILE = "Wan21_T2V_14B_lightx2v_cfg_step_distill_lora_rank32.safetensors"
VACE_GPU = os.environ.get("VACE_GPU", "H100")
VACE_TIMEOUT = int(os.environ.get("VACE_TIMEOUT", "1500"))  # hard cap per call (~$1.65 on H100)
VACE_SOFT = int(os.environ.get("VACE_SOFT", "1250"))         # no new clip after this

vace_image = image.pip_install("peft>=0.15")


@app.function(image=vace_image, volumes={"/models": vol}, cpu=8, memory=73728, timeout=3600)
def download_vace():
    """CPU-only: weights -> Volume; transformer stored once as bf16 (63 GB fp32 -> 31 GB)."""
    import torch
    from diffusers import WanVACETransformer3DModel
    from huggingface_hub import hf_hub_download, snapshot_download

    t = time.time()
    snapshot_download(VACE_ID, local_dir=VACE_DIR,
                      allow_patterns=["model_index.json", "scheduler/*", "text_encoder/*", "tokenizer/*",
                                      "vae/*", "transformer/*"])
    hf_hub_download(LORA_REPO, LORA_FILE, local_dir=f"{VACE_DIR}/lora")
    print(f"[dl] {time.time()-t:.0f}s", flush=True)
    if not Path(VACE_BF16, "config.json").exists():
        tr = WanVACETransformer3DModel.from_pretrained(VACE_DIR, subfolder="transformer", torch_dtype=torch.bfloat16)
        tr.save_pretrained(VACE_BF16, max_shard_size="10GB")
        del tr
        import shutil
        shutil.rmtree(f"{VACE_DIR}/transformer")
    vol.commit()
    size = sum(p.stat().st_size for p in Path(VACE_DIR).rglob("*") if p.is_file())
    print(f"[vace] stored {size/1e9:.1f} GB in {time.time()-t:.0f}s", flush=True)


@app.function(image=vace_image, gpu=VACE_GPU, volumes={"/models": vol}, timeout=VACE_TIMEOUT,
              scaledown_window=60, memory=65536)
def vace_generate(shots: list, controls: dict, ref_png: bytes, run_id: str, steps: int = 8,
                  guidance: float = 1.0, width: int = 832, height: int = 480, fps: int = 16,
                  lora: bool = True, flow_shift: float = 5.0):
    """controls[id] = mp4 bytes of the Blender control render (num_frames = 4n+1)."""
    import io
    import tempfile

    import imageio
    import torch
    from diffusers import AutoencoderKLWan, UniPCMultistepScheduler, WanVACEPipeline, WanVACETransformer3DModel
    from diffusers.utils import export_to_video
    from PIL import Image

    t0 = time.time()
    tr = WanVACETransformer3DModel.from_pretrained(VACE_BF16, torch_dtype=torch.bfloat16)
    vae = AutoencoderKLWan.from_pretrained(VACE_DIR, subfolder="vae", torch_dtype=torch.float32)
    pipe = WanVACEPipeline.from_pretrained(VACE_DIR, transformer=tr, vae=vae, torch_dtype=torch.bfloat16)
    pipe.scheduler = UniPCMultistepScheduler.from_config(pipe.scheduler.config, flow_shift=flow_shift)
    if lora:
        try:
            pipe.load_lora_weights(f"{VACE_DIR}/lora", weight_name=LORA_FILE, adapter_name="lightx2v")
            pipe.set_adapters(["lightx2v"], adapter_weights=[1.0])
        except Exception as e:  # fall back to plain sampling with CFG
            print(f"[lora] failed: {e!r}; using 20 steps cfg 5", flush=True)
            lora, steps, guidance = False, 20, 5.0
    pipe.to("cuda")
    print(f"[load] {time.time()-t0:.0f}s lora={lora}", flush=True)

    ref = Image.open(io.BytesIO(ref_png)).convert("RGB") if ref_png else None
    out_dir = Path("/models/outputs") / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    neg = ("cartoon, 3d render, cgi, video game, toy, plastic, mannequin, doll, low poly, smooth untextured walls, white dog, dalmatian, cow, blurry, deformed, extra limbs, bad hands, "
           "text, watermark, static frame, jpeg artifacts, overexposed")
    results = {}
    for s in shots:
        el = time.time() - t0
        if el > VACE_SOFT:
            print(f"[skip] {s['id']} soft budget at {el:.0f}s", flush=True)
            results[s["id"]] = {"skipped": True}
            continue
        with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
            f.write(controls[s["id"]]); f.flush()
            frames = [Image.fromarray(a).convert("RGB").resize((width, height)) for a in imageio.get_reader(f.name, "ffmpeg")]
        n = len(frames)
        n = n - ((n - 1) % 4)
        frames = frames[:n]
        refs = [ref.resize((width, height))] if (ref is not None and s.get("ref", True)) else None
        t = time.time()
        out = pipe(
            video=frames,
            reference_images=refs,
            conditioning_scale=float(s.get("control_strength", 1.0)),
            prompt=s["prompt"],
            negative_prompt=neg,
            height=height, width=width, num_frames=n,
            num_inference_steps=steps,
            guidance_scale=guidance,
            generator=torch.Generator("cuda").manual_seed(int(s.get("seed", 777))),
        ).frames[0]
        p = out_dir / f"{s['id']}_ai.mp4"
        export_to_video(out, str(p), fps=fps)
        vol.commit()
        dt = time.time() - t
        print(f"[clip] {s['id']} {n}f {dt:.0f}s steps={steps}", flush=True)
        results[s["id"]] = {"seconds": round(dt), "frames": n, "steps": steps, "bytes": p.read_bytes()}
    results["_total_s"] = round(time.time() - t0)
    results["_lora"] = lora
    return results


@app.local_entrypoint()
def vace(shots: str, control_dir: str, out_dir: str, ref: str = "", run_id: str = "nyc-blender-1",
         only: str = "", steps: int = 8):
    """modal run modal/wan_video.py::vace --shots S.json --control-dir DIR --out-dir DIR [--ref heroine.png]"""
    data = json.loads(Path(shots).read_text(encoding="utf-8"))
    sh = [s for s in data["shots"] if not only or s["id"] in only.split(",")]
    for s in sh:
        s["prompt"] = ", ".join(x for x in (s["prompt"], data.get("style", "")) if x)
    ctrl = {s["id"]: (Path(control_dir) / f"{s['id']}_control.mp4").read_bytes() for s in sh}
    ref_b = Path(ref).read_bytes() if ref else b""
    t = time.time()
    res = vace_generate.remote(sh, ctrl, ref_b, run_id, steps=steps)
    out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)
    meta = {}
    for k, v in res.items():
        if isinstance(v, dict):
            b = v.pop("bytes", None)
            if b:
                (out / f"{k}_ai.mp4").write_bytes(b)
        meta[k] = v
    meta["_wall_s"] = round(time.time() - t)
    (out / "vace_run.json").write_text(json.dumps(meta, indent=1))
    print(json.dumps(meta))
