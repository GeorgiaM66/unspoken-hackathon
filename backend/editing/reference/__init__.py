"""Offline reference video analyzer (CP-6A). Exports grow with later tasks."""

from .errors import ERROR_CODES, ReferenceAnalysisError
from .params import (
    DEFAULT_FINGERPRINT,
    ParameterError,
    ParameterSet,
    fingerprint,
    from_overrides,
    load_params_file,
    overrides_of,
    to_json,
)
from .timebase import (
    CfrTimeline,
    FrameTimeline,
    frame_seconds,
    interval_json,
    plan_frames_from_source,
    q,
    seconds_to_frame,
)

ANALYZER_VERSION = "reference-analysis/1.1.0"
