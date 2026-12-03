"""Source-bound, extractive story proposal contract for offline C1 testing."""

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Protocol

from backend.app.storyplan import EvidenceRecord, StoryPlanError


THEMES = ("reflection", "journey", "daily_life", "change", "unspecified")
VISUAL_INTENTS = ("establish_context", "illustrate_beat", "close_story")
UNCERTAINTIES = ("context_unspecified", "visuals_unconfirmed", "theme_interpretive")
SOURCE_LANGUAGE = "preserve_source"
ENGLISH = "en"
EXTRACTIVE = "extractive"
GROUNDED = "grounded"
MIXED_FILM = "mixed-film-v1"
PERSONAL_FILM = "personal-film-v1"


class InsufficientStoryContent(StoryPlanError):
    """There are not enough distinct supported beats for the requested size."""


@dataclass(frozen=True)
class StoryIntelligenceRequest:
    project_id: str
    source_revision: int
    source_text: str
    scene_count: int
    language_policy: str = SOURCE_LANGUAGE
    expression: str = EXTRACTIVE
    editorial_profile: str | None = None

    @property
    def identity(self):
        payload = (self.project_id, self.source_revision, self.source_text, self.scene_count, self.language_policy)
        if self.expression != EXTRACTIVE:
            payload += (self.expression,)
        if self.editorial_profile is not None:
            payload += (self.editorial_profile,)
        return hashlib.sha256(json.dumps(payload, ensure_ascii=True).encode()).hexdigest()


class StoryIntelligenceProvider(Protocol):
    identity: str

    def propose(self, request: StoryIntelligenceRequest) -> dict: ...


def _fields(value, names):
    if not isinstance(value, dict) or value.keys() != set(names.split()):
        raise StoryPlanError("Malformed story intelligence response.")


def _span(value, source):
    if (not isinstance(value, list) or len(value) != 2 or any(type(offset) is not int for offset in value)
            or not 0 <= value[0] < value[1] <= len(source)):
        raise StoryPlanError("Missing or invalid source evidence span.")
    return source[value[0]:value[1]]


def _distinct(text):
    return "".join(char for char in text.casefold() if char.isalnum())


def _source_units(source):
    """Use whole sentences or semicolon-delimited clauses, never arbitrary fragments."""
    start = 0
    for boundary in (*re.finditer(r"[;；\r\n]+|(?<=[.!?])\s+|(?<=[。！？])", source), None):
        stop = boundary.start() if boundary is not None else len(source)
        unit = source[start:stop]
        if unit.strip():
            yield start + len(unit) - len(unit.lstrip()), start + len(unit.rstrip())
        if boundary is not None:
            start = boundary.end()


def validate_proposal(request, response):
    """Validate source binding, separating exact evidence from editorial expression."""
    if request.expression == GROUNDED:
        return validate_expression(request, response)
    if request.expression != EXTRACTIVE or request.language_policy != SOURCE_LANGUAGE:
        raise StoryPlanError("Unsupported story expression or language policy.")
    _fields(response, "source_identity working_title theme scenes context uncertainty")
    if response["source_identity"] != request.identity:
        raise StoryPlanError("Story proposal belongs to a different project or source revision.")
    if response["theme"] not in THEMES:
        raise StoryPlanError("Choose a supported interpretive theme label.")
    uncertainty = response["uncertainty"]
    if (not isinstance(uncertainty, list) or any(item not in UNCERTAINTIES for item in uncertainty)):
        raise StoryPlanError("Story uncertainty must use supported labels.")
    source = request.source_text
    units = set(_source_units(source))
    context = response["context"]
    if not isinstance(context, list) or len(context) > 8:
        raise StoryPlanError("Malformed story context.")
    for item in context:
        _fields(item, "text evidence")
        if (item["text"] != _span(item["evidence"], source) or tuple(item["evidence"]) not in units
                or len(item["text"]) > 160):
            raise StoryPlanError("Story context must quote the source evidence exactly.")
    title = response["working_title"]
    if title is not None:
        _fields(title, "text evidence")
        if (title["text"] != _span(title["evidence"], source) or tuple(title["evidence"]) not in units
                or len(title["text"]) > 72 or not _distinct(title["text"])):
            raise StoryPlanError("Working title must be a short, exact source excerpt.")
    scenes = response["scenes"]
    if not isinstance(scenes, list):
        raise StoryPlanError("Malformed story intelligence scenes.")
    if len(scenes) > request.scene_count:
        raise StoryPlanError("The story proposal exceeds the requested scene count.")
    evidence = []
    used = set()
    previous_end = 0
    for index, scene in enumerate(scenes, 1):
        _fields(scene, "caption event evidence visual_intent")
        quote = _span(scene["evidence"], source)
        if quote != scene["caption"] or quote != scene["event"]:
            raise StoryPlanError("Scene captions and events must quote the source evidence exactly.")
        if scene["visual_intent"] not in VISUAL_INTENTS:
            raise StoryPlanError("Visual intent must be an editorial label without new factual details.")
        start, end = scene["evidence"]
        normalized = _distinct(quote)
        if ((start, end) not in units or start < previous_end or not normalized
                or normalized in used or len(quote) > 160):
            raise StoryPlanError("Use distinct source excerpts in order, at most 160 characters per scene.")
        previous_end = end
        used.add(normalized)
        evidence.append(EvidenceRecord(f"story-{index}", "user_text", quote))
    if len(evidence) < request.scene_count:
        raise InsufficientStoryContent(f"Add more distinct story details to support {request.scene_count} scenes.")
    return tuple(evidence)


def expression_spans(request):
    return {f"story-{index}": (start, end)
            for index, (start, end) in enumerate(_source_units(request.source_text), 1)}


