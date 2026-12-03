"""Project-scoped Creator proposal operations over the existing store."""

from contextlib import closing, contextmanager, nullcontext
from base64 import b64encode
import json
import os
import sqlite3
from threading import Lock

from backend.app.creator_attempts import attempt_status, story_request_status
from backend.app.creator_semantic_matching import bridge_review
from backend.app.creator_vision_provider import MODEL, OpenAICreatorVision, prepare_image, prepare_request, sha256, validate_batch
from backend.app.creator_visuals import FixtureCreatorVision, VisualEvidenceCache, suggest_scene_assets
from backend.app.story_creation import StaleRevision, canonical, checked_text, location_compatibility, photo_assignment_conflicts
from backend.app.story_intelligence import ENGLISH, GROUNDED, MIXED_FILM, PERSONAL_FILM
from backend.app.story_intelligence_provider import DEFAULT_MODEL, OpenAIStoryIntelligence
from backend.app.story_intelligence_provider import prepare_request as prepare_text_request
from backend.app.story_photos import verify_original
from backend.app.storyplan import StoryPlan, StoryPlanError


class ProviderBusy(Exception):
    pass


class ProviderDisabled(Exception):
    pass


class LiveStory:
    identity = f"openai:{DEFAULT_MODEL}"

    def __init__(self, receipt=None):
        self.receipt = receipt

    def with_receipt(self, receipt):
        return LiveStory(receipt)

    def propose(self, request):
        wire, _ = prepare_text_request(request)
        provider = OpenAIStoryIntelligence(key=os.environ.get("UNSPOKEN_STORY_API_KEY"), live_opt_in=True,
                                          request_sha256=sha256(wire))
        if self.receipt:
            self.receipt.record(phase="transport", transport="unknown")
        try:
            return provider.propose(request)
        finally:
            if self.receipt:
                self.receipt.record(phase="response_validation", http_status=provider.http_status,
                    request_id=provider.provider_request_id, usage=provider.usage,
                    transport="response_received" if provider.http_status is not None else provider.outcome,
                    response_validation="parsed" if provider.proposal_parsed else provider.outcome,
                    domain_validation=provider.domain_validation)


class LiveVision:
    identity = f"openai:{MODEL}"
    configuration = "creator-hybrid-v1:rgb8-512:detail-low:3000-for-five"

    def analyse_batch(self, project_id, images):
        wire, _, _ = prepare_request(project_id, images, real_photos=True)
        return OpenAICreatorVision(key=os.environ.get("UNSPOKEN_VISION_API_KEY"), live_opt_in=True,
                                  request_sha256=sha256(wire)).analyse_batch(project_id, images, real_photos=True)


