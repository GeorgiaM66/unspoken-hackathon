"""Ordered conflict resolution on Normalized_Strength (Decision 5, CP-6A).

Pure function of the raw detections. Only ``strength`` (Normalized_Strength in
[0, 1]), ``frame`` and ``kind`` of a candidate are compared; raw scores of
different signals never are.

Fade intervals are plain half-open ``(start, end)`` tuples (``timebase.Interval``),
the Fade_Candidate Interval of Requirement 9. ``visual.py`` (written later)
produces them; this module needs nothing else from it.

Rules, in fixed order (each only removes candidates):
  1. flash          hard cut in [s, e] (return frame e included), window overlapping [s, e]
  2. fade_context   hard cut inside a fade whose gray_diff did not pass; window inside a fade
                    (hard cuts use `hard_fades` when given, the extended ramp of task 12.1)
  3. local_prominence  hard cut whose attached `prominence` evidence is `rejected`
                    (CP-6A.1; computed beforehand by `cuts.apply_prominence`)
  4. overlap        hard cut in [a, b) of a window; higher strength wins, tie: hard cut
  5. min_shot_length  closest pair closer than minimum_shot_frames; higher strength,
                    tie: hard cut over gradual, then lower frame
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Sequence

from .cuts import Candidate, Flash, Prominence, SignalEntry
from .params import ParameterSet
from .timebase import Interval

HARD = "hard_cut"
GRADUAL = "gradual_transition"


@dataclass(frozen=True)
class Suppressed:
    frame: int
    interval: Interval | None
    kind: str
    strength: float
    signals: dict[str, SignalEntry]
    reason: str  # flash | fade_context | local_prominence | overlap_lower_strength | overlap_tie | min_shot_length
    kept_frame: int | None
    prominence: Prominence | None = None


def _suppress(c: Candidate, reason: str, kept_frame: int | None) -> Suppressed:
    return Suppressed(c.frame, c.interval, c.kind, c.strength, c.signals, reason, kept_frame,
                      getattr(c, "prominence", None))


def _key(c: Candidate) -> tuple:
    return (c.frame, c.kind, c.strength)


def _window_end(c: Candidate) -> int:
    return c.interval[1] if c.interval is not None else c.frame + 1


def _wins(x: Candidate, y: Candidate) -> bool:
    """True when x beats y: higher strength, then hard cut over gradual, then lower frame."""
    if x.strength != y.strength:
        return x.strength > y.strength
    if x.kind != y.kind:
        return x.kind == HARD
    return x.frame < y.frame


def resolve(
    hard: Sequence[Candidate],
    gradual: Sequence[Candidate],
    flashes: Sequence[Flash],
    fades: Sequence[Interval],
    params: ParameterSet,
    hard_fades: Sequence[Interval] | None = None,
) -> tuple[list[Candidate], list[Suppressed]]:
    hard = sorted(hard, key=_key)
    gradual = sorted(gradual, key=_key)
    flashes = sorted(flashes, key=lambda f: (f.interval, f.strength))
    fades = sorted(fades)
    hard_fades = fades if hard_fades is None else sorted(hard_fades)  # fade-context intervals for hard cuts
    suppressed: list[Suppressed] = []
    links: dict[tuple[int, str], tuple[int, str]] = {}  # loser -> immediate winner

    # Rule 1: flash
    after1: list[Candidate] = []
    for c in sorted(hard + gradual, key=_key):
        hit = False
        for f in flashes:
            s, e = f.interval
            if c.kind == HARD:
                hit = s <= c.frame <= e
            else:
                hit = c.frame <= e and _window_end(c) > s
            if hit:
                break
        if hit:
            suppressed.append(_suppress(c, "flash", None))
        else:
            after1.append(c)

    # Rule 2: fade context
    after2: list[Candidate] = []
    for c in after1:
        hit = False
        for fs, fe in (hard_fades if c.kind == HARD else fades):
            if c.kind == HARD:
                gray = c.signals.get("gray_diff")
                passed = bool(gray is not None and gray.passed)
                hit = fs <= c.frame < fe and not passed
            else:
                hit = fs <= c.frame and _window_end(c) <= fe
            if hit:
                break
        if hit:
            suppressed.append(_suppress(c, "fade_context", None))
        else:
            after2.append(c)

    # Rule 3: local prominence (gray-only hard cuts inside comparable sustained activity)
    after3: list[Candidate] = []
    for c in after2:
        p = getattr(c, "prominence", None) if c.kind == HARD else None
        if p is not None and p.rejected:
            suppressed.append(_suppress(c, "local_prominence", None))
        else:
            after3.append(c)

    # Rule 4: overlap of a hard cut and a gradual window
    hards = [c for c in after3 if c.kind == HARD]
    wins = [c for c in after3 if c.kind == GRADUAL]
    pairs = [(h, w) for h in hards for w in wins if w.frame <= h.frame < _window_end(w)]
    pairs.sort(key=lambda p: (-max(p[0].strength, p[1].strength), p[0].frame, p[1].frame))
    dead: set[tuple[int, str]] = set()
    for h, w in pairs:
        if (h.frame, h.kind) in dead or (w.frame, w.kind) in dead:
            continue
        if h.strength >= w.strength:
            loser, winner = w, h
            reason = "overlap_tie" if h.strength == w.strength else "overlap_lower_strength"
        else:
            loser, winner = h, w
            reason = "overlap_lower_strength"
        dead.add((loser.frame, loser.kind))
        suppressed.append(_suppress(loser, reason, winner.frame))
        links[(loser.frame, loser.kind)] = (winner.frame, winner.kind)
    kept = [c for c in after3 if (c.frame, c.kind) not in dead]

    # Rule 5: minimum shot length, repeatedly the closest pair
    gap_limit = params.minimum_shot_frames
    while True:
        best = None
        for i in range(len(kept) - 1):
            gap = kept[i + 1].frame - kept[i].frame
            if gap < gap_limit and (best is None or (gap, kept[i].frame) < best[0]):
                best = ((gap, kept[i].frame), i)
        if best is None:
            break
        i = best[1]
        x, y = kept[i], kept[i + 1]
        winner, loser = (x, y) if _wins(x, y) else (y, x)
        suppressed.append(_suppress(loser, "min_shot_length", winner.frame))
        links[(loser.frame, loser.kind)] = (winner.frame, winner.kind)
        kept.remove(loser)

    # Final survivor: follow winner links until a kept candidate. A winner is alive when
    # linked and a loser never returns, so every link points to a later removal or to a
    # kept candidate; chains are finite and cannot cycle.
    kept_keys = {(c.frame, c.kind) for c in kept}

    def final(key):
        seen = set()
        while key not in kept_keys:
            if key in seen or key not in links:
                raise AssertionError("suppression chain does not end in a kept candidate")
            seen.add(key)
            key = links[key]
        return key[0]

    out = [
        s if s.kept_frame is None
        else replace(s, kept_frame=final(links[(s.frame, s.kind)]))
        for s in suppressed
    ]
    return kept, out
