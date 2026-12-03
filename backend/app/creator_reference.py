"""Project-owned Reference Video Lite intake and offline rhythm analysis."""

from contextlib import closing, contextmanager
from dataclasses import asdict
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import shutil
from statistics import mean, median
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic
from uuid import uuid4

from backend.app.renderer import executable
from backend.app.story_creation import ProjectNotFound, StaleRevision, canonical
from backend.app.story_render import _try_job_lock, digest
from backend.app.storyplan import StoryPlanError
from backend.editing.reference import cuts, probe, resolve, signals, timeline, visual
from backend.editing.reference.errors import ReferenceAnalysisError
from backend.editing.reference.params import ParameterSet
from backend.editing.reference_structure.style_profile import BANDS_MS

MAX_REFERENCE_BYTES = 200 * 1024 * 1024
REFERENCE_TRANSFER_SECONDS = 165
MAX_SECONDS = 90
MAX_FRAMES = 2700
MAX_PROXY_BYTES = 32 * 1024 * 1024
NORMALIZATION = dict(version=1, fps=30, max_edge=720, codec='h264', audio=False)
VIDEO_BRANDS = {"isom", "iso2", "iso4", "iso5", "iso6", "mp41", "mp42", "avc1", "M4V ", "dash", "qt  "}
PARAMS = ParameterSet()


def _tool(name):
    try:
        return executable(name)
    except ValueError:
        raise StoryPlanError(f"Reference analysis requires {name} on the local service PATH.") from None


def _probe(path, entries, *, frames=False):
    command = [_tool("ffprobe"), "-v", "error", "-protocol_whitelist", "file,pipe",
               "-max_alloc", "67108864", "-f", "mov", "-select_streams", "v:0" if frames else "v"]
    if frames:
        command += ["-read_intervals", f"%+#{MAX_FRAMES + 1}"]
    try:
        result = subprocess.run([*command, "-show_entries", entries, "-of", "json", str(path)],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True)
        if result.stderr:
            raise ValueError("decoder error")
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        raise StoryPlanError("Reading the reference took too long. Try a shorter MP4.") from None
    except (OSError, ValueError, subprocess.CalledProcessError):
        raise StoryPlanError("The reference could not be read. Try a valid MP4.") from None


def inspect_video(path, *, analysis_input=False):
    with path.open("rb") as file:
        header = file.read(12)
    brand = header[8:12].decode("ascii", errors="replace")
    if header[4:8] != b"ftyp" or brand not in VIDEO_BRANDS:
        raise StoryPlanError("Choose a supported MP4 or MOV, rather than a renamed or unsupported file.")
    metadata = _probe(path, "format=duration:stream=codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate,"
                            "time_base,start_time,duration,nb_frames,sample_aspect_ratio:"
                            "stream_tags=rotate:stream_side_data=rotation:stream_disposition=attached_pic")
    try:
        stream, = metadata["streams"]
        if stream["codec_name"] not in (("h264",) if analysis_input else ("h264", "hevc")) or stream.get("disposition", {}).get("attached_pic"):
            raise StoryPlanError("Use an MP4 or MOV with one H.264 or HEVC video stream.")
        width, height = stream["width"], stream["height"]
        if not (16 <= min(width, height) and max(width, height) <= 4096 and width * height <= 4096 * 2304
                and max(width, height) <= min(width, height) * 4):
            raise StoryPlanError("Use a video up to 4K, including portrait video.")
        nominal = probe.nominal_rate(stream["r_frame_rate"], stream["avg_frame_rate"])
        duration = Fraction(stream.get("duration") or metadata["format"]["duration"])
        average = Fraction(stream.get("avg_frame_rate", "0/1"))
        if not 1 <= nominal <= (30 if analysis_input else 60) or average > 60 or not 0 < duration <= MAX_SECONDS:
            raise StoryPlanError("Use a video up to 90 seconds and 60 fps.")
        sar = Fraction(stream.get("sample_aspect_ratio", "1:1").replace(":", "/"))
        if sar != 1:
            raise StoryPlanError("Use a video exported with square pixels.")
        rotation = probe.video_rotation(stream)
        time_base = Fraction(stream["time_base"])
        if time_base <= 0:
            raise ValueError("invalid time base")
        info = probe.SourceInfo("local-reference", width, height, rotation, stream["pix_fmt"], nominal,
                                stream["r_frame_rate"], stream["avg_frame_rate"], time_base, "mp4",
                                duration, None, False, Fraction(0), None)
    except StoryPlanError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, ZeroDivisionError, ReferenceAnalysisError):
        raise StoryPlanError("The reference has missing or unsupported video metadata.") from None
    displayed_w, displayed_h = signals.displayed_size(info)
    aspect = Fraction(displayed_w, displayed_h)
    return info, dict(duration_seconds=round(float(duration), 6), width=displayed_w, height=displayed_h,
                      aspect_ratio=f"{aspect.numerator}:{aspect.denominator}", rotation=rotation,
                      fps=[nominal.numerator, nominal.denominator], codec=stream["codec_name"],
                      average_fps=[average.numerator, average.denominator], container="MOV" if brand == "qt  " else "MP4")


