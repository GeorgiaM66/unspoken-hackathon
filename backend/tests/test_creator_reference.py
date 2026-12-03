from io import BytesIO
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from backend.app.creator_reference import MAX_REFERENCE_BYTES, CreatorReferences, inspect_video, normalize_and_analyze
from backend.app.story_creation import StaleRevision, StoryProjects
from backend.app.story_render import _try_job_lock
from backend.app.storyplan import StoryPlanError
from backend.tests.test_story_creation_photos import upload


class CreatorReferenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.projects = StoryProjects(Path(temp.name) / "projects.db")
        self.references = CreatorReferences(self.projects)
        self.pid = self.projects.create()["project_id"]
        self.projects.generate(self.pid, 0, "I took the train. I opened my notebook. I made tea. I walked home. I watched rain.")
        self.projects.approve(self.pid, 1, True)

    def act(self, action, **fields):
        state = self.references.get(self.pid)
        return self.references.act(self.pid, action, dict(revision=state["revision"],
                                   state_sha256=state["state_sha256"], **fields))

    def upload(self, content=b"synthetic metadata fixture"):
        with patch("backend.app.creator_reference.inspect_video", return_value=(None, {"duration_seconds": 15})):
            state = self.references.get(self.pid)
            return self.references.upload(self.pid, state, "../reference.mp4", len(content), BytesIO(content))

    def test_reference_persistence_selection_and_invalidation(self):
        uploaded = self.upload()
        self.assertEqual(uploaded["asset"]["name"], "reference.mp4")
        self.assertIsNone(uploaded["analysis"])
        other = self.projects.create()["project_id"]
        self.assertIsNone(self.references.get(other)["asset"])
        with patch("backend.app.creator_reference.normalize_and_analyze",
                   return_value={"status": "ready", "profile": {"version": 1, "median_hold_ms": 4000}}) as analyzer:
            analyzed = self.act("analyze")
            self.act("analyze")
            analyzer.assert_called_once()
        selected = self.act("select", confirmed=True, analysis_sha256=analyzed["analysis"]["sha256"])
        reopened = CreatorReferences(self.projects)
        self.assertEqual(reopened.get(self.pid), selected)
        projection = reopened.selected_rhythm(self.pid)
        self.assertEqual(set(projection), {"version", "selection_sha256", "rhythm"})
        self.assertIsNone(reopened.selected_rhythm(other))
        with patch("backend.app.story_photos.thumbnail", return_value=b"test preview"):
            media = self.projects.upload_photos(self.pid, 2, [upload(i) for i in range(5)])
        self.projects.bind_photos(self.pid, 3, {scene["scene_id"]: media["assets"][0]["asset_id"]
                                                for scene in media["plan"]["scenes"]})
        self.assertEqual(reopened.selected_rhythm(self.pid), projection)
        self.projects.generate(self.pid, 4, "I traveled by bus. I watched the sky.")
        fresh = reopened.get(self.pid)
        self.assertEqual(fresh["analysis"], selected["analysis"])
        self.assertIsNone(fresh["selection"])
        with self.assertRaises(StaleRevision):
            reopened.act(self.pid, "remove", dict(revision=2, state_sha256=selected["state_sha256"]))
        self.upload(b"replacement local test media")
        self.assertIsNone(reopened.get(self.pid)["analysis"])
        removed = self.act("remove")
        self.assertIsNone(removed["asset"])
        self.assertIsNone(removed["selection"])

    def test_duplicate_refusal_failed_retry_and_insufficient_evidence(self):
        self.upload()
        with _try_job_lock(self.references.root / "analysis.lock", create=True):
            with self.assertRaisesRegex(StoryPlanError, "already running"):
                self.act("analyze")
        with patch("backend.app.creator_reference.normalize_and_analyze", side_effect=StoryPlanError("Fixture decoder error.")):
            self.assertEqual(self.act("analyze")["analysis"]["report"]["status"], "failed")
        with patch("backend.app.creator_reference.normalize_and_analyze",
                   return_value={"status": "insufficient_evidence", "profile": None}):
            retried = self.act("analyze")
        self.assertEqual(retried["analysis"]["report"]["status"], "insufficient_evidence")
        with self.assertRaises(StoryPlanError):
            self.act("select", confirmed=True, analysis_sha256=retried["analysis"]["sha256"])

    def test_bad_container_rejected_without_reading_a_decoder(self):
        path = self.references.root / "bogus.mp4"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"not actually a video")
        with self.assertRaisesRegex(StoryPlanError, "Choose a supported MP4"):
            inspect_video(path)

    def test_large_upload_is_streamed_and_oversize_fails_before_read(self):
        state = self.references.get(self.pid)
        size = 25 * 1024 * 1024
        remaining = size

        class Stream:
            def read(inner_self, count):
                nonlocal remaining
                self.assertLessEqual(count, 1024 * 1024)
                remaining -= count
                return b"x" * count

        with self.assertRaisesRegex(StoryPlanError, "200 MiB"):
            self.references.upload(self.pid, state, "clip.mov", MAX_REFERENCE_BYTES + 1, None)
        with patch("backend.app.creator_reference.inspect_video", return_value=(None, {})):
            uploaded = self.references.upload(self.pid, state, "clip.mov", size, Stream())
        self.assertEqual(uploaded["asset"]["bytes"], size)
        self.assertEqual(remaining, 0)
        self.assertEqual(list((self.references.root / self.pid).glob("*.upload")), [])

    def test_interrupted_upload_does_not_replace_asset(self):
        uploaded = self.upload()
        with self.assertRaisesRegex(StoryPlanError, "interrupted"):
            self.references.upload(self.pid, uploaded, "clip.mp4", 64, BytesIO(b"partial"))
        self.assertEqual(self.references.get(self.pid), uploaded)
        self.assertEqual(list((self.references.root / self.pid).glob("*.upload")), [])

    def test_normalization_failure_cleans_up_partial_proxy(self):
        self.references.root.mkdir()
        path = self.references.root / "original.mp4"
        path.write_bytes(b"original bytes")
        for failure, message in [
            (subprocess.TimeoutExpired("ffmpeg", 75), "took too long"),
            (subprocess.CalledProcessError(1, "ffmpeg"), "could not be prepared"),
        ]:
            def fail(command, **kwargs):
                Path(command[-1]).write_bytes(b"partial")
                raise failure

            with self.subTest(message=message), patch("backend.app.creator_reference.inspect_video",
                    return_value=(None, {})), patch("backend.app.creator_reference._tool", return_value="ffmpeg"), patch(
                    "backend.app.creator_reference.subprocess.run", side_effect=fail):
                with self.assertRaisesRegex(StoryPlanError, message):
                    normalize_and_analyze(path)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(path.read_bytes(), b"original bytes")
