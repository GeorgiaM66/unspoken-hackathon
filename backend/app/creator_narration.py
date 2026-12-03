"""Offline Creator narration records bound to the existing engine contracts."""

import base64
import binascii
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import re
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from uuid import uuid4

from backend.app.alignment import (AlignmentResult, build_alignment, confirm_boundaries,
                                   review_evidence, reviewed_alignment_hash, review_readiness, set_audio_fidelity)
from backend.app import creator_attempts
from backend.app.composition import CompositionContext, text_sha256
from backend.app.composition_renderer import read_verified_wav
from backend.app.narration_intake import MAX_UPLOAD_BYTES, normalize_audio
from backend.app.narration import NarrationClaim, NarrationPlan, NarrationSegment, VoiceConfiguration
from backend.app.performance_direction import CONVERSATIONAL_V2, CREATOR_SPONTANEOUS, resolve
from backend.app.story_creation import ProjectNotFound, StaleRevision, canonical, require_compatible_assignments
from backend.app.story_render import check_approval, digest
from backend.app.storyplan import EvidenceReference, StoryPlanError

MAX_WAV_BODY = (MAX_UPLOAD_BYTES + 2) // 3 * 4 + 2048
FIELDS = {
    "draft": set(), "draft-translation": {"segments"},
    "approve-translation": {"confirmed", "script_sha256"}, "revise": {"segments"}, "approve": {"confirmed", "script_sha256"},
    "approve-final": {"confirmed", "script_sha256"}, "direction": {"direction_id", "instructions_sha256"},
    "audio": {"data", "authorized", "script_sha256", "audio_sha256"},
    "audio-stage": {"data", "authorized", "audio_sha256"},
    "audio-accept": {"pending_sha256", "script_sha256", "confirmed"},
    "speech-preview": set(), "alignment": set(), "alignment/auto": set(), "alignment/use": {"confirmed"}, "alignment/confirm": {"alignment_sha256", "boundaries", "fidelity"},
}


