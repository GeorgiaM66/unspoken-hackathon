"""Offline observable evidence and review-only matching for Creator StoryPlan scenes."""

from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
from typing import Protocol

from backend.app.composition import Reason, content_terms
from backend.app.evidence import MockVisionProvider
from backend.app.story_photos import verify_original
from backend.app.storyplan import EvidenceRecord, StoryPlanError, identifier


# Explicit vocabulary for the first fixture-backed profile. Extend through a versioned provider profile.
OBSERVABLE_TERMS = {
    "subject": {"bridge", "bookstore", "map", "camera", "train", "cat", "book", "bench"},
    "activity": {"walking", "reading", "photographing"},
    "setting": {"indoor", "outdoor", "riverside", "street"},
    "environment": {"puddle", "reflection", "rain", "river", "shelves", "wet pavement"},
    "framing": {"wide", "close-up", "centered"},
    "lighting": {"overcast", "warm light", "low light", "muted colors", "bright light"},
}
TERMS = set().union(*OBSERVABLE_TERMS.values())
MATCH_WEIGHTS = {"direct": 9, "contextual": 3, "atmospheric": 1}


class CreatorVisionProvider(Protocol):
    identity: str
    version: str
    configuration: str

    def analyse(self, asset_id: str, image_bytes: bytes) -> list[dict]: ...


class FixtureCreatorVision(MockVisionProvider):
    """Simulated structured observations; never interprets pixels."""

    identity = "offline-vision-fixture"
    version = "1"

    def __init__(self, responses, *, configuration):
        super().__init__(deepcopy(responses))
        encoded = json.dumps([configuration, responses], sort_keys=True).encode()
        self.configuration = hashlib.sha256(encoded).hexdigest()

    def analyse(self, asset_id, image_bytes):
        if asset_id not in self._responses:
            return []
        return deepcopy(super().analyse(asset_id, image_bytes))


@dataclass(frozen=True)
class VisualObservation:
    evidence: EvidenceRecord
    category: str
    certainty: str


@dataclass(frozen=True)
class AssetVisualEvidence:
    project_id: str
    asset_id: str
    sha256: str
    provider: str
    version: str
    configuration: str
    observations: tuple[VisualObservation, ...]
    metadata: tuple[tuple[str, str | int], ...]


def validate_observations(rows):
    if not isinstance(rows, list) or len(rows) > 40:
        raise StoryPlanError("Invalid visual observation list.")
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"category", "term", "certainty"}:
            raise StoryPlanError("Invalid structured visual observation.")
        category, term, certainty = row["category"], row["term"], row["certainty"]
        if (not isinstance(category, str) or not isinstance(term, str)
                or term not in OBSERVABLE_TERMS.get(category, ()) or certainty not in ("observed", "uncertain")):
            raise StoryPlanError("The visual observation is outside the supported observable vocabulary.")


class VisualEvidenceCache:
    """Process-local cache for a review session, keyed by original bytes and provider configuration."""

    def __init__(self):
        self._records = {}

    def analyse(self, project_id, asset, raw, provider: CreatorVisionProvider):
        asset_id = asset["asset_id"]
        identifier(project_id, "project_id")
        identifier(asset_id, "asset_id")
        if getattr(provider, "project_id", project_id) != project_id:
            raise StoryPlanError("Visual provider batch belongs to another project.")
        checksum = asset["sha256"]
        verify_original(raw, checksum)
        profile = (provider.identity, provider.version, provider.configuration)
        if any(not isinstance(field, str) or not field.strip() for field in profile):
            raise StoryPlanError("A visual provider identity, version and configuration are required.")
        key = (project_id, asset_id, checksum, *profile)
        cached = self._records.get(key)
        if cached is not None:
            return cached
        rows = provider.analyse(asset_id, raw)
        validate_observations(rows)
        observations = []
        for index, row in enumerate(rows, 1):
            category, term, certainty = row["category"], row["term"], row["certainty"]
            observation_id = "visual-" + hashlib.sha256(repr((key, index)).encode()).hexdigest()
            observations.append(VisualObservation(
                EvidenceRecord(observation_id, "ai_visual", term, asset_id), category, certainty,
            ))
        metadata = tuple((field, asset[field]) for field in ("width", "height", "kind", "bytes") if field in asset)
        result = AssetVisualEvidence(project_id, asset_id, checksum, *profile, tuple(observations), metadata)
        self._records[key] = result
        return result


