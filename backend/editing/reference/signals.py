"""Per-frame signal functions of the reference analyzer (CP-6A).

Pure byte-level functions on ONE raw ``rgb24`` frame at a time (Decision 2).
Nothing here accumulates frames. ``extract`` runs the single FFmpeg pass (Decision 2)
and streams the raw pipe one frame at a time.
"""

from __future__ import annotations

import math
import subprocess
import tempfile
import threading
from array import array
from dataclasses import dataclass
from fractions import Fraction
from operator import sub
from pathlib import Path

from backend.editing import inventory

from .errors import ReferenceAnalysisError
from .timebase import q

DOWNSCALE_WIDTH = 160

# BT.601 integer weights 77/150/29 (sum 256), rounded by +128 before >> 8.
# Each table maps a channel byte to its weighted contribution. The three
# contributions sum to at most 77 + 149 + 29 = 255, so adding them as big
# integers byte-wise cannot carry between bytes.
_TR = bytes((77 * x + 128) >> 8 for x in range(256))
_TG = bytes((150 * x + 128) >> 8 for x in range(256))
_TB = bytes((29 * x + 128) >> 8 for x in range(256))

# Histogram layout 4x4x4: bin = (r>>6)<<4 | (g>>6)<<2 | (b>>6), maximum 63.
_HR = bytes((x >> 6) << 4 for x in range(256))
_HG = bytes((x >> 6) << 2 for x in range(256))
_HB = bytes(x >> 6 for x in range(256))

HIST_BINS = 64


@dataclass(frozen=True)
class FrameSignals:
    luma: list[float]  # mean gray 0..255, q(.,3), one per frame
    gray_diff: list[float]  # mean abs gray difference to previous frame, [0] == 0.0
    hist_diff: list[float] | None  # total variation 0..1, [0] == 0.0; None for grayscale
    hist: list[array] | None  # per-frame 64-bin counts (array('H')); None for grayscale
    width: int  # scaled size
    height: int
    filter_graph: str = ""


def scaled_height(width: int, height: int) -> int:
    """Even height that keeps the aspect ratio of a 160-px wide frame (minimum 2)."""
    if width <= 0 or height <= 0:
        raise ValueError("width and height must be positive")
    return max(2, 2 * round(Fraction(DOWNSCALE_WIDTH * height, 2 * width)))


def _planes(frame: bytes) -> tuple[bytes, bytes, bytes]:
    if len(frame) % 3:
        raise ValueError("rgb24 frame length must be a multiple of 3")
    return frame[0::3], frame[1::3], frame[2::3]


def _add_bytes(n: int, *parts: bytes) -> bytes:
    total = 0
    for part in parts:
        total += int.from_bytes(part, "little")
    return total.to_bytes(n, "little")


def gray_plane(frame: bytes) -> bytes:
    """BT.601 integer gray plane of one rgb24 frame, one byte per pixel."""
    r, g, b = _planes(frame)
    return _add_bytes(len(r), r.translate(_TR), g.translate(_TG), b.translate(_TB))


def histogram64(frame: bytes) -> array:
    """64-bin colour histogram (r>>6, g>>6, b>>6) of one rgb24 frame, array('H')."""
    r, g, b = _planes(frame)
    bins = _add_bytes(len(r), r.translate(_HR), g.translate(_HG), b.translate(_HB))
    return array("H", [bins.count(k) for k in range(HIST_BINS)])


def gray_diff(a: bytes, b: bytes) -> Fraction:
    """Exact mean absolute difference of two gray planes of equal size."""
    if len(a) != len(b):
        raise ValueError("gray planes differ in size")
    if not a:
        raise ValueError("gray planes are empty")
    return Fraction(sum(map(abs, map(sub, a, b))), len(a))


def hist_distance(a: array, b: array, n_pixels: int) -> Fraction:
    """Total variation distance sum|a-b| / (2 n) of two integer histograms."""
    if n_pixels <= 0:
        raise ValueError("n_pixels must be positive")
    if len(a) != len(b):
        raise ValueError("histograms differ in size")
    return Fraction(sum(map(abs, map(sub, a, b))), 2 * n_pixels)


# ---------------------------------------------------------------- the FFmpeg pass

FILTER_TEMPLATE = "scale=160:{h}:flags=area+accurate_rnd+bitexact,format=rgb24"
_TAIL = "-fps_mode passthrough -f rawvideo -pix_fmt rgb24 pipe:1"


def is_grayscale(pixel_format: str) -> bool:
    name = (pixel_format or "").lower()
    return name.startswith("gray") or name.startswith("ya")


