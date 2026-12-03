import base64
import hashlib
import io
import math
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json
from unittest.mock import patch
import wave

from backend.app.creator_narration import CreatorNarrations
from backend.app.story_creation import ProjectNotFound, StaleRevision, StoryProjects
from backend.app.storyplan import StoryPlanError
from backend.tests.test_story_creation_photos import upload
from backend.ui.story_creation_server import make_server


def synthetic_wav(rate=48000):
    tones = b"".join(struct.pack("<h", round(2200 * math.sin(i / 17))) for i in range(rate))
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        stream.writeframes((tones + bytes(rate // 2)) * 5)
    return output.getvalue()


class CreatorNarrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.projects = StoryProjects(Path(directory.name) / "projects.sqlite3")
        self.narrations = CreatorNarrations(self.projects)
        self.pid = self.projects.create()["project_id"]
        self.projects.generate(self.pid, 0, "I took the train. I opened my notebook. I watched the sky. I walked home. I made tea.")
        self.projects.approve(self.pid, 1, True)
        with patch("backend.app.story_photos.thumbnail", return_value=b"test"):
            uploaded = self.projects.upload_photos(self.pid, 2, [upload(i) for i in range(5)])
        self.mapping = {scene["scene_id"]: uploaded["assets"][0]["asset_id"] for scene in uploaded["plan"]["scenes"]}
        self.projects.bind_photos(self.pid, 3, self.mapping)
        self.projects.approve_media(self.pid, 4, True)

    def act(self, action, **fields):
        state = self.narrations.get(self.pid)
        return self.narrations.act(self.pid, action, dict(revision=state["revision"],
                                  state_sha256=state["state_sha256"], **fields))

    def approve(self):
        state = self.act("draft")
        self.assertEqual(len(state["script"]["plan"]["segments"]), 3)
        self.assertIsNone(state["script"]["plan"]["approved_fingerprint"])
        state = self.act("approve", confirmed=True, script_sha256=state["script"]["sha256"])
        preset = state["available_direction"]
        return self.act("direction", direction_id=preset["id"], instructions_sha256=preset["instructions_sha256"])

    def audio(self, raw=None, **overrides):
        raw = synthetic_wav() if raw is None else raw
        state = self.narrations.get(self.pid)
        fields = dict(data=base64.b64encode(raw).decode(), audio_sha256=hashlib.sha256(raw).hexdigest(),
                      authorized=True, script_sha256=state["script"]["sha256"])
        return self.act("audio", **(fields | overrides))

    def test_scope_digest_invalidations_and_alignment(self):
        self.approve()
        with self.assertRaisesRegex(StoryPlanError,"checksum"):
            self.audio(audio_sha256="0"*64)
        with self.assertRaisesRegex(StoryPlanError,"decodable PCM WAV"):
            self.audio(b"bogus wav")
        with self.assertRaisesRegex(StoryPlanError,"Authorize"):
            self.audio(authorized=False)
        attached = self.audio()
        self.assertEqual(self.audio()["audio"]["sha256"], attached["audio"]["sha256"])
        timing = self.act("alignment")
        # Synthetic tones exercise timing and receipt mechanics, not spoken-script fidelity.
        self.assertTrue(timing["alignment"]["result"]["boundaries"])
        reviewed = self.act("alignment/confirm", alignment_sha256=timing["alignment"]["sha256"],
                            boundaries=[row["after_claim_id"] for row in timing["alignment"]["result"]["boundaries"]],
                            fidelity="user_verified")
        self.assertEqual(reviewed["alignment"]["readiness"]["blockers"], [])
        restarted = CreatorNarrations(self.projects)
        self.assertEqual(restarted.get(self.pid), reviewed)
        self.assertEqual(restarted.read_audio(self.pid, attached["audio"]["sha256"]), synthetic_wav())
        other = self.projects.create()["project_id"]
        with self.assertRaises(ProjectNotFound):
            restarted.read_audio(other, attached["audio"]["sha256"])
        self.projects.bind_photos(self.pid, 5, self.mapping)
        independent = restarted.get(self.pid)
        self.assertEqual(independent["script"], reviewed["script"])
        self.assertEqual(independent["audio"], reviewed["audio"])
        self.assertIsNone(independent["alignment"])
        with self.assertRaises(StaleRevision):
            restarted.act(self.pid, "alignment", dict(revision=5, state_sha256=reviewed["state_sha256"]))
        self.projects.approve_media(self.pid, 6, True)
        self.assertIsNone(restarted.get(self.pid)["alignment"])
        self.projects.generate(self.pid, 7, "I stayed home. I watched rain.")
        self.assertIsNone(restarted.get(self.pid)["script"])

    def test_edit_rejects_unsupported_claim_and_invalidates_approval(self):
        approved = self.approve()
        self.audio()
        with self.assertRaisesRegex(StoryPlanError, "exact, distinct"):
            self.act("revise", segments=[[dict(reference_id="story-1", text="I visited Berlin.")]])
        revised = self.act("revise", segments=[[dict(reference_id="story-1", text="I took the train.")]])
        self.assertEqual(revised["script"]["plan"]["review_status"], "unreviewed")
        self.assertEqual(revised["script"]["plan"]["version"], 2)
        self.assertIsNone(revised["direction"])
        self.assertIsNone(revised["audio"])
        with self.assertRaises(StoryPlanError):
            self.act("approve", confirmed=True, script_sha256=approved["script"]["sha256"])

    def test_private_audio_route_accepts_query_without_bypassing_audio_identity(self):
        self.approve()
        raw=synthetic_wav()
        recording=self.audio(raw)["audio"]
        with make_server(self.projects, port=0) as server:
            thread=threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base=f"http://127.0.0.1:{server.server_port}/api/story-projects/{self.pid}/narration/audio/"
                for query in ("", "?utm_source=chatgpt.com"):
                    with urlopen(base+recording["sha256"]+query,timeout=5) as response:
                        self.assertEqual(response.headers.get_content_type(),"audio/wav")
                        self.assertEqual(response.read(),raw)
                req=Request(base+recording["sha256"],headers={"Range":"bytes=100-199"})
                with urlopen(req,timeout=5) as response:
                    self.assertEqual(response.status,206)
                    self.assertEqual(response.headers["Content-Range"],f"bytes 100-199/{len(raw)}")
                    self.assertEqual(response.read(),raw[100:200])
                with self.assertRaises(HTTPError) as missing:
                    urlopen(base+"0"*64+"?utm_source=chatgpt.com",timeout=5)
                self.assertEqual(missing.exception.code,404)
                missing.exception.close()
            finally:
                server.shutdown()
                thread.join()

    def test_loopback_contract(self):
        with make_server(self.projects, port=0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/api/story-projects/{self.pid}/narration"
                with urlopen(url, timeout=5) as response:
                    state = json.load(response)
                body = json.dumps({key: state[key] for key in ("revision", "state_sha256")}).encode()
                req = Request(url+"/draft", data=body, headers={"Content-Type":"application/json",
                              "Origin":"http://127.0.0.1:5173"})
                with urlopen(req, timeout=5) as response:
                    self.assertIsNotNone(json.load(response)["script"])
                with self.assertRaises(HTTPError) as stale:
                    urlopen(req, timeout=5)
                self.assertEqual(stale.exception.code, 409)
                stale.exception.close()
            finally:
                server.shutdown()
                thread.join()
