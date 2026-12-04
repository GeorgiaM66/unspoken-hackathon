"""Loopback-only Creator API. Run from the repository root with python -m."""

import argparse
import hmac
import os
import sqlite3
from contextlib import closing
from threading import Lock
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

from backend.app.creator_ai_workflow import CreatorAIWorkflow, LiveStory, LiveVision, ProviderBusy, ProviderDisabled
from backend.app.creator_audio_chat import CreatorSpeech, RESERVE_MICRO
from backend.app.composition_renderer import read_verified_wav
from backend.app.creator_narration import CreatorNarrations, FIELDS as NARRATION_FIELDS, MAX_WAV_BODY
from backend.app.creator_reference import CreatorReferences
from backend.app.creator_music import CreatorMusic
from backend.app.story_creation import ProjectNotFound, StaleRevision, StoryProjects
from backend.app.story_photos import MAX_UPLOAD_BODY, UploadError
from backend.app.story_render import StoryRenders
from backend.app.storyplan import StoryPlanError

def load_private_voice_previews(manifest):
    manifest_path = Path(manifest).resolve()
    previews = {}
    for row in json.loads(manifest_path.read_bytes())["voices"]:
        if row["publication_clearance"] not in ("pending","hosted_only") or row["direction"] != "natural" or row["voice"] not in ("coral","cedar","marin"):
            raise ValueError("The local audition manifest has an unsupported entry.")
        path = (manifest_path.parent / row["file"]).resolve()
        if not path.is_relative_to(manifest_path.parent) or path.suffix.lower() != ".wav":
            raise ValueError("Voice audition files must be WAV files inside the private review directory.")
        info = (path,row["sha256"],row["frames"])
        read_verified_wav(*info)
        previews[row["voice"]] = info
    return previews

