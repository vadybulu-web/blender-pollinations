"""Blender -> Modal (Wan VACE) -> MMAudio -> FFmpeg: the pipeline's AI stage without Pollinations.

  python -m longscene.modal_stage --shots modal/shots_blender_nyc.json --work DIR \
      --blender "C:/Program Files/Blender Foundation/Blender 4.2/blender.exe" \
      --modal D:/Tools/modal-venv/Scripts/modal.exe --ref heroine.png [--steps layout,controls,ai,audio,assemble]

Stages (each is skipped when its outputs already exist, so a re-run resumes):
  layout   Blender builds the set + blocking (blender_scripts/nyc_layout.py) and renders a mist/depth
           control pass + workbench preview per shot.
  controls FFmpeg packs depth frames into <id>_control.mp4 (16 fps, 4n+1 frames).
  ai       one Modal call (modal/wan_video.py::vace, H100, hard timeout) restyles all controls into
           photoreal clips; the heroine reference keeps her look identical across shots.
  audio    MMAudio (workgroup montage_gen_audio, gf_mmaudio.py) makes a per-shot soundtrack from each clip.
  assemble FFmpeg muxes audio per shot and hard-cuts the shots into the final mp4.
No API keys are read here; Modal uses the CLI's own token (~/.modal.toml).
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def run(cmd, **kw):
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def stage_layout(a, ids):
    out = Path(a.work) / "layout"
    todo = [i for i in ids if not (out / i / f"depth_{a.frames - 1:04d}.png").exists()]
    if todo:
        run([a.blender, "-b", "--factory-startup", "-P", REPO / "blender_scripts" / "nyc_layout.py", "--",
             "--out", out, "--shots", ",".join(todo), "--fps", a.fps, "--frames", a.frames])


def stage_controls(a, ids):
    lay, ctrl = Path(a.work) / "layout", Path(a.work) / "ctrl"
    ctrl.mkdir(parents=True, exist_ok=True)
    for i in ids:
        for src, dst, crf in (("depth", "control", 12), ("prev", "preview", 20)):
            o = ctrl / f"{i}_{dst}.mp4"
            if not o.exists():
                run([a.ffmpeg, "-loglevel", "error", "-y", "-framerate", a.fps, "-i", lay / i / f"{src}_%04d.png",
                     "-vf", "format=yuv420p", "-c:v", "libx264", "-crf", crf, o])


def stage_ai(a, ids):
    ai = Path(a.work) / "ai"
    todo = [i for i in ids if not (ai / f"{i}_ai.mp4").exists()]
    if not todo:
        return
    cmd = [a.modal, "run", REPO / "modal" / "wan_video.py::vace", "--shots", a.shots,
           "--control-dir", Path(a.work) / "ctrl", "--out-dir", ai, "--only", ",".join(todo),
           "--run-id", a.run_id, "--steps", a.ai_steps]
    if a.ref:
        cmd += ["--ref", a.ref]
    run(cmd, cwd=os.environ.get("TEMP", "/tmp"))  # cwd outside repo: repo/modal/ would shadow the modal package


def stage_audio(a, ids, shots):
    if not a.mmaudio_python or not a.mmaudio_script:
        print("[audio] skipped (no --mmaudio-python/--mmaudio-script)")
        return
    au = Path(a.work) / "audio"
    au.mkdir(parents=True, exist_ok=True)
    for i in ids:
        o = au / f"{i}.wav"
        if o.exists():
            continue
        s = shots[i]
        run([a.mmaudio_python, a.mmaudio_script, "--video", Path(a.work) / "ai" / f"{i}_ai.mp4",
             "--prompt", s.get("audio", s["prompt"]), "--neg", "music, speech, voice, singing, talking",
             "--out", o, "--duration", str(round(a.frames / a.fps)), "--seed", "4242", "--gpu", "1"])


def stage_assemble(a, ids):
    w = Path(a.work)
    parts = []
    for i in ids:
        v, au, o = w / "ai" / f"{i}_ai.mp4", w / "audio" / f"{i}.wav", w / "final" / f"{i}.mp4"
        o.parent.mkdir(parents=True, exist_ok=True)
        if au.exists():
            run([a.ffmpeg, "-loglevel", "error", "-y", "-i", v, "-i", au, "-map", "0:v", "-map", "1:a", "-c:v", "libx264",
                 "-crf", "16", "-r", "16", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-shortest", o])
        else:
            run([a.ffmpeg, "-loglevel", "error", "-y", "-i", v, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                 "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-crf", "16", "-r", "16", "-c:a", "aac", "-shortest", o])
        parts.append(o)
    lst = w / "final" / "list.txt"
    lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts))
    out = Path(a.out) if a.out else w / "final" / "nyc_run_blender.mp4"
    run([a.ffmpeg, "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", out])
    print(f"[done] {out}")


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--shots", required=True)
    p.add_argument("--work", required=True)
    p.add_argument("--out", default="")
    p.add_argument("--ref", default="")
    p.add_argument("--blender", default=shutil.which("blender") or "blender")
    p.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "ffmpeg")
    p.add_argument("--modal", default=shutil.which("modal") or "modal")
    p.add_argument("--mmaudio-python", default="")
    p.add_argument("--mmaudio-script", default="")
    p.add_argument("--run-id", default="nyc-blender-1")
    p.add_argument("--ai-steps", type=int, default=8)
    p.add_argument("--only", default="")
    p.add_argument("--steps", default="layout,controls,ai,audio,assemble")
    a = p.parse_args(argv)
    data = json.loads(Path(a.shots).read_text(encoding="utf-8"))
    a.fps, a.frames = int(data.get("fps", 16)), int(data.get("frames", 65))
    shots = {s["id"]: s for s in data["shots"]}
    ids = [i for i in shots if not a.only or i in a.only.split(",")]
    st = a.steps.split(",")
    if "layout" in st: stage_layout(a, ids)
    if "controls" in st: stage_controls(a, ids)
    if "ai" in st: stage_ai(a, ids)
    if "audio" in st: stage_audio(a, ids, shots)
    if "assemble" in st: stage_assemble(a, ids)


if __name__ == "__main__":
    sys.exit(main())
