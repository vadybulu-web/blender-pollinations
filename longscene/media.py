"""FFmpeg/ffprobe: Ken Burns, нормализация клипов, склейка, xfade, звук, QC. Только subprocess со списком аргументов (без shell)."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger("longscene.media")

FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")
ZOOM_AMOUNT = 0.15  # 15% приближения/отдаления за клип
PAN_ZOOM = 1.15     # фиксированный зум для панорам

# Единые параметры кодирования: все клипы одинаковые -> склейка `-c copy` без перекодирования.
ENC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-profile:v", "high", "-level", "4.0",
       "-pix_fmt", "yuv420p", "-an"]


class MediaError(RuntimeError):
    pass


def have_ffmpeg() -> bool:
    return shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None


def run(cmd: Sequence[str], timeout: float = 900.0) -> str:
    try:
        proc = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise MediaError(f"не найден исполняемый файл: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"таймаут {cmd[0]} ({timeout:.0f} с)") from exc
    if proc.returncode != 0:
        raise MediaError(f"{os.path.basename(cmd[0])} завершился с кодом {proc.returncode}: {proc.stderr[-600:]}")
    return proc.stdout


def probe(path: str) -> Dict[str, Any]:
    out = run([FFPROBE, "-v", "error", "-show_entries", "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate,nb_frames",
               "-of", "json", path], timeout=60)
    data = json.loads(out or "{}")
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    fmt = data.get("format", {})
    fps = 0.0
    if video and video.get("r_frame_rate") and "/" in video["r_frame_rate"]:
        num, den = video["r_frame_rate"].split("/")
        fps = float(num) / float(den) if float(den) else 0.0
    return {
        "duration": float(fmt.get("duration") or 0.0),
        "size": int(fmt.get("size") or 0),
        "has_video": video is not None,
        "has_audio": audio is not None,
        "width": int(video.get("width") or 0) if video else 0,
        "height": int(video.get("height") or 0) if video else 0,
        "fps": fps,
        "codec": video.get("codec_name") if video else None,
    }


def to_png(src: str, dst: str, width: int, height: int) -> None:
    """Любое изображение -> PNG точного размера (cover: масштаб с обрезкой по центру)."""
    run([FFMPEG, "-y", "-loglevel", "error", "-i", src, "-vf",
         f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}", "-frames:v", "1", dst], timeout=120)


def _frames(duration: float, fps: int) -> int:
    return max(1, int(round(duration * fps)))


def render_kenburns(image: str, out: str, motion: str, duration: float, width: int, height: int, fps: int) -> None:
    n = _frames(duration, fps)
    last = max(1, n - 1)
    if motion == "zoom_in":
        z, x, y = f"1+{ZOOM_AMOUNT}*on/{last}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif motion == "zoom_out":
        z, x, y = f"{1 + ZOOM_AMOUNT}-{ZOOM_AMOUNT}*on/{last}", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif motion == "pan_left":   # камера уходит влево: окно движется справа налево
        z, x, y = f"{PAN_ZOOM}", f"(iw-iw/zoom)*(1-on/{last})", "(ih-ih/zoom)/2"
    elif motion == "pan_right":
        z, x, y = f"{PAN_ZOOM}", f"(iw-iw/zoom)*on/{last}", "(ih-ih/zoom)/2"
    else:
        raise MediaError(f"неизвестный motion: {motion}")
    # Предварительное увеличение ×4 убирает дрожание zoompan от округления до целых пикселей.
    vf = (f"scale={width * 4}:{height * 4}:force_original_aspect_ratio=increase,crop={width * 4}:{height * 4},"
          f"zoompan=z='{z}':x='{x}':y='{y}':d={n}:s={width}x{height}:fps={fps},format=yuv420p")
    run([FFMPEG, "-y", "-loglevel", "error", "-i", image, "-vf", vf, "-frames:v", str(n), "-r", str(fps), *ENC,
         "-movflags", "+faststart", out], timeout=600)


def render_still(image: str, out: str, duration: float, width: int, height: int, fps: int) -> None:
    n = _frames(duration, fps)
    vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps={fps},format=yuv420p"
    run([FFMPEG, "-y", "-loglevel", "error", "-loop", "1", "-framerate", str(fps), "-i", image, "-vf", vf,
         "-frames:v", str(n), "-r", str(fps), *ENC, "-movflags", "+faststart", out], timeout=300)


def normalize_clip(src: str, out: str, duration: float, width: int, height: int, fps: int) -> None:
    """Приводит клип модели к единому размеру/fps/длительности (короткий — дополняется последним кадром)."""
    n = _frames(duration, fps)
    vf = (f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps={fps},"
          f"tpad=stop_mode=clone:stop_duration=3,setpts=PTS-STARTPTS,format=yuv420p")
    run([FFMPEG, "-y", "-loglevel", "error", "-i", src, "-vf", vf, "-frames:v", str(n), "-r", str(fps), *ENC,
         "-movflags", "+faststart", out], timeout=600)


def qc_clip(path: str, expected_duration: float, width: int, height: int,
            duration_tolerance: float = 0.75, aspect_tolerance: float = 0.08) -> Tuple[bool, str, Dict[str, Any]]:
    """Проверка клипа модели через ffprobe: есть видео, длительность, пропорции, размер файла."""
    try:
        info = probe(path)
    except (MediaError, ValueError) as exc:
        return False, f"ffprobe не смог прочитать файл: {exc}", {}
    if not info["has_video"] or info["width"] <= 0 or info["height"] <= 0:
        return False, "нет видеопотока", info
    if info["size"] < 5000:
        return False, f"подозрительно маленький файл ({info['size']} байт)", info
    if abs(info["duration"] - expected_duration) > duration_tolerance:
        return False, f"длительность {info['duration']:.2f} с, ожидалось {expected_duration:.2f}±{duration_tolerance}", info
    want = width / height
    got = info["width"] / info["height"]
    if abs(got - want) / want > aspect_tolerance:
        return False, f"пропорции {info['width']}x{info['height']} не совпадают с {width}x{height}", info
    if info["height"] < min(height, 240):
        return False, f"слишком маленькое разрешение {info['width']}x{info['height']}", info
    return True, "ok", info


def concat_copy(clips: Sequence[str], out: str, workdir: str) -> None:
    listing = os.path.join(workdir, ".concat.txt")
    with open(listing, "w", encoding="utf-8") as fh:
        for clip in clips:
            fh.write("file '" + os.path.abspath(clip).replace("'", "'\\''") + "'\n")
    try:
        run([FFMPEG, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", listing, "-c", "copy",
             "-movflags", "+faststart", out], timeout=900)
    finally:
        try:
            os.unlink(listing)
        except OSError:
            pass


def xfade_chain(clips: Sequence[str], durations: Sequence[float], fades: Sequence[float], out: str, fps: int) -> float:
    """Склейка с плавными переходами. fades[k] — длительность перехода между клипом k и k+1.
    Возвращает ожидаемую длительность результата = сумма клипов − сумма переходов."""
    if len(clips) < 2:
        raise MediaError("xfade_chain: нужно минимум 2 клипа")
    inputs: List[str] = []
    for c in clips:
        inputs += ["-i", c]
    parts: List[str] = []
    cur_len = float(durations[0])
    prev = "[0:v]"
    for k in range(1, len(clips)):
        d = float(fades[k - 1])
        offset = cur_len - d
        label = f"[v{k}]"
        parts.append(f"{prev}[{k}:v]xfade=transition=fade:duration={d:.3f}:offset={offset:.3f}{label}")
        cur_len = cur_len + float(durations[k]) - d
        prev = label
    fc = ";".join(parts) + f";{prev}format=yuv420p[vout]"
    run([FFMPEG, "-y", "-loglevel", "error", *inputs, "-filter_complex", fc, "-map", "[vout]", "-r", str(fps), *ENC,
         "-movflags", "+faststart", out], timeout=1800)
    return cur_len


def mix_audio(video: str, audios: Sequence[str], out: str, duration: float, volume: float = 1.0, fade_out: float = 2.0) -> None:
    """Подкладывает звук: каждая дорожка зацикливается, обрезается по длине видео, затем amix; в конце затухание."""
    inputs: List[str] = ["-i", video]
    chains: List[str] = []
    for i, audio in enumerate(audios, start=1):
        inputs += ["-stream_loop", "-1", "-i", audio]
        chains.append(f"[{i}:a]atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,volume={volume}[a{i}]")
    labels = "".join(f"[a{i}]" for i in range(1, len(audios) + 1))
    if len(audios) > 1:
        chains.append(f"{labels}amix=inputs={len(audios)}:duration=longest:normalize=0[am]")
        last = "[am]"
    else:
        last = "[a1]"
    fo = min(fade_out, duration / 2)
    chains.append(f"{last}afade=t=out:st={max(0.0, duration - fo):.3f}:d={fo:.3f}[aout]")
    run([FFMPEG, "-y", "-loglevel", "error", *inputs, "-filter_complex", ";".join(chains), "-map", "0:v", "-map", "[aout]",
         "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-t", f"{duration:.3f}", "-movflags", "+faststart", out], timeout=900)
