"""Deterministic expansion of review operations (CP-6B.0, Requirement 5, design expansion algorithm).

One Decision_Record per inventory Candidate (inventory order) followed by one per human
addition (ascending frame). Precedence: an individual operation decides a Candidate first;
an undecided Required_Candidate strictly inside a Continuous_Region is rejected by that
region; only then does an explicit ``accept_remaining`` accept what is left. Without that
operation the remainder stays ``unresolved``. The final boundary set is built after every
decision is known, then checked for duplicates, region contradictions and region alignment.
Nothing depends on the order of operations, regions or annotations in the review file.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from .binding import SUPPRESSED, LoadedAnalysis
from .errors import StructureError
from .models import (
    ORIGIN_BULK, ORIGIN_INDIVIDUAL, ORIGIN_NONE, REGION_ORIGIN_PREFIX, REGION_REJECT_REASON,
    DecisionRecord, unresolved,
)
from .params import InterpretationParameters
from .review import Review, validate_review

HUMAN_PREFIX = "h:"
TRANSITION_KINDS = {"hard_cut": "hard", "gradual_transition": "gradual"}
BOUNDARY_ORIGINS = ("analyzer_candidate_accepted", "analyzer_candidate_moved",
                    "analyzer_suppressed_restored", "human_added")


def human_boundary_id(frame: int) -> str:
    """Identity of a human-added Boundary; never collides with ``a:`` or ``s:`` candidate ids."""
    return f"{HUMAN_PREFIX}{frame}"


@dataclass(frozen=True)
class Boundary:
    boundary_id: str  # the candidate id, or h:<frame> for a human addition
    frame: int
    transition_kind: str  # hard | gradual | unspecified
    origin: str
    candidate_id: str | None


@dataclass(frozen=True)
class Expansion:
    records: tuple  # DecisionRecord, audit order
    boundaries: tuple  # Boundary, ascending frame
    region_rejections: tuple  # (region_id, (candidate_id, ...)), regions in review order
    pending_region_edges: tuple  # (region_id, frame): edge waiting on an unresolved candidate

    @property
    def unresolved_ids(self) -> tuple:
        return tuple(r.candidate_id for r in self.records if r.decision == "unresolved")


def expand(review: Review, analysis: LoadedAnalysis, params: InterpretationParameters) -> Expansion:
    validate_review(review, analysis, params)
    scope = review.scope
    ops = {o.candidate_id: o for o in review.operations if o.candidate_id is not None}
    adds = sorted(o.frame for o in review.operations if o.op == "add")

    def region_of(frame: int):
        return next((r for r in review.regions if r.start_frame < frame < r.end_frame), None)

    records, boundaries = [], []
    rejected_by = {r.region_id: [] for r in review.regions}
    for c in analysis.candidates:
        cid = c.candidate_id
        op = ops.get(cid)
        if not scope.contains_boundary(c.frame):
            records.append(DecisionRecord(cid, "out_of_scope", ORIGIN_NONE, None, None))
        elif op is not None:
            kind = TRANSITION_KINDS[c.kind]
            if op.op == "accept":
                records.append(DecisionRecord(cid, "accepted", ORIGIN_INDIVIDUAL, None, c.frame))
                boundaries.append(Boundary(cid, c.frame, kind, "analyzer_candidate_accepted", cid))
            elif op.op == "reject":
                records.append(DecisionRecord(cid, "rejected", ORIGIN_INDIVIDUAL, op.reason, None))
            elif op.op == "move":
                records.append(DecisionRecord(cid, "moved", ORIGIN_INDIVIDUAL, None, op.to_frame))
                boundaries.append(Boundary(cid, op.to_frame, kind, "analyzer_candidate_moved", cid))
            else:  # restore
                records.append(DecisionRecord(cid, "restored", ORIGIN_INDIVIDUAL, None, c.frame))
                boundaries.append(Boundary(cid, c.frame, kind, "analyzer_suppressed_restored", cid))
        elif c.section == SUPPRESSED:
            records.append(DecisionRecord(cid, "suppressed", ORIGIN_NONE, None, None))
        elif (region := region_of(c.frame)) is not None:
            records.append(DecisionRecord(cid, "rejected", REGION_ORIGIN_PREFIX + region.region_id,
                                          REGION_REJECT_REASON, None))
            rejected_by[region.region_id].append(cid)
        elif review.accept_remaining:
            records.append(DecisionRecord(cid, "accepted", ORIGIN_BULK, None, c.frame))
            boundaries.append(Boundary(cid, c.frame, TRANSITION_KINDS[c.kind], "analyzer_candidate_accepted", cid))
        else:
            records.append(unresolved(cid))
    for f in adds:
        records.append(DecisionRecord(None, "accepted", ORIGIN_INDIVIDUAL, None, f))
        boundaries.append(Boundary(human_boundary_id(f), f, "unspecified", "human_added", None))

    # final boundary set: one Boundary per frame
    counts = Counter(b.frame for b in boundaries)
    dup = sorted(f for f, n in counts.items() if n > 1)
    if dup:
        raise StructureError("duplicate_boundary", f"frame {dup[0]}")
    boundaries.sort(key=lambda b: b.frame)
    # an individual decision may not cut a confirmed continuous composition
    for b in boundaries:
        region = region_of(b.frame)
        if region is not None:
            raise StructureError("decision_contradicts_region", region.region_id)
    # region edges must be Scope edges or final Boundaries; never create a cut to align them
    finals = {b.frame for b in boundaries}
    by_id = analysis.index()
    pending_frames = {by_id[r.candidate_id].frame for r in records if r.decision == "unresolved"}
    pending = []
    for r in review.regions:
        for edge in (r.start_frame, r.end_frame):
            if edge in (scope.start_frame, scope.end_frame) or edge in finals:
                continue
            if edge in pending_frames:
                pending.append((r.region_id, edge))
                continue
            raise StructureError("region_not_aligned", r.region_id)
    return Expansion(
        records=tuple(records), boundaries=tuple(boundaries),
        region_rejections=tuple((r.region_id, tuple(rejected_by[r.region_id])) for r in review.regions),
        pending_region_edges=tuple(pending),
    )
