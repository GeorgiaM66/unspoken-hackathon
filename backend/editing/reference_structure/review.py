"""ReferenceReviewV1 parsing and Checkpoint A validation (CP-6B.0, Requirements 1.4, 2, 4, 6.1-6.2, 7.1).

``parse_review`` checks JSON, closed keys and codes, types and per-object rules.
``validate_review`` checks the review against one LoadedAnalysis in the design's order:
binding, Scope, regions, annotations, then every operation against the inventory and Scope.
Expansion (region contradictions, duplicate boundaries, region alignment) is Checkpoint B.
Bulk acceptance is only ever the explicit operation ``{"op": "accept_remaining"}``.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

from .binding import ACCEPTED, BINDING_FIELDS, SUPPRESSED, AnalysisBinding, LoadedAnalysis
from .canonical import sha256_hex
from .errors import StructureError
from .models import (
    ANNOTATION_KINDS, ANNOTATION_TRACKS, CANDIDATE_OPERATIONS, CUT_KINDS, OPERATIONS,
    REGION_TYPES, REJECT_REASONS, REVIEW_SCHEMA, is_identifier,
)
from .params import InterpretationParameters

TOP_KEYS = frozenset({"schema", "analysis_binding", "scope", "continuous_regions", "operations",
                      "annotations", "tempo_override"})
OPERATION_KEYS = {
    "accept": frozenset({"op", "candidate_id"}),
    "restore": frozenset({"op", "candidate_id"}),
    "reject": frozenset({"op", "candidate_id", "reason"}),
    "move": frozenset({"op", "candidate_id", "to_frame"}),
    "add": frozenset({"op", "frame"}),
    "accept_remaining": frozenset({"op"}),
}
REGION_KEYS = frozenset({"region_id", "start_frame", "end_frame", "type"})
ANNOTATION_KEYS = frozenset({"annotation_id", "track", "kind", "start_frame", "end_frame"})
_KINDS = "|".join(CUT_KINDS)
CANDIDATE_ID_PATTERN = re.compile(rf"^(a:({_KINDS}):\d+|s:({_KINDS}):\d+:[a-z][a-z_]{{0,39}})$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
MAX_TEMPO_BPM = 400


@dataclass(frozen=True)
class Scope:
    start_frame: int
    end_frame: int

    def contains_boundary(self, frame: int) -> bool:
        """A Boundary must lie strictly inside the Scope; the edges are never Boundaries."""
        return self.start_frame < frame < self.end_frame


@dataclass(frozen=True)
class Region:
    region_id: str
    start_frame: int
    end_frame: int
    type: str


@dataclass(frozen=True)
class Annotation:
    annotation_id: str
    track: str
    kind: str
    start_frame: int
    end_frame: int


@dataclass(frozen=True)
class Operation:
    op: str
    candidate_id: str | None = None
    reason: str | None = None
    to_frame: int | None = None
    frame: int | None = None


@dataclass(frozen=True)
class Review:
    review_sha256: str
    analysis_binding: AnalysisBinding
    scope: Scope
    regions: tuple  # Region, sorted by (start_frame, region_id)
    annotations: tuple  # Annotation, sorted by annotation_id
    operations: tuple  # Operation, in file order (validation reports file positions)
    tempo_override_bpm: float | None

    @property
    def accept_remaining(self) -> bool:
        """True only when the explicit bulk operation is present."""
        return any(o.op == "accept_remaining" for o in self.operations)

    def individual_operations(self) -> tuple:
        return tuple(o for o in self.operations if o.op != "accept_remaining")


def _invalid(path: str):
    return StructureError("review_invalid", path)


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise _invalid(f"duplicate key {k}"[:60])
        out[k] = v
    return out


def _reject_constant(name):
    raise _invalid("non-finite number")


def _finite_float(text):
    v = float(text)
    if not math.isfinite(v):
        raise _invalid("non-finite number")
    return v


def _obj(value, keys: frozenset, path: str) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        raise _invalid(path)
    return value


def _frame(value, path: str) -> int:
    if type(value) is not int or value < 0:
        raise _invalid(path)
    return value


def _code(value, allowed, path: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise _invalid(path)
    return value


def _binding(value) -> AnalysisBinding:
    b = _obj(value, frozenset(BINDING_FIELDS), "analysis_binding")
    for name in ("analysis_sha256", "parameter_fingerprint"):
        if not isinstance(b[name], str) or not HEX64.fullmatch(b[name]):
            raise _invalid(f"analysis_binding.{name}")
    for name in ("asset_id", "analyzer_version"):
        if not isinstance(b[name], str) or not b[name] or len(b[name]) > 80:
            raise _invalid(f"analysis_binding.{name}")
    for name in ("frame_count", "fps_num", "fps_den"):
        if type(b[name]) is not int or b[name] < 1:
            raise _invalid(f"analysis_binding.{name}")
    return AnalysisBinding(**{name: b[name] for name in BINDING_FIELDS})


def _operation(value, i: int) -> Operation:
    path = f"operations[{i}]"
    if not isinstance(value, dict) or "op" not in value:
        raise _invalid(path)
    op = _code(value["op"], OPERATIONS, f"{path}.op")
    _obj(value, OPERATION_KEYS[op], path)
    if op in CANDIDATE_OPERATIONS:
        cid = value["candidate_id"]
        if not isinstance(cid, str) or not CANDIDATE_ID_PATTERN.fullmatch(cid):
            raise _invalid(f"{path}.candidate_id")
        reason = _code(value["reason"], REJECT_REASONS, f"{path}.reason") if op == "reject" else None
        to_frame = _frame(value["to_frame"], f"{path}.to_frame") if op == "move" else None
        return Operation(op, cid, reason, to_frame)
    if op == "add":
        return Operation(op, frame=_frame(value["frame"], f"{path}.frame"))
    return Operation(op)


def parse_review(data: bytes) -> Review:
    """Parse and statically validate one ReferenceReviewV1 file (no analysis needed)."""
    if not isinstance(data, (bytes, bytearray)):
        raise _invalid("bytes")
    data = bytes(data)
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates,
                         parse_constant=_reject_constant, parse_float=_finite_float)
    except StructureError:
        raise
    except (UnicodeDecodeError, ValueError):
        raise _invalid("json") from None
    if not isinstance(doc, dict) or set(doc) != TOP_KEYS:
        raise _invalid("document")
    if doc["schema"] != REVIEW_SCHEMA:
        raise _invalid("schema")
    binding = _binding(doc["analysis_binding"])

    sc = _obj(doc["scope"], frozenset({"start_frame", "end_frame"}), "scope")
    start, end = _frame(sc["start_frame"], "scope.start_frame"), _frame(sc["end_frame"], "scope.end_frame")
    if start >= end:
        raise StructureError("scope_invalid", "scope")

    if not isinstance(doc["continuous_regions"], list):
        raise _invalid("continuous_regions")
    regions, seen = [], set()
    for i, r in enumerate(doc["continuous_regions"]):
        path = f"continuous_regions[{i}]"
        r = _obj(r, REGION_KEYS, path)
        if not is_identifier(r["region_id"]) or r["region_id"] in seen:
            raise _invalid(f"{path}.region_id")
        seen.add(r["region_id"])
        rs, re_ = _frame(r["start_frame"], f"{path}.start_frame"), _frame(r["end_frame"], f"{path}.end_frame")
        _code(r["type"], REGION_TYPES, f"{path}.type")
        if rs >= re_:
            raise StructureError("region_invalid", path)
        regions.append(Region(r["region_id"], rs, re_, r["type"]))

    if not isinstance(doc["annotations"], list):
        raise _invalid("annotations")
    annotations, seen = [], set()
    for i, a in enumerate(doc["annotations"]):
        path = f"annotations[{i}]"
        a = _obj(a, ANNOTATION_KEYS, path)
        if not is_identifier(a["annotation_id"]) or a["annotation_id"] in seen:
            raise _invalid(f"{path}.annotation_id")
        seen.add(a["annotation_id"])
        track = _code(a["track"], ANNOTATION_TRACKS, f"{path}.track")
        kind = _code(a["kind"], ANNOTATION_KINDS, f"{path}.kind")
        s, e = _frame(a["start_frame"], f"{path}.start_frame"), _frame(a["end_frame"], f"{path}.end_frame")
        if s >= e:
            raise StructureError("annotation_invalid", path)
        annotations.append(Annotation(a["annotation_id"], track, kind, s, e))

    if not isinstance(doc["operations"], list):
        raise _invalid("operations")
    operations = tuple(_operation(o, i) for i, o in enumerate(doc["operations"]))

    tempo = doc["tempo_override"]
    bpm = None
    if tempo is not None:
        t = _obj(tempo, frozenset({"bpm"}), "tempo_override")
        v = t["bpm"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= MAX_TEMPO_BPM:
            raise _invalid("tempo_override.bpm")
        bpm = float(v)

    return Review(
        review_sha256=sha256_hex(data), analysis_binding=binding, scope=Scope(start, end),
        regions=tuple(sorted(regions, key=lambda r: (r.start_frame, r.region_id))),
        annotations=tuple(sorted(annotations, key=lambda a: a.annotation_id)),
        operations=operations, tempo_override_bpm=bpm,
    )


def validate_review(review: Review, analysis: LoadedAnalysis, params: InterpretationParameters) -> None:
    """Checkpoint A validation of a parsed review against one bound analysis."""
    if review.analysis_binding != analysis.binding:
        diff = next(n for n in BINDING_FIELDS
                    if getattr(review.analysis_binding, n) != getattr(analysis.binding, n))
        raise StructureError("binding_mismatch", f"analysis_binding.{diff}")
    fc = analysis.binding.frame_count
    scope = review.scope
    if not 0 <= scope.start_frame < scope.end_frame <= fc:
        raise StructureError("scope_invalid", "scope")
    prev = None
    for r in review.regions:
        if r.start_frame < scope.start_frame or r.end_frame > scope.end_frame:
            raise StructureError("region_invalid", r.region_id)
        if prev is not None and r.start_frame < prev.end_frame:
            raise StructureError("region_invalid", r.region_id)
        prev = r
    for a in review.annotations:
        if a.end_frame > fc:
            raise StructureError("annotation_invalid", a.annotation_id)

    index = analysis.index()
    named: set = set()
    bulk = 0
    for i, op in enumerate(review.operations):
        path = f"operations[{i}]"
        if op.op == "accept_remaining":
            bulk += 1
            if bulk > 1:
                raise StructureError("conflicting_decisions", path)
            continue
        if op.op == "add":
            if not scope.contains_boundary(op.frame):
                raise StructureError("boundary_outside_scope", f"{path}.frame")
            continue
        cand = index.get(op.candidate_id)
        if cand is None:
            raise StructureError("unknown_candidate", f"{path}.candidate_id")
        wanted = SUPPRESSED if op.op == "restore" else ACCEPTED
        if cand.section != wanted:
            raise StructureError("operation_target_invalid", f"{path}.candidate_id")
        if not scope.contains_boundary(cand.frame):
            raise StructureError("boundary_outside_scope", f"{path}.candidate_id")
        if op.op == "move":
            if not scope.contains_boundary(op.to_frame):
                raise StructureError("boundary_outside_scope", f"{path}.to_frame")
            if abs(op.to_frame - cand.frame) > params.move_tolerance_frames:
                raise StructureError("move_out_of_tolerance", f"{path}.to_frame")
        if op.candidate_id in named:
            raise StructureError("conflicting_decisions", f"{path}.candidate_id")
        named.add(op.candidate_id)


def required_candidates(review: Review, analysis: LoadedAnalysis) -> tuple:
    """Accepted_Candidates strictly inside the Scope (each needs a decision)."""
    return tuple(c for c in analysis.candidates
                 if c.section == ACCEPTED and review.scope.contains_boundary(c.frame))
