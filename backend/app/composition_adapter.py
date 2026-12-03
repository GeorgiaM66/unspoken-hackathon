"""Approved CompositionPlan -> immutable render instructions (3B-3A). No FFmpeg, no writes.

Order of operations is fixed and fail-closed (picture and full composition alike):
1. Type and scope checks. 3B-3A renders technical_test scope only.
2. Source binding: the plan's SourceBinding must equal the supplied context's binding, and the
   context must carry human-reviewed alignment timing (reviewed_alignment_v1).
3. Export gate: alignment.check_plan_export(plan, context, alignment, scope). This re-validates the
   plan, its approval fingerprint and scope, the reviewed-alignment evidence (hash, spans, every
   boundary confirmed, fidelity user_verified) and the StoryPlan and NarrationPlan export gates.
4. Only then are media files resolved, hashed and inspected (EXIF orientation).

Frames come from CompositionPlan.shot_frames exactly; claim timing, shot order and source bindings
are never altered. Instructions carry display aliases: P1..Pn for StoryPlan scene photos (by scene
position) and, since 3C-4B-4M-2, X1..Xn for validated manifest photos that are not StoryPlan scenes (by
their order among such photos in the manifest). Summaries print aliases, never asset IDs, and no
narration or evidence text. Hashes here are consistency and staleness checks over local files,
not authentication.
"""
from dataclasses import dataclass, field
from fractions import Fraction
import hashlib
from pathlib import Path, PureWindowsPath
import re
import struct
import unicodedata

from backend.app.alignment import AlignmentResult, check_plan_export
from backend.app.composition import (CUE_LINE_CHARS, CUE_MAX_LINES, FPS, FRAMINGS, HEIGHT, SAMPLE_RATE,
                                     SAMPLES_PER_FRAME, SHOT_MOTIONS,
                                     WIDTH, CompositionContext, CompositionPlan, canonical_hash, total_frames_for,
                                     wrap_cue_text)
from backend.app.storyplan import StoryPlanError, choice, identifier

RENDER_SCOPES = ('technical_test',)
PHOTO_SUFFIXES = ('.jpg', '.jpeg', '.png')
MAX_PHOTO_BYTES = 64 * 1024 * 1024
_HEX64 = re.compile(r'[0-9a-f]{64}')
_COLOR = re.compile(r'#[0-9a-fA-F]{6}')
_ALIAS = re.compile(r'[PX][1-9][0-9]*')

# 3D-1B editorial frame geometry on the 720x1280 output frame (design: composition-editorial-frame).
EDITORIAL_CANVAS = '#101010'                    # same colour as the neutral card
PHOTO_BOX = (48, 96, 624, 832)                  # x, y, width, height: x 48..672, y 96..928, 3:4
CAPTION_SAFE_REGION = (16, 960, 688, 256)       # x 16..704, y 960..1216; 32 px below the photo box
MIN_EDITORIAL_DIMENSION = 64                    # D6: minimum displayed photo width and height


# --------------------------------------------------------------------------- EXIF orientation

def _tiff_orientation(tiff):
    """Orientation (1..8) from a TIFF/EXIF block's IFD0; 1 when the tag is absent."""
    if len(tiff) < 8 or tiff[:2] not in (b'II', b'MM'):
        raise StoryPlanError('EXIF: malformed TIFF header')
    order = '<' if tiff[:2] == b'II' else '>'
    if struct.unpack(order + 'H', tiff[2:4])[0] != 42:
        raise StoryPlanError('EXIF: malformed TIFF header')
    offset = struct.unpack(order + 'I', tiff[4:8])[0]
    if offset < 8 or offset + 2 > len(tiff):
        raise StoryPlanError('EXIF: IFD0 outside the block')
    count = struct.unpack(order + 'H', tiff[offset:offset + 2])[0]
    if offset + 2 + 12 * count > len(tiff):
        raise StoryPlanError('EXIF: IFD0 entries outside the block')
    for index in range(count):
        entry = tiff[offset + 2 + 12 * index: offset + 14 + 12 * index]
        tag, kind, number = struct.unpack(order + 'HHI', entry[:8])
        if tag != 0x0112:
            continue
        if kind != 3 or number != 1:
            raise StoryPlanError('EXIF: orientation must be one SHORT value')
        value = struct.unpack(order + 'H', entry[8:10])[0]
        if not 1 <= value <= 8:
            raise StoryPlanError('EXIF: orientation value outside 1..8')
        return value
    return 1


