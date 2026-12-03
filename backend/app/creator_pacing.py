"""Review-only scene duration proposals. This module does not dispatch rendering."""

from contextlib import closing
from dataclasses import asdict, dataclass
from fractions import Fraction
from itertools import accumulate
import json
import math
import re
import sqlite3

from backend.app.story_creation import StaleRevision, canonical
from backend.app.story_render import check_approval, digest
from backend.app.storyplan import StoryPlanError
from backend.editing.reference_structure.canonical import canonical_hash
from backend.editing.reference_structure.style_profile import BANDS_MS


SCHEMA = "CreatorPacingProposalV1"
WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")


@dataclass(frozen=True)
class ReadabilityV1:
    words_per_minute: int
    caption_padding_ms: int
    minimum_hold_ms: int

    def required_frames(self, caption, fps):
        if (any(type(value) is not int for value in asdict(self).values())
                or not 1 <= self.words_per_minute <= 1000
                or not 0 <= self.caption_padding_ms <= 60000 or not 1 <= self.minimum_hold_ms <= 60000):
            raise StoryPlanError("Invalid caption readability configuration.")
        count = len(WORD.findall(caption))
        seconds = max(Fraction(self.minimum_hold_ms, 1000),
                      Fraction(self.caption_padding_ms, 1000) + Fraction(count * 60, self.words_per_minute))
        return count, max(1, math.ceil(seconds * fps))


