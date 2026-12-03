"""Media inventory: discover, probe and decode-check photos and videos (stdlib only)."""

from __future__ import annotations

import hashlib
import json
import re
import struct
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path

from backend.editing import EditingError
from backend.editing import qa

PHOTO_EXTS = {".jpg", ".jpeg"}
VIDEO_EXTS = {".mp4"}
_CHUNK = 1024 * 1024
_ERR_CHARS = 300

# EXIF orientation -> clockwise rotation (mirrored variants keep their rotation part).
_EXIF_ROTATION = {1: 0, 2: 0, 3: 180, 4: 180, 5: 90, 6: 90, 7: 270, 8: 270}


@dataclass(frozen=True)
class Asset:
    asset_id: str
    kind: str                  # "photo" | "video"
    rel_path: str              # relative to the media root, forward slashes
    stored_w: int
    stored_h: int
    rotation: int              # clockwise degrees: 0, 90, 180, 270
    exif_orientation: int | None
    width: int                 # post-rotation
    height: int
    aspect: float              # width / height after rotation
    duration: float | None
    fps: float | None
    has_audio: bool | None
    metadata_capture_time: str | None
    readable: bool
    decode_error: str | None
    decode_warning: str | None = None


# ---------------------------------------------------------------- hashing


def _hash_bytes(data) -> str:
    return hashlib.sha256(bytes(data)).hexdigest()


def _hash_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def asset_id(kind: str, data_or_path) -> str:
    """``paris-<kind>-<sha256[:10]>`` over file bytes (bytes in memory or a path, read in chunks)."""
    if kind not in ("photo", "video"):
        raise EditingError(f"kind must be 'photo' or 'video', got {kind!r}")
    if isinstance(data_or_path, (bytes, bytearray, memoryview)):
        digest = _hash_bytes(data_or_path)
    else:
        digest = _hash_file(data_or_path)
    return f"paris-{kind}-{digest[:10]}"


# ---------------------------------------------------------------- EXIF


