"""ReferenceGrammarV1 builder, validator, serializer and parser (CP-6A, tasks 1.2, 1.3).

Pure functions on plain ``dict`` / ``list`` trees of JSON types.
"""

from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass, field
from fractions import Fraction

from .. import EditingError
from .errors import ERROR_CODES, ReferenceAnalysisError  # noqa: F401  (re-export)
from .params import ParameterSet, fingerprint as _param_fingerprint, overrides_of, to_json
from .timebase import CfrTimeline, frame_seconds, interval_json, q

__all__ = [
    "AnalysisParts",
    "ERROR_CODES",
    "GrammarError",
    "ReferenceAnalysisError",
    "TOP_LEVEL_KEYS",
    "build",
    "review_items",
    "parse",
    "provenance",
    "resolve_path",
    "serialize",
    "validate",
]

TOP_LEVEL_KEYS = (
    "schema",
    "version",
    "source",
    "timebase",
    "timeline",
    "shot_rhythm",
    "audio_rhythm",
    "visual_statistics",
    "typography_candidates",
    "effect_candidates",
    "confidence",
    "review",
    "diagnostics",
    "parameters",
    "limitations",
)

_CLASSES = ("measured", "derived", "heuristic")
# Sections that must carry their own provenance. `review`, `parameters` and
# `limitations` have none in the design's field list.
_PROVENANCE_SECTIONS = (
    "source",
    "timebase",
    "timeline",
    "shot_rhythm",
    "audio_rhythm",
    "visual_statistics",
    "typography_candidates",
    "effect_candidates",
    "confidence",
    "diagnostics",
)
_OBJECT_SECTIONS = _PROVENANCE_SECTIONS + ("review", "parameters")
_SIGNAL_NAMES = ("gray_diff", "hist_diff")
_ALL_SIGNALS = ("gray_diff", "hist_diff", "luma_delta")
_CUT_KINDS = ("hard_cut", "gradual_transition")
_BOUNDARIES = ("hard_cut", "gradual_transition", "video_end")
_SEGMENT_NAMES = ("opening", "middle", "closing")
_MEDIA_EXTENSIONS = (
    ".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm",
    ".mp3", ".wav", ".aac", ".png", ".jpg", ".jpeg",
)
# Same expression as music._ABS_PATH_RE.
_ABS_PATH_RE = re.compile(r"(^|[\s\"'(=])([A-Za-z]:[\\/]|[\\/]{1,2}[^\s\\/])")
_PART_RE = re.compile(r"([^.\[\]]+)((?:\[[0-9]+\])*)")
_INDEX_RE = re.compile(r"\[([0-9]+)\]")


class GrammarError(EditingError):
    """A document violates ReferenceGrammarV1; ``field`` is the dotted path."""

    def __init__(self, field: str, message: str):
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


def provenance(cls: str, method: str, **parameters) -> dict:
    if cls not in _CLASSES:
        raise GrammarError("provenance.class", f"unknown provenance class {cls!r}")
    if not isinstance(method, str) or not method:
        raise GrammarError("provenance.method", "method must be a non-empty string")
    return {"class": cls, "method": method, "parameters": dict(parameters)}


# --------------------------------------------------------------------------
# paths


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _fail(path: str, message: str):
    raise GrammarError(path or "document", message)


def resolve_path(doc, path) -> bool:
    """True when the dotted path (keys, `[n]` zero-based indices) exists in doc.

    The key must be present; a ``null`` value counts as present.
    """
    if not isinstance(path, str) or not path:
        return False
    cur = doc
    for part in path.split("."):
        m = _PART_RE.fullmatch(part)
        if m is None:
            return False
        if not isinstance(cur, dict) or m.group(1) not in cur:
            return False
        cur = cur[m.group(1)]
        for idx in _INDEX_RE.findall(m.group(2)):
            i = int(idx)
            if not isinstance(cur, list) or i >= len(cur):
                return False
            cur = cur[i]
    return True


# --------------------------------------------------------------------------
# small predicates


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v) -> bool:
    return type(v) is int


def _in01(v) -> bool:
    return _is_num(v) and math.isfinite(v) and 0 <= v <= 1


def _bad_string(s: str) -> str | None:
    if _ABS_PATH_RE.search(s):
        return "string contains an absolute path"
    for token in s.split():
        if token.rstrip(".,;:!?)]}\"'").lower().endswith(_MEDIA_EXTENSIONS):
            return "string contains a media file name"
    return None


def _is_frame_key(key: str) -> bool:
    return (key == "frame" or key.endswith("_frame")) and not key.startswith("within_")


def _is_count_key(key: str) -> bool:
    return key == "count" or key.endswith("_count")


# --------------------------------------------------------------------------
# pre-walk: top-level shape, provenance presence


def _need_prov(node, path: str, expected: str | None = None) -> None:
    prov = node.get("provenance") if isinstance(node, dict) else None
    pp = _join(path, "provenance")
    if not isinstance(prov, dict):
        _fail(pp, "provenance is missing")
    cls = prov.get("class")
    if not isinstance(cls, str) or cls not in _CLASSES:
        _fail(pp + ".class", "provenance class must be measured, derived or heuristic")
    if expected is not None and cls != expected:
        _fail(pp + ".class", f"provenance class must be {expected}")


def _prewalk(doc) -> int:
    if not isinstance(doc, dict):
        _fail("document", "document must be an object")
    for key in sorted(doc, key=str):
        if key not in TOP_LEVEL_KEYS:
            _fail(str(key), "unexpected top-level field")
    for key in TOP_LEVEL_KEYS:
        if key not in doc:
            _fail(key, "required field is missing")
    if not isinstance(doc["schema"], str) or doc["schema"] != "ReferenceGrammarV1":
        _fail("schema", "schema must be ReferenceGrammarV1")
    if not _is_int(doc["version"]) or doc["version"] != 1:
        _fail("version", "version must be the integer 1")
    for name in _OBJECT_SECTIONS:
        if not isinstance(doc[name], dict):
            _fail(name, "section must be an object")
    if not isinstance(doc["limitations"], list):
        _fail("limitations", "limitations must be a list")
    fc = doc["source"].get("frame_count")
    if not _is_int(fc) or fc < 1:
        _fail("source.frame_count", "frame_count must be an integer of at least 1")
    for name in _PROVENANCE_SECTIONS:
        _need_prov(doc[name], name)

    tl = doc["timeline"]
    for name in ("shots", "cut_candidates", "flash_candidates", "suppressed_candidates"):
        p = _join("timeline", name)
        if name not in tl:
            _fail(p, "required field is missing")
        if not isinstance(tl[name], list):
            _fail(p, "must be a list")
        if name != "shots":
            for i, item in enumerate(tl[name]):
                ip = f"{p}[{i}]"
                if not isinstance(item, dict):
                    _fail(ip, "candidate must be an object")
                _need_prov(item, ip, "heuristic")
    if "timing_segments" not in tl:
        _fail("timeline.timing_segments", "required field is missing")
    if not isinstance(tl["timing_segments"], dict):
        _fail("timeline.timing_segments", "must be an object")
    _need_prov(tl["timing_segments"], "timeline.timing_segments")

    ar = doc["audio_rhythm"]
    for name in ("tempo", "beats", "accents"):
        _prewalk_heuristic(ar, name, "audio_rhythm", nullable=(name == "tempo"))
    vs = doc["visual_statistics"]
    for name in ("fade_in_candidate", "fade_out_candidate"):
        _prewalk_heuristic(vs, name, "visual_statistics", nullable=True)
    return fc


