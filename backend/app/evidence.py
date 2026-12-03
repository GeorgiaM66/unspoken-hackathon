"""Evidence extraction: prepares trustworthy AssetManifest inputs for StoryPlan generation.

The caller is responsible for obtaining user consent before passing a provider
that makes external API calls. This module never reads API keys or calls
external services directly.

Path safety
-----------
extract_evidence() accepts a ``media_dir`` parameter. Every ``image_path``
entry in ``assets`` must be a path that resolves inside ``media_dir`` (no
traversal, no absolute paths outside it, no symlink escape). The safe
*relative* path (relative to ``media_dir``) is stored in the AssetManifest so
it is compatible with storyplan_adapter's existing path-safety checks.

Emotional anchor
----------------
An Emotional Anchor is a *structural routing hint* telling the StoryPlan
generator which scene should occupy the climax or closing role. The anchor does
NOT automatically create internal-emotion evidence. Explicit internal-emotion
evidence must be supplied by the caller via the ``emotions`` parameter, which
carries user-confirmed emotional statements together with the asset they belong
to (or None for session-level feelings).

Vision provider trust boundary
-------------------------------
Providers must return only ``kind="fact"`` observations describing visually
observable content. Returning ``kind="internal_emotion"`` is a schema error and
is rejected. Additionally, a conservative heuristic flags responses that
contain first-person or subject-emotion language (e.g. "I feel", "the user
feels", "she feels sad") even when labeled ``kind="fact"``. This heuristic
reduces accidental emotion injection but does NOT guarantee semantic
correctness; human review of AI-generated captions is still required.
"""
import re
from pathlib import Path

from backend.app.storyplan import (
    Asset,
    AssetManifest,
    EvidenceRecord,
    StoryPlanError,
    identifier,
)