def expression_evidence(request):
    return tuple(EvidenceRecord(ref, "user_text", request.source_text[start:end])
                 for ref, (start, end) in expression_spans(request).items())


def mixed_scene_target(request):
    """Conservative textual overlap heuristic, not semantic inference."""
    seen = []
    for record in expression_evidence(request):
        normalized = _distinct(record.text)
        if len(normalized) < 4 or not any(char.isalpha() for char in normalized):
            continue
        words = set(re.findall(r"[^\W_]+", record.text.casefold()))
        if any(normalized == prior or (len(words & previous) >= 4 and
                len(words & previous) * 5 >= len(words | previous) * 4)
               for prior, previous in seen):
            continue
        seen.append((normalized, words))
    if not seen:
        raise InsufficientStoryContent("Add a short description of something that happened before sending.")
    return min(5, len(seen))


def validate_expression(request, response):
    """Structural and limited factual checks; review must assess semantic fidelity."""
    _fields(response, "source_identity outcome working_title theme scenes uncertainty")
    if response["source_identity"] != request.identity:
        raise StoryPlanError("Story proposal belongs to a different project or source revision.")
    if request.language_policy not in (SOURCE_LANGUAGE, ENGLISH):
        raise StoryPlanError("Unsupported story language policy.")
    if response["theme"] not in THEMES:
        raise StoryPlanError("Choose a supported interpretive theme label.")
    uncertainty = response["uncertainty"]
    if not isinstance(uncertainty, list) or any(item not in UNCERTAINTIES for item in uncertainty):
        raise StoryPlanError("Story uncertainty must use supported labels.")
    evidence = expression_evidence(request)
    records = {record.reference_id: record.text for record in evidence}

    def expression(item, field, limit, *, scene=False):
        _fields(item, f"{field} evidence_refs" + (" visual_intent" if scene else ""))
        text = item[field]
        if (not isinstance(text, str) or not text.strip() or text != text.strip() or len(text) > limit
                or any(ord(char) < 32 or 127 <= ord(char) <= 159 or 0xD800 <= ord(char) <= 0xDFFF for char in text)
                or not _distinct(text)):
            raise StoryPlanError("Generated story wording is invalid.")
        refs = item["evidence_refs"]
        if (not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or ref not in records for ref in refs)
                or len(set(refs)) != len(refs)):
            raise StoryPlanError("Generated story wording requires valid source evidence references.")
        source = " ".join(records[ref] for ref in refs)
        # Literal digit tokens only. Dates and quantities written as words still need review.
        if set(re.findall(r"\d+(?:[.,]\d+)*", text)) - set(re.findall(r"\d+(?:[.,]\d+)*", source)):
            raise StoryPlanError("A generated expression contains an unsupported numeric detail.")
        if request.language_policy == ENGLISH and not re.search(r"[A-Za-z]", text):
            raise StoryPlanError("English output requires English wording.")

    scenes = response["scenes"]
    if not isinstance(scenes, list):
        raise StoryPlanError("Malformed story intelligence scenes.")
    title = response["working_title"]
    if response["outcome"] == "insufficient_content" and scenes == [] and title is None:
        raise InsufficientStoryContent(f"Add more distinct story details to support {request.scene_count} scenes.")
    valid_count = (1 <= len(scenes) <= request.scene_count
                   if request.editorial_profile == MIXED_FILM else len(scenes) == request.scene_count)
    if response["outcome"] != "proposed" or not valid_count:
        raise StoryPlanError("The generated proposal does not match the requested scene count.")
    if title is None and request.editorial_profile == PERSONAL_FILM:
        raise StoryPlanError("A personal film proposal requires a working title.")
    if title is not None:
        expression(title, "text", 72)
    captions = set()
    primary_positions = []
    positions = {record.reference_id: index for index, record in enumerate(evidence)}
    for scene in scenes:
        expression(scene, "caption", 160, scene=True)
        if scene["visual_intent"] not in VISUAL_INTENTS or _distinct(scene["caption"]) in captions:
            raise StoryPlanError("Use distinct captions and supported editorial visual intent.")
        captions.add(_distinct(scene["caption"]))
        primary_positions.append(positions[scene["evidence_refs"][0]])
    if request.editorial_profile == PERSONAL_FILM:
        if primary_positions != sorted(primary_positions):
            raise StoryPlanError("Use primary evidence in source order.")
    elif primary_positions != sorted(set(primary_positions)):
        raise StoryPlanError("Use a distinct primary source beat per scene in source order.")
    return evidence


class OfflineFixtureIntelligence:
    """A delimiter-based contract fixture, with no model or semantic inference."""

    identity = "offline-story-intelligence-fixture-v1"

    def propose(self, request):
        seen = set()
        scenes = []
        for start, end in _source_units(request.source_text):
            quote = request.source_text[start:end]
            key = _distinct(quote)
            if len(key) < 3 or key in seen or len(quote) > 160:
                continue
            seen.add(key)
            scenes.append(dict(caption=quote, event=quote, evidence=[start, end],
                               visual_intent="illustrate_beat"))
            if len(scenes) == request.scene_count:
                break
        if scenes:
            scenes[0]["visual_intent"] = "establish_context"
            scenes[-1]["visual_intent"] = "close_story"
        first = scenes[0] if scenes else None
        title = dict(text=first["caption"], evidence=first["evidence"]) if first and len(first["caption"]) <= 72 else None
        return dict(source_identity=request.identity, working_title=title, theme="unspecified", scenes=scenes, context=[],
                    uncertainty=["context_unspecified", "visuals_unconfirmed"])