def _prewalk_heuristic(parent: dict, name: str, ppath: str, nullable: bool) -> None:
    p = _join(ppath, name)
    if name not in parent:
        _fail(p, "required field is missing")
    node = parent[name]
    if node is None and nullable:
        return
    if not isinstance(node, dict):
        _fail(p, "must be an object")
    _need_prov(node, p, "heuristic")


# --------------------------------------------------------------------------
# generic walk: provenance shape, confidence, evidence, numbers, strings


def _check_prov_shape(prov, path: str) -> None:
    pp = _join(path, "provenance")
    if not isinstance(prov, dict):
        _fail(pp, "provenance must be an object")
    cls = prov.get("class")
    if not isinstance(cls, str) or cls not in _CLASSES:
        _fail(pp + ".class", "provenance class must be measured, derived or heuristic")
    method = prov.get("method")
    if not isinstance(method, str) or not method:
        _fail(pp + ".method", "method must be a non-empty string")
    if not isinstance(prov.get("parameters"), dict):
        _fail(pp + ".parameters", "parameters must be an object")


def _find_confidence(node, path: str) -> None:
    if isinstance(node, dict):
        for k in sorted(node, key=str):
            p = _join(path, str(k))
            if k == "confidence":
                _fail(p, "evidence must not contain a confidence field")
            _find_confidence(node[k], p)
    elif isinstance(node, list):
        for i, item in enumerate(node):
            _find_confidence(item, f"{path}[{i}]")


def _check_evidence(value, path: str, cls) -> None:
    if not isinstance(value, dict):
        _fail(path, "evidence must be an object")
    own = value.get("provenance")
    effective = own.get("class") if isinstance(own, dict) else cls
    if effective != "derived":
        _fail(path, "evidence is allowed only on derived values")
    _find_confidence(value, path)


def _key_rules(k: str, v, p: str, cls, fc: int, at_root: bool) -> None:
    if k == "confidence" and not at_root:
        if cls != "heuristic":
            _fail(p, "confidence is allowed only on heuristic values")
        if v is not None and not _in01(v):
            _fail(p, "confidence must be a number from 0 to 1")
    if k == "evidence":
        _check_evidence(v, p, cls)
    if k == "series" and p.startswith("diagnostics."):
        _fail(p, "diagnostics must not contain a series")
    if _is_frame_key(k):
        if not (v is None and k == "kept_frame") and (not _is_int(v) or v < 0 or v > fc):
            _fail(p, "frame index must be an integer from 0 to frame_count")
    elif k == "strength":
        if not _in01(v):
            _fail(p, "strength must be a number from 0 to 1")
    elif _is_count_key(k) and v is not None:
        if not _is_int(v) or v < 0:
            _fail(p, "count must be an integer of at least 0")


def _walk(node, path: str, cls, fc: int, skip_rules: bool = False) -> None:
    if isinstance(node, dict):
        if "provenance" in node:
            _check_prov_shape(node["provenance"], path)
            cls = node["provenance"]["class"]
        at_root = path == ""
        for k in sorted(node, key=str):
            if not isinstance(k, str):
                _fail(path, f"non-string key {k!r}")
            v = node[k]
            p = _join(path, k)
            skip = skip_rules or p == "parameters.decimals"
            if not skip:
                _key_rules(k, v, p, cls, fc, at_root)
            _walk(v, p, cls, fc, skip)
        if "start_frame" in node and "end_frame" in node:
            s, e = node["start_frame"], node["end_frame"]
            if _is_int(s) and _is_int(e) and e <= s:
                _fail(_join(path, "end_frame"), "end_frame must be greater than start_frame")
    elif isinstance(node, list):
        for i, item in enumerate(node):
            _walk(item, f"{path}[{i}]", cls, fc, skip_rules)
    elif isinstance(node, float):
        if not math.isfinite(node):
            _fail(path, "number must be finite")
    elif isinstance(node, str):
        problem = _bad_string(node)
        if problem:
            _fail(path, problem)


# --------------------------------------------------------------------------
# structural checks


def _req(d, key: str, path: str):
    p = _join(path, key)
    if not isinstance(d, dict) or key not in d:
        _fail(p, "required field is missing")
    return d[key], p


def _req_dict(d, key: str, path: str):
    v, p = _req(d, key, path)
    if not isinstance(v, dict):
        _fail(p, "must be an object")
    return v, p


def _req_list(d, key: str, path: str):
    v, p = _req(d, key, path)
    if not isinstance(v, list):
        _fail(p, "must be a list")
    return v, p


def _positive_int(d, key: str, path: str) -> int:
    v, p = _req(d, key, path)
    if not _is_int(v) or v < 1:
        _fail(p, "must be an integer of at least 1")
    return v


def _check_shots(shots: list, fc: int) -> None:
    if not shots:
        _fail("timeline.shots", "at least one shot is required")
    expected = 0
    for i, s in enumerate(shots):
        p = f"timeline.shots[{i}]"
        if not isinstance(s, dict):
            _fail(p, "shot must be an object")
        start, _ = _req(s, "start_frame", p)
        end, _ = _req(s, "end_frame", p)
        if start != expected:
            _fail("timeline.shots", "shots must be contiguous and start at frame 0")
        expected = end
    if expected != fc:
        _fail("timeline.shots", "shots must end at frame_count")
    for i, s in enumerate(shots):
        p = f"timeline.shots[{i}]"
        dur, pd = _req(s, "duration_frames", p)
        if not _is_int(dur) or dur != s["end_frame"] - s["start_frame"]:
            _fail(pd, "duration_frames must equal end_frame - start_frame")
        cb, pc = _req(s, "closing_boundary", p)
        if not isinstance(cb, str) or cb not in _BOUNDARIES:
            _fail(pc, "closing_boundary must be hard_cut, gradual_transition or video_end")


