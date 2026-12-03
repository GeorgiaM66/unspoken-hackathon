"""Caption measurement and wrapping for the 720x1280 renderer (stdlib only).

Font widths come from a small TrueType/OpenType/TTC reader (font index 0:
``head``, ``hhea``, ``hmtx`` and ``cmap`` formats 4 and 12). If the font cannot
be parsed, measurement falls back to a conservative 1.0 em per character, which
is never narrower than the parsed width for ASCII text.

Line height for the caption box is derived from ``hhea`` (ascender - descender
+ lineGap) scaled to the font size, because drawtext uses the font's real
ascent/descent (about 1.3 em for Microsoft YaHei) rather than the font size.
Without a parsed font it falls back to 1.4 em. This keeps the y0 check
conservative.

Error messages never contain caption text.
"""
from __future__ import annotations

import bisect
import functools
import struct
from pathlib import Path
from typing import Callable

FRAME_W, FRAME_H = 720, 1280
SIDE_MARGIN, BOX_BORDER, BOTTOM_MARGIN = 40, 16, 100
SAFE_WIDTH = FRAME_W - 2 * (SIDE_MARGIN + BOX_BORDER)  # 608
SIZES = (36, 32, 28)
MAX_LINES_AT_36_32 = 2
MAX_LINES_AT_28 = 4
LINE_SPACING = 8
SAFETY = 1.03
FALLBACK_LINE_HEIGHT_EM = 1.4

CLOSING_PUNCTUATION = frozenset(",.;:!?)]}'\"，。、；：！？）」』")

_PARSE_ERRORS = (struct.error, IndexError, OSError, ValueError, OverflowError)


class FontMetrics:
    """Advance widths and vertical metrics of font index 0."""

    def __init__(self, units_per_em, advances_fn, lookups, line_height_em):
        self.units_per_em = units_per_em
        self.line_height_em = line_height_em
        self._advance_of_glyph = advances_fn
        self._lookups = lookups

    def advance(self, codepoint: int) -> int | None:
        """Advance width in font units, or None if the font has no glyph."""
        try:
            for lookup in self._lookups:
                glyph = lookup(codepoint)
                if glyph:
                    return self._advance_of_glyph(glyph)
        except _PARSE_ERRORS:
            return None
        return None


def _tables(data: bytes) -> dict[bytes, tuple[int, int]]:
    base = 0
    if data[:4] == b"ttcf":
        base = struct.unpack_from(">I", data, 12)[0]
    if data[base:base + 4] not in (b"\x00\x01\x00\x00", b"OTTO", b"true"):
        raise ValueError("unknown sfnt")
    num = struct.unpack_from(">H", data, base + 4)[0]
    tables = {}
    for i in range(num):
        tag, _chk, off, length = struct.unpack_from(">4sIII", data, base + 12 + 16 * i)
        tables[tag] = (off, length)
    return tables


def _format4_lookup(data: bytes, off: int):
    seg_x2 = struct.unpack_from(">H", data, off + 6)[0]
    n = seg_x2 // 2
    ends = struct.unpack_from(f">{n}H", data, off + 14)
    starts = struct.unpack_from(f">{n}H", data, off + 16 + seg_x2)
    deltas = struct.unpack_from(f">{n}H", data, off + 16 + 2 * seg_x2)
    ro_pos = off + 16 + 3 * seg_x2
    range_offsets = struct.unpack_from(f">{n}H", data, ro_pos)

    def lookup(cp: int) -> int:
        if cp > 0xFFFF:
            return 0
        i = bisect.bisect_left(ends, cp)
        if i >= n or starts[i] > cp:
            return 0
        ro = range_offsets[i]
        if ro == 0:
            return (cp + deltas[i]) & 0xFFFF
        glyph = struct.unpack_from(">H", data, ro_pos + 2 * i + ro + 2 * (cp - starts[i]))[0]
        return (glyph + deltas[i]) & 0xFFFF if glyph else 0

    return lookup


def _format12_lookup(data: bytes, off: int):
    n = struct.unpack_from(">I", data, off + 12)[0]
    flat = struct.unpack_from(f">{3 * n}I", data, off + 16)
    starts, ends, glyphs = flat[0::3], flat[1::3], flat[2::3]

    def lookup(cp: int) -> int:
        i = bisect.bisect_left(ends, cp)
        if i >= n or starts[i] > cp:
            return 0
        return glyphs[i] + cp - starts[i]

    return lookup


def _cmap_lookups(data: bytes, cmap_off: int) -> list:
    count = struct.unpack_from(">H", data, cmap_off + 2)[0]
    found = []
    for i in range(count):
        platform, encoding, sub = struct.unpack_from(">HHI", data, cmap_off + 4 + 8 * i)
        fmt = struct.unpack_from(">H", data, cmap_off + sub)[0]
        if fmt == 12 and (platform, encoding) == (3, 10):
            prio = 0
        elif fmt == 12 and platform == 0:
            prio = 1
        elif fmt == 4 and (platform, encoding) == (3, 1):
            prio = 2
        elif fmt == 4 and platform == 0:
            prio = 3
        else:
            continue
        found.append((prio, fmt, cmap_off + sub))
    found.sort()
    lookups = []
    for _prio, fmt, off in found:
        lookups.append(_format12_lookup(data, off) if fmt == 12 else _format4_lookup(data, off))
    return lookups


