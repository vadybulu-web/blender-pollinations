"""Wan 2.2 TI2V-5B (text+image -> video) on Modal, t2v and i2v in one warm container.

Weights: Hugging Face Wan-AI/Wan2.2-TI2V-5B-Diffusers, cached once in the Modal Volume
"wan-weights" (shared with modal/wan_video.py; download() is a no-op when already cached).

Usage (from repo root):
  modal run modal/wan22_modal.py::download                       # one-time, CPU only, idempotent
  modal run modal/wan22_modal.py --mode t2v --prompt-file p.txt --out out.mp4
  modal run modal/wan22_modal.py --mode i2v --prompt-file p.txt --image start.png --out out.mp4

Defaults follow the model card: 704x1280, 121 frames @ 24 fps, 50 steps, CFG 5.0 (no distilled/few-step).
Single L40S (48 GB) holds the 5B transformer + umT5 + VAE in bf16 without offload.
The container scales down 60 s after the last call, and the hard timeout caps GPU seconds.
Nothing here reads or prints any token; Modal credentials come from the local Modal profile.
"""
import io
import os
import time
from pathlib import Path

import modal

APP_NAME = "wan22-modal"
MODEL_ID = "Wan-AI/Wan2.2-TI2V-5B-Diffusers"
MODEL_DIR = "/models/wan22-ti2v-5b"
GPU = os.environ.get("WAN_GPU", "L40S")
GPU_TIMEOUT = int(os.environ.get("WAN_TIMEOUT", "1500"))

app = modal.App(APP_NAME)
vol = modal.Volume.from_name("wan-weights", create_if_missing=True)

# same package set as modal/wan_video.py so the cached image layers are reused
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
    .env({"HF_HUB_ENABLE_HF_TRANSFER": "1", "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True"})
)

NEGATIVE = (
    "bright tones, overexposed, static, blurred details, subtitles, style, works, paintings, images, "
    "static, overall gray, worst quality, low quality, JPEG compression residue, ugly, incomplete, "
    "extra fingers, poorly drawn hands, poorly drawn faces, deformed, disfigured, misshapen limbs, "
    "fused fingers, still picture, messy background, three legs, many people in the background, "
    "walking backwards"
)


@app.function(image=image, volumes={"/models": vol}, cpu=4, memory=4096, timeout=1800)
def download():
    """Download the weights once. Skips if model_index.json and the transformer shards exist."""
    from huggingface_hub import snapshot_download

    t = time.time()
    if (Path(MODEL_DIR) / "model_index.json").exists() and list(Path(MODEL_DIR).glob("transformer/*.safetensors")):
        print("weights already cached in volume wan-weights; nothing to download")
        return {"downloaded": False, "seconds": 0.0}
    snapshot_download(
        MODEL_ID,
        local_dir=MODEL_DIR,
        allow_patterns=["*.json", "*.safetensors", "tokenizer/*", "scheduler/*"],
    )
    vol.commit()
    size = sum(p.stat().st_size for p in Path(MODEL_DIR).rglob("*") if p.is_file())
    print(f"downloaded {size/1e9:.1f} GB in {time.time()-t:.0f}s")
    return {"downloaded": True, "seconds": time.time() - t, "gb": size / 1e9}