def _check_segments(ts: dict, fc: int) -> None:
    path = "timeline.timing_segments"
    reason, _ = _req(ts, "reason", path)
    segs, ps = _req_list(ts, "segments", path)
    if not segs:
        if reason != "too_short":
            _fail(ps, "segments may be empty only for reason too_short")
        return
    expected = 0
    last_name = -1
    for i, seg in enumerate(segs):
        p = f"{ps}[{i}]"
        if not isinstance(seg, dict):
            _fail(p, "segment must be an object")
        name, pn = _req(seg, "name", p)
        if not isinstance(name, str) or name not in _SEGMENT_NAMES:
            _fail(pn, "segment name must be opening, middle or closing")
        idx = _SEGMENT_NAMES.index(name)
        if idx <= last_name:
            _fail(pn, "segment names must be unique and in order")
        last_name = idx
        start, _ = _req(seg, "start_frame", p)
        end, _ = _req(seg, "end_frame", p)
        if start != expected:
            _fail(ps, "segments must be contiguous and start at frame 0")
        expected = end
    if expected != fc:
        _fail(ps, "segments must end at frame_count")


def _check_signal_entry(entry, path: str, name: str) -> None:
    if not isinstance(entry, dict):
        _fail(path, "signal entry must be an object")
    value, pv = _req(entry, "value", path)
    if not _is_num(value) or not math.isfinite(value) or value < 0:
        _fail(pv, "value must be a finite number of at least 0")
    if name == "hist_diff" and value > 1:
        _fail(pv, "hist_diff value must be at most 1")
    rel, pr = _req(entry, "relative", path)
    if rel is not None and (not _is_num(rel) or not math.isfinite(rel)):
        _fail(pr, "relative must be a finite number or null")
    strength, ps = _req(entry, "strength", path)
    if not _in01(strength):
        _fail(ps, "strength must be a number from 0 to 1")
    passed, pp = _req(entry, "passed", path)
    if not isinstance(passed, bool):
        _fail(pp, "passed must be a boolean")
    if name in _SIGNAL_NAMES and passed != (strength >= 0.5):
        _fail(pp, "passed must equal strength >= 0.5")


def _check_candidate(item: dict, path: str, section: str, colour_available: bool) -> None:
    signals, psig = _req(item, "signals", path)
    if not isinstance(signals, dict):
        _fail(psig, "signals must be an object")
    strength, ps = _req(item, "strength", path)
    if not _in01(strength):
        _fail(ps, "strength must be a number from 0 to 1")
    for name in _ALL_SIGNALS:
        entry, pe = _req(signals, name, psig)
        if entry is None:
            if name != "hist_diff":
                _fail(pe, "signal entry must not be null")
        else:
            _check_signal_entry(entry, pe, name)

    if section == "suppressed":
        if "confidence" in item:
            _fail(_join(path, "confidence"), "suppressed candidates carry no confidence")
        kind, pk = _req(item, "kind", path)
        if not isinstance(kind, str) or kind not in _CUT_KINDS:
            _fail(pk, "kind must be hard_cut or gradual_transition")
        reason, pr = _req(item, "reason", path)
        if not isinstance(reason, str) or not reason:
            _fail(pr, "reason must be a non-empty string")
        _req(item, "kept_frame", path)
        interval, pi = _req(item, "interval", path)
        if interval is not None and not isinstance(interval, dict):
            _fail(pi, "interval must be an object or null")
        return

    conf, pc = _req(item, "confidence", path)
    if not _in01(conf):
        _fail(pc, "confidence must be a number from 0 to 1")
    avail, pa = _req_list(item, "signals_available", path)
    if any(not isinstance(a, str) or a not in _SIGNAL_NAMES for a in avail) or len(
        set(avail)
    ) != len(avail):
        _fail(pa, "signals_available must list gray_diff and hist_diff at most once")
    cov, pcov = _req(item, "coverage", path)
    if not _is_num(cov) or cov != len(avail) / 2:
        _fail(pcov, "coverage must equal len(signals_available) / 2")
    for name in avail:
        if signals[name] is None:
            _fail(_join(psig, name), "signal listed in signals_available must not be null")
    if ("hist_diff" in avail) != colour_available:
        _fail(pa, "signals_available disagrees with visual_statistics.colour.available")

    if section == "cut":
        kind, pk = _req(item, "kind", path)
        if not isinstance(kind, str) or kind not in _CUT_KINDS:
            _fail(pk, "kind must be hard_cut or gradual_transition")
        length, pl = _req(item, "length_frames", path)
        interval, pi = _req(item, "interval", path)
        if kind == "hard_cut":
            if length is not None:
                _fail(pl, "a hard cut has no length_frames")
            if interval is not None:
                _fail(pi, "a hard cut has no interval")
        else:
            if not _is_int(length) or not 2 <= length <= 30:
                _fail(pl, "length_frames must be an integer from 2 to 30")
            if not isinstance(interval, dict):
                _fail(pi, "a gradual transition needs an interval")
    else:
        _req_dict(item, "interval", path)


def _check_evidence_coverage(evidence: dict, colour_available: bool) -> None:
    path = "timeline.evidence"
    if "signals_available" in evidence:
        avail, pa = _req_list(evidence, "signals_available", path)
        if any(not isinstance(a, str) or a not in _SIGNAL_NAMES for a in avail):
            _fail(pa, "signals_available must list gray_diff and hist_diff")
        if "coverage" in evidence:
            cov = evidence["coverage"]
            if not _is_num(cov) or cov != len(avail) / 2:
                _fail(_join(path, "coverage"), "coverage must equal len(signals_available) / 2")
        if ("hist_diff" in avail) != colour_available:
            _fail(pa, "signals_available disagrees with visual_statistics.colour.available")


def _check_candidate_section(sec: dict, name: str) -> None:
    status, ps = _req(sec, "status", name)
    entries, pe = _req(sec, "entries", name)
    reason, pr = _req(sec, "reason", name)
    if not isinstance(status, str) or not status:
        _fail(ps, "status must be a non-empty string")
    if not isinstance(entries, list):
        _fail(pe, "entries must be a list")
    if not isinstance(reason, str) or not 1 <= len(reason) <= 200:
        _fail(pr, "reason must be a string of 1 to 200 characters")
    if status == "unsupported_in_v1":
        if entries:
            _fail(pe, "entries must be empty while status is unsupported_in_v1")
        return
    for i, entry in enumerate(entries):
        p = f"{pe}[{i}]"
        if not isinstance(entry, dict):
            _fail(p, "entry must be an object")
        _req_dict(entry, "interval", p)
        conf, pc = _req(entry, "confidence", p)
        if not _in01(conf):
            _fail(pc, "confidence must be a number from 0 to 1")
        _need_prov(entry, p, "heuristic")