def jpeg_orientation(data):
    """EXIF orientation of JPEG bytes (1 = as stored). Malformed EXIF fails closed.

    Walks markers up to the first scan; only the first APP1 'Exif' segment is read."""
    if data[:2] != b'\xff\xd8':
        raise StoryPlanError('Not a JPEG file')
    index = 2
    while index + 4 <= len(data):
        if data[index] != 0xFF:
            raise StoryPlanError('JPEG: malformed marker sequence')
        marker = data[index + 1]
        if marker == 0xFF:                                   # fill byte
            index += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:         # standalone markers
            index += 2
            continue
        if marker in (0xDA, 0xD9):                           # start of scan / end of image
            break
        size = struct.unpack('>H', data[index + 2:index + 4])[0]
        if size < 2 or index + 2 + size > len(data):
            raise StoryPlanError('JPEG: segment length outside the file')
        segment = data[index + 4:index + 2 + size]
        if marker == 0xE1 and segment.startswith(b'Exif\x00\x00'):
            return _tiff_orientation(segment[6:])
        index += 2 + size
    return 1


def photo_orientation(name, data):
    """Orientation for a supported photo. PNG has no EXIF handling here: rendered as stored."""
    suffix = Path(name).suffix.lower()
    if suffix in ('.jpg', '.jpeg'):
        return jpeg_orientation(data)
    if suffix == '.png':
        if data[:8] != b'\x89PNG\r\n\x1a\n':
            raise StoryPlanError('Not a PNG file')
        return 1
    raise StoryPlanError('Composition rendering supports JPEG and PNG photos only')


# --------------------------------------------------------------------------- editorial photo headers (3D-1B)
# Stricter than the full_bleed readers above, which are unchanged and still used for full_bleed shots.
# Header bytes only; pixels are never decoded.

_JPEG_SOF_ALLOWED = (0xC0, 0xC1, 0xC2)          # baseline, extended sequential, progressive (Huffman)
_JPEG_NOT_SOF = (0xC4, 0xC8, 0xCC)              # DHT, JPG, DAC share the C0..CF range but are not frames


def _editorial_jpeg(data):
    """(width, height, orientation) of a JPEG accepted for editorial framing."""
    if data[:2] != b'\xff\xd8':
        raise StoryPlanError('not a JPEG file')
    index, frame, exif = 2, None, []
    while True:
        if index + 2 > len(data):
            raise StoryPlanError('JPEG header is truncated')
        if data[index] != 0xFF:
            raise StoryPlanError('JPEG: malformed marker sequence')
        marker = data[index + 1]
        if marker == 0xFF:                                   # fill byte
            index += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:         # standalone markers
            index += 2
            continue
        if marker == 0xD9:
            raise StoryPlanError('JPEG ends before its image data')
        if index + 4 > len(data):
            raise StoryPlanError('JPEG header is truncated')
        size = struct.unpack('>H', data[index + 2:index + 4])[0]
        if size < 2 or index + 2 + size > len(data):
            raise StoryPlanError('JPEG: segment length outside the file')
        segment = data[index + 4:index + 2 + size]
        if marker == 0xDA:                                   # start of scan: header complete
            break
        if 0xC0 <= marker <= 0xCF and marker not in _JPEG_NOT_SOF and frame is None:
            if marker not in _JPEG_SOF_ALLOWED:
                raise StoryPlanError(f'unsupported JPEG coding (SOF{marker - 0xC0}); use baseline or progressive JPEG')
            if len(segment) < 6:
                raise StoryPlanError('JPEG frame header is truncated')
            precision, height, width = struct.unpack('>BHH', segment[:5])
            if precision != 8:
                raise StoryPlanError(f'unsupported JPEG sample precision {precision} (8 required)')
            if width < 1 or height < 1:
                raise StoryPlanError('JPEG frame has zero width or height (DNL-defined height is not supported)')
            frame = (width, height)
        if marker == 0xE1 and segment.startswith(b'Exif\x00\x00'):
            exif.append(segment[6:])
        index += 2 + size
    if frame is None:
        raise StoryPlanError('JPEG has no frame header before its image data')
    if len(exif) > 1:
        raise StoryPlanError('JPEG has more than one APP1 Exif segment')
    orientation = _tiff_orientation(exif[0]) if exif else 1
    return frame[0], frame[1], orientation


