"""Frame time base: the source frame grid is the only timebase (CP-6A)."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from math import floor
from typing import Protocol

Interval = tuple[int, int]  # half-open [start_frame, end_frame)


def q(x, ndigits: int) -> float:
    """Round to ndigits decimals, half to even, on the exact value."""
    return float(round(Fraction(x), ndigits))


class FrameTimeline(Protocol):
    kind: str
    frame_count: int

    def time_of(self, frame: int) -> Fraction: ...

    def frame_at(self, time: Fraction) -> int: ...


@dataclass(frozen=True)
class CfrTimeline:
    """Constant frame rate timeline; the only implementation in CP-6A."""

    fps_num: int
    fps_den: int
    frame_count: int
    kind: str = "cfr"

    def time_of(self, frame: int) -> Fraction:
        return Fraction(frame * self.fps_den, self.fps_num)

    def frame_at(self, time: Fraction) -> int:
        return round(Fraction(time) * self.fps_num / self.fps_den)


def frame_seconds(timeline: FrameTimeline, frame: int) -> float:
    return q(timeline.time_of(frame), 6)


def seconds_to_frame(timeline: FrameTimeline, seconds: Fraction) -> int:
    return timeline.frame_at(Fraction(seconds))


def plan_frames_from_source(n: int, timeline: CfrTimeline) -> int:
    """round_half_up(n * 30 * den / num), at least 1."""
    x = Fraction(n * 30 * timeline.fps_den, timeline.fps_num)
    return max(1, floor(x + Fraction(1, 2)))


def interval_json(timeline: FrameTimeline, start: int, end: int) -> dict:
    return {
        "start_frame": start,
        "end_frame": end,
        "start_seconds": frame_seconds(timeline, start),
        "end_seconds": frame_seconds(timeline, end),
    }
