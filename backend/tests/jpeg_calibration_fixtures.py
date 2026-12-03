"""Synthetic JPEG fixtures and a mutation catalogue for the vision-calibration sanitizer (task 3.1).

Standard library only. Deterministic: no randomness, no clock, no real photos, no personal content.

The fixtures are STRUCTURALLY valid, not necessarily decodable images. The scan is deterministic
filler with correct byte stuffing and restart markers. No stdlib decoder exists, so nothing here and
no test built on it claims that a fixture decodes or looks like anything. The tables follow the
approach of `tests/editorial_fixtures.py` (T.81 Table K.3 DC table, an EOB-only AC table); that
module is not imported or modified.

Public surface
--------------
Segment builders: soi, eoi, seg, app, com, jfif, adobe, exif, exif_tiff, icc_chunks, icc_chunk_raw,
    make_icc_profile, xmp, xmp_extended, app13_iptc, mpf, flashpix, jfxx, unknown_app, dqt, dht, dri,
    sof, sos, make_scan, stuff, synth_app1.
Assembly: canonical_segments, build_jpeg (returns `Built`, a bytes subclass with `.segments`,
    `.scan`, `.retained()`, `.expected_output(orientation)`), PNG_BYTES.
Catalogues: MUTATIONS {name: (builder, expected Rule_Code)}, MUTATION_NOTES {name: note},
    VALID_VARIANTS {name: builder}, VALID_EXPECTATIONS {name: {'orientation', 'icc'}},
    EXPECTED_ORIENTATION {name: int | None}.
"""
import struct
import zlib

SOI = b'\xff\xd8'
EOI = b'\xff\xd9'
ICC_SIG = b'ICC_PROFILE\x00'
MAX_ICC_CHUNK_DATA = 65535 - 2 - len(ICC_SIG) - 2        # max segment length minus length field, tag, seq, count

# T.81 Table K.3 DC table; AC table codes only EOB (same approach as editorial_fixtures.py).
DC_BITS = [0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0]
DC_VALS = list(range(12))
AC_BITS = [0, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
AC_VALS = [0x00, 0x01]


def _png():
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(b'\x00\x10\x20\x30', 9)) + chunk(b'IEND', b''))


PNG_BYTES = _png()


# --------------------------------------------------------------------------- primitives

def soi():
    return SOI


def eoi():
    return EOI


def seg(marker, payload=b''):
    """A marker segment: FF marker, big-endian length (payload + 2), payload."""
    return bytes([0xFF, marker]) + struct.pack('>H', len(payload) + 2) + bytes(payload)


def app(n, payload=b''):
    """APPn segment, n in 0..15."""
    return seg(0xE0 + n, payload)


def com(text=b'synthetic comment'):
    return seg(0xFE, text.encode('ascii') if isinstance(text, str) else text)


def _pattern(n, seed=0):
    return bytes((37 * i + 11 + seed) % 251 for i in range(n))


# --------------------------------------------------------------------------- APP0 / APP14

def _fit(payload, length):
    """Pad or cut `payload` so the segment length field equals `length`."""
    n = max(0, length - 2)
    return payload[:n] + bytes(n - len(payload[:n]))


def jfif(thumbnail=(0, 0), length=16, thumb_data=False, padding=None):
    """JFIF APP0. `length` is the segment length field (16 is the legal thumbnail-free form); extra
    length is zero padding, or `padding` bytes (after the 14-byte core) when given. thumb_data=True
    appends 3*w*h thumbnail bytes and ignores `length`."""
    payload = b'JFIF\x00' + b'\x01\x01' + b'\x00' + struct.pack('>HH', 1, 1) + bytes(thumbnail)
    if thumb_data:
        return app(0, payload + _pattern(3 * thumbnail[0] * thumbnail[1], 5))
    if padding is not None:
        payload += padding
    return app(0, _fit(payload, length))


def jfxx():
    return app(0, b'JFXX\x00\x10' + _pattern(12, 1))


def adobe(transform=1, length=14):
    """Adobe APP14. `length` is the segment length field (14 is the legal form)."""
    payload = b'Adobe' + struct.pack('>HHH', 100, 0, 0) + bytes([transform])
    return app(14, _fit(payload, length))


# --------------------------------------------------------------------------- ICC

