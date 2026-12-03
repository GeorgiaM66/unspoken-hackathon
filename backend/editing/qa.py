"""FFmpeg run helper and output QA (probe, validation, decode check, luma, contact sheet)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

from backend.editing import EditingError

DEFAULT_TIMEOUT_S = 300
FRAME_TOLERANCE_S = 1 / 30
_TAIL_CHARS = 2000


def _tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise EditingError(f"{name} was not found on PATH")
    return found


def _tail(text: str) -> str:
    text = (text or "").strip()
    return text[-_TAIL_CHARS:]


def _run(cmd: list[str], cwd, timeout: float) -> subprocess.CompletedProcess:
    """Run ``cmd``; kill it on timeout, raise EditingError with the stderr tail on failure."""
    proc = subprocess.Popen(
        cmd, cwd=None if cwd is None else str(cwd), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        raise EditingError(f"{Path(cmd[0]).stem} timed out after {timeout}s: {_tail(err)}") from None
    if proc.returncode != 0:
        raise EditingError(f"{Path(cmd[0]).stem} failed (exit {proc.returncode}): {_tail(err)}")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def run_ffmpeg(args, cwd=None, timeout: float = DEFAULT_TIMEOUT_S) -> subprocess.CompletedProcess:
    """Run ffmpeg with ``args`` (no shell). Raises EditingError with the stderr tail."""
    if isinstance(args, (str, bytes)):
        raise EditingError("args must be a list of arguments, not a string")
    cmd = [_tool("ffmpeg"), "-hide_banner", "-nostdin", *[str(a) for a in args]]
    return _run(cmd, cwd, timeout)


def probe(path, timeout: float = 60) -> dict:
    """ffprobe JSON (streams and format) for ``path``."""
    cmd = [_tool("ffprobe"), "-v", "error", "-show_streams", "-show_format",
           "-of", "json", str(path)]
    result = _run(cmd, None, timeout)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise EditingError(f"ffprobe returned invalid JSON for {path}: {exc}") from None


def _rate(value) -> Fraction | None:
    try:
        f = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None
    return f


def _duration_s(stream: dict, fmt: dict) -> float | None:
    """Video stream duration, else nb_frames / frame rate, else format duration."""
    for key in ("duration",):
        try:
            return float(stream[key])
        except (KeyError, TypeError, ValueError):
            pass
    rate = _rate(stream.get("avg_frame_rate") or stream.get("r_frame_rate"))
    try:
        frames = int(stream["nb_frames"])
    except (KeyError, TypeError, ValueError):
        frames = None
    if frames is not None and rate:
        return float(frames / rate)
    try:
        return float(fmt["duration"])
    except (KeyError, TypeError, ValueError):
        return None


def check_probe(info: dict, w: int, h: int, target_s: float) -> list[str]:
    """Validate a probe dict. Returns a list of messages (empty means valid)."""
    messages: list[str] = []
    streams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    if not streams:
        return ["no video stream"]
    v = streams[0]
    if v.get("codec_name") != "h264":
        messages.append(f"codec is {v.get('codec_name')!r}, expected 'h264'")
    if (v.get("width"), v.get("height")) != (w, h):
        messages.append(f"size is {v.get('width')}x{v.get('height')}, expected {w}x{h}")
    for key in ("r_frame_rate", "avg_frame_rate"):
        rate = _rate(v.get(key))
        if rate != 30:
            messages.append(f"{key} is {v.get(key)!r}, expected 30/1")
    if v.get("pix_fmt") != "yuv420p":
        messages.append(f"pix_fmt is {v.get('pix_fmt')!r}, expected 'yuv420p'")
    dur = _duration_s(v, info.get("format", {}))
    if dur is None:
        messages.append("duration is unavailable")
    elif abs(dur - target_s) > FRAME_TOLERANCE_S + 1e-9:
        messages.append(f"duration is {dur:.4f}s, expected {target_s}s within 1/30 s")
    return messages


def validate_output(path, w: int, h: int, target_s: float) -> list[str]:
    """h264, WxH, 30/1, yuv420p, duration within one frame of ``target_s``."""
    p = Path(path)
    if not p.is_file():
        return [f"output file is missing: {p}"]
    try:
        info = probe(p)
    except EditingError as exc:
        return [str(exc)]
    return check_probe(info, w, h, target_s)


def decode_check(path, timeout: float = DEFAULT_TIMEOUT_S) -> list[str]:
    """Decode every frame; any decoder error is returned as a message."""
    try:
        res = run_ffmpeg(["-v", "error", "-xerror", "-i", path, "-f", "null", "-"], timeout=timeout)
    except EditingError as exc:
        return [str(exc)]
    text = _tail(res.stderr)
    return [text] if text else []


def luma_around(path, times, timeout: float = 120) -> list[float]:
    """Average luma (signalstats YAVG) of the frame at each time in seconds."""
    values: list[float] = []
    for t in times:
        if isinstance(t, bool) or not isinstance(t, (int, float)) or t < 0:
            raise EditingError(f"time must be a non-negative number, got {t!r}")
        res = run_ffmpeg(
            ["-v", "error", "-ss", f"{float(t):.4f}", "-i", path, "-frames:v", "1",
             "-vf", "signalstats,metadata=mode=print:key=lavfi.signalstats.YAVG:file=-",
             "-f", "null", "-"], timeout=timeout)
        m = re.search(r"lavfi\.signalstats\.YAVG=([0-9.]+)", res.stdout + res.stderr)
        if not m:
            raise EditingError(f"no frame at t={t} in {path}")
        values.append(float(m.group(1)))
    return values


def contact_sheet(path, times, out_png, tile_height: int = 180, fps: int = 30,
                  timeout: float = 120) -> Path:
    """Tile the frames nearest to ``times`` into a single PNG (create-only)."""
    out = Path(out_png)
    if out.exists():
        raise EditingError(f"output already exists: {out}")
    frames = sorted({round(float(t) * fps) for t in times})
    if not frames or frames[0] < 0:
        raise EditingError(f"need at least one non-negative time, got {list(times)!r}")
    select = "+".join(f"eq(n,{n})" for n in frames)
    vf = f"select='{select}',scale=-2:{int(tile_height)},tile={len(frames)}x1"
    out.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg(["-v", "error", "-n", "-i", path, "-vf", vf, "-frames:v", "1", "-fps_mode", "passthrough", out],
               timeout=timeout)
    if not out.is_file():
        raise EditingError(f"contact sheet was not written (frames {frames} may be past the end): {out}")
    return out
