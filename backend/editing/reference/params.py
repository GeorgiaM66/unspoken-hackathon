"""Parameter_Set of the reference analyzer: all thresholds in one place (CP-6A)."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Mapping

from .errors import ReferenceAnalysisError


class ParameterError(ReferenceAnalysisError):
    """Invalid parameter name, type or range. Code is always invalid_parameters."""

    def __init__(self, name: str, message: str = ""):
        super().__init__(
            "invalid_parameters",
            message or f"invalid parameter {name}",
            {"parameter": name},
        )
        self.name = name


@dataclass(frozen=True)
class ParameterSet:
    gray_diff_floor: float = 12.0
    gray_diff_k: float = 6.0
    gray_diff_mad_floor: float = 0.5
    hist_diff_floor: float = 0.30
    hist_diff_k: float = 6.0
    hist_diff_mad_floor: float = 0.01
    luma_delta_floor: float = 25.0
    luma_delta_mad_floor: float = 0.5
    gradual_luma_floor: float = 30.0
    gradual_hist_floor: float = 0.35
    gradual_k: float = 3.0
    gradual_sustained_fraction: float = 0.75
    gradual_min_frames: int = 2
    gradual_max_frames: int = 30
    local_maximum_window: int = 2
    minimum_shot_frames: int = 4
    flash_max_frames: int = 3
    flash_min_rise: float = 25.0
    flash_return_tolerance: float = 10.0
    flash_hist_return: float = 0.15
    near_threshold_margin: float = 0.1
    delta_allowance_ticks: int = 1
    drift_allowance_ticks: int = 2
    silence_threshold_db: float = -50.0
    min_silence_seconds: float = 0.1
    prominence_window_seconds: float = 0.2
    prominence_ratio: float = 3.0
    prominence_active_epsilon: float = 0.5
    prominence_min_support: int = 3


_INT_FIELDS = frozenset(f.name for f in fields(ParameterSet) if f.type in (int, "int"))
_NAMES = tuple(f.name for f in fields(ParameterSet))

# name -> (low, high, low_inclusive, high_inclusive); None = unbounded
_RANGES: dict[str, tuple] = {
    "gray_diff_floor": (0, None, False, True),
    "gray_diff_k": (0, None, False, True),
    "gray_diff_mad_floor": (0, None, False, True),
    "hist_diff_floor": (0, 1, False, True),
    "hist_diff_k": (0, None, False, True),
    "hist_diff_mad_floor": (0, None, False, True),
    "luma_delta_floor": (0, None, False, True),
    "luma_delta_mad_floor": (0, None, False, True),
    "gradual_luma_floor": (0, None, False, True),
    "gradual_hist_floor": (0, 1, False, True),
    "gradual_k": (0, None, False, True),
    "gradual_sustained_fraction": (0, 1, True, True),
    "gradual_min_frames": (2, 30, True, True),
    "gradual_max_frames": (2, 30, True, True),
    "local_maximum_window": (1, None, True, True),
    "minimum_shot_frames": (1, None, True, True),
    "flash_max_frames": (1, 10, True, True),
    "flash_min_rise": (0, None, False, True),
    "flash_return_tolerance": (0, None, False, True),
    "flash_hist_return": (0, 1, True, True),
    "near_threshold_margin": (0, 0.5, True, True),
    "delta_allowance_ticks": (1, None, True, True),
    "drift_allowance_ticks": (1, None, True, True),
    "silence_threshold_db": (-90, 0, True, True),
    "min_silence_seconds": (0, None, False, True),
    "prominence_window_seconds": (0, 1, False, True),
    "prominence_ratio": (1, None, True, True),
    "prominence_active_epsilon": (0, None, False, True),
    "prominence_min_support": (1, None, True, True),
}


def _check(name: str, value):
    if isinstance(value, bool):
        raise ParameterError(name, f"{name} must be a number, not a boolean")
    if name in _INT_FIELDS:
        if not isinstance(value, int):
            raise ParameterError(name, f"{name} must be an integer")
    else:
        if not isinstance(value, (int, float)):
            raise ParameterError(name, f"{name} must be a number")
        value = float(value)
        if not math.isfinite(value):
            raise ParameterError(name, f"{name} must be finite")
    lo, hi, lo_inc, hi_inc = _RANGES[name]
    if lo is not None and (value < lo or (value == lo and not lo_inc)):
        raise ParameterError(name, f"{name} out of range")
    if hi is not None and (value > hi or (value == hi and not hi_inc)):
        raise ParameterError(name, f"{name} out of range")
    return value


def from_overrides(overrides: Mapping[str, object]) -> ParameterSet:
    if not isinstance(overrides, Mapping):
        raise ParameterError("parameters", "parameters must be an object")
    values: dict[str, object] = {}
    for name, value in overrides.items():
        if not isinstance(name, str) or name not in _NAMES:
            raise ParameterError(str(name), f"unknown parameter {name}")
        values[name] = _check(name, value)
    result = ParameterSet(**values)
    if result.gradual_min_frames > result.gradual_max_frames:
        raise ParameterError(
            "gradual_min_frames", "gradual_min_frames exceeds gradual_max_frames"
        )
    return result


def load_params_file(path: Path) -> ParameterSet:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ParameterError("params_file", "params file unreadable or not JSON") from exc
    if not isinstance(data, dict):
        raise ParameterError("params_file", "params file must hold a JSON object")
    return from_overrides(data)


def to_json(p: ParameterSet) -> dict:
    return {name: getattr(p, name) for name in _NAMES}


def overrides_of(p: ParameterSet) -> list[str]:
    default = ParameterSet()
    return sorted(n for n in _NAMES if getattr(p, n) != getattr(default, n))


def _canonical(p: ParameterSet) -> str:
    return (
        json.dumps(
            to_json(p), sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False
        )
        + "\n"
    )


def fingerprint(p: ParameterSet) -> str:
    return hashlib.sha256(_canonical(p).encode("utf-8")).hexdigest()


# Frozen literal: fingerprint of the defaults, derived from synthetic fixtures only.
DEFAULT_FINGERPRINT = "ecd4bd669e9740d1ec0abb4bbc1d0affc4b41c5aff2eae207655f0df1df0a694"
