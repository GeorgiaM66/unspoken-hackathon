"""Local story-first revisions using the existing StoryPlan and evidence types."""

from contextlib import closing
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from backend.app.story_photos import PHOTO_COUNT, RENDER_CONFIG_VERSION, checked_uploads, verify_original
from backend.app.creator_visuals import suggest_scene_assets
from backend.app.creator_semantic_matching import words
from backend.app.story_intelligence import (
    ENGLISH, EXTRACTIVE, GROUNDED, MIXED_FILM, PERSONAL_FILM, SOURCE_LANGUAGE, InsufficientStoryContent,
    StoryIntelligenceProvider, StoryIntelligenceRequest,
    validate_proposal,
)
from backend.app.storyplan import Asset, AssetManifest, EvidenceRecord, EvidenceReference, Scene, StoryPlan, StoryPlanError


class ProjectNotFound(Exception):
    pass


class StaleRevision(Exception):
    pass


LOCATION_MENTION = re.compile(
    r"\b[Ii]n ([A-Z][^\W\d_]+(?: [A-Z][^\W\d_]+){0,2})(?=[,.!?;:]| (?:I|we|he|she|they|the|a|an|and|or)\b|$)")
LOCATION_QUALIFIER = re.compile(r"(?:,\s+| (?:and|or) )(?!(?:I|We|He|She|They|The|A|An)\b)[A-Z][^\W\d_]+")
UNRESOLVED_LOCATION = re.compile(r"\b(?:[Aa]t (?:the )?|[Ii]n the )(?=[A-Z][^\W\d_]+)")
# Deliberately bounded. Unrecognized places and broader regions cannot impose a hard block.
CITY_REGIONS = {
    ("barcelona",): {"spain", "europe"},
    ("berlin",): {"germany", "europe"},
    ("london",): {"england", "europe"},
    ("madrid",): {"spain", "europe"},
    ("paris",): {"france", "europe"},
    ("rome",): {"italy", "europe"},
}


def location_compatibility(caption, city):
    mentions = list(LOCATION_MENTION.finditer(caption))
    if UNRESOLVED_LOCATION.search(caption):
        return "unconfirmed"
    if not mentions:
        return "not_evaluated"
    places = {words(match[1]) for match in mentions}
    photo_city = words(city) if city else ()
    if (len(places) != 1 or photo_city not in CITY_REGIONS
            or any(LOCATION_QUALIFIER.match(caption, match.end()) for match in mentions)):
        return "unconfirmed"
    place, = places
    if place == photo_city or " ".join(place) in CITY_REGIONS[photo_city]:
        return "user_confirmed_city_compatible"
    return "conflicting" if place in CITY_REGIONS else "unconfirmed"


def photo_assignment_conflicts(db, project):
    binding = project.get("binding")
    if not binding or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='creator_photo_context'").fetchone():
        return []
    context = {asset: json.loads(body) for asset, body in db.execute(
        "SELECT asset, body FROM creator_photo_context WHERE project=?", (project["project_id"],))}
    return [scene["scene_id"] for scene in project["plan"]["scenes"]
            if location_compatibility(scene["caption"], context.get(
                binding["assignments"].get(scene["scene_id"]), {}).get("city")) == "conflicting"]


def require_compatible_assignments(db, project):
    if photo_assignment_conflicts(db, project):
        raise StoryPlanError("A confirmed photo city conflicts with a saved scene assignment. Review and replace the photo or correct its context.")


