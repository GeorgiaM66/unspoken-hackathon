"""Brightness samples, statistics, changes, fades and per-shot luma (CP-6A).

Pure functions on the per-frame mean luma series (0..255, 3 decimals). Each
value is read as its 3-decimal number, so sums, means and thresholds are exact.
"""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Sequence

from .timebase import FrameTimeline, interval_json, q
from .timeline import Shot

__all__ = [
    "BLACK_LEVEL",
    "brightness_changes",
    "brightness_samples",
    "fade_context_interval",
    "fade_in",
    "fade_interval",
    "fade_out",
    "overall",
    "shot_luma",
]

BLACK_LEVEL = 16
FADE_MIN_FRAMES = 3
FADE_MAX_FRAMES = 30
RAMP_TOLERANCE = 2


def _milli(series: Sequence[float]) -> list[int]:
    """Luma values as integer thousandths."""
    return [round(Fraction(v) * 1000) for v in series]


def brightness_samples(luma: Sequence[float], step: int = 5) -> list[dict]:
    """``{frame, luma}`` for every frame that is a multiple of ``step``; every frame when N < step."""
    n = len(luma)
    if n == 0:
        return []
    frames = range(n) if n < step else range(0, n, step)
    return [{"frame": i, "luma": q(Fraction(round(Fraction(luma[i]) * 1000), 1000), 3)} for i in frames]


def overall(luma: Sequence[float]) -> dict:
    """Mean, min, max and population standard deviation over all frames."""
    m = _milli(luma)
    if not m:
        raise ValueError("luma must not be empty")
    n = len(m)
    mean = Fraction(sum(m), n)
    variance = sum((Fraction(v) - mean) ** 2 for v in m) / n
    return {
        "mean": q(mean / 1000, 3),
        "min": q(Fraction(min(m), 1000), 3),
        "max": q(Fraction(max(m), 1000), 3),
        "stddev": q(Fraction(math.sqrt(variance)) / 1000, 3),
    }


def brightness_changes(luma: Sequence[float], threshold: float = 25.0) -> list[dict]:
    """``{frame, delta}`` for frames i >= 1 with ``abs(y[i] - y[i-1]) >= threshold`` (signed delta)."""
    m = _milli(luma)
    limit = round(Fraction(threshold) * 1000)
    return [
        {"frame": i, "delta": q(Fraction(m[i] - m[i - 1], 1000), 3)}
        for i in range(1, len(m))
        if abs(m[i] - m[i - 1]) >= limit
    ]


def _confidence(rise_milli: int) -> float:
    rise = Fraction(max(rise_milli, 0), 1000)
    return q(min(Fraction(1), Fraction(2, 5) + rise / 160), 3)


def _fade_node(start: int, end: int, confidence: float, timeline: FrameTimeline | None) -> dict:
    interval = (
        interval_json(timeline, start, end)
        if timeline is not None
        else {"start_frame": start, "end_frame": end}
    )
    return {"interval": interval, "confidence": confidence}


def fade_interval(node: dict | None) -> tuple[int, int] | None:
    """Half-open ``(start, end)`` of a fade node, as ``resolve.resolve(..., fades=[...])`` takes."""
    if node is None:
        return None
    iv = node["interval"]
    return iv["start_frame"], iv["end_frame"]


def fade_in(luma: Sequence[float], timeline: FrameTimeline | None = None) -> dict | None:
    """Fade-in candidate ``{interval, confidence}`` with interval ``[0, N)``, or ``None``.

    Frame 0 is below 16 and luma first reaches 16 at frame N in 3..30, with no
    step down above 2 levels inside ``[0, N)``. ``timeline`` only adds seconds.
    """
    m = _milli(luma)
    black = BLACK_LEVEL * 1000
    if not m or m[0] >= black:
        return None
    end = next((i for i, v in enumerate(m) if v >= black), None)
    if end is None or not FADE_MIN_FRAMES <= end <= FADE_MAX_FRAMES:
        return None
    tolerance = RAMP_TOLERANCE * 1000
    if any(m[k - 1] - m[k] > tolerance for k in range(1, end)):
        return None
    rise = m[min(end + 3, len(m) - 1)] - m[0]
    return _fade_node(0, end, _confidence(rise), timeline)


def fade_out(luma: Sequence[float], timeline: FrameTimeline | None = None) -> dict | None:
    """Fade-out candidate ``{interval, confidence}`` with interval ``[M, frame_count)``, or ``None``.

    The last frame is below 16, frame M - 1 is the last frame at 16 or more,
    ``frame_count - M`` is 3..30 and no step up above 2 levels lies in ``[M, frame_count)``.
    """
    m = _milli(luma)
    n = len(m)
    black = BLACK_LEVEL * 1000
    if not m or m[-1] >= black:
        return None
    last_bright = next((i for i in range(n - 1, -1, -1) if m[i] >= black), None)
    if last_bright is None:
        return None
    start = last_bright + 1
    if not FADE_MIN_FRAMES <= n - start <= FADE_MAX_FRAMES:
        return None
    tolerance = RAMP_TOLERANCE * 1000
    if any(m[k] - m[k - 1] > tolerance for k in range(start + 1, n)):
        return None
    rise = m[max(start - 4, 0)] - m[-1]
    return _fade_node(start, n, _confidence(rise), timeline)


def _extend_rising(m: Sequence[int], end: int) -> int:
    """End (exclusive) of the rising run that continues from frame ``end - 1``.

    Scans forward from frame ``end``. A frame extends the run when it is a new maximum;
    a step down of at most ``RAMP_TOLERANCE`` levels is tolerated as counter-movement.
    The scan stops at a step down above the tolerance, after two consecutive frames that
    are not a new maximum (plateau), or ``FADE_MAX_FRAMES`` frames beyond ``end``.
    """
    tolerance = RAMP_TOLERANCE * 1000
    peak = max(m[:end]) if end > 0 else m[0]
    last = end
    misses = 0
    for k in range(end, min(len(m), end + FADE_MAX_FRAMES)):
        if m[k - 1] - m[k] > tolerance:
            break
        if m[k] > peak:
            peak = m[k]
            last = k + 1
            misses = 0
        else:
            misses += 1
            if misses >= 2:
                break
    return last


def fade_context_interval(luma: Sequence[float], node: dict | None, kind: str) -> tuple[int, int] | None:
    """Half-open fade-context interval for ``resolve.resolve(..., fades=[...])``, or ``None``.

    ``kind`` is ``"in"`` or ``"out"`` and ``node`` the detected fade node of that kind.
    Fade-in: ``[start, end of the rising run continuing from the detected interval)``.
    Fade-out: ``[start of the falling run leading into the detected interval, end)``.
    The reported fade interval is not changed; only this suppression interval grows.
    """
    if kind not in ("in", "out"):
        raise ValueError("kind must be 'in' or 'out'")
    iv = fade_interval(node)
    if iv is None:
        return None
    m = _milli(luma)
    n = len(m)
    start, end = iv
    if kind == "in":
        return start, _extend_rising(m, end)
    rev = m[::-1]
    return n - _extend_rising(rev, n - start), end


def shot_luma(luma: Sequence[float], shots: Sequence[Shot]) -> list[dict]:
    """``{start_frame, mean_luma}``: mean luma over the frames of each shot."""
    m = _milli(luma)
    out = []
    for s in shots:
        a, b = s.start_frame, s.end_frame
        if not 0 <= a < b <= len(m):
            raise ValueError("shot lies outside the luma series")
        out.append({"start_frame": a, "mean_luma": q(Fraction(sum(m[a:b]), 1000 * (b - a)), 3)})
    return out