def _editorial_png(data):
    """(width, height, 1) of a PNG accepted for editorial framing (orientation metadata refused)."""
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        raise StoryPlanError('not a PNG file')
    index, size = 8, None
    while True:
        if index + 12 > len(data):
            raise StoryPlanError('PNG ends before IEND')
        length = struct.unpack('>I', data[index:index + 4])[0]
        kind = data[index + 4:index + 8]
        if index + 12 + length > len(data):
            raise StoryPlanError('PNG chunk length outside the file')
        body = data[index + 8:index + 8 + length]
        if size is None:
            if kind != b'IHDR' or length != 13:
                raise StoryPlanError('PNG must start with an IHDR chunk')
            size = struct.unpack('>II', body[:8])
        elif kind == b'IHDR':
            raise StoryPlanError('PNG has more than one IHDR chunk')
        if kind == b'eXIf':
            raise StoryPlanError('PNG orientation metadata (eXIf) is not supported for editorial framing')
        if kind == b'acTL':
            raise StoryPlanError('animated PNG (acTL) is not supported')
        index += 12 + length
        if kind == b'IEND':
            break
    width, height = size
    if width < 1 or height < 1:
        raise StoryPlanError('PNG has zero width or height')
    return width, height, 1


def editorial_photo_header(name, data):
    """(stored width, stored height, EXIF orientation) for an editorial photo, from header bytes only."""
    suffix = Path(name).suffix.lower()
    if suffix in ('.jpg', '.jpeg'):
        return _editorial_jpeg(data)
    if suffix == '.png':
        return _editorial_png(data)
    raise StoryPlanError('Editorial framing supports JPEG and PNG photos only')


def photo_dimensions(name, data):
    """Stored (width, height) of an editorial photo, read from its header (no pixel decoding)."""
    width, height, _ = editorial_photo_header(name, data)
    return width, height


def upright_dimensions(orientation, width, height):
    """Displayed (width, height) after EXIF orientation: orientations 5 to 8 swap the axes."""
    if type(orientation) is not int or not 1 <= orientation <= 8:
        raise StoryPlanError('orientation must be 1..8')
    return (height, width) if orientation >= 5 else (width, height)


def _even_floor(value):
    return value - value % 2


