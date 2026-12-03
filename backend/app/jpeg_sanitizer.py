"""Allow-list JPEG metadata sanitizer (vision-calibration, CP-1C-1A).

Filters the marker-segment structure of a baseline or extended-sequential Huffman JPEG and keeps
only Allow_List structures. It never decodes, inverse-transforms, entropy-decodes, builds Huffman
tables or tracks MCUs. Retained segments and the scan are copied byte-identical in original order,
with one exception: a thumbnail-free JFIF APP0 longer than 16 bytes is emitted in its normalized
16-byte form (the surplus bytes are dropped).

Only structure is checked. This module does not claim that the output decodes, looks correct, or
carries no metadata: a retained ICC profile can hold descriptive text.

Every refusal raises JpegRefusal whose message is the fixed Rule_Code only (no bytes, offsets or
paths). A refusal never yields output and there is no fallback to the original bytes.

Standard library only. Imports nothing from the rest of the backend.
"""
import re
import struct
from dataclasses import dataclass

__all__ = ['SanitizeResult', 'JpegRefusal', 'sanitize_jpeg', 'orientation_category']

_SOI = b'\xff\xd8'
_EOI = b'\xff\xd9'
_ICC_SIG = b'ICC_PROFILE\x00'
_EXIF_SIG = b'Exif\x00\x00'
_MAX_ICC = 1048576
_ICC_HEADER_MIN = 128

# An FF not followed by 00 (also matches an FF that is the last byte of the data).
_UNSTUFFED_FF = re.compile(rb'\xff(?!\x00)')


@dataclass(frozen=True)
class SanitizeResult:
    data: bytes                 # sanitized JPEG
    orientation: int | None     # original Orientation_Value 1..8, or None (absent); in memory only
    icc: str                    # "absent" | "retained"