def _style(style, expected_identity):
    if style is None and expected_identity is None:
        return (), (), Fraction(0)
    required = {"schema", "approval_sha256", "strength_percent"}
    optional = {"duration_bands_ms", "duration_band_weights", "emphasis"}
    if (not isinstance(style, dict) or not required <= style.keys() <= required | optional
            or style["schema"] != "ApprovedStyleSelectionV1"
            or not isinstance(style["approval_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", style["approval_sha256"])
            or type(style["strength_percent"]) is not int or not 0 <= style["strength_percent"] <= 100):
        raise StoryPlanError("Invalid approved pacing selection.")
    if canonical_hash(style) != expected_identity:
        raise StaleRevision
    weights = style.get("duration_band_weights", [])
    edges = style.get("duration_bands_ms", [])
    if ("duration_band_weights" in style) != ("duration_bands_ms" in style):
        raise StoryPlanError("Duration bands and weights must be supplied together.")
    if "duration_bands_ms" in style and (
            not isinstance(edges, (list, tuple)) or tuple(edges) != BANDS_MS
            or not isinstance(weights, (list, tuple)) or len(weights) != len(BANDS_MS)
            or any(type(w) not in (int, float) or not math.isfinite(w) or not 0 <= w <= 1 for w in weights)
            or abs(sum(weights) - 1) > 0.000003):
        raise StoryPlanError("Invalid approved duration bands.")
    emphasis = style.get("emphasis", [])
    if (not isinstance(emphasis, list) or any(name not in ("opening", "closing") for name in emphasis)
            or len(set(emphasis)) != len(emphasis) or not (weights or emphasis)):
        raise StoryPlanError("Unsupported or missing pacing traits.")
    return tuple(Fraction(str(w)) for w in weights), emphasis, Fraction(style["strength_percent"], 100)


def _allocate(target, lower, desired):
    """Shift free quotas evenly around their ideals, then round by stable remainder."""
    free = list(range(len(lower)))
    quotas = [Fraction(n) for n in lower]
    while free:
        shift = (target - sum(quotas[i] for i in range(len(lower)) if i not in free)
                 - sum(desired[i] for i in free)) / len(free)
        bounded = [i for i in free if desired[i] + shift < lower[i]]
        if not bounded:
            for i in free:
                quotas[i] = desired[i] + shift
            break
        free = [i for i in free if i not in bounded]
    frames = [math.floor(q) for q in quotas]
    order = sorted(range(len(frames)), key=lambda i: (frames[i] - quotas[i], i))
    for i in order[:target - sum(frames)]:
        frames[i] += 1
    return frames


def _band_ideals(weights, reading):
    # Use quantile ranks of caption demand. Equal demand shares an equal ideal.
    cumulative = tuple(accumulate(weights))
    representatives = (250, 750, 1500, 3000, 5000)
    ranked = sorted(reading)
    n = len(ranked)
    return [representatives[next(i for i, cut in enumerate(cumulative)
                                 if cut >= Fraction(2 * ranked.index(minimum) + ranked.count(minimum), 2 * n)
                                 * cumulative[-1])]
            for minimum in reading]


def _desired(ideals, emphasis, strength, target):
    preferences = [Fraction(value) for value in ideals]
    for role, index in (("opening", 0), ("closing", len(ideals) - 1)):
        if role in emphasis:
            preferences[index] *= Fraction(4, 5)
    total = sum(preferences)
    equal = Fraction(target, len(preferences))
    return [equal + strength * (target * value / total - equal) for value in preferences]


def propose_pacing(project, *, revision, target_frames, fps, readability, style=None, style_identity=None,
                   edited_frames=None):
    """Accept an approved project snapshot and server-verified style projection."""
    if type(revision) is not int or project["revision"] != revision:
        raise StaleRevision
    media, plan, _ = check_approval(project)
    story = project.get("approval")
    if (not story or story.get("scope") != "story_only" or story.get("origin") != "user_confirmed"
            or story.get("project_id") != project["project_id"] or story.get("evidence_sha256") != digest(project["evidence"])
            or [(scene.scene_id, scene.caption) for scene in plan.scenes] !=
            [(scene["scene_id"], scene["caption"]) for scene in project["plan"]["scenes"]]):
        raise StoryPlanError("The current story approval is missing or mismatched.")
    if (type(target_frames) is not int or not isinstance(fps, Fraction) or not 1 <= fps <= 120
            or not 1 <= target_frames <= fps * 60 or not isinstance(readability, ReadabilityV1)):
        raise StoryPlanError("Specify a positive frame target, rational FPS and explicit readability policy.")
    weights, emphasis, strength = _style(style, style_identity)
    reading = [readability.required_frames(scene.caption, fps) for scene in plan.scenes]
    lower = [minimum for _, minimum in reading]
    target = dict(frames=target_frames, fps=[fps.numerator, fps.denominator], readability=asdict(readability))
    binding = dict(project_id=project["project_id"], revision=revision, story_sha256=digest(story),
                   media_sha256=digest(media), approved_plan_sha256=media["plan_sha256"], style_sha256=style_identity)
    default = [round(Fraction(str(scene.duration_seconds)) * fps) for scene in plan.scenes]
    if sum(lower) > target_frames:
        return dict(schema=SCHEMA, binding=binding, target=target, status="infeasible", scenes=[],
                    required_frames=sum(lower), shortfall_frames=sum(lower) - target_frames,
                    scene_requirements=[dict(scene_id=scene.scene_id, words=words, minimum_frames=minimum)
                                        for scene, (words, minimum) in zip(plan.scenes, reading, strict=True)],
                    reason="Increase duration or review the caption reading policy.")
    n = len(lower)
    equal = Fraction(target_frames, n)
    neutral = (default if sum(default) == target_frames and all(a >= b for a, b in zip(default, lower, strict=True))
               else _allocate(target_frames, lower, [equal] * n))
    ideal = _band_ideals(weights, [words for words, _ in reading]) if weights else [1] * n
    desired = _desired(ideal, emphasis, strength, target_frames)
    guided = _allocate(target_frames, lower, desired)
    requested = [name for name, value in (("duration_bands", weights), ("emphasis", emphasis)) if value]
    applied = []
    if weights and guided != neutral and guided != _allocate(
            target_frames, lower, _desired([1] * n, emphasis, strength, target_frames)):
        applied.append("duration_bands")
    phase_satisfied = all(guided[index] < neutral[index]
                          for role, index in (("opening", 0), ("closing", n - 1)) if role in emphasis)
    if emphasis and phase_satisfied and guided != _allocate(
            target_frames, lower, _desired(ideal, (), strength, target_frames)):
        applied.append("emphasis")
    frames = guided if applied else neutral
    constrained = bool(applied) and (any(want < minimum for want, minimum in zip(desired, lower, strict=True))
                                    or set(requested) != set(applied))
    status = ("style_partially_constrained" if constrained else "style_guided") if applied else "style_neutral"
    if edited_frames is not None:
        if (not isinstance(edited_frames, list) or len(edited_frames) != n
                or any(type(v) is not int or v < m for v, m in zip(edited_frames, lower, strict=True))
                or sum(edited_frames) != target_frames):
            raise StoryPlanError("Edited durations must meet readability and the exact frame target.")
        if edited_frames != frames:
            status, applied, frames = "manual_review", [], edited_frames
    changes = [a - b for a, b in zip(accumulate(frames[:-1]), accumulate(neutral[:-1]), strict=True)]
    return dict(schema=SCHEMA, binding=binding, target=target, status=status, approval=None,
                baseline_frames=default, neutral_frames=neutral, applied_traits=applied,
                unsatisfied_traits=[trait for trait in requested if trait not in applied],
                limitations=(["Reference shot bands guide relative scene timing only.", "Perceptibility is unverified."]
                             + (["Reading-time floor or target duration constrained style transfer."] if constrained else [])),
                internal_cut_deltas=changes, pilot_difference=sum(abs(change) >= fps / 2 for change in changes) >= 2,
                scenes=[dict(scene_id=scene.scene_id, asset_id=scene.asset_id, frames=value,
                             seconds_ratio=[(value / fps).numerator, (value / fps).denominator],
                             seconds=round(float(value / fps), 6), words=count, minimum_frames=minimum,
                             reason=("Manually revised" if status == "manual_review" else
                                     "Approved relative pacing under caption and total bounds" if applied else
                                     "Neutral timing under caption and total bounds"))
                        for scene, value, (count, minimum) in zip(plan.scenes, frames, reading, strict=True)])


class PacingReviews:
    """Persist proposals and separate current-revision review receipts on demand."""

    def __init__(self, projects):
        self.projects = projects

    def save(self, project_id, revision, **inputs):
        project = self.projects._current(project_id, revision)
        proposal = propose_pacing(project, revision=revision, **inputs)
        if proposal["status"] == "infeasible":
            return proposal
        return self._write(project_id, revision, proposal)

    def approve(self, project_id, revision, expected_proposal_sha256, confirmed, **current_inputs):
        if confirmed is not True:
            raise StoryPlanError("Explicitly confirm the reviewed timing proposal.")
        project = self.projects._current(project_id, revision)
        proposal = propose_pacing(project, revision=revision, **current_inputs)
        if proposal["status"] == "infeasible" or digest(proposal) != expected_proposal_sha256:
            raise StaleRevision
        return self._write(project_id, revision, proposal, approve=True)

    def current_approval(self, project_id, revision, **current_inputs):
        project = self.projects._current(project_id, revision)
        proposal = propose_pacing(project, revision=revision, **current_inputs)
        with closing(sqlite3.connect(self.projects.database)) as db:
            db.execute("BEGIN")
            self._require_revision(db, project_id, revision)
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='creator_pacing_reviews'").fetchone():
                return None
            record = db.execute("""SELECT approval FROM creator_pacing_reviews
                                   WHERE project=? AND revision=? AND identity=?""",
                                (project_id, revision, digest(proposal))).fetchone()
            return json.loads(record[0]) if record and record[0] is not None else None

    @staticmethod
    def _require_revision(db, project_id, revision):
        if db.execute("""SELECT revision FROM projects LEFT JOIN project_details ON id=project_id
                         WHERE id=? AND COALESCE(deleted, 0)=0""", (project_id,)).fetchone() != (revision,):
            raise StaleRevision

    def _write(self, project_id, revision, proposal, *, approve=False):
        identity = digest(proposal)
        with closing(sqlite3.connect(self.projects.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._require_revision(db, project_id, revision)
            db.execute("""CREATE TABLE IF NOT EXISTS creator_pacing_reviews (
                project TEXT PRIMARY KEY, revision INTEGER, identity TEXT, proposal TEXT, approval TEXT)""")
            if not approve:
                db.execute("""INSERT INTO creator_pacing_reviews VALUES (?, ?, ?, ?, NULL)
                              ON CONFLICT(project) DO UPDATE SET revision=excluded.revision,
                              identity=excluded.identity, proposal=excluded.proposal,
                              approval=CASE WHEN identity=excluded.identity THEN approval ELSE NULL END""",
                           (project_id, revision, identity, canonical(proposal)))
                return dict(proposal_sha256=identity, proposal=proposal)
            receipt = dict(schema="CreatorPacingApprovalV1", project_id=project_id, revision=revision,
                           proposal_sha256=identity, origin="user_confirmed")
            updated = db.execute("""UPDATE creator_pacing_reviews SET approval=?
                                    WHERE project=? AND revision=? AND identity=?""",
                                 (canonical(receipt), project_id, revision, identity))
            if updated.rowcount != 1:
                raise StaleRevision
        return receipt