class CreatorNarrations:
    def __init__(self, projects):
        self.projects = projects
        self.speech_factory = None
        self.database = projects.database
        self.mixed_context = None
        self.root = Path(self.database).resolve().parent / "narration-audio"
        with self._transaction(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS creator_narration_records (
                seq INTEGER PRIMARY KEY, project TEXT NOT NULL, revision INTEGER NOT NULL,
                kind TEXT NOT NULL, sha TEXT NOT NULL UNIQUE, body TEXT NOT NULL)""")
            db.execute("""CREATE INDEX IF NOT EXISTS creator_narration_heads
                       ON creator_narration_records(project, kind, seq DESC)""")

    @contextmanager
    def _transaction(self, *, write=False):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _record(db, project, kind, body):
        seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM creator_narration_records").fetchone()[0]
        envelope = dict(version=1, seq=seq, project_id=project["project_id"], revision=project["revision"],
                        created_at=datetime.now(timezone.utc).isoformat(), kind=kind, **body)
        sha = digest(envelope)
        db.execute("INSERT INTO creator_narration_records VALUES (?,?,?,?,?,?)",
                   (seq, project["project_id"], project["revision"], kind, sha, canonical(envelope)))
        return dict(envelope, sha256=sha)

    @staticmethod
    def _head(db, pid, kind):
        row = db.execute("""SELECT sha,body FROM creator_narration_records
                             WHERE project=? AND kind=? ORDER BY seq DESC LIMIT 1""", (pid, kind)).fetchone()
        return dict(json.loads(row[1]), sha256=row[0]) if row else None

    def _load(self, db, pid):
        stored = db.execute("""SELECT body FROM projects LEFT JOIN project_details ON id=project_id
                                WHERE id=? AND COALESCE(deleted,0)=0""", (pid,)).fetchone()
        if not stored:
            raise ProjectNotFound
        project = json.loads(stored[0])
        story = project.get("approval")
        anchor = None
        if story and story.get("scope") == "story_only":
            row = db.execute("SELECT body FROM story_approvals WHERE project_id=? AND revision=?",
                             (pid, story["draft_revision"])).fetchone()
            evidence_sha = digest(project["evidence"])
            if row and story["evidence_sha256"] == evidence_sha:
                archive = json.loads(row[0])
                if (archive.get("approval"), archive.get("plan"), archive.get("evidence")) == (
                        story, project["plan"], project["evidence"]):
                    anchor = digest(dict(approval=story, plan=project["plan"], evidence=project["evidence"]))
        media = context_input = None
        if anchor:
            try:
                receipt, plan, manifest = check_approval(project)
                require_compatible_assignments(db, project)
                row = db.execute("SELECT body FROM story_approvals WHERE project_id=? AND revision=?",
                                 (pid, receipt["draft_revision"])).fetchone()
                if row and json.loads(row[0]).get("approval") == receipt:
                    media, context_input = digest(receipt), (plan, manifest)
            except (StoryPlanError, StaleRevision):
                pass
        story_only = False
        if anchor and not context_input and self.mixed_context:
            mixed = self.mixed_context(db,project)
            if mixed:
                media,context_input = mixed
                story_only = True
        draft = self._head(db, pid, "script")
        draft = draft if draft and draft["story_sha256"] == anchor else None
        direction = self._head(db, pid, "direction")
        direction = direction if direction and draft and direction["script_sha256"] == draft["sha256"] else None
        audio = self._head(db, pid, "audio")
        audio = audio if audio and direction and audio["direction_sha256"] == direction["sha256"] else None
        alignment = self._head(db, pid, "alignment")
        alignment = alignment if (alignment and audio and media and alignment["audio_sha256"] == audio["sha256"]
                                  and alignment["media_sha256"] == media) else None
        evidence = [item for item in project.get("evidence", []) if item["source"] == "user_text"
                    and item.get("asset_id") is None and item["reference_id"].startswith("story-")]
        pending_audio = self._head(db, pid, "pending-audio")
        if not anchor or not pending_audio or pending_audio.get("story_sha256")!=anchor or not pending_audio.get("wav_sha256"):
            pending_audio = None
        state = dict(revision=project["revision"], story_sha256=anchor, media_sha256=media,
                     evidence=evidence, script=draft, direction=direction, audio=audio, alignment=alignment)
        if story_only:
            state["story_only_alignment"] = True
        if pending_audio:
            state["pending_audio"] = pending_audio
        state["state_sha256"] = digest(state)
        state["available_direction"] = (CREATOR_SPONTANEOUS if story_only else CONVERSATIONAL_V2).record()
        choice = self._head(db, pid, "voice-choice")
        state["preferred_voice"] = ((choice or {}).get("voice")
                                    or ((audio or {}).get("generation") or {}).get("voice")
                                    or project.get("voice_default") or "marin")
        return project, context_input, state

    def choose_voice(self, pid, revision, voice):
        if voice not in ("coral", "cedar", "marin"):
            raise StoryPlanError("Choose an available voice.")
        with self._transaction(write=True) as db:
            project, _, state = self._load(db, pid)
            if type(revision) is not int or revision != project["revision"]:
                raise StaleRevision
            if state["preferred_voice"] != voice:
                self._record(db, project, "voice-choice", {"voice": voice})
            return self._load(db,pid)[2]

    def get(self, pid):
        with self._transaction() as db:
            return self._load(db, pid)[2]

    def _wav_path(self, pid, audio):
        return self.root / pid / (audio["wav_sha256"] + ".wav")

    def _wav(self, pid, audio):
        try:
            return read_verified_wav(self._wav_path(pid, audio), audio["wav_sha256"], audio["samples"])
        except (OSError, StoryPlanError):
            raise StoryPlanError("The authorized WAV is missing or has changed. Attach it again.") from None

    def read_audio(self, pid, identity):
        with self._transaction() as db:
            audio = self._load(db, pid)[2]["audio"]
            if not audio or audio["sha256"] != identity:
                audio = self._load(db, pid)[2].get("pending_audio")
            if not audio or audio["sha256"] != identity:
                raise ProjectNotFound
            return self._wav(pid, audio)

    def _store_audio(self, pid, fields, draft=None, direction=None):
        if fields["authorized"] is not True or (draft and fields["script_sha256"] != draft["sha256"]):
            raise StoryPlanError("Authorize this local recording for the exact approved script.")
        encoded = fields["data"]
        if not isinstance(encoded,str) or len(encoded) > (MAX_UPLOAD_BYTES+2)//3*4:
            raise StoryPlanError("Choose WAV, MP3 or M4A audio of at most 32 MiB.")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, TypeError, ValueError):
            raise StoryPlanError("The recording upload was invalid. Select it again.") from None
        source_sha = hashlib.sha256(raw).hexdigest()
        if source_sha != fields["audio_sha256"]:
            raise StoryPlanError("The audio checksum did not match the submitted file.")
        normalized,info = normalize_audio(raw)
        if normalized != raw:
            self._save_audio_bytes(self.root / pid / (source_sha + ".original"), raw)
        return self._record_normalized_audio(pid,draft,direction,normalized,info,source_sha,
                                             origin="user_authorized_local_wav" if normalized==raw
                                             else "user_authorized_recording")

    @staticmethod
    def _save_audio_bytes(final, raw):
        final.parent.mkdir(parents=True, exist_ok=True)
        if not final.exists():
            with NamedTemporaryFile(dir=final.parent, delete=False) as file:
                temp=Path(file.name)
                try:
                    file.write(raw)
                except BaseException:
                    file.close()
                    temp.unlink(missing_ok=True)
                    raise
            try:
                try:
                    os.link(temp,final)
                except FileExistsError:
                    pass
            finally:
                temp.unlink(missing_ok=True)
        with final.open("rb") as stored:
            if hashlib.file_digest(stored,"sha256").digest()!=hashlib.sha256(raw).digest():
                raise StoryPlanError("Stored narration bytes do not match their digest.")

    def _record_normalized_audio(self,pid,draft,direction,normalized,info,source_sha,*,origin):
        sha=hashlib.sha256(normalized).hexdigest()
        body = dict(direction_sha256=direction["sha256"] if direction else None,
                    script_sha256=draft["sha256"] if draft else None, wav_sha256=sha,
                    samples=info["frames"], channels=info["channels"], sample_rate=48000,
                    sample_width_bytes=2, origin=origin, source_audio_sha256=source_sha)
        final = self._wav_path(pid, body)
        self._save_audio_bytes(final,normalized)
        self._wav(pid, body)
        return body

    def attach_generated_audio(self,pid,revision,script_sha,direction_sha,raw,*,authorized,generation):
        if authorized is not True or not isinstance(generation,dict) or set(generation)!={"model","voice","wav_sha256"}:
            raise StoryPlanError("Supply authorized generation provenance for the current script.")
        source_sha=hashlib.sha256(raw).hexdigest()
        if generation["wav_sha256"]!=source_sha or any(
                not isinstance(generation[k],str) or not 1<=len(generation[k])<=100 for k in ("model","voice")):
            raise StoryPlanError("Generated audio does not match its provenance.")
        normalized,info=normalize_audio(raw)
        with self._transaction(write=True) as db:
            project,_,state=self._load(db,pid)
            script,direction=state["script"],state["direction"]
            if (project["revision"]!=revision or not script or not direction or
                    script["sha256"]!=script_sha or direction["sha256"]!=direction_sha
                    or not script["plan"].get("approval_scope")):
                raise StaleRevision
            body=self._record_normalized_audio(pid,script,direction,normalized,info,source_sha,origin="authorized_ai_voice")
            self._record(db,project,"audio",dict(body,generation=generation))
            return self._load(db,pid)[2]

    def _speech_request(self,state,manifest,*,voice=None):
        from backend.app.tts import speech_payload
        script,direction=state["script"],state["direction"]
        if not script or not direction or not state.get("story_only_alignment"):
            raise StoryPlanError("Approve narration and its performance direction before preparing AI Voice.")
        preset=direction["preset"]
        model="gpt-4o-mini-tts-2025-12-15"
        narration=NarrationPlan.from_dict(script["plan"])
        narration.validate(manifest,for_export=True,scope=narration.approval_scope or "technical_test")
        body=speech_payload(narration,manifest,model=model,expected_text_sha256=script["text_sha256"],
                            direction_id=preset["id"],expected_instructions_sha256=preset["instructions_sha256"],voice=voice)
        return (dict(model=model,voice=body["voice"],dispatch_enabled=self.speech_factory is not None,
                    sha256=hashlib.sha256(json.dumps(body,ensure_ascii=False).encode()).hexdigest(),
                    input_characters=len(body["input"])),narration,preset)

    def speech(self,pid,fields,*,dispatch=False,recovery=False):
        if recovery and (not dispatch or fields.get("recovery_authorized") is not True):
            raise StoryPlanError("Explicitly authorize the reviewed one-time Speech recovery.")
        if dispatch and self.speech_factory is None:
            raise StoryPlanError("AI Voice is unavailable in this review. Use My Voice or No Voice.")
        if fields["confirmed"] is not True or (dispatch and fields["billing_authorized"] is not True):
            raise StoryPlanError("Confirm the reviewed transcript and provider usage before dispatch.")
        with self._transaction() as db:
            project,source,state=self._load(db,pid)
            if (project["revision"],state["state_sha256"])!=(fields["revision"],fields["state_sha256"]):
                raise StaleRevision
            if not source:
                raise StoryPlanError("Approve a story before preparing AI Voice.")
            _,manifest=source
            preview,narration,preset=self._speech_request(state,manifest,voice=fields.get("voice"))
        if fields["reviewed_sha256"]!=preview["sha256"]:
            raise StaleRevision
        revision=fields["revision"]
        operation=creator_attempts.SPEECH_RECOVERY if recovery else "speech"
        attempts=creator_attempts.CreatorAttempts(self.projects)
        contract=attempts.reserve(pid,revision,operation,preview["sha256"],"openai",preview["model"],
            {"voice":preview["voice"],"format":"mp3","speed":1,"input_characters":preview["input_characters"]},consent=True)
        if not dispatch:
            return dict(request_sha256=preview["sha256"],status="reserved",dispatch_enabled=preview["dispatch_enabled"])
        script,direction=state["script"],state["direction"]
        with attempts.dispatch(pid,revision,operation,contract):
            current=self.get(pid)
            if current["state_sha256"]!=state["state_sha256"]:
                raise StaleRevision
            try:
                provider=self.speech_factory(model=preview["model"])
                response=provider.synthesize(narration,manifest,expected_text_sha256=script["text_sha256"],
                            external_consent=True,billing_authorized=True,direction_id=preset["id"],
                            expected_instructions_sha256=preset["instructions_sha256"],
                            **({"voice":fields["voice"]} if "voice" in fields else {}))
                normalized,info=normalize_audio(response.body)
                if info["frames"]>60*info["sample_rate"]:
                    raise StoryPlanError("AI narration exceeded the supported 60-second film limit.")
                return self.attach_generated_audio(pid,revision,script["sha256"],direction["sha256"],normalized,
                    authorized=True,generation=dict(model=preview["model"],voice=preview["voice"],
                    wav_sha256=hashlib.sha256(normalized).hexdigest()))
            except StaleRevision:
                raise
            except Exception:
                raise StoryPlanError("AI Voice did not produce a usable recording. Choose My Voice or No Voice. This request cannot be retried.") from None

    @staticmethod
    def _plan(pid, rows, evidence, previous=None, *, translated=False):
        by_id = {item["reference_id"]: item for item in evidence}
        if not isinstance(rows, list) or not 1 <= len(rows) <= 8:
            raise StoryPlanError("Use one to eight narration paragraphs.")
        used = []
        segments = []
        for index, group in enumerate(rows):
            if not isinstance(group, list) or not group:
                raise StoryPlanError("Each paragraph needs at least one cited statement.")
            claims = []
            for row in group:
                if (not isinstance(row, dict) or row.keys() != {"reference_id", "text"}
                        or not isinstance(row["reference_id"], str) or not isinstance(row["text"], str)):
                    raise StoryPlanError("Each statement needs its exact text and source citation.")
                source = by_id.get(row["reference_id"])
                if not source or source["reference_id"] in used or (not translated and row["text"].strip() != source["text"].strip()):
                    raise StoryPlanError("Use exact, distinct statements from your original story evidence.")
                if translated and (not row["text"].strip() or len(row["text"])>400
                                   or re.search(r"[\u3400-\u9fff]", row["text"])):
                    raise StoryPlanError("Provide bounded English text for each cited statement.")
                used.append(source["reference_id"])
                claims.append(NarrationClaim("claim-" + source["reference_id"], row["text"].strip(),
                                             "internal_emotion" if source["kind"] == "internal_emotion" else "fact",
                                             (EvidenceReference("user_text", source["reference_id"]),)))
            segments.append(NarrationSegment(f"segment-{index + 1}", index, tuple(claims)))
        if used != [key for key in by_id if key in used]:
            raise StoryPlanError("Keep narration statements in their original story order.")
        if translated and used != list(by_id):
            raise StoryPlanError("Include each original statement in the English narration review.")
        return NarrationPlan(previous.narration_id if previous else uuid4().hex, pid, "Personal narration",
                             tuple(segments), version=previous.version + 1 if previous else 1)

    def act(self, pid, action, fields):
        if fields.keys() not in ({"revision", "state_sha256", *FIELDS[action]},
                                 {"revision", "state_sha256", "voice"} if action=="speech-preview" else set()):
            raise StoryPlanError("Submit the current narration revision and action fields.")
        with self._transaction(write=True) as db:
            project, source, state = self._load(db, pid)
            if type(fields["revision"]) is not int or (fields["revision"], fields["state_sha256"]) != (
                    state["revision"], state["state_sha256"]):
                raise StaleRevision
            if not state["story_sha256"] or not source:
                raise StoryPlanError("Approve the current story and photo assignments before working on narration.")
            plan, manifest = source
            script, direction, audio, alignment = (state[key] for key in ("script", "direction", "audio", "alignment"))
            narration = NarrationPlan.from_dict(script["plan"]) if script else None
            if action == "audio-stage":
                if not state.get("story_only_alignment"):
                    raise StoryPlanError("Approve the story and add a memory before uploading your recording.")
                body = self._store_audio(pid, fields)
                self._record(db, project, "pending-audio", dict(body, story_sha256=state["story_sha256"]))
                return self._load(db, pid)[2]
            if action == "audio-accept":
                pending = state.get("pending_audio")
                if (fields["confirmed"] is not True or not pending or not script
                        or fields["pending_sha256"] != pending["sha256"] or fields["script_sha256"] != script["sha256"]):
                    raise StoryPlanError("Listen to your upload and confirm it matches the approved narration.")
                narration.validate(manifest, for_export=True, scope=narration.approval_scope or "technical_test")
                if not direction:
                    direction = self._record(db, project, "direction",
                                             dict(script_sha256=script["sha256"], preset=state["available_direction"]))
                self._wav(pid, pending)
                keys = ("wav_sha256", "samples", "channels", "sample_rate", "sample_width_bytes", "origin", "source_audio_sha256")
                body = {key: pending[key] for key in keys}
                self._record(db, project, "audio", dict(body, script_sha256=script["sha256"], direction_sha256=direction["sha256"]))
                self._record(db, project, "pending-audio", {})
                return self._load(db, pid)[2]
            if action in ("draft", "revise", "approve", "approve-final", "draft-translation", "approve-translation"):
                if action == "draft":
                    if script:
                        raise StoryPlanError("This story already has a narration draft.")
                    items = [dict(reference_id=e["reference_id"], text=e["text"]) for e in state["evidence"]]
                    rows = [items[index:index + 2] for index in range(0, len(items), 2)]
                    narration = self._plan(pid, rows, state["evidence"])
                    if state.get("story_only_alignment"):
                        narration=replace(narration,voice=VoiceConfiguration("marin","natural"))
                elif action == "draft-translation" and state.get("story_only_alignment"):
                    narration = self._plan(pid, fields["segments"], state["evidence"], narration, translated=True)
                    narration = replace(narration,voice=VoiceConfiguration("marin","natural"))
                    for segment in narration.segments:
                        for claim in segment.claims:
                            claim._records(manifest)
                    if not re.search(r"\b(I|my|me)\b", narration.text, re.I):
                        raise StoryPlanError("Use a first-person English narration.")
                elif (action == "approve-translation" and narration and script.get("translated")
                      and fields["confirmed"] is True and fields["script_sha256"] == script["sha256"]):
                    if narration.approval_scope=="final":
                        return state
                    segments=tuple(replace(segment,claims=tuple(claim.confirm_grounding(manifest) for claim in segment.claims))
                                   for segment in narration.segments)
                    narration=replace(narration,segments=segments).approve(manifest,scope="final")
                elif action == "revise" and narration and not script.get("translated"):
                    narration = self._plan(pid, fields["segments"], state["evidence"], narration)
                elif action in ("approve", "approve-final") and narration and fields["confirmed"] is True and fields["script_sha256"] == script["sha256"]:
                    scope="final" if action=="approve-final" else "technical_test"
                    if narration.approval_scope in (scope,"final"):
                        return state
                    narration = narration.approve(manifest,scope=scope)
                else:
                    raise StoryPlanError("Review and explicitly approve the current narration draft.")
                if action != "draft-translation":
                    narration.validate(manifest)
                self._record(db, project, "script", dict(story_sha256=state["story_sha256"], plan=asdict(narration),
                                                         text_sha256=text_sha256(narration.text),
                                                         **({"translated":True} if action in ("draft-translation","approve-translation") or (script or {}).get("translated") else {})))
            else:
                if not narration:
                    raise StoryPlanError("Approve the narration script first.")
                narration.validate(manifest, for_export=True, scope=narration.approval_scope or "technical_test")
                if action == "speech-preview":
                    preview, _, _ = self._speech_request(state, manifest, voice=fields.get("voice"))
                    status = creator_attempts.attempt_status
                    extra = {}
                    incident = creator_attempts.RECOVERY_INCIDENT
                    if (pid, project["revision"], preview["sha256"]) == (incident[0], incident[1], incident[3]):
                        extra["recovery_attempt_status"] = status(self.database,pid,project["revision"],
                                                                  creator_attempts.SPEECH_RECOVERY)
                    return dict(state,speech_preview=dict(preview,
                        attempt_status=status(self.database,pid,project["revision"],"speech"), **extra))
                if action == "direction":
                    available=state["available_direction"]
                    if (fields["direction_id"],fields["instructions_sha256"])!=(available["id"],available["instructions_sha256"]):
                        raise StoryPlanError("Choose the current reviewed performance direction.")
                    selected = resolve(fields["direction_id"], fields["instructions_sha256"]).record()
                    if direction and direction["preset"] == selected:
                        return state
                    self._record(db, project, "direction", dict(script_sha256=script["sha256"], preset=selected))
                elif action == "audio" and direction:
                    body = self._store_audio(pid, fields, script, direction)
                    if audio and all(audio.get(k)==body[k] for k in ("wav_sha256","source_audio_sha256","origin")):
                        return state
                    self._record(db, project, "audio", body)
                elif action.startswith("alignment") and audio and direction:
                    context = CompositionContext(plan, manifest, narration, audio["wav_sha256"], audio["samples"],
                                                 audio["sha256"], direction["preset"]["instructions_sha256"],
                                                 story_only_alignment=state.get("story_only_alignment",False))
                    automatic = None
                    automatic_failure = None
                    if action in ("alignment/auto", "alignment/use") and state.get("story_only_alignment"):
                        from backend.app.creator_mixed import automatic_caption_timing
                        self._wav(pid, audio)
                        result = AlignmentResult.from_dict(alignment["result"]) if alignment else build_alignment(context, self._wav_path(pid,audio))
                        if action == "alignment/auto" and any(b.confirmation for b in result.boundaries):
                            previous = result
                            result = build_alignment(context, self._wav_path(pid, audio))
                            if previous.audio_fidelity_status == "user_verified":
                                result = replace(result, audio_fidelity_status=previous.audio_fidelity_status,
                                                 fidelity_record=previous.fidelity_record)
                        if action == "alignment/use":
                            if fields["confirmed"] is not True:
                                raise StoryPlanError("Listen to the full recording and confirm it matches the script.")
                            result=set_audio_fidelity(result,context,"user_verified")
                        try:
                            automatic,timing=automatic_caption_timing(result,context,measure_layout=True)
                        except StoryPlanError:
                            if action != "alignment/use":
                                raise
                            automatic_failure = (
                                "We could not fit readable captions close enough to the spoken phrases. "
                                "Keep this recording and review timing in Fine-tune your captions."
                            )
                    elif action == "alignment":
                        self._wav(pid, audio)
                        result = build_alignment(context, self._wav_path(pid, audio))
                    elif (alignment and fields["alignment_sha256"] == alignment["sha256"]
                          and fields["fidelity"] in ("user_verified", "mismatch_found")
                          and isinstance(fields["boundaries"], list)):
                        self._wav(pid, audio)
                        result = AlignmentResult.from_dict(alignment["result"])
                        if result.boundaries:
                            result = confirm_boundaries(result, context, fields["boundaries"])
                        elif fields["boundaries"]:
                            raise StoryPlanError("There are no interior timing boundaries.")
                        result = set_audio_fidelity(result, context, fields["fidelity"])
                        if not result.boundaries and state.get("story_only_alignment") and fields["fidelity"]=="user_verified":
                            from backend.app.creator_mixed import automatic_caption_timing
                            automatic,timing=automatic_caption_timing(result,context,measure_layout=True)
                    else:
                        raise StoryPlanError("Review the current timing and confirm audio fidelity explicitly.")
                    if result.alignment_review_status == "user_confirmed" and result.audio_fidelity_status == "user_verified":
                        context = replace(context, timing_method="reviewed_alignment_v1",
                                          alignment_sha256=reviewed_alignment_hash(result))
                        timing = review_evidence(result, context)
                        if state.get("story_only_alignment"):
                            from backend.app.creator_mixed import MAX_FILM_FRAMES, check_mixed_caption_bounds, phrase_caption_track
                            setting = db.execute("SELECT duration_limit FROM creator_mixed_film_settings WHERE project=?",
                                                 (pid,)).fetchone()
                            limit = setting[0] if setting else "auto"
                            maximum = MAX_FILM_FRAMES if limit == "auto" else int(limit) * 30
                            spoken = (context.audio_samples + 1599) // 1600
                            frames = max(spoken, min(maximum, spoken + 18))
                            try:
                                check_mixed_caption_bounds(phrase_caption_track(context, timing, frames))
                            except StoryPlanError:
                                raise StoryPlanError(
                                    "This adjustment leaves too little time to read a caption near the spoken words. "
                                    "Move the boundary closer to its original position and try again."
                                ) from None
                    readiness=review_readiness(result,context)
                    if automatic:
                        readiness=dict(alignment_review_status="automatic",alignment_sha256=timing.alignment_sha256,
                                       audio_fidelity_status=result.audio_fidelity_status,
                                       blockers=[] if result.audio_fidelity_status=="user_verified" else ["FIDELITY_UNVERIFIED"])
                    self._record(db, project, "alignment", dict(audio_sha256=audio["sha256"],
                        media_sha256=state["media_sha256"], sources=asdict(context.binding()),
                        result=result.to_dict(), readiness=readiness,
                        **({"automatic":automatic} if automatic else {}),
                        **({"automatic_failure":automatic_failure} if automatic_failure else {})))
                else:
                    raise StoryPlanError("Review performance direction and attach an authorized WAV first.")
            return self._load(db, pid)[2]
