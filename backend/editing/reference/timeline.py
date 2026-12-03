"""Shots, timing segments, pace statistics and the shot duration histogram (CP-6A).

Pure functions. Positions are integer frame indices; segment boundaries use
integer arithmetic only (Requirement 6.4).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Sequence

from .timebase import CfrTimeline, Interval, q

__all__ = [
    "HISTOGRAM_EDGES",
    "SEGMENT_NAMES",
    "Shot",
    "build_shots",
    "histogram",
    "pace",
    "timing_segments",
]

HISTOGRAM_EDGES = (1, 4, 8, 15, 30, 60, 120, 240)
SEGMENT_NAMES = ("opening", "middle", "closing")
_BOUNDARY_KINDS = ("hard_cut", "gradual_transition")


@dataclass(frozen=True)
class Shot:
    start_frame: int
    end_frame: int
    closing_boundary: str  # hard_cut | gradual_transition | video_end

    @property
    def duration_frames(self) -> int:
        return self.end_frame - self.start_frame


def _is_int(v) -> bool:
    return type(v) is int


def build_shots(cuts: Sequence[tuple[int, str]], frame_count: int) -> list[Shot]:
    """N accepted cuts give N + 1 shots covering [0, frame_count) without gap or overlap.

    ``cuts`` is a strictly ascending sequence of ``(frame, kind)`` with frame in
    [1, frame_count - 1]. A shot closes with the kind of the cut that ends it.
    """
    if not _is_int(frame_count) or frame_count < 1:
        raise ValueError("frame_count must be an integer of at least 1")
    prev = 0
    for frame, kind in cuts:
        if not _is_int(frame) or not prev < frame <= frame_count - 1:
            raise ValueError("cut frames must be strictly ascending integers in [1, frame_count - 1]")
        if kind not in _BOUNDARY_KINDS:
            raise ValueError("cut kind must be hard_cut or gradual_transition")
        prev = frame
    shots: list[Shot] = []
    start = 0
    for frame, kind in cuts:
        shots.append(Shot(start, frame, kind))
        start = frame
    shots.append(Shot(start, frame_count, "video_end"))
    return shots


def timing_segments(
    shot_starts: Sequence[int], frame_count: int
) -> tuple[list[tuple[str, Interval]], str | None]:
    """Opening, middle and closing segments with their reason (Requirement 6.4 to 6.7).

    ``shot_starts`` are the starts of shots in [1, frame_count - 1]; frame 0 is
    ignored. The reason is ``single_shot``, ``no_distinct_boundaries``,
    ``too_short`` or ``None``. Segments that would be empty are omitted.
    """
    n = frame_count
    if not _is_int(n) or n < 1:
        raise ValueError("frame_count must be an integer of at least 1")
    starts = sorted({s for s in shot_starts if s != 0})
    for s in starts:
        if not _is_int(s) or not 1 <= s <= n - 1:
            raise ValueError("shot starts must be integers in [1, frame_count - 1]")
    if n == 1:
        return [("opening", (0, 1))], "too_short"
    if n == 2:
        return [("opening", (0, 1)), ("closing", (1, 2))], "too_short"
    lo = (n + 4) // 5  # ceil(0.20 n)
    hi = (4 * n) // 5  # floor(0.80 n)
    opening_end = next((s for s in starts if s >= lo), None)
    closing_start = next((s for s in reversed(starts) if s <= hi), None)
    reason = None
    if opening_end is None or closing_start is None or opening_end >= closing_start:
        opening_end, closing_start = lo, hi
        reason = "single_shot" if not starts else "no_distinct_boundaries"
    return [
        ("opening", (0, opening_end)),
        ("middle", (opening_end, closing_start)),
        ("closing", (closing_start, n)),
    ], reason


def pace(
    durations: Sequence[int],
    cut_count: int,
    interval_frames: int,
    timeline: CfrTimeline,
    min_candidate_confidence: float | None,
) -> dict:
    """Pace statistics of one interval (whole video or segment); carries no confidence.

    ``durations`` are the full ``duration_frames`` of the shots that start in the
    interval. An empty list gives ``null`` statistics.
    """
    if not _is_int(interval_frames) or interval_frames < 1:
        raise ValueError("interval_frames must be an integer of at least 1")
    if not _is_int(cut_count) or cut_count < 0:
        raise ValueError("cut_count must be an integer of at least 0")
    count = len(durations)
    if count:
        ds = sorted(durations)
        for d in ds:
            if not _is_int(d) or d < 1:
                raise ValueError("durations must be integers of at least 1")
        mean = Fraction(sum(ds), count)
        mid = count // 2
        median = Fraction(ds[mid]) if count % 2 else Fraction(ds[mid - 1] + ds[mid], 2)
        variance = sum((Fraction(d) - mean) ** 2 for d in ds) / count
        stats = {
            "mean_frames": q(mean, 4),
            "median_frames": q(median, 4),
            "min_frames": ds[0],
            "max_frames": ds[-1],
            "stddev_frames": q(math.sqrt(variance), 4),
        }
    else:
        stats = {
            "mean_frames": None, "median_frames": None, "min_frames": None,
            "max_frames": None, "stddev_frames": None,
        }
    return {
        "cut_count": cut_count,
        "shot_count": count,
        "cuts_per_second": q(
            Fraction(cut_count * timeline.fps_num, interval_frames * timeline.fps_den), 4
        ),
        **stats,
        "evidence": {
            "cut_count": cut_count,
            "min_candidate_confidence": min_candidate_confidence,
            "interval_frames": interval_frames,
        },
    }


def histogram(durations: Sequence[int]) -> list[dict]:
    """Counts per bin ``[from, to)`` with the fixed edges; the last bin is open (``to`` null)."""
    edges = HISTOGRAM_EDGES
    counts = [0] * len(edges)
    for d in durations:
        if not _is_int(d) or d < 1:
            raise ValueError("durations must be integers of at least 1")
        idx = max(i for i, e in enumerate(edges) if d >= e)
        counts[idx] += 1
    return [
        {"from": lo, "to": edges[i + 1] if i + 1 < len(edges) else None, "count": counts[i]}
        for i, lo in enumerate(edges)
    ]
