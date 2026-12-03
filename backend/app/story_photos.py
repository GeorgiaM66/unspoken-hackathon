"""Validate Creator uploads and derive metadata-free preview thumbnails."""

import base64
import hashlib
from pathlib import PurePosixPath
import struct
import subprocess

from backend.app import jpeg_sanitizer
from backend.app.renderer import executable
from backend.app.storyplan import StoryPlanError
from backend.ui.photo_intake import PhotoRefusal, check_photo, png_dimensions, safe_display_name, sniff


PHOTO_COUNT = 5
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_UPLOAD_BODY = PHOTO_COUNT * (4 * ((MAX_PHOTO_BYTES + 2) // 3) + 1024)
RENDER_CONFIG_VERSION = "creator-photo-720x1280-30fps-900f-v1"

class UploadError(StoryPlanError):
    def __init__(self, code, message, *, index=None, filename=None):
        self.code, self.index, self.filename = code, index, filename
        super().__init__(f"Photo {index} ({filename}): {message}" if index is not None else message)


PHOTO_ERRORS = {
    "UPLOAD_TYPE": "Use a JPG or PNG image.",
    "UPLOAD_MISMATCH": "The image format does not match its file extension. Choose the original JPG or PNG.",
    "UPLOAD_CORRUPT": "The image structure is invalid. Choose another original JPG or PNG.",
    "UPLOAD_JPEG_UNSUPPORTED": "This JPEG encoding is unsupported. Choose a baseline JPEG or PNG.",
    "UPLOAD_DIMENSIONS": "The shorter side must be at least 320 pixels, each side at most 12,000 pixels, and the image at most 60 megapixels.",
}


def _mpf_primary(raw):
    """Extract a primary JPEG only from a bounded, contiguous two-image MPF index."""
    pos = 2
    while pos + 4 <= len(raw) and raw[pos] == 0xff:
        marker, length = raw[pos + 1], int.from_bytes(raw[pos + 2:pos + 4], "big")
        end = pos + 2 + length
        if marker == 0xda or length < 2 or end > len(raw):
            break
        if marker == 0xe2 and raw[pos + 4:pos + 8] == b"MPF\0" and end >= pos + 16:
            base = pos + 8
            index = memoryview(raw)[base:end]
            try:
                order = {b"MM": ">", b"II": "<"}[bytes(index[:2])]
                magic, offset = struct.unpack_from(order + "HI", index, 2)
                count, = struct.unpack_from(order + "H", index, offset)
                if magic != 42 or offset < 8 or not 1 <= count <= 16:
                    break
                tags = {}
                for entry in range(count):
                    tag, kind, size, value = struct.unpack_from(order + "HHII", index, offset + 2 + entry * 12)
                    if tag in tags:
                        raise ValueError
                    tags[tag] = kind, size, value
                entry_kind, entry_size, entries = tags[0xb002]
                if (tags[0xb001] != (4, 1, 2) or (entry_kind, entry_size) != (7, 32)
                        or entries < offset + 2 + count * 12 + 4):
                    break
                _, first_size, first_offset, _, _ = struct.unpack_from(order + "IIIHH", index, entries)
                _, second_size, second_offset, _, _ = struct.unpack_from(order + "IIIHH", index, entries + 16)
                if (first_offset != 0 or first_size <= end or base + second_offset != first_size
                        or second_size < 4 or first_size + second_size != len(raw)):
                    break
                # Reject arbitrary suffixes and malformed auxiliary JPEGs without decoding their pixels.
                jpeg_sanitizer.sanitize_jpeg(raw[first_size:])
                return raw[:first_size]
            except (KeyError, ValueError, struct.error, jpeg_sanitizer.JpegRefusal):
                break
        pos = end
    raise PhotoRefusal("UPLOAD_CORRUPT", "JPEG_TRAILING_DATA")


def _check_creator_photo(raw, extension):
    try:
        return check_photo(raw, extension)
    except PhotoRefusal as error:
        if error.rule != "JPEG_TRAILING_DATA":
            raise
    return check_photo(_mpf_primary(raw), extension)


def thumbnail(data):
    try:
        ffmpeg = executable("ffmpeg")
    except ValueError:
        raise UploadError("UPLOAD_DECODER_MISSING", "Put FFmpeg on the local service PATH and restart the service.") from None
    try:
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-xerror", "-threads", "1",
             "-i", "pipe:0", "-map", "0:v:0", "-frames:v", "1", "-map_metadata", "-1",
             "-filter_threads", "1", "-vf", "scale=320:320:force_original_aspect_ratio=decrease",
             "-c:v", "png", "-threads", "1", "-f", "image2pipe", "pipe:1"],
            input=data, capture_output=True, timeout=20, check=True,
        )
    except subprocess.TimeoutExpired:
        raise UploadError("UPLOAD_DECODE_TIMEOUT", "Image decoding timed out. Try a different photo.") from None
    except OSError:
        raise UploadError("UPLOAD_DECODER_UNAVAILABLE", "The local service could not start FFmpeg. Check the installation and restart.") from None
    except subprocess.CalledProcessError:
        raise UploadError("UPLOAD_DECODE_FAILED", "The image pixels could not be decoded. Choose another photo.") from None
    if not result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
        raise UploadError("UPLOAD_DECODE_FAILED", "The image pixels could not be decoded. Choose another photo.")
    return result.stdout