# ---------------------------------------------------------------------------
# Conservative emotion-assertion heuristic
# ---------------------------------------------------------------------------
# These patterns flag responses that appear to describe the *subject's*
# emotional state in first or third person. They are intentionally
# conservative (low false-negative rate at the cost of some false positives).
# Match is case-insensitive on the stripped text.
_EMOTION_PATTERNS = re.compile(
    r"""
      \b(I|we)\s+(feel|felt|am\s+feeling|was\s+feeling)       # first-person
    | \b(the\s+)?(user|person|subject|she|he|they)\s+
      (feel|felt|feels|is\s+feeling|was\s+feeling|seemed?\s+)  # third-person subject
    | \b(look|looks|looked|appear|appears|appeared|seemed?)\s+
      (happy|sad|proud|scared|joyful|excited|anxious|hopeful   # emotion adjectives
      |lonely|afraid|content|melancholy|nostalgic|elated)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _looks_like_emotion_assertion(text):
    """Return True if the text appears to assert a subject's internal state.

    This is a heuristic, not a semantic classifier. It reduces obvious
    violations but cannot guarantee correctness for all natural-language inputs.
    """
    return bool(_EMOTION_PATTERNS.search(text))


# ---------------------------------------------------------------------------
# Mock provider
# ---------------------------------------------------------------------------

class MockVisionProvider:
    """Offline provider for tests. Returns pre-configured responses per asset_id.

    Never reads image files. Fully deterministic given the same responses dict.
    If an asset_id is not in responses, returns a single generic description.
    """

    _FALLBACK = [{"text": "Image content is visible.", "kind": "fact"}]

    def __init__(self, responses=None):
        self._responses = dict(responses) if responses else {}

    def analyse(self, asset_id, image_path):  # noqa: image_path unused by mock
        return list(self._responses.get(asset_id, self._FALLBACK))


# ---------------------------------------------------------------------------
# Path validation helpers
# ---------------------------------------------------------------------------

def _resolve_asset_path(media_dir, image_path, asset_id):
    """Resolve image_path relative to media_dir with full safety checks.

    Returns the resolved absolute Path and the safe relative path string.
    Raises StoryPlanError if the path is unsafe.
    """
    root = Path(media_dir).resolve()

    raw = Path(image_path)

    # Reject absolute paths outright — callers must supply relative paths.
    if raw.is_absolute():
        raise StoryPlanError(
            f"Asset {asset_id!r}: image_path must be a relative path, got {image_path!r}"
        )

    # Reject obvious traversal components before resolution.
    if ".." in raw.parts:
        raise StoryPlanError(
            f"Asset {asset_id!r}: image_path contains path traversal: {image_path!r}"
        )

    resolved = (root / raw).resolve()

    # Confirm the resolved path stays inside media_dir (catches symlink escapes).
    try:
        resolved.relative_to(root)
    except ValueError:
        raise StoryPlanError(
            f"Asset {asset_id!r}: image_path escapes media directory: {image_path!r}"
        ) from None

    if not resolved.is_file():
        raise StoryPlanError(
            f"Asset {asset_id!r}: file not found under media directory: {image_path!r}"
        )

    relative = resolved.relative_to(root).as_posix()
    return resolved, relative


# ---------------------------------------------------------------------------
# Reflection splitting
# ---------------------------------------------------------------------------

def _split_reflection(reflection):
    """Split reflection text into individual sentences."""
    parts = re.split(r"(?<=[.!?])\s+", reflection.strip())
    return [p.strip() for p in parts if p.strip()]


# ---------------------------------------------------------------------------
# Main extraction function
# ---------------------------------------------------------------------------

def extract_evidence(
    story_id,
    assets,
    reflection,
    anchor_asset_id,
    provider,
    *,
    media_dir,
    metadata=None,
    emotions=None,
):
    """Build a validated AssetManifest from local assets, a reflection, and a vision provider.

    Args:
        story_id: Opaque story identifier (must satisfy identifier() rules).
        assets: List of dicts with keys ``asset_id`` (str) and ``image_path``
            (str, relative to ``media_dir``).
        reflection: User-written free text. Each sentence becomes a
            ``user_text / fact`` evidence record.
        anchor_asset_id: Optional asset_id marking which asset the StoryPlan
            generator should prefer for a climax/closing role. Stored as a
            ``user_text / fact`` routing hint. Does NOT create
            ``internal_emotion`` evidence.
        provider: Object with ``analyse(asset_id, image_path) -> list[dict]``.
            Each dict must have ``{"text": <nonempty str>, "kind": "fact"}``.
            Returning ``kind="internal_emotion"`` or text that looks like an
            emotional assertion raises StoryPlanError.
        media_dir: Trusted base directory for all asset image files. All
            ``image_path`` values are resolved relative to this directory.
        metadata: Optional dict mapping ``asset_id -> {"captured_at": str|None,
            "gps": str|None, ...}``.
        emotions: Optional list of dicts representing *explicitly supplied*
            internal-emotion evidence from the user::

                [{"reference_id": str, "text": str, "asset_id": str|None}, ...]

            These become ``EvidenceRecord(source="user_text",
            kind="internal_emotion")``. Only call this path with
            user-confirmed emotional statements, not AI inferences.

    Returns:
        A validated AssetManifest ready to pass to StoryPlan.validate().

    Raises:
        StoryPlanError: On any validation failure.
    """
    # --- Scalar validation -----------------------------------------------
    if not assets:
        raise StoryPlanError("assets must not be empty")
    if not isinstance(reflection, str) or not reflection.strip():
        raise StoryPlanError("reflection must not be empty")

    identifier(story_id, "story_id")

    # --- Duplicate asset ID check ----------------------------------------
    seen_ids = set()
    for entry in assets:
        aid = entry.get("asset_id", "")
        if aid in seen_ids:
            raise StoryPlanError(f"Duplicate asset_id: {aid!r}")
        seen_ids.add(aid)
    asset_ids = seen_ids

    if anchor_asset_id is not None and anchor_asset_id not in asset_ids:
        raise StoryPlanError(
            f"Anchor asset {anchor_asset_id!r} is not in the provided assets"
        )

    # --- Path validation + asset tuple build -----------------------------
    manifest_assets = []
    resolved_paths = {}  # asset_id -> (abs_path, rel_posix)
    for entry in assets:
        asset_id = entry["asset_id"]
        image_path = entry["image_path"]
        abs_path, rel_posix = _resolve_asset_path(media_dir, image_path, asset_id)
        resolved_paths[asset_id] = (abs_path, rel_posix)
        manifest_assets.append(Asset(asset_id=asset_id, relative_path=rel_posix))

    # --- Evidence accumulation -------------------------------------------
    evidence_records = []

    def _add(record):
        evidence_records.append(record)

    # Reflection sentences → user_text / fact
    sentences = _split_reflection(reflection)
    for index, sentence in enumerate(sentences):
        _add(EvidenceRecord(
            reference_id=f"reflection-{index}",
            source="user_text",
            text=sentence,
            asset_id=None,
            kind="fact",
        ))

    # Emotional anchor → user_text / fact routing hint
    # This records *which* asset the user designated as structurally important.
    # It does NOT make a claim about the emotional content of the image.
    if anchor_asset_id is not None:
        _add(EvidenceRecord(
            reference_id="anchor-hint",
            source="user_text",
            text=f"Emotional anchor: {anchor_asset_id}",
            asset_id=anchor_asset_id,
            kind="fact",
        ))

    # Explicit user-confirmed emotions (caller's responsibility to supply only
    # emotions the user has actively confirmed, never AI inferences).
    for emo in (emotions or []):
        _add(EvidenceRecord(
            reference_id=emo["reference_id"],
            source="user_text",
            text=emo["text"],
            asset_id=emo.get("asset_id"),
            kind="internal_emotion",
        ))

    # Metadata evidence
    if metadata:
        for asset_id, fields in metadata.items():
            if asset_id not in asset_ids:
                continue
            for field_name in ("captured_at", "gps"):
                value = fields.get(field_name)
                if value is not None and str(value).strip():
                    _add(EvidenceRecord(
                        reference_id=f"meta-{asset_id}-{field_name}",
                        source="metadata",
                        text=str(value).strip(),
                        asset_id=asset_id,
                        kind="fact",
                    ))

    # Vision provider → ai_visual / fact
    for entry in assets:
        asset_id = entry["asset_id"]
        abs_path, rel_posix = resolved_paths[asset_id]
        try:
            observations = provider.analyse(asset_id, str(abs_path))
        except StoryPlanError:
            raise
        except Exception as exc:
            raise StoryPlanError(
                f"Provider failed for asset {asset_id!r}: {exc}"
            ) from exc

        if not isinstance(observations, list):
            raise StoryPlanError(
                f"Provider returned non-list for asset {asset_id!r}"
            )

        for index, obs in enumerate(observations):
            if not isinstance(obs, dict) or "text" not in obs:
                raise StoryPlanError(
                    f"Provider returned malformed evidence for asset {asset_id!r}: "
                    f"missing 'text' key in observation {index}"
                )
            obs_text = obs.get("text", "")
            if not isinstance(obs_text, str) or not obs_text.strip():
                raise StoryPlanError(
                    f"Provider returned malformed evidence for asset {asset_id!r}: "
                    f"empty or invalid 'text' in observation {index}"
                )
            obs_kind = obs.get("kind", "fact")
            if obs_kind == "internal_emotion":
                raise StoryPlanError(
                    f"Provider returned internal_emotion evidence for asset "
                    f"{asset_id!r}: visual evidence cannot establish internal "
                    f"emotional state"
                )
            if obs_kind != "fact":
                raise StoryPlanError(
                    f"Provider returned malformed evidence for asset {asset_id!r}: "
                    f"unsupported kind {obs_kind!r}"
                )
            # Conservative heuristic: reject obvious emotional assertions even
            # when labeled fact. This is not a semantic guarantee.
            if _looks_like_emotion_assertion(obs_text):
                raise StoryPlanError(
                    f"Provider returned observation for asset {asset_id!r} that "
                    f"appears to assert an internal emotional state. Visual "
                    f"evidence must describe only observable content. "
                    f"(Note: this check is a conservative heuristic, not a "
                    f"semantic classifier.) Offending text: {obs_text!r}"
                )
            _add(EvidenceRecord(
                reference_id=f"visual-{asset_id}-{index}",
                source="ai_visual",
                text=obs_text.strip(),
                asset_id=asset_id,
                kind="fact",
            ))

    # --- Assemble and validate -------------------------------------------
    return AssetManifest(
        story_id=story_id,
        assets=tuple(manifest_assets),
        evidence=tuple(evidence_records),
    )