def displayed_size(info) -> tuple[int, int]:
    """Displayed (rotated) size; FFmpeg applies the rotation while decoding."""
    if info.rotation in (90, 270):
        return info.height, info.width
    return info.width, info.height


def _corrupt(message: str, stderr: str, path: Path, extra: dict | None = None):
    from .probe import scrub

    errors, warnings = inventory.classify_decode_stderr(scrub(stderr, path))
    details = {
        "decoder_errors": [e[-500:] for e in errors[-10:]],
        "warnings": [w[-500:] for w in warnings[-10:]],
    }
    details.update(extra or {})
    return ReferenceAnalysisError("input_corrupt", message, details)


def extract(path, info, tools, expected_frames: int | None = None, timeout: float = 600,
            *, max_frames: int | None = None) -> FrameSignals:
    """One streaming FFmpeg pass: per-frame luma, gray_diff and (colour) histogram series.

    Keeps only the previous frame's gray plane and histogram plus the compact series.
    """
    path = Path(path)
    dw, dh = displayed_size(info)
    h = scaled_height(dw, dh)
    w = DOWNSCALE_WIDTH
    frame_bytes = w * h * 3
    n_pixels = w * h
    graph = FILTER_TEMPLATE.format(h=h)
    colour = not is_grayscale(info.pixel_format)
    cmd = [
        tools.ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-i", str(path),
        "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", graph,
        "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
    ]
    if max_frames is not None:
        cmd[5:5] = ["-xerror", "-protocol_whitelist", "file,pipe", "-threads", "2",
                    "-filter_threads", "2", "-f", "mov"]
        cmd[-1:-1] = ["-frames:v", str(max_frames + 1)]
    luma: list[float] = []
    gdiff: list[float] = []
    hdiff: list[float] = []
    hists: list[array] = []
    partial = 0
    timed_out = False
    with tempfile.TemporaryFile() as err_file:
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err_file
            )
        except OSError:
            raise ReferenceAnalysisError(
                "tool_missing", "ffmpeg could not be started", {"tool": "ffmpeg"}
            ) from None

        def _expire():
            nonlocal timed_out
            timed_out = True
            proc.kill()

        timer = threading.Timer(timeout, _expire)
        timer.start()
        try:
            prev_gray = None
            prev_hist = None
            read = proc.stdout.read
            while True:
                data = read(frame_bytes)
                if not data:
                    break
                if len(data) != frame_bytes:
                    partial = len(data)
                    break
                gray = gray_plane(data)
                luma.append(q(Fraction(sum(gray), n_pixels), 3))
                if prev_gray is None:
                    gdiff.append(0.0)
                else:
                    gdiff.append(q(gray_diff(gray, prev_gray), 3))
                prev_gray = gray
                if colour:
                    hist = histogram64(data)
                    hists.append(hist)
                    hdiff.append(
                        0.0 if prev_hist is None else q(hist_distance(hist, prev_hist, n_pixels), 3)
                    )
                    prev_hist = hist
                del data
        finally:
            if partial:
                proc.kill()
            timer.cancel()
            proc.stdout.close()
            code = proc.wait()
        err_file.seek(0)
        stderr = err_file.read().decode("utf-8", errors="replace")

    if timed_out:
        raise ReferenceAnalysisError(
            "input_corrupt", "frame pass timed out", {"timeout_seconds": timeout}
        )
    if code != 0:
        raise _corrupt("frame pass failed", stderr, path, {"exit_status": code})
    if partial:
        raise _corrupt(
            "trailing partial frame", stderr, path,
            {"partial_frame_bytes": partial, "frame_bytes": frame_bytes},
        )
    if max_frames is not None and len(luma) > max_frames:
        raise ReferenceAnalysisError("input_too_long", "decoded frame budget exceeded")
    series = (luma, gdiff, hdiff)
    if not all(math.isfinite(v) for s in series for v in s):
        raise _corrupt("non-finite signal value", stderr, path)
    if not luma:
        raise _corrupt("no decodable video frame", stderr, path)
    if expected_frames is not None and len(luma) != expected_frames:
        raise ReferenceAnalysisError(
            "signal_mismatch",
            f"frame pass produced {len(luma)} frames, expected {expected_frames}",
            {"signal_frames": len(luma), "expected_frames": expected_frames},
        )
    return FrameSignals(
        luma=luma,
        gray_diff=gdiff,
        hist_diff=hdiff if colour else None,
        hist=hists if colour else None,
        width=w,
        height=h,
        filter_graph=f"{graph} {_TAIL}",
    )
