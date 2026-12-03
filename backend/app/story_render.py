"""Render approved Creator plans and expose only current, verified jobs."""

from contextlib import ExitStack, closing
from fractions import Fraction
from functools import lru_cache
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from uuid import uuid4

from backend.app.renderer import executable
from backend.app.story_creation import ProjectNotFound, StaleRevision, canonical, photo_assignment_conflicts, require_compatible_assignments
from backend.app.story_photos import RENDER_CONFIG_VERSION, verify_original
from backend.app.storyplan import AssetManifest, StoryPlan, StoryPlanError
from backend.app.storyplan_adapter import render_storyplan


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def check_approval(project):
    receipt = project.get("media_approval")
    binding = project.get("binding")
    if not receipt or not binding or receipt.get("scope") != "media_bound":
        raise StoryPlanError("Approve the current story and photos before generating a film.")
    expected = dict(project_id=project["project_id"], draft_revision=binding["revision"],
                    draft_sha256=digest(binding["plan"]), plan_sha256=digest(binding["approved_plan"]),
                    manifest_sha256=digest(binding["manifest"]), assignments=binding["assignments"],
                    assets={item["asset_id"]: item["sha256"] for item in project["assets"]},
                    render_config=RENDER_CONFIG_VERSION, origin="user_confirmed", version=1)
    if (any(receipt.get(key) != value for key, value in expected.items())
            or project["revision"] != binding["revision"] + 1 or binding["render_config"] != RENDER_CONFIG_VERSION):
        raise StaleRevision
    plan = StoryPlan.from_dict(binding["approved_plan"])
    manifest = AssetManifest.from_dict(binding["manifest"])
    plan.validate(manifest, for_export=True)
    if (len(plan.scenes) != 5 or len(receipt["assets"]) != 5
            or {item.asset_id for item in manifest.assets} != receipt["assets"].keys()
            or any(scene.duration_seconds != 6 or scene.start_seconds != 0 or scene.motion != "static"
                   or receipt["assignments"].get(scene.scene_id) != scene.asset_id for scene in plan.scenes)):
        raise StoryPlanError("The approved plan does not match the supported five-scene render settings.")
    return receipt, plan, manifest


def local_tool(name, *args):
    return subprocess.run([executable(name), "-v", "error", *map(str, args)], check=True,
                          capture_output=True, timeout=120).stdout


def render_silent(plan, manifest, media, output):
    adapter_output = output.with_name("adapter.mp4")
    render_storyplan(plan, manifest, media, adapter_output)
    local_tool("ffmpeg", "-nostdin", "-n", "-i", adapter_output, "-map", "0:v:0", "-c:v", "copy",
               "-an", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
               "-movflags", "+faststart", output)


def verify_film(path, *, expected_frames=900, required_keys=()):
    evidence = json.loads(local_tool(
        "ffprobe", "-show_frames", "-show_streams", "-show_format", "-show_entries",
        "frame=best_effort_timestamp,key_frame:stream=codec_type,codec_name,width,height,avg_frame_rate,time_base,sample_aspect_ratio,pix_fmt:"
        "format=format_name,duration", "-of", "json", path,
    ))
    stream, = evidence["streams"]
    if (stream["codec_type"], stream["codec_name"], stream["width"], stream["height"],
            Fraction(stream["avg_frame_rate"]), stream["sample_aspect_ratio"], stream["pix_fmt"]) != (
                "video", "h264", 720, 1280, 30, "1:1", "yuv420p"):
        raise ValueError("Unexpected video stream")
    container = evidence["format"]
    if "mp4" not in container["format_name"].split(",") or Fraction(container["duration"]) != Fraction(expected_frames, 30):
        raise ValueError("Unexpected MP4 duration")
    clock = Fraction(stream["time_base"])
    timestamps = [int(frame["best_effort_timestamp"]) * clock for frame in evidence["frames"]]
    if timestamps != [Fraction(frame, 30) for frame in range(expected_frames)]:
        raise ValueError("Unexpected decoded frame cadence")
    if any(evidence["frames"][index].get("key_frame") != 1 for index in required_keys):
        raise ValueError("An approved scene boundary is missing its keyframe")
    local_tool("ffmpeg", "-nostdin", "-xerror", "-i", path, "-map", "0:v:0", "-f", "null", "-")


