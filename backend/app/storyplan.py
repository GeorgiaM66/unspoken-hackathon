"""Immutable StoryPlan domain values, independent of paths and FFmpeg."""
from dataclasses import dataclass, fields, replace
import json
import math
import re


class StoryPlanError(ValueError):
    """Invalid StoryPlan data or export state."""


def text(value, field):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise StoryPlanError(f"{field}: expected nonempty text without NUL")


def identifier(value, field):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        raise StoryPlanError(f"{field}: expected an opaque ID (letters, digits, underscores, hyphens)")


def choice(value, allowed, field):
    if not isinstance(value, str) or value not in allowed:
        raise StoryPlanError(f"{field}: expected one of {', '.join(allowed)}")


def seconds(value, field, minimum=0):
    if (type(value) not in (int, float) or not math.isfinite(value) or value < minimum):
        raise StoryPlanError(f"{field}: expected a finite number >= {minimum}")


def parse(cls, data, nested=None):
    if not isinstance(data, dict):
        raise StoryPlanError(f"{cls.__name__}: expected an object")
    extra = data.keys() - {f.name for f in fields(cls)}
    if extra:
        raise StoryPlanError(f"{cls.__name__}: unknown fields: {', '.join(sorted(extra))}")
    values = dict(data)
    for name, model in (nested or {}).items():
        if name in values:
            if not isinstance(values[name], list):
                raise StoryPlanError(f"{name}: expected an array")
            values[name] = tuple(model.from_dict(item) for item in values[name])
    try:
        return cls(**values)
    except TypeError as error:
        raise StoryPlanError(f"{cls.__name__}: {error}") from error


def collection(value, model, field, nonempty=False):
    if not isinstance(value, tuple) or any(not isinstance(item, model) for item in value):
        raise StoryPlanError(f"{field}: expected an immutable tuple of {model.__name__}")
    if nonempty and not value:
        raise StoryPlanError(f"{field}: must not be empty")


def unique(values, field):
    if len(values) != len(set(values)):
        raise StoryPlanError(f"{field}: duplicates are not allowed")


SOURCES = ("user_text", "metadata", "ai_visual")
ROLES = ("opening", "narrative", "climax", "closing")
MOTIONS = ("static", "slow_zoom_in", "slow_zoom_out", "gentle_pan")
REVIEW_STATUSES = ("unreviewed", "user_confirmed", "user_edited")


@dataclass(frozen=True)
class EvidenceReference:
    source: str
    reference_id: str

    def __post_init__(self):
        choice(self.source, SOURCES, "evidence.source")
        identifier(self.reference_id, "evidence.reference_id")

    @classmethod
    def from_dict(cls, data):
        return parse(cls, data)


@dataclass(frozen=True)
class EvidenceRecord:
    reference_id: str
    source: str
    text: str
    asset_id: str | None = None
    kind: str = "fact"

    def __post_init__(self):
        identifier(self.reference_id, "evidence.reference_id")
        choice(self.source, SOURCES, "evidence.source")
        text(self.text, "evidence.text")
        choice(self.kind, ("fact", "internal_emotion"), "evidence.kind")
        if self.asset_id is not None:
            identifier(self.asset_id, "evidence.asset_id")
        if self.source != "user_text" and self.asset_id is None:
            raise StoryPlanError("metadata/ai_visual evidence requires an asset_id")
        if self.kind == "internal_emotion" and self.source != "user_text":
            raise StoryPlanError("Internal emotions require explicit user_text; visual evidence is not proof")

    @classmethod
    def from_dict(cls, data):
        return parse(cls, data)


@dataclass(frozen=True)
class Asset:
    asset_id: str
    relative_path: str

    def __post_init__(self):
        identifier(self.asset_id, "asset.asset_id")
        text(self.relative_path, "asset.relative_path")

    @classmethod
    def from_dict(cls, data):
        return parse(cls, data)


@dataclass(frozen=True)
class AssetManifest:
    story_id: str
    assets: tuple[Asset, ...]
    evidence: tuple[EvidenceRecord, ...]

    def __post_init__(self):
        identifier(self.story_id, "manifest.story_id")
        collection(self.assets, Asset, "assets", nonempty=True)
        collection(self.evidence, EvidenceRecord, "evidence")
        unique([a.asset_id for a in self.assets], "asset IDs")
        unique([e.reference_id for e in self.evidence], "evidence IDs")
        asset_ids = {a.asset_id for a in self.assets}
        for record in self.evidence:
            if record.asset_id is not None and record.asset_id not in asset_ids:
                raise StoryPlanError(f"Evidence {record.reference_id}: unknown asset {record.asset_id}")

    @classmethod
    def from_dict(cls, data):
        return parse(cls, data, {"assets": Asset, "evidence": EvidenceRecord})


