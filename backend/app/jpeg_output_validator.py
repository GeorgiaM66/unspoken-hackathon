"""Independent structural validator for sanitized JPEG output.

This is structural verification only. It does not decode the image, it does not
guarantee that the image decodes or looks correct, and it does not verify how a
provider treats orientation. It re-walks the output bytes with its own marker loop
and its own constants. It receives only the output bytes and the expected
orientation value (None or 1..8), never any sanitizer state, and imports only
``struct``.
"""

import struct

_MAX_ICC = 1048576

_VAL_CODES = ('VAL_NO_SOI', 'VAL_NO_EOI', 'VAL_SOF_COUNT', 'VAL_SOS_COUNT', 'VAL_FORBIDDEN_SEGMENT',
              'VAL_JFIF', 'VAL_ADOBE', 'VAL_ICC', 'VAL_EXIF', 'VAL_ORIENTATION_MISMATCH',
              'VAL_TRAILING', 'VAL_STRUCTURE')

_APP1_HEAD = (b'\xff\xe1\x00\x22' + b'Exif\x00\x00' + b'MM\x00\x2a\x00\x00\x00\x08'
              + b'\x00\x01' + b'\x01\x12\x00\x03\x00\x00\x00\x01\x00')
_APP1_TAIL = b'\x00\x00\x00\x00\x00\x00'
_APP1_LEN = 36


