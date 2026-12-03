"""Interpretation_Parameters of the reference-structure layer (CP-6B.0)."""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from typing import Mapping

from .canonical import canonical_hash
from .errors import StructureError


@dataclass(frozen=True)
class InterpretationParameters:
    hold_ratio: float = 2.0
    move_tolerance_frames: int = 2
    tempo_min_confidence: float = 0.5  # provisional eligibility threshold, not proof of beat phase
    max_total_timing_error_frames: int = 4  # export gate: < half of a 200 BPM beat at 30 fps


_NAMES = tuple(f.name for f in fields(InterpretationParameters))
_INT_FIELDS = frozenset(f.name for f in fields(InterpretationParameters) if f.type in (int, "int"))
# name -> (low, high, low_inclusive, high_inclusive)
_RANGES = {
    "hold_ratio": (1, 10, False, True),
    "move_tolerance_frames": (0, 30, True, True),
    "tempo_min_confidence": (0, 1, True, True),
    "max_total_timing_error_frames": (0, 60, True, True),
}


def _check(name: str, value):
    if isinstance(value, bool):
        raise StructureError("invalid_parameters", name)
    if name in _INT_FIELDS:
        if not isinstance(value, int):
            raise StructureError("invalid_parameters", name)
    else:
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            raise StructureError("invalid_parameters", name)
        value = float(value)
    lo, hi, lo_inc, hi_inc = _RANGES[name]
    if value < lo or (value == lo and not lo_inc) or value > hi or (value == hi and not hi_inc):
        raise StructureError("invalid_parameters", name)
    return value


def from_overrides(overrides: Mapping[str, object]) -> InterpretationParameters:
    if not isinstance(overrides, Mapping):
        raise StructureError("invalid_parameters", "parameters")
    values = {}
    for name, value in overrides.items():
        if not isinstance(name, str) or name not in _NAMES:
            raise StructureError("invalid_parameters", str(name)[:40])
        values[name] = _check(name, value)
    return InterpretationParameters(**values)


def to_json(p: InterpretationParameters) -> dict:
    return {name: getattr(p, name) for name in _NAMES}


def fingerprint(p: InterpretationParameters) -> str:
    return canonical_hash(to_json(p))


DEFAULT_INTERPRETATION_FINGERPRINT = "ffb0301e97418e122e6440dacc80cec241463958d3b3c508e4874edfae86da9d"