def checked_uploads(uploads, *, expected_count=PHOTO_COUNT, max_bytes=MAX_PHOTO_BYTES):
    if not isinstance(uploads, list) or len(uploads) != expected_count:
        raise UploadError("UPLOAD_COUNT", "Choose exactly five JPG or PNG photos.")
    checked = {}
    for index, item in enumerate(uploads, 1):
        if (not isinstance(item, dict) or item.keys() != {"name", "data"}
                or not isinstance(item["name"], str) or len(item["name"]) > 255
                or not isinstance(item["data"], str)):
            raise UploadError("UPLOAD_PAYLOAD", "Invalid photo upload data.", index=index, filename="photo")
        name = safe_display_name(item["name"])
        if len(item["data"]) > 4 * ((max_bytes + 2) // 3):
            raise UploadError("UPLOAD_SIZE", f"Each file must be at most {max_bytes:,} bytes.", index=index, filename=name)
        try:
            raw = base64.b64decode(item["data"], validate=True)
            if not 0 < len(raw) <= max_bytes:
                raise UploadError("UPLOAD_SIZE", f"Choose a nonempty image of at most {max_bytes:,} bytes.")
            photo = _check_creator_photo(raw, PurePosixPath(name).suffix)
            preview = thumbnail(photo.data)
        except PhotoRefusal as error:
            reason = PHOTO_ERRORS[error.code]
            if error.code == "UPLOAD_DIMENSIONS" and sniff(raw) == "png":
                width, height = png_dimensions(raw)
                reason = f"Image is {width} × {height} pixels. {reason}"
            raise UploadError(error.code, reason, index=index, filename=name) from None
        except UploadError as error:
            raise UploadError(error.code, str(error), index=index, filename=name) from None
        except ValueError:
            raise UploadError("UPLOAD_ENCODING", "The file upload was incomplete or invalid. Select it again.",
                              index=index, filename=name) from None
        source_sha256 = hashlib.sha256(raw).hexdigest()
        asset_id = f"photo-{source_sha256}"
        if asset_id in checked:
            raise UploadError("UPLOAD_DUPLICATE", "Choose five different photo files.", index=index, filename=name)
        record = dict(asset_id=asset_id, sha256=source_sha256, name=name, width=photo.width,
                      height=photo.height, bytes=len(raw), kind=photo.kind)
        checked[asset_id] = (record, raw, preview)
    return list(checked.values())


def verify_original(raw, expected_sha256):
    if raw is None or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise StoryPlanError("An uploaded photo is missing or changed. Upload and review the photo set again.")