@dataclass(frozen=True)
class Scene:
    scene_id: str
    asset_id: str | None
    narrative_role: str
    caption: str
    duration_seconds: float
    position: int
    evidence_references: tuple[EvidenceReference, ...]
    motion: str = "static"
    review_status: str = "unreviewed"
    start_seconds: float = 0
    caption_provenance: str = "generated"
    original_ai_evidence_references: tuple[EvidenceReference, ...] = ()
    mentions_internal_emotion: bool = False

    def __post_init__(self):
        identifier(self.scene_id, "scene_id")
        if self.asset_id is not None:
            identifier(self.asset_id, f"{self.scene_id}.asset_id")
        choice(self.narrative_role, ROLES, f"{self.scene_id}.narrative_role")
        text(self.caption, f"{self.scene_id}.caption")
        seconds(self.duration_seconds, "duration_seconds")
        if self.duration_seconds <= 0 or self.duration_seconds > 60 or round(self.duration_seconds * 30) < 1:
            raise StoryPlanError("duration_seconds: must be positive, at least one frame, and <= 60")
        seconds(self.start_seconds, "start_seconds")
        if type(self.position) is not int or self.position < 0:
            raise StoryPlanError("position: expected a nonnegative integer")
        choice(self.motion, MOTIONS, "motion")
        choice(self.review_status, REVIEW_STATUSES, "review_status")
        choice(self.caption_provenance, ("generated", "user_edit", "user_authored"), "caption_provenance")
        if type(self.mentions_internal_emotion) is not bool:
            raise StoryPlanError("mentions_internal_emotion: expected a boolean")
        collection(self.evidence_references, EvidenceReference, "evidence_references", nonempty=True)
        collection(self.original_ai_evidence_references, EvidenceReference, "original_ai_evidence_references")
        unique(list(self.evidence_references), "evidence_references")
        if self.caption_provenance == "generated":
            if not self.original_ai_evidence_references:
                object.__setattr__(self, "original_ai_evidence_references", self.evidence_references)
            elif self.original_ai_evidence_references != self.evidence_references:
                raise StoryPlanError("Generated captions must retain their original evidence")
            if self.review_status == "user_edited":
                raise StoryPlanError("user_edited status requires user_edit caption provenance")
        elif self.caption_provenance == "user_edit" and not self.original_ai_evidence_references:
            raise StoryPlanError("User edits must preserve original AI evidence references")
        elif self.caption_provenance == "user_authored":
            if self.original_ai_evidence_references:
                raise StoryPlanError("User-authored captions must not carry an original AI evidence snapshot")
            if self.review_status == "user_edited":
                raise StoryPlanError("user_authored captions cannot have user_edited status; "
                                     "in-place editing is deferred, redraft instead")

    @classmethod
    def from_dict(cls, data):
        return parse(cls, data, {"evidence_references": EvidenceReference,
                                "original_ai_evidence_references": EvidenceReference})

    def edit_caption(self, caption, evidence_references, *, mentions_internal_emotion=None):
        """Editing text never promotes AI evidence to user_text or approves it."""
        if self.caption_provenance == "user_authored":
            raise StoryPlanError("In-place editing of user_authored captions is deferred; "
                                 "redraft the StoryPlan with draft_storyplan instead")
        if mentions_internal_emotion is None:
            mentions_internal_emotion = self.mentions_internal_emotion
        return replace(self, caption=caption, evidence_references=tuple(evidence_references),
                       caption_provenance="user_edit", review_status="user_edited",
                       mentions_internal_emotion=mentions_internal_emotion)

    def replace_asset(self, asset_id):
        # Conservative: every media replacement requires confirmation.
        return replace(self, asset_id=asset_id, review_status="unreviewed")

    def confirm_caption(self):
        return replace(self, review_status="user_confirmed")