def make_server(projects, port=8765, frontend_ports=(5173, 4173), *, renders=None, ai=None, pacing=None,
                soundtrack_catalog=None, narrated_render=False, mixed_media=False, speech_factory=None, reviewed_request=None, release_hash=None, audio_chat_provider=None, private_voice_previews=None, revocation_file=None, hosted_judge=False, hosted_showcases=None):
    hosted_ai = getattr(projects, "hosted_dispatch", None) if hosted_judge and release_hash else None
    hosted_live = hosted_ai is not None and hosted_ai.mode != "off"
    formal_policy = hosted_ai.policy if hosted_live else None
    speech_limits = (dict(user_cap=formal_policy.local_speech_limit * RESERVE_MICRO,
                          total_cap=formal_policy.local_speech_limit * RESERVE_MICRO,
                          count_cap=formal_policy.local_speech_limit)
                     if formal_policy else dict(user_cap=165_000 if hosted_live else 110_000))
    workspace_projects = formal_policy.saved_projects if formal_policy else 8
    narrations = CreatorNarrations(projects)
    narrations.speech_factory = speech_factory
    if audio_chat_provider is not None and not hosted_live and (release_hash is None or reviewed_request is None or reviewed_request[0]!="audio-chat"):
        raise ValueError("Audio Chat requires controlled access and an exact reviewed request pin.")
    if release_hash is not None:
        if not re.fullmatch(r"[a-f0-9]{64}",release_hash) or pacing or speech_factory:
            raise ValueError("Controlled Creator needs an isolated, provider-off configuration.")
        with closing(sqlite3.connect(projects.database)) as db,db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS creator_release_owner (owner TEXT PRIMARY KEY)")
            row=db.execute("SELECT owner FROM creator_release_owner").fetchone()
            if row is None:
                if db.execute("SELECT 1 FROM projects LIMIT 1").fetchone():
                    raise ValueError("Controlled Creator cannot adopt an existing project database.")
                db.execute("INSERT INTO creator_release_owner VALUES (?)",(release_hash,))
            elif row[0]!=release_hash:
                raise ValueError("Controlled Creator database belongs to another principal.")
    speech=CreatorSpeech(narrations,release_hash or "local-creator",audio_chat_provider,
                        **speech_limits)
    previews = private_voice_previews or {}
    if previews and release_hash is not None and audio_chat_provider is not None and not hosted_live:
        raise ValueError("This workspace can only use private voice samples in provider-off mode.")
    release_write=Lock()
    release_review=Lock()
    references = CreatorReferences(projects)
    music = CreatorMusic(projects, soundtrack_catalog)
    if renders is None:
        renders = StoryRenders(projects, projects.database.parent / "renders")
    if narrated_render:
        from backend.app.creator_advanced_render import CreatorAdvancedRenders
        renders.advanced = CreatorAdvancedRenders(narrations,music,references)
    mixed = None
    if mixed_media:
        references.include_typography = True
        from backend.app.creator_mixed import MixedCreator
        mixed = MixedCreator(projects, music, references, narrations, renders.advanced)
        renders.advanced = mixed
    if ai is None:
        ai = CreatorAIWorkflow(projects)
    def require_reviewed_request(operation, pid, body):
        if hosted_live:
            operation = "speech" if operation == "audio-chat" else operation
            candidates = (operation, "story-recovery") if operation == "story" else (operation,)
            if not any(hosted_ai.has_issued(candidate, pid, body.get("revision"), body.get("reviewed_sha256"))
                       for candidate in candidates):
                raise StoryPlanError("Prepare and approve the exact current hosted AI request.")
            return
        if reviewed_request is not None and reviewed_request != (
                operation,pid,body.get("revision"),body.get("reviewed_sha256")):
            raise StoryPlanError("This server is limited to the separately authorized request.")

    def library_summary(db, project):
        summary = renders.library_summary(db, project)
        if (project["revision"] == 0 and not project["story"] and not project["plan"]
                and not project["assets"] and not summary.get("photo_count") and not summary.get("video_count")
                and not summary.get("historical_films")):
            pid = project["project_id"]
            summary["empty_shell"] = not (references._state(db, pid)["asset"] or music._state(db, pid)["choice"])
        return summary

    allowed_origins = {f"http://{host}:{port}" for host in ("127.0.0.1", "localhost")
                       for port in frontend_ports}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, payload):
            self.send_content(status, "application/json", json.dumps(payload).encode())

        def send_content(self, status, content_type, content, headers=()):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Length", str(len(content)))
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(content)

        def is_local(self):
            return bool(re.fullmatch(r"(127\.0\.0\.1|localhost):[0-9]{1,5}", self.headers.get("Host", "")))

        def controlled_access(self):
            if release_hash is None:
                return True
            path=urlsplit(self.path).path
            if not self.is_local() or not (path=="/api/story-projects" or path.startswith("/api/story-projects/")):
                self.reply(404,{"error":"Route unavailable."})
                return False
            if revocation_file is not None and revocation_file.exists():
                self.reply(403,{"error":"This workspace has been revoked."})
                return False
            auth=self.headers.get("Authorization","")
            if not auth.startswith("Basic ") or not hmac.compare_digest(hashlib.sha256(auth.encode()).hexdigest(),release_hash):
                self.send_content(401,"application/json",b'{"error":"Sign in to your Creator workspace."}',
                                  (("WWW-Authenticate",'Basic realm="Creator"'),))
                return False
            return True

        def do_GET(self):
            if not self.controlled_access():
                return
            showcase = re.fullmatch(r"/api/story-projects/showcase/([abc])",urlsplit(self.path).path)
            if showcase:
                entry = (hosted_showcases or {}).get(showcase[1]) if hosted_judge and release_hash is not None else None
                try:
                    if entry is None:
                        raise ProjectNotFound
                    path, checksum = entry
                    if path.stat().st_size>32_000_000:
                        raise ProjectNotFound
                    raw = path.read_bytes()
                    if len(raw)>32_000_000 or hashlib.sha256(raw).hexdigest()!=checksum:
                        raise ProjectNotFound
                    self.send_video(raw)
                except (OSError,ProjectNotFound):
                    self.reply(404,{"error":"Showcase unavailable."})
                return
            preview = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/narration/voice-preview/(coral|cedar|marin)",
                                   urlsplit(self.path).path)
            if preview and self.is_local():
                try:
                    projects.get(preview[1])
                    if preview[2] not in previews:
                        raise ProjectNotFound
                    self.send_video(read_verified_wav(*previews[preview[2]]),content_type="audio/wav")
                except (OSError,StoryPlanError,ProjectNotFound):
                    self.reply(404,{"error":"Voice sample unavailable."})
                return
            if self.is_local():
                candidate=re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/narration/audio-chat/([a-f0-9]{64})(/audio)?",
                                       urlsplit(self.path).path)
                if candidate:
                    pid,sha,audio=candidate.groups()
                    try:
                        body=speech.candidate(pid,sha)
                        if audio:
                            self.send_video(narrations._wav(pid,body),content_type="audio/wav")
                        else:
                            self.reply(200,dict(transcript=body["transcript"],voice=body["generation"]["voice"],
                                                seconds=body["samples"]/body["sample_rate"],request_sha256=sha))
                    except (StoryPlanError,ProjectNotFound):
                        self.reply(404,{"error":"Recording unavailable."})
                    return
            if self.is_local() and self.path == "/api/story-projects":
                renders.recover_interrupted()
                self.reply(200, {"projects": projects.list_projects(library_summary)})
                return
            history_voice = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/mixed/history/([a-f0-9]{32})/voice",urlsplit(self.path).path)
            if self.is_local() and mixed and history_voice:
                try:
                    self.send_video(mixed.historical_voice(*history_voice.groups()),content_type="audio/wav")
                except (ProjectNotFound,StoryPlanError,OSError):
                    self.reply(404,{"error":"Voiceover unavailable."})
                return
            shots = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/mixed/history/([a-f0-9]{32})/shots",urlsplit(self.path).path)
            if self.is_local() and mixed and shots:
                try:
                    self.reply(200,mixed.rendered_shots(renders,*shots.groups()))
                except ProjectNotFound:
                    self.reply(404,{"error":"The verified film is unavailable."})
                return
            poster = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/mixed/history/([a-f0-9]{32})/thumbnail",urlsplit(self.path).path)
            if self.is_local() and mixed and poster:
                try:
                    self.send_content(200,"image/jpeg",mixed.film_thumbnail(renders,*poster.groups()))
                except ProjectNotFound:
                    self.reply(404,{"error":"Film preview unavailable."})
                return
            history = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/mixed/history/([a-f0-9]{32})(/download)?",urlsplit(self.path).path)
            if self.is_local() and mixed and history:
                try:
                    self.send_video(mixed.historical(renders,history[1],history[2]),download=bool(history[3]))
                except ProjectNotFound:
                    self.reply(404,{"error":"The previous film is unavailable."})
                return
            media = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/mixed(?:/((?:photo|video)-[a-f0-9]{64})(/clip)?)?", self.path)
            if self.is_local() and mixed and media:
                try:
                    if media[3]:
                        with mixed.clip(media[1],media[2]) as (source, length, mime):
                            self.send_video(source, length=length, content_type=mime)
                    elif media[2]:
                        self.send_content(200, "image/png", mixed.preview(media[1], media[2]))
                    else:
                        self.reply(200, mixed.get(media[1]))
                except ProjectNotFound:
                    self.reply(404, {"error":"The project or selected media is unavailable."})
                return
            narration = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/narration(?:/audio/([a-f0-9]{64}))?", urlsplit(self.path).path)
            reference = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/reference", self.path)
            soundtrack = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/music(?:/(preview|library|waveform)/([a-f0-9]{64}))?", urlsplit(self.path).path)
            if self.is_local() and soundtrack:
                try:
                    if soundtrack[2]:
                        if soundtrack[2] == "waveform":
                            self.reply(200, {"peaks": music.waveform(soundtrack[1], soundtrack[3])})
                        else:
                            audio, mime = music.listening(soundtrack[1], soundtrack[3], library=soundtrack[2]=="library")
                            self.send_video(audio, content_type=mime, private_revalidate=True)
                    else:
                        self.reply(200, music.get(soundtrack[1]))
                except ProjectNotFound:
                    self.reply(404, {"error": "The current soundtrack was not found."})
                return
            if self.is_local() and reference:
                try:
                    self.reply(200, references.get(reference[1]))
                except ProjectNotFound:
                    self.reply(404, {"error": "Project not found."})
                return
            if self.is_local() and narration:
                try:
                    if narration[2]:
                        self.send_video(narrations.read_audio(narration[1], narration[2]), content_type="audio/wav")
                    else:
                        state = narrations.get(narration[1])
                        self.reply(200, dict(state, voice_previews=list(previews),
                                             candidates=speech.current_candidates(narration[1],state)))
                except ProjectNotFound:
                    self.reply(404, {"error": "The current narration or audio was not found."})
                except StoryPlanError as error:
                    self.reply(400, {"error": str(error)})
                return
            ai_state = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/ai", self.path)
            if self.is_local() and ai_state:
                try:
                    narration_state = narrations.get(ai_state[1]) if mixed else None
                    recording = narration_state["audio"] if narration_state else None
                    candidates = speech.current_candidates(ai_state[1],narration_state) if narration_state else []
                    capabilities = ai.state(ai_state[1])
                    hosted_available = hosted_live and hosted_ai.handles(ai_state[1])
                    if formal_policy:
                        hosted_available = hosted_available and hosted_ai.enabled()
                    if hosted_live:
                        capabilities["hosted_vision_batches"] = hosted_available
                    if hosted_live and not hosted_available:
                        capabilities.update(story_provider=None, vision_provider=None)
                    self.reply(200, dict(capabilities, pacing_enabled=pacing is not None,
                                         speech_recording_available=bool(recording and recording["origin"]=="authorized_ai_voice"),
                                         speech_candidate_available=bool(candidates),
                                         narration_enabled=True, reference_enabled=True, mixed_media_enabled=bool(mixed), provider_preview_only=ai.preview_only,
                                         speech_enabled=(hosted_available if hosted_live else
                                             audio_chat_provider is not None and reviewed_request[:3]==(
                                                 "audio-chat",ai_state[1],projects.get(ai_state[1])["revision"])),
                                         voice_previews_available=bool(previews), local_render_enabled=renders.enabled))
                except ProjectNotFound:
                    self.reply(404, {"error": "Project not found."})
                except StaleRevision:
                    self.reply(409, {"code": "STALE_REVISION", "error": "This project changed. Reload before trying again."})
                return
            timing = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/(pacing|render\?timing=([a-f0-9]{64}))", self.path)
            if self.is_local() and timing:
                try:
                    if pacing is None:
                        raise ProjectNotFound
                    self.reply(200, renders.get(timing[1], timing[3]) if timing[3] else pacing.current(timing[1]))
                except ProjectNotFound:
                    self.reply(404, {"error": "Pacing review is unavailable."})
                except StaleRevision:
                    self.reply(409, {"code": "STALE_REVISION", "error": "Reload the project before reviewing timing."})
                return
            composition = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/composition-review/(ai_voice|my_voice)",self.path)
            if self.is_local() and composition:
                try:
                    if renders.advanced is None:
                        raise ProjectNotFound
                    self.reply(200,renders.advanced.review_current(composition[1],composition[2]))
                except ProjectNotFound:
                    self.reply(404,{"error":"Narrated composition is unavailable."})
                except StaleRevision:
                    self.reply(409,{"code":"STALE_REVISION","error":"Review the current project."})
                except StoryPlanError as error:
                    self.reply(400,{"error":str(error)})
                return
            narrated = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/render\?composition=([a-f0-9]{64})(?:&job=([a-f0-9]{32}))?",self.path)
            if self.is_local() and narrated:
                if renders.advanced is None:
                    self.reply(404,{"error":"Narrated composition is unavailable."})
                else:
                    try:
                        self.reply(200,renders.get(narrated[1],advanced_identity=narrated[2],job_id=narrated[3]))
                    except ProjectNotFound:
                        self.reply(404,{"error":"Project not found."})
                return
            film = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/(render|artifacts/([a-f0-9]{32})(/download)?)", self.path)
            if self.is_local() and film:
                try:
                    if film[3]:
                        self.send_video(renders.artifact(film[1], film[3]), download=bool(film[4]))
                    else:
                        self.reply(200, renders.get(film[1]))
                except ProjectNotFound:
                    self.reply(404, {"error": "The current project or verified film is unavailable."})
                return
            match = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})(?:/photos/(photo-[a-f0-9]{64}))?", self.path)
            if not self.is_local() or not match:
                self.reply(404, {"error": "Project not found."})
                return
            try:
                if match[2]:
                    self.send_content(200, "image/png", projects.photo_preview(match[1], match[2]))
                else:
                    self.reply(200, projects.get(match[1]))
            except ProjectNotFound:
                self.reply(404, {"error": "Project not found."})

        def send_video(self, video, *, download=False, content_type="video/mp4", length=None, private_revalidate=False):
            total = len(video) if length is None else length
            headers = [("Accept-Ranges", "bytes")]
            requested = self.headers.get("Range")
            if private_revalidate:
                tag = '"' + hashlib.sha256(video).hexdigest() + '"'
                headers.append(("ETag",tag))
                headers.append(("Vary", "Authorization"))
                if self.headers.get("If-Range") not in (None, tag):
                    requested = None
                if not requested and self.headers.get("If-None-Match")==tag:
                    self.send_response(304)
                    self.send_header("Cache-Control","private, no-cache")
                    self.send_header("ETag",tag)
                    self.send_header("Vary","Authorization")
                    self.end_headers()
                    return
            if download:
                headers.append(("Content-Disposition", 'attachment; filename="unspoken-film.mp4"'))
            start, end, status = 0, total-1, 200
            if requested:
                match = re.fullmatch(r"bytes=(\d{0,12})-(\d{0,12})", requested)
                if match and any(match.groups()):
                    first, last = match.groups()
                    start = int(first) if first else max(0, total - int(last))
                    end = min(total-1,int(last)) if first and last else total-1
                else:
                    start = total
                if start > end:
                    self.send_content(416, content_type, b"", [*headers, ("Content-Range", f"bytes */{total}")])
                    return
                headers.append(("Content-Range", f"bytes {start}-{end}/{total}"))
                status=206
            self.send_response(status)
            self.send_header("Content-Type",content_type)
            self.send_header("Content-Length",str(end-start+1))
            self.send_header("Cache-Control","private, no-cache" if private_revalidate else "no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Cross-Origin-Resource-Policy","same-origin")
            for key,value in headers:
                self.send_header(key,value)
            self.end_headers()
            self.connection.settimeout(20)
            try:
                if length is None:
                    data=memoryview(video)
                    for offset in range(start,end+1,1024*1024):
                        self.wfile.write(data[offset:min(offset+1024*1024,end+1)])
                else:
                    video.seek(start)
                    while start<=end:
                        block=video.read(min(1024*1024,end-start+1))
                        if not block:
                            self.close_connection=True
                            break
                        self.wfile.write(block)
                        start+=len(block)
            except (ConnectionError, TimeoutError):
                self.close_connection=True

        def do_POST(self):
            if not self.controlled_access():
                return
            if release_hash is None:
                self.post_creator()
                return
            review_only = bool(re.fullmatch(r"/api/story-projects/[a-f0-9]{32}/mixed/review", urlsplit(self.path).path))
            gate = release_review if review_only else release_write
            if not gate.acquire(blocking=False):
                self.reply(429,{"error":"Your workspace is already processing a request."})
                return
            try:
                self.connection.settimeout(20)
                path=urlsplit(self.path).path
                if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,10}",self.headers.get("Content-Length","")):
                    self.reply(400,{"error":"Send a bounded request."})
                    return
                size=int(self.headers["Content-Length"])
                root=projects.database.parent
                if size>210_000_000 or (not path.endswith("/delete") and
                    size+sum(p.stat().st_size for p in root.rglob("*") if p.is_file() and not p.is_symlink())>2_000_000_000):
                    self.reply(413,{"error":"Workspace storage limit reached."})
                    return
                with closing(sqlite3.connect(projects.database)) as db:
                    if path=="/api/story-projects" and db.execute("SELECT COUNT(*) FROM projects").fetchone()[0]>=workspace_projects:
                        self.reply(429,{"error":"Workspace project limit reached."})
                        return
                    if path.endswith("/render") and db.execute(
                            "SELECT 1 FROM creator_render_jobs WHERE state IN ('queued','running','verifying')").fetchone():
                        self.reply(429,{"error":"Wait for the current film to finish."})
                        return
                blocked=("/generate-ai","/analyse-photos","/vision/analyse","/speech-dispatch","/speech-recovery",
                         "/speech-reserve","/speech-preview","/prepare-story-ai","/prepare-photo-ai","/vision/prepare")
                hosted_routes = ("/prepare-story-ai", "/generate-ai", "/mixed/vision/prepare", "/mixed/vision/analyse")
                AI_ROUTES = ("/narration/audio-chat-prepare", "/narration/audio-chat-generate")
                if (path.endswith(blocked) and not (hosted_live and path.endswith(hosted_routes))) or (
                        path.endswith(AI_ROUTES) and not hosted_live):
                    self.reply(403,{"error":"Live provider operations are disabled."})
                    return
                self.post_creator()
            finally:
                gate.release()

        def post_creator(self):
            if not self.is_local() or self.headers.get("Origin") not in allowed_origins:
                self.reply(403, {"error": "Use the local Creator application."})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if self.path=="/api/story-projects/kiroween/claim":
                    if not hosted_judge or release_hash is None or size!=2 or self.headers.get("Transfer-Encoding"):
                        self.reply(404, {"error":"Route unavailable."})
                        return
                    if self.rfile.read(size)!=b"{}":
                        raise StoryPlanError("Invalid playback claim.")
                    with closing(sqlite3.connect(projects.database)) as db, db:
                        db.execute("CREATE TABLE IF NOT EXISTS creator_edition_receipts (edition TEXT PRIMARY KEY)")
                        claimed = db.execute("INSERT OR IGNORE INTO creator_edition_receipts VALUES ('kiroween')").rowcount
                    self.reply(200, {"claimed": bool(claimed)})
                    return
                deletion = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/mixed/history/([a-f0-9]{32})/delete", self.path)
                if mixed and deletion:
                    if not 0 < size <= 64 or self.headers.get("Transfer-Encoding"):
                        raise StoryPlanError("Confirm deletion of this film version.")
                    self.connection.settimeout(20)
                    fields=json.loads(self.rfile.read(size))
                    if not isinstance(fields,dict) or fields.keys()!={"confirmed"} or fields["confirmed"] is not True:
                        raise StoryPlanError("Confirm deletion of this film version.")
                    self.reply(200,mixed.delete_film(renders,*deletion.groups()))
                    return
                media = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/mixed/(upload|remove|review|approve|selection|review-observation)", self.path)
                if mixed and media:
                    from backend.app.creator_mixed import MAX_VIDEO_BYTES
                    pid, action = media.groups()
                    if self.headers.get("Transfer-Encoding") or not 0 < size <= (MAX_VIDEO_BYTES if action=="upload" else 4096):
                        raise StoryPlanError("Invalid mixed-media request size.")
                    self.connection.settimeout(20)
                    if action=="upload":
                        revision = self.headers.get("X-Project-Revision","")
                        version = self.headers.get("X-Media-Version","")
                        name = self.headers.get("X-Media-Name","")
                        if self.headers.get_content_type()!="application/octet-stream" or not all(
                                re.fullmatch(r"[0-9]{1,12}",item) for item in (revision,version)) or not 0<len(name)<=3072:
                            raise StoryPlanError("Submit the file with the current collection version.")
                        replacing=self.headers.get("X-Replace-Asset")
                        if replacing is not None and not re.fullmatch(r"(photo|video)-[a-f0-9]{64}",replacing):
                            raise StoryPlanError("Choose a valid asset to replace.")
                        self.close_connection=True
                        result = mixed.upload_stream(pid,int(revision),int(version),unquote(name),size,self.rfile,replacing=replacing)
                    else:
                        raw=self.rfile.read(size)
                        if len(raw)!=size:
                            raise StoryPlanError("The request was incomplete.")
                        fields = json.loads(raw)
                        if action == "review-observation":
                            if not isinstance(fields,dict) or fields.keys()!={"revision","version","asset_id","confirmed"}:
                                raise StoryPlanError("Submit the current visual observation and your choice.")
                            self.reply(200,mixed.review_observation(pid,**fields))
                            return
                        if action == "selection":
                            if not isinstance(fields,dict) or fields.keys()!={"revision","version","selected"}:
                                raise StoryPlanError("Submit the current media selection.")
                            self.reply(200,mixed.select_media(pid,fields["revision"],fields["version"],fields["selected"]))
                            return
                        editing = fields.pop("editing", {}) if isinstance(fields,dict) and action in ("review","approve") else {}
                        if not isinstance(editing,dict) or editing.keys()-{"excerpt_start","ending_asset","ending_start","base_job","shot_index","shot_asset","shot_start","music_volume","voice_volume","caption_update"}:
                            raise StoryPlanError("Choose valid creative settings.")
                        if editing.get("base_job"):
                            if not isinstance(editing["base_job"],str) or not re.fullmatch(r"[a-f0-9]{32}",editing["base_job"]):
                                raise StoryPlanError("Choose a verified film from this project.")
                            mixed.historical(renders,pid,editing["base_job"])
                        if action == "review":
                            if not isinstance(fields,dict) or fields.keys() not in ({"revision","version","voice_mode","duration_limit"},
                                    {"revision","version","voice_mode","duration_limit","transitions"}):
                                raise StoryPlanError("Submit the current film settings for review.")
                            voice=fields["voice_mode"]
                            if voice not in ("none","my_voice","ai_voice") or fields["duration_limit"] not in ("auto","15","30","60"):
                                raise StoryPlanError("Choose valid voiceover and duration settings.")
                            self.reply(200,mixed.review_mixed(pid,fields["revision"],fields["version"],
                                narrated=voice if voice!="none" else False,duration_limit=fields["duration_limit"],transitions=fields.get("transitions") is True,editing=editing))
                            return
                        key = "confirmed" if action=="approve" else "asset_id"
                        if not isinstance(fields,dict) or fields.keys() not in ({"revision","version",key},
                                {"revision","version",key,"my_voice"} if action=="approve" else set(),
                                {"revision","version",key,"voice_mode"} if action=="approve" else set(),
                                {"revision","version",key,"voice_mode","duration_limit","review_sha256"} if action=="approve" else set(),
                                {"revision","version",key,"voice_mode","duration_limit","review_sha256","transitions"} if action=="approve" else set()):
                            raise StoryPlanError("Submit the current project and collection versions.")
                        operation = mixed.approve_mixed if action=="approve" else mixed.remove
                        voice=fields.get("voice_mode","my_voice" if fields.get("my_voice") is True else "none")
                        if action=="approve" and voice not in ("none","my_voice","ai_voice"):
                            raise StoryPlanError("Choose one valid voiceover mode.")
                        if "duration_limit" in fields and (fields["duration_limit"] not in ("auto","15","30","60")
                                or not isinstance(fields.get("review_sha256"),str)
                                or not re.fullmatch(r"[a-f0-9]{64}",fields["review_sha256"])):
                            raise StoryPlanError("Review the current caption and film settings first.")
                        result = operation(pid,fields["revision"],fields["version"],fields[key],
                                           **({"narrated": voice if voice!="none" else False,
                                               "duration_limit":fields.get("duration_limit"),"review_sha256":fields.get("review_sha256"),"transitions":fields.get("transitions") is True,"editing":editing} if action=="approve" else {}))
                    self.reply(200,result)
                    return
                photo_upload = re.fullmatch(r"/api/story-projects/[a-f0-9]{32}/photos", self.path)
                narration = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/narration/([a-z/-]+)", self.path)
                reference = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/reference/([a-z-]+)", self.path)
                soundtrack = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/music/(upload|select|remove|library)", self.path)
                limit = MAX_UPLOAD_BODY if photo_upload else MAX_WAV_BODY if narration and narration[2] in ("audio","audio-stage") else (
                    131072 if re.fullmatch(r"/api/story-projects/[a-f0-9]{32}/approve-composition",self.path)
                    else 32768)
                binary = soundtrack or reference
                if binary and binary[2] == "upload":
                    token = self.headers.get("X-Reference-State", "")
                    revision = self.headers.get("X-Project-Revision", "")
                    if (self.headers.get_content_type() != "application/octet-stream" or self.headers.get("Transfer-Encoding")
                            or not re.fullmatch(r"[a-f0-9]{64}", token) or not re.fullmatch(r"[0-9]{1,12}", revision)):
                        raise StoryPlanError("Submit the reference file for the current project version.")
                    self.connection.settimeout(15)
                    self.reply(200, (music if soundtrack else references).upload(binary[1], {"revision": int(revision), "state_sha256": token},
                                                     unquote(self.headers.get("X-Reference-Name", "")), size, self.rfile))
                    return
                if photo_upload and size > limit:
                    raise UploadError("UPLOAD_BODY_LIMIT", "Choose five JPG or PNG files of at most 8 MiB each.")
                if self.headers.get_content_type() != "application/json" or not 0 < size <= limit:
                    raise StoryPlanError("A bounded JSON request is required.")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise StoryPlanError("A JSON object is required.")
                mixed_vision = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/mixed/vision/(prepare|analyse)", self.path)
                if mixed and mixed_vision:
                    pid, action = mixed_vision.groups()
                    if hosted_live:
                        from backend.app.creator_attempts import attempt_status
                        if not hosted_ai.handles(pid):
                            raise ProviderDisabled
                        fields = {"revision", "batch"}
                        if action == "prepare" and body.keys() == {"revision"}:
                            _, batches = mixed.vision_batches(pid, body["revision"], hosted=True)
                            self.reply(200, {"batches": [
                                {"number": index, "photos": sum("timestamp" not in asset for asset in batch),
                                 "frames": sum("timestamp" in asset for asset in batch),
                                 "status": attempt_status(projects.database, pid, body["revision"], f"vision-batch-{index}")}
                                for index, batch in enumerate(batches, 1)]})
                            return
                    else:
                        fields = {"revision", "assets"}
                    if action == "analyse":
                        fields |= {"reviewed_sha256", "confirmed"}
                    if (body.keys() != fields and (hosted_live or body.keys() != fields | {"batch"})) or (
                            action == "analyse" and (body["confirmed"] is not True or not isinstance(body["reviewed_sha256"], str))):
                        raise StoryPlanError("Review and confirm the exact Vision request.")
                    batch = body.get("batch")
                    operation = "vision"
                    if hosted_live:
                        _, batches = mixed.vision_batches(pid, body["revision"], hosted=True)
                        if type(batch) is not int or not 1 <= batch <= min(5, len(batches)):
                            raise StoryPlanError("Choose one of the available Vision batches.")
                        assets = batches[batch - 1]
                        operation = f"vision-batch-{batch}"
                    else:
                        assets = body["assets"]
                    if action == "analyse":
                        require_reviewed_request(operation if hosted_live else "vision",pid,body)
                    result = ai.mixed_vision(mixed,pid,body["revision"],assets,
                        reviewed_sha256=body.get("reviewed_sha256"),consent=body.get("confirmed",False),
                        batch=batch,hosted=hosted_live)
                    if hosted_live and action == "prepare":
                        result["dispatch_enabled"] = hosted_ai.issue(
                            operation, pid, result["revision"], result, result["input_token_estimate"])
                    self.reply(200,result)
                    return
                if soundtrack:
                    self.reply(200, music.act(soundtrack[1], soundtrack[2], body))
                    return
                if narration and narration[2] == "voice-choice" and body.keys()=={"revision","voice"}:
                    self.reply(200,narrations.choose_voice(narration[1],body["revision"],body["voice"]))
                    return
                if narration and narration[2] in {"audio-chat-prepare","audio-chat-generate","audio-chat-promote"}:
                    pid,action=narration.groups()
                    if action=="audio-chat-prepare" and body.keys()=={"voice"}:
                        result=speech.prepare(pid,body["voice"])
                        if hosted_live:
                            wire = result["request"]
                            input_bound = len(json.dumps(wire["messages"], ensure_ascii=False).encode("utf-8")) + 64
                            result["dispatch_enabled"] = hosted_ai.issue("speech", pid, result["revision"],
                                dict(result, model=wire["model"]), input_bound)
                        else:
                            result["dispatch_enabled"] = audio_chat_provider is not None and reviewed_request==(
                                "audio-chat",pid,result["revision"],result["request_sha256"])
                    elif action=="audio-chat-generate" and body.keys()=={"voice","revision","state_sha256","reviewed_sha256","confirmed","billing_authorized"}:
                        require_reviewed_request("audio-chat",pid,body)
                        result=speech.generate(pid,body)
                    elif action=="audio-chat-promote" and body.keys()=={"request_sha256","confirmed"}:
                        result=speech.promote(pid,body["request_sha256"],body["confirmed"])
                    else:
                        raise StoryPlanError("Review the exact narration request.")
                    self.reply(200,result)
                    return
                if narration and narration[2] in {"speech-reserve","speech-dispatch","speech-recovery"}:
                    recovery=narration[2]=="speech-recovery"
                    dispatch=recovery or narration[2]=="speech-dispatch"
                    fields={"revision","state_sha256","reviewed_sha256","confirmed"}
                    if dispatch:
                        fields.add("billing_authorized")
                    if recovery:
                        fields.add("recovery_authorized")
                    if body.keys() not in (fields, fields | {"voice"} if not recovery else set()):
                        raise StoryPlanError("Review and confirm the exact Speech request.")
                    if recovery:
                        raise ProjectNotFound
                    if dispatch or reviewed_request is not None:
                        require_reviewed_request("speech-recovery" if recovery else "speech",narration[1],body)
                    self.reply(200,narrations.speech(narration[1],body,dispatch=dispatch,recovery=recovery))
                    return
                if narration and narration[2] in NARRATION_FIELDS:
                    self.reply(200, narrations.act(narration[1], narration[2], body))
                    return
                if reference and reference[2] in references.actions:
                    self.reply(200, references.act(reference[1], reference[2], body))
                    return
                if self.path == "/api/story-projects" and not body:
                    self.reply(201, projects.create())
                    return
                match = re.fullmatch(r"/api/story-projects/([a-f0-9]{32})/(save-story|generate|prepare-story-ai|generate-ai|prepare-photo-ai|analyse-photos|recommend|photo-context|revise|approve|photos|bind|approve-media|rename|delete|render|pacing|approve-pacing|approve-composition)", self.path)
                if not match:
                    self.reply(404, {"error": "Action not found."})
                    return
                project_id, action = match.groups()
                if action in {"prepare-story-ai","generate-ai"}:
                    if body.keys() not in ({"revision","story"},{"revision","story","reviewed_sha256","confirmed"}):
                        raise StoryPlanError("Review the exact story and current project revision.")
                    use_mixed=bool(mixed and not projects.get(project_id)["assets"])
                    if action=="prepare-story-ai":
                        if hosted_live and not hosted_ai.handles(project_id):
                            raise ProviderDisabled
                        result=ai.prepare_story(project_id,body["revision"],body["story"],mixed=use_mixed)
                        if hosted_live:
                            result["recovery_authorized"] = hosted_ai.issue(
                                "story-recovery", project_id, result["revision"], result, result["input_token_estimate"])
                            result["dispatch_enabled"] = result["recovery_authorized"] or hosted_ai.issue(
                                "story", project_id, result["revision"], result, result["input_token_estimate"])
                    else:
                        require_reviewed_request("story",project_id,body)
                        result=ai.generate(project_id,body["revision"],body["story"],mixed=use_mixed,
                            reviewed_sha256=body.get("reviewed_sha256"),consent=body.get("confirmed",False))
                    self.reply(200,result)
                    return
                if action in {"prepare-photo-ai","analyse-photos"}:
                    if body.keys() not in ({"revision","asset_ids"},{"revision","asset_ids","reviewed_sha256","confirmed"}):
                        raise StoryPlanError("Review the exact photos and project revision.")
                    if action=="analyse-photos":
                        require_reviewed_request("vision",project_id,body)
                    self.reply(200,ai.analyse(project_id,body["revision"],body["asset_ids"],
                        preview=action=="prepare-photo-ai",reviewed_sha256=body.get("reviewed_sha256"),
                        consent=body.get("confirmed",False)))
                    return
                ai_operations = {
                    "recommend": (ai.recommend, ()),
                    "photo-context": (ai.context, ("asset_id", "context", "confirmed", "context_generation")),
                }
                if action in ai_operations:
                    operation, fields = ai_operations[action]
                    if body.keys() != {"revision", *fields}:
                        raise StoryPlanError("Submit the current revision and the required Creator action fields.")
                    self.reply(200, operation(project_id, body["revision"], *(body[field] for field in fields)))
                    return
                if action in ("rename", "delete"):
                    if action == "rename" and body.keys() == {"title"}:
                        projects.manage_project(project_id, title=body["title"])
                    elif action == "delete" and body.keys() == {"confirmed"} and body["confirmed"] is True:
                        projects.manage_project(project_id, delete=True)
                    else:
                        raise StoryPlanError("Submit a project title or explicitly confirm deletion.")
                    self.reply(200, {"ok": True})
                    return
                if action == "approve-composition":
                    if renders.advanced is None:
                        raise ProjectNotFound
                    if body.keys()!={"revision","confirmed","voiceover","plan","plan_sha256","inputs_sha256","excerpt_samples"}:
                        raise StoryPlanError("Submit the exact reviewed composition and soundtrack range.")
                    from backend.app.composition import CompositionPlan
                    from backend.app.story_render import digest
                    if digest(body["plan"])!=body["plan_sha256"]:
                        raise StoryPlanError("The composition differs from the reviewed digest.")
                    identity=renders.advanced.approve(project_id,body["revision"],
                               CompositionPlan.from_dict(body["plan"]),body["voiceover"],
                               confirmed=body["confirmed"],inputs_sha256=body["inputs_sha256"],excerpt=body["excerpt_samples"])
                    self.reply(200,{"approval_sha256":identity})
                    return
                if action == "render":
                    if body.keys()=={"revision","confirmed","voiceover","composition_sha256"}:
                        if body["voiceover"]=="no_voiceover" and body["composition_sha256"] is None:
                            self.reply(202,renders.start(project_id,body["revision"],body["confirmed"]))
                        elif renders.advanced is None:
                            raise ProjectNotFound
                        elif body["voiceover"] not in (("ai_voice","my_voice","mixed_no_voice") if mixed else ("ai_voice","my_voice")):
                            raise StoryPlanError("Choose AI Voice, My Voice or No Voiceover.")
                        else:
                            self.reply(202,renders.advanced.start(renders,project_id,body["revision"],
                                       body["voiceover"],body["confirmed"],body["composition_sha256"]))
                        return
                    if body.keys() not in ({"revision", "confirmed"}, {"revision", "confirmed", "timing_sha256"}):
                        raise StoryPlanError("Submit the current revision and explicit render confirmation.")
                    if "timing_sha256" in body:
                        if pacing is None or not isinstance(body["timing_sha256"], str) or not re.fullmatch(
                                r"[0-9a-f]{64}", body["timing_sha256"]):
                            raise StoryPlanError("Submit the exact approved pacing identity.")
                        self.reply(202, renders.start(project_id, body["revision"], body["confirmed"], body["timing_sha256"]))
                    else:
                        self.reply(202, renders.start(project_id, body["revision"], body["confirmed"]))
                    return
                if action in ("pacing", "approve-pacing"):
                    fields = {"revision", "profile_id", "edited_frames"}
                    if pacing is None:
                        raise ProjectNotFound
                    if action == "approve-pacing":
                        fields |= {"proposal_sha256", "confirmed"}
                    if body.keys() != fields:
                        raise StoryPlanError("Submit the current pacing review fields.")
                    identity = body.get("proposal_sha256")
                    if action == "approve-pacing" and (body["confirmed"] is not True or not isinstance(identity, str)
                                                       or not re.fullmatch(r"[0-9a-f]{64}", identity)):
                        raise StoryPlanError("Explicitly confirm the exact pacing proposal.")
                    self.reply(200, pacing.apply(project_id, body["revision"], body["profile_id"], body["edited_frames"],
                                                 approval_digest=identity))
                    return
                operations = {"save-story": (projects.save_story, "story"), "generate": (projects.generate, "story"), "revise": (projects.revise, "scenes"),
                              "approve": (projects.approve, "confirmed"), "photos": (projects.upload_photos, "photos"),
                              "bind": (projects.bind_photos, "assignments"),
                              "approve-media": (projects.approve_media, "confirmed")}
                operation, field = operations[action]
                if body.keys() != {"revision", field}:
                    raise StoryPlanError("The request does not match the story action.")
                self.reply(200, operation(project_id, body["revision"], body[field]))
            except UploadError as error:
                self.reply(400, {"error": str(error), "code": error.code,
                                 "photo_index": error.index, "filename": error.filename})
            except StoryPlanError as error:
                self.reply(400, {"error": str(error)})
            except (ValueError, UnicodeError, RecursionError):
                self.reply(400, {"error": "Invalid JSON request."})
            except ProjectNotFound:
                self.reply(404, {"error": "Project not found."})
            except ProviderDisabled:
                self.reply(503, {"code": "PROVIDER_DISABLED", "error": "This provider is disabled on the Creator server."})
            except ProviderBusy:
                self.reply(409, {"code": "PROVIDER_BUSY", "error": "This action is already in progress for this project."})
            except StaleRevision:
                self.reply(409, {"code": "STALE_REVISION", "error": "This project changed. Reload before trying again."})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("data/creator/story-projects.sqlite3"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--frontend-port", type=int, action="append", help="Allowed local Creator port. Repeat for multiple ports.")
    parser.add_argument("--enable-render", action="store_true", help="Enable explicitly requested local FFmpeg renders.")
    parser.add_argument("--enable-narrated-render", action="store_true")
    parser.add_argument("--enable-mixed-media", action="store_true")
    parser.add_argument("--enable-live-story", action="store_true")
    parser.add_argument("--enable-live-vision", action="store_true")
    parser.add_argument("--enable-live-speech", action="store_true")
    parser.add_argument("--soundtrack-catalog", type=Path, help="Local verified soundtrack manifest.")
    parser.add_argument("--prepare-live-requests",action="store_true",help="Preview exact requests locally with all provider dispatch disabled.")
    parser.add_argument("--reviewed-request",help="Restrict this validation server to operation:project:revision:sha256.")
    parser.add_argument("--controlled-offline",action="store_true",help="Authenticated, isolated workspace with paid providers disabled.")
    parser.add_argument("--private-voice-previews",type=Path,help="Opt-in local audition manifest. Keep outside the public build.")
    args = parser.parse_args()
    private_previews = {}
    if args.private_voice_previews:
        try:
            private_previews = load_private_voice_previews(args.private_voice_previews)
        except (OSError,ValueError,StoryPlanError) as error:
            parser.error(str(error))
    release_hash=None
    if args.controlled_offline:
        release_hash=os.environ.get("UNSPOKEN_CONTROLLED_AUTH_SHA256","")
        if not re.fullmatch(r"[a-f0-9]{64}",release_hash) or args.database.resolve().parent==Path.cwd():
            parser.error("Use a dedicated database directory and configure a workspace authorization digest.")
        if any(vars(args)[k] for k in ("enable_live_story","enable_live_vision","enable_live_speech",
                   "prepare_live_requests")) or args.reviewed_request:
            parser.error("Controlled offline mode cannot enable live or developer features.")
    reviewed_request=None
    live={op for op in ("story","vision","speech") if getattr(args,f"enable_live_{op}")}
    if args.prepare_live_requests and live:
        parser.error("Preview-only and live provider flags cannot be combined.")
    if args.reviewed_request:
        parts=re.fullmatch(r"(story|vision|speech|speech-recovery):([a-f0-9]{32}):([0-9]{1,12}):([a-f0-9]{64})",args.reviewed_request)
        if not parts or live!={("speech" if parts[1]=="speech-recovery" else parts[1])}:
            parser.error("Pin exactly one matching live operation and reviewed request.")
        reviewed_request=(parts[1],parts[2],int(parts[3]),parts[4])
    projects = StoryProjects(args.database)
    hosted_judge = os.environ.get("UNSPOKEN_HOSTED_JUDGE") == "1"
    revocation_file = None
    hosted_showcases = {}
    hosted_mode = os.environ.get("UNSPOKEN_HOSTED_AI_MODE", "off")
    formal_file = os.environ.get("UNSPOKEN_FORMAL_JUDGE_POLICY_FILE")
    if formal_file is not None and (not hosted_judge or hosted_mode != "judge"):
        parser.error("Formal policy requires hosted Judge Mode.")
    formal_policy = None
    if formal_file is not None:
        from backend.app.hosted_dispatch import FormalJudgePolicy
        try:
            formal_policy = FormalJudgePolicy.load(formal_file)
        except (OSError, ValueError, TypeError):
            parser.error("Invalid formal judge policy.")
    hosted_speech = None
    if hosted_mode not in {"off", "pilot", "judge"} or (hosted_mode != "off" and not hosted_judge):
        parser.error("Hosted AI requires an explicitly authorized judge service.")
    if hosted_judge:
        from backend.app.hosted_dispatch import HostedDispatch
        if not args.controlled_offline:
            parser.error("Hosted judge mode requires controlled-offline authentication.")
        shared = Path(os.environ.get("UNSPOKEN_SHARED_STATE", ""))
        revoke = Path(os.environ.get("UNSPOKEN_REVOCATION_FILE", ""))
        if not shared.is_absolute() or not shared.is_dir() or not revoke.is_absolute():
            parser.error("Configure shared state and an absolute revocation file.")
        revocation_file = revoke
        # Keep streamed media readers from blocking short settings commits.
        with closing(sqlite3.connect(projects.database)) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0]!="wal":
                parser.error("Hosted staging requires local SQLite WAL storage.")

        pilot = None
        if hosted_mode == "pilot":
            try:
                path = Path(os.environ.get("UNSPOKEN_HOSTED_AI_PILOT_FILE", ""))
                if not path.is_absolute() or path.stat().st_size > 4096:
                    raise ValueError
                data = json.loads(path.read_text(encoding="utf-8"))
                operations = ("story", "story-recovery", "speech", *(f"vision-batch-{i}" for i in range(1, 6)))
                if not set(data) <= {"project", *operations} or "project" not in data or not re.fullmatch(
                        r"[a-f0-9]{32}", data["project"]):
                    raise ValueError
                pilot = {"project":data["project"]}
                for operation in operations:
                    if operation not in data:
                        continue
                    revision, sha = data[operation]
                    if type(revision) is not int or revision < 0 or not re.fullmatch(r"[a-f0-9]{64}",sha):
                        raise ValueError
                    pilot[operation] = (revision,sha)
            except (OSError, TypeError, ValueError):
                parser.error("Supply a valid bounded hosted pilot authorization file.")
        if hosted_mode != "off":
            from backend.app.creator_audio_chat import AudioChatProvider
            key = os.environ.get("UNSPOKEN_TTS_API_KEY","").strip()
            ready_keys = bool(key and all(os.environ.get(name,"").strip() for name in
                              ("UNSPOKEN_STORY_API_KEY","UNSPOKEN_VISION_API_KEY")))
            if key:
                hosted_speech = AudioChatProvider(key)
        projects.hosted_dispatch = HostedDispatch(shared/"ai-budget.sqlite3",release_hash,{},
            lambda: hosted_mode != "off" and ready_keys and (shared/"ai-enabled").is_file() and
                    not (shared/"ai-kill").exists() and not revoke.exists(),
            mode=hosted_mode,pilot=pilot,policy=formal_policy)
        bundled = Path(__file__).resolve().parents[2] / "hosted-media"
        audition_path = os.environ.get("UNSPOKEN_HOSTED_PREVIEW_MANIFEST")
        if not audition_path and (bundled / "voices/manifest.json").is_file():
            audition_path = str(bundled / "voices/manifest.json")
        if audition_path:
            if not Path(audition_path).is_absolute():
                parser.error("Use an absolute hosted voice preview path.")
            private_previews = load_private_voice_previews(audition_path)
        media_folder = os.environ.get("UNSPOKEN_HOSTED_SHOWCASE_DIR")
        if not media_folder and (bundled / "showcase/showcase.json").is_file():
            media_folder = str(bundled / "showcase")
        if media_folder:
            media_root = Path(media_folder)
            if not media_root.is_absolute():
                parser.error("Use an absolute hosted Showcase path.")
            identities = json.loads((media_root/"showcase.json").read_bytes())
            if set(identities)!={"a","b","c"} or not all(re.fullmatch(r"[a-f0-9]{64}",d) for d in identities.values()):
                parser.error("Use the exact hosted Showcase manifest.")
            hosted_showcases = {name:(media_root/f"{name}.mp4",digest) for name,digest in identities.items()}


    if args.enable_narrated_render and not args.enable_render:
        parser.error("Narrated rendering requires --enable-render.")
    renders = StoryRenders(projects, args.database.parent / "renders", enabled=args.enable_render)
    if hosted_judge:
        renders.host_render_lease = shared/"render.lock"
    ai = CreatorAIWorkflow(projects, story=LiveStory() if args.enable_live_story or args.prepare_live_requests or hosted_mode != "off" else None,
                           vision=LiveVision() if args.enable_live_vision or args.prepare_live_requests or hosted_mode != "off" else None,
                           preview_only=args.prepare_live_requests)
    speech_factory = None
    if args.enable_live_speech:
        from backend.app.tts import OpenAISpeechProvider
        speech_factory = OpenAISpeechProvider.from_env
    with make_server(projects, port=args.port, frontend_ports=args.frontend_port or (5173, 4173),
                     renders=renders, ai=ai, soundtrack_catalog=args.soundtrack_catalog,narrated_render=args.enable_narrated_render,mixed_media=args.enable_mixed_media,speech_factory=speech_factory,reviewed_request=reviewed_request,release_hash=release_hash,private_voice_previews=private_previews, revocation_file=revocation_file, hosted_judge=hosted_judge, hosted_showcases=hosted_showcases,audio_chat_provider=hosted_speech) as server:
        print(f"Story creation is ready at http://127.0.0.1:{args.port}.", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