def make_icc_profile(size=256, acsp=True, size_field=None):
    """Synthetic profile bytes. Size field (big-endian, offset 0) defaults to `size`; 'acsp' at 36."""
    b = bytearray((bytes(range(251)) * (size // 251 + 1))[:size])
    if size >= 4:
        b[0:4] = struct.pack('>I', size if size_field is None else size_field)
    if size >= 40:
        b[36:40] = b'acsp' if acsp else b'\x00\x00\x00\x00'
    if size >= 80:
        b[48:70] = b'SYNTHETIC-TEST-PROFILE'
    return bytes(b)


def icc_chunk_raw(seq, count, data):
    return app(2, ICC_SIG + bytes([seq, count]) + data)


def icc_chunks(profile, n_chunks=1, order=None, seq_override=None, count_override=None):
    """APP2 ICC segments for `profile` split into n_chunks near-equal parts, sequence 1..n.
    order: emission order as a list of chunk indices. seq_override: per-chunk sequence list.
    count_override: an int or per-chunk list for the chunk count field."""
    step = -(-len(profile) // n_chunks)
    parts = [profile[i * step:(i + 1) * step] for i in range(n_chunks)]
    assert all(len(p) <= MAX_ICC_CHUNK_DATA for p in parts), 'chunk too large for one segment'
    segs = []
    for i, part in enumerate(parts):
        seq = seq_override[i] if seq_override is not None else i + 1
        cnt = count_override[i] if isinstance(count_override, (list, tuple)) else (
            n_chunks if count_override is None else count_override)
        segs.append(icc_chunk_raw(seq, cnt, part))
    return [segs[i] for i in (order if order is not None else range(n_chunks))]


# --------------------------------------------------------------------------- Exif

EXTRA_TAGS_SAMPLE = ((0x010F, 2, 10, b'SynthCam\x00\x00'), (0x0110, 2, 8, b'Model-0\x00'),
                     (0x0132, 2, 20, b'2000:01:01 00:00:00\x00'))


def _orientation_value(order, typ, value):
    e = '>' if order == 'MM' else '<'
    if typ == 3:
        return struct.pack(e + 'H', value) + b'\x00\x00'
    if typ == 1:
        return bytes([value & 0xFF, 0, 0, 0])
    return struct.pack(e + 'I', value)


def exif_tiff(orientation=None, byte_order='MM', extra_tags=(), ifd1_thumbnail=False, gps=False,
              duplicate_orientation=False, orient_type=3, orient_count=1, malformed=None):
    """TIFF block for Exif. orientation: None (no tag) or any int. extra_tags: (tag, type, count, data)
    where data is bytes (inline if <= 4, else stored after IFD0) or an int stored raw as the 4-byte
    value (for example an out-of-range offset). gps adds a GPS IFD; ifd1_thumbnail adds an IFD1 with
    synthetic thumbnail bytes. malformed: None or one of 'short_header', 'bad_order', 'bad_magic',
    'ifd0_offset_low', 'ifd0_offset_out', 'entries_past_end'."""
    e = '>' if byte_order == 'MM' else '<'
    ents = []
    if orientation is not None:
        val = _orientation_value(byte_order, orient_type, orientation)
        ents.append((0x0112, orient_type, orient_count, val))
        if duplicate_orientation:
            ents.append((0x0112, orient_type, orient_count, val))
    ents.extend(extra_tags)
    if gps:
        ents.append((0x8825, 4, 1, 0))
    ents.sort(key=lambda t: t[0])
    n = len(ents)
    cursor = 8 + 2 + 12 * n + 4
    out_of_line, values = b'', []
    for tag, typ, count, data in ents:
        if isinstance(data, int):
            values.append(struct.pack(e + 'I', data))
        elif len(data) <= 4:
            values.append(bytes(data) + bytes(4 - len(data)))
        else:
            values.append(struct.pack(e + 'I', cursor + len(out_of_line)))
            out_of_line += bytes(data) + (b'\x00' if len(data) % 2 else b'')
    cursor += len(out_of_line)
    gps_ifd = b''
    if gps:
        gps_ifd = (struct.pack(e + 'H', 2) + struct.pack(e + 'HHI', 1, 2, 2) + b'N\x00\x00\x00'
                   + struct.pack(e + 'HHI', 3, 2, 2) + b'E\x00\x00\x00' + struct.pack(e + 'I', 0))
        values[[t[0] for t in ents].index(0x8825)] = struct.pack(e + 'I', cursor)
        cursor += len(gps_ifd)
    ifd1, next_ifd = b'', 0
    if ifd1_thumbnail:
        thumb = b'\xff\xd8SYNTHETIC-THUMBNAIL\xff\xd9'
        next_ifd = cursor
        ifd1 = (struct.pack(e + 'H', 3) + struct.pack(e + 'HHIHH', 0x0103, 3, 1, 6, 0)
                + struct.pack(e + 'HHII', 0x0201, 4, 1, cursor + 2 + 36 + 4)
                + struct.pack(e + 'HHII', 0x0202, 4, 1, len(thumb)) + struct.pack(e + 'I', 0) + thumb)
    body = struct.pack(e + 'H', n)
    for (tag, typ, count, _d), val in zip(ents, values):
        body += struct.pack(e + 'HHI', tag, typ, count) + val
    body += struct.pack(e + 'I', next_ifd) + out_of_line + gps_ifd + ifd1
    tiff = byte_order.encode('ascii') + struct.pack(e + 'HI', 42, 8) + body
    if malformed == 'short_header':
        tiff = tiff[:6]
    elif malformed == 'bad_order':
        tiff = b'XX' + tiff[2:]
    elif malformed == 'bad_magic':
        tiff = tiff[:2] + struct.pack(e + 'H', 43) + tiff[4:]
    elif malformed == 'ifd0_offset_low':
        tiff = tiff[:4] + struct.pack(e + 'I', 4) + tiff[8:]
    elif malformed == 'ifd0_offset_out':
        tiff = tiff[:4] + struct.pack(e + 'I', len(tiff) + 100) + tiff[8:]
    elif malformed == 'entries_past_end':
        tiff = tiff[:8] + struct.pack(e + 'H', 200) + tiff[10:22]
    elif malformed is not None:
        raise ValueError(malformed)
    return tiff


def exif(orientation=None, byte_order='MM', **kwargs):
    """APP1 `Exif\\0\\0` segment; kwargs go to exif_tiff."""
    return app(1, b'Exif\x00\x00' + exif_tiff(orientation, byte_order, **kwargs))


def synth_app1(value):
    """Literal 36-byte synthesized orientation APP1 of the design, written out independently."""
    return (b'\xff\xe1\x00\x22' + b'Exif\x00\x00' + b'MM\x00\x2a\x00\x00\x00\x08' + b'\x00\x01'
            + b'\x01\x12\x00\x03\x00\x00\x00\x01' + b'\x00' + bytes([value]) + b'\x00\x00' + b'\x00\x00\x00\x00')


# --------------------------------------------------------------------------- dropped-segment kinds

def xmp(text=b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><!-- synthetic --></x:xmpmeta>'):
    return app(1, b'http://ns.adobe.com/xap/1.0/\x00' + text)


def xmp_extended():
    return app(1, b'http://ns.adobe.com/xmp/extension/\x00' + b'0' * 32 + struct.pack('>II', 64, 0)
               + _pattern(32, 2))


def app13_iptc():
    return app(13, b'Photoshop 3.0\x00' + b'8BIM\x04\x04\x00\x00\x00\x00\x00\x08' + _pattern(8, 3))


def mpf():
    return app(2, b'MPF\x00' + _pattern(24, 4))


def flashpix():
    return app(2, b'FPXR\x00' + _pattern(20, 6))


def unknown_app(n=3, payload=None):
    return app(n, payload if payload is not None else b'UNKNOWN\x00' + _pattern(12, 7))


# --------------------------------------------------------------------------- table, frame and scan headers

def dqt(table_id=0, precision=0, values=None, extra=b''):
    """DQT with one table. values default to 64 (precision 0) or 128 (precision 1) deterministic bytes."""
    if values is None:
        values = bytes(16 + (i % 8) for i in range(128 if precision == 1 else 64))
    return seg(0xDB, bytes([(precision << 4) | table_id]) + bytes(values) + extra)


def dht(tc=0, th=0, bits=None, vals=None, extra=b''):
    """DHT with one table. Defaults: the DC table for tc=0, the EOB-only AC table for tc=1."""
    bits = bits if bits is not None else (DC_BITS if tc == 0 else AC_BITS)
    vals = vals if vals is not None else (DC_VALS if tc == 0 else AC_VALS)
    return seg(0xC4, bytes([(tc << 4) | th]) + bytes(bits) + bytes(vals) + extra)


def dri(interval=0):
    return seg(0xDD, struct.pack('>H', interval))


def sof(kind=0xC0, components=3, precision=8, height=16, width=16, comp_ids=None, sampling=None, tq=None,
        extra=b''):
    ids = comp_ids if comp_ids is not None else tuple(range(1, components + 1))
    hv = sampling if sampling is not None else (0x11,) * len(ids)
    tqs = tq if tq is not None else (0,) * len(ids)
    payload = struct.pack('>BHHB', precision, height, width, len(ids))
    for c, s, q in zip(ids, hv, tqs):
        payload += bytes([c, s, q])
    return seg(kind, payload + extra)


def sos(components=3, comp_ids=None, dc=None, ac=None, ss=0, se=63, ahal=0, ns=None, extra=b''):
    ids = comp_ids if comp_ids is not None else tuple(range(1, components + 1))
    dcs = dc if dc is not None else (0,) * len(ids)
    acs = ac if ac is not None else (0,) * len(ids)
    payload = bytes([len(ids) if ns is None else ns])
    for c, d, a in zip(ids, dcs, acs):
        payload += bytes([c, (d << 4) | a])
    return seg(0xDA, payload + bytes([ss, se, ahal]) + extra)


# --------------------------------------------------------------------------- scan

def stuff(raw):
    """Escape every FF as FF 00 (entropy-data byte stuffing)."""
    return raw.replace(b'\xff', b'\xff\x00')


def make_scan(intervals=1, size=12, seed=0, rst_sequence=None):
    """Deterministic scan filler: `intervals` stuffed chunks joined by RSTn markers. rst_sequence is
    the list of RST numbers (0..7) used between chunks; default 0,1,2,... modulo 8. Each chunk
    contains at least one FF (stuffed as FF 00)."""
    seq = rst_sequence if rst_sequence is not None else [k % 8 for k in range(intervals - 1)]
    assert len(seq) == intervals - 1
    out = b''
    for k in range(intervals):
        raw = bytearray(_pattern(size, seed + k))
        raw[2] = 0xFF
        out += stuff(bytes(raw))
        if k < intervals - 1:
            out += bytes([0xFF, 0xD0 + seq[k]])
    return out


# --------------------------------------------------------------------------- assembly

_RETAINED_MARKERS = (0xDB, 0xC4, 0xDD, 0xC0, 0xC1, 0xDA)


def _is_retained(s):
    m, payload = s[1], s[4:]
    return (m in _RETAINED_MARKERS or (m == 0xE0 and payload.startswith(b'JFIF\x00'))
            or (m == 0xEE and payload.startswith(b'Adobe')) or (m == 0xE2 and payload.startswith(ICC_SIG)))


class Built(bytes):
    """JPEG bytes plus the builder's own record of its parts (not a parser of the bytes)."""
    segments = ()
    scan = b''

    def retained(self):
        """Segments an allow-list sanitizer keeps (DQT, DHT, DRI, SOF0/1, SOS, JFIF, Adobe, ICC), in order."""
        return [s for s in self.segments if _is_retained(s)]

    def expected_output(self, orientation=None, normalize_jfif=True):
        """SOI + [JFIF] + [APP1] + retained slices + scan + EOI, for a fixture that should be accepted."""
        kept = self.retained()
        jf = [s for s in kept if s[1] == 0xE0]
        if normalize_jfif:   # a JFIF longer than 16 bytes is emitted as the 16-byte form
            jf = [b'\xff\xe0\x00\x10' + s[4:18] if ((s[2] << 8) | s[3]) > 16 else s for s in jf]
        rest = [s for s in kept if s[1] != 0xE0]
        app1 = synth_app1(orientation) if orientation is not None and 2 <= orientation <= 8 else b''
        return SOI + b''.join(jf) + app1 + b''.join(rest) + self.scan + EOI


def canonical_segments(components=3, restart_interval=0, width=16, height=16, prefix=(), before_sos=(),
                       separate_tables=False, sof_kind=0xC0):
    """Header segments: [prefix] DQT SOF DHT(DC) DHT(AC) [DRI] [before_sos] SOS (all tables id 0, or
    luma id 0 and chroma id 1 with separate_tables)."""
    if separate_tables and components > 1:
        sel = (0,) + (1,) * (components - 1)
        core = [dqt(0), dqt(1), sof(sof_kind, components, 8, height, width, tq=sel), dht(0, 0), dht(1, 0),
                dht(0, 1), dht(1, 1)]
        scan_hdr = sos(components, dc=sel, ac=sel)
    else:
        core = [dqt(0), sof(sof_kind, components, 8, height, width), dht(0, 0), dht(1, 0)]
        scan_hdr = sos(components)
    if restart_interval:
        core.append(dri(restart_interval))
    return list(prefix) + core + list(before_sos) + [scan_hdr]


def build_jpeg(segments=None, scan=None, *, eoi=True, components=3, restart_interval=0, intervals=None,
               prefix=(), before_sos=(), width=16, height=16, separate_tables=False, sof_kind=0xC0):
    """Assemble SOI + segments + scan + EOI. With segments=None the canonical header is used (with
    prefix and before_sos inserted). With scan=None a deterministic scan is made: one interval, or
    `intervals` (default 4 when restart_interval > 0) chunks joined by RST0, RST1, ..."""
    if segments is None:
        segments = canonical_segments(components, restart_interval, width, height, prefix, before_sos,
                                      separate_tables, sof_kind)
    if scan is None:
        scan = make_scan(intervals if intervals is not None else (4 if restart_interval else 1))
    built = Built(SOI + b''.join(segments) + scan + (EOI if eoi else b''))
    built.segments = tuple(segments)
    built.scan = scan
    return built


# --------------------------------------------------------------------------- catalogues and helpers

MUTATIONS = {}
MUTATION_NOTES = {}
VALID_VARIANTS = {}
VALID_EXPECTATIONS = {}
EXPECTED_ORIENTATION = {}


def _mut(name, code, fn, note=None):
    MUTATIONS[name] = (fn, code)
    if note:
        MUTATION_NOTES[name] = note
    return fn


def mutation(code, note=None):
    def deco(fn):
        return _mut(fn.__name__, code, fn, note)
    return deco


def valid(orientation=None, icc='absent'):
    def deco(fn):
        VALID_VARIANTS[fn.__name__] = fn
        VALID_EXPECTATIONS[fn.__name__] = {'orientation': orientation, 'icc': icc}
        EXPECTED_ORIENTATION[fn.__name__] = orientation
        return fn
    return deco


def _canon(**kw):
    return canonical_segments(**kw)


def _without(marker):
    return [s for s in canonical_segments() if s[1] != marker]


def _replace(marker, new, segs=None):
    out, done = [], False
    for s in (segs if segs is not None else canonical_segments()):
        if s[1] == marker and not done:
            out.append(new)
            done = True
        else:
            out.append(s)
    return out


def _after(marker, *new, segs=None):
    out, done = [], False
    for s in (segs if segs is not None else canonical_segments()):
        out.append(s)
        if s[1] == marker and not done:
            out.extend(new)
            done = True
    return out


# ============================================================ valid variants (expected to be accepted)

@valid()
def baseline_color():
    return build_jpeg()


@valid()
def baseline_gray():
    return build_jpeg(components=1)


@valid()
def baseline_8x8():
    return build_jpeg(width=8, height=8)


@valid()
def baseline_four_components_adobe_ycck():
    return build_jpeg(components=4, prefix=[adobe(2)])


@valid()
def restart_intervals_wrapping():
    """Ten intervals: RST0..RST7 then RST0 again, in order."""
    return build_jpeg(restart_interval=2, intervals=10)


@valid()
def restart_interval_zero_no_rst():
    return build_jpeg(before_sos=[dri(0)])


@valid()
def dri_repeated_last_wins():
    return build_jpeg(before_sos=[dri(4), dri(2)], scan=make_scan(3))


@valid()
def dri_zero_after_nonzero_no_rst():
    return build_jpeg(before_sos=[dri(4), dri(0)])


@valid()
def redefined_tables():
    return build_jpeg(before_sos=[dqt(0, values=bytes(range(1, 65))), dht(0, 0), dht(1, 0)])


@valid()
def tables_after_sof():
    return build_jpeg([sof(), dqt(0), dht(0, 0), dht(1, 0), sos()])


@valid()
def tables_split_and_late():
    return build_jpeg([dht(1, 0), sof(tq=(0, 1, 1)), dqt(1), dht(0, 0), dqt(0), sos()])


@valid()
def separate_tables_three_components():
    return build_jpeg(separate_tables=True)


@valid()
def sof1_extended_sequential():
    return build_jpeg(sof_kind=0xC1)


@valid()
def dqt_16bit_precision_sof1():
    return build_jpeg([dqt(0, precision=1), sof(0xC1), dht(0, 0), dht(1, 0), sos()])


@valid()
def jfif_plain():
    return build_jpeg(prefix=[jfif()])


@valid()
def adobe_transform_0():
    return build_jpeg(prefix=[adobe(0)])


@valid()
def jfif_and_adobe():
    return build_jpeg(prefix=[jfif(), adobe(1)])


@valid(icc='retained')
def icc_single_chunk():
    return build_jpeg(prefix=icc_chunks(make_icc_profile(300), 1))


@valid(icc='retained')
def icc_multi_chunk_in_order():
    return build_jpeg(prefix=icc_chunks(make_icc_profile(1000), 3))


@valid(icc='retained')
def icc_chunks_out_of_order_with_other_segments_between():
    chunks = icc_chunks(make_icc_profile(1000), 3, order=[1, 0, 2])
    return build_jpeg(prefix=[chunks[0], com(b'between'), mpf(), chunks[1], xmp(), chunks[2]])


@valid(icc='retained')
def icc_with_jfif_and_adobe():
    return build_jpeg(prefix=[jfif(), *icc_chunks(make_icc_profile(500), 2), adobe(1)])


@valid(icc='retained')
def icc_exactly_128_bytes():
    return build_jpeg(prefix=icc_chunks(make_icc_profile(128), 1))


@valid(icc='retained')
def icc_exactly_one_mebibyte():
    return build_jpeg(prefix=icc_chunks(make_icc_profile(1048576), 17))


def _exif_valid(value, order):
    return build_jpeg(prefix=[exif(value, order)])


@valid(orientation=1)
def exif_orientation_1():
    return _exif_valid(1, 'MM')


@valid(orientation=2)
def exif_orientation_2():
    return _exif_valid(2, 'II')


@valid(orientation=3)
def exif_orientation_3():
    return _exif_valid(3, 'MM')


@valid(orientation=4)
def exif_orientation_4():
    return _exif_valid(4, 'II')


@valid(orientation=5)
def exif_orientation_5():
    return _exif_valid(5, 'MM')


@valid(orientation=6)
def exif_orientation_6():
    return _exif_valid(6, 'II')


@valid(orientation=7)
def exif_orientation_7():
    return _exif_valid(7, 'MM')


@valid(orientation=8)
def exif_orientation_8():
    return _exif_valid(8, 'II')


@valid()
def exif_orientation_absent_other_tags():
    return build_jpeg(prefix=[exif(None, 'MM', extra_tags=EXTRA_TAGS_SAMPLE)])


@valid()
def exif_empty_ifd0():
    return build_jpeg(prefix=[exif(None, 'II')])


@valid(orientation=6)
def exif_gps_thumbnail_extra_tags_orientation_6():
    return build_jpeg(prefix=[exif(6, 'MM', extra_tags=EXTRA_TAGS_SAMPLE, gps=True, ifd1_thumbnail=True)])


@valid(orientation=8)
def exif_ii_gps_thumbnail_orientation_8():
    return build_jpeg(prefix=[exif(8, 'II', extra_tags=EXTRA_TAGS_SAMPLE, gps=True, ifd1_thumbnail=True)])


@valid(orientation=3)
def exif_unfollowed_bad_offset_in_other_tag():
    """A non-orientation tag with an out-of-range value offset; the original Exif is discarded, so
    the offset is never followed."""
    return build_jpeg(prefix=[exif(3, 'MM', extra_tags=[(0x010F, 2, 50, 0x00FFFFFF)])])


@valid(orientation=6)
def exif_before_jfif_dropped_so_jfif_still_first_retained():
    return build_jpeg(prefix=[exif(6, 'MM'), jfif()])


@valid(orientation=6, icc='retained')
def jfif_exif_icc_adobe_together():
    return build_jpeg(prefix=[jfif(), exif(6, 'MM', gps=True), *icc_chunks(make_icc_profile(400), 2), adobe(1)])


@valid()
def dropped_xmp_and_extended_xmp():
    return build_jpeg(prefix=[xmp(), xmp_extended()])


@valid()
def dropped_garbage_xmp_content():
    return build_jpeg(prefix=[app(1, b'http://ns.adobe.com/xap/1.0/\x00' + b'\xff\xd9\xff\xd8\x00\x01' * 5)])


@valid()
def dropped_app13_mpf_flashpix_jfxx_com_unknown():
    return build_jpeg(prefix=[app13_iptc(), mpf(), flashpix(), jfxx(), com(), unknown_app(3), unknown_app(15),
                              unknown_app(4, b''), unknown_app(12)])


@valid()
def dropped_segment_garbage_after_sof():
    return build_jpeg(_after(0xC0, com(b'\xff\xd9' * 3), app(5, b'\x00')))


@valid()
def dropped_jfxx_before_jfif_jfif_still_first_retained():
    return build_jpeg(prefix=[jfxx(), jfif()])


@valid()
def com_empty_payload():
    return build_jpeg(prefix=[com(b'')])


@valid(orientation=6, icc='retained')
def kitchen_sink_with_restarts():
    return build_jpeg(prefix=[jfif(), exif(6, 'II', extra_tags=EXTRA_TAGS_SAMPLE, gps=True, ifd1_thumbnail=True),
                              xmp(), xmp_extended(), app13_iptc(), *icc_chunks(make_icc_profile(900), 3),
                              adobe(1), com(), unknown_app(3)],
                      restart_interval=3, intervals=9)


# ============================================================ refusal rows (one function per row)
# Each entry maps a short name to (builder, expected Rule_Code) in MUTATIONS. Expected codes follow
# the design's walker pseudocode and refusal tables. MUTATION_NOTES records the few rows where the
# design leaves the code open.

def _header_bytes():
    return SOI + b''.join(canonical_segments())


# ---- container: SOI, truncation, lengths

@mutation('JPEG_NOT_JPEG')
def not_jpeg_png_bytes():
    return PNG_BYTES


@mutation('JPEG_NOT_JPEG')
def not_jpeg_garbage():
    return bytes(range(32))


@mutation('JPEG_NOT_JPEG')
def not_jpeg_leading_byte_before_soi():
    return b'\x00' + build_jpeg()


@mutation('JPEG_TRUNCATED')
def truncated_three_bytes():
    return SOI + b'\xff'


@mutation('JPEG_TRUNCATED')
def truncated_marker_only():
    return _header_bytes()[:2 + len(canonical_segments()[0])] + b'\xff'


@mutation('JPEG_TRUNCATED', note='Header ends after the tables with no SOS and no EOI. The design table also '
                                 'lists JPEG_NO_SOS, but no walker path reaches it from bytes.')
def ends_after_tables_no_sos():
    return SOI + b''.join(canonical_segments()[:-1])


@mutation('JPEG_TRUNCATED')
def truncated_in_scan_after_ff():
    scan = make_scan()
    return _header_bytes() + scan[:scan.index(b'\xff') + 1]


@mutation('JPEG_TRUNCATED')
def eoi_missing_last_byte():
    return build_jpeg()[:-1]


@mutation('JPEG_NO_EOI')
def scan_without_eoi():
    return build_jpeg(eoi=False)


@mutation('JPEG_NO_EOI')
def missing_eoi_with_restarts():
    return build_jpeg(restart_interval=2, intervals=3, eoi=False)


@mutation('JPEG_BAD_LENGTH')
def truncated_mid_dqt():
    return _header_bytes()[:2 + 4 + 10]


@mutation('JPEG_BAD_LENGTH')
def truncated_mid_sof():
    return _header_bytes()[:2 + len(canonical_segments()[0]) + 4 + 3]


@mutation('JPEG_BAD_LENGTH')
def truncated_mid_sos_header():
    segs = canonical_segments()
    return _header_bytes()[:2 + sum(map(len, segs[:-1])) + 4 + 2]


@mutation('JPEG_BAD_LENGTH')
def segment_length_zero():
    return build_jpeg([b'\xff\xfe\x00\x00', *canonical_segments()])


@mutation('JPEG_BAD_LENGTH')
def segment_length_one():
    return build_jpeg([b'\xff\xfe\x00\x01', *canonical_segments()])


@mutation('JPEG_BAD_LENGTH')
def segment_length_past_end():
    return build_jpeg([b'\xff\xe5\xff\xff' + b'x' * 10])


@mutation('JPEG_BAD_LENGTH')
def dropped_segment_length_past_end():
    return SOI + b''.join(canonical_segments()[:-1]) + b'\xff\xfe\x10\x00abc'


# ---- fill bytes, stray bytes, unexpected markers

@mutation('JPEG_FILL_BYTE')
def fill_byte_between_segments():
    segs = canonical_segments()
    return SOI + segs[0] + b'\xff' + b''.join(segs[1:]) + make_scan() + EOI


@mutation('JPEG_FILL_BYTE')
def fill_byte_before_first_marker():
    return SOI + b'\xff' + b''.join(canonical_segments()) + make_scan() + EOI


@mutation('JPEG_FILL_BYTE')
def fill_byte_in_scan():
    return build_jpeg(scan=b'\x12\xff\xff\x00' + make_scan())


@mutation('JPEG_MARKER_UNEXPECTED')
def stray_byte_between_segments():
    segs = canonical_segments()
    return SOI + segs[0] + b'\x00' + b''.join(segs[1:]) + make_scan() + EOI


@mutation('JPEG_MARKER_UNEXPECTED')
def eoi_before_scan():
    return SOI + b''.join(canonical_segments()[:-1]) + EOI


@mutation('JPEG_MARKER_UNEXPECTED')
def second_soi_before_scan():
    return build_jpeg(_after(0xDB, b'\xff\xd8'))


@mutation('JPEG_MARKER_UNEXPECTED')
def tem_marker():
    return build_jpeg(_after(0xDB, b'\xff\x01'))


@mutation('JPEG_MARKER_UNEXPECTED')
def rst_marker_before_scan():
    return build_jpeg(_after(0xDB, b'\xff\xd0'))


# ---- frame kinds

def _frame_kind(name, kind, code):
    _mut(name, code, lambda: build_jpeg(sof_kind=kind))


_frame_kind('progressive_sof2', 0xC2, 'JPEG_PROGRESSIVE')
_frame_kind('lossless_sof3', 0xC3, 'JPEG_LOSSLESS')
for _k in (0xC5, 0xC6, 0xC7):
    _frame_kind(f'hierarchical_sof{_k - 0xC0}', _k, 'JPEG_HIERARCHICAL')
for _k in (0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
    _frame_kind(f'arithmetic_sof{_k - 0xC0}', _k, 'JPEG_ARITHMETIC')


def _extra_marker(name, marker, code):
    _mut(name, code, lambda: build_jpeg(_after(0xDB, seg(marker, b'\x00\x00'))))


_extra_marker('arithmetic_dac_segment', 0xCC, 'JPEG_ARITHMETIC')
_extra_marker('hierarchical_dhp_segment', 0xDE, 'JPEG_HIERARCHICAL')
_extra_marker('hierarchical_exp_segment', 0xDF, 'JPEG_HIERARCHICAL')
_extra_marker('dnl_segment', 0xDC, 'JPEG_MARKER_DNL')
for _m in (0x02, 0x50, 0xBF):
    _extra_marker(f'reserved_marker_{_m:02x}', _m, 'JPEG_MARKER_RESERVED')
_extra_marker('jpg_marker_c8', 0xC8, 'JPEG_MARKER_RESERVED')
_extra_marker('jpgn_marker_f0', 0xF0, 'JPEG_MARKER_RESERVED')
_extra_marker('jpgn_marker_fd', 0xFD, 'JPEG_MARKER_RESERVED')


# ---- SOF count and content

@mutation('JPEG_NO_SOF')
def no_sof():
    return build_jpeg(_without(0xC0))


@mutation('JPEG_MULTI_SOF')
def multi_sof_two_baseline():
    return build_jpeg(_after(0xC0, sof()))


@mutation('JPEG_MULTI_SOF')
def multi_sof_baseline_then_extended():
    return build_jpeg(_after(0xC0, sof(0xC1)))


def _frame_mut(name, **kw):
    _mut(name, 'JPEG_FRAME_INVALID', lambda: build_jpeg(_replace(0xC0, sof(**kw))))


_frame_mut('frame_precision_12', precision=12)
_frame_mut('frame_precision_0', precision=0)
_frame_mut('frame_zero_width', width=0)
_frame_mut('frame_zero_height', height=0)
_frame_mut('frame_length_slack_byte', extra=b'\x00')
_frame_mut('frame_duplicate_component_ids', comp_ids=(1, 1, 3))
_frame_mut('frame_sampling_h_zero', sampling=(0x01, 0x11, 0x11))
_frame_mut('frame_sampling_h_five', sampling=(0x51, 0x11, 0x11))
_frame_mut('frame_sampling_v_five', sampling=(0x15, 0x11, 0x11))
_frame_mut('frame_quant_selector_four', tq=(4, 0, 0))
_frame_mut('frame_two_components', comp_ids=(1, 2), sampling=(0x11, 0x11), tq=(0, 0))
_frame_mut('frame_five_components', comp_ids=(1, 2, 3, 4, 5), sampling=(0x11,) * 5, tq=(0,) * 5)


# ---- DQT / DHT / DRI rules (beyond-3.13 rows 1 to 3)

def _table_mut(name, marker, new, code='JPEG_TABLE_INVALID'):
    _mut(name, code, lambda: build_jpeg(_replace(marker, new)))


_table_mut('dqt_slack_byte', 0xDB, dqt(extra=b'\x00'))
_table_mut('dqt_bad_precision_2', 0xDB, dqt(precision=2))
_table_mut('dqt_bad_table_id_4', 0xDB, dqt(table_id=4))
_table_mut('dqt_short_table_63_bytes', 0xDB, dqt(values=bytes(63)))
_table_mut('dqt_empty', 0xDB, seg(0xDB, b''))
_table_mut('dht_slack_byte', 0xC4, dht(0, 0, extra=b'\x00'))
_table_mut('dht_counts_exceed_256', 0xC4, dht(0, 0, bits=[255, 2] + [0] * 14, vals=bytes(257)))
_table_mut('dht_values_one_short', 0xC4, dht(0, 0, vals=DC_VALS[:-1]))
_table_mut('dht_bad_class_2', 0xC4, dht(2, 0))
_table_mut('dht_bad_table_id_4', 0xC4, dht(0, 4))
_table_mut('dht_empty', 0xC4, seg(0xC4, b''))


@mutation('JPEG_TABLE_INVALID')
def dri_length_six():
    return build_jpeg(before_sos=[seg(0xDD, struct.pack('>HH', 4, 0))])


@mutation('JPEG_TABLE_INVALID')
def dri_empty_payload():
    return build_jpeg(before_sos=[seg(0xDD, b'')])


# ---- SOS header rules (row 5)

def _sos_mut(name, **kw):
    _mut(name, 'JPEG_SCAN_HEADER_INVALID', lambda: build_jpeg(_replace(0xDA, sos(**kw))))


_sos_mut('sos_ns_one_for_three_components', comp_ids=(1,))
_sos_mut('sos_ns_field_disagrees_with_length', ns=2)
_sos_mut('sos_unknown_component_selector', comp_ids=(1, 2, 9))
_sos_mut('sos_duplicate_component_selector', comp_ids=(1, 1, 3))
_sos_mut('sos_dc_selector_four', dc=(4, 0, 0))
_sos_mut('sos_ac_selector_four', ac=(0, 4, 0))
_sos_mut('sos_spectral_start_nonzero', ss=1)
_sos_mut('sos_spectral_end_62', se=62)
_sos_mut('sos_successive_approximation_nonzero', ahal=0x01)
_sos_mut('sos_slack_byte', extra=b'\x00')


@mutation('JPEG_NO_SOF', note='SOS reached with no frame header.')
def sos_without_sof():
    return build_jpeg(_without(0xC0))


@mutation('JPEG_MULTI_SOS', note='Design table lists JPEG_MULTI_SOS, but the walker pseudocode ends the '
                                       'header loop at the first SOS, so a second SOS appears as FF DA inside '
                                       'entropy data. Task 3.2 chose JPEG_MULTI_SOS for these bytes.')
def multi_sos_second_scan():
    segs = canonical_segments()
    return SOI + b''.join(segs) + make_scan() + segs[-1] + make_scan() + EOI


# ---- table references (row 6)

@mutation('JPEG_TABLE_MISSING')
def missing_dqt():
    return build_jpeg(_without(0xDB))


@mutation('JPEG_TABLE_MISSING')
def missing_second_quant_table():
    return build_jpeg([dqt(0), sof(tq=(0, 1, 1)), dht(0, 0), dht(1, 0), sos()])


@mutation('JPEG_TABLE_MISSING')
def missing_dc_huffman_table():
    return build_jpeg([dqt(0), sof(), dht(1, 0), sos()])


@mutation('JPEG_TABLE_MISSING')
def missing_ac_huffman_table():
    return build_jpeg([dqt(0), sof(), dht(0, 0), sos()])


@mutation('JPEG_TABLE_MISSING')
def missing_all_huffman_tables():
    return build_jpeg([dqt(0), sof(), sos()])


@mutation('JPEG_TABLE_MISSING')
def huffman_selector_wrong_id():
    """Only DC id 1 and AC id 1 are defined; the scan selects id 0."""
    return build_jpeg([dqt(0), sof(), dht(0, 1), dht(1, 1), sos()])


@mutation('JPEG_TABLE_MISSING')
def huffman_ac_defined_as_dc_class_only():
    """Two DC tables (ids 0 and 1) and no AC table; the scan needs AC id 0."""
    return build_jpeg([dqt(0), sof(), dht(0, 0), dht(0, 1), sos()])


# ---- restart markers (row 7)

@mutation('JPEG_SCAN_RESTART')
def rst_out_of_order():
    return build_jpeg(before_sos=[dri(2)], scan=make_scan(3, rst_sequence=[0, 2]))


@mutation('JPEG_SCAN_RESTART')
def rst_wrong_start():
    return build_jpeg(before_sos=[dri(2)], scan=make_scan(3, rst_sequence=[1, 2]))


@mutation('JPEG_SCAN_RESTART')
def rst_repeated_number():
    return build_jpeg(before_sos=[dri(2)], scan=make_scan(3, rst_sequence=[0, 0]))


@mutation('JPEG_SCAN_RESTART')
def rst_bad_after_wrap():
    return build_jpeg(before_sos=[dri(2)], scan=make_scan(10, rst_sequence=[0, 1, 2, 3, 4, 5, 6, 7, 1]))


@mutation('JPEG_SCAN_RESTART')
def rst_without_dri():
    return build_jpeg(scan=make_scan(2))


@mutation('JPEG_SCAN_RESTART')
def rst_with_dri_zero():
    return build_jpeg(before_sos=[dri(0)], scan=make_scan(2))


@mutation('JPEG_SCAN_RESTART')
def rst_after_dri_reset_to_zero():
    return build_jpeg(before_sos=[dri(4), dri(0)], scan=make_scan(2))


# ---- scan data (row 8, escapes, trailing bytes)

@mutation('JPEG_SCAN_EMPTY')
def scan_empty():
    return build_jpeg(scan=b'')


@mutation('JPEG_SCAN_BAD_ESCAPE')
def scan_bad_escape_ff41():
    return build_jpeg(scan=b'\x12\x34\xff\x41' + make_scan())


@mutation('JPEG_SCAN_BAD_ESCAPE')
def scan_contains_sof_marker():
    return build_jpeg(scan=b'\x12\x34\xff\xc0' + make_scan())


@mutation('JPEG_SCAN_BAD_ESCAPE')
def scan_contains_soi_marker():
    return build_jpeg(scan=b'\x12\x34\xff\xd8' + make_scan())


@mutation('JPEG_TRAILING_DATA')
def trailing_byte_after_eoi():
    return build_jpeg() + b'\x00'


@mutation('JPEG_TRAILING_DATA')
def trailing_second_eoi():
    return build_jpeg() + EOI


@mutation('JPEG_TRAILING_DATA')
def trailing_mpf_like_secondary_image():
    return build_jpeg(prefix=[mpf()]) + build_jpeg(width=8, height=8)


# ---- JFIF / Adobe

def _prefix_mut(name, code, prefix, note=None):
    _mut(name, code, lambda: build_jpeg(prefix=prefix() if callable(prefix) else prefix), note)


_prefix_mut('jfif_length_15', 'JPEG_JFIF_INVALID', lambda: [jfif(length=15)])
_prefix_mut('jfif_thumbnail_dimensions_length_16', 'JPEG_JFIF_THUMBNAIL', lambda: [jfif(thumbnail=(1, 1))])
_prefix_mut('jfif_thumbnail_with_data', 'JPEG_JFIF_THUMBNAIL', lambda: [jfif(thumbnail=(2, 2), thumb_data=True)],
            note='Real thumbnail: length above 16 with nonzero dimensions. The design maps this to '
                 'JPEG_JFIF_THUMBNAIL, so the thumbnail check must come before the length check.')
_prefix_mut('jfif_thumbnail_width_only', 'JPEG_JFIF_THUMBNAIL', lambda: [jfif(thumbnail=(1, 0))])
_prefix_mut('jfif_duplicate', 'JPEG_JFIF_DUPLICATE', lambda: [jfif(), jfif()])
_prefix_mut('jfif_after_retained_adobe', 'JPEG_JFIF_MISPLACED', lambda: [adobe(1), jfif()])
_prefix_mut('jfif_after_retained_icc', 'JPEG_JFIF_MISPLACED', lambda: [*icc_chunks(make_icc_profile(300), 1), jfif()])
_prefix_mut('adobe_length_15', 'JPEG_ADOBE_INVALID', lambda: [adobe(1, length=15)])
_prefix_mut('adobe_length_13', 'JPEG_ADOBE_INVALID', lambda: [adobe(1, length=13)])
_prefix_mut('adobe_transform_3', 'JPEG_ADOBE_INVALID', lambda: [adobe(3)])
_prefix_mut('adobe_transform_255', 'JPEG_ADOBE_INVALID', lambda: [adobe(255)])
_prefix_mut('adobe_duplicate', 'JPEG_ADOBE_DUPLICATE', lambda: [adobe(1), adobe(0)])


@mutation('JPEG_JFIF_MISPLACED')
def jfif_after_dqt():
    segs = canonical_segments()
    return build_jpeg([segs[0], jfif(), *segs[1:]])


# ---- Exif and orientation

_prefix_mut('exif_duplicate', 'JPEG_EXIF_DUPLICATE', lambda: [exif(6, 'MM'), exif(6, 'MM')])
_prefix_mut('exif_duplicate_second_without_orientation', 'JPEG_EXIF_DUPLICATE', lambda: [exif(6, 'MM'), exif(None, 'II')])

for _name, _kw in (('exif_short_tiff_header', {'malformed': 'short_header'}),
                   ('exif_bad_byte_order', {'malformed': 'bad_order'}),
                   ('exif_bad_magic_43', {'malformed': 'bad_magic'}),
                   ('exif_ifd0_offset_below_8', {'malformed': 'ifd0_offset_low'}),
                   ('exif_ifd0_offset_out_of_range', {'malformed': 'ifd0_offset_out'}),
                   ('exif_ifd0_entries_past_end', {'malformed': 'entries_past_end'})):
    _prefix_mut(_name, 'JPEG_EXIF_MALFORMED', (lambda kw=_kw: [exif(6, 'MM', **kw)]))

_prefix_mut('exif_no_tiff_block', 'JPEG_EXIF_MALFORMED', lambda: [app(1, b'Exif\x00\x00')])
_prefix_mut('exif_tiff_block_four_bytes', 'JPEG_EXIF_MALFORMED', lambda: [app(1, b'Exif\x00\x00MM\x00*')])

for _name, _kw in (('orientation_zero', {'orientation': 0}),
                   ('orientation_nine', {'orientation': 9}),
                   ('orientation_65535', {'orientation': 65535}),
                   ('orientation_duplicate_tag', {'orientation': 6, 'duplicate_orientation': True}),
                   ('orientation_type_byte', {'orientation': 6, 'orient_type': 1}),
                   ('orientation_type_long', {'orientation': 6, 'orient_type': 4}),
                   ('orientation_count_two', {'orientation': 6, 'orient_count': 2}),
                   ('orientation_count_zero', {'orientation': 6, 'orient_count': 0})):
    for _order in ('MM', 'II'):
        _prefix_mut(f'exif_{_name}_{_order.lower()}', 'JPEG_ORIENTATION_INVALID',
                    (lambda kw=_kw, o=_order: [exif(byte_order=o, **kw)]))


# ---- ICC (rules of ICC_Validation and beyond-3.13 row 11)

def _icc_mut(name, code, build, note=None):
    _mut(name, code, lambda: build_jpeg(prefix=build()), note)


_icc_mut('icc_missing_chunk_two_of_three', 'ICC_CHUNK_INVALID',
         lambda: [c for i, c in enumerate(icc_chunks(make_icc_profile(1000), 3)) if i != 1])
_icc_mut('icc_missing_first_chunk', 'ICC_CHUNK_INVALID',
         lambda: icc_chunks(make_icc_profile(1000), 3)[1:])
_icc_mut('icc_duplicate_sequence', 'ICC_CHUNK_INVALID',
         lambda: icc_chunks(make_icc_profile(1000), 3, seq_override=[1, 2, 2]))
_icc_mut('icc_count_mismatch_between_chunks', 'ICC_CHUNK_INVALID',
         lambda: icc_chunks(make_icc_profile(1000), 3, count_override=[3, 3, 4]))
_icc_mut('icc_count_larger_than_chunks_present', 'ICC_CHUNK_INVALID',
         lambda: icc_chunks(make_icc_profile(1000), 2, count_override=3))
_icc_mut('icc_sequence_zero', 'ICC_CHUNK_INVALID',
         lambda: icc_chunks(make_icc_profile(1000), 2, seq_override=[0, 1]))
_icc_mut('icc_sequence_above_count', 'ICC_CHUNK_INVALID',
         lambda: icc_chunks(make_icc_profile(1000), 2, seq_override=[1, 3]))
_icc_mut('icc_count_zero', 'ICC_CHUNK_INVALID',
         lambda: icc_chunks(make_icc_profile(300), 1, count_override=0, seq_override=[1]))
_icc_mut('icc_two_profile_sets', 'ICC_CHUNK_INVALID',
         lambda: icc_chunks(make_icc_profile(300), 1) + icc_chunks(make_icc_profile(300), 1))
_icc_mut('icc_chunk_payload_too_short', 'ICC_CHUNK_INVALID', lambda: [app(2, ICC_SIG + b'\x01')])
_icc_mut('icc_size_field_larger_than_data', 'ICC_SIZE_MISMATCH',
         lambda: icc_chunks(make_icc_profile(300, size_field=301), 1))
_icc_mut('icc_size_field_smaller_than_data', 'ICC_SIZE_MISMATCH',
         lambda: icc_chunks(make_icc_profile(300, size_field=299), 1))
_icc_mut('icc_profile_shorter_than_128', 'ICC_SIZE_MISMATCH',
         lambda: icc_chunks(make_icc_profile(127), 1))
_icc_mut('icc_profile_shorter_than_128_multi', 'ICC_SIZE_MISMATCH',
         lambda: icc_chunks(make_icc_profile(100), 2))
_icc_mut('icc_missing_acsp', 'ICC_SIGNATURE',
         lambda: icc_chunks(make_icc_profile(300, acsp=False), 1))
_icc_mut('icc_over_one_mebibyte', 'ICC_TOO_LARGE',
         lambda: icc_chunks(make_icc_profile(1048577), 17))