def canonical(document):
    return json.dumps(document, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def checked_text(value, label, limit, *, multiline=False):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise StoryPlanError(f"{label} must contain between 1 and {limit} characters.")
    if any((ord(char) < 32 and (not multiline or char not in "\r\n\t"))
           or 127 <= ord(char) <= 159 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise StoryPlanError(f"{label} contains unsupported characters.")
    if not any(char.isalnum() for char in value):
        raise StoryPlanError(f"{label} must include words or numbers.")
    return value.strip()


class OfflineStoryProvider:
    """Select authored evidence in its original order, with no model call."""

    identity = "offline-deterministic-v1"

    def select(self, evidence):
        return [record.reference_id for record in evidence]


def evidence_for(story):
    beats = re.split(r"(?:\r?\n)+|(?<=[.!?])\s+|(?<=[。！？])", story)
    parts = [beat.strip() for beat in beats if beat.strip()]
    if not 1 <= len(parts) <= 8:
        raise StoryPlanError("Use one to eight short sentences or lines.")
    return tuple(EvidenceRecord(f"story-{index}", "user_text", checked_text(beat, "Story beat", 160))
                 for index, beat in enumerate(parts, 1))


def position_scenes(scenes):
    def role(index):
        if index == len(scenes) - 1:
            return "closing"
        if index == 0:
            return "opening"
        return "climax" if index == len(scenes) - 2 else "narrative"

    return tuple(replace(scene, position=index, narrative_role=role(index))
                 for index, scene in enumerate(scenes))


class StoryProjects:
    def __init__(self, database, provider=None):
        self.database = Path(database)
        self.provider = OfflineStoryProvider() if provider is None else provider
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, revision INTEGER, body TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS story_approvals (
                       project_id TEXT, revision INTEGER, body TEXT,
                       PRIMARY KEY (project_id, revision))""")
            db.execute("""CREATE TABLE IF NOT EXISTS story_photos (
                       project_id TEXT, asset_id TEXT, original BLOB NOT NULL, thumbnail BLOB NOT NULL,
                       PRIMARY KEY (project_id, asset_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS project_details (
                       project_id TEXT PRIMARY KEY, title TEXT, deleted INTEGER NOT NULL DEFAULT 0)""")

    def create(self):
        project = dict(project_id=uuid4().hex, revision=0, story="", plan=None, evidence=[],
                       provider=None, approval=None, assets=[], binding=None, media_approval=None, title=None,
                       voice_default="coral")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO projects VALUES (?, ?, ?)",
                       (project["project_id"], 0, canonical(project)))
        return project

    def get(self, project_id):
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("""SELECT body, title FROM projects LEFT JOIN project_details ON id = project_id
                                WHERE id = ? AND COALESCE(deleted, 0) = 0""", (project_id,)).fetchone()
        if row is None:
            raise ProjectNotFound
        project = json.loads(row[0])
        project["title"] = row[1]
        for key, default in (("assets", []), ("binding", None), ("media_approval", None)):
            project.setdefault(key, default)
        return project

    def list_projects(self, status_for=None):
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT body, title FROM projects LEFT JOIN project_details ON id = project_id
                                 WHERE COALESCE(deleted, 0) = 0 ORDER BY projects.rowid DESC""").fetchall()
            summaries = []
            for body, saved_title in rows:
                project = json.loads(body)
                first_line = " ".join(project["story"].splitlines()[0].split()) if project["story"] else ""
                title = first_line[:72] + ("…" if len(first_line) > 72 else "")
                status = (status_for(db, project) if status_for else
                          "Photos approved" if project.get("media_approval") else
                          "Story approved" if project["approval"] else "Draft")
                summary=dict(project_id=project["project_id"], title=saved_title or title or "Untitled story",
                             revision=project["revision"], scene_count=len(project["plan"]["scenes"]) if project["plan"] else 0,
                             photo_count=len(project.get("assets", [])), video_count=0,
                             story_approved=bool(project["approval"]))
                summary.update(status if isinstance(status,dict) else {"status":status})
                if saved_title and summary.get("empty_shell"):
                    summary["empty_shell"] = False
                summaries.append(summary)
            return summaries

    def manage_project(self, project_id, *, title=None, delete=False):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("""SELECT 1 FROM projects LEFT JOIN project_details ON id = project_id
                                   WHERE id = ? AND COALESCE(deleted, 0) = 0""", (project_id,)).fetchone()
            if not active:
                raise ProjectNotFound
            if delete:
                db.execute("""INSERT INTO project_details(project_id, deleted) VALUES (?, 1)
                              ON CONFLICT(project_id) DO UPDATE SET deleted = 1""", (project_id,))
            else:
                title = checked_text(title, "Project title", 72)
                db.execute("""INSERT INTO project_details(project_id, title) VALUES (?, ?)
                              ON CONFLICT(project_id) DO UPDATE SET title = excluded.title""", (project_id, title))

    def _current(self, project_id, revision):
        if type(revision) is not int or revision < 0:
            raise StoryPlanError("A current project revision is required.")
        project = self.get(project_id)
        if project["revision"] != revision:
            raise StaleRevision
        return project

    def _save(self, project, *, approved_record=None, photos=(), check_context=False, preserve_observations=False):
        previous = project["revision"]
        project["revision"] += 1
        with closing(sqlite3.connect(self.database)) as db, db:
            update = db.execute("""UPDATE projects SET revision = ?, body = ? WHERE id = ? AND revision = ?
                                   AND NOT EXISTS (SELECT 1 FROM project_details WHERE project_id = id AND deleted = 1)""",
                                (project["revision"], canonical({key: value for key, value in project.items() if key != "title"}),
                                 project["project_id"], previous))
            if update.rowcount != 1:
                raise StaleRevision
            if preserve_observations and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='creator_mixed_evidence'").fetchone():
                db.execute("""INSERT INTO creator_mixed_evidence
                    SELECT project, ?, asset, body FROM creator_mixed_evidence WHERE project=? AND revision=?""",
                    (project["revision"], project["project_id"], previous))
            if check_context:
                require_compatible_assignments(db, project)
            for record, original, preview in photos:
                db.execute("INSERT OR IGNORE INTO story_photos VALUES (?, ?, ?, ?)",
                           (project["project_id"], record["asset_id"], original, preview))
            if approved_record is not None:
                db.execute("INSERT INTO story_approvals VALUES (?, ?, ?)",
                           (project["project_id"], previous, canonical(approved_record)))
        return json.loads(canonical(project))

    def save_story(self, project_id, revision, story):
        project = self._current(project_id, revision)
        checked_text(story, "Story", 1300, multiline=True)
        if story == project["story"]:
            return project
        project.pop("intelligence_origin", None)
        project.update(story=story, plan=None, evidence=[], provider=None, approval=None,
                       binding=None, media_approval=None)
        return self._save(project)

    def generate(self, project_id, revision, story):
        project = self._current(project_id, revision)
        checked_text(story, "Story", 1300, multiline=True)
        evidence = evidence_for(story)
        selected = self.provider.select(evidence)
        records = {record.reference_id: record for record in evidence}
        if (not isinstance(selected, list) or any(not isinstance(item, str) for item in selected)
                or len(selected) != len(records) or set(selected) != records.keys()):
            raise StoryPlanError("The story provider must select each authored beat exactly once.")
        return self._save_draft(project, story, evidence, self.provider.identity, selection=selected)

    def generate_intelligent_draft(self, project_id, revision, story, *, provider: StoryIntelligenceProvider, scene_count,
                                   language_policy=SOURCE_LANGUAGE, expression=EXTRACTIVE, editorial_profile=None, receipt=None):
        """Validate a source-bound proposal before publishing an unapproved draft."""
        project = self._current(project_id, revision)
        checked_text(story, "Story", 1300, multiline=True)
        if type(scene_count) is not int or not 1 <= scene_count <= 8:
            raise StoryPlanError("Choose between one and eight draft scenes.")
        if expression not in (EXTRACTIVE, GROUNDED) or language_policy not in (SOURCE_LANGUAGE, ENGLISH) or (
                language_policy == ENGLISH and expression != GROUNDED):
            raise StoryPlanError("Unsupported story language or expression policy.")
        if editorial_profile is not None and (editorial_profile not in (MIXED_FILM, PERSONAL_FILM) or expression != GROUNDED
                                              or language_policy != ENGLISH
                                              or (editorial_profile == PERSONAL_FILM and scene_count != PHOTO_COUNT)):
            raise StoryPlanError("Unsupported story editorial profile.")
        request = StoryIntelligenceRequest(project_id, revision, story, scene_count, language_policy, expression,
                                           editorial_profile)
        try:
            proposal = provider.propose(request)
        except InsufficientStoryContent:
            raise
        except StoryPlanError:
            raise
        except Exception:
            raise StoryPlanError("Story intelligence provider failed. The previous draft was kept.") from None
        if receipt:
            receipt.record(phase="domain_validation", domain_validation="pending")
        try:
            evidence = validate_proposal(request, proposal)
        except StoryPlanError:
            if receipt:
                receipt.record(phase="domain_validation", domain_validation="rejected")
            raise
        origin = dict(version=1, source_revision=revision, language_policy=language_policy, expression=expression,
                      proposal=proposal)
        if editorial_profile:
            origin["editorial_profile"] = editorial_profile
        if receipt:
            receipt.record(phase="domain_validation", domain_validation="accepted")
        return self._save_draft(project, story, evidence, provider.identity, origin=origin, receipt=receipt)

    def _save_draft(self, project, story, evidence, provider_id, *, origin=None, selection=None, receipt=None):
        records = {record.reference_id: record for record in evidence}
        ordered = evidence if selection is None else (records[key] for key in selection)
        grounded = bool(origin and origin["expression"] == GROUNDED)
        proposals = ([(scene["caption"], scene["evidence_refs"]) for scene in origin["proposal"]["scenes"]]
                     if grounded else [(record.text, [record.reference_id]) for record in ordered])
        scenes = tuple(Scene(f"scene-{index}", None, "narrative", caption, 6, index - 1,
                             tuple(EvidenceReference("user_text", ref) for ref in refs),
                             caption_provenance="generated" if grounded else "user_authored")
                       for index, (caption, refs) in enumerate(proposals, 1))
        if receipt:
            receipt.record(phase="domain_validation", domain_validation="story_plan_pending")
        plan = StoryPlan(project["project_id"], None, position_scenes(scenes)).validate_story_draft(
            evidence, allow_expression=grounded)
        project.pop("intelligence_origin", None)
        if origin is not None:
            project["intelligence_origin"] = origin
        project.update(story=story, plan=asdict(plan), evidence=[asdict(record) for record in evidence],
                       provider=provider_id, approval=None, binding=None, media_approval=None)
        if receipt:
            receipt.record(phase="persistence", domain_validation="accepted", persistence="pending")
        result = self._save(project)
        if receipt:
            receipt.record(phase="complete", persistence="saved")
        return result

    def revise(self, project_id, revision, edits):
        project = self._current(project_id, revision)
        if project["plan"] is None or not isinstance(edits, list) or len(edits) != len(project["plan"]["scenes"]):
            raise StoryPlanError("Save every scene exactly once in the desired order.")
        plan = StoryPlan.from_dict(project["plan"])
        by_id = {scene.scene_id: scene for scene in plan.scenes}
        records = {record["reference_id"]: EvidenceRecord.from_dict(record) for record in project["evidence"]}
        evidence = [record for key, record in records.items() if key.startswith("story-")]
        revised = []
        for row in edits:
            if not isinstance(row, dict) or row.keys() != {"scene_id", "caption"} or not isinstance(row["scene_id"], str):
                raise StoryPlanError("Each scene needs an ID and a caption.")
            scene = by_id.pop(row["scene_id"], None)
            if scene is None:
                raise StoryPlanError("Save every scene exactly once in the desired order.")
            caption = checked_text(row["caption"], "Caption", 160)
            if caption != scene.caption:
                record = EvidenceRecord(f"edit-{revision + 1}-{scene.scene_id}", "user_text", caption)
                evidence.append(record)
                refs = (EvidenceReference("user_text", record.reference_id),)
                scene = (replace(scene, caption=caption, evidence_references=refs) if scene.caption_provenance == "user_authored"
                         else scene.edit_caption(caption, refs))
            else:
                evidence.extend(records[ref.reference_id] for ref in scene.evidence_references
                                if not ref.reference_id.startswith("story-"))
            revised.append(replace(scene, review_status="unreviewed"))
        plan = replace(plan, scenes=position_scenes(revised)).validate_story_draft(
            tuple(evidence), allow_expression=project.get("intelligence_origin", {}).get("expression") == GROUNDED)
        project.update(plan=asdict(plan), evidence=[asdict(record) for record in evidence],
                       approval=None, binding=None, media_approval=None)
        return self._save(project)

    def approve(self, project_id, revision, confirmed):
        project = self._current(project_id, revision)
        if confirmed is False and project.get("approval") is not None:
            project["withdrawn_story_approval"] = project["approval"]
            project.update(approval=None, binding=None, media_approval=None)
            return self._save(project, preserve_observations=True)
        if confirmed is not True or project["plan"] is None or project["approval"] is not None:
            raise StoryPlanError("Explicitly review and approve an unapproved story draft.")
        plan = StoryPlan.from_dict(project["plan"])
        evidence = tuple(EvidenceRecord.from_dict(record) for record in project["evidence"])
        plan.validate_story_draft(evidence, allow_expression=project.get("intelligence_origin", {}).get("expression") == GROUNDED)
        withdrawn = project.pop("withdrawn_story_approval", None)
        if withdrawn:
            with closing(sqlite3.connect(self.database)) as db:
                row = db.execute("SELECT body FROM story_approvals WHERE project_id=? AND revision=?",
                                 (project_id, withdrawn["draft_revision"])).fetchone()
            if row:
                archive = json.loads(row[0])
                if (archive.get("approval") == withdrawn and
                    canonical(archive.get("plan")) == canonical(project["plan"]) and
                    canonical(archive.get("evidence")) == canonical(project["evidence"])):
                    project["approval"] = withdrawn
                    return self._save(project, preserve_observations=True)
        reviewed = replace(plan, scenes=tuple(scene.confirm_caption() for scene in plan.scenes))
        draft = project["plan"]
        approval = dict(version=1, scope="story_only", project_id=project_id, draft_revision=revision,
                        draft_sha256=hashlib.sha256(canonical(draft).encode()).hexdigest(),
                        evidence_sha256=hashlib.sha256(canonical(project["evidence"]).encode()).hexdigest(),
                        origin="user_confirmed")
        project["approval"] = approval
        project["plan"] = asdict(reviewed)
        archive = dict(approval=approval, draft=draft, plan=asdict(reviewed), evidence=project["evidence"])
        if "intelligence_origin" in project:
            archive["intelligence_origin"] = project["intelligence_origin"]
        return self._save(project, approved_record=archive, preserve_observations=True)

    def upload_photos(self, project_id, revision, uploads):
        project = self._current(project_id, revision)
        if not project["plan"] or len(project["plan"]["scenes"]) != PHOTO_COUNT:
            raise StoryPlanError("Photo binding requires exactly five story scenes. No scenes were removed.")
        photos = checked_uploads(uploads)
        project.update(assets=[record for record, _, _ in photos], binding=None, media_approval=None)
        return self._save(project, photos=photos)

    def photo_preview(self, project_id, asset_id):
        project = self.get(project_id)
        if not any(asset["asset_id"] == asset_id for asset in project["assets"]):
            raise ProjectNotFound
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT thumbnail FROM story_photos WHERE project_id = ? AND asset_id = ?",
                             (project_id, asset_id)).fetchone()
        if row is None:
            raise ProjectNotFound
        return row[0]

    def visual_recommendations(self, project_id, revision, requirements, *, provider, cache):
        """Internal, read-only proposal seam; assignments still use bind_photos."""
        project = self._current(project_id, revision)
        if not project["plan"]:
            raise StoryPlanError("Save a scene plan before reviewing visual recommendations.")
        plan = StoryPlan.from_dict(project["plan"])
        records = []
        with closing(sqlite3.connect(self.database)) as db:
            for asset in project["assets"]:
                row = db.execute("SELECT original FROM story_photos WHERE project_id=? AND asset_id=?",
                                 (project_id, asset["asset_id"])).fetchone()
                records.append(cache.analyse(project_id, asset, row[0] if row else None, provider))
        result = suggest_scene_assets(plan, revision, project["assets"], records, requirements)
        self._current(project_id, revision)
        return result

    def _media_plan(self, project, assignments):
        if not project["approval"] or project["approval"]["scope"] != "story_only":
            raise StoryPlanError("Approve the current story before binding photos.")
        plan = StoryPlan.from_dict(project["plan"])
        assets = {asset["asset_id"]: asset for asset in project["assets"]}
        scene_ids = {scene.scene_id for scene in plan.scenes}
        if (len(plan.scenes) != PHOTO_COUNT or len(assets) != PHOTO_COUNT
                or not isinstance(assignments, dict) or assignments.keys() != scene_ids
                or any(not isinstance(asset_id, str) for asset_id in assignments.values())
                or not set(assignments.values()).issubset(assets)):
            raise StoryPlanError("Choose one uploaded photo from this project for each of the five scenes.")
        scenes = tuple(replace(scene.replace_asset(assignments[scene.scene_id]), duration_seconds=6)
                       for scene in plan.scenes)
        bound = replace(plan, scenes=scenes, emotional_anchor_asset_id=scenes[-1].asset_id)
        manifest = AssetManifest(plan.story_id, tuple(
            Asset(asset_id, f"{asset_id}.{asset['kind']}") for asset_id, asset in assets.items()
        ), tuple(EvidenceRecord.from_dict(record) for record in project["evidence"]))
        return bound.validate(manifest), manifest

    def bind_photos(self, project_id, revision, assignments):
        project = self._current(project_id, revision)
        bound, manifest = self._media_plan(project, assignments)
        project.update(binding=dict(version=1, assignments=assignments, plan=asdict(bound),
                                    manifest=asdict(manifest), revision=revision + 1,
                                    render_config=RENDER_CONFIG_VERSION), media_approval=None)
        return self._save(project)

    def approve_media(self, project_id, revision, confirmed):
        project = self._current(project_id, revision)
        binding = project["binding"]
        if confirmed is not True or binding is None or project["media_approval"] is not None:
            raise StoryPlanError("Explicitly review and approve a saved photo assignment.")
        if binding["revision"] != revision or binding["render_config"] != RENDER_CONFIG_VERSION:
            raise StaleRevision
        plan, manifest = self._media_plan(project, binding["assignments"])
        if (canonical(asdict(plan)) != canonical(binding["plan"])
                or canonical(asdict(manifest)) != canonical(binding["manifest"])):
            raise StaleRevision
        with closing(sqlite3.connect(self.database)) as db:
            for asset in project["assets"]:
                row = db.execute("SELECT original FROM story_photos WHERE project_id = ? AND asset_id = ?",
                                 (project_id, asset["asset_id"])).fetchone()
                verify_original(row[0] if row else None, asset["sha256"])
        approved = replace(plan, scenes=tuple(scene.confirm_caption() for scene in plan.scenes))
        approved.validate(manifest, for_export=True)
        receipt = dict(version=1, scope="media_bound", origin="user_confirmed", project_id=project_id,
                       draft_revision=revision, draft_sha256=hashlib.sha256(canonical(binding["plan"]).encode()).hexdigest(),
                       plan_sha256=hashlib.sha256(canonical(asdict(approved)).encode()).hexdigest(),
                       manifest_sha256=hashlib.sha256(canonical(binding["manifest"]).encode()).hexdigest(),
                       assets={asset["asset_id"]: asset["sha256"] for asset in project["assets"]},
                       assignments=binding["assignments"], render_config=RENDER_CONFIG_VERSION)
        project["media_approval"] = receipt
        project["binding"]["approved_plan"] = asdict(approved)
        return self._save(project, approved_record=dict(approval=receipt, binding=project["binding"],
                                                       story_approval=project["approval"]), check_context=True)
