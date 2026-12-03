"""Baselines, Normalized_Strength, hard cut, gradual and flash detection (CP-6A).

Pure functions of the rounded per-frame series. Every function accepts series
of length 0 or more. Nothing here reads a file.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction
from functools import lru_cache
from math import floor
from typing import Sequence

from .params import ParameterSet
from .signals import FrameSignals, hist_distance
from .timebase import Interval, q

DETECTION_SIGNALS = ("gray_diff", "hist_diff")


@dataclass(frozen=True)
class Baseline:
    median: float
    mad: float  # raw, unscaled, rounded to 3 decimals
    mad_floor: float
    mad_floor_applied: bool  # True when mad < mad_floor (the floor is used)


@dataclass(frozen=True)
class SignalEntry:
    value: float | None
    relative: float | None
    strength: float | None
    passed: bool | None


NULL_ENTRY = SignalEntry(None, None, None, None)


@dataclass(frozen=True)
class Candidate:
    frame: int
    kind: str  # "hard_cut" | "gradual_transition"
    strength: float
    confidence: float
    signals: dict[str, SignalEntry]
    interval: Interval | None
    signals_available: tuple[str, ...]
    coverage: float
    prominence: "Prominence | None" = None  # local-prominence evidence (CP-6A.1), gray-only hard cuts


@dataclass(frozen=True)
class Prominence:
    """Local-prominence evidence of one eligible (gray-only) hard cut (CP-6A.1).

    ``value`` is gray_diff(i) / max(local_baseline, epsilon) and ``local_baseline`` the
    median gray_diff of the active neighbours; both are ``None`` without an active
    neighbour. ``applied`` is True when the support guard is met; ``rejected`` is True
    exactly when the gate applied and the exact ratio is below ``ratio_threshold``.
    """

    applied: bool
    rejected: bool
    value: float | None
    local_baseline: float | None
    active_count: int
    support_count: int
    window_frames: int
    ratio_threshold: float


@dataclass(frozen=True)
class Flash:
    interval: Interval
    strength: float
    confidence: float
    signals: dict[str, SignalEntry]
    signals_available: tuple[str, ...]
    coverage: float


@dataclass(frozen=True)
class WindowScore:
    """A gradual window [a, b) that is sustained, before non-overlap selection."""

    a: int
    b: int
    strength: float
    luma_total: SignalEntry
    hist_total: SignalEntry
    nonsupport: int = 0  # steps that do not support the direction (ranking only)

    @property
    def length(self) -> int:
        return self.b - self.a


@dataclass(frozen=True)
class RawDetection:
    hard: list[Candidate]
    gradual: list[Candidate]
    flashes: list[Flash]
    baselines: dict[str, Baseline]
    strengths: list[float]  # S(i), S[0] == 0.0
    pass_flags: dict[str, list[bool]]


# ---------------------------------------------------------------- baseline


def _median(sorted_values: list[Fraction]) -> Fraction:
    n = len(sorted_values)
    mid = n // 2
    if n % 2:
        return sorted_values[mid]
    return (sorted_values[mid - 1] + sorted_values[mid]) / 2


def baseline(series: Sequence[float], mad_floor: float) -> Baseline:
    """Median and unscaled MAD of ``series`` (the caller passes frames 1..N-1).

    Both are exact (Fraction) and rounded to 3 decimals once. An empty series
    gives median 0.0, MAD 0.0 and ``mad_floor_applied`` False (no data).
    """
    if not series:
        return Baseline(0.0, 0.0, float(mad_floor), False)
    xs = sorted(Fraction(v) for v in series)
    med = _median(xs)
    mad = _median(sorted(abs(x - med) for x in xs))
    m = q(med, 3)
    a = q(mad, 3)
    return Baseline(m, a, float(mad_floor), a < mad_floor)


def relative(v: float, b: Baseline) -> float:
    """Relative_Strength z = (v - median) / max(MAD, mad_floor)."""
    return (v - b.median) / max(b.mad, b.mad_floor)


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if x < lo else hi if x > hi else x


def normalized_strength(v: float, z: float, floor: float, k: float) -> float:
    """clamp(min(v / (2 floor), z / (2 k)), 0, 1)."""
    return _clamp(min(v / (2 * floor), z / (2 * k)))


def confidence(strength: float, full: bool, near_threshold_margin: float) -> float:
    """Bounded, non-decreasing in strength, capped at 0.5 near the threshold."""
    s = _clamp(strength)
    c = min(1.0, 0.3 + 0.7 * s) if full else 0.7 * s
    c = q(c, 3)
    if s <= 0.5 + near_threshold_margin:
        c = min(c, 0.5)
    return c


# ---------------------------------------------------------------- gradual


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


@lru_cache(maxsize=64)
def _fraction_of(value: float) -> Fraction:
    return Fraction(value)


def _fraction_ok(count: int, length: int, fraction: float) -> bool:
    return Fraction(count, length) >= _fraction_of(fraction)


class _Steps:
    """Per-series values computed once: the exact Fractions of the levels, the exact
    step differences and prefix counts of rising and falling steps. A float step is
    rising exactly when its exact (Fraction) difference is positive."""

    __slots__ = ("fy", "diff", "ups", "downs")

    def __init__(self, y: Sequence[float]):
        self.fy = [Fraction(v) for v in y]
        self.diff = [Fraction(0)] + [self.fy[k] - self.fy[k - 1] for k in range(1, len(y))]
        self.ups = [0] * len(y)
        self.downs = [0] * len(y)
        u = d = 0
        for k in range(1, len(y)):
            if y[k] > y[k - 1]:
                u += 1
            elif y[k] < y[k - 1]:
                d += 1
            self.ups[k] = u
            self.downs[k] = d


def _evaluate(
    a: int,
    b: int,
    y: Sequence[float],
    row: Sequence[float] | None,
    bl_g: Baseline,
    bl_h: Baseline | None,
    params: ParameterSet,
    steps: _Steps | None = None,
) -> WindowScore | None:
    """Score window [a, b). ``row[j]`` is HistDist(a-1, a-1+j) (rounded), or None."""
    length = b - a
    if steps is None:
        steps = _Steps(y)
    # luma signal, judged against the gray_diff Baseline
    delta = steps.fy[b - 1] - steps.fy[a - 1]
    lt = q(abs(delta), 3)
    z_l = relative(lt / length, bl_g)
    n_l = normalized_strength(lt, z_l, params.gradual_luma_floor, params.gradual_k)
    pass_l = lt >= params.gradual_luma_floor and z_l >= params.gradual_k
    direction = _sign(delta)
    sustained_l = False
    if pass_l:
        if direction > 0:
            steps_l = steps.ups[b - 1] - steps.ups[a - 1]
        elif direction < 0:
            steps_l = steps.downs[b - 1] - steps.downs[a - 1]
        else:
            steps_l = 0
        sustained_l = _fraction_ok(steps_l, length, params.gradual_sustained_fraction)
    luma_entry = SignalEntry(lt, z_l, n_l, sustained_l)

    hist_entry = NULL_ENTRY
    sustained_h = False
    n_h = 0.0
    if row is not None and bl_h is not None:
        ht = row[length]
        z_h = relative(ht / length, bl_h)
        n_h = normalized_strength(ht, z_h, params.gradual_hist_floor, params.gradual_k)
        pass_h = ht >= params.gradual_hist_floor and z_h >= params.gradual_k
        sustained_h = False
        if pass_h:
            steps_h = sum(1 for j in range(1, length + 1) if row[j] >= row[j - 1])
            sustained_h = _fraction_ok(steps_h, length, params.gradual_sustained_fraction)
        hist_entry = SignalEntry(ht, z_h, n_h, sustained_h)

    if not (sustained_l or sustained_h):
        return None
    strength = max(
        (n for n, ok in ((n_l, sustained_l), (n_h, sustained_h)) if ok), default=0.0
    )
    support = supporting_steps(a, b, y, row, sustained_l, sustained_h, steps)
    return WindowScore(a, b, strength, luma_entry, hist_entry, support.count(False))


def _hist_row(sig: FrameSignals, a: int, last: int) -> list[float]:
    n_pixels = sig.width * sig.height
    base = sig.hist[a - 1]
    return [q(hist_distance(base, sig.hist[k], n_pixels), 3) for k in range(a - 1, last + 1)]


def evaluate_window(
    a: int,
    b: int,
    sig: FrameSignals,
    bl_g: Baseline,
    bl_h: Baseline | None,
    params: ParameterSet,
) -> WindowScore | None:
    """Score one window [a, b) (1 <= a, b <= N, length within the parameter range)."""
    n = len(sig.luma)
    if a < 1 or b > n or not (
        params.gradual_min_frames <= b - a <= params.gradual_max_frames
    ):
        return None
    row = _hist_row(sig, a, b - 1) if sig.hist is not None else None
    return _evaluate(a, b, sig.luma, row, bl_g, bl_h, params, None)


def score_windows(
    sig: FrameSignals, bl_g: Baseline, bl_h: Baseline | None, params: ParameterSet
) -> list[WindowScore]:
    """Every sustained window, in ascending (a, length) order. HistDist(a-1, k) is
    computed once per a for all k (at most gradual_max_frames of them)."""
    n = len(sig.luma)
    found: list[WindowScore] = []
    steps = _Steps(sig.luma)
    for a in range(1, n):
        last = min(n - 1, a + params.gradual_max_frames - 1)
        if last - a + 1 < params.gradual_min_frames:
            break
        row = _hist_row(sig, a, last) if sig.hist is not None else None
        for length in range(params.gradual_min_frames, last - a + 2):
            w = _evaluate(a, a + length, sig.luma, row, bl_g, bl_h, params, steps)
            if w is not None:
                found.append(w)
    return found


def select_windows(windows: Sequence[WindowScore]) -> list[WindowScore]:
    """Greedy non-overlapping selection. Windows whose every step supports the
    direction rank before windows with a non-supporting step; then by descending
    length, descending strength and ascending start. Half-open windows that only
    touch do not overlap. The result is ordered by start."""
    chosen: list[WindowScore] = []
    for w in sorted(windows, key=lambda w: (w.nonsupport > 0, -w.length, -w.strength, w.a)):
        if all(w.b <= c.a or c.b <= w.a for c in chosen):
            chosen.append(w)
    chosen.sort(key=lambda w: w.a)
    return chosen


RAMP_TOLERANCE = 2.0  # luma levels; a step must exceed it to support a transition


def supporting_steps(
    a: int,
    b: int,
    y: Sequence[float],
    row: Sequence[float] | None,
    luma_sustained: bool,
    hist_sustained: bool,
    steps: _Steps | None = None,
) -> list[bool]:
    """For each step k in [a, b): does it support the transition direction?

    Luma (when the luma signal is sustained): the step sign equals the net sign and
    the magnitude exceeds the ramp tolerance, min(RAMP_TOLERANCE, half the mean step)
    so that a weak but long ramp is not discarded wholesale. Histogram (when the
    histogram signal is sustained): HistDist(a-1, k) > HistDist(a-1, k-1), with
    ``row[j] = HistDist(a-1, a-1+j)``. A step supports when it does under any
    sustained signal.
    """
    length = b - a
    support = [False] * length
    if luma_sustained:
        if steps is None:
            steps = _Steps(y)
        delta = steps.fy[b - 1] - steps.fy[a - 1]
        direction = _sign(delta)
        tol = min(_fraction_of(RAMP_TOLERANCE), abs(delta) / length / 2)
        if direction != 0:
            for i, k in enumerate(range(a, b)):
                d = steps.diff[k]
                if _sign(d) == direction and abs(d) > tol:
                    support[i] = True
    if hist_sustained and row is not None:
        for i in range(length):
            if row[i + 1] > row[i]:
                support[i] = True
    return support


def trim_window(
    w: WindowScore,
    sig: FrameSignals,
    bl_g: Baseline,
    bl_h: Baseline | None,
    params: ParameterSet,
) -> WindowScore | None:
    """Remove leading and trailing non-supporting steps, then re-score [a', b').

    Returns None when the trimmed window is shorter than ``gradual_min_frames`` or no
    longer passes the sustained test (the window is dropped, never weakened).
    """
    row = _hist_row(sig, w.a, w.b - 1) if sig.hist is not None else None
    support = supporting_steps(
        w.a, w.b, sig.luma, row, bool(w.luma_total.passed), bool(w.hist_total.passed)
    )
    lo, hi = 0, len(support)
    while lo < hi and not support[lo]:
        lo += 1
    while hi > lo and not support[hi - 1]:
        hi -= 1
    a, b = w.a + lo, w.a + hi
    if (a, b) == (w.a, w.b):
        return w
    if b - a < params.gradual_min_frames:
        return None
    return evaluate_window(a, b, sig, bl_g, bl_h, params)


def trim_windows(
    windows: Sequence[WindowScore],
    sig: FrameSignals,
    bl_g: Baseline,
    bl_h: Baseline | None,
    params: ParameterSet,
) -> list[WindowScore]:
    """Trim every selected window and keep the non-overlapping, ordered result."""
    out: list[WindowScore] = []
    for w in windows:
        t = trim_window(w, sig, bl_g, bl_h, params)
        if t is not None and all(t.b <= c.a or c.b <= t.a for c in out):
            out.append(t)
    out.sort(key=lambda t: t.a)
    return out


# ---------------------------------------------------------------- detect


def prominence_window_frames(fps_num: int, fps_den: int, seconds: float) -> int:
    """Half-width in frames of the local-prominence window: round_half_up(seconds * fps),
    at least 1. ``seconds`` is read as its decimal text, the frame rate as an exact ratio."""
    if not (type(fps_num) is int and type(fps_den) is int and fps_num > 0 and fps_den > 0):
        raise ValueError("fps_num and fps_den must be positive integers")
    x = Fraction(str(seconds)) * Fraction(fps_num, fps_den)
    return max(1, floor(x + Fraction(1, 2)))


def prominence_eligible(c: Candidate) -> bool:
    """A hard cut whose gray_diff passed and whose available hist_diff did not.

    Grayscale input (no colour signal) is never eligible."""
    if c.kind != "hard_cut":
        return False
    gray = c.signals.get("gray_diff")
    hist = c.signals.get("hist_diff")
    return bool(gray is not None and gray.passed is True) and hist is not None and hist.passed is False


def apply_prominence(
    gray_diff: Sequence[float], hard: Sequence[Candidate], params: ParameterSet, window: int
) -> list[Candidate]:
    """Attach local-prominence evidence to every eligible hard cut (pure, CP-6A.1).

    Neighbours of frame i are the frames j != i in [max(1, i - window),
    min(n - 1, i + window)]; a neighbour is active when gray_diff(j) >= epsilon and
    supporting when it is active and not a frame of the input ``hard`` snapshot. The
    local baseline is the exact median of the active gray_diff values (mean of the two
    middle values for an even count). The gate applies when the support count reaches
    ``prominence_min_support``; it rejects when gray_diff(i) < ratio * max(baseline,
    epsilon) in exact arithmetic (equality keeps the cut). Decisions read only the
    immutable series and the snapshot, so they do not depend on each other or on the
    input order. The output keeps the input order; ineligible candidates are unchanged.
    """
    if type(window) is not int or window < 1:
        raise ValueError("window must be a positive integer")
    n = len(gray_diff)
    snapshot = frozenset(c.frame for c in hard)
    eps = Fraction(params.prominence_active_epsilon)
    ratio = Fraction(params.prominence_ratio)
    out: list[Candidate] = []
    for c in hard:
        if not prominence_eligible(c):
            out.append(c)
            continue
        i = c.frame
        lo, hi = max(1, i - window), min(n - 1, i + window)
        active = [j for j in range(lo, hi + 1) if j != i and Fraction(gray_diff[j]) >= eps]
        support = sum(1 for j in active if j not in snapshot)
        value = base = None
        below = False
        if active:
            vals = sorted(Fraction(gray_diff[j]) for j in active)
            m = len(vals)
            med = vals[m // 2] if m % 2 else (vals[m // 2 - 1] + vals[m // 2]) / 2
            exact = Fraction(gray_diff[i]) / max(med, eps)
            below = exact < ratio
            value, base = float(exact), float(med)
        applied = bool(active) and support >= params.prominence_min_support
        out.append(replace(c, prominence=Prominence(
            applied, applied and below, value, base, len(active), support, window,
            params.prominence_ratio,
        )))
    return out


def detect(sig: FrameSignals, params: ParameterSet) -> RawDetection:
    n = len(sig.luma)
    if len(sig.gray_diff) != n:
        raise ValueError("gray_diff length differs from luma length")
    colour = sig.hist_diff is not None
    if colour:
        if len(sig.hist_diff) != n:
            raise ValueError("hist_diff length differs from luma length")
        if sig.hist is None or len(sig.hist) != n:
            raise ValueError("hist is required with hist_diff")
    y, g, h = sig.luma, sig.gray_diff, sig.hist_diff
    available = DETECTION_SIGNALS if colour else ("gray_diff",)
    coverage = len(available) / 2

    bl_g = baseline(g[1:], params.gray_diff_mad_floor)
    bl_h = baseline(h[1:], params.hist_diff_mad_floor) if colour else None
    baselines = {"gray_diff": bl_g}
    if bl_h is not None:
        baselines["hist_diff"] = bl_h

    z_g = [0.0] * n
    n_g = [0.0] * n
    p_g = [False] * n
    z_h = [0.0] * n
    n_h = [0.0] * n
    p_h = [False] * n
    strengths = [0.0] * n
    for i in range(1, n):
        z_g[i] = relative(g[i], bl_g)
        n_g[i] = normalized_strength(g[i], z_g[i], params.gray_diff_floor, params.gray_diff_k)
        p_g[i] = g[i] >= params.gray_diff_floor and z_g[i] >= params.gray_diff_k
        strengths[i] = n_g[i]
        if colour:
            z_h[i] = relative(h[i], bl_h)
            n_h[i] = normalized_strength(
                h[i], z_h[i], params.hist_diff_floor, params.hist_diff_k
            )
            p_h[i] = h[i] >= params.hist_diff_floor and z_h[i] >= params.hist_diff_k
            strengths[i] = max(strengths[i], n_h[i])
    pass_flags = {"gray_diff": p_g}
    if colour:
        pass_flags["hist_diff"] = p_h

    def frame_signals(i: int) -> dict[str, SignalEntry]:
        luma_delta = q(abs(Fraction(y[i]) - Fraction(y[i - 1])), 3)
        luma_strength = _clamp(luma_delta / (2 * params.luma_delta_floor))
        return {
            "gray_diff": SignalEntry(g[i], z_g[i], n_g[i], p_g[i]),
            "hist_diff": SignalEntry(h[i], z_h[i], n_h[i], p_h[i]) if colour else NULL_ENTRY,
            "luma_delta": SignalEntry(
                luma_delta, None, luma_strength, luma_delta >= params.luma_delta_floor
            ),
        }

    # hard cuts
    hard: list[Candidate] = []
    w = params.local_maximum_window
    for i in range(1, n):
        if not (p_g[i] or p_h[i]):
            continue
        lo, hi = max(1, i - w), min(n - 1, i + w)
        s = strengths[i]
        if any(strengths[j] > s for j in range(lo, hi + 1)):
            continue
        if any(strengths[j] == s for j in range(lo, i)):
            continue  # lowest index wins ties
        full = p_g[i] and (p_h[i] if colour else True)
        hard.append(
            Candidate(
                i, "hard_cut", s, confidence(s, full, params.near_threshold_margin),
                frame_signals(i), None, available, coverage,
            )
        )

    # gradual windows
    gradual: list[Candidate] = []
    if n >= 2:
        windows = trim_windows(
            select_windows(score_windows(sig, bl_g, bl_h, params)), sig, bl_g, bl_h, params
        )
        for win in windows:
            signals = frame_signals(win.a)
            signals["luma_total"] = win.luma_total
            signals["hist_total"] = win.hist_total
            full = bool(win.luma_total.passed) and (
                bool(win.hist_total.passed) if colour else True
            )
            gradual.append(
                Candidate(
                    win.a, "gradual_transition", win.strength,
                    confidence(win.strength, full, params.near_threshold_margin),
                    signals, (win.a, win.b), available, coverage,
                )
            )

    # A hard cut is an isolated event. A step inside a gradual window whose two
    # neighbouring steps inside the window pass the gray_diff floor too is one step of a
    # sustained ramp, not a cut: three or more consecutive cut-level steps are a fade.
    floor = params.gray_diff_floor
    if gradual:
        def in_ramp(i: int) -> bool:
            for c in gradual:
                a, b = c.interval
                if b - a >= 3 and a <= i < b:
                    near = [g[j] for j in (i - 1, i + 1) if a <= j < b]
                    if all(v >= floor for v in near):
                        return True
            return False

        hard = [c for c in hard if not in_ramp(c.frame)]

    # flashes
    flashes: list[Flash] = []
    n_pixels = sig.width * sig.height
    rise = params.flash_min_rise
    for s in range(1, n):
        if y[s] - y[s - 1] < rise:
            continue
        for length in range(1, params.flash_max_frames + 1):
            e = s + length
            if e > n - 1:
                break
            if y[e - 1] - y[s - 1] < rise:
                break  # every luma in [s, e) must stay above; longer L cannot recover
            if abs(y[e] - y[s - 1]) > params.flash_return_tolerance:
                continue
            if colour:
                back = q(hist_distance(sig.hist[s - 1], sig.hist[e], n_pixels), 3)
                if back > params.flash_hist_return:
                    continue
            peak = min(y[m] for m in range(s, e)) - y[s - 1]
            strength = _clamp(peak / (2 * rise))
            flashes.append(
                Flash(
                    (s, e), strength, q(0.5 + 0.5 * strength, 3),
                    frame_signals(s), available, coverage,
                )
            )
            break

    return RawDetection(hard, gradual, flashes, baselines, strengths, pass_flags)