def editorial_photo_rect(width, height):
    """(x, y, w, h) of the displayed photo for upright source dimensions: the largest even-sized
    rectangle at the source aspect inside PHOTO_BOX, centred on even coordinates (design, D6)."""
    if type(width) is not int or type(height) is not int:
        raise StoryPlanError('editorial photo dimensions must be integers')
    if width < 1 or height < 1:
        raise StoryPlanError('editorial photo dimensions must be positive')
    box_x, box_y, box_w, box_h = PHOTO_BOX
    if box_w * height <= box_h * width:                 # width-limited
        w, h = box_w, (box_w * height) // width
    else:                                               # height-limited
        w, h = (box_h * width) // height, box_h
    w, h = _even_floor(w), _even_floor(h)
    if w < MIN_EDITORIAL_DIMENSION or h < MIN_EDITORIAL_DIMENSION:
        raise StoryPlanError(f'photo aspect {width}:{height} would display at {w}x{h} px; editorial framing needs '
                             f'at least {MIN_EDITORIAL_DIMENSION} px in each dimension')
    return (box_x + _even_floor((box_w - w) // 2), box_y + _even_floor((box_h - h) // 2), w, h)


def _check_photo_rect(rect, label):
    box_x, box_y, box_w, box_h = PHOTO_BOX
    if not (isinstance(rect, tuple) and len(rect) == 4 and all(type(v) is int for v in rect)):
        raise StoryPlanError(f'{label}: photo_rect must be four integers')
    x, y, w, h = rect
    if any(v % 2 for v in rect):
        raise StoryPlanError(f'{label}: photo_rect values must be even')
    if w < MIN_EDITORIAL_DIMENSION or h < MIN_EDITORIAL_DIMENSION:
        raise StoryPlanError(f'{label}: photo_rect must be at least {MIN_EDITORIAL_DIMENSION} px in each dimension')
    if x < box_x or y < box_y or x + w > box_x + box_w or y + h > box_y + box_h:
        raise StoryPlanError(f'{label}: photo_rect must lie inside the editorial photo box')


# --------------------------------------------------------------------------- instructions

@dataclass(frozen=True)
class RenderShot:
    """One contiguous span of output frames. kind 'photo' uses a verified local file; 'neutral'
    is a generated solid-color card. Frames are [start_frame, end_frame)."""
    shot_id: str
    kind: str
    start_frame: int
    end_frame: int
    alias: str | None = None
    media_path: str | None = None        # POSIX path relative to the media directory
    media_sha256: str | None = None
    orientation: int | None = None
    color: str | None = None
    motion: str = 'static'               # 3C-4B-4M: photo shots only; neutral cards are always static
    asset_id: str | None = None          # 3C-4B-4M-2: authoritative manifest identity of a photo shot
    framing: str = 'full_bleed'          # 3D-1B: copied from the plan; neutral cards are always full_bleed
    photo_rect: tuple | None = None      # 3D-1B: editorial photo shots only, (x, y, w, h) inside PHOTO_BOX
    source_interval: tuple[Fraction, Fraction] | None = None
    approved_source_interval: tuple[Fraction, Fraction] | None = None

    def __post_init__(self):
        if not isinstance(self.shot_id, str) or not self.shot_id:
            raise StoryPlanError('render shot: shot_id required')
        if self.motion not in SHOT_MOTIONS:
            raise StoryPlanError(f'{self.shot_id}: unsupported motion preset')
        choice(self.framing, FRAMINGS, f'{self.shot_id}: framing')
        if self.framing == 'editorial' and self.kind == 'photo':
            if self.photo_rect is None:
                raise StoryPlanError(f'{self.shot_id}: editorial photo shots need a photo_rect')
            _check_photo_rect(self.photo_rect, self.shot_id)
        elif self.photo_rect is not None:
            raise StoryPlanError(f'{self.shot_id}: photo_rect is only allowed on editorial photo shots')
        for name in ('start_frame', 'end_frame'):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise StoryPlanError(f'{self.shot_id}: {name} must be a nonnegative integer')
        if self.end_frame <= self.start_frame:
            raise StoryPlanError(f'{self.shot_id}: zero-frame shot')
        if self.kind != 'video' and (self.source_interval is not None or self.approved_source_interval is not None):
            raise StoryPlanError(f'{self.shot_id}: source intervals require a video shot')
        if self.kind == 'video':
            if (not isinstance(self.media_path, str) or not self.media_path
                    or not isinstance(self.media_sha256, str) or not _HEX64.fullmatch(self.media_sha256)
                    or not self.asset_id or any(v is not None for v in (self.color, self.orientation, self.alias))
                    or self.motion != 'static' or self.framing != 'full_bleed'):
                raise StoryPlanError(f'{self.shot_id}: video requires a bound source and native motion')
            identifier(self.asset_id, f'{self.shot_id}: asset_id')
            _safe_relative(self.media_path, self.shot_id)
            for interval in (self.source_interval, self.approved_source_interval):
                if (not isinstance(interval, tuple) or len(interval) != 2
                        or any(not isinstance(t, Fraction) for t in interval)
                        or not 0 <= interval[0] < interval[1]):
                    raise StoryPlanError(f'{self.shot_id}: invalid rational video interval')
            start, end = self.source_interval
            lo, hi = self.approved_source_interval
            if not lo <= start < end <= hi or end - start != Fraction(self.frames, FPS):
                raise StoryPlanError(f'{self.shot_id}: video trim exceeds approval or changes native speed')
            return
        if self.kind == 'photo':
            if not (isinstance(self.alias, str) and _ALIAS.fullmatch(self.alias)):
                raise StoryPlanError(f'{self.shot_id}: photo alias required')
            if not isinstance(self.media_path, str) or not self.media_path:
                raise StoryPlanError(f'{self.shot_id}: media path required')
            _safe_relative(self.media_path, self.shot_id)
            if not (isinstance(self.media_sha256, str) and _HEX64.fullmatch(self.media_sha256)):
                raise StoryPlanError(f'{self.shot_id}: media hash required')
            if type(self.orientation) is not int or not 1 <= self.orientation <= 8:
                raise StoryPlanError(f'{self.shot_id}: orientation must be 1..8')
            if self.color is not None:
                raise StoryPlanError(f'{self.shot_id}: photo shots carry no color')
            if self.asset_id is not None:
                identifier(self.asset_id, f'{self.shot_id}: asset_id')
        elif self.kind == 'neutral':
            if any(v is not None for v in (self.alias, self.media_path, self.media_sha256, self.orientation,
                                           self.asset_id)):
                raise StoryPlanError(f'{self.shot_id}: neutral cards carry no media')
            if not (isinstance(self.color, str) and _COLOR.fullmatch(self.color)):
                raise StoryPlanError(f'{self.shot_id}: neutral card color must be #RRGGBB')
            if self.motion != 'static':
                raise StoryPlanError(f'{self.shot_id}: neutral cards are always static')
            if self.framing != 'full_bleed':
                raise StoryPlanError(f'{self.shot_id}: neutral cards are always full_bleed')
        else:
            raise StoryPlanError(f'{self.shot_id}: kind must be photo, video or neutral')

    @property
    def frames(self):
        return self.end_frame - self.start_frame


@dataclass(frozen=True)
class RenderInstructions:
    """Immutable, self-validating picture-track instructions for one approved plan version."""
    composition_id: str
    plan_version: int
    approval_scope: str
    plan_sha256: str
    sources_sha256: str
    alignment_sha256: str
    total_frames: int
    shots: tuple
    fps: int = FPS
    width: int = WIDTH
    height: int = HEIGHT

    def __post_init__(self):
        if self.approval_scope not in RENDER_SCOPES:
            raise StoryPlanError('3B-3A renders technical_test scope only')
        for name in ('plan_sha256', 'sources_sha256', 'alignment_sha256'):
            if not (isinstance(getattr(self, name), str) and _HEX64.fullmatch(getattr(self, name))):
                raise StoryPlanError(f'render instructions: {name} must be a SHA-256 digest')
        if (self.fps, self.width, self.height) != (FPS, WIDTH, HEIGHT):
            raise StoryPlanError('render instructions: only 720x1280 at 30 fps is supported')
        if type(self.plan_version) is not int or self.plan_version < 1:
            raise StoryPlanError('render instructions: plan_version must be >= 1')
        if not isinstance(self.shots, tuple) or not self.shots or any(not isinstance(s, RenderShot) for s in self.shots):
            raise StoryPlanError('render instructions: shots must be a nonempty tuple of RenderShot')
        if len({s.shot_id for s in self.shots}) != len(self.shots):
            raise StoryPlanError('render instructions: duplicate shot_id')
        if self.shots[0].start_frame != 0 or self.shots[-1].end_frame != self.total_frames:
            raise StoryPlanError('render instructions: shots must cover 0..total_frames')
        if any(a.end_frame != b.start_frame for a, b in zip(self.shots, self.shots[1:])):
            raise StoryPlanError('render instructions: shots must be contiguous without gaps or overlaps')


def _safe_relative(relative, label):
    windows = PureWindowsPath(relative)
    # Same rules as storyplan_adapter: no drives, roots, UNC, streams or traversal.
    if windows.drive or windows.root or '..' in windows.parts or ':' in relative:
        raise StoryPlanError(f'{label}: unsafe relative media path')
    return windows


def resolve_photo(media_dir, relative, label):
    """(resolved path, bytes) for a manifest photo; refuses escapes, symlink tricks and other types."""
    path = _resolve_render_media(media_dir, relative, label, PHOTO_SUFFIXES, MAX_PHOTO_BYTES, 'photo')
    return path, path.read_bytes()


def resolve_video(media_dir, relative, label):
    return _resolve_render_media(media_dir, relative, label, ('.mp4', '.mov'), 200 * 1024 * 1024, 'video')


def _resolve_render_media(media_dir, relative, label, suffixes, size_limit, kind):
    root = Path(media_dir).resolve(strict=True)
    windows = _safe_relative(relative, label)
    path = root.joinpath(*windows.parts).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise StoryPlanError(f'{label}: media escapes the media directory or is not a file')
    if path.suffix.lower() not in suffixes:
        formats = 'JPEG and PNG photos' if kind == 'photo' else 'MP4 and MOV videos'
        raise StoryPlanError(f'{label}: composition rendering supports {formats} only')
    if path.stat().st_size > size_limit:
        raise StoryPlanError(f'{label}: {kind} is unexpectedly large')
    return path


def _gate(plan, context, alignment, scope):
    """Every check that must pass before any media is resolved, read or decoded."""
    if not isinstance(plan, CompositionPlan) or not isinstance(context, CompositionContext) \
            or not isinstance(alignment, AlignmentResult):
        raise StoryPlanError('Rendering requires a CompositionPlan, CompositionContext and AlignmentResult')
    if scope not in RENDER_SCOPES:
        raise StoryPlanError('Composition rendering supports technical_test scope only; final scope is not supported')
    if context.timing_method != 'reviewed_alignment_v1':
        raise StoryPlanError('Rendering requires human-reviewed alignment timing (reviewed_alignment_v1)')
    if plan.sources != context.binding():
        raise StoryPlanError('Composition is stale: its source binding does not match the supplied context')
    check_plan_export(plan, context, alignment, scope)


def photo_aliases(context):
    """{asset_id: alias} for every manifest photo. StoryPlan scene photos keep P<scene position + 1>;
    other manifest photos get X<n>, numbered in manifest order among non-scene photos. Deterministic,
    independent of which shots use a photo, and collision-free (separate prefixes, unique numbering).
    An X alias is a display label only: it implies no StoryPlan scene association."""
    position = {s.asset_id: s.position + 1 for s in context.storyplan.scenes}
    aliases, extra = {}, 0
    for asset in context.manifest.assets:
        if asset.asset_id in position:
            aliases[asset.asset_id] = f'P{position[asset.asset_id]}'
        else:
            extra += 1
            aliases[asset.asset_id] = f'X{extra}'
    if len(set(aliases.values())) != len(aliases):
        raise StoryPlanError('Photo aliases collide; check StoryPlan scene positions')
    return aliases


def _map_shots(plan, context, media_dir, scope):
    """Map approved shots to RenderInstructions. Only called after _gate()."""
    aliases = photo_aliases(context)
    assets = {a.asset_id: a for a in context.manifest.assets}
    shots = []
    for index, shot in enumerate(plan.shots):
        start, end = plan.shot_frames(index)
        if shot.asset_id is None:
            shots.append(RenderShot(shot.shot_id, 'neutral', start, end, color=plan.neutral_card_color))
            continue
        if shot.asset_id not in assets:
            raise StoryPlanError(f'{shot.shot_id}: photo is not a manifest asset')
        path, data = resolve_photo(media_dir, assets[shot.asset_id].relative_path, shot.shot_id)
        root = Path(media_dir).resolve(strict=True)
        orientation = photo_orientation(path.name, data)
        rect = _editorial_rect(shot.shot_id, path.name, data, orientation) if shot.framing == 'editorial' else None
        shots.append(RenderShot(shot.shot_id, 'photo', start, end, alias=aliases[shot.asset_id],
                                media_path=path.relative_to(root).as_posix(),
                                media_sha256=hashlib.sha256(data).hexdigest(),
                                orientation=orientation, motion=shot.motion,
                                asset_id=shot.asset_id, framing=shot.framing, photo_rect=rect))
    return RenderInstructions(plan.composition_id, plan.version, scope, canonical_hash(plan.to_dict()),
                              canonical_hash(plan.to_dict()['sources']), plan.sources.alignment_sha256,
                              plan.total_frames, tuple(shots))



def _editorial_rect(shot_id, name, data, orientation):
    """Photo_Rect of an editorial photo from its header; refuses unsupported files, naming the shot only."""
    try:
        width, height, strict_orientation = editorial_photo_header(name, data)
        if strict_orientation != orientation:
            raise StoryPlanError('EXIF orientation is ambiguous')
        return editorial_photo_rect(*upright_dimensions(orientation, width, height))
    except StoryPlanError as error:
        raise StoryPlanError(f'{shot_id}: editorial framing refused: {error}') from None


def build_render_instructions(plan, context, alignment, media_dir, *, scope='technical_test'):
    """Gate first, then map approved shots to RenderInstructions. Reads media; writes nothing."""
    _gate(plan, context, alignment, scope)                 # fail closed BEFORE any media access
    return _map_shots(plan, context, media_dir, scope)


def instructions_summary(instructions):
    """Metadata only: shot IDs, kinds, aliases, frames and orientation. No paths, IDs or text."""
    return {'composition_id': instructions.composition_id, 'plan_version': instructions.plan_version,
            'approval_scope': instructions.approval_scope, 'total_frames': instructions.total_frames,
            'duration_seconds': round(instructions.total_frames / instructions.fps, 3),
            'shots': [{'shot_id': s.shot_id, 'kind': s.kind, 'alias': s.alias, 'start_frame': s.start_frame,
                       'end_frame': s.end_frame, 'frames': s.frames, 'orientation': s.orientation,
                       'framing': s.framing}
                      for s in instructions.shots]}


# --------------------------------------------------------------------------- captions and audio (3B-3B)

_ASS_UNSAFE = frozenset('{}\\')


def _unsafe(text):
    """True for characters that ASS would interpret (override blocks, escapes) or that cannot be shown."""
    return any(ch in _ASS_UNSAFE or unicodedata.category(ch) in ('Cc', 'Cf', 'Co', 'Cs', 'Zl', 'Zp')
               for ch in text)


def wrap_caption(text, limit=CUE_LINE_CHARS):
    """Caption layout rule (composition.wrap_cue_text): one line if it fits, otherwise the balanced
    two-line word-boundary split; None when nothing fits. Shared with refit_caption_cues so the
    plan edit and the renderer can never disagree about what fits."""
    return wrap_cue_text(text, limit)


def _two_line_width(text):
    words = text.split()
    if len(words) < 2:
        return len(' '.join(words))
    return min(max(len(' '.join(words[:i])), len(' '.join(words[i:]))) for i in range(1, len(words)))


@dataclass(frozen=True)
class CaptionEvent:
    """One timed caption over frames [start_frame, end_frame), taken from CompositionPlan.cue_frames
    and never re-estimated. lines hold approved narration text IN MEMORY ONLY; repr hides them."""
    cue_id: str
    start_frame: int
    end_frame: int
    lines: tuple = field(repr=False)
    wide_single_line: bool = False
    font_size: int | None = None

    def __post_init__(self):
        if not isinstance(self.cue_id, str) or not self.cue_id:
            raise StoryPlanError('caption: cue_id required')
        for name in ('start_frame', 'end_frame'):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise StoryPlanError(f'{self.cue_id}: {name} must be a nonnegative integer')
        if self.end_frame <= self.start_frame:
            raise StoryPlanError(f'{self.cue_id}: zero-frame caption')
        if not isinstance(self.lines, tuple) or not 1 <= len(self.lines) <= CUE_MAX_LINES:
            raise StoryPlanError(f'{self.cue_id}: caption needs 1 to {CUE_MAX_LINES} lines')
        if type(self.wide_single_line) is not bool or (self.wide_single_line and len(self.lines) != 1):
            raise StoryPlanError('Measured wide captions must stay on one line')
        if self.font_size is not None and (type(self.font_size) is not int or self.font_size not in (40, 36, 32)
                                           or self.wide_single_line):
            raise StoryPlanError('Caption font size is outside the Creator adaptive range')
        limit = 50 if self.wide_single_line else 32 if self.font_size is not None else CUE_LINE_CHARS
        for line in self.lines:
            if not isinstance(line, str) or not line or line != line.strip() or len(line) > limit:
                raise StoryPlanError(f'{self.cue_id}: caption lines must be trimmed and at most {limit} characters')
            if _unsafe(line):
                raise StoryPlanError(f'{self.cue_id}: caption contains unsupported characters')

    @property
    def frames(self):
        return self.end_frame - self.start_frame


def build_captions(plan, context):
    """Timed captions from the plan's own cues: frames from plan.cue_frames(context, cue) exactly, text
    from the approved narration resolved in memory. Fails closed, naming cue IDs only (never text)."""
    claims = {c.claim_id: c for _, c in context.claims()}
    events, unsafe, unwrappable = [], [], []
    for cue in plan.cues:
        start, end = plan.cue_frames(context, cue)
        raw = claims[cue.claim_id].text[cue.char_start:cue.char_end]
        if _unsafe(raw.replace('\n', ' ').replace('\t', ' ').replace('\r', ' ')):
            unsafe.append(cue.cue_id)
            continue
        lines = wrap_caption(raw)
        if lines is None:
            unwrappable.append(f'{cue.cue_id} (needs {_two_line_width(raw)})')
            continue
        events.append(CaptionEvent(cue.cue_id, start, end, lines))
    if unsafe:
        raise StoryPlanError(f'CAPTION_UNSAFE_CHARACTERS: {len(unsafe)} cue(s): {", ".join(unsafe)}')
    if unwrappable:
        raise StoryPlanError(f'CAPTION_WRAP: {len(unwrappable)} cue(s) cannot fit {CUE_MAX_LINES} lines of '
                             f'{CUE_LINE_CHARS} characters at word boundaries: {", ".join(unwrappable)}; '
                             'publish a refitted plan version (compose_plan refit-captions) and approve it')
    _check_caption_track(tuple(events), plan.total_frames)
    return tuple(events)


def _check_caption_track(captions, total_frames):
    if any(not isinstance(c, CaptionEvent) for c in captions):
        raise StoryPlanError('captions must be CaptionEvent values')
    if len({c.cue_id for c in captions}) != len(captions):
        raise StoryPlanError('captions: duplicate cue_id')
    if any(c.end_frame > total_frames for c in captions):
        raise StoryPlanError('captions: a cue ends after the last video frame')
    if any(a.end_frame > b.start_frame for a, b in zip(captions, captions[1:])):
        raise StoryPlanError('captions: cues must be ordered and must not overlap')


@dataclass(frozen=True)
class CompositionRender:
    """Everything needed to render one approved plan: picture instructions, timed captions and the
    approved narration's identity. The narration WAV is the master audio track; it is padded with
    exactly pad_samples of silence so audio and video both last total_frames / 30 seconds."""
    picture: RenderInstructions
    audio_sha256: str
    audio_samples: int
    captions: tuple
    sample_rate: int = SAMPLE_RATE

    def __post_init__(self):
        if not isinstance(self.picture, RenderInstructions):
            raise StoryPlanError('CompositionRender requires RenderInstructions')
        if not (isinstance(self.audio_sha256, str) and _HEX64.fullmatch(self.audio_sha256)):
            raise StoryPlanError('CompositionRender: audio_sha256 must be a SHA-256 digest')
        if self.sample_rate != SAMPLE_RATE:
            raise StoryPlanError('CompositionRender: narration must be 48 kHz')
        if type(self.audio_samples) is not int or self.audio_samples < 1 \
                or total_frames_for(self.audio_samples) != self.picture.total_frames:
            raise StoryPlanError('CompositionRender: audio length does not match the plan\'s frame count')
        if not isinstance(self.captions, tuple):
            raise StoryPlanError('CompositionRender: captions must be a tuple')
        _check_caption_track(self.captions, self.picture.total_frames)

    @property
    def padded_samples(self):
        return self.picture.total_frames * SAMPLES_PER_FRAME

    @property
    def pad_samples(self):
        return self.padded_samples - self.audio_samples


def build_composition_render(plan, context, alignment, media_dir, *, scope='technical_test'):
    """Gate first; then captions (in memory, no media); then photos. Reads media; writes nothing."""
    _gate(plan, context, alignment, scope)                     # fail closed BEFORE any media access
    captions = build_captions(plan, context)
    picture = _map_shots(plan, context, media_dir, scope)
    return CompositionRender(picture, plan.sources.audio_sha256, plan.sources.audio_samples, captions)


def render_summary(render):
    """Metadata only: shots, caption counts and audio padding. Never caption text, IDs or paths."""
    captions = render.captions
    return instructions_summary(render.picture) | {
        'captions': {'count': len(captions), 'one_line': sum(len(c.lines) == 1 for c in captions),
                     'two_line': sum(len(c.lines) == 2 for c in captions),
                     'min_frames': min((c.frames for c in captions), default=0),
                     'max_frames': max((c.frames for c in captions), default=0)},
        'audio': {'source_samples': render.audio_samples, 'padded_samples': render.padded_samples,
                  'pad_samples': render.pad_samples, 'pad_ms': round(render.pad_samples * 1000 / render.sample_rate, 3),
                  'sample_rate': render.sample_rate}}
