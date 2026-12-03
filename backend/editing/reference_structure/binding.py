"""Read-only analysis binding and candidate inventory (CP-6B.0, Requirements 1 and 3).

The Analysis_Document is kept as its exact text; the inventory holds each analyzer entry
as canonical JSON text, so nothing here can mutate analyzer evidence.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from backend.editing.reference import grammar as GR

from .canonical import canonical_bytes, sha256_hex
from .errors import StructureError
from .models import ANALYSIS_SCHEMA

BINDING_FIELDS = ("analysis_sha256", "asset_id", "frame_count", "fps_num", "fps_den",
                  "analyzer_version", "parameter_fingerprint")
ACCEPTED, SUPPRESSED = "accepted", "suppressed"

# Compatibility policy (separate from schema validation): ReferenceGrammarV1 documents written by
# these analyzer versions are accepted byte-for-byte. 1.0.0 covers both the CP-6A detector and early
# CP-6A.1 runs written before the version bump; the bound parameter fingerprint tells them apart.
# Any other version fails closed.
SUPPORTED_ANALYZER_VERSIONS = ("reference-analysis/1.0.0", "reference-analysis/1.1.0")


def check_analyzer_version(version) -> str:
    if not isinstance(version, str) or version not in SUPPORTED_ANALYZER_VERSIONS:
        raise StructureError("analyzer_version_unsupported", "parameters.analyzer_version")
    return version


@dataclass(frozen=True)
class AnalysisBinding:
    analysis_sha256: str
    asset_id: str
    frame_count: int
    fps_num: int
    fps_den: int
    analyzer_version: str
    parameter_fingerprint: str

    def to_json(self) -> dict:
        return {name: getattr(self, name) for name in BINDING_FIELDS}


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    section: str  # "accepted" (timeline.cut_candidates) | "suppressed"
    kind: str
    frame: int
    reason: str | None  # suppression reason; None for accepted candidates
    entry_json: str  # canonical JSON of the verbatim analyzer entry

    def entry(self) -> dict:
        """A fresh copy of the verbatim analyzer entry."""
        return json.loads(self.entry_json)


def candidate_id(section: str, kind: str, frame: int, reason: str | None = None) -> str:
    if section == ACCEPTED:
        return f"a:{kind}:{frame}"
    return f"s:{kind}:{frame}:{reason}"


@dataclass(frozen=True)
class LoadedAnalysis:
    binding: AnalysisBinding
    candidates: tuple  # Candidate, sorted by (section, frame, kind, reason)
    text: str  # exact analysis text; never re-serialized

    def document(self) -> dict:
        """A fresh parse of the exact analysis text."""
        return GR.parse(self.text)

    def index(self) -> dict:
        return {c.candidate_id: c for c in self.candidates}


def load_analysis(data: bytes) -> LoadedAnalysis:
    """Bind one ReferenceGrammarV1 document by its bytes (Requirement 1.1 to 1.3)."""
    if not isinstance(data, (bytes, bytearray)):
        raise StructureError("analysis_invalid", "bytes")
    data = bytes(data)
    try:
        text = data.decode("utf-8")
        doc = GR.parse(text)
        GR.validate(doc)
    except (UnicodeDecodeError, GR.GrammarError):
        raise StructureError("analysis_invalid", "document") from None
    if doc.get("schema") != ANALYSIS_SCHEMA:
        raise StructureError("analysis_invalid", "schema")
    src, tb, prm = doc["source"], doc["timebase"], doc["parameters"]
    check_analyzer_version(prm.get("analyzer_version"))
    binding = AnalysisBinding(
        analysis_sha256=sha256_hex(data), asset_id=src["asset_id"],
        frame_count=src["frame_count"], fps_num=tb["fps_num"], fps_den=tb["fps_den"],
        analyzer_version=prm["analyzer_version"], parameter_fingerprint=prm["fingerprint"],
    )
    found: dict = {}
    rows = []
    tl = doc["timeline"]
    for section, entries in ((ACCEPTED, tl["cut_candidates"]), (SUPPRESSED, tl["suppressed_candidates"])):
        for entry in entries:
            reason = entry.get("reason") if section == SUPPRESSED else None
            cid = candidate_id(section, entry["kind"], entry["frame"], reason)
            if cid in found:
                raise StructureError("candidate_identity_collision", cid)
            found[cid] = True
            rows.append(Candidate(cid, section, entry["kind"], entry["frame"], reason,
                                  canonical_bytes(entry).decode("utf-8")))
    rows.sort(key=lambda c: (c.section != ACCEPTED, c.frame, c.kind, c.reason or ""))
    return LoadedAnalysis(binding, tuple(rows), text)
