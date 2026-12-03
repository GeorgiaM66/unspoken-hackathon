"""Evidence selection and narrative sequencing; no files, images or network I/O.

Caption strategies are explicit: verbatim or grounded_paraphrase. References
and provenance are validated structurally; semantic entailment is not proved.
Every generated caption requires human review, regardless of strategy.
"""
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
from pathlib import PureWindowsPath
import re

from backend.app.evidence import _looks_like_emotion_assertion
from backend.app.storyplan import (AssetManifest, EvidenceReference, Scene, StoryPlan,
                                   StoryPlanError, SOURCES, choice, identifier)
from backend.app.vision_provider import ConsentRequiredError

CAPTION_STRATEGIES = ("verbatim", "grounded_paraphrase")
OUTPUT_LANGUAGES = ("source", "en")


@dataclass(frozen=True)
class GenerationConfig:
    scene_count: int = 5
    total_duration_seconds: float = 30
    mode: str = "production"
    caption_strategy: str = "verbatim"
    output_language: str = "source"

    def __post_init__(self):
        choice(self.mode, ("production", "prototype"), "generation mode")
        choice(self.caption_strategy, CAPTION_STRATEGIES, "caption_strategy")
        choice(self.output_language, OUTPUT_LANGUAGES, "output_language")
        if self.output_language == "en" and self.caption_strategy != "grounded_paraphrase":
            raise StoryPlanError("Explicit English output requires grounded_paraphrase; verbatim preserves source wording")
        minimum = 5 if self.mode == "production" else 1
        if type(self.scene_count) is not int or not minimum <= self.scene_count <= 25:
            raise StoryPlanError(f"scene_count must be an integer between {minimum} and 25")
        duration = self.total_duration_seconds
        if (type(duration) not in (int, float) or not math.isfinite(duration)
                or not 0 < duration <= 60 or self.mode == "production" and duration < 30):
            raise StoryPlanError("Generation duration must be 30–60 seconds (shorter only in prototype mode)")
        if (round(duration * 30) < self.scene_count
                or not math.isclose(duration * 30, round(duration * 30), abs_tol=1e-7)):
            raise StoryPlanError("Generation duration must fit whole 30 FPS frames, at least one per scene")


def _keys(value, expected, label):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise StoryPlanError(f"{label}: missing or unexpected fields")


def parse_generated_json(value):
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = item
        return result

    def constant(_):
        raise ValueError("nonfinite number")

    try:
        result = json.loads(value, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, TypeError, RecursionError):
        raise StoryPlanError("Generation response must be strict JSON without duplicate fields") from None
    if not isinstance(result, dict):
        raise StoryPlanError("Generation response must be a JSON object")
    return result


def _privacy_text(value):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise StoryPlanError("Generation evidence must contain nonempty text")
    if re.search(r"data:image/|file://|[A-Za-z]:[\\/]|\\\\|(?:^|\s)/\S+", value, re.I):
        raise StoryPlanError("Remove local paths or encoded image data from generation evidence")


def validate_generation_request(request):
    """Whitelist the text-only provider contract, including direct provider use."""
    expected = {"story_id", "asset_ids", "anchor_asset_id", "evidence", "scene_count",
                "total_duration_seconds", "precedence", "caption_strategy"}
    # Older request dictionaries retain source-language behavior.
    if isinstance(request, dict) and "output_language" in request:
        expected.add("output_language")
    _keys(request, expected, "Generation request")
    identifier(request["story_id"], "story_id")
    assets = request["asset_ids"]
    if not isinstance(assets, list) or not assets or len(assets) > 25:
        raise StoryPlanError("Generation requires 1–25 asset IDs")
    for asset in assets:
        identifier(asset, "asset_id")
    if len(set(assets)) != len(assets) or request["anchor_asset_id"] not in assets:
        raise StoryPlanError("Generation asset IDs must be unique and include the anchor")
    config = GenerationConfig(request["scene_count"], request["total_duration_seconds"], "prototype",
                              request["caption_strategy"], request.get("output_language", "source"))
    if config.scene_count > len(assets):
        raise StoryPlanError("scene_count exceeds available assets")
    if not isinstance(request["evidence"], list):
        raise StoryPlanError("Generation evidence must be an array")
    refs = set()
    for record in request["evidence"]:
        _keys(record, ("reference_id", "source", "text", "asset_id", "kind"), "Generation evidence")
        identifier(record["reference_id"], "reference_id")
        choice(record["source"], SOURCES, "evidence source")
        choice(record["kind"], ("fact", "internal_emotion"), "evidence kind")
        _privacy_text(record["text"])
        if record["reference_id"] in refs or record["reference_id"] == "anchor-hint":
            raise StoryPlanError("Duplicate or non-caption evidence reference")
        refs.add(record["reference_id"])
        if record["asset_id"] is not None and record["asset_id"] not in assets:
            raise StoryPlanError("Evidence references an unknown asset")
        if record["source"] != "user_text" and (record["asset_id"] is None or record["kind"] != "fact"):
            raise StoryPlanError("Visual/metadata evidence must be asset-bound facts")
    if not any(r["source"] == "user_text" and r["kind"] == "fact" for r in request["evidence"]):
        raise StoryPlanError("Generation requires user Reflection evidence")
    if not isinstance(request["precedence"], list):
        raise StoryPlanError("Generation precedence must be an array")
    for pair in request["precedence"]:
        if not isinstance(pair, list) or len(pair) != 2 or any(a not in assets for a in pair) or pair[0] == pair[1]:
            raise StoryPlanError("Invalid chronological precedence")
    if len(json.dumps(request, ensure_ascii=False).encode("utf-8")) > 128 * 1024:
        raise StoryPlanError("Generation request exceeds the 128 KiB local limit")


