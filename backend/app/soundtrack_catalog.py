"""Verify the rights and bytes of locally curated soundtrack catalog entries."""
import hashlib
import json
from pathlib import Path
import re

from backend.app.story_render import digest

MAX_MUSIC_BYTES = 24 * 1024 * 1024
CC0 = "https://creativecommons.org/publicdomain/zero/1.0/"


def load_catalog(path):
    """Load only explicitly cleared local recordings and verify both byte identities."""
    path = Path(path)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest["version"] != 1:
        raise ValueError("Unsupported soundtrack catalog.")
    catalog = {}
    for track in manifest["tracks"]:
        rights, analysis = track["rights"], track["analysis"]
        sha, preview_sha = rights["source_sha256"], track["preview_sha256"]
        if (rights["status"] != "cleared" or rights["license_url"] != CC0 or
                not re.fullmatch(r"[0-9a-f]{64}", sha) or not re.fullmatch(r"[0-9a-f]{64}", preview_sha) or
                sha in catalog or analysis["version"] != 1):
            raise ValueError("Invalid or uncleared soundtrack catalog entry.")
        original = (path.parent / (sha + ".mp3")).read_bytes()
        preview = (path.parent / (preview_sha + ".wav")).read_bytes()
        if (len(original) > MAX_MUSIC_BYTES or len(preview) > MAX_MUSIC_BYTES or
                hashlib.sha256(original).hexdigest() != sha or hashlib.sha256(preview).hexdigest() != preview_sha):
            raise ValueError("Soundtrack catalog bytes do not match their digests.")
        summary = dict(name=rights["title"], artist=rights["artist"], style=rights["style"], content_sha256=sha,
                       duration_seconds=analysis["duration_seconds"], bpm=analysis["bpm"])
        listening = None
        if listen_sha := track.get("listening_sha256"):
            if not re.fullmatch(r"[0-9a-f]{64}", listen_sha):
                raise ValueError("Invalid listening preview identity.")
            listen_path = path.parent / (listen_sha + ".m4a")
            if listen_path.stat().st_size > 3_000_000:
                raise ValueError("Listening preview exceeds its transfer cap.")
            listening = listen_path.read_bytes()
            if hashlib.sha256(listening).hexdigest() != listen_sha:
                raise ValueError("Listening preview does not match its digest.")
        catalog[sha] = dict(summary=summary, original=original, preview=preview, listening=listening,
                            choice=dict(source="library", name=rights["title"], content_sha256=sha,
                                        preview_sha256=preview_sha, license_sha256=digest(rights),
                                        analysis=analysis, authorized=False, sync=False))
    return catalog
