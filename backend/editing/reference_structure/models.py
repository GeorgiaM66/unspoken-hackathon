"""Schema constants, closed vocabularies and the per-candidate Decision_Record (CP-6B.0).

``DecisionRecord`` makes the unreviewed state explicit: a Required_Candidate that no
individual operation, region or explicit ``accept_remaining`` decided is ``unresolved``.
A human ``add`` is represented as decision ``accepted`` with ``candidate_id`` ``None``
and origin ``individual``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from .errors import StructureError

ANALYSIS_SCHEMA = "ReferenceGrammarV1"
REVIEW_SCHEMA = "ReferenceReviewV1"
STRUCTURE_SCHEMA = "ReferenceStructureV1"

PROVENANCE_CLASSES = ("measured", "derived", "heuristic", "human_confirmed")
STATUSES = ("draft", "resolved")

DECISIONS = ("accepted", "rejected", "moved", "restored", "suppressed", "out_of_scope", "unresolved")
BOUNDARY_DECISIONS = frozenset({"accepted", "moved", "restored"})
UNRESOLVED = "unresolved"

REJECT_REASONS = ("not_a_cut", "effect_internal", "capture_contamination")
REGION_REJECT_REASON = "inside_continuous_region"

ORIGIN_INDIVIDUAL = "individual"
ORIGIN_BULK = "bulk_accept_remaining"
ORIGIN_NONE = "none"
REGION_ORIGIN_PREFIX = "region:"

OPERATIONS = ("accept", "reject", "move", "restore", "add", "accept_remaining")
CANDIDATE_OPERATIONS = frozenset({"accept", "reject", "move", "restore"})
REGION_TYPES = ("continuous_multi_asset_composition",)
ANNOTATION_TRACKS = ("typography", "effect", "contamination")
ANNOTATION_KINDS = ("typography", "light_leak", "pulse", "overlay", "capture_ui",
                    "transition_effect", "unclassified")
CUT_KINDS = ("hard_cut", "gradual_transition")

ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def is_identifier(value) -> bool:
    return isinstance(value, str) and ID_PATTERN.fullmatch(value) is not None


def _origin_ok(origin) -> bool:
    if origin in (ORIGIN_INDIVIDUAL, ORIGIN_BULK, ORIGIN_NONE):
        return True
    return (isinstance(origin, str) and origin.startswith(REGION_ORIGIN_PREFIX)
            and is_identifier(origin[len(REGION_ORIGIN_PREFIX):]))


def _is_frame(v) -> bool:
    return type(v) is int and v >= 0


@dataclass(frozen=True)
class DecisionRecord:
    candidate_id: str | None
    decision: str
    origin: str
    reason: str | None
    boundary_frame: int | None

    def __post_init__(self):
        d, o, r, b, c = self.decision, self.origin, self.reason, self.boundary_frame, self.candidate_id
        bad = lambda: StructureError("structure_invalid", "decision")
        if d not in DECISIONS or not _origin_ok(o):
            raise bad()
        if c is not None and not isinstance(c, str):
            raise bad()
        if d in BOUNDARY_DECISIONS:
            if not _is_frame(b) or r is not None:
                raise bad()
            if d == "accepted":
                if o not in (ORIGIN_INDIVIDUAL, ORIGIN_BULK) or (c is None and o != ORIGIN_INDIVIDUAL):
                    raise bad()
            elif o != ORIGIN_INDIVIDUAL or c is None:
                raise bad()
        elif d == "rejected":
            if b is not None or c is None:
                raise bad()
            if o.startswith(REGION_ORIGIN_PREFIX):
                if r != REGION_REJECT_REASON:
                    raise bad()
            elif o != ORIGIN_INDIVIDUAL or r not in REJECT_REASONS:
                raise bad()
        else:  # suppressed, out_of_scope, unresolved: no decision was taken
            if c is None or o != ORIGIN_NONE or r is not None or b is not None:
                raise bad()

    @property
    def is_human_addition(self) -> bool:
        return self.candidate_id is None

    def to_json(self) -> dict:
        return {
            "candidate_id": self.candidate_id, "decision": self.decision, "origin": self.origin,
            "reason": self.reason, "boundary_frame": self.boundary_frame,
            "provenance": {"class": "human_confirmed"} if self.origin != ORIGIN_NONE else None,
        }


def unresolved(candidate_id: str) -> DecisionRecord:
    """The explicit unreviewed state of a Required_Candidate."""
    return DecisionRecord(candidate_id, UNRESOLVED, ORIGIN_NONE, None, None)


def unresolved_count(records: Iterable[DecisionRecord]) -> int:
    return sum(1 for r in records if r.decision == UNRESOLVED)


def status_for(records: Iterable[DecisionRecord]) -> str:
    """``draft`` while any record is unresolved, else ``resolved``."""
    return "draft" if unresolved_count(records) else "resolved"