def build_generation_request(manifest, anchor_asset_id, config=None):
    config = config or GenerationConfig()
    if not isinstance(manifest, AssetManifest) or not isinstance(config, GenerationConfig):
        raise StoryPlanError("Expected AssetManifest and GenerationConfig")
    identifier(anchor_asset_id, "anchor_asset_id")
    ids = [a.asset_id for a in manifest.assets]
    if anchor_asset_id not in ids:
        raise StoryPlanError("Emotional Anchor must exist in the supplied manifest")
    if len(ids) < config.scene_count:
        raise StoryPlanError("Not enough assets for the configured scene_count")
    if any(PureWindowsPath(a.relative_path).suffix.lower() not in (".jpg", ".jpeg", ".png")
           for a in manifest.assets):
        raise StoryPlanError("Milestone 2C-1 accepts photo manifests only")
    evidence, timestamps = [], {}
    for record in manifest.evidence:
        if record.reference_id == "anchor-hint":
            if record.source != "user_text" or record.kind != "fact" or record.asset_id != anchor_asset_id:
                raise StoryPlanError("Explicit anchor conflicts with the extraction anchor hint")
            continue  # Structural routing is not Reflection/caption evidence.
        if any(a.relative_path in record.text for a in manifest.assets):
            raise StoryPlanError("Remove local asset filenames from generation evidence")
        evidence.append({"reference_id": record.reference_id, "source": record.source,
                         "text": record.text, "asset_id": record.asset_id, "kind": record.kind})
        if (record.source == "metadata" and record.asset_id is not None
                and record.reference_id == f"meta-{record.asset_id}-captured_at"):
            try:
                timestamp = datetime.fromisoformat(record.text.replace("Z", "+00:00"))
                if timestamp.utcoffset() is not None:
                    timestamps[record.asset_id] = timestamp
            except ValueError:
                pass  # Absent/ambiguous dates never acquire inferred values.
    request = {"story_id": manifest.story_id, "asset_ids": ids, "anchor_asset_id": anchor_asset_id,
               "evidence": evidence, "scene_count": config.scene_count,
               "total_duration_seconds": config.total_duration_seconds,
               "caption_strategy": config.caption_strategy,
               "output_language": config.output_language,
               "precedence": [[a, b] for a in ids for b in ids
                              if a in timestamps and b in timestamps and timestamps[a] < timestamps[b]]}
    validate_generation_request(request)
    return request