@dataclass(frozen=True)
class StoryPlan:
    story_id: str
    emotional_anchor_asset_id: str | None
    scenes: tuple[Scene, ...]
    visual_style: str = "cinematic_diary"

    def __post_init__(self):
        identifier(self.story_id, "story_id")
        if self.emotional_anchor_asset_id is not None:
            identifier(self.emotional_anchor_asset_id, "emotional_anchor_asset_id")
        collection(self.scenes, Scene, "scenes", nonempty=True)
        choice(self.visual_style, ("cinematic_diary",), "visual_style")
        unique([s.scene_id for s in self.scenes], "scene IDs")
        unique([s.position for s in self.scenes], "scene positions")
        if [s.position for s in self.scenes] != list(range(len(self.scenes))):
            raise StoryPlanError("Scene positions must match array order and be contiguous from zero")

    @property
    def total_duration_seconds(self):
        return math.fsum(s.duration_seconds for s in self.scenes)

    @classmethod
    def from_dict(cls, data):
        return parse(cls, data, {"scenes": Scene})

    @classmethod
    def from_json(cls, value):
        try:
            return cls.from_dict(json.loads(value))
        except json.JSONDecodeError as error:
            raise StoryPlanError(f"Invalid StoryPlan JSON: {error}") from error

    def validate(self, manifest, *, for_export=False, mode="production"):
        choice(mode, ("production", "prototype"), "mode")
        if self.emotional_anchor_asset_id is None or any(scene.asset_id is None for scene in self.scenes):
            raise StoryPlanError("Bind actual media and review the media-bound plan before validation or export")
        if not isinstance(manifest, AssetManifest):
            raise StoryPlanError("Expected an AssetManifest")
        if manifest.story_id != self.story_id:
            raise StoryPlanError("Manifest belongs to a different story")
        assets = {a.asset_id for a in manifest.assets}
        if self.emotional_anchor_asset_id not in assets:
            raise StoryPlanError("Emotional Anchor asset does not exist in manifest")
        if len(self.scenes) > len(assets):
            raise StoryPlanError("Scene count must not exceed asset count")
        evidence = {e.reference_id: e for e in manifest.evidence}
        for scene in self.scenes:
            if scene.asset_id not in assets:
                raise StoryPlanError(f"Scene {scene.scene_id}: unknown asset {scene.asset_id}")
            for ref in scene.evidence_references + scene.original_ai_evidence_references:
                record = evidence.get(ref.reference_id)
                if record is None or record.source != ref.source:
                    raise StoryPlanError(f"Scene {scene.scene_id}: missing or mismatched evidence {ref.reference_id}")
            # Current visual claims must describe this scene's media, while
            # original evidence remains an immutable audit trail after replacement.
            for ref in scene.evidence_references:
                record = evidence[ref.reference_id]
                if record.source == "ai_visual" and record.asset_id != scene.asset_id:
                    raise StoryPlanError(f"Scene {scene.scene_id}: visual evidence belongs to another asset")
            if scene.mentions_internal_emotion and not any(
                evidence[r.reference_id].source == "user_text"
                and evidence[r.reference_id].kind == "internal_emotion"
                for r in scene.evidence_references
            ):
                raise StoryPlanError(f"Scene {scene.scene_id}: internal emotions require explicit user_text evidence")
            if for_export and scene.review_status != "user_confirmed":
                raise StoryPlanError(f"Scene {scene.scene_id}: caption requires explicit user confirmation before export")
        if for_export:
            rendered_duration = sum(round(s.duration_seconds * 30) for s in self.scenes) / 30
            if self.total_duration_seconds > 60 or rendered_duration > 60:
                raise StoryPlanError("Export total_duration_seconds must not exceed 60 seconds")
            if mode == "production" and (self.total_duration_seconds < 30 or rendered_duration < 30):
                raise StoryPlanError("Production export total_duration_seconds must be within 30–60 seconds")
        return self

    def validate_story_draft(self, evidence, *, allow_expression=False):
        """Validate grounded citations in a story awaiting media."""
        if self.emotional_anchor_asset_id is not None or any(scene.asset_id is not None for scene in self.scenes):
            raise StoryPlanError("A story draft must be reviewed separately from media binding")
        collection(evidence, EvidenceRecord, "story draft evidence", nonempty=True)
        unique([record.reference_id for record in evidence], "story draft evidence IDs")
        records = {record.reference_id: record for record in evidence}
        for scene in self.scenes:
            refs = [records.get(ref.reference_id) for ref in scene.evidence_references]
            if any(record is None or record.source != ref.source or record.source != "user_text"
                   or record.asset_id is not None for record, ref in zip(refs, scene.evidence_references)):
                raise StoryPlanError("Story drafts require unbound user-authored evidence")
            if any(ref.reference_id not in records or ref.source != "user_text"
                   for ref in scene.original_ai_evidence_references):
                raise StoryPlanError("Story draft original evidence is missing")
            if not (allow_expression and scene.caption_provenance == "generated") and scene.caption != " ".join(
                    record.text for record in refs):
                raise StoryPlanError("Draft captions must quote the cited user text exactly")
            if scene.mentions_internal_emotion and not any(record.kind == "internal_emotion" for record in refs):
                raise StoryPlanError("Internal emotions require explicit user evidence")
        return self
