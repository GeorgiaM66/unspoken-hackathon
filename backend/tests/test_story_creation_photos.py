import base64
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zlib

from backend.app.story_creation import ProjectNotFound, StaleRevision, StoryProjects, canonical
from backend.app.story_photos import MAX_PHOTO_BYTES, RENDER_CONFIG_VERSION, UploadError, _check_creator_photo
from backend.tests import jpeg_calibration_fixtures as jf
from backend.ui.photo_intake import PhotoRefusal
from backend.app.storyplan import AssetManifest, StoryPlan, StoryPlanError
from backend.ui.story_creation_server import make_server


def upload(color, *, bad_pixels=False, width=320, height=320, mode=2):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, mode, 0, 0, 0)
    pixel = {2: bytes((color, 40, 80)), 3: b"\0", 6: bytes((color, 40, 80, 128))}[mode]
    pixels = (b"\0" + pixel * width) * height
    palette = chunk(b"PLTE", bytes((color, 40, 80))) if mode == 3 else b""
    raw = (bytes.fromhex("89504e470d0a1a0a") + chunk(b"IHDR", header)
           + palette + chunk(b"IDAT", b"invalid zlib" if bad_pixels else zlib.compress(pixels)) + chunk(b"IEND", b""))
    return {"name": f"photo-{color}.png", "data": base64.b64encode(raw).decode()}


class CreatorJPEGStructureTests(unittest.TestCase):
    def test_indexed_two_image_jpeg_only_accepts_exact_complete_components(self):
        jpeg = bytes(jf.build_jpeg(width=320, height=320))
        for order, endian in ((">", b"MM"), ("<", b"II")):
            def pack(fmt, *values):
                return struct.pack(order + fmt, *values)

            tags = pack("H", 2) + pack("HHII", 0xb001, 4, 1, 2) + pack("HHII", 0xb002, 7, 32, 38) + pack("I", 0)
            prefix = b"MPF\0" + endian + pack("HI", 42, 8) + tags
            first_size = len(jpeg) + 4 + len(prefix) + 32
            entries = pack("IIIHH", 0x30000, first_size, 0, 0, 0) + pack("IIIHH", 0, len(jpeg), first_size - 10, 0, 0)
            payload = prefix + entries
            segment = b"\xff\xe2" + struct.pack(">H", len(payload) + 2) + payload
            composite = jpeg[:2] + segment + jpeg[2:] + jpeg
            self.assertEqual(_check_creator_photo(composite, ".jpeg").data, _check_creator_photo(jpeg, ".jpg").data)
            for bad in (jpeg + jpeg, composite[:-2], composite + b"x", composite[:first_size] + b"x" * len(jpeg)):
                with self.assertRaises(PhotoRefusal):
                    _check_creator_photo(bad, ".jpg")


@unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required for photo pixel decoding")
class StoryPhotoTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.database = Path(folder.name) / "stories.db"
        self.projects = StoryProjects(self.database)
        self.project_id = self.projects.create()["project_id"]

    def story(self):
        self.projects.generate(self.project_id, 0, "The train arrived. We walked. We ate. We rested. We left.")
        return self.projects.approve(self.project_id, 1, True)

    def photos(self):
        self.story()
        return self.projects.upload_photos(self.project_id, 2, [upload(i) for i in range(5)])

    def bind(self):
        photos = self.photos()
        assignments = {scene["scene_id"]: asset["asset_id"]
                       for scene, asset in zip(photos["plan"]["scenes"], reversed(photos["assets"]))}
        return self.projects.bind_photos(self.project_id, 3, assignments)

    def test_binding_and_approval_survive_restart_and_preserve_bytes(self):
        bound = self.bind()
        restarted = StoryProjects(self.database)
        self.assertEqual(restarted.get(self.project_id), bound)
        approved = restarted.approve_media(self.project_id, 4, True)
        self.assertEqual(StoryProjects(self.database).get(self.project_id), approved)
        receipt = approved["media_approval"]
        self.assertEqual(receipt["draft_revision"], 4)
        self.assertEqual(receipt["render_config"], RENDER_CONFIG_VERSION)
        self.assertEqual(receipt["plan_sha256"], hashlib.sha256(
            canonical(approved["binding"]["approved_plan"]).encode()).hexdigest())
        self.assertEqual(receipt["assignments"], bound["binding"]["assignments"])
        plan = StoryPlan.from_dict(approved["binding"]["approved_plan"])
        plan.validate(AssetManifest.from_dict(bound["binding"]["manifest"]), for_export=True)
        self.assertEqual(plan.total_duration_seconds, 30)
        for index, asset in enumerate(approved["assets"]):
            raw = base64.b64decode(upload(index)["data"])
            with closing(sqlite3.connect(self.database)) as db:
                stored, = db.execute("SELECT original FROM story_photos WHERE project_id=? AND asset_id=?",
                                     (self.project_id, asset["asset_id"])).fetchone()
            self.assertEqual(stored, raw)
            self.assertEqual(receipt["assets"][asset["asset_id"]], hashlib.sha256(raw).hexdigest())
            self.assertTrue(restarted.photo_preview(self.project_id, asset["asset_id"]).startswith(b"\x89PNG"))

    def test_invalid_count_wrong_project_and_corrupt_pixels_rejected(self):
        self.projects.generate(self.project_id, 0, "One scene only.")
        with self.assertRaisesRegex(StoryPlanError, "exactly five story scenes"):
            self.projects.upload_photos(self.project_id, 1, [upload(i) for i in range(5)])
        self.projects = StoryProjects(self.database)
        self.project_id = self.projects.create()["project_id"]
        self.story()
        with self.assertRaisesRegex(StoryPlanError, "exactly five"):
            self.projects.upload_photos(self.project_id, 2, [upload(1)])
        with self.assertRaisesRegex(StoryPlanError, "pixels could not be decoded"):
            self.projects.upload_photos(self.project_id, 2, [upload(0, bad_pixels=True), *[upload(i) for i in range(1, 5)]])
        self.assertEqual(self.projects.get(self.project_id)["assets"], [])
        with self.assertRaisesRegex(StoryPlanError, "Use a JPG or PNG"):
            self.projects.upload_photos(self.project_id, 2, [
                {"name": "not-a-photo.jpg", "data": "dGV4dA=="}, *[upload(i) for i in range(1, 5)]])
        project = self.projects.upload_photos(self.project_id, 2, [upload(i) for i in range(5)])
        other = self.projects.create()["project_id"]
        asset = project["assets"][0]["asset_id"]
        with self.assertRaises(ProjectNotFound):
            self.projects.photo_preview(other, asset)
        with make_server(self.projects, port=0) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/api/story-projects"
                with urlopen(f"{url}/{self.project_id}/photos/{asset}", timeout=5) as response:
                    self.assertEqual(response.headers.get_content_type(), "image/png")
                with self.assertRaises(HTTPError) as failure:
                    urlopen(f"{url}/{other}/photos/{asset}", timeout=5)
                self.assertEqual(failure.exception.code, 404)
                failure.exception.close()
            finally:
                server.shutdown()
                worker.join()

    def test_replacement_and_scene_edits_invalidate_approval(self):
        bound = self.bind()
        self.projects.approve_media(self.project_id, 4, True)
        replaced = self.projects.upload_photos(self.project_id, 5, [upload(i) for i in range(5, 10)])
        self.assertIsNone(replaced["media_approval"])
        self.assertIsNone(replaced["binding"])
        with self.assertRaises(StaleRevision):
            self.projects.approve_media(self.project_id, 4, True)
        with self.assertRaises(StoryPlanError):
            self.projects.bind_photos(self.project_id, 6, bound["binding"]["assignments"])
        assignments = {s["scene_id"]: a["asset_id"] for s, a in zip(replaced["plan"]["scenes"], replaced["assets"])}
        self.projects.bind_photos(self.project_id, 6, assignments)
        approved = self.projects.approve_media(self.project_id, 7, True)
        ordered = [{"scene_id": s["scene_id"], "caption": s["caption"]}
                   for s in reversed(approved["plan"]["scenes"])]
        ordered[0]["caption"] = "We went home."
        revised = self.projects.revise(self.project_id, 8, ordered)
        self.assertIsNone(revised["approval"])
        self.assertIsNone(revised["media_approval"])
        self.assertIsNone(revised["binding"])
        self.assertEqual(revised["plan"]["scenes"][0]["caption"], "We went home.")

    def test_explicit_approval_checks_original_bytes(self):
        bound = self.bind()
        with self.assertRaises(StoryPlanError):
            self.projects.approve_media(self.project_id, 4, False)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE story_photos SET original=? WHERE project_id=? AND asset_id=?",
                       (b"tampered", self.project_id, bound["assets"][0]["asset_id"]))
        with self.assertRaisesRegex(StoryPlanError, "missing or changed"):
            self.projects.approve_media(self.project_id, 4, True)

    def test_upload_binding_and_approval_http_routes(self):
        self.story()
        with make_server(self.projects, port=0) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            endpoint = f"http://127.0.0.1:{server.server_port}/api/story-projects/{self.project_id}"

            def post(action, body):
                request = Request(f"{endpoint}/{action}", data=json.dumps(body).encode(), headers={
                    "Content-Type": "application/json", "Origin": "http://127.0.0.1:5173",
                })
                with urlopen(request, timeout=10) as response:
                    return json.load(response)

            try:
                project = post("photos", {"revision": 2, "photos": [upload(i) for i in range(5)]})
                mapping = {scene["scene_id"]: asset["asset_id"]
                           for scene, asset in zip(project["plan"]["scenes"], project["assets"])}
                bound = post("bind", {"revision": 3, "assignments": mapping})
                approved = post("approve-media", {"revision": bound["revision"], "confirmed": True})
                self.assertEqual(approved["media_approval"]["assignments"], mapping)
                with urlopen(endpoint.rsplit("/", 1)[0], timeout=5) as response:
                    summary, = json.load(response)["projects"]
                self.assertEqual(summary["project_id"], self.project_id)
                self.assertEqual(summary["title"], approved["story"])
                self.assertEqual(summary["photo_count"], 5)
                self.assertEqual(summary["status"], "Ready to create")
                with urlopen(endpoint, timeout=5) as response:
                    self.assertEqual(json.load(response), approved)
                post("rename", {"title": "Madrid drafts"})
                with urlopen(endpoint, timeout=5) as response:
                    renamed = json.load(response)
                self.assertEqual(renamed, {**approved, "title": "Madrid drafts"})
                self.assertEqual(StoryProjects(self.database).list_projects()[0]["title"], "Madrid drafts")
                with self.assertRaises(HTTPError) as refused:
                    post("delete", {"confirmed": False})
                self.assertEqual(refused.exception.code, 400)
                refused.exception.close()
                post("delete", {"confirmed": True})
                self.assertEqual(StoryProjects(self.database).list_projects(), [])
                with self.assertRaises(ProjectNotFound):
                    self.projects.get(self.project_id)
                with closing(sqlite3.connect(self.database)) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM story_photos").fetchone()[0], 5)
            finally:
                server.shutdown()
                worker.join()

    def test_dimension_error_names_rejected_file_and_keeps_batch_atomic(self):
        self.story()
        photos = [upload(0, width=1600, height=1000), upload(1, width=441, height=57),
                  *[upload(i) for i in range(2, 5)]]
        photos[1]["name"] = "private/folder/diagram (1).png"
        with self.assertRaises(UploadError) as failure:
            self.projects.upload_photos(self.project_id, 2, photos)
        error = failure.exception
        self.assertEqual((error.code, error.index, error.filename), ("UPLOAD_DIMENSIONS", 2, "diagram _1_.png"))
        self.assertIn("441 × 57", str(error))
        self.assertEqual(self.projects.get(self.project_id)["assets"], [])
        photos[1] = upload(1, mode=3)
        photos[2] = upload(2, mode=6)
        self.assertEqual(len(self.projects.upload_photos(self.project_id, 2, photos)["assets"]), 5)

    def test_over_limit_reports_size_separately(self):
        self.story()
        big = {"name": "large.png", "data": base64.b64encode(b"z" * (MAX_PHOTO_BYTES + 1)).decode()}
        with self.assertRaises(UploadError) as failure:
            self.projects.upload_photos(self.project_id, 2, [big, *[upload(i) for i in range(1, 5)]])
        self.assertEqual((failure.exception.code, failure.exception.filename), ("UPLOAD_SIZE", "large.png"))
        self.assertEqual(self.projects.get(self.project_id)["assets"], [])
