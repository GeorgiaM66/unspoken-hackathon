"""Closed error codes of the reference-structure layer (CP-6B.0)."""

from __future__ import annotations

CODES = frozenset({
    "structure_invalid", "invalid_parameters", "analysis_invalid", "binding_mismatch",
    "review_invalid", "scope_invalid", "candidate_identity_collision", "unknown_candidate",
    "operation_target_invalid", "conflicting_decisions", "decision_contradicts_region",
    "move_out_of_tolerance", "boundary_outside_scope", "duplicate_boundary", "region_invalid",
    "region_not_aligned", "annotation_invalid", "approval_refused", "approval_invalid",
    "adapter_incompatible", "timing_error_exceeded", "output_write_failed",
    "tempo_unavailable", "target_tempo_unsupported", "target_fps_unsupported",
    "analyzer_version_unsupported",
})


class StructureError(Exception):
    """A failure with one closed ``code`` and an optional ``field`` (a dotted path or a
    parameter name, never free text, paths or media names)."""

    def __init__(self, code: str, field: str | None = None):
        if code not in CODES:
            raise ValueError(f"unknown structure error code {code!r}")
        super().__init__(code if field is None else f"{code}: {field}")
        self.code = code
        self.field = field