def load_font(path) -> FontMetrics | None:
    """Parse font index 0 of a .ttf/.otf/.ttc file; None if unparseable."""
    try:
        data = Path(path).read_bytes()
        tables = _tables(data)
        units = struct.unpack_from(">H", data, tables[b"head"][0] + 18)[0]
        if units <= 0:
            return None
        hhea = tables[b"hhea"][0]
        ascender, descender, gap = struct.unpack_from(">hhh", data, hhea + 4)
        n_metrics = struct.unpack_from(">H", data, hhea + 34)[0]
        hmtx = tables[b"hmtx"][0]
        if n_metrics <= 0 or hmtx + 4 * n_metrics > len(data):
            return None
        lookups = _cmap_lookups(data, tables[b"cmap"][0])
        if not lookups:
            return None
        height = (ascender - descender + gap) / units
        if height <= 0:
            height = FALLBACK_LINE_HEIGHT_EM

        def advance_of_glyph(glyph: int) -> int:
            return struct.unpack_from(">H", data, hmtx + 4 * min(glyph, n_metrics - 1))[0]

        return FontMetrics(units, advance_of_glyph, lookups, height)
    except (KeyError, *_PARSE_ERRORS):
        return None


@functools.lru_cache(maxsize=8)
def _load_cached(path: str, mtime_ns: int, size: int) -> FontMetrics | None:
    return load_font(path)


def caption_font_metrics(font_path):
    try:
        resolved = Path(font_path).resolve()
        st = resolved.stat()
        return _load_cached(str(resolved), st.st_mtime_ns, st.st_size)
    except (OSError, TypeError, ValueError):
        return None


def make_measure(font_path) -> Callable[[str, int], float]:
    """Return ``measure(text, font_size)`` for the font (cached per path+mtime+size).

    The returned callable has a ``line_height_em`` attribute used by caption_box.
    """
    font = caption_font_metrics(font_path)

    if font is None:
        def measure(text: str, font_size: int) -> float:
            return len(text) * font_size * SAFETY

        measure.line_height_em = FALLBACK_LINE_HEIGHT_EM
        return measure

    widths: dict[str, float] = {}

    def measure(text: str, font_size: int) -> float:
        total = 0.0
        for ch in text:
            w = widths.get(ch)
            if w is None:
                adv = font.advance(ord(ch))
                w = 1.0 if adv is None else adv / font.units_per_em
                widths[ch] = w
            total += w
        return total * font_size * SAFETY

    measure.line_height_em = font.line_height_em
    return measure


def normalize(text: str) -> str:
    return " ".join(text.split())


def wrap_caption(text: str, measure_fn: Callable[[str], float], max_width: float,
                 max_lines: int) -> list[str] | None:
    """Greedy wrap. ``measure_fn(text) -> width``. None if more than max_lines."""
    norm = normalize(text)
    if not norm:
        return None
    lines: list[str] = []
    cur = ""

    def flush() -> bool:
        nonlocal cur
        if cur:
            lines.append(cur)
        cur = ""
        return len(lines) <= max_lines

    for token in norm.split(" "):
        if cur and measure_fn(cur + " " + token) <= max_width:
            cur += " " + token
            continue
        if not cur and measure_fn(token) <= max_width:
            cur = token
            continue
        if measure_fn(token) <= max_width:
            if not flush():
                return None
            cur = token
            continue
        # Token wider than a line: flush, then break by character.
        if not flush():
            return None
        for ch in token:
            if measure_fn(ch) > max_width:
                return None
            if cur and measure_fn(cur + ch) > max_width:
                if not flush():
                    return None
            cur += ch
    if not flush():
        return None

    # Closing punctuation must not start a line when the previous line can hold it.
    fixed: list[str] = []
    for line in lines:
        while fixed and line and line[0] in CLOSING_PUNCTUATION \
                and measure_fn(fixed[-1] + line[0]) <= max_width:
            fixed[-1] += line[0]
            line = line[1:]
        if line:
            fixed.append(line)

    if "".join("".join(fixed).split()) != "".join(norm.split()) or len(fixed) > max_lines:
        raise RuntimeError("caption wrapping failed its content-preservation check")
    return fixed


def layout_caption(text: str, font_path) -> tuple[list[str], int]:
    """Choose wrapped lines and a font size, or raise ValueError if too long."""
    measure = make_measure(font_path)
    norm = normalize(text)
    attempts = ((36, MAX_LINES_AT_36_32), (32, MAX_LINES_AT_36_32),
                (28, MAX_LINES_AT_36_32), (28, MAX_LINES_AT_28))
    if norm:
        for size, max_lines in attempts:
            lines = wrap_caption(norm, lambda s, size=size: measure(s, size),
                                 SAFE_WIDTH, max_lines)
            if lines is not None:
                if size == 36 and len(lines) == 1 and norm == text:
                    return [text], 36
                return lines, size
    raise ValueError("caption too long to render legibly; shorten the caption")


def caption_box(lines: list[str], font_size: int,
                measure_fn: Callable[[str, int], float]) -> tuple[float, float, float, float]:
    """Conservative (x0, y0, x1, y1) of the drawn caption including its box border."""
    text_w = max(measure_fn(line, font_size) for line in lines)
    line_h = getattr(measure_fn, "line_height_em", FALLBACK_LINE_HEIGHT_EM) * font_size
    n = len(lines)
    text_h = n * line_h + (n - 1) * LINE_SPACING
    x0 = (FRAME_W - text_w) / 2 - BOX_BORDER
    x1 = x0 + text_w + 2 * BOX_BORDER
    y1 = FRAME_H - BOTTOM_MARGIN + BOX_BORDER
    y0 = FRAME_H - BOTTOM_MARGIN - text_h - BOX_BORDER
    return x0, y0, x1, y1
