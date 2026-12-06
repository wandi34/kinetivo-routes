"""ffmpeg/ffprobe wrappers and preview images."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PIL import Image, ImageDraw

VIDEO_MAGIC = {
    "mp4": lambda h: h[4:8] == b"ftyp",
    "mov": lambda h: h[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"),
    "m4v": lambda h: h[4:8] == b"ftyp",
    "mkv": lambda h: h[:4] == b"\x1a\x45\xdf\xa3",
    "webm": lambda h: h[:4] == b"\x1a\x45\xdf\xa3",
    "avi": lambda h: h[:4] == b"RIFF" and h[8:12] == b"AVI ",
    "ogv": lambda h: h[:4] == b"OggS",
}


class MediaError(RuntimeError):
    pass


def video_type_ok(filename: str, head: bytes) -> bool:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    check = VIDEO_MAGIC.get(ext)
    return bool(check and len(head) >= 12 and check(head))


@dataclass
class ProbeResult:
    codec: str
    width: int
    height: int
    fps: float | None
    duration_s: float | None


def probe(path: Path) -> ProbeResult:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,width,height,avg_frame_rate,r_frame_rate:format=duration",
             "-of", "json", str(path)],
            capture_output=True, check=True, timeout=120,
        ).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise MediaError("ffprobe konnte die Videodatei nicht lesen.") from exc
    data = json.loads(out or b"{}")
    streams = data.get("streams") or []
    if not streams:
        raise MediaError("Die Datei enthält keinen Videostream.")
    s = streams[0]

    def rate(v: str | None) -> float | None:
        try:
            n, d = (v or "0/0").split("/")
            return float(n) / float(d) if float(d) else None
        except ValueError:
            return None

    duration = data.get("format", {}).get("duration")
    return ProbeResult(
        codec=s.get("codec_name", "?"),
        width=int(s.get("width") or 0),
        height=int(s.get("height") or 0),
        fps=rate(s.get("avg_frame_rate")) or rate(s.get("r_frame_rate")),
        duration_s=float(duration) if duration else None,
    )


def make_thumbnail(src: Path, dst: Path, at_s: float, width: int = 640) -> None:
    try:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{max(0.0, at_s):.2f}", "-i", str(src),
             "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "4", "-f", "image2", str(dst)],
            capture_output=True, check=True, timeout=300,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise MediaError("Vorschaubild konnte nicht erzeugt werden.") from exc
    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaError("Vorschaubild ist leer.")


def make_profile_png(profile: list[list[float]], dst: Path, size=(800, 200)) -> None:
    """Elevation profile preview: filled area, min/max labels are left to the UI."""
    w, h = size
    img = Image.new("RGB", (w, h), (255, 255, 255))
    if len(profile) >= 2:
        d_max = profile[-1][0] or 1.0
        eles = [p[1] for p in profile]
        lo, hi = min(eles), max(eles)
        span = max(hi - lo, 20.0)
        lo -= span * 0.1
        span *= 1.2
        pad = 4

        def xy(d, e):
            return pad + (w - 2 * pad) * d / d_max, h - pad - (h - 2 * pad) * (e - lo) / span

        line = [xy(d, e) for d, e in profile]
        draw = ImageDraw.Draw(img)
        draw.polygon([(line[0][0], h - pad), *line, (line[-1][0], h - pad)], fill=(198, 222, 245))
        draw.line(line, fill=(29, 93, 160), width=2)
    img.save(dst, "PNG", optimize=True)


def transcode_cmd(src: Path, dst: Path, quality: int, gop: int, max_height: int, threads: int) -> list[str]:
    # Godot plays Ogg Theora only. No audio: video rides are silent and
    # Incyclist ignores audio anyway. Height is capped (never upscaled),
    # width stays even for yuv420p.
    vf = f"scale=-2:'min({max_height},ih)':flags=lanczos,format=yuv420p"
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y",
        "-threads", str(threads), "-i", str(src),
        "-map", "0:v:0", "-an", "-sn", "-dn", "-map_metadata", "-1",
        "-vf", vf,
        "-c:v", "libtheora", "-q:v", str(quality), "-g", str(gop),
        "-progress", "pipe:1", "-nostats",
        "-f", "ogg", str(dst),
    ]


def transcode(
    src: Path, dst: Path, duration_s: float | None, *, quality: int, gop: int, max_height: int,
    threads: int, on_progress: Callable[[float], bool],
) -> None:
    """Run ffmpeg; ``on_progress(fraction)`` returns False to cancel."""
    cmd = transcode_cmd(src, dst, quality, gop, max_height, threads)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    cancelled = False
    assert proc.stdout is not None
    for line in proc.stdout:
        key, _, value = line.strip().partition("=")
        if key == "out_time_us" and duration_s:
            try:
                frac = min(1.0, max(0.0, int(value) / 1e6 / duration_s))
            except ValueError:
                continue
            if not on_progress(frac):
                cancelled = True
                proc.terminate()
                break
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    err = proc.stderr.read() if proc.stderr else ""
    if cancelled:
        dst.unlink(missing_ok=True)
        raise MediaError("Transkodierung abgebrochen.")
    if proc.returncode != 0:
        dst.unlink(missing_ok=True)
        raise MediaError("ffmpeg ist fehlgeschlagen: " + err.strip()[-500:])