@app.cls(
    image=image,
    gpu=GPU,
    volumes={"/models": vol},
    timeout=GPU_TIMEOUT,
    scaledown_window=60,  # nothing idles: container exits 60 s after the last call
    memory=32768,
)
class Wan22:
    @modal.enter()
    def load(self):
        import torch
        from diffusers import AutoencoderKLWan, WanImageToVideoPipeline, WanPipeline

        t0 = time.time()
        vae = AutoencoderKLWan.from_pretrained(MODEL_DIR, subfolder="vae", torch_dtype=torch.float32)
        self.t2v_pipe = WanPipeline.from_pretrained(MODEL_DIR, vae=vae, torch_dtype=torch.bfloat16)
        self.t2v_pipe.to("cuda")
        # i2v pipeline shares the already-loaded modules (no second copy in VRAM)
        self.i2v_pipe = WanImageToVideoPipeline.from_pretrained(
            MODEL_DIR,
            vae=vae,
            text_encoder=self.t2v_pipe.text_encoder,
            transformer=self.t2v_pipe.transformer,
            torch_dtype=torch.bfloat16,
        )
        self.i2v_pipe.to("cuda")
        self.load_s = time.time() - t0
        print(f"[load] {self.load_s:.0f}s", flush=True)

    def _run(self, mode, prompt, image_bytes, negative_prompt, width, height, num_frames, fps, steps, guidance, seed):
        import torch
        from diffusers.utils import export_to_video
        from PIL import Image

        t = time.time()
        pipe = self.i2v_pipe if mode == "i2v" else self.t2v_pipe

        def free_before_decode(p, i, ts, cb_kwargs):
            # 704x1280x121f VAE decode (fp32) needs ~20 GB on top of the DiT + umT5 (~21 GB):
            # after the last denoising step park both on CPU so the decode fits a 48 GB L40S.
            if i == steps - 1:
                p.transformer.to("cpu")
                p.text_encoder.to("cpu")
                torch.cuda.empty_cache()
            return cb_kwargs

        kw = dict(
            callback_on_step_end=free_before_decode,
            prompt=prompt,
            negative_prompt=negative_prompt or NEGATIVE,
            height=height,
            width=width,
            num_frames=num_frames,
            num_inference_steps=steps,
            guidance_scale=guidance,
            generator=torch.Generator("cuda").manual_seed(seed),
        )
        if mode == "i2v":
            img = Image.open(io.BytesIO(image_bytes)).convert("RGB").resize((width, height))
            frames = pipe(image=img, **kw).frames[0]
        else:
            frames = pipe(**kw).frames[0]
        gen_s = time.time() - t
        pipe.transformer.to("cuda")  # restore for the next warm call
        pipe.text_encoder.to("cuda")
        p = Path("/tmp/out.mp4")
        export_to_video(frames, str(p), fps=fps)
        print(f"[gen] {mode} {width}x{height} {num_frames}f {steps} steps: {gen_s:.0f}s", flush=True)
        return {"mp4": p.read_bytes(), "gen_s": gen_s, "load_s": self.load_s, "mode": mode}

    @modal.method()
    def t2v(self, prompt: str, negative_prompt: str = "", width: int = 1280, height: int = 704,
            num_frames: int = 121, fps: int = 24, steps: int = 50, guidance: float = 5.0, seed: int = 42):
        return self._run("t2v", prompt, None, negative_prompt, width, height, num_frames, fps, steps, guidance, seed)

    @modal.method()
    def i2v(self, prompt: str, image: bytes, negative_prompt: str = "", width: int = 1280, height: int = 704,
            num_frames: int = 121, fps: int = 24, steps: int = 50, guidance: float = 5.0, seed: int = 42):
        return self._run("i2v", prompt, image, negative_prompt, width, height, num_frames, fps, steps, guidance, seed)


@app.local_entrypoint()
def main(mode: str = "t2v", prompt_file: str = "", prompt: str = "", image: str = "", out: str = "wan22_out.mp4",
         width: int = 1280, height: int = 704, num_frames: int = 121, fps: int = 24, steps: int = 50,
         guidance: float = 5.0, seed: int = 42):
    text = Path(prompt_file).read_text(encoding="utf-8").strip() if prompt_file else prompt
    if not text:
        raise SystemExit("give --prompt-file or --prompt")
    w = Wan22()
    t0 = time.time()
    if mode == "i2v":
        if not image:
            raise SystemExit("--image is required for i2v")
        r = w.i2v.remote(text, Path(image).read_bytes(), "", width, height, num_frames, fps, steps, guidance, seed)
    else:
        r = w.t2v.remote(text, "", width, height, num_frames, fps, steps, guidance, seed)
    Path(out).write_bytes(r["mp4"])
    print(f"saved {out}  load_s={r['load_s']:.0f} gen_s={r['gen_s']:.0f} wall_s={time.time()-t0:.0f}")