class CreatorAIWorkflow:
    def __init__(self, projects, *, story=None, vision=None, prepare_photo=prepare_image, preview_only=False):
        self.projects = projects
        self.story, self.vision = story, vision
        self.prepare_photo = prepare_photo
        self.preview_only = preview_only
        self._lock = Lock()
        self._pending = set()

    @contextmanager
    def _operation(self, project_id, provider, action):
        if provider is None:
            raise ProviderDisabled
        key = project_id, action
        with self._lock:
            if key in self._pending:
                raise ProviderBusy
            self._pending.add(key)
        try:
            yield
        finally:
            with self._lock:
                self._pending.remove(key)

    def story_request(self, project_id, revision, story, *, mixed):
        from backend.app.story_intelligence import StoryIntelligenceRequest, mixed_scene_target
        if not self.story:
            raise ProviderDisabled
        self.projects._current(project_id, revision)
        checked_text(story, "Story", 1300, multiline=True)
        count=5
        if mixed:
            draft=StoryIntelligenceRequest(project_id,revision,story,1,ENGLISH,GROUNDED)
            count=mixed_scene_target(draft)
        return StoryIntelligenceRequest(project_id,revision,story,count,ENGLISH,GROUNDED,
                                        MIXED_FILM if mixed else PERSONAL_FILM)

    def prepare_story(self, project_id, revision, story, *, mixed):
        request=self.story_request(project_id,revision,story,mixed=mixed)
        wire,tokens=prepare_text_request(request)
        from backend.app.story_render import digest
        wire_sha=sha256(wire)
        identity=digest(dict(project=project_id,revision=revision,source_identity=request.identity,wire_sha256=wire_sha))
        status, consumed = story_request_status(self.projects.database, project_id, revision, identity)
        guard = getattr(self.projects, "hosted_dispatch", None)
        if guard and guard.mode != "off":
            consumed = guard.story_consumed(project_id)
        return dict(request_sha256=identity,wire_sha256=wire_sha,revision=revision,provider=self.story.identity,model=DEFAULT_MODEL,
                    input_token_estimate=tokens, completion_cap=json.loads(wire)["max_completion_tokens"],
                    attempt_status=status, allowance_consumed=consumed,
                    scene_count=request.scene_count, max_story_characters=1300)

    def generate(self, project_id, revision, story, *, mixed=False, reviewed_sha256=None, consent=False):
        from contextlib import nullcontext
        from backend.app.creator_attempts import CreatorAttempts
        if self.preview_only:
            raise ProviderDisabled
        with self._operation(project_id, self.story, "story"):
            request=self.story_request(project_id,revision,story,mixed=mixed)
            dispatch=nullcontext()
            operation = "story"
            provider = self.story
            preview = None
            if isinstance(self.story,LiveStory) or reviewed_sha256 is not None:
                preview=self.prepare_story(project_id,revision,story,mixed=mixed)
                if reviewed_sha256!=preview["request_sha256"]:
                    raise StoryPlanError("Review and confirm the exact Story request.")
                guard = getattr(self.projects, "hosted_dispatch", None)
                if guard and guard.has_issued("story-recovery", project_id, revision, reviewed_sha256):
                    operation = "story-recovery"
                attempts=CreatorAttempts(self.projects)
                contract=attempts.reserve(project_id,revision,operation,reviewed_sha256,self.story.identity,DEFAULT_MODEL,
                    {"max_story_characters":1300,"scene_count":request.scene_count,
                     "completion_tokens":json.loads(prepare_text_request(request)[0])["max_completion_tokens"]},consent=consent)
                dispatch=attempts.dispatch(project_id,revision,operation,contract)
            with dispatch:
                receipt = None
                if isinstance(provider, LiveStory) and preview:
                    from backend.app.story_receipt import StoryReceipt
                    receipt = StoryReceipt(self.projects.database, operation, project_id, revision, preview,
                                           40_000 if getattr(self.projects, "hosted_dispatch", None) else None)
                    provider = provider.with_receipt(receipt)
                try:
                    result = self.projects.generate_intelligent_draft(
                        project_id, revision, story, provider=provider, scene_count=request.scene_count,
                        language_policy=ENGLISH,expression=GROUNDED,
                        editorial_profile=MIXED_FILM if mixed else PERSONAL_FILM, receipt=receipt)
                except Exception as error:
                    if receipt and receipt.phase == "domain_validation":
                        receipt.record(phase="domain_validation", domain_validation="rejected")
                    if receipt and receipt.phase == "persistence":
                        receipt.record(phase="persistence", persistence="failed")
                        raise StoryPlanError("The generated story passed validation but could not be saved. Do not send it again.") from error
                    raise
                return result

    def _connect(self):
        return closing(sqlite3.connect(self.projects.database))

    @staticmethod
    def _tables(db):
        db.execute("""CREATE TABLE IF NOT EXISTS creator_visual_cache (
            project TEXT, sha TEXT, configuration TEXT, evidence TEXT,
            PRIMARY KEY(project, sha, configuration))""")
        db.execute("""CREATE TABLE IF NOT EXISTS creator_photo_context (
            project TEXT, asset TEXT, body TEXT, PRIMARY KEY(project, asset))""")
        db.execute("""CREATE TABLE IF NOT EXISTS creator_context_generation (
            project TEXT PRIMARY KEY, generation INTEGER NOT NULL)""")

    @staticmethod
    def _assert_revision(db, project_id, revision):
        row = db.execute("""SELECT revision FROM projects LEFT JOIN project_details ON id = project_id
                            WHERE id=? AND COALESCE(deleted, 0)=0""", (project_id,)).fetchone()
        if row != (revision,):
            raise StaleRevision

    def _configuration(self):
        if self.vision is None:
            raise ProviderDisabled
        return canonical([self.vision.identity, self.vision.configuration])

    def state(self, project_id):
        project = self.projects.get(project_id)
        with self._connect() as db, db:
            self._tables(db)
            db.execute("BEGIN")
            self._assert_revision(db, project_id, project["revision"])
            generation, context = self._context_snapshot(db, project_id)
            cached = self._cached(db, project, self._configuration()) if self.vision else {}
            conflicts = photo_assignment_conflicts(db, project)
        return dict(revision=project["revision"], context_generation=generation,
                    story_provider=self.story.identity if self.story else None,
                    vision_provider=self.vision.identity if self.vision else None,
                    assignment_conflicts=conflicts,
                    photo_context={row["asset_id"]: context[row["asset_id"]] for row in project["assets"]
                                   if row["asset_id"] in context},
                    analysed_asset_ids=[row["asset_id"] for row in project["assets"] if row["sha256"] in cached])

    @staticmethod
    def _cached(db, project, configuration):
        rows = db.execute("SELECT sha, evidence FROM creator_visual_cache WHERE project=? AND configuration=?",
                          (project["project_id"], configuration))
        return {sha: json.loads(body) for sha, body in rows}

    def mixed_vision(self, mixed, project_id, revision, assets, *, reviewed_sha256=None, consent=False, batch=None, hosted=False):
        from backend.app.creator_attempts import CreatorAttempts
        from backend.app.story_render import digest

        if not self.vision or (self.preview_only and reviewed_sha256 is not None):
            raise ProviderDisabled
        if not isinstance(assets,list) or any(not isinstance(item,dict) or not item.keys() <= {"asset_id","timestamp"}
                                              for item in assets):
            raise StoryPlanError("Select up to five project assets and optional video timestamps.")
        operation="vision"
        pool=None
        if batch is not None:
            pool,batches=mixed.vision_batches(project_id,revision,hosted=hosted)
            if type(batch) is not int or not 1<=batch<=len(batches) or assets!=batches[batch-1]:
                raise StoryPlanError("Review the exact asset order and timestamps for this batch.")
            operation=f"vision-batch-{batch}"
            version,prepared=mixed.prepare_visual_evidence(project_id,revision,assets,self.prepare_photo,allow_frames=True)
            if mixed.vision_batches(project_id,revision,hosted=hosted)[0]!=pool:
                raise StaleRevision
            # Exact duplicate decoded images from the same video add no visual evidence.
            unique={}
            for pair in prepared:
                image,row=pair
                unique.setdefault((row["asset_id"],image.derivative_sha256),pair)
            prepared=list(unique.values())
        else:
            version,prepared=mixed.prepare_visual_evidence(project_id,revision,assets,self.prepare_photo)
        images=[image for image,_ in prepared]
        model=getattr(self.vision,"model",MODEL)
        wire,text_tokens,image_tokens=prepare_request(project_id,images,model=model,real_photos=True)
        use=[row for _,row in prepared]
        identity=digest(dict(project=project_id,revision=revision,**(dict(batch=batch,pool=pool) if batch is not None else dict(version=version)),provider=self.vision.identity,
                             model=model,wire_sha256=sha256(wire),assets=use))
        if reviewed_sha256 is None:
            return dict(request_sha256=identity,derivatives=[dict(row,preview=b64encode(image.png).decode("ascii"))
                        for image,row in prepared],model=model,revision=revision,
                        input_token_estimate=text_tokens+image_tokens,completion_cap=json.loads(wire)["max_completion_tokens"],
                        attempt_status=attempt_status(self.projects.database,project_id,revision,operation),
                        limitation="Each observation describes only the selected photo or video frame.",
                        **(dict(pool_sha256=pool) if hosted else {}))
        if reviewed_sha256!=identity:
            raise StaleRevision
        attempts=CreatorAttempts(self.projects)
        with self._operation(project_id,self.vision,"mixed-vision"):
            contract=attempts.reserve(project_id,revision,operation,identity,self.vision.identity,model,
                                      {"max_images":5,"detail":"low","count":len(images),
                                       **({"pool":pool,"batch":batch,"assets":list(dict.fromkeys(row["asset_id"] for row in use))}
                                          if batch is not None else {})},consent=consent)
            with attempts.dispatch(project_id,revision,operation,contract):
                with closing(mixed.connect()) as db:
                    if mixed._project(db,project_id)["revision"]!=revision or mixed._state(db,project_id)[0]!=version:
                        raise StaleRevision
                response=self.vision.analyse_batch(project_id,images)
                if not isinstance(response,dict) or list(response)!=[image.asset_id for image in images]:
                    raise StoryPlanError("Visual analysis returned unexpected image identities.")
                payload={"assets":[dict(asset_id=key,visible_summary=row["visible_summary"],
                                        observations=row["observations"]) for key,row in response.items()]}
                validated=validate_batch(payload,images,real_photos=True)
                rows=[dict(row,provider=self.vision.identity,visual=validated[image.asset_id]) for image,row in prepared]
                if batch is not None:
                    grouped={}
                    for row in rows:
                        grouped.setdefault(row["asset_id"],[]).append(row)
                    rows=[dict(group[0],frames=group,visual=dict(group[0]["visual"],
                                observations=list({canonical(observation):observation for row in group
                                    for observation in row["visual"]["observations"]}.values())))
                          for group in grouped.values()]
                mixed.save_visual_evidence(project_id,revision,version,rows)
        return mixed.get(project_id)

    def analyse(self, project_id, revision, asset_ids, *, preview=False, reviewed_sha256=None, consent=False):
        if self.preview_only and not preview:
            raise ProviderDisabled
        with self._operation(project_id, self.vision, "vision"):
            project = self.projects._current(project_id, revision)
            by_id = {row["asset_id"]: row for row in project["assets"]}
            if (not isinstance(asset_ids, list) or not 1 <= len(asset_ids) <= 5
                    or any(not isinstance(key, str) or key not in by_id for key in asset_ids)
                    or len(set(asset_ids)) != len(asset_ids)):
                raise StoryPlanError("Select one to five distinct uploaded photos from this project.")
            configuration = self._configuration()
            originals = {}
            with self._connect() as db, db:
                self._tables(db)
                cached = self._cached(db, project, configuration)
                for key in asset_ids:
                    row = db.execute("SELECT original FROM story_photos WHERE project_id=? AND asset_id=?",
                                     (project_id, key)).fetchone()
                    raw = row[0] if row else None
                    verify_original(raw, by_id[key]["sha256"])
                    originals[key] = raw
            missing = [key for key in asset_ids if by_id[key]["sha256"] not in cached]
            if preview and not missing:
                return dict(request_sha256=None,derivatives=[],model=MODEL)
            if missing:
                self.projects._current(project_id, revision)
                try:
                    images = [self.prepare_photo(project_id, f"image-{index}", originals[key],
                                                 "." + by_id[key]["kind"])
                              for index, key in enumerate(missing, 1)]
                    if any((image.project_id, image.asset_id, image.source_sha256) !=
                           (project_id, f"image-{index}", by_id[key]["sha256"])
                           for index, (key, image) in enumerate(zip(missing, images, strict=True), 1)):
                        raise StoryPlanError("A prepared image did not match the selected original.")
                    guarded=isinstance(self.vision,LiveVision) or reviewed_sha256 is not None
                    request_sha=None
                    if preview or guarded:
                        from backend.app.story_render import digest
                        wire,_,_=prepare_request(project_id,images,real_photos=True)
                        request_sha=digest(dict(project=project_id,revision=revision,provider=self.vision.identity,
                            wire_sha256=sha256(wire),assets=[(key,image.source_sha256,image.derivative_sha256)
                            for key,image in zip(missing,images,strict=True)]))
                    if preview:
                        return dict(request_sha256=request_sha,derivatives=[
                            dict(asset_id=key,source_sha256=image.source_sha256,
                                 derivative_sha256=image.derivative_sha256,preview=b64encode(image.png).decode("ascii"))
                            for key,image in zip(missing,images,strict=True)],model=MODEL)
                    dispatch=nullcontext()
                    if guarded:
                        if request_sha!=reviewed_sha256:
                            raise StoryPlanError("Review and confirm the exact photo analysis request.")
                        from backend.app.creator_attempts import CreatorAttempts
                        attempts=CreatorAttempts(self.projects)
                        contract=attempts.reserve(project_id,revision,"vision",request_sha,self.vision.identity,MODEL,
                            {"max_images":5,"count":len(images),"detail":"low"},consent=consent)
                        dispatch=attempts.dispatch(project_id,revision,"vision",contract)
                    with dispatch:
                        self.projects._current(project_id, revision)
                        response = self.vision.analyse_batch(project_id, images)
                        if not isinstance(response, dict) or list(response) != [image.asset_id for image in images]:
                            raise StoryPlanError("Invalid visual provider asset identities.")
                        payload = {"assets": [dict(asset_id=key, visible_summary=row["visible_summary"],
                                                   observations=row["observations"]) for key, row in response.items()]}
                        validated = validate_batch(payload, images, real_photos=True)
                        with self._connect() as db, db:
                            db.execute("BEGIN IMMEDIATE")
                            self._assert_revision(db, project_id, revision)
                            for key, image in zip(missing, images, strict=True):
                                checksum = by_id[key]["sha256"]
                                evidence = dict(validated[image.asset_id], derivative_sha256=image.derivative_sha256)
                                db.execute("INSERT OR IGNORE INTO creator_visual_cache VALUES (?, ?, ?, ?)",
                                           (project_id, checksum, configuration, canonical(evidence)))
                            cached = self._cached(db, project, configuration)
                except (StoryPlanError, StaleRevision):
                    raise
                except Exception:
                    raise StoryPlanError("Visual analysis failed. Existing evidence is still available.") from None
            self.projects._current(project_id, revision)
            return dict(revision=revision, provider=self.vision.identity, configuration=configuration,
                        cache_hits=len(asset_ids) - len(missing),
                        evidence={key: cached[by_id[key]["sha256"]] for key in asset_ids})

    def context(self, project_id, revision, asset_id, context, confirmed, context_generation):
        project = self.projects._current(project_id, revision)
        if (confirmed is not True or type(context_generation) is not int
                or not any(asset["asset_id"] == asset_id for asset in project["assets"])):
            raise StoryPlanError("Confirm context for a currently uploaded photo.")
        if context is not None:
            if (not isinstance(context, dict) or not context or not context.keys() <= {"description", "city"}):
                raise StoryPlanError("Supply an optional photo description or confirmed city.")
            context = {key: checked_text(value, key.capitalize(), 160 if key == "description" else 80)
                       for key, value in context.items()}
            context.update(source="user_confirmed", landmark_status="unverified")
        with self._connect() as db, db:
            self._tables(db)
            db.execute("BEGIN IMMEDIATE")
            self._assert_revision(db, project_id, revision)
            if self._context_snapshot(db, project_id)[0] != context_generation:
                raise StaleRevision
            old = db.execute("SELECT body FROM creator_photo_context WHERE project=? AND asset=?",
                             (project_id, asset_id)).fetchone()
            serialized = canonical(context) if context is not None else None
            if (old[0] if old else None) != serialized:
                if serialized is None:
                    db.execute("DELETE FROM creator_photo_context WHERE project=? AND asset=?", (project_id, asset_id))
                else:
                    db.execute("INSERT OR REPLACE INTO creator_photo_context VALUES (?, ?, ?)",
                               (project_id, asset_id, serialized))
                db.execute("""INSERT INTO creator_context_generation VALUES (?, 1)
                              ON CONFLICT(project) DO UPDATE SET generation=generation+1""", (project_id,))
            generation, _ = self._context_snapshot(db, project_id)
        return dict(revision=revision, context_generation=generation, asset_id=asset_id, context=context)

    @staticmethod
    def _context_snapshot(db, project_id):
        generation = db.execute("SELECT generation FROM creator_context_generation WHERE project=?", (project_id,)).fetchone()
        rows = db.execute("SELECT asset, body FROM creator_photo_context WHERE project=?", (project_id,))
        return generation[0] if generation else 0, {key: json.loads(body) for key, body in rows}

    def recommend(self, project_id, revision):
        project = self.projects._current(project_id, revision)
        if not project["plan"]:
            raise StoryPlanError("Generate a story draft before reviewing recommendations.")
        configuration = self._configuration()
        plan = StoryPlan.from_dict(project["plan"])
        with self._connect() as db, db:
            self._tables(db)
            db.execute("BEGIN")
            self._assert_revision(db, project_id, revision)
            cached = self._cached(db, project, configuration)
            generation, context = self._context_snapshot(db, project_id)
            evidence = {asset["asset_id"]: cached[asset["sha256"]] for asset in project["assets"]
                        if asset["sha256"] in cached}
            provider = FixtureCreatorVision({key: row["matching_signals"] for key, row in evidence.items()},
                                            configuration=configuration)
            provider.identity = self.vision.identity
            cache = VisualEvidenceCache()
            records = []
            for asset in project["assets"]:
                if asset["asset_id"] in evidence:
                    raw = db.execute("SELECT original FROM story_photos WHERE project_id=? AND asset_id=?",
                                     (project_id, asset["asset_id"])).fetchone()
                    records.append(cache.analyse(project_id, asset, raw[0] if raw else None, provider))
        verified = suggest_scene_assets(plan, revision, project["assets"], records, {})
        origins = project.get("intelligence_origin", {}).get("proposal", {}).get("scenes", [])
        intents = {f"scene-{i}": row["visual_intent"] for i, row in enumerate(origins, 1)}
        roles = {"closing": "close_story", "opening": "establish_context"}
        scenes = [dict(caption=scene.caption, visual_intent=intents.get(
            scene.scene_id, roles.get(scene.narrative_role, "illustrate_beat"))) for scene in plan.scenes]
        report = bridge_review(scenes, verified, evidence)
        active_context = {row["asset_id"]: context[row["asset_id"]] for row in project["assets"]
                          if row["asset_id"] in context}
        apply_review_safeguards(report, active_context, project["assets"])
        with self._connect() as db, db:
            db.execute("BEGIN")
            self._assert_revision(db, project_id, revision)
            if self._context_snapshot(db, project_id)[0] != generation:
                raise StaleRevision
        return dict(**report, project_id=project_id, revision=revision, context_generation=generation,
                    asset_hashes={row["asset_id"]: row["sha256"] for row in project["assets"]},
                    photo_context=active_context, visual_evidence=evidence, provider=self.vision.identity)