class JpegRefusal(Exception):
    """Carries only a fixed Rule_Code. The message is the code."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _refuse(code):
    raise JpegRefusal(code)


@dataclass
class _Walk:
    spans: list            # (start, end, kind) of retained header segments, original order
    scan_start: int
    scan_end: int
    orientation: int | None
    icc: str


def orientation_category(value):
    if value is None:
        return 'absent'
    if value == 1:
        return '1'
    if isinstance(value, int) and 2 <= value <= 8:
        return '2-8'
    raise ValueError('orientation out of range')


# --------------------------------------------------------------------------- Exif / ICC helpers

def _read_exif_orientation(payload):
    """payload starts with Exif\\0\\0. Returns orientation 1..8 or None. IFD0 only."""
    tiff = payload[len(_EXIF_SIG):]
    n = len(tiff)
    if n < 8:
        _refuse('JPEG_EXIF_MALFORMED')
    if tiff[:2] == b'II':
        e = '<'
    elif tiff[:2] == b'MM':
        e = '>'
    else:
        _refuse('JPEG_EXIF_MALFORMED')
    if struct.unpack_from(e + 'H', tiff, 2)[0] != 42:
        _refuse('JPEG_EXIF_MALFORMED')
    off = struct.unpack_from(e + 'I', tiff, 4)[0]
    if off < 8 or off + 2 > n:
        _refuse('JPEG_EXIF_MALFORMED')
    count = struct.unpack_from(e + 'H', tiff, off)[0]
    if off + 2 + 12 * count > n:
        _refuse('JPEG_EXIF_MALFORMED')
    value = None
    seen = False
    for k in range(count):
        p = off + 2 + 12 * k
        tag, typ, cnt = struct.unpack_from(e + 'HHI', tiff, p)
        if tag != 0x0112:
            continue
        if seen:
            _refuse('JPEG_ORIENTATION_INVALID')
        seen = True
        if typ != 3 or cnt != 1:
            _refuse('JPEG_ORIENTATION_INVALID')
        v = struct.unpack_from(e + 'H', tiff, p + 8)[0]
        if not 1 <= v <= 8:
            _refuse('JPEG_ORIENTATION_INVALID')
        value = v
    return value


def _synth_orientation_app1(value):
    """Literal 36-byte big-endian APP1 holding only the Orientation tag. No original Exif byte."""
    if not 2 <= value <= 8:
        raise ValueError('orientation out of range')
    return (b'\xff\xe1\x00\x22' + b'Exif\x00\x00' + b'MM\x00\x2a\x00\x00\x00\x08' + b'\x00\x01'
            + b'\x01\x12\x00\x03\x00\x00\x00\x01' + b'\x00' + bytes([value]) + b'\x00\x00'
            + b'\x00\x00\x00\x00')


def _validate_icc(chunks):
    """chunks: list of (seq, count, data) in file order. Refuses on any ICC_Validation failure."""
    n = chunks[0][1]
    if any(c[1] != n for c in chunks):
        _refuse('ICC_CHUNK_INVALID')
    seqs = sorted(c[0] for c in chunks)
    if seqs != list(range(1, n + 1)):          # also catches duplicates, gaps and wrong totals
        _refuse('ICC_CHUNK_INVALID')
    profile = b''.join(c[2] for c in sorted(chunks, key=lambda c: c[0]))
    if len(profile) < _ICC_HEADER_MIN:
        _refuse('ICC_SIZE_MISMATCH')
    if len(profile) > _MAX_ICC:
        _refuse('ICC_TOO_LARGE')
    if struct.unpack_from('>I', profile, 0)[0] != len(profile):
        _refuse('ICC_SIZE_MISMATCH')
    if profile[36:40] != b'acsp':
        _refuse('ICC_SIGNATURE')


# --------------------------------------------------------------------------- header checks

def _check_frame(payload):
    """SOF0/SOF1 payload. Returns (component ids, quant selectors)."""
    if len(payload) < 6:
        _refuse('JPEG_FRAME_INVALID')
    precision, height, width, nf = struct.unpack_from('>BHHB', payload, 0)
    if precision != 8 or nf not in (1, 3, 4) or height == 0 or width == 0:
        _refuse('JPEG_FRAME_INVALID')
    if len(payload) != 6 + 3 * nf:
        _refuse('JPEG_FRAME_INVALID')
    ids = []
    tqs = []
    for k in range(nf):
        cid, hv, tq = payload[6 + 3 * k: 9 + 3 * k]
        h, v = hv >> 4, hv & 15
        if not (1 <= h <= 4 and 1 <= v <= 4 and tq <= 3):
            _refuse('JPEG_FRAME_INVALID')
        ids.append(cid)
        tqs.append(tq)
    if len(set(ids)) != nf:
        _refuse('JPEG_FRAME_INVALID')
    return ids, tqs


def _check_dqt(payload, defined):
    i, n = 0, len(payload)
    if n == 0:
        _refuse('JPEG_TABLE_INVALID')
    while i < n:
        pq, tq = payload[i] >> 4, payload[i] & 15
        if pq > 1 or tq > 3:
            _refuse('JPEG_TABLE_INVALID')
        i += 1 + 64 * (pq + 1)
        if i > n:
            _refuse('JPEG_TABLE_INVALID')
        defined.add(tq)


def _check_dht(payload, dc, ac):
    i, n = 0, len(payload)
    if n == 0:
        _refuse('JPEG_TABLE_INVALID')
    while i < n:
        tc, th = payload[i] >> 4, payload[i] & 15
        if tc > 1 or th > 3 or i + 17 > n:
            _refuse('JPEG_TABLE_INVALID')
        total = sum(payload[i + 1: i + 17])
        if total > 256:
            _refuse('JPEG_TABLE_INVALID')
        i += 17 + total
        if i > n:
            _refuse('JPEG_TABLE_INVALID')
        (dc if tc == 0 else ac).add(th)


def _check_sos(payload, frame_ids):
    """Returns the (dc, ac) selectors used by the scan."""
    if not payload:
        _refuse('JPEG_SCAN_HEADER_INVALID')
    ns = payload[0]
    if len(payload) != 1 + 2 * ns + 3 or ns != len(frame_ids):
        _refuse('JPEG_SCAN_HEADER_INVALID')
    sel = []
    dcs = []
    acs = []
    for k in range(ns):
        cs, t = payload[1 + 2 * k], payload[2 + 2 * k]
        sel.append(cs)
        dcs.append(t >> 4)
        acs.append(t & 15)
    if sorted(sel) != sorted(frame_ids) or len(set(sel)) != ns:
        _refuse('JPEG_SCAN_HEADER_INVALID')
    if any(v > 3 for v in dcs) or any(v > 3 for v in acs):
        _refuse('JPEG_SCAN_HEADER_INVALID')
    ss, se, ahal = payload[1 + 2 * ns:]
    if ss != 0 or se != 63 or ahal != 0:
        _refuse('JPEG_SCAN_HEADER_INVALID')
    return dcs, acs


# --------------------------------------------------------------------------- marker classification

_UNEXPECTED = frozenset([0x00, 0x01, 0xD8, 0xD9] + list(range(0xD0, 0xD8)))
_HIERARCHICAL = frozenset([0xC5, 0xC6, 0xC7, 0xDE, 0xDF])
_ARITHMETIC = frozenset([0xC9, 0xCA, 0xCB, 0xCC, 0xCD, 0xCE, 0xCF])
_RESERVED = frozenset(list(range(0x02, 0xC0)) + [0xC8] + list(range(0xF0, 0xFE)))


def _classify_refusal(m):
    """Returns a Rule_Code for a marker that is never allowed before SOS, or None."""
    if m in _UNEXPECTED:
        return 'JPEG_MARKER_UNEXPECTED'
    if m in _RESERVED:
        return 'JPEG_MARKER_RESERVED'
    if m == 0xDC:
        return 'JPEG_MARKER_DNL'
    if m in _HIERARCHICAL:
        return 'JPEG_HIERARCHICAL'
    if m in _ARITHMETIC:
        return 'JPEG_ARITHMETIC'
    if m == 0xC2:
        return 'JPEG_PROGRESSIVE'
    if m == 0xC3:
        return 'JPEG_LOSSLESS'
    return None


def _walk(data):
    n = len(data)
    if data[:2] != _SOI:
        _refuse('JPEG_NOT_JPEG')
    if n < 4:
        _refuse('JPEG_TRUNCATED')
    pos = 2
    spans = []
    dq, dc, ac = set(), set(), set()
    restart_interval = 0
    frame = None                     # (component ids, quant selectors)
    jfif_seen = adobe_seen = exif_seen = False
    orientation = None
    icc_chunks = []
    sos_seg = None

    while True:
        if pos + 2 > n:
            _refuse('JPEG_TRUNCATED')
        if data[pos] != 0xFF:
            _refuse('JPEG_MARKER_UNEXPECTED')
        m = data[pos + 1]
        if m == 0xFF:
            _refuse('JPEG_FILL_BYTE')
        code = _classify_refusal(m)
        if code is not None:
            _refuse(code)
        if pos + 4 > n:
            _refuse('JPEG_BAD_LENGTH')
        length = (data[pos + 2] << 8) | data[pos + 3]
        end = pos + 2 + length
        if length < 2 or end > n:
            _refuse('JPEG_BAD_LENGTH')
        payload = data[pos + 4: end]

        if m in (0xC0, 0xC1):
            if frame is not None:
                _refuse('JPEG_MULTI_SOF')
            frame = _check_frame(payload)
            spans.append((pos, end, 'core'))
        elif m == 0xDB:
            _check_dqt(payload, dq)
            spans.append((pos, end, 'core'))
        elif m == 0xC4:
            _check_dht(payload, dc, ac)
            spans.append((pos, end, 'core'))
        elif m == 0xDD:
            if length != 4:
                _refuse('JPEG_TABLE_INVALID')
            restart_interval = (payload[0] << 8) | payload[1]
            spans.append((pos, end, 'core'))
        elif m == 0xE0:
            if payload.startswith(b'JFIF\x00'):
                if jfif_seen:
                    _refuse('JPEG_JFIF_DUPLICATE')
                if spans:
                    _refuse('JPEG_JFIF_MISPLACED')
                if len(payload) >= 14 and (payload[12] or payload[13]):
                    _refuse('JPEG_JFIF_THUMBNAIL')
                if length < 16:
                    _refuse('JPEG_JFIF_INVALID')
                jfif_seen = True
                # length > 16: thumbnail dims are zero; emitted normalized to 16 bytes.
                spans.append((pos, end, 'jfif' if length == 16 else 'jfif_norm'))
            # other APP0 (JFXX and others): dropped
        elif m == 0xE1:
            if payload.startswith(_EXIF_SIG):
                if exif_seen:
                    _refuse('JPEG_EXIF_DUPLICATE')
                exif_seen = True
                orientation = _read_exif_orientation(payload)
            # other APP1 (XMP, extended XMP): dropped
        elif m == 0xE2:
            if payload.startswith(_ICC_SIG):
                if len(payload) < 14:
                    _refuse('ICC_CHUNK_INVALID')
                seq, cnt = payload[12], payload[13]
                if not (1 <= cnt <= 255 and 1 <= seq <= cnt):
                    _refuse('ICC_CHUNK_INVALID')
                icc_chunks.append((seq, cnt, payload[14:]))
                spans.append((pos, end, 'core'))
            # other APP2 (MPF, FlashPix): dropped
        elif m == 0xEE:
            if payload.startswith(b'Adobe'):
                if adobe_seen:
                    _refuse('JPEG_ADOBE_DUPLICATE')
                if length != 14 or payload[11] > 2:
                    _refuse('JPEG_ADOBE_INVALID')
                adobe_seen = True
                spans.append((pos, end, 'core'))
            # other APP14: dropped
        elif m in (0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xEA, 0xEB, 0xEC, 0xED, 0xEF, 0xFE):
            pass                                     # dropped, content not inspected
        elif m == 0xDA:
            if frame is None:
                _refuse('JPEG_NO_SOF')
            dcs, acs = _check_sos(payload, frame[0])
            if any(t not in dq for t in frame[1]):
                _refuse('JPEG_TABLE_MISSING')
            if any(t not in dc for t in dcs) or any(t not in ac for t in acs):
                _refuse('JPEG_TABLE_MISSING')
            spans.append((pos, end, 'core'))
            sos_seg = end
            break
        else:
            _refuse('JPEG_MARKER_UNEXPECTED')       # unclassified: default code
        pos = end

    if icc_chunks:
        _validate_icc(icc_chunks)

    # Entropy-coded data scan.
    scan_start = i = sos_seg
    expected_rst = 0
    while True:
        mt = _UNSTUFFED_FF.search(data, i)
        if mt is None:
            # Only stuffed FF 00 pairs (or no FF at all) remain.
            _refuse('JPEG_NO_EOI')
        i = mt.start()
        if i + 1 >= n:
            _refuse('JPEG_TRUNCATED')
        b = data[i + 1]
        if 0xD0 <= b <= 0xD7:
            if restart_interval == 0 or b != 0xD0 + expected_rst:
                _refuse('JPEG_SCAN_RESTART')
            expected_rst = (expected_rst + 1) % 8
            i += 2
        elif b == 0xD9:
            if i + 2 != n:
                _refuse('JPEG_TRAILING_DATA')
            scan_end = i
            break
        elif b == 0xFF:
            _refuse('JPEG_FILL_BYTE')
        elif b == 0xDA:
            _refuse('JPEG_MULTI_SOS')
        else:
            _refuse('JPEG_SCAN_BAD_ESCAPE')
    if scan_end == scan_start:
        _refuse('JPEG_SCAN_EMPTY')

    return _Walk(spans, scan_start, scan_end, orientation, 'retained' if icc_chunks else 'absent')


def sanitize_jpeg(original):
    """Return a SanitizeResult or raise JpegRefusal. Never returns partial output."""
    if not isinstance(original, bytes):
        _refuse('JPEG_NOT_JPEG')
    data = bytes(original)
    w = _walk(data)
    parts = [_SOI]
    spans = w.spans
    rest = spans
    if spans and spans[0][2] in ('jfif', 'jfif_norm'):
        if spans[0][2] == 'jfif':
            parts.append(data[spans[0][0]:spans[0][1]])
        else:
            parts.append(b'\xff\xe0\x00\x10' + data[spans[0][0] + 4:spans[0][0] + 18])
        rest = spans[1:]
    if w.orientation is not None and w.orientation >= 2:
        parts.append(_synth_orientation_app1(w.orientation))
    for start, end, _kind in rest:
        parts.append(data[start:end])
    parts.append(data[w.scan_start:w.scan_end])
    parts.append(_EOI)
    return SanitizeResult(b''.join(parts), w.orientation, w.icc)