def analyze_video(path, *, include_typography=False):
    info, metadata = inspect_video(path, analysis_input=True)
    pts = _probe(path, "frame=pts", frames=True).get("frames", [])
    if not 1 <= len(pts) <= MAX_FRAMES:
        raise StoryPlanError("The reference exceeds the frame budget or has no readable frames.")
    try:
        ticks = [int(frame["pts"]) for frame in pts]
        evidence = probe.classify_timing(ticks, info.time_base, info.fps, PARAMS.delta_allowance_ticks,
                                         PARAMS.drift_allowance_ticks)
        if evidence.rate_class != "cfr":
            raise StoryPlanError("Use a constant-frame-rate MP4 with readable frame timing.")
        step = 1 / info.fps
        duration = len(ticks) * step
        if duration > MAX_SECONDS or abs(duration - info.duration_seconds) > step:
            raise StoryPlanError("The decoded video duration differs from its metadata or exceeds 90 seconds.")
        tools = probe.Tools(_tool("ffmpeg"), _tool("ffprobe"))
        sig = signals.extract(path, info, tools, len(ticks), timeout=45, max_frames=MAX_FRAMES)
        grid = probe.CfrTimeline(info.fps.numerator, info.fps.denominator, len(ticks))
        raw = cuts.detect(sig, PARAMS)
        window = cuts.prominence_window_frames(grid.fps_num, grid.fps_den, PARAMS.prominence_window_seconds)
        hard = cuts.apply_prominence(sig.gray_diff, raw.hard, PARAMS, window)
        fade_in, fade_out = visual.fade_in(sig.luma, grid), visual.fade_out(sig.luma, grid)
        fades = [span for item in (fade_in, fade_out) if (span := visual.fade_interval(item)) is not None]
        hard_fades = [span for item, edge in ((fade_in,"in"),(fade_out,"out"))
                      if (span := visual.fade_context_interval(sig.luma, item, edge)) is not None]
        kept, _ = resolve.resolve(hard, raw.gradual, raw.flashes, fades, PARAMS, hard_fades=hard_fades)
        by_frame = {cut.frame: cut.kind for cut in kept if 0 < cut.frame < len(ticks)}
        typography = None
        if include_typography:
            from backend.app.reference_typography_lite import analyze_video as analyze_typography
            typography = analyze_typography(path, tools.ffmpeg, len(ticks), info.fps)
            if typography["status"] == "ready":
                for frame in typography["localized_change_frames"]:
                    by_frame.pop(frame, None)
        shots = timeline.build_shots(sorted(by_frame.items()), len(ticks))
    except StoryPlanError:
        raise
    except (ValueError, KeyError, TypeError, ReferenceAnalysisError, subprocess.SubprocessError):
        raise StoryPlanError("The shot detector could not read this video reliably. Try a shorter constant-frame-rate MP4.") from None
    durations = [float(shot.duration_frames * step) for shot in shots]
    phase_counts = [0, 0, 0]
    for frame in by_frame:
        phase_counts[min(2, frame * 3 // len(ticks))] += 1
    sufficient = len(by_frame) >= 2 and duration >= 3
    if not by_frame:
        description = "A continuous shot with no reliable cut pattern."
    elif not sufficient:
        description = "Too little detected cut evidence to establish a rhythm."
    elif max(durations) <= min(durations) * 1.25:
        description = "Mostly consistent pacing."
    elif phase_counts[1] >= 2 and phase_counts[1] >= 1.5 * max(phase_counts[0], phase_counts[2]):
        description = "Faster cuts in the middle, with slower opening and ending."
    elif phase_counts[2] >= 2 and phase_counts[2] >= 1.5 * max(phase_counts[:2]):
        description = "Cuts pick up toward the ending."
    else:
        description = "Shot lengths vary across the reference."
    bins = [0] * len(BANDS_MS)
    for shot in shots:
        bins[max(i for i, edge in enumerate(BANDS_MS) if shot.duration_frames * step * 1000 >= edge)] += 1
    phase_weights = [round(count / len(by_frame), 6) if by_frame else 0 for count in phase_counts]
    version = subprocess.run([tools.ffmpeg, "-version"], stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=5, check=True, text=True).stdout.splitlines()[0][:180]
    return dict(version=1, metadata=metadata | {"duration_seconds": round(float(duration), 6), "frames": len(ticks)},
                boundaries_frames=[0, *sorted(by_frame), len(ticks)], shot_seconds=[round(item, 6) for item in durations],
                average_seconds=round(mean(durations), 6), median_seconds=round(median(durations), 6),
                description=description, status="ready" if sufficient else "insufficient_evidence",
                phase_counts=phase_counts, suppressed_flash_count=len(raw.flashes),
                profile=dict(version=1, duration_bands_ms=BANDS_MS, band_counts=bins,
                             phase_cut_shares=phase_weights, median_hold_ms=round(median(durations) * 1000))
                if sufficient else None,
                **({"typography": typography} if include_typography else {}),
                detector=dict(identity="reference-cuts-v1", parameters_sha256=digest(asdict(PARAMS)), ffmpeg=version))

def normalize_and_analyze(path, *, include_typography=False):
    """Use a private, temporary video-only proxy. Completed reports are reusable."""
    started = monotonic()
    source, metadata = inspect_video(path)
    with TemporaryDirectory(prefix="analysis-", dir=path.parent) as folder:
        proxy = Path(folder) / "proxy.mp4"
        graph = ("setpts=PTS-STARTPTS,fps=30:start_time=0,"
                 "scale=w='min(720,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:"
                 "force_divisible_by=2,setsar=1")
        command = [_tool("ffmpeg"), "-v", "error", "-nostdin", "-xerror", "-n",
                   "-protocol_whitelist", "file,pipe", "-max_alloc", "134217728", "-filter_threads", "2",
                   "-threads", "2", "-f", "mov", "-i", str(path), "-map", "0:v:0", "-an", "-sn", "-dn",
                   "-vf", graph, "-frames:v", str(MAX_FRAMES + 1), "-c:v", "libx264", "-preset", "ultrafast",
                   "-threads", "2", "-pix_fmt", "yuv420p", "-maxrate", "2M", "-bufsize", "4M",
                   "-fs", str(MAX_PROXY_BYTES), str(proxy)]
        try:
            subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=75, check=True)
        except subprocess.TimeoutExpired:
            raise StoryPlanError("Preparing the reference took too long. Try a shorter or smaller clip.") from None
        except (OSError, subprocess.CalledProcessError):
            raise StoryPlanError("The video could not be prepared. Check that it plays or try another copy.") from None
        report = analyze_video(proxy, include_typography=True) if include_typography else analyze_video(proxy)
        proxy_length = Fraction(report["metadata"]["frames"], 30)
        if abs(proxy_length - source.duration_seconds) > max(Fraction(2, 30), 1 / source.fps):
            raise StoryPlanError("The prepared clip has a different duration. Try an untrimmed export of the source.")
        with proxy.open("rb") as stream:
            proxy_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        report.update(source_metadata=metadata, normalization=dict(**NORMALIZATION, proxy_sha256=proxy_sha,
                      proxy_bytes=proxy.stat().st_size, elapsed_seconds=round(monotonic() - started, 3)))
        return report


class CreatorReferences:
    actions = {"analyze": set(), "analyze-audio": set(), "select": {"analysis_sha256", "confirmed"},
               "clear": set(), "remove": set()}

    def __init__(self, projects):
        self.include_typography = False
        self.database = projects.database
        database = Path(self.database).resolve()
        self.root = database.with_name(database.name + ".references")
        with self._db(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS creator_reference_records (
                seq INTEGER PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL,
                sha TEXT NOT NULL UNIQUE, body TEXT NOT NULL)""")
            db.execute("""CREATE INDEX IF NOT EXISTS creator_reference_heads
                          ON creator_reference_records(project,kind,seq DESC)""")

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def _append(db, pid, kind, body):
        envelope = dict(project_id=pid, kind=kind, version=1, id=uuid4().hex, **body)
        db.execute("INSERT INTO creator_reference_records(project,kind,sha,body) VALUES (?,?,?,?)",
                   (pid, kind, digest(envelope), canonical(envelope)))

    @staticmethod
    def _head(db, pid, kind):
        row = db.execute("""SELECT sha,body FROM creator_reference_records WHERE project=? AND kind=?
                           ORDER BY seq DESC LIMIT 1""", (pid, kind)).fetchone()
        return dict(json.loads(row[1]), sha256=row[0]) if row else None

    def _state(self, db, pid):
        row = db.execute("""SELECT body FROM projects LEFT JOIN project_details ON id=project_id
                            WHERE id=? AND COALESCE(deleted,0)=0""", (pid,)).fetchone()
        if not row:
            raise ProjectNotFound
        project = json.loads(row[0])
        story = digest({"approval": project["approval"], "plan": project["plan"]}) if project["approval"] else None
        asset = self._head(db, pid, "asset")
        asset = asset if asset and not asset.get("removed") else None
        analysis = self._head(db, pid, "analysis")
        analysis = analysis if asset and analysis and analysis["asset_sha256"] == asset["sha256"] else None
        selection = self._head(db, pid, "selection")
        selection = selection if (story and selection and analysis and not selection.get("removed")
                                  and selection["analysis_sha256"] == analysis["sha256"]
                                  and selection["story_sha256"] == story) else None
        state = dict(revision=project["revision"], story_sha256=story, asset=asset, analysis=analysis, selection=selection)
        audio = self._head(db, pid, "audio")
        if audio and analysis and audio["analysis_sha256"] == analysis["sha256"]:
            state["audio"] = audio["report"]
        return dict(state, state_sha256=digest(state))

    def get(self, pid):
        with self._db() as db:
            return self._state(db, pid)

    def selected_rhythm(self, pid):
        """Return the only reference input allowed at the composition boundary."""
        selection = self.get(pid)["selection"]
        if selection is None:
            return None
        return dict(version=1, selection_sha256=selection["sha256"], rhythm=selection["profile"])

    def _guard(self, db, pid, fields):
        state = self._state(db, pid)
        if type(fields["revision"]) is not int or (fields["revision"], fields["state_sha256"]) != (
                state["revision"], state["state_sha256"]):
            raise StaleRevision
        return state

    @staticmethod
    def _filename(name):
        if not isinstance(name, str) or len(name) > 1024:
            raise StoryPlanError("Choose an MP4 or MOV with a valid filename.")
        name = name.replace("\\", "/").rsplit("/", 1)[-1]
        name = "".join(char for char in name if char.isprintable()).strip()
        if not name.lower().endswith((".mp4", ".mov")):
            raise StoryPlanError("Choose an MP4 or MOV video.")
        return name if len(name) <= 120 else name[:116] + name[-4:]

    def _path(self, pid, content_sha):
        return self.root / pid / (content_sha + ".mp4")

    def upload(self, pid, fields, name, size, source):
        if not 12 <= size <= MAX_REFERENCE_BYTES:
            raise StoryPlanError(f"Choose a nonempty MP4 or MOV up to 200 MiB. This upload is {size / 1048576:.1f} MiB.")
        with self._db() as db:
            self._guard(db, pid, fields)
        name = self._filename(name)
        self.root.mkdir(parents=True, exist_ok=True)
        lock = _try_job_lock(self.root / "upload.lock", create=True)
        if lock is None:
            raise StoryPlanError("Another reference is being added. Try again when it finishes.")
        with lock:
            return self._store_upload(pid, fields, name, size, source)

    def _store_upload(self, pid, fields, name, size, source):
        folder = self.root / pid
        folder.mkdir(exist_ok=True)
        if shutil.disk_usage(folder).free < size + MAX_PROXY_BYTES:
            raise StoryPlanError("There is not enough local disk space for this reference and its analysis.")
        sha = hashlib.sha256()
        remaining = size
        deadline = monotonic() + REFERENCE_TRANSFER_SECONDS
        read_chunk = getattr(source, "read1", source.read)
        temp = None
        try:
            with NamedTemporaryFile(dir=folder, suffix=".upload", delete=False) as staged:
                temp = Path(staged.name)
                while remaining:
                    chunk = read_chunk(min(1024 * 1024, remaining))
                    if monotonic() > deadline:
                        raise StoryPlanError("The reference upload took too long. Try a smaller copy or a faster connection.")
                    if not chunk:
                        raise StoryPlanError("The upload was interrupted. Select the file and try again.")
                    staged.write(chunk)
                    sha.update(chunk)
                    remaining -= len(chunk)
            _, metadata = inspect_video(temp)
            checksum = sha.hexdigest()
            target = self._path(pid, checksum)
            with self._db(write=True) as db:
                current = self._guard(db, pid, fields)
                if not target.exists():
                    os.link(temp, target)
                else:
                    with target.open("rb") as existing:
                        if hashlib.file_digest(existing, "sha256").hexdigest() != checksum:
                            raise StoryPlanError("The stored reference differs from the uploaded bytes.")
                existing = current["asset"]
                if existing and existing["content_sha256"] == checksum and existing["name"] == name:
                    return current
                self._append(db, pid, "asset", dict(name=name, content_sha256=checksum, bytes=size, metadata=metadata))
                return self._state(db, pid)
        except TimeoutError:
            raise StoryPlanError("The reference upload stopped sending data. Check the connection and try again.") from None
        except OSError:
            raise StoryPlanError("The reference could not be saved locally. Check the connection and free disk space.") from None
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def _analyze(self, pid, fields):
        self.root.mkdir(parents=True, exist_ok=True)
        lock = _try_job_lock(self.root / "analysis.lock", create=True)
        if lock is None:
            raise StoryPlanError("Reference analysis is already running. Try again when it finishes.")
        with lock:
            with self._db() as db:
                state = self._guard(db, pid, fields)
            asset, previous = state["asset"], state["analysis"]
            if not asset:
                raise StoryPlanError("Add a reference video first.")
            if previous and previous["report"]["status"] != "failed":
                return state
            path = self._path(pid, asset["content_sha256"])
            try:
                with path.open("rb") as source:
                    if hashlib.file_digest(source, "sha256").hexdigest() != asset["content_sha256"]:
                        raise StoryPlanError("The stored reference changed. Replace the reference and retry.")
                report = normalize_and_analyze(path,include_typography=True) if self.include_typography else normalize_and_analyze(path)
                with path.open("rb") as source:
                    if hashlib.file_digest(source, "sha256").hexdigest() != asset["content_sha256"]:
                        raise StoryPlanError("The stored reference changed during analysis.")
            except StoryPlanError as error:
                report = dict(status="failed", error=str(error))
            except (OSError, subprocess.SubprocessError):
                report = dict(status="failed", error="The local video tools or reference file are unavailable. Try again.")
            with self._db(write=True) as db:
                self._guard(db, pid, fields)
                self._append(db, pid, "analysis", dict(asset_sha256=asset["sha256"], report=report))
                return self._state(db, pid)

    def act(self, pid, action, fields):
        if fields.keys() != {"revision", "state_sha256", *self.actions[action]}:
            raise StoryPlanError("Submit the current reference revision and required fields.")
        if action == "analyze":
            return self._analyze(pid, fields)
        if action == "analyze-audio":
            return self._analyze_audio(pid, fields)
        with self._db(write=True) as db:
            state = self._guard(db, pid, fields)
            if action == "remove":
                self._append(db, pid, "asset", {"removed": True})
            elif action == "clear":
                self._append(db, pid, "selection", {"removed": True})
            else:
                analysis = state["analysis"]
                report=analysis["report"] if analysis else {}
                typography=report.get("typography") if self.include_typography else None
                if typography and (typography["status"],typography["concentration"])!=("ready","opening"):
                    typography=None
                if (fields["confirmed"] is not True or not state["story_sha256"] or not analysis
                        or fields["analysis_sha256"] != analysis["sha256"] or not (report.get("profile") or typography)):
                    raise StoryPlanError("Review the current rhythm and approve your story before selecting it.")
                if not state["selection"]:
                    self._append(db, pid, "selection", dict(analysis_sha256=analysis["sha256"],
                                 story_sha256=state["story_sha256"], profile=report.get("profile"), planner_version=2,
                                 **({"typography":{key:typography[key] for key in
                                     ("status","variation","concentration","variation_cadence_seconds")}} if typography else {})))
            return self._state(db, pid)

    def _analyze_audio(self, pid, fields):
        from backend.app.creator_music_analysis import REFERENCE_AUDIO_VERSION, reference_audio

        with self._db() as db:
            state = self._guard(db, pid, fields)
        if state.get("audio", {}).get("version") == REFERENCE_AUDIO_VERSION:
            return state
        asset, visual = state["asset"], state["analysis"]
        if not visual or visual["report"]["status"] == "failed":
            raise StoryPlanError("Analyze the video's visual rhythm first.")
        path = self._path(pid, asset["content_sha256"])
        lock = _try_job_lock(self.root / "analysis.lock", create=True)
        if lock is None:
            raise StoryPlanError("Reference analysis is already running. Try again when it finishes.")
        with lock:
            def source_matches():
                with path.open("rb") as source:
                    return hashlib.file_digest(source, "sha256").hexdigest() == asset["content_sha256"]

            try:
                if not source_matches():
                    raise StoryPlanError("The stored reference changed. Replace it and retry.")
                report = reference_audio(path, visual["report"])
                if not source_matches():
                    raise StoryPlanError("The stored reference changed during analysis.")
            except OSError:
                raise StoryPlanError("The original reference could not be read.") from None
            with self._db(write=True) as db:
                self._guard(db, pid, fields)
                self._append(db, pid, "audio", dict(analysis_sha256=visual["sha256"], report=report))
                return self._state(db, pid)