class JpegValidationRefusal(Exception):
    """Structural validation refused the output. The message is the code only."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _refuse(code):
    raise JpegValidationRefusal(code)


def _check_expected(expected):
    if expected is None:
        return
    if isinstance(expected, bool) or not isinstance(expected, int) or not 1 <= expected <= 8:
        _refuse('VAL_STRUCTURE')


def _parse_dqt(body, tables):
    i, n = 0, len(body)
    if n == 0:
        _refuse('VAL_STRUCTURE')
    while i < n:
        pq, tq = body[i] >> 4, body[i] & 15
        if pq > 1 or tq > 3:
            _refuse('VAL_STRUCTURE')
        i += 1 + 64 * (pq + 1)
        if i > n:
            _refuse('VAL_STRUCTURE')
        tables.add(tq)


def _parse_dht(body, tables):
    i, n = 0, len(body)
    if n == 0:
        _refuse('VAL_STRUCTURE')
    while i < n:
        if i + 17 > n:
            _refuse('VAL_STRUCTURE')
        tc, th = body[i] >> 4, body[i] & 15
        if tc > 1 or th > 3:
            _refuse('VAL_STRUCTURE')
        total = sum(body[i + 1:i + 17])
        if total == 0 or total > 256:
            _refuse('VAL_STRUCTURE')
        i += 17 + total
        if i > n:
            _refuse('VAL_STRUCTURE')
        tables.add((tc, th))


def validate_sanitized_jpeg(data, expected_orientation):
    """Check the structure of sanitized JPEG bytes. Returns None on success, raises
    JpegValidationRefusal(code) otherwise. Structural verification only."""
    _check_expected(expected_orientation)
    if not isinstance(data, (bytes, bytearray)):
        _refuse('VAL_STRUCTURE')
    n = len(data)
    if n < 2 or data[0] != 0xFF or data[1] != 0xD8:
        _refuse('VAL_NO_SOI')

    pos = 2
    index = 0                      # count of segments seen after SOI
    jfif = adobe = False
    app1_value = None
    app1_seen = False
    dq_tables, dh_tables = set(), set()
    sof_comps = None               # list of (id, tq)
    restart_interval = 0
    icc_chunks, icc_count, icc_total = {}, None, 0
    sos_end = None
    sos_info = None

    while True:
        if pos + 2 > n:
            _refuse('VAL_NO_EOI')
        if data[pos] != 0xFF:
            _refuse('VAL_STRUCTURE')
        m = data[pos + 1]
        if m == 0xD9:
            _refuse('VAL_SOS_COUNT')
        if m == 0xFF or m == 0x00 or m == 0x01 or m == 0xD8 or 0xD0 <= m <= 0xD7:
            _refuse('VAL_STRUCTURE')
        if pos + 4 > n:
            _refuse('VAL_STRUCTURE')
        length = (data[pos + 2] << 8) | data[pos + 3]
        if length < 2 or pos + 2 + length > n:
            _refuse('VAL_STRUCTURE')
        body = data[pos + 4:pos + 2 + length]
        seg_end = pos + 2 + length

        if m == 0xDB:
            _parse_dqt(body, dq_tables)
        elif m == 0xC4:
            _parse_dht(body, dh_tables)
        elif m == 0xDD:
            if length != 4:
                _refuse('VAL_STRUCTURE')
            restart_interval = (body[0] << 8) | body[1]
        elif m in (0xC0, 0xC1):
            if sof_comps is not None:
                _refuse('VAL_SOF_COUNT')
            if len(body) < 6 or body[0] != 8:
                _refuse('VAL_STRUCTURE')
            nf = body[5]
            if not 1 <= nf <= 4 or len(body) != 6 + 3 * nf:
                _refuse('VAL_STRUCTURE')
            if ((body[1] << 8) | body[2]) == 0 or ((body[3] << 8) | body[4]) == 0:
                _refuse('VAL_STRUCTURE')
            sof_comps = []
            for k in range(nf):
                cid, samp, tq = body[6 + 3 * k], body[7 + 3 * k], body[8 + 3 * k]
                if not (1 <= samp >> 4 <= 4 and 1 <= samp & 15 <= 4) or tq > 3:
                    _refuse('VAL_STRUCTURE')
                sof_comps.append((cid, tq))
            if len({c for c, _ in sof_comps}) != nf:
                _refuse('VAL_STRUCTURE')
        elif m == 0xE0:
            if not body.startswith(b'JFIF\x00'):
                _refuse('VAL_FORBIDDEN_SEGMENT')
            if jfif or index != 0 or length != 16 or body[12] != 0 or body[13] != 0:
                _refuse('VAL_JFIF')
            jfif = True
        elif m == 0xE1:
            if app1_seen or index != (1 if jfif else 0):
                _refuse('VAL_EXIF')
            if length != _APP1_LEN - 2 or data[pos:seg_end][:len(_APP1_HEAD)] != _APP1_HEAD \
                    or data[seg_end - 6:seg_end] != _APP1_TAIL:
                _refuse('VAL_EXIF')
            app1_value = data[pos + len(_APP1_HEAD)]
            if not 2 <= app1_value <= 8:
                _refuse('VAL_EXIF')
            app1_seen = True
        elif m == 0xE2:
            if not body.startswith(b'ICC_PROFILE\x00'):
                _refuse('VAL_FORBIDDEN_SEGMENT')
            if len(body) < 14:
                _refuse('VAL_ICC')
            seq, cnt = body[12], body[13]
            if cnt < 1 or seq < 1 or seq > cnt or seq in icc_chunks:
                _refuse('VAL_ICC')
            if icc_count is not None and cnt != icc_count:
                _refuse('VAL_ICC')
            icc_count = cnt
            icc_total += len(body) - 14
            if icc_total > _MAX_ICC:
                _refuse('VAL_ICC')
            icc_chunks[seq] = body[14:]
        elif m == 0xEE:
            if not body.startswith(b'Adobe'):
                _refuse('VAL_FORBIDDEN_SEGMENT')
            if adobe or length != 14 or body[11] > 2:
                _refuse('VAL_ADOBE')
            adobe = True
        elif m == 0xDA:
            if sof_comps is None:
                _refuse('VAL_SOF_COUNT')
            ns = body[0] if body else 0
            if len(body) != 1 + 2 * ns + 3:
                _refuse('VAL_STRUCTURE')
            if ns != len(sof_comps):
                _refuse('VAL_STRUCTURE')
            if body[1 + 2 * ns:] != b'\x00\x3f\x00':
                _refuse('VAL_STRUCTURE')
            for k in range(ns):
                cid, t = body[1 + 2 * k], body[2 + 2 * k]
                if cid != sof_comps[k][0] or (t >> 4) > 3 or (t & 15) > 3:
                    _refuse('VAL_STRUCTURE')
                if (0, t >> 4) not in dh_tables or (1, t & 15) not in dh_tables:
                    _refuse('VAL_STRUCTURE')
                if sof_comps[k][1] not in dq_tables:
                    _refuse('VAL_STRUCTURE')
            sos_end = seg_end
            break
        else:
            _refuse('VAL_FORBIDDEN_SEGMENT')
        index += 1
        pos = seg_end

    # ICC reassembly check
    if icc_count is not None:
        if len(icc_chunks) != icc_count:
            _refuse('VAL_ICC')
        profile = b''.join(icc_chunks[k] for k in range(1, icc_count + 1))
        if len(profile) < 128 or len(profile) > _MAX_ICC:
            _refuse('VAL_ICC')
        if struct.unpack('>I', profile[:4])[0] != len(profile) or profile[36:40] != b'acsp':
            _refuse('VAL_ICC')

    # orientation presence
    want = expected_orientation is not None and expected_orientation >= 2
    if want != app1_seen:
        _refuse('VAL_ORIENTATION_MISMATCH')
    if app1_seen and app1_value != expected_orientation:
        _refuse('VAL_ORIENTATION_MISMATCH')

    # independent scan re-scan
    if n < sos_end + 2 or data[n - 2] != 0xFF or data[n - 1] != 0xD9:
        if data.find(b'\xff\xd9', sos_end) != -1:
            _refuse('VAL_TRAILING')
        _refuse('VAL_NO_EOI')
    end = n - 2
    i = sos_end
    entropy = 0
    next_rst = 0
    while i < end:
        b = data[i]
        if b != 0xFF:
            i += 1
            entropy += 1
            continue
        if i + 1 >= n:
            _refuse('VAL_STRUCTURE')
        c = data[i + 1]
        if c == 0x00:
            entropy += 1
            i += 2
        elif 0xD0 <= c <= 0xD7:
            if restart_interval == 0 or c - 0xD0 != next_rst or entropy == 0:
                _refuse('VAL_STRUCTURE')
            next_rst = (next_rst + 1) & 7
            i += 2
        elif c == 0xD9:
            _refuse('VAL_TRAILING')
        elif c == 0xDA:
            _refuse('VAL_SOS_COUNT')
        elif c in (0xC0, 0xC1):
            _refuse('VAL_SOF_COUNT')
        else:
            _refuse('VAL_STRUCTURE')
    if i != end or entropy == 0:
        _refuse('VAL_STRUCTURE')
    return None
