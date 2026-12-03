"""Gradio-free validation and normalization of uploaded photo bytes (CP-4C).

Reuses the existing JPEG sanitizer chain and the structural image preflight.
Dimensions are read from headers only; no pixel data is decoded.
"""
from __future__ import annotations

import hashlib
import re
import struct
from dataclasses import dataclass

from backend.app import jpeg_output_validator, jpeg_sanitizer, vision_provider

MIN_PHOTOS, MAX_PHOTOS = 5, 10
MAX_FILE_BYTES = vision_provider._MAX_IMAGE_BYTES  # 20 MiB
MAX_TOTAL_BYTES = 120 * 1024 * 1024
MIN_SHORT_SIDE, MAX_SIDE, MAX_PIXELS = 320, 12000, 60_000_000
DISPLAY_NAME_MAX = 60
# Limits above are module attributes read at call time, so tests can patch them.

_PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
_UNSUPPORTED_JPEG_RULES = frozenset({
    'JPEG_PROGRESSIVE', 'JPEG_ARITHMETIC', 'JPEG_LOSSLESS', 'JPEG_HIERARCHICAL'})
_EXTENSION_KIND = {'.jpg': 'jpg', '.jpeg': 'jpg', '.png': 'png'}
_UNSAFE_NAME_CHARS = re.compile(r'[^A-Za-z0-9._ -]')


@dataclass(frozen=True)
class CheckedPhoto:
    kind: str      # 'jpg' or 'png'
    data: bytes    # bytes to store: sanitized JPEG, or the original PNG
    width: int
    height: int
    sha256: str    # digest of the ORIGINAL upload bytes
    size: int      # original size in bytes


class PhotoRefusal(Exception):
    """code: UPLOAD_TYPE | UPLOAD_MISMATCH | UPLOAD_CORRUPT |
    UPLOAD_JPEG_UNSUPPORTED | UPLOAD_DIMENSIONS. rule: reused validator code."""

    def __init__(self, code, rule=None):
        super().__init__(code if rule is None else f'{code}:{rule}')
        self.code = code
        self.rule = rule


def safe_display_name(raw):
    text = '' if raw is None else str(raw)
    text = re.split(r'[\\/]', text)[-1]
    text = _UNSAFE_NAME_CHARS.sub('_', text)
    text = text.lstrip('. ')
    if len(text) > DISPLAY_NAME_MAX:
        dot = text.rfind('.')
        ext = text[dot:] if 0 < dot and len(text) - dot <= 10 else ''
        text = text[:DISPLAY_NAME_MAX - len(ext)] + ext
    return text or 'photo'


def sniff(raw):
    if raw[:8] == _PNG_SIGNATURE:
        return 'png'
    if raw[:2] == b'\xff\xd8':
        return 'jpg'
    return None


def png_dimensions(raw):
    """Width and height from the IHDR chunk of a PNG."""
    if len(raw) < 24 or raw[:8] != _PNG_SIGNATURE or raw[12:16] != b'IHDR':
        raise PhotoRefusal('UPLOAD_CORRUPT', 'PNG_IHDR')
    return struct.unpack('>II', raw[16:24])


def jpeg_dimensions(data):
    """Width and height from the SOF0/SOF1 header of a sanitized JPEG."""
    offset = 2
    while offset + 4 <= len(data):
        if data[offset] != 0xFF:
            break
        marker = data[offset + 1]
        length = int.from_bytes(data[offset + 2:offset + 4], 'big')
        if marker in (0xC0, 0xC1):
            if length < 8 or offset + 9 > len(data):
                break
            height, width = struct.unpack('>HH', data[offset + 5:offset + 9])
            return width, height
        if marker == 0xDA or length < 2:
            break
        offset += 2 + length
    raise PhotoRefusal('UPLOAD_CORRUPT', 'JPEG_FRAME_INVALID')


def check_photo(raw, extension):
    kind = sniff(raw)
    if kind is None:
        raise PhotoRefusal('UPLOAD_TYPE')
    ext = str(extension or '').lower()
    if not ext.startswith('.'):
        ext = '.' + ext
    if _EXTENSION_KIND.get(ext) != kind:
        raise PhotoRefusal('UPLOAD_MISMATCH')

    if kind == 'jpg':
        try:
            result = jpeg_sanitizer.sanitize_jpeg(raw)
        except jpeg_sanitizer.JpegRefusal as exc:
            if exc.code in _UNSUPPORTED_JPEG_RULES:
                raise PhotoRefusal('UPLOAD_JPEG_UNSUPPORTED', exc.code) from None
            raise PhotoRefusal('UPLOAD_CORRUPT', exc.code) from None
        try:
            jpeg_output_validator.validate_sanitized_jpeg(result.data, result.orientation)
        except jpeg_output_validator.JpegValidationRefusal as exc:
            raise PhotoRefusal('UPLOAD_CORRUPT', exc.code) from None
        try:
            vision_provider._validate_image(result.data, '.jpg')
        except Exception:
            raise PhotoRefusal('UPLOAD_CORRUPT', 'IMAGE_PREFLIGHT') from None
        stored = result.data
        width, height = jpeg_dimensions(stored)
    else:
        try:
            vision_provider._validate_image(raw, '.png')
        except Exception:
            raise PhotoRefusal('UPLOAD_CORRUPT', 'IMAGE_PREFLIGHT') from None
        stored = raw
        width, height = png_dimensions(raw)

    if (min(width, height) < MIN_SHORT_SIDE or max(width, height) > MAX_SIDE
            or width * height > MAX_PIXELS):
        raise PhotoRefusal('UPLOAD_DIMENSIONS')
    return CheckedPhoto(kind, stored, width, height,
                        hashlib.sha256(raw).hexdigest(), len(raw))