def _check_audio(ar: dict, fc: int) -> None:
    present, pp = _req(ar, "present", "audio_rhythm")
    if not isinstance(present, bool):
        _fail(pp, "present must be a boolean")
    for name in ("beats", "accents"):
        node, pn = _req_dict(ar, name, "audio_rhythm")
        frames, pf = _req_list(node, "frames", pn)
        prev = -1
        for i, f in enumerate(frames):
            if not _is_int(f) or not 0 <= f < fc or f <= prev:
                _fail(f"{pf}[{i}]", "frames must be ascending unique integers in [0, frame_count)")
            prev = f
        if not present and frames:
            _fail(pf, "a video without audio has no beat or accent frames")


def _check_diagnostics(dg: dict, doc: dict) -> None:
    near, pn = _req_list(dg, "near_misses", "diagnostics")
    if len(near) > 10:
        _fail(pn, "at most 10 near misses are allowed")
    prev = None
    for i, nm in enumerate(near):
        p = f"{pn}[{i}]"
        if not isinstance(nm, dict):
            _fail(p, "near miss must be an object")
        strength, _ = _req(nm, "strength", p)
        frame, _ = _req(nm, "frame", p)
        key = (-strength, frame)
        if prev is not None and key < prev:
            _fail(pn, "near misses must be sorted by descending strength, then ascending frame")
        prev = key
    fp, pfp = _req(dg, "parameter_fingerprint", "diagnostics")
    pfp_doc, _ = _req(doc["parameters"], "fingerprint", "parameters")
    if not isinstance(fp, str) or fp != pfp_doc:
        _fail(pfp, "parameter_fingerprint must equal parameters.fingerprint")


def _check_review(doc: dict) -> None:
    rv = doc["review"]
    required, pr = _req(rv, "required", "review")
    items, pi = _req_list(rv, "items", "review")
    if not isinstance(required, bool):
        _fail(pr, "required must be a boolean")
    for i, item in enumerate(items):
        p = f"{pi}[{i}]"
        if not isinstance(item, dict):
            _fail(p, "review item must be an object")
        field, pf = _req(item, "field", p)
        if not isinstance(field, str) or not resolve_path(doc, field):
            _fail(pf, "field must resolve to an existing path in the document")
        reason, prs = _req(item, "reason", p)
        if not isinstance(reason, str) or not reason:
            _fail(prs, "reason must be a non-empty string")
    if required != bool(items):
        _fail(pr, "required must be true exactly when items is non-empty")


def _structure(doc: dict, fc: int) -> None:
    src = doc["source"]
    _positive_int(src, "width", "source")
    _positive_int(src, "height", "source")
    rot, pr = _req(src, "rotation", "source")
    if not _is_int(rot) or rot not in (0, 90, 180, 270):
        _fail(pr, "rotation must be 0, 90, 180 or 270")
    tb = doc["timebase"]
    _positive_int(tb, "fps_num", "timebase")
    _positive_int(tb, "fps_den", "timebase")
    cls, pcl = _req(tb, "frame_rate_class", "timebase")
    if not isinstance(cls, str) or cls not in ("cfr", "indeterminate"):
        _fail(pcl, "frame_rate_class must be cfr or indeterminate")

    colour, pc = _req_dict(doc["visual_statistics"], "colour", "visual_statistics")
    available, pav = _req(colour, "available", pc)
    if not isinstance(available, bool):
        _fail(pav, "available must be a boolean")

    tl = doc["timeline"]
    _check_shots(tl["shots"], fc)
    _check_segments(tl["timing_segments"], fc)
    evidence, _ = _req_dict(tl, "evidence", "timeline")
    for section, name in (
        ("cut", "cut_candidates"),
        ("flash", "flash_candidates"),
        ("suppressed", "suppressed_candidates"),
    ):
        for i, item in enumerate(tl[name]):
            _check_candidate(item, f"timeline.{name}[{i}]", section, available)
    _check_evidence_coverage(evidence, available)

    _check_audio(doc["audio_rhythm"], fc)
    _check_candidate_section(doc["typography_candidates"], "typography_candidates")
    _check_candidate_section(doc["effect_candidates"], "effect_candidates")
    fp, pfp = _req(doc["parameters"], "fingerprint", "parameters")
    if not isinstance(fp, str) or not fp:
        _fail(pfp, "fingerprint must be a non-empty string")
    _check_diagnostics(doc["diagnostics"], doc)
    _check_review(doc)
    for i, text in enumerate(doc["limitations"]):
        if not isinstance(text, str) or not text:
            _fail(f"limitations[{i}]", "limitation must be a non-empty string")


def validate(doc: dict) -> None:
    """Raise GrammarError naming the dotted field path of the first violation.

    Reads the document only; it never mutates it.
    """
    fc = _prewalk(doc)
    _walk(doc, "", None, fc)
    _structure(doc, fc)


# --------------------------------------------------------------------------
# serializer and parser

_DECIMALS = {
    # 3 decimals: luma, signal differences, baselines, signal values
    "luma": 3, "gray_diff": 3, "hist_diff": 3, "luma_delta": 3, "luma_total": 3,
    "hist_total": 3, "local_baseline": 3, "median": 3, "mad": 3, "mad_floor": 3, "p50": 3, "p90": 3,
    "p99": 3, "max": 3, "min": 3, "mean": 3, "stddev": 3, "mean_luma": 3, "delta": 3,
    # 4 decimals: strengths, ratios, pace statistics, fractions
    "strength": 4, "relative": 4, "coverage": 4, "cuts_per_second": 4,
    "mean_frames": 4, "median_frames": 4, "min_frames": 4, "max_frames": 4,
    "stddev_frames": 4, "median_abs_offset_frames": 4, "within_1_frame": 4,
    "within_3_frames": 4, "pulse_variation": 4,
    # dB and BPM
    "mean_volume_db": 1, "threshold_db": 1, "bpm": 2,
}


def _decimals(parent, key: str):
    if key.endswith("_seconds"):
        return 6
    if key == "confidence" or key.endswith("_confidence"):
        return 3
    if key == "value":
        return 4 if parent == "aspect_ratio" else 3
    return _DECIMALS.get(key)


def _round_tree(node, parent, key, path: str):
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            # provenance records and the top-level parameters echo are not rounded
            if k == "provenance" or (path == "" and k == "parameters"):
                out[k] = copy.deepcopy(v)
            else:
                out[k] = _round_tree(v, key, k, _join(path, str(k)))
        return out
    if isinstance(node, list):
        return [_round_tree(x, parent, key, f"{path}[{i}]") for i, x in enumerate(node)]
    if isinstance(node, float):
        if not math.isfinite(node):
            _fail(path, "number must be finite")
        n = _decimals(parent, key) if isinstance(key, str) else None
        return q(node, n) if n is not None else node
    return node