def _requirements(scene, hints):
    if not isinstance(hints, dict) or hints.keys() != {"evidence_refs", *MATCH_WEIGHTS}:
        raise StoryPlanError("Provide explicit scene evidence and direct, contextual and atmospheric visual terms.")
    refs = hints["evidence_refs"]
    allowed = {ref.reference_id for ref in scene.evidence_references if ref.source == "user_text"}
    if (not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or ref not in allowed for ref in refs)
            or len(set(refs)) != len(refs)):
        raise StoryPlanError("Visual requirements must cite the current scene's user text evidence.")
    for tier in MATCH_WEIGHTS:
        terms = hints[tier]
        if (not isinstance(terms, list) or any(not isinstance(term, str) or term not in TERMS for term in terms)
                or len(set(terms)) != len(terms)):
            raise StoryPlanError("Visual requirements must use distinct supported observable terms.")
    return tuple(refs)


def suggest_scene_assets(plan, revision, assets, records, requirements):
    """Rank observable matches without assigning assets or conferring approval."""
    scene_ids = {scene.scene_id for scene in plan.scenes}
    if not isinstance(requirements, dict) or not requirements.keys() <= scene_ids:
        raise StoryPlanError("Visual requirements contain a scene outside the current plan.")
    by_asset = {asset["asset_id"]: asset["sha256"] for asset in assets}
    if (len({record.asset_id for record in records}) != len(records)
            or any(record.project_id != plan.story_id or by_asset.get(record.asset_id) != record.sha256
                   for record in records)):
        raise StoryPlanError("Visual evidence belongs to another project or an outdated asset.")
    results = []
    for scene in plan.scenes:
        hints = requirements.get(scene.scene_id)
        # Shared lexical filter from CompositionPlan is only a fallback for explicit scene wording.
        if hints is None:
            terms = sorted(set(content_terms(scene.caption)) & TERMS)
            hints = dict(evidence_refs=[ref.reference_id for ref in scene.evidence_references if ref.source == "user_text"],
                         direct=[], contextual=terms, atmospheric=[])
        refs = _requirements(scene, hints)
        candidates = []
        direct = set(hints["direct"])
        desired = set().union(*(hints[tier] for tier in MATCH_WEIGHTS))
        for record in records:
            observed = {item.evidence.text for item in record.observations if item.certainty == "observed"}
            uncertain = {item.evidence.text for item in record.observations if item.certainty == "uncertain"}
            for tier, weight in MATCH_WEIGHTS.items():
                matched = observed & set(hints[tier])
                if not matched or (tier == "direct" and matched != direct):
                    continue
                observation_ids = tuple(item.evidence.reference_id for item in record.observations
                                        if item.certainty == "observed" and item.evidence.text in matched)
                reason = Reason(f"{tier.upper()}_VISUAL_TERMS", weight * len(matched), refs, observation_ids, len(matched))
                candidates.append(dict(asset_id=record.asset_id, match_type=tier, matched=sorted(matched),
                                       missing_direct=sorted(direct - observed), uncertain=sorted(uncertain & desired),
                                       reason=asdict(reason)))
                break
        candidates.sort(key=lambda item: (tuple(MATCH_WEIGHTS).index(item["match_type"]),
                                          -item["reason"]["points"], item["asset_id"]))
        results.append(dict(scene_id=scene.scene_id, recommended=candidates[0] if candidates else None,
                            alternatives=candidates[1:], outcome="review_required" if candidates else "no_suitable_asset",
                            required_direct=sorted(direct),
                            available_direct=sorted({item.evidence.text for record in records for item in record.observations
                                                     if item.certainty == "observed"} & direct),
                            uncertain_direct=sorted({item.evidence.text for record in records for item in record.observations
                                                     if item.certainty == "uncertain"} & direct)))
    return dict(project_id=plan.story_id, revision=revision, scenes=results, approval=None,
                evidence_by_asset={record.asset_id: asdict(record) for record in records},
                score_note="Deterministic ranking points are not probabilities.")