GENERIC = {"detail", "interior_space", "lighting"}
GENERIC_TERMS = {"indoor", "outdoor", "wide", "close-up", "centered", "warm light", "bright light", "low light",
                 "muted colors", "overcast"}


def apply_review_safeguards(report, context, assets):
    for scene in report["scenes"]:
        kept = []
        for item in scene["candidates"]:
            city = context.get(item["asset_id"], {}).get("city")
            status = location_compatibility(scene["caption"], city)
            if status == "conflicting":
                continue
            item["location_status"] = status
            item["establishes_location"] = False
            if (item["classification"] == "contextual" and set(item.get("shared_concepts", ())) <= GENERIC
                    and set(item.get("verified_evidence", {}).get("matched", ())) <= GENERIC_TERMS):
                item["classification"] = "atmospheric"
            kept.append(item)
        priority = {"direct": 0, "contextual": 1, "atmospheric": 2, "editorial": 3}
        scene["candidates"] = sorted(kept, key=lambda row: priority[row["classification"]])
        scene["outcome"] = "review_required" if kept else "no_suitable_asset"
    all_ids = {asset["asset_id"] for asset in assets}
    found = [scene["candidates"] for scene in report["scenes"] if scene["candidates"]]
    report["assets_without_top_recommendation"] = sorted(all_ids - {items[0]["asset_id"] for items in found})
    report["assets_without_any_recommendation"] = sorted(all_ids - {row["asset_id"] for items in found for row in items})
    report["unmatched_scenes"] = [scene["scene_id"] for scene in report["scenes"] if not scene["candidates"]]