def serialize(doc: dict) -> str:
    """Canonical text: sorted keys, 2 spaces, rounded by key name, one final newline."""
    rounded = _round_tree(doc, None, None, "")
    try:
        text = json.dumps(
            rounded, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False
        )
    except ValueError as exc:
        raise GrammarError("document", f"document is not serializable: {exc}") from exc
    return text + "\n"


def parse(text: str) -> dict:
    """json.loads that rejects NaN, Infinity and numbers that overflow to infinity."""
    if not isinstance(text, str):
        raise GrammarError("document", "text must be a string")

    def reject_constant(name):
        raise GrammarError("document", f"{name} is not allowed")

    def parse_float(s):
        value = float(s)
        if not math.isfinite(value):
            raise GrammarError("document", f"number {s} is not finite")
        return value

    try:
        return json.loads(text, parse_constant=reject_constant, parse_float=parse_float)
    except GrammarError:
        raise
    except ValueError as exc:
        raise GrammarError("document", f"invalid JSON: {exc}") from exc


# --------------------------------------------------------------------------
# builder and review items (task 1.3)

ANALYZER_VERSION = "reference-analysis/1.1.0"  # 1.1.0: CP-6A.1 local-prominence gate
_HIST_EDGES = [1, 4, 8, 15, 30, 60, 120, 240]
_ALIGNMENT_STATEMENT = (
    "Offsets are correlation evidence between cut frames and estimated beats. "
    "They do not prove that cuts were placed on beats."
)
_LIMITATIONS = (
    "no semantic scene recognition",
    "no font recognition",
    "no object detection",
    "no effect classification",
    "no composition analysis",
    "no typography detection",
    "cuts are candidates and not an edit decision list",
    "beat data is approximate",
    "variable frame rate input is rejected",
    "a grayscale source has no colour histogram signal and its evidence coverage is 0.5",
    "audio problems are reported in audio_rhythm and do not stop the analysis",
)
_FIXED = {
    "downscale_width": 160,
    "histogram_layout": "4x4x4",
    "gray_weights": [77, 150, 29],
    "brightness_sample_step": 5,
    "brightness_change_threshold": 25,
    "fade_black_level": 16,
    "fade_min_frames": 3,
    "fade_max_frames": 30,
    "fade_ramp_tolerance": 2,
    "opening_fraction": 0.2,
    "closing_start_fraction": 0.8,
    "shot_histogram_edges": list(_HIST_EDGES),
    "music_min_non_silent_seconds": 1.0,
    "music_min_beats": 4,
    "pulse_variation_limit": 0.25,
    "unstable_pulse_confidence_cap": 0.3,
    "confidence_partial_weight": 0.7,
    "confidence_full_base": 0.3,
    "confidence_full_weight": 0.7,
    "confidence_near_threshold_cap": 0.5,
    "max_near_misses": 10,
    "contact_sheet_max_frames": 24,
}
_DECIMALS_TABLE = {
    "seconds": 6,
    "luma": 3,
    "gray_diff": 3,
    "hist_diff": 3,
    "luma_delta": 3,
    "baseline": 3,
    "signal_value": 3,
    "confidence": 3,
    "strength": 4,
    "relative": 4,
    "aspect_ratio": 4,
    "pace": 4,
    "ratios_and_fractions": 4,
    "mean_volume_db": 1,
    "bpm": 2,
}


@dataclass(frozen=True)
class AnalysisParts:
    """Already-computed pieces of one analysis, input of ``build``.

    A plain data container; nothing is computed here. Collections of candidates
    may hold the ``cuts.py`` dataclasses (``Candidate``, ``Flash``,
    ``SignalEntry``) or dicts with the same field names; the shots, suppressed
    candidates and timing segments are read by attribute or by key in the same way.

    source            dict: asset_id, duration_seconds, declared_frame_count (int | None),
                      width, height, rotation, pixel_format
    timeline          CfrTimeline (nominal rate and decoded frame count)
    rate_class        "cfr" | "indeterminate"
    timing_evidence   dict of the timebase evidence (no provenance), or None
    shots             sequence of objects with start_frame, end_frame, closing_boundary
    cuts, flashes     kept Cut_Candidates and Flash_Candidates
    suppressed        objects with frame, interval, kind, strength, signals, reason, kept_frame
    segments          sequence of (name, (start, end)) or dicts name/start_frame/end_frame
    segments_reason   None | "single_shot" | "no_distinct_boundaries" | "too_short"
    pace              dict of pace entries (whole, opening, middle, closing)
    histogram         list of {from, to, count} bins, or None to compute from the shots
    visual            dict: samples, overall, changes, fade_in, fade_out, shot_luma
    colour_available  False for a grayscale source
    audio             dict: present, failed, non_silent_seconds, start_offset_seconds,
                      mean_volume_db, silence, tempo, beats, accents, beat_cut_alignment
                      (beats and accents are {frames, confidence, approximate, reason})
    diagnostics       dict from diagnostics.build (baseline, threshold_counts, near_misses, counts)
    params            ParameterSet in use
    ffmpeg_version    version token, for example "9.0.1"
    filter_graph      the FFmpeg filter graph text of the raw pass
    """

    source: dict
    timeline: CfrTimeline
    rate_class: str = "cfr"
    timing_evidence: dict | None = None
    shots: tuple = ()
    cuts: tuple = ()
    flashes: tuple = ()
    suppressed: tuple = ()
    segments: tuple = ()
    segments_reason: str | None = None
    pace: dict = field(default_factory=dict)
    histogram: list | None = None
    visual: dict = field(default_factory=dict)
    colour_available: bool = True
    audio: dict = field(default_factory=lambda: {"present": False})
    diagnostics: dict = field(default_factory=dict)
    params: ParameterSet = field(default_factory=ParameterSet)
    ffmpeg_version: str = "unknown"
    filter_graph: str = "scale=160:{h}:flags=area+accurate_rnd+bitexact,format=rgb24"