def _make_plan(response, manifest, request, config):
    _keys(response, ("scenes",), "Generation response")
    rows = response["scenes"]
    if not isinstance(rows, list) or len(rows) != config.scene_count:
        raise StoryPlanError("Generated scene count does not match configuration")
    records = {r["reference_id"]: r for r in request["evidence"]}
    scenes, selected, captions = [], set(), set()
    frames, remainder = divmod(round(config.total_duration_seconds * 30), config.scene_count)
    for position, row in enumerate(rows):
        _keys(row, ("asset_id", "narrative_role", "caption", "evidence_references"), "Generated scene")
        asset = row["asset_id"]
        identifier(asset, "generated asset_id")
        if asset not in request["asset_ids"] or asset in selected:
            raise StoryPlanError("Generated assets must be existing and distinct")
        selected.add(asset)
        refs = row["evidence_references"]
        if not isinstance(refs, list) or not refs:
            raise StoryPlanError("Generated captions require evidence references")
        resolved, reference_ids = [], set()
        for ref in refs:
            _keys(ref, ("source", "reference_id"), "Generated citation")
            identifier(ref["reference_id"], "generated reference_id")
            record = records.get(ref["reference_id"])
            if record is None or record["source"] != ref["source"] or ref["reference_id"] in reference_ids:
                raise StoryPlanError("Generated citation is missing, duplicated or has mismatched provenance")
            if record["asset_id"] is not None and record["asset_id"] != asset:
                raise StoryPlanError("Generated citation belongs to another asset")
            reference_ids.add(ref["reference_id"])
            resolved.append(record)
        if not any(r["source"] == "user_text" for r in resolved):
            raise StoryPlanError("Each caption must advance the user Reflection, not merely describe an image")
        quoted = " ".join(r["text"].strip() for r in resolved)
        if config.caption_strategy == "verbatim":
            if row["caption"] != quoted:
                raise StoryPlanError("Caption must exactly quote its cited evidence in verbatim mode")
            caption = quoted
        else:
            if not isinstance(row["caption"], str) or not row["caption"].strip():
                raise StoryPlanError("Paraphrased caption must be nonempty text")
            caption = row["caption"].strip()
            if len(caption) > 80 or len(caption.split()) > 16 or len(caption.splitlines()) > 2:
                raise StoryPlanError("Paraphrased captions must be concise: <=80 characters, 16 words and two lines")
            # Deliberately no lexical-overlap score: real citations are not proof
            # that a paraphrase preserves facts, negation, emotion or chronology.
            # The existing confirmation/export gate is mandatory in both modes.
        if caption in captions:
            raise StoryPlanError("Repeated captions do not provide a narrative progression")
        captions.add(caption)
        emotion = any(r["kind"] == "internal_emotion" for r in resolved)
        if _looks_like_emotion_assertion(caption) and not emotion:
            raise StoryPlanError("Emotional captions require explicitly confirmed user emotion evidence")
        scenes.append(Scene(
            scene_id=f"scene-{position+1}", asset_id=asset, narrative_role=row["narrative_role"],
            caption=caption, duration_seconds=(frames + (position < remainder)) / 30,
            position=position, evidence_references=tuple(EvidenceReference(r["source"], r["reference_id"])
                                                        for r in resolved),
            review_status="unreviewed", caption_provenance="generated", mentions_internal_emotion=emotion,
        ))
    roles = [s.narrative_role for s in scenes]
    if len(scenes) > 1 and (roles[0] != "opening" or roles[-1] != "closing"):
        raise StoryPlanError("Narrative must start with opening and end with closing")
    if len(scenes) >= 3 and roles.count("climax") != 1:
        raise StoryPlanError(f"scenes[].narrative_role: expected exactly one climax; found {roles.count('climax')}")
    if len(scenes) >= 3 and any(r != "narrative" for r in roles[1:-1] if r != "climax"):
        raise StoryPlanError("scenes[].narrative_role: interior scenes must be narrative or climax")
    anchor = next((s for s in scenes if s.asset_id == request["anchor_asset_id"]), None)
    if anchor is None or anchor.narrative_role not in ("climax", "closing"):
        raise StoryPlanError("Emotional Anchor must be selected as climax or closing")
    positions = {s.asset_id: s.position for s in scenes}
    if any(positions[a] > positions[b] for a, b in request["precedence"] if a in positions and b in positions):
        raise StoryPlanError("Narrative order conflicts with known capture chronology")
    return StoryPlan(manifest.story_id, request["anchor_asset_id"], tuple(scenes)).validate(manifest)


class StoryPlanGenerator:
    """Caller-owned session cache; failures never replace a previous draft."""

    def __init__(self, provider, config=None):
        self.provider = provider
        self.config = config or GenerationConfig()
        self._cache = {}

    def generate(self, manifest, anchor_asset_id, *, consent_given=False, regenerate=False):
        if type(regenerate) is not bool:
            raise StoryPlanError("regenerate must be an explicit boolean")
        request = build_generation_request(manifest, anchor_asset_id, self.config)
        # Local path changes invalidate the cache, but paths never reach the provider.
        context = {"request": request, "local_assets": [(a.asset_id, a.relative_path) for a in manifest.assets]}
        fingerprint = hashlib.sha256(json.dumps(context, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        previous = self._cache.get(manifest.story_id)
        if previous is not None and not regenerate:
            if previous[0] != fingerprint:
                raise StoryPlanError("Generation inputs changed; explicitly request regeneration")
            return previous[1]
        if consent_given is not True:
            raise ConsentRequiredError("Explicit consent is required before sending Reflection/evidence for generation")
        try:
            # Provider receives a detached, whitelisted projection, never the manifest.
            response = self.provider.generate(json.loads(json.dumps(request)), consent_given=True)
        except StoryPlanError:
            raise
        except Exception:
            raise StoryPlanError("StoryPlan generation provider failed; previous draft retained") from None
        plan = _make_plan(response, manifest, request, self.config)
        self._cache[manifest.story_id] = (fingerprint, plan)
        return plan


def generate_storyplan(manifest, anchor_asset_id, provider, *, config=None, consent_given=False):
    """One-shot convenience; retain StoryPlanGenerator for cached generation."""
    return StoryPlanGenerator(provider, config).generate(manifest, anchor_asset_id, consent_given=consent_given)
