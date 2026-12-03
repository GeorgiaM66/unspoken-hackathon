import hashlib
import io
import json
from pathlib import Path
from array import array
import tempfile
import unittest
from unittest.mock import patch

from backend.app.creator_music import CC0, CreatorMusic, make_preview
from backend.app.creator_music_analysis import _alignment, analyze_pcm, music
from backend.app.creator_reference import CreatorReferences
from backend.app.story_creation import ProjectNotFound, StaleRevision, StoryProjects
from backend.app.storyplan import StoryPlanError


def click_track(bpm, duration=12):
    rate = music.RATE
    events = [i * 60 / bpm + .3 for i in range(int((duration - .3) * bpm / 60))]
    pcm = array("h", [0]) * (duration * rate)
    for event in events:
        start = int(event * rate)
        for i in range(240):
            pcm[start + i] = (12000 - i * 45) * (-1 if i % 2 else 1)
    return pcm, events


class MusicAnalysisTests(unittest.TestCase):
    def test_catalog_selection_is_digest_bound_and_does_not_reanalyze(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            projects = StoryProjects(root / "projects.db")
            project = projects.create()["project_id"]
            pcm, _ = click_track(120)
            src, preview = b"exact demo recording", make_preview(pcm)
            sha, wav_sha = (hashlib.sha256(data).hexdigest() for data in (src, preview))
            (root / (sha + ".mp3")).write_bytes(src)
            (root / (wav_sha + ".wav")).write_bytes(preview)
            manifest = root / "catalog.json"
            manifest.write_text(json.dumps({"version": 1, "tracks": [{
                "rights": {"status": "cleared", "license_url": CC0, "source_sha256": sha,
                           "title": "Test track", "artist": "Fixture", "style": "Rhythmic"},
                "analysis": analyze_pcm(pcm), "preview_sha256": wav_sha}]}))
            service = CreatorMusic(projects, manifest)
            state = service.get(project)
            self.assertEqual(service.library_preview(project, sha), preview)
            binding = {key: state[key] for key in ("revision", "state_sha256")}
            with patch("backend.app.creator_music.inspect_and_decode", side_effect=AssertionError("reanalysis")):
                chosen = service.act(project, "library", {**binding, "track_sha256": sha})
            self.assertEqual(chosen["choice"]["source"], "library")
            self.assertTrue(chosen["choice"]["authorized"])
            self.assertEqual(CreatorMusic(projects, manifest).get(project), chosen)
            self.assertIsNone(CreatorMusic(projects).get(project)["choice"])
            (root / (wav_sha + ".wav")).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "do not match"):
                CreatorMusic(projects, manifest)

    def test_creative_snapshot_tracks_independent_selections(self):
        with tempfile.TemporaryDirectory() as directory:
            projects = StoryProjects(Path(directory) / "projects.db")
            pid = projects.create()["project_id"]
            projects.generate(pid, 0, "I made tea. I drew a boat. I opened my notebook.")
            projects.approve(pid, 1, True)
            refs, soundtrack = CreatorReferences(projects), CreatorMusic(projects)

            def binding(state):
                return {key: state[key] for key in ("revision", "state_sha256")}

            def snapshot():
                return soundtrack.creative_snapshot(pid, refs)

            default = snapshot()
            self.assertEqual((default["reference"], default["soundtrack"]), (None, None))
            original = b"synthetic reference bytes"
            with patch("backend.app.creator_reference.inspect_video", return_value=(None, {})):
                ref = refs.upload(pid, binding(refs.get(pid)), "clip.mp4", len(original), io.BytesIO(original))
            with patch("backend.app.creator_reference.normalize_and_analyze",
                       return_value={"status": "ready", "profile": {"median_hold_ms": 1000}}):
                ref = refs.act(pid, "analyze", binding(ref))
            ref = refs.act(pid, "select", dict(binding(ref), confirmed=True, analysis_sha256=ref["analysis"]["sha256"]))
            reference_only = snapshot()
            self.assertIsNone(reference_only["soundtrack"])
            pcm, _ = click_track(120)
            with patch("backend.app.creator_music.inspect_and_decode", return_value=(pcm, 0)):
                choice = soundtrack.upload(pid, binding(soundtrack.get(pid)), "music.wav", len(original), io.BytesIO(original))
            choice = soundtrack.act(pid, "select", dict(binding(choice), authorized=True, sync=True))
            combined = snapshot()
            self.assertEqual(combined["reference"], reference_only["reference"])
            self.assertNotEqual(combined["sha256"], reference_only["sha256"])
            refs.act(pid, "remove", binding(ref))
            soundtrack_only = snapshot()
            self.assertIsNone(soundtrack_only["reference"])
            self.assertEqual(soundtrack_only["soundtrack"], combined["soundtrack"])
            soundtrack.act(pid, "remove", binding(choice))
            cleared = snapshot()
            self.assertEqual((cleared["reference"], cleared["soundtrack"]), (None, None))
            self.assertNotEqual(cleared["sha256"], default["sha256"])
            self.assertEqual(projects.get(pid)["revision"], default["revision"])

    def test_silence_and_click_coverage(self):
        self.assertEqual(analyze_pcm(array("h", [0]) * music.RATE)["status"], "insufficient_evidence")
        for tempo in (100, 120, 150):
            with self.subTest(tempo=tempo):
                pcm, events = click_track(tempo)
                result = analyze_pcm(pcm)
                self.assertEqual(result["status"], "estimated", result["limitations"])
                self.assertAlmostEqual(result["bpm"], tempo, delta=4)
                actual = result["beats_seconds"]
                matches = sum(any(abs(t-b) < .055 for b in actual) for t in events)
                self.assertGreaterEqual(matches, len(events) - 2)
                self.assertLessEqual(sum(not any(abs(t-b) < .055 for t in events) for b in actual), 2)

    def test_annotated_audio_and_visual_alignments_differ(self):
        beats = [.5, 1, 1.5, 2, 2.5]
        near = _alignment([.49, 1.02, 2], beats, 0, 3, .055)
        far = _alignment([.7, 1.2, 2.2], beats, 0, 3, .055)
        self.assertEqual((near["matches"], far["matches"]), (3, 0))
        self.assertEqual(near["uniform_time_coverage"], far["uniform_time_coverage"])

    def test_uploaded_selection_uses_revision_and_project_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            projects = StoryProjects(Path(directory) / "projects.db")
            service = CreatorMusic(projects)
            pid, other = [projects.create()["project_id"] for _ in range(2)]
            initial = service.get(pid)
            pcm, _ = click_track(120)
            original = b"synthetic decoder input"
            with patch("backend.app.creator_music.inspect_and_decode", return_value=(pcm, 0)):
                added = service.upload(pid, initial, "track.wav", len(original), io.BytesIO(original))
            binding = {k: added[k] for k in ("revision", "state_sha256")}
            self.assertIsNone(service.composition_input(pid))
            sha = hashlib.sha256(original).hexdigest()
            self.assertEqual(added["choice"]["content_sha256"], sha)
            self.assertTrue(service.preview(pid, sha).startswith(b"RIFF"))
            with self.assertRaises(ProjectNotFound):
                service.preview(other, sha)
            with self.assertRaises(StaleRevision):
                service.act(pid, "remove", {k: initial[k] for k in binding})
            selected = service.act(pid, "select", {**binding, "authorized": True, "sync": True})
            self.assertTrue(service.composition_input(pid)["sync"])
            self.assertEqual(CreatorMusic(projects).get(pid), selected)
            service.act(pid, "remove", {k: selected[k] for k in binding})
            self.assertIsNone(service.composition_input(pid))
            with self.assertRaises(ProjectNotFound):
                service.preview(pid, sha)
            with self.assertRaises(StoryPlanError):
                service.upload(pid, initial, "track.wav", 25 * 1024 ** 2, None)
