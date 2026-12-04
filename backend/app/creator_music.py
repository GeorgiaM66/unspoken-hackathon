"""Manage soundtrack selection, previews, and excerpt review for approved composition inputs."""
from array import array
from contextlib import closing, contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import subprocess
from tempfile import TemporaryDirectory
import wave

from backend.app.creator_music_analysis import FORMATS, analyze_pcm, inspect_and_decode, music
from backend.app.soundtrack_catalog import CC0, MAX_MUSIC_BYTES, load_catalog
from backend.app.story_creation import ProjectNotFound, StaleRevision, canonical
from backend.app.story_render import _try_job_lock, digest
from backend.app.storyplan import StoryPlanError
from backend.app.renderer import executable



def make_preview(pcm):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, music.RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.tobytes())
    return buffer.getvalue()


def waveform_peaks(preview):
    """Summarize the same authorized mono PCM used for excerpt playback."""
    with wave.open(io.BytesIO(preview),"rb") as wav:
        peaks=[]
        frames=wav.getnframes()
        for index in range(160):
            samples=array("h")
            samples.frombytes(wav.readframes((index+1)*frames//160-index*frames//160))
            if sys.byteorder!="little":
                samples.byteswap()
            peaks.append(round(max(abs(min(samples,default=0)),abs(max(samples,default=0)))/32768,3))
        return tuple(peaks)


def encode_listening(wav_path, output):
    subprocess.run([executable("ffmpeg"),"-nostdin","-v","error","-n","-i",str(wav_path),
                    "-map","0:a:0","-c:a","aac","-b:a","96k","-movflags","+faststart",str(output)],
                   check=True,capture_output=True,timeout=30)
    if not 0 < output.stat().st_size <= 3_000_000:
        raise ValueError("Invalid listening preview size.")


class CreatorMusic:
    def __init__(self, projects, catalog=None):
        self.database = projects.database
        self.listening_root = self.database.parent / 'music-listening'
        self.catalog = load_catalog(catalog) if catalog else {}
        self.waveforms = {hashlib.sha256(entry["preview"]).hexdigest():waveform_peaks(entry["preview"])
                          for entry in self.catalog.values()}
        with self._db(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS creator_music_assets (
                project TEXT NOT NULL, sha TEXT NOT NULL, original BLOB NOT NULL, preview BLOB NOT NULL,
                PRIMARY KEY(project, sha))""")
            db.execute("""CREATE TABLE IF NOT EXISTS creator_music_records (
                seq INTEGER PRIMARY KEY, project TEXT NOT NULL, body TEXT NOT NULL)""")

    @contextmanager
    def _db(self, *, write=False):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _state(self, db, pid):
        row = db.execute("""SELECT body FROM projects LEFT JOIN project_details ON id=project_id
                            WHERE id=? AND COALESCE(deleted,0)=0""", (pid,)).fetchone()
        if not row:
            raise ProjectNotFound
        choice = db.execute("SELECT seq,body FROM creator_music_records WHERE project=? ORDER BY seq DESC LIMIT 1",
                            (pid,)).fetchone()
        selected = json.loads(choice[1]) if choice else None
        if selected and selected["source"] == "library":
            entry = self.catalog.get(selected["content_sha256"])
            if not entry or any(entry["choice"][key] != selected.get(key)
                                for key in ("license_sha256", "preview_sha256", "analysis")):
                selected = None
            else:
                selected = dict(selected, authorized=True)
        state = dict(revision=json.loads(row[0])["revision"], choice=selected,
                     choice_version=choice[0] if choice else None,
                     library=[entry["summary"] for entry in self.catalog.values()])
        return dict(state, state_sha256=digest(state))

    def get(self, pid):
        with self._db() as db:
            return self._state(db, pid)

    def _guard(self, db, pid, fields):
        state = self._state(db, pid)
        if type(fields.get("revision")) is not int or (fields["revision"], fields.get("state_sha256")) != (
                state["revision"], state["state_sha256"]):
            raise StaleRevision
        return state

    @staticmethod
    def _append(db, pid, choice):
        db.execute("INSERT INTO creator_music_records(project,body) VALUES (?,?)", (pid, canonical(choice)))

    def upload(self, pid, fields, filename, size, stream):
        if not 0 < size <= MAX_MUSIC_BYTES:
            raise StoryPlanError("Choose audio up to 24 MiB.")
        filename = "".join(c for c in filename.replace("\\", "/").rsplit("/", 1)[-1] if c.isprintable())
        fmt = FORMATS.get(Path(filename).suffix.lower())
        if not fmt:
            raise StoryPlanError("Choose MP3, PCM WAV or M4A audio.")
        with self._db() as db:
            self._guard(db, pid, fields)
        lock = _try_job_lock(self.database.with_suffix(".music-upload.lock"), create=True)
        if lock is None:
            raise StoryPlanError("Another soundtrack is being prepared. Try again when it finishes.")
        with lock:
            return self._upload(pid, fields, filename, size, stream, fmt)

    def _upload(self, pid, fields, filename, size, stream, fmt):
        try:
            data = stream.read(size)
        except OSError:
            raise StoryPlanError("The audio upload was interrupted.") from None
        if len(data) != size:
            raise StoryPlanError("The audio upload was interrupted.")
        with TemporaryDirectory(dir=self.database.parent, prefix="music-") as folder:
            source = Path(folder) / ("source" + Path(filename).suffix)
            source.write_bytes(data)
            pcm, _ = inspect_and_decode(source, fmt)
            analysis = analyze_pcm(pcm)
        preview = make_preview(pcm)
        sha = hashlib.sha256(data).hexdigest()
        with self._db(write=True) as db:
            self._guard(db, pid, fields)
            self._store_choice(db, pid, data, preview, dict(source="upload", name=filename[:120], content_sha256=sha,
                                      preview_sha256=hashlib.sha256(preview).hexdigest(), analysis=analysis,
                                      authorized=False, sync=False))
            state = self._state(db, pid)

        # Optional derivative. PCM and original remain the evidence and render sources.
        listen_path = self.listening_root/(hashlib.sha256(preview).hexdigest()+".m4a")
        if not listen_path.is_file():
            try:
                self.listening_root.mkdir(exist_ok=True)
                with TemporaryDirectory(dir=self.listening_root) as folder:
                    source = Path(folder)/"preview.wav"
                    output = Path(folder)/"listen.m4a"
                    source.write_bytes(preview)
                    encode_listening(source,output)
                    os.replace(output,listen_path)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        return state

    def _store_choice(self, db, pid, original, preview, choice):
        sha = choice["content_sha256"]
        db.execute("INSERT OR IGNORE INTO creator_music_assets VALUES (?,?,?,?)", (pid, sha, original, preview))
        stored = db.execute("SELECT original,preview FROM creator_music_assets WHERE project=? AND sha=?",
                            (pid, sha)).fetchone()
        if tuple(hashlib.sha256(data).hexdigest() for data in stored) != (sha, choice["preview_sha256"]):
            raise StoryPlanError("The saved soundtrack or preview differs from the authorized recording.")
        self._append(db, pid, choice)

    def act(self, pid, action, fields):
        optional = {"authorized", "sync"} if action == "select" else {"track_sha256"} if action == "library" else set()
        if action not in {"select", "library", "remove"} or set(fields) != {"revision", "state_sha256", *optional}:
            raise StoryPlanError("Review the current soundtrack and try again.")
        with self._db(write=True) as db:
            choice = self._guard(db, pid, fields)["choice"]
            if action == "library":
                track_id = fields["track_sha256"]
                entry = self.catalog.get(track_id) if isinstance(track_id, str) else None
                if not entry:
                    raise StoryPlanError("That library track is unavailable.")
                self._store_choice(db, pid, entry["original"], entry["preview"], entry["choice"])
                return self._state(db, pid)
            if action == "select":
                if choice and choice["source"] == "library" and fields.get("authorized") is not True:
                    raise StoryPlanError("Remove the library track to continue without it.")
                if (not choice or type(fields["authorized"]) is not bool or type(fields["sync"]) is not bool
                        or (fields["sync"] and
                            (not fields["authorized"] or choice["analysis"]["status"] != "estimated"))):
                    raise StoryPlanError("Review music authorization and available beat evidence.")
                choice = dict(choice, authorized=fields["authorized"], sync=fields["sync"])
            else:
                choice = None
            self._append(db, pid, choice)
            return self._state(db, pid)

    def preview(self, pid, sha):
        with self._db() as db:
            choice = self._state(db, pid)["choice"]
            if not choice or choice["content_sha256"] != sha:
                raise ProjectNotFound
            if choice["source"] == "library":
                return self.catalog[sha]["preview"]
            row = db.execute("SELECT preview FROM creator_music_assets WHERE project=? AND sha=?", (pid, sha)).fetchone()
            if not row or hashlib.sha256(row[0]).hexdigest() != choice["preview_sha256"]:
                raise ProjectNotFound
            return row[0]

    def waveform(self, pid, sha):
        preview=self.preview(pid,sha)
        identity=hashlib.sha256(preview).hexdigest()
        if identity not in self.waveforms:
            peaks=waveform_peaks(preview)
            if len(self.waveforms)>=12:
                self.waveforms.pop(next(iter(self.waveforms)),None)
            self.waveforms[identity]=peaks
        return self.waveforms.get(identity) or waveform_peaks(preview)

    def listening(self, pid, sha, *, library=False):
        state = self.get(pid)
        choice = state["choice"]
        if not library and (not choice or choice["content_sha256"]!=sha):
            raise ProjectNotFound
        if library or choice["source"]=="library":
            entry = self.catalog.get(sha)
            if not entry:
                raise ProjectNotFound
            return (entry["listening"],"audio/mp4") if entry["listening"] is not None else (entry["preview"],"audio/wav")
        path = self.listening_root/(choice["preview_sha256"]+".m4a")
        try:
            if 0 < path.stat().st_size <= 3_000_000:
                return path.read_bytes(),"audio/mp4"
        except OSError:
            pass
        return self.preview(pid,sha),"audio/wav"

    def library_preview(self, pid, sha):
        self.get(pid)
        entry = self.catalog.get(sha)
        if not entry:
            raise ProjectNotFound
        return entry["preview"]

    def composition_input(self, pid):
        return self._authorized_input(self.get(pid))

    @staticmethod
    def _authorized_input(state):
        choice = state["choice"]
        if not choice or not choice["authorized"]:
            return None
        return dict(version=1, choice_version=state["choice_version"], content_sha256=choice["content_sha256"],
                    source=choice["source"], license_sha256=choice.get("license_sha256"),
                    sync=choice["sync"], analysis=choice["analysis"])

    def creative_snapshot(self, pid, references):
        """Read both selections in one transaction for future composition approval."""
        with self._db() as db:
            music_state = self._state(db, pid)
            ref_state = references._state(db, pid)
            reference_choice = references._head(db, pid, "selection")
        selection = ref_state["selection"]
        reference = dict(selection_sha256=selection["sha256"], rhythm=selection["profile"]) if selection else None
        snapshot = dict(version=1, revision=music_state["revision"], reference=reference,
                        reference_choice_sha256=reference_choice["sha256"] if reference_choice else None,
                        music_choice_version=music_state["choice_version"], soundtrack=self._authorized_input(music_state))
        return dict(snapshot, sha256=digest(snapshot))
