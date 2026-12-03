"""Error type of the reference video analyzer (CP-6A)."""

from __future__ import annotations

from .. import EditingError

ERROR_CODES = (
    "input_missing",
    "input_empty",
    "tool_missing",
    "input_unsupported",
    "input_too_long",
    "input_corrupt",
    "input_vfr",
    "signal_mismatch",
    "contact_sheet_failed",
    "internal_grammar_error",
    "invalid_parameters",
    "output_write_failed",  # CLI level: the run directory could not be written
    "internal_error",  # CLI level: an unexpected exception; only its class name is reported
)


class ReferenceAnalysisError(EditingError):
    """Raised for every failure that stops the analysis; carries a code."""

    def __init__(self, code: str, message: str = "", details: dict | None = None):
        if code not in ERROR_CODES:
            raise ValueError(f"unknown reference error code: {code!r}")
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.details = dict(details) if details else {}