def _exif_tiff(jpeg: bytes) -> bytes | None:
    """Return the TIFF block of the first Exif APP1 segment, or None."""
    if len(jpeg) < 4 or jpeg[:2] != b"\xff\xd8":
        return None
    pos, n = 2, len(jpeg)
    while pos + 4 <= n:
        if jpeg[pos] != 0xFF:
            pos += 1
            continue
        marker = jpeg[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if marker in (0xD9, 0xDA):
            return None
        seglen = struct.unpack(">H", jpeg[pos + 2:pos + 4])[0]
        if seglen < 2:
            return None
        body = jpeg[pos + 4:pos + 2 + seglen]
        if marker == 0xE1 and body[:6] == b"Exif\x00\x00":
            return body[6:]
        pos += 2 + seglen
    return None


def _read_ifd(tiff: bytes, offset: int, endian: str) -> dict[int, tuple[int, int, int]]:
    """Map tag -> (type, count, value_field_offset). Tolerant: returns what it could read."""
    entries: dict[int, tuple[int, int, int]] = {}
    if offset < 8 or offset + 2 > len(tiff):
        return entries
    count = struct.unpack(endian + "H", tiff[offset:offset + 2])[0]
    for i in range(min(count, 512)):
        base = offset + 2 + 12 * i
        if base + 12 > len(tiff):
            break
        tag, typ, cnt = struct.unpack(endian + "HHI", tiff[base:base + 8])
        entries[tag] = (typ, cnt, base + 8)
    return entries


def _tiff_endian(tiff: bytes) -> str | None:
    if len(tiff) < 8:
        return None
    if tiff[:2] == b"II":
        return "<"
    if tiff[:2] == b"MM":
        return ">"
    return None


def _short(tiff: bytes, entry, endian: str) -> int | None:
    typ, cnt, off = entry
    if typ != 3 or cnt < 1 or off + 2 > len(tiff):
        return None
    return struct.unpack(endian + "H", tiff[off:off + 2])[0]


def _ascii(tiff: bytes, entry, endian: str) -> str | None:
    typ, cnt, off = entry
    if typ != 2 or cnt < 1 or cnt > 256:
        return None
    if cnt > 4:
        if off + 4 > len(tiff):
            return None
        off = struct.unpack(endian + "I", tiff[off:off + 4])[0]
    raw = tiff[off:off + cnt]
    if len(raw) < cnt:
        return None
    text = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    return text or None


def read_exif_orientation(jpeg_bytes: bytes) -> int | None:
    """EXIF Orientation (1..8) from IFD0, or None when absent or unparseable."""
    try:
        tiff = _exif_tiff(bytes(jpeg_bytes))
        if tiff is None:
            return None
        endian = _tiff_endian(tiff)
        if endian is None:
            return None
        ifd0 = struct.unpack(endian + "I", tiff[4:8])[0]
        entry = _read_ifd(tiff, ifd0, endian).get(0x0112)
        if entry is None:
            return None
        value = _short(tiff, entry, endian)
        return value if value in range(1, 9) else None
    except (struct.error, IndexError, ValueError):
        return None


def read_exif_capture_time(jpeg_bytes: bytes) -> str | None:
    """EXIF DateTimeOriginal (IFD0 -> ExifIFD 0x8769 -> 0x9003) as stored, or None."""
    try:
        tiff = _exif_tiff(bytes(jpeg_bytes))
        if tiff is None:
            return None
        endian = _tiff_endian(tiff)
        if endian is None:
            return None
        ifd0 = struct.unpack(endian + "I", tiff[4:8])[0]
        ptr = _read_ifd(tiff, ifd0, endian).get(0x8769)
        if ptr is None or ptr[0] != 4:
            return None
        exif_off = struct.unpack(endian + "I", tiff[ptr[2]:ptr[2] + 4])[0]
        entry = _read_ifd(tiff, exif_off, endian).get(0x9003)
        return None if entry is None else _ascii(tiff, entry, endian)
    except (struct.error, IndexError, ValueError):
        return None


def post_rotation_size(w: int, h: int, rotation: int) -> tuple[int, int]:
    """Size after applying a clockwise rotation (swap for 90/270)."""
    if rotation not in (0, 90, 180, 270):
        raise EditingError(f"rotation must be 0, 90, 180 or 270, got {rotation!r}")
    return (h, w) if rotation in (90, 270) else (w, h)


# ---------------------------------------------------------------- probing


def _video_rotation(stream: dict) -> int:
    """Clockwise rotation from the display matrix (ffprobe: CCW-positive) or legacy rotate tag (CW)."""
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(round(-float(sd["rotation"]))) % 360 // 90 * 90
            except (TypeError, ValueError):
                break
    tag = (stream.get("tags") or {}).get("rotate")
    if tag is not None:
        try:
            return int(round(float(tag))) % 360 // 90 * 90
        except (TypeError, ValueError):
            pass
    return 0


def _fps(stream: dict) -> float | None:
    for key in ("avg_frame_rate", "r_frame_rate"):
        try:
            f = Fraction(str(stream.get(key)))
        except (ValueError, ZeroDivisionError):
            continue
        if f > 0:
            return round(float(f), 4)
    return None


def _video_capture_time(info: dict, stream: dict) -> str | None:
    for tags in ((info.get("format") or {}).get("tags"), stream.get("tags")):
        for k, v in (tags or {}).items():
            if k.lower() == "creation_time" and v:
                return str(v)
    return None


def _scrub(text: str, path: Path, rel: str) -> str:
    text = text or ""
    for variant in {str(path), path.as_posix(), str(path.resolve()), path.resolve().as_posix()}:
        text = text.replace(variant, rel)
    return text.strip()[-_ERR_CHARS:]


def _unreadable(aid, kind, rel, err) -> Asset:
    return Asset(aid, kind, rel, 0, 0, 0, None, 0, 0, 0.0, None, None, None, None, False, err)


def _inspect_photo(path: Path, rel: str) -> Asset:
    aid = asset_id("photo", path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        return _unreadable(aid, "photo", rel, f"read failed: {exc.__class__.__name__}")
    try:
        info = qa.probe(path)
    except EditingError as exc:
        return _unreadable(aid, "photo", rel, _scrub(str(exc), path, rel))
    streams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    if not streams:
        return _unreadable(aid, "photo", rel, "no image stream")
    sw, sh = int(streams[0].get("width") or 0), int(streams[0].get("height") or 0)
    orient = read_exif_orientation(data)
    rot = _EXIF_ROTATION.get(orient or 1, 0)
    w, h = post_rotation_size(sw, sh, rot)
    problems = _decode_one_frame(path)
    err = _scrub("; ".join(problems), path, rel) if problems else None
    return Asset(aid, "photo", rel, sw, sh, rot, orient, w, h, (w / h) if h else 0.0,
                 None, None, None, read_exif_capture_time(data), err is None, err)


def _decode_one_frame(path: Path) -> list[str]:
    try:
        res = qa.run_ffmpeg(["-v", "error", "-xerror", "-i", path, "-frames:v", "1", "-f", "null", "-"],
                            timeout=120)
    except EditingError as exc:
        return [str(exc)]
    text = (res.stderr or "").strip()
    return [text] if text else []


_DECODER_ERROR = re.compile(
    r"error while decoding|invalid nal|corrupt|conceal|invalid data|invalid argument|"
    r"moov atom not found|truncat|missing picture|no frame|decode_slice|"
    r"error splitting|partial file|reference picture missing|non-existing pps|"
    r"co located pocs|mb_type|out of range|overread|cabac|decoding error|"
    r"error submitting|could not find codec|failed to open",
    re.IGNORECASE)
_TIMESTAMP_ONLY = re.compile(
    r"non[- ]monotonic|monotonically increasing|\bdts\b|\bpts\b|timestamp|"
    r"past duration too large|too many packets buffered|application provided invalid",
    re.IGNORECASE)


def classify_decode_stderr(text: str) -> tuple[list[str], list[str]]:
    """Split ffmpeg stderr into (decoder errors, timestamp-only warnings).

    Lines that match a decoder-error pattern are errors. Timestamp/muxer lines are
    warnings. Any other non-empty line is treated as an error (fail closed).
    """
    errors: list[str] = []
    warnings: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _DECODER_ERROR.search(line):
            errors.append(line)
        elif _TIMESTAMP_ONLY.search(line):
            warnings.append(line)
        else:
            errors.append(line)
    return errors, warnings


def _summarise(lines: list[str]) -> list[str]:
    """Collapse repeated lines (differing only in digits) into one with a count."""
    seen: dict[str, list] = {}
    for ln in lines:
        key = re.sub(r"\d+", "#", re.sub(r"\[[^\]]*@[^\]]*\]\s*", "", ln))
        if key in seen:
            seen[key][1] += 1
        else:
            seen[key] = [key, 1]
    return [k if n == 1 else f"{k} (x{n})" for k, n in seen.values()]


def _decode_stream(path: Path, selector: list[str]) -> tuple[list[str], list[str]]:
    # No -xerror: a muxer timestamp complaint must not abort the decode. vfr drops
    # duplicate-timestamp frames at the null sink, which silences that complaint.
    args = ["-v", "error", "-i", path, *selector, "-fps_mode", "vfr", "-f", "null", "-"]
    try:
        res = qa.run_ffmpeg(args, timeout=qa.DEFAULT_TIMEOUT_S)
    except EditingError as exc:
        return [str(exc)], []
    errors, warnings = classify_decode_stderr(res.stderr or "")
    return _summarise(errors), _summarise(warnings)


def source_decode_check(path: Path, has_audio: bool) -> tuple[list[str], list[str]]:
    """Decode the video (and audio) stream separately; return (errors, warnings)."""
    errors, warnings = _decode_stream(path, ["-map", "0:v:0", "-an"])
    if has_audio:
        a_err, a_warn = _decode_stream(path, ["-map", "0:a:0", "-vn"])
        errors += [f"audio: {e}" for e in a_err]
        warnings += [f"audio: {w}" for w in a_warn]
    return errors, warnings


def _inspect_video(path: Path, rel: str) -> Asset:
    aid = asset_id("video", path)
    try:
        info = qa.probe(path)
    except EditingError as exc:
        return _unreadable(aid, "video", rel, _scrub(str(exc), path, rel))
    streams = info.get("streams", [])
    vids = [s for s in streams if s.get("codec_type") == "video"]
    if not vids:
        return _unreadable(aid, "video", rel, "no video stream")
    v = vids[0]
    sw, sh = int(v.get("width") or 0), int(v.get("height") or 0)
    rot = _video_rotation(v)
    w, h = post_rotation_size(sw, sh, rot)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    errors, warnings = source_decode_check(path, has_audio)
    err = _scrub("; ".join(errors), path, rel) if errors else None
    warn = _scrub("; ".join(warnings), path, rel) if warnings else None
    dur = qa._duration_s(v, info.get("format", {}))
    return Asset(aid, "video", rel, sw, sh, rot, None, w, h, (w / h) if h else 0.0,
                 None if dur is None else round(dur, 4), _fps(v),
                 has_audio, _video_capture_time(info, v), err is None, err, warn)


# ---------------------------------------------------------------- public API


def _repo_rel(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except ValueError:
        return path.name


def scan(media_root: Path, repo_root: Path) -> list[Asset]:
    """Inventory ``photos/`` and ``videos/`` under ``media_root``, sorted by rel_path."""
    media_root, repo_root = Path(media_root), Path(repo_root)
    if not media_root.is_dir():
        raise EditingError(f"media folder is missing: {_repo_rel(media_root, repo_root)}")
    for sub in ("photos", "videos"):
        if not (media_root / sub).is_dir():
            raise EditingError(f"media folder is missing: {_repo_rel(media_root / sub, repo_root)}")
    found: list[tuple[str, Path, str]] = []
    for sub, kind, exts in (("photos", "photo", PHOTO_EXTS), ("videos", "video", VIDEO_EXTS)):
        for p in (media_root / sub).iterdir():
            if p.is_file() and p.suffix.lower() in exts:
                found.append((f"{sub}/{p.name}", p, kind))
    found.sort(key=lambda t: t[0])
    return [(_inspect_photo if kind == "photo" else _inspect_video)(p, rel) for rel, p, kind in found]


def write_inventory(assets, run_dir: Path) -> Path:
    """Write ``inventory.json`` into ``run_dir`` (created if needed; refuses to overwrite)."""
    run_dir = Path(run_dir)
    out = run_dir / "inventory.json"
    if out.exists():
        raise EditingError(f"output already exists: {out.name} in {run_dir.name}")
    run_dir.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "assets": [asdict(a) for a in assets]}
    with open(out, "x", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return out


def summary_table(assets) -> str:
    """Plain-text table keyed by asset ID. No paths, no timestamps."""
    head = ["asset_id", "kind", "stored", "rot", "exif", "post", "aspect", "dur_s", "fps",
            "audio", "meta_time", "readable"]
    rows = [head]
    for a in assets:
        rows.append([
            a.asset_id, a.kind, f"{a.stored_w}x{a.stored_h}", str(a.rotation),
            "-" if a.exif_orientation is None else str(a.exif_orientation),
            f"{a.width}x{a.height}", f"{a.aspect:.3f}",
            "-" if a.duration is None else f"{a.duration:.2f}",
            "-" if a.fps is None else f"{a.fps:g}",
            "-" if a.has_audio is None else ("yes" if a.has_audio else "no"),
            "yes" if a.metadata_capture_time else "no",
            "yes" if a.readable else "NO",
        ])
    widths = [max(len(r[i]) for r in rows) for i in range(len(head))]
    return "\n".join("  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip() for r in rows)
