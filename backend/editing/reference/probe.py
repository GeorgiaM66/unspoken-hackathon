"""Input checks, ffprobe metadata, rotation and frame-rate classification (CP-6A).

Only ``classify_timing``, ``nominal_rate``, ``video_rotation``, ``scrub`` and
``check_timing`` are pure; ``check_input``, ``inspect`` and ``frame_timing`` touch the
file system or run ffprobe. This module never decodes pixels, never writes a file and
never runs the normalization command it reports.
"""

from __future__ import annotations

import dataclasses
import re
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Callable, Sequence

from backend.editing import EditingError, inventory, qa

from .errors import ReferenceAnalysisError
from .params import ParameterSet
from .timebase import CfrTimeline, q

MAX_DURATION_S = Fraction(120)
ISO_BMFF_BOXES = frozenset({b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot"})
CONTAINER_TOKENS = frozenset({"mp4", "mov"})
INPUT_PLACEHOLDER = "<input>"
_PROBE_TIMEOUT_S = 120
_PTS_LINE = re.compile(r"^pts=(-?\d+)$")


@dataclass(frozen=True)
class Tools:
    ffmpeg: str
    ffprobe: str


@dataclass(frozen=True)
class SourceInfo:
    asset_id: str
    width: int  # stored (coded) size; rotation is reported separately
    height: int
    rotation: int
    pixel_format: str
    fps: Fraction
    r_frame_rate: str
    avg_frame_rate: str
    time_base: Fraction
    container: str
    duration_seconds: Fraction
    declared_frames: int | None
    has_audio: bool
    video_start: Fraction
    audio_start: Fraction | None


@dataclass(frozen=True)
class TimingResult:
    rate_class: str  # "cfr" | "vfr" | "indeterminate"
    frame_count: int
    min_delta_s: Fraction | None
    max_delta_s: Fraction | None
    max_delta_deviation_s: Fraction | None
    max_drift_s: Fraction | None
    delta_allowance_s: Fraction
    drift_allowance_s: Fraction
    nominal_s: Fraction
    rates_agree: bool | None  # evidence only


# ---------------------------------------------------------------- pure helpers


def scrub(text: str, path: Path) -> str:
    """Replace every spelling of the input path, and its file name, with ``<input>``."""
    text = text or ""
    path = Path(path)
    variants = {str(path), path.as_posix()}
    try:
        resolved = path.resolve()
        variants |= {str(resolved), resolved.as_posix()}
    except OSError:
        pass
    for variant in sorted((v for v in variants if v), key=len, reverse=True):
        text = text.replace(variant, INPUT_PLACEHOLDER)
    if path.name:
        text = text.replace(path.name, INPUT_PLACEHOLDER)
    return text


def _parse_rate(value) -> Fraction | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        rate = Fraction(str(value).strip())
    except (ValueError, ZeroDivisionError):
        return None
    return rate if rate > 0 else None


def nominal_rate(r_frame_rate: str | None, avg_frame_rate: str | None) -> Fraction:
    """Reduced ``r_frame_rate``; ``avg_frame_rate`` only when ``r_frame_rate`` is unusable."""
    for value in (r_frame_rate, avg_frame_rate):
        rate = _parse_rate(value)
        if rate is not None:
            return rate
    raise ReferenceAnalysisError(
        "input_unsupported",
        "no usable frame rate",
        {"field": "timebase"},
    )


def rates_agree(r_frame_rate, avg_frame_rate) -> bool | None:
    """Whether the two rates agree within 1 percent; None when either is unusable."""
    r, a = _parse_rate(r_frame_rate), _parse_rate(avg_frame_rate)
    if r is None or a is None:
        return None
    return abs(r - a) <= r / 100


def video_rotation(stream: dict) -> int:
    """Clockwise display rotation in {0, 90, 180, 270}.

    ffprobe reports the display matrix counter-clockwise positive, so the clockwise
    value is ``-rotation``. The legacy ``rotate`` tag is used when no matrix is present.
    """
    raw = None
    clockwise = False
    for side in stream.get("side_data_list") or []:
        if isinstance(side, dict) and "rotation" in side:
            raw, clockwise = side["rotation"], False
            break
    if raw is None:
        raw = (stream.get("tags") or {}).get("rotate")
        clockwise = True
    if raw is None:
        return 0
    try:
        if isinstance(raw, bool):
            raise ValueError
        value = float(raw)
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError
    except (TypeError, ValueError):
        raise ReferenceAnalysisError(
            "input_unsupported", "unreadable rotation", {"field": "source.rotation"}
        ) from None
    snapped = round(value / 90) * 90
    if abs(value - snapped) > 1e-3:
        raise ReferenceAnalysisError(
            "input_unsupported",
            "rotation is not a multiple of 90 degrees",
            {"field": "source.rotation"},
        )
    return int(snapped if clockwise else -snapped) % 360


def classify_timing(
    ticks: Sequence[int] | None,
    time_base: Fraction,
    nominal: Fraction,
    delta_ticks: int,
    drift_ticks: int,
) -> TimingResult:
    """Classify per-frame presentation timestamps against the nominal grid (pure, exact)."""
    tb = Fraction(time_base)
    nominal = Fraction(nominal)
    d = 1 / nominal
    delta_allow = min(delta_ticks * tb, d / 4)
    drift_allow = min(drift_ticks * tb, d / 2)
    items = list(ticks) if ticks is not None else None
    usable = (
        items is not None
        and len(items) >= 2
        and all(isinstance(t, int) and not isinstance(t, bool) for t in items)
    )
    if not usable:
        count = len(items) if items is not None else 0
        return TimingResult(
            "indeterminate", count, None, None, None, None, delta_allow, drift_allow, d, None
        )
    times = [t * tb for t in sorted(items)]
    deltas = [b - a for a, b in zip(times, times[1:])]
    deviation = max(abs(x - d) for x in deltas)
    drift = max(abs(t - (times[0] + i * d)) for i, t in enumerate(times))
    ok = deviation <= delta_allow and drift <= drift_allow
    return TimingResult(
        "cfr" if ok else "vfr",
        len(times),
        min(deltas),
        max(deltas),
        deviation,
        drift,
        delta_allow,
        drift_allow,
        d,
        None,
    )


def _rate_text(nominal: Fraction) -> str:
    return f"{nominal.numerator}/{nominal.denominator}"


def check_timing(result: TimingResult, nominal: Fraction, r_frame_rate=None, avg_frame_rate=None):
    """Raise ``input_vfr`` with the evidence of Requirement 3.9 when ``result`` is ``vfr``."""
    if result.rate_class != "vfr":
        return result
    nominal = Fraction(nominal)
    n = str(nominal.numerator) if nominal.denominator == 1 else _rate_text(nominal)
    raise ReferenceAnalysisError(
        "input_vfr",
        "variable frame rate input",
        {
            "min_delta_seconds": q(result.min_delta_s, 6),
            "max_delta_seconds": q(result.max_delta_s, 6),
            "max_drift_seconds": q(result.max_drift_s, 6),
            "nominal_rate": _rate_text(nominal),
            "r_frame_rate": r_frame_rate,
            "avg_frame_rate": avg_frame_rate,
            "normalization_command": f"ffmpeg -i <in> -vf fps={n} <out>",
        },
    )


# ---------------------------------------------------------------- I/O


def check_input(path: Path) -> None:
    path = Path(path)
    if not path.is_file():
        raise ReferenceAnalysisError("input_missing", "input is not a regular file")
    if path.stat().st_size == 0:
        raise ReferenceAnalysisError("input_empty", "input file is empty")


def sniff_iso_bmff(path: Path) -> bool:
    """True when bytes 4 to 8 of the first 12 bytes name an ISO-BMFF box type."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
    except OSError:
        return False
    return len(head) >= 12 and head[4:8] in ISO_BMFF_BOXES


def tools_from_lookup(lookup: Callable[[str], str | None] | None = None) -> Tools:
    """Resolve ffmpeg and ffprobe through ``lookup`` (default ``qa._tool``)."""
    lookup = lookup or qa._tool
    found = {}
    for name in ("ffmpeg", "ffprobe"):
        try:
            value = lookup(name)
        except (EditingError, OSError):
            value = None
        if not value:
            raise ReferenceAnalysisError("tool_missing", f"{name} was not found", {"tool": name})
        found[name] = str(value)
    return Tools(found["ffmpeg"], found["ffprobe"])


def _fraction(value, default=None):
    try:
        return Fraction(str(value))
    except (ValueError, ZeroDivisionError, TypeError):
        return default


def inspect(
    path: Path,
    params: ParameterSet,
    tools: Tools | None = None,
    tool_lookup: Callable[[str], str | None] | None = None,
) -> SourceInfo:
    """Order: input exists, tools, sniff and probe, video stream, container, rotation,
    nominal rate, early duration check, decode check."""
    path = Path(path)
    check_input(path)
    if tools is None:
        tools = tools_from_lookup(tool_lookup)
    iso = sniff_iso_bmff(path)
    try:
        info = qa.probe(path, timeout=_PROBE_TIMEOUT_S)
    except EditingError as exc:
        code = "input_corrupt" if iso else "input_unsupported"
        raise ReferenceAnalysisError(code, scrub(str(exc), path)[-500:]) from None
    streams = info.get("streams") or []
    videos = [s for s in streams if s.get("codec_type") == "video"]
    if not videos:
        raise ReferenceAnalysisError("input_unsupported", "no video stream")
    video = videos[0]
    fmt = info.get("format") or {}
    container = str(fmt.get("format_name") or "")
    if not CONTAINER_TOKENS & set(container.split(",")):
        raise ReferenceAnalysisError("input_unsupported", "container is neither MP4 nor MOV")
    rotation = video_rotation(video)
    nominal = nominal_rate(video.get("r_frame_rate"), video.get("avg_frame_rate"))
    duration = _fraction(video.get("duration"))
    if duration is None:
        duration = _fraction(fmt.get("duration"), Fraction(0))
    if duration > MAX_DURATION_S:
        raise ReferenceAnalysisError("input_too_long", "input is longer than 120 seconds")
    errors, warnings = inventory.source_decode_check(path, False)
    if errors:
        raise ReferenceAnalysisError(
            "input_corrupt",
            "decode check reported errors",
            {
                "decoder_errors": [scrub(e, path)[-500:] for e in errors],
                "warnings": [scrub(w, path)[-500:] for w in warnings],
            },
        )
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    try:
        declared = int(video["nb_frames"])
    except (KeyError, TypeError, ValueError):
        declared = None
    return SourceInfo(
        asset_id=inventory.asset_id("video", path),
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        rotation=rotation,
        pixel_format=str(video.get("pix_fmt") or ""),
        fps=nominal,
        r_frame_rate=str(video.get("r_frame_rate") or ""),
        avg_frame_rate=str(video.get("avg_frame_rate") or ""),
        time_base=_fraction(video.get("time_base"), Fraction(0)),
        container=container,
        duration_seconds=duration,
        declared_frames=declared,
        has_audio=bool(audio),
        video_start=_fraction(video.get("start_time"), Fraction(0)),
        audio_start=_fraction(audio[0].get("start_time")) if audio else None,
    )


def _read_ticks(path: Path, tools: Tools) -> list | None:
    """Integer pts per decoded frame (``None`` entries for N/A); None when ffprobe fails."""
    cmd = [
        tools.ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "frame=pts", "-of", "default=nw=1", str(path),
    ]
    try:
        done = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=_PROBE_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    ticks: list = []
    for line in done.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _PTS_LINE.match(line)
        ticks.append(int(m.group(1)) if m else None)
    return ticks


def frame_timing(
    path: Path, info: SourceInfo, params: ParameterSet, tools: Tools
) -> tuple[TimingResult, CfrTimeline]:
    """Classify the frame timestamps; raises ``input_vfr`` for variable frame rate and
    ``input_corrupt`` when the video has no decodable frame."""
    ticks = _read_ticks(Path(path), tools)
    if ticks is not None and len(ticks) == 0:
        raise ReferenceAnalysisError("input_corrupt", "no decodable video frame")
    result = classify_timing(
        ticks, info.time_base, info.fps, params.delta_allowance_ticks, params.drift_allowance_ticks
    )
    result = dataclasses.replace(
        result, rates_agree=rates_agree(info.r_frame_rate, info.avg_frame_rate)
    )
    check_timing(result, info.fps, info.r_frame_rate, info.avg_frame_rate)
    frames = len(ticks) if ticks is not None else 0
    return result, CfrTimeline(info.fps.numerator, info.fps.denominator, frames)