def _a(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _pair(value):
    """(start, end) from a tuple or a dict with start_frame/end_frame; None stays None."""
    if value is None:
        return None
    if isinstance(value, dict):
        return value["start_frame"], value["end_frame"]
    return value[0], value[1]


def _entry_json(entry):
    if entry is None:
        return None
    out = {k: _a(entry, k) for k in ("value", "relative", "strength", "passed")}
    if all(v is None for v in out.values()):
        return None
    return out


def _signals_json(signals) -> dict:
    return {name: _entry_json(entry) for name, entry in dict(signals).items()}


def _sorted_cuts(parts: AnalysisParts) -> list:
    return sorted(parts.cuts, key=lambda c: (_a(c, "frame"), str(_a(c, "kind"))))


def _sorted_flashes(parts: AnalysisParts) -> list:
    return sorted(parts.flashes, key=lambda f: _pair(_a(f, "interval")))


def _sorted_suppressed(parts: AnalysisParts) -> list:
    return sorted(
        parts.suppressed,
        key=lambda s: (_a(s, "frame"), str(_a(s, "kind")), str(_a(s, "reason"))),
    )


def _prominence_json(p) -> dict:
    """Local-prominence evidence of a gray-only hard cut (CP-6A.1)."""
    return {
        "applied": bool(_a(p, "applied")),
        "rejected": bool(_a(p, "rejected")),
        "value": _a(p, "value"),
        "local_baseline": _a(p, "local_baseline"),
        "active_count": _a(p, "active_count"),
        "support_count": _a(p, "support_count"),
        "window_frames": _a(p, "window_frames"),
        "ratio_threshold": _a(p, "ratio_threshold"),
    }


def _cut_json(c, tl, params: ParameterSet) -> dict:
    kind = _a(c, "kind")
    iv = _pair(_a(c, "interval"))
    gradual = kind == "gradual_transition"
    if gradual:
        prov = provenance(
            "heuristic", "sustained change window of Normalized_Strength",
            gradual_luma_floor=params.gradual_luma_floor,
            gradual_hist_floor=params.gradual_hist_floor,
            gradual_k=params.gradual_k,
            gradual_sustained_fraction=params.gradual_sustained_fraction,
        )
    else:
        prov = provenance(
            "heuristic", "local maximum of combined Normalized_Strength",
            gray_diff_floor=params.gray_diff_floor, gray_diff_k=params.gray_diff_k,
            hist_diff_floor=params.hist_diff_floor, hist_diff_k=params.hist_diff_k,
            local_maximum_window=params.local_maximum_window,
        )
    frame = _a(c, "frame")
    out = {
        "frame": frame,
        "time_seconds": frame_seconds(tl, frame),
        "kind": kind,
        "strength": _a(c, "strength"),
        "confidence": _a(c, "confidence"),
        "interval": interval_json(tl, *iv) if iv is not None else None,
        "length_frames": (iv[1] - iv[0]) if (gradual and iv is not None) else None,
        "signals_available": list(_a(c, "signals_available")),
        "coverage": _a(c, "coverage"),
        "signals": _signals_json(_a(c, "signals")),
        "provenance": prov,
    }
    if _a(c, "prominence") is not None:
        out["prominence"] = _prominence_json(_a(c, "prominence"))
    return out


def _flash_json(f, tl, params: ParameterSet) -> dict:
    iv = _pair(_a(f, "interval"))
    return {
        "interval": interval_json(tl, *iv),
        "strength": _a(f, "strength"),
        "confidence": _a(f, "confidence"),
        "signals_available": list(_a(f, "signals_available")),
        "coverage": _a(f, "coverage"),
        "signals": _signals_json(_a(f, "signals")),
        "provenance": provenance(
            "heuristic", "luma spike that returns to the earlier level",
            flash_max_frames=params.flash_max_frames, flash_min_rise=params.flash_min_rise,
            flash_return_tolerance=params.flash_return_tolerance,
            flash_hist_return=params.flash_hist_return,
        ),
    }


def _suppressed_json(s, tl, params: ParameterSet) -> dict:
    iv = _pair(_a(s, "interval"))
    out = {
        "frame": _a(s, "frame"),
        "interval": interval_json(tl, *iv) if iv is not None else None,
        "kind": _a(s, "kind"),
        "strength": _a(s, "strength"),
        "signals": _signals_json(_a(s, "signals")),
        "reason": _a(s, "reason"),
        "kept_frame": _a(s, "kept_frame"),
        "provenance": provenance(
            "heuristic", "ordered conflict resolution",
            minimum_shot_frames=params.minimum_shot_frames,
        ),
    }
    if _a(s, "prominence") is not None:
        out["prominence"] = _prominence_json(_a(s, "prominence"))
    return out


def _shots_json(parts: AnalysisParts) -> list:
    tl = parts.timeline
    out = []
    for s in parts.shots:
        start, end = _a(s, "start_frame"), _a(s, "end_frame")
        out.append({
            "start_frame": start,
            "end_frame": end,
            "duration_frames": end - start,
            "duration_seconds": q(tl.time_of(end) - tl.time_of(start), 6),
            "closing_boundary": _a(s, "closing_boundary"),
        })
    return out


def _segments_json(parts: AnalysisParts) -> list:
    out = []
    for seg in parts.segments:
        if isinstance(seg, dict):
            name, (s, e) = seg["name"], (seg["start_frame"], seg["end_frame"])
        else:
            name, (s, e) = seg[0], _pair(seg[1])
        out.append({"name": name, **interval_json(parts.timeline, s, e)})
    return out


def _histogram_json(parts: AnalysisParts) -> dict:
    if parts.histogram is not None:
        bins = copy.deepcopy(list(parts.histogram))
    else:
        durations = [_a(s, "end_frame") - _a(s, "start_frame") for s in parts.shots]
        edges = _HIST_EDGES
        bins = []
        for i, lo in enumerate(edges):
            hi = edges[i + 1] if i + 1 < len(edges) else None
            count = sum(1 for d in durations if d >= lo and (hi is None or d < hi))
            bins.append({"from": lo, "to": hi, "count": count})
    return {"bin_edges": list(_HIST_EDGES), "bins": bins}


def _median_q(values, ndigits: int):
    if not values:
        return None
    s = sorted(Fraction(v) for v in values)
    mid = len(s) // 2
    m = s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2
    return q(m, ndigits)


def _alignment_json(
    audio: dict, present: bool, failed: bool, music: bool, reasons: list, cut_count: int
) -> dict:
    supplied = audio.get("beat_cut_alignment") if music else None
    beats = ((audio.get("beats") or {}).get("frames") or []) if music else []
    tempo = audio.get("tempo") if music else None
    tempo_conf = tempo.get("confidence") if isinstance(tempo, dict) else None
    if supplied is not None:
        node = copy.deepcopy(supplied)
    else:
        if not present:
            reason = "no_audio"
        elif failed:
            reason = "audio_analysis_failed"
        elif "insufficient_audio" in reasons:
            reason = "insufficient_audio"
        elif len(beats) < 4:
            reason = "insufficient_beats"
        elif cut_count == 0:
            reason = "no_cuts"
        else:
            reason = "audio_analysis_failed"
        node = {
            "status": "unavailable", "reason": reason, "offsets": [],
            "median_abs_offset_frames": None, "within_1_frame": None, "within_3_frames": None,
        }
    node.setdefault("statement", _ALIGNMENT_STATEMENT)
    node["evidence"] = {
        "cut_count": cut_count, "beat_count": len(beats), "tempo_confidence": tempo_conf,
    }
    node["provenance"] = provenance("derived", "nearest beat to each accepted cut")
    return node


def _heuristic_frames(node, present: bool, absent_reason: str, method: str) -> dict:
    out = copy.deepcopy(node) if (present and isinstance(node, dict)) else {}
    out.setdefault("frames", [])
    out.setdefault("confidence", None)
    out.setdefault("approximate", True)
    out.setdefault("reason", None)
    if not present:
        out.update(frames=[], confidence=None, reason=absent_reason)
    out["provenance"] = provenance("heuristic", method)
    return out


def _audio_reasons(parts: AnalysisParts) -> list:
    """Audio review reasons, in the order they are decided (all with field audio_rhythm)."""
    audio = parts.audio
    if not audio.get("present", False):
        return ["no_audio"]
    if audio.get("failed", False):
        return ["audio_analysis_failed"]
    non_silent = audio.get("non_silent_seconds")
    if non_silent is not None and non_silent <= 1.0:
        return ["insufficient_audio"]
    beats = (audio.get("beats") or {}).get("frames") or []
    if len(beats) < 4:
        return ["insufficient_beats"]
    reasons = []
    if len(parts.cuts) == 0:
        reasons.append("no_cuts")
    tempo = audio.get("tempo")
    variation = tempo.get("pulse_variation") if isinstance(tempo, dict) else None
    if variation is not None and variation > 0.25:
        reasons.append("unstable_pulse")
    return reasons


def _path_key(field_path: str):
    key = []
    for token in re.findall(r"[^.\[\]]+|\[\d+\]", field_path):
        key.append((1, int(token[1:-1])) if token.startswith("[") else (0, token))
    return tuple(key)


def review_items(parts: AnalysisParts) -> list:
    """The complete trigger list of Requirement 11.5, sorted by (field path, reason)."""
    fc = parts.timeline.frame_count
    margin = parts.params.near_threshold_margin
    items: list[tuple[str, str]] = []
    if parts.rate_class == "indeterminate":
        items.append(("timebase.frame_rate_class", "timebase_indeterminate"))
    declared = parts.source.get("declared_frame_count")
    if declared is not None and declared != fc:
        items.append(("source.frame_count", "frame_count_mismatch"))
    if fc < 15:
        items.append(("source.frame_count", "few_frames"))
    if fc < 2:
        items.append(("timeline.cut_candidates", "insufficient_frames"))
    if not parts.colour_available:
        items.append(("visual_statistics.colour.available", "colour_signal_unavailable"))
    baseline = (parts.diagnostics or {}).get("baseline") or {}
    if fc >= 2 and any(
        isinstance(baseline.get(name), dict) and baseline[name].get("mad_floor_applied")
        for name in ("gray_diff", "hist_diff")
    ):
        items.append(("diagnostics.baseline", "weak_baseline"))
    for i, c in enumerate(_sorted_cuts(parts)):
        strength, conf = _a(c, "strength"), _a(c, "confidence")
        near = 0.5 <= strength <= 0.5 + margin
        if near:
            items.append((f"timeline.cut_candidates[{i}]", "near_threshold"))
        elif conf < 0.5:
            items.append((f"timeline.cut_candidates[{i}]", "low_confidence"))
    for i in range(len(parts.flashes)):
        items.append((f"timeline.flash_candidates[{i}]", "flash_candidate"))
    if len(parts.shots) == 1:
        items.append(("timeline.shots", "single_shot"))
    if fc < 3:
        items.append(("timeline.timing_segments", "too_short"))
    for reason in _audio_reasons(parts):
        items.append(("audio_rhythm", reason))
    unique = sorted(set(items), key=lambda it: (_path_key(it[0]), it[1]))
    return [{"field": f, "reason": r} for f, r in unique]


def _source_json(parts: AnalysisParts) -> dict:
    src = parts.source
    w, h = src["width"], src["height"]
    g = math.gcd(w, h)
    return {
        "provenance": provenance("measured", "ffprobe"),
        "asset_id": src["asset_id"],
        "role": "reference",
        "duration_seconds": src["duration_seconds"],
        "frame_count": parts.timeline.frame_count,
        "declared_frame_count": src.get("declared_frame_count"),
        "width": w,
        "height": h,
        "rotation": src.get("rotation", 0),
        "pixel_format": src["pixel_format"],
        "aspect_ratio": {
            "provenance": provenance("derived", "reduced width to height ratio"),
            "num": w // g,
            "den": h // g,
            "value": q(Fraction(w, h), 4),
        },
    }


def _timebase_json(parts: AnalysisParts) -> dict:
    tl = parts.timeline
    evidence = copy.deepcopy(parts.timing_evidence) if parts.timing_evidence else {
        "frames_checked": tl.frame_count
    }
    evidence["provenance"] = provenance("derived", "frame timestamp classification")
    return {
        "provenance": provenance("measured", "ffprobe"),
        "fps_num": tl.fps_num,
        "fps_den": tl.fps_den,
        "frame_rate_class": parts.rate_class,
        "evidence": evidence,
        "decoded_duration_seconds": q(Fraction(tl.frame_count * tl.fps_den, tl.fps_num), 6),
        "plan_mapping": {
            "provenance": provenance("derived", "30 fps plan mapping"),
            "target_fps": 30,
            "formula": "round_half_up(n * 30 * fps_den / fps_num)",
            "min_frames": 1,
            "max_sum_error_frames": "shot_count",
        },
    }


def _timeline_json(parts: AnalysisParts, colour_signals: list) -> dict:
    tl, params = parts.timeline, parts.params
    cuts = [_cut_json(c, tl, params) for c in _sorted_cuts(parts)]
    confs = [c["confidence"] for c in cuts]
    return {
        "provenance": provenance("derived", "shots from accepted cut candidates"),
        "evidence": {
            "cut_count": len(cuts),
            "min_candidate_confidence": min(confs) if confs else None,
            "signals_available": list(colour_signals),
            "coverage": len(colour_signals) / 2,
        },
        "shots": _shots_json(parts),
        "cut_candidates": cuts,
        "flash_candidates": [_flash_json(f, tl, params) for f in _sorted_flashes(parts)],
        "suppressed_candidates": [
            _suppressed_json(s, tl, params) for s in _sorted_suppressed(parts)
        ],
        "timing_segments": {
            "provenance": provenance("derived", "20 percent and 80 percent split at shot starts"),
            "parameters": {"opening_fraction": 0.2, "closing_start_fraction": 0.8},
            "reason": parts.segments_reason,
            "segments": _segments_json(parts),
        },
    }


def _visual_json(parts: AnalysisParts) -> dict:
    v = parts.visual or {}

    def fade(node):
        if node is None:
            return None
        out = copy.deepcopy(node)
        out["provenance"] = provenance("heuristic", "monotone ramp from black")
        return out

    if parts.colour_available:
        colour = {"available": True, "reason": None, "coverage": 1.0}
    else:
        colour = {"available": False, "reason": "grayscale_pixel_format", "coverage": 0.5}
    return {
        "provenance": provenance("measured", "decoded frame statistics"),
        "brightness_samples": {
            "step_frames": 5, "samples": copy.deepcopy(list(v.get("samples", []))),
        },
        "overall": copy.deepcopy(v.get("overall", {})),
        "brightness_changes": {
            "provenance": provenance("derived", "luma step between consecutive frames"),
            "threshold": 25,
            "items": copy.deepcopy(list(v.get("changes", []))),
        },
        "fade_in_candidate": fade(v.get("fade_in")),
        "fade_out_candidate": fade(v.get("fade_out")),
        "shot_luma": copy.deepcopy(list(v.get("shot_luma", []))),
        "colour": colour,
    }


def _audio_json(parts: AnalysisParts) -> dict:
    audio = parts.audio
    present = bool(audio.get("present", False))
    failed = bool(audio.get("failed", False))
    reasons = _audio_reasons(parts)
    # No music data without audio, after a failed measurement or with too little sound.
    music = present and not failed and "insufficient_audio" not in reasons
    tempo = None
    if music and isinstance(audio.get("tempo"), dict):
        tempo = copy.deepcopy(audio["tempo"])
        tempo.setdefault("approximate", True)
        tempo["provenance"] = provenance("heuristic", "onset envelope autocorrelation")
    absent = reasons[0] if (not music and reasons) else None
    silence = copy.deepcopy(audio.get("silence")) if present else None
    return {
        "provenance": provenance("measured", "ffprobe, volumedetect, silencedetect"),
        "present": present,
        "start_offset_seconds": audio.get("start_offset_seconds") if present else None,
        "mean_volume_db": audio.get("mean_volume_db") if present else None,
        "silence": silence,
        "tempo": tempo,
        "beats": _heuristic_frames(audio.get("beats"), music, absent, "beat tracker"),
        "accents": _heuristic_frames(audio.get("accents"), music, absent, "onset peak accents"),
        "beat_cut_alignment": _alignment_json(audio, present, failed, music, reasons, len(parts.cuts)),
    }


def _confidence_json(parts: AnalysisParts, doc: dict) -> dict:
    cuts = doc["timeline"]["cut_candidates"]
    confs = [c["confidence"] for c in cuts]
    vs = doc["visual_statistics"]
    tempo = doc["audio_rhythm"]["tempo"]
    return {
        "provenance": provenance("derived", "summary of heuristic confidence values"),
        "cuts": {
            "count": len(cuts),
            "lowest_cut_confidence": min(confs) if confs else None,
            "median_cut_confidence": _median_q(confs, 3),
        },
        "flash_count": len(doc["timeline"]["flash_candidates"]),
        "fade_count": sum(
            1 for k in ("fade_in_candidate", "fade_out_candidate") if vs[k] is not None
        ),
        "tempo_confidence": tempo.get("confidence") if isinstance(tempo, dict) else None,
        "low_confidence_count": sum(1 for c in confs if c < 0.5),
    }


def _diagnostics_json(parts: AnalysisParts) -> dict:
    d = copy.deepcopy(parts.diagnostics or {})
    d.setdefault("baseline", {})
    d.setdefault("threshold_counts", {})
    d.setdefault("near_misses", [])
    d.setdefault("counts", {})
    d["provenance"] = provenance("derived", "compact detector diagnostics")
    d["parameter_fingerprint"] = _param_fingerprint(parts.params)
    return d


def _parameters_json(parts: AnalysisParts) -> dict:
    return {
        "analyzer_version": ANALYZER_VERSION,
        "ffmpeg_version": parts.ffmpeg_version,
        "parameter_set": to_json(parts.params),
        "overrides": overrides_of(parts.params),
        "fingerprint": _param_fingerprint(parts.params),
        "frame_signals": {
            "provenance": provenance("measured", "one raw rgb24 pass"),
            "filter_graph": parts.filter_graph,
            "width": 160,
            "frame_count": parts.timeline.frame_count,
            "gray": "bt601 integer weights 77/150/29",
            "histogram": "rgb 4x4x4, 64 bins, r>>6 g>>6 b>>6",
            "histogram_distance": "total variation, half L1 of normalized counts",
        },
        "fixed": copy.deepcopy(_FIXED),
        "decimals": dict(_DECIMALS_TABLE),
    }


def build(parts: AnalysisParts) -> dict:
    """Assemble the ReferenceGrammarV1 document (all 15 top-level sections).

    Pure and deterministic. The result passes ``validate`` when the parts are consistent.
    """
    signals = ["gray_diff", "hist_diff"] if parts.colour_available else ["gray_diff"]
    doc = {
        "schema": "ReferenceGrammarV1",
        "version": 1,
        "source": _source_json(parts),
        "timebase": _timebase_json(parts),
        "timeline": _timeline_json(parts, signals),
        "shot_rhythm": {
            "provenance": provenance("derived", "pace statistics and shot duration histogram"),
            "pace": copy.deepcopy(parts.pace),
            "duration_histogram": _histogram_json(parts),
        },
        "audio_rhythm": _audio_json(parts),
        "visual_statistics": _visual_json(parts),
        "typography_candidates": {
            "provenance": provenance("heuristic", "not implemented in version 1"),
            "status": "unsupported_in_v1",
            "entries": [],
            "reason": "Version 1 does not detect typography.",
        },
        "effect_candidates": {
            "provenance": provenance("heuristic", "not implemented in version 1"),
            "status": "unsupported_in_v1",
            "entries": [],
            "reason": "Version 1 does not classify effects.",
        },
        "diagnostics": _diagnostics_json(parts),
        "parameters": _parameters_json(parts),
        "limitations": list(_LIMITATIONS),
    }
    doc["confidence"] = _confidence_json(parts, doc)
    items = review_items(parts)
    doc["review"] = {"required": bool(items), "items": items}
    return doc