def _try_job_lock(path, *, create):
    try:
        lock = path.open("a+b" if create else "r+b")
    except FileNotFoundError:
        if not create:
            return None
        raise
    try:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        lock.close()
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    return lock


def _file_identity(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=256)
def _artifact_hash(path, identity):
    with path.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        # Windows reports different change times through stat() and fstat().
        # The caller checks the full path identity again after hashing.
        return checksum if _file_identity(os.fstat(stream.fileno()))[:4] == identity[:4] else None


class StoryRenders:
    def __init__(self, projects, root, *, enabled=False, render=render_silent, verify=verify_film,
                 variable_enabled=False, variable_render=None, variable_verify=None, advanced=None):
        self.projects = projects
        self.root = Path(root).resolve()
        database = Path(projects.database).resolve()
        self.lock_dir = database.with_name(database.name + ".render-locks")
        self.enabled = enabled
        self.render, self.verify = render, verify
        self.advanced = advanced
        self.variable_enabled = variable_enabled
        self.variable_render, self.variable_verify = variable_render, variable_verify
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS creator_render_jobs (
                       id TEXT PRIMARY KEY, project TEXT, revision INTEGER, state TEXT,
                       snapshot TEXT, sha256 TEXT, error TEXT)""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS creator_active_render ON creator_render_jobs(project)
                       WHERE state IN ('queued', 'running', 'verifying')""")
            db.execute("CREATE TABLE IF NOT EXISTS creator_render_ownership (job TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS creator_render_dates (
                job TEXT PRIMARY KEY, completed_at TEXT NOT NULL)""")
        self.recover_interrupted()

    def _job_lock(self, job_id, *, create=False):
        if create:
            self.lock_dir.mkdir(exist_ok=True)
        return _try_job_lock(self.lock_dir / f"{job_id}.lock", create=create)

    def recover_interrupted(self):
        """Only recover jobs created with a process-lifetime lock."""
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT id FROM creator_render_jobs JOIN creator_render_ownership ON job=id
                                 WHERE state IN ('queued', 'running', 'verifying')""").fetchall()
        recovered = False
        for (job_id,) in rows:
            lock = self._job_lock(job_id)
            if lock is not None:
                with lock, closing(self.connect()) as db, db:
                    result = db.execute("""UPDATE creator_render_jobs SET state='failed', sha256=NULL, error=?
                                           WHERE id=? AND state IN ('queued', 'running', 'verifying')""",
                                        ("Film creation was interrupted. You can try again.", job_id))
                    recovered |= result.rowcount > 0
        return recovered

    def library_status(self, db, project):
        return self._library_film(db, project)[0]

    def library_summary(self, db, project):
        pid = project["project_id"]
        status, current = self._library_film(db, project)
        details = dict(status=status, current_film_id=current, historical_films=[])
        if hasattr(self.advanced, "library_media"):
            details.update(self.advanced.library_media(db, project, self, current))
        if current and not details.get("preview_path") and project.get("assets"):
            details["preview_path"] = f"/api/story-projects/{pid}/photos/{project['assets'][0]['asset_id']}"
        return details

    def _library_film(self, db, project):
        if not project["plan"] or not project["approval"]:
            return "Draft", None
        mixed_status=getattr(self.advanced,"library_status",None)
        if mixed_status:
            status=mixed_status(db,project,self)
            if status:
                return status
        try:
            receipt, _, _ = check_approval(project)
            require_compatible_assignments(db, project)
        except (StoryPlanError, StaleRevision):
            return "Review required", None
        archived = db.execute("SELECT body FROM story_approvals WHERE project_id=? AND revision=?",
                              (project["project_id"], receipt["draft_revision"])).fetchone()
        if not archived or json.loads(archived[0])["approval"] != receipt:
            return "Review required", None
        jobs = db.execute("""SELECT id,state,sha256,snapshot FROM creator_render_jobs
                             WHERE project=? AND revision=? ORDER BY rowid DESC""",
                          (project["project_id"], project["revision"]))
        newest = None
        for job_id, state, checksum, snapshot in jobs:
            stored = json.loads(snapshot)
            advanced = stored.get("advanced_render")
            if advanced:
                try:
                    self._check_advanced(db, project, advanced)
                except (StaleRevision, StoryPlanError):
                    continue
            timing = stored.get("variable_render")
            if timing:
                try:
                    self._check_variable(db, project, timing)
                except (StaleRevision, StoryPlanError):
                    continue
            if state in ("queued", "running", "verifying"):
                return "Creating film", None
            if newest is None:
                newest = ("Creation failed", None)
                if state == "succeeded" and self._available(project["project_id"], job_id, checksum):
                    newest = ("Film ready", job_id)
        return newest or ("Ready to create", None)

    def _available(self, project_id, job_id, checksum):
        if not checksum:
            return False
        path = self.root / project_id / f"{job_id}.mp4"
        try:
            identity = _file_identity(path.stat())
            return _artifact_hash(path, identity) == checksum and _file_identity(path.stat()) == identity
        except OSError:
            return False

    def connect(self):
        return sqlite3.connect(self.projects.database)

    def get(self, project_id, timing_identity=None, *, advanced_identity=None, recover=True, job_id=None):
        project = self.projects.get(project_id)
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            rows = db.execute("""SELECT id, state, sha256, error, snapshot FROM creator_render_jobs WHERE project = ?
                             AND revision = ? AND state!='deleted' ORDER BY rowid DESC""", (project_id, project["revision"])).fetchall()
            row = next((item for item in rows if (job_id is None or item[0] == job_id) and self._job_identities(item[4]) ==
                        (timing_identity, advanced_identity)), None)
            conflicts = photo_assignment_conflicts(db, project)
            if timing_identity is not None:
                try:
                    self._check_variable(db, project, (json.loads(row[4]).get("variable_render") if row else None),
                                         identity=timing_identity)
                except (StaleRevision, StoryPlanError):
                    row = None
                    ready = False
                else:
                    ready = True
            elif advanced_identity is not None:
                try:
                    advanced = self._check_advanced(db, project, json.loads(row[4])["advanced_render"] if row else None,
                                                   identity=advanced_identity)
                    if advanced["voiceover"] == "mixed_no_voice":
                        conflicts = []
                except StaleRevision:
                    row, ready = None, False
                except StoryPlanError:
                    row, ready = (row if row and row[1] == "failed" else None), False
                else:
                    ready = True
            else:
                ready = True
        job = dict(zip(("job_id", "state", "sha256", "error"), row[:4])) if row else None
        if job and recover and job["state"] in ("queued", "running", "verifying") and self.recover_interrupted():
            return self.get(project_id, timing_identity, advanced_identity=advanced_identity, recover=False, job_id=job_id)
        if job and job["state"] == "succeeded" and not self._available(project_id, job["job_id"], job["sha256"]):
            job.update(state="failed", sha256=None, error="The verified film is missing or has changed. Create it again.")
        return dict(enabled=self.enabled and (timing_identity is None or self.variable_enabled) and ready,
                    revision=project["revision"], job=job, assignment_conflicts=conflicts)

    @staticmethod
    def _job_identities(snapshot):
        stored=json.loads(snapshot)
        return ((stored.get("variable_render") or {}).get("proposal_sha256"),
                (stored.get("advanced_render") or {}).get("approval_sha256"))

    def _check_advanced(self, db, project, contract, *, identity=None):
        if self.advanced is None:
            raise StoryPlanError("Narrated rendering is unavailable.")
        current=self.advanced.current(db,project,identity if identity is not None else contract["approval_sha256"])
        if contract is not None and current != contract:
            raise StaleRevision
        return current

    @staticmethod
    def _check_variable(db, project, contract, *, identity=None):
        from backend.app.creator_pacing_render import timing_contract
        current = timing_contract(db, project, identity if identity is not None else contract["proposal_sha256"])
        if contract is not None and current != contract:
            raise StaleRevision
        return current

    def _require_revision(self, db, project_id, revision):
        active = db.execute("""SELECT revision FROM projects LEFT JOIN project_details ON id = project_id
                            WHERE id = ? AND COALESCE(deleted, 0) = 0""", (project_id,)).fetchone()
        if active != (revision,):
            raise StaleRevision

    def start(self, project_id, revision, confirmed, timing_identity=None, *, advanced_identity=None, advanced_mode=None):
        if timing_identity is not None and advanced_identity is not None:
            raise StoryPlanError("Choose one current composition approval.")
        if not self.enabled:
            raise StoryPlanError("Local rendering is disabled until the operator authorizes it.")
        if confirmed is not True:
            raise StoryPlanError("Explicitly request a film from the current approval.")
        project = self.projects._current(project_id, revision)
        if advanced_identity is not None and advanced_mode == "mixed_no_voice":
            receipt = project.get("approval")
            if not receipt:
                raise StoryPlanError("Review and approve the current story.")
        else:
            receipt, _, _ = check_approval(project)
        self.recover_interrupted()
        job_id = uuid4().hex
        lock = self._job_lock(job_id, create=True)
        if lock is None:
            raise StoryPlanError("Film creation could not claim its worker lock.")
        handles = ExitStack()
        handles.enter_context(lock)
        try:
            return self._start_owned(project, receipt, job_id, timing_identity, handles, advanced_identity, advanced_mode)
        except BaseException:
            handles.close()
            raise

    def _start_owned(self, project, receipt, job_id, timing_identity, lock, advanced_identity=None, advanced_mode=None):
        project_id, revision = project["project_id"], project["revision"]
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._require_revision(db, project_id, revision)
            if advanced_mode != "mixed_no_voice":
                require_compatible_assignments(db, project)
            archived = db.execute("SELECT body FROM story_approvals WHERE project_id=? AND revision=?",
                                  (project_id, receipt["draft_revision"])).fetchone()
            if not archived or json.loads(archived[0])["approval"] != receipt:
                raise StaleRevision
            if timing_identity is not None:
                if not self.variable_enabled:
                    raise StoryPlanError("Variable timing rendering is disabled until separately authorized.")
                project["variable_render"] = self._check_variable(db, project, None, identity=timing_identity)
            if advanced_identity is not None:
                project["advanced_render"] = self._check_advanced(db,project,None,identity=advanced_identity)
                if advanced_mode != project["advanced_render"]["voiceover"]:
                    raise StoryPlanError("The requested voiceover mode does not match the approved composition.")
                if advanced_mode == "mixed_no_voice":
                    existing=db.execute("""SELECT id,state,sha256,error,snapshot FROM creator_render_jobs
                        WHERE project=? AND revision=? AND state!='deleted' ORDER BY rowid DESC""",(project_id,revision))
                    for prior_id,state,checksum,error,snapshot in existing:
                        if self._job_identities(snapshot) != (None,advanced_identity):
                            continue
                        if state in ("queued","running","verifying") or (state=="succeeded" and self._available(project_id,prior_id,checksum)):
                            lock.close()
                            return dict(enabled=True,revision=revision,
                                        job=dict(job_id=prior_id,state=state,sha256=checksum,error=error))
                        break
            shared_path = getattr(self, "host_render_lease", None)
            if shared_path is not None:
                shared_lock = _try_job_lock(shared_path, create=True)
                if shared_lock is None:
                    raise StoryPlanError("The host is creating another film. Try again when it finishes.")
                lock.enter_context(shared_lock)
            try:
                db.execute("INSERT INTO creator_render_jobs VALUES (?, ?, ?, 'queued', ?, NULL, NULL)",
                           (job_id, project_id, revision, canonical(project)))
                db.execute("INSERT INTO creator_render_ownership VALUES (?)", (job_id,))
            except sqlite3.IntegrityError:
                raise StoryPlanError("This project already has a generation job. Wait for it to finish.") from None
        thread = threading.Thread(target=self._work_owned, args=(job_id, project, lock), daemon=True)
        try:
            thread.start()
        except RuntimeError:
            with lock:
                self._state(job_id, "failed", "The render worker could not start. Try again.")
            return self.get(project_id, timing_identity, advanced_identity=advanced_identity)
        return dict(enabled=self.enabled, revision=revision,
                    job=dict(job_id=job_id, state="queued", sha256=None, error=None))

    def _work_owned(self, job_id, project, lock):
        with lock:
            self._work(job_id, project)

    def _state(self, job_id, state, error=None):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE creator_render_jobs SET state=?, error=? WHERE id=?", (state, error, job_id))

    def _work(self, job_id, project):
        project_id = project["project_id"]
        revision = project["revision"]
        folder = self.root / project_id
        final = folder / f"{job_id}.mp4"
        linked = False
        sibling = None
        error = "Rendering failed. Check FFmpeg and the local caption font, then try again."
        try:
            contract = project.get("variable_render")
            advanced = project.get("advanced_render")
            mixed = advanced and advanced["voiceover"] == "mixed_no_voice"
            if mixed:
                receipt, plan, manifest = None, None, None
            else:
                receipt, plan, manifest = check_approval(project)
            self._state(job_id, "running")
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="work-", dir=folder) as temporary:
                work = Path(temporary)
                media = work / "photos"
                media.mkdir()
                with closing(self.connect()) as db:
                    self._require_revision(db, project_id, revision)
                    if not mixed:
                        require_compatible_assignments(db, project)
                    if contract:
                        self._check_variable(db, project, contract)
                    if advanced:
                        self._check_advanced(db, project, advanced)
                    for asset in manifest.assets if manifest else ():
                        row = db.execute("SELECT original FROM story_photos WHERE project_id=? AND asset_id=?",
                                         (project_id, asset.asset_id)).fetchone()
                        raw = row[0] if row else None
                        verify_original(raw, receipt["assets"][asset.asset_id])
                        name = asset.relative_path
                        if name not in (asset.asset_id + ".jpg", asset.asset_id + ".png"):
                            raise StaleRevision
                        (media / name).write_bytes(raw)
                candidate = work / "film.mp4"
                if advanced:
                    with closing(self.connect()) as db, db:
                        db.execute("BEGIN")
                        inputs=self.advanced.materialize(db,project,advanced,work)
                    self.advanced.render(inputs,media,candidate)
                elif contract:
                    from backend.app.creator_pacing_render import render_variable, verify_variable
                    (self.variable_render or render_variable)(plan, manifest, media, candidate, contract)
                else:
                    self.render(plan, manifest, media, candidate)
                self._state(job_id, "verifying")
                error = "The film failed output verification. Check the inputs and retry."
                if advanced:
                    self.advanced.verify(candidate,advanced)
                elif contract:
                    (self.variable_verify or verify_variable)(candidate, contract)
                else:
                    self.verify(candidate)
                with candidate.open("rb") as source:
                    checksum = hashlib.file_digest(source, "sha256").hexdigest()
                # Fill a destination-inheriting sibling before linking the final name.
                with tempfile.NamedTemporaryFile(prefix="film-", suffix=".tmp", dir=folder, delete=False) as staged:
                    sibling = Path(staged.name)
                    with candidate.open("rb") as source:
                        shutil.copyfileobj(source, staged)
                with sibling.open("rb") as copied:
                    if hashlib.file_digest(copied, "sha256").hexdigest() != checksum:
                        raise ValueError("Staged copy differs from the verified film")
                with closing(self.connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    self._require_revision(db, project_id, revision)
                    if not mixed:
                        require_compatible_assignments(db, project)
                    if contract:
                        self._check_variable(db, project, contract)
                    if advanced:
                        self._check_advanced(db, project, advanced)
                    os.link(sibling, final)
                    linked = True
                    db.execute("UPDATE creator_render_jobs SET state='succeeded', sha256=? WHERE id=?",
                               (checksum, job_id))
                    db.execute("INSERT INTO creator_render_dates VALUES (?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))",(job_id,))
        except Exception as failure:
            from backend.app.composition_renderer import FFmpegFailure
            if isinstance(failure, FFmpegFailure):
                logging.getLogger(__name__).error(
                    "render_job=%s stage=%s tool=%s exit=%s reason=%s",
                    job_id, failure.stage, failure.tool, failure.code, failure.reason)
            if linked:
                final.unlink(missing_ok=True)
            if isinstance(failure, StaleRevision):
                error = "The approved inputs changed. Review the current project before generating again."
            elif isinstance(failure, StoryPlanError):
                error = str(failure)
            self._state(job_id, "failed", error)
        finally:
            if sibling is not None:
                sibling.unlink(missing_ok=True)

    def artifact(self, project_id, job_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT snapshot FROM creator_render_jobs WHERE project=? AND id=?", (project_id, job_id)).fetchone()
        if not row:
            raise ProjectNotFound
        identity, advanced_identity = self._job_identities(row[0])
        current = self.get(project_id, identity, advanced_identity=advanced_identity)
        job = current["job"]
        if not job or job["job_id"] != job_id or job["state"] != "succeeded":
            raise ProjectNotFound
        try:
            video = (self.root / project_id / f"{job_id}.mp4").read_bytes()
        except OSError:
            raise ProjectNotFound from None
        if hashlib.sha256(video).hexdigest() != job["sha256"] or self.get(project_id, identity, advanced_identity=advanced_identity) != current:
            raise ProjectNotFound
        return video
