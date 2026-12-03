"""Local onset, tempo, beat and excerpt estimation for a licensed music track.

Python stdlib plus FFmpeg only. Everything here is an approximate local estimate,
not ground truth. Beat and accent times are reported in seconds.

Conventions
-----------
* Audio is decoded to mono, 22050 Hz, signed 16-bit PCM (``RATE``).
* The onset envelope has one value per non-overlapping hop of ``HOP`` = 256 samples
  (11.61 ms). Frame ``k`` is reported at time ``(k + 0.5) * HOP / RATE``.
* ``choose_excerpt`` works in seconds; ``track_beats`` and ``mark_accents`` work in
  envelope frames.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from array import array
from pathlib import Path

from backend.editing import EditingError
from backend.editing.qa import _tool

RATE = 22050
HOP = 256                      # samples at 22050 Hz = 11.61 ms
EXCERPT_S = 12.0
MIN_BPM = 70.0
MAX_BPM = 180.0
ACCENT_START_TOLERANCE_S = 0.05
_EPS = 1e-9
_ABS_PATH_RE = re.compile(r"(^|[\s\"'(=])([A-Za-z]:[\\/]|[\\/]{1,2}[^\s\\/])")
_NOTE = "local onset/beat estimate, not ground truth"


# ----------------------------------------------------------------- guard + decode


def _guard(path, repo_root) -> Path:
    """Resolve ``path``; it must lie inside ``<repo>/test-media/``. Nothing is read."""
    try:
        repo = Path(repo_root).resolve()
        resolved = Path(path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise EditingError(f"music path cannot be resolved: {exc.__class__.__name__}") from None
    if not resolved.is_relative_to(repo / "test-media"):
        raise EditingError("music path must be inside test-media/ of the repository")
    return resolved


def decode_pcm(path, repo_root, timeout: float = 120) -> array:
    """Decode ``path`` through an ffmpeg pipe to mono 22050 Hz s16le (``array('h')``).

    The path guard runs before anything is read. Error messages never carry the path.
    """
    resolved = _guard(path, repo_root)
    cmd = [_tool("ffmpeg"), "-hide_banner", "-nostdin", "-v", "error", "-i", str(resolved),
           "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]
    try:
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise EditingError(f"ffmpeg decode timed out after {timeout}s") from None
    if res.returncode != 0:
        tail = res.stderr.decode("utf-8", "replace").strip()[-500:]
        tail = tail.replace(str(resolved), "<music>")
        raise EditingError(f"ffmpeg decode failed (exit {res.returncode}): {tail}")
    data = res.stdout
    pcm = array("h")
    pcm.frombytes(data[: len(data) - (len(data) % 2)])
    return pcm


# ----------------------------------------------------------------- envelope


def _percentile(sorted_values, q: float) -> float:
    if not sorted_values:
        return 0.0
    return sorted_values[min(len(sorted_values) - 1, max(0, int(q * (len(sorted_values) - 1))))]


def onset_envelope(pcm, rate: int = RATE, hop: int = HOP) -> list[float]:
    """Onset strength per hop: summed positive log-energy flux over four bands.

    Deviation from a Goertzel band bank (too slow in pure Python for ~3 min): each
    hop-sized chunk gets lag 0..3 autocorrelations (``math.sumprod``), from which the
    energy of four short FIR bands follows exactly: a 4-tap box low-pass, a lag-2
    difference (mid), an alternating high-pass and the full band. The envelope value
    is the sum of positive log-energy differences between consecutive hops, then the
    median is removed and the result divided by its 99th percentile (or maximum).
    """
    n = len(pcm) // hop
    if n < 2:
        return [0.0] * n
    eps = float(hop)
    prev = None
    env = [0.0] * n
    for i in range(n):
        a = pcm[i * hop:(i + 1) * hop]
        r0 = math.sumprod(a, a)
        r1 = math.sumprod(a[1:], a[:-1])
        r2 = math.sumprod(a[2:], a[:-2])
        r3 = math.sumprod(a[3:], a[:-3])
        bands = (
            4 * r0 + 6 * r1 + 4 * r2 + 2 * r3,   # low
            2 * r0 - 2 * r2,                     # mid
            4 * r0 - 6 * r1 + 4 * r2 - 2 * r3,   # high
            r0,                                  # full
        )
        logs = tuple(math.log(max(b, 0) + eps) for b in bands)
        if prev is not None:
            env[i] = sum(max(0.0, c - p) for c, p in zip(logs, prev))
        prev = logs
    ordered = sorted(env)
    med = ordered[len(ordered) // 2]
    env = [max(0.0, v - med) for v in env]
    ordered = sorted(env)
    scale = _percentile(ordered, 0.99)
    if scale <= _EPS:
        scale = ordered[-1]
    if scale <= _EPS:
        return [0.0] * n
    return [v / scale for v in env]


# ----------------------------------------------------------------- peaks


def pick_peaks(env, k: float = 1.5, win: int = 43, min_gap: int = 4) -> list[int]:
    """Adaptive peak picking (pure).

    A frame ``i`` is a candidate when ``env[i] > env[i-1]``, ``env[i] >= env[i+1]``,
    ``env[i] > 0`` and ``env[i] > mean + k * std`` over the centred window
    ``[i - win//2, i + win//2]`` (clipped to the envelope, population std). Candidates
    are accepted strongest first, skipping any closer than ``min_gap`` frames to an
    accepted one. The result is strictly increasing.
    """
    n = len(env)
    if n < 3:
        return []
    pre = [0.0]
    pre2 = [0.0]
    for v in env:
        pre.append(pre[-1] + v)
        pre2.append(pre2[-1] + v * v)
    half = win // 2
    cands = []
    for i in range(1, n - 1):
        v = env[i]
        if v <= 0 or not (v > env[i - 1] and v >= env[i + 1]):
            continue
        lo, hi = max(0, i - half), min(n, i + half + 1)
        cnt = hi - lo
        mean = (pre[hi] - pre[lo]) / cnt
        var = max(0.0, (pre2[hi] - pre2[lo]) / cnt - mean * mean)
        if v > mean + k * math.sqrt(var):
            cands.append(i)
    cands.sort(key=lambda i: (-env[i], i))
    taken: list[int] = []
    blocked = set()
    for i in cands:
        if i in blocked:
            continue
        taken.append(i)
        blocked.update(range(i - min_gap + 1, i + min_gap))
    return sorted(taken)


# ----------------------------------------------------------------- tempo


def estimate_tempo(env, lo: float = MIN_BPM, hi: float = MAX_BPM, rate: int = RATE,
                   hop: int = HOP) -> tuple[float, float]:
    """Tempo in BPM and a confidence in 0..1 from the envelope autocorrelation.

    The mean-removed envelope is autocorrelated (overlap normalised). For every
    candidate BPM on a 0.25 BPM grid the score is ``a(L) + 0.75 a(2L) + 0.5 a(3L) +
    0.25 a(4L)`` with ``a`` linearly interpolated at the fractional lag ``L``; the
    multiples sharpen the estimate far beyond the one-hop lag resolution. A wide
    log-Gaussian prior (centre 120 BPM, sigma 0.6 in ln units) only breaks octave
    ties. A pure pulse train scores the same at ``bpm`` and ``bpm/2`` (and ``2*bpm``),
    so octave errors (half or double) are possible: callers and tests accept the octave
    equivalent. Confidence is ``(peak - median) / peak`` of the weighted scores,
    clipped to 0..1. Flat or too short input returns ``(120.0, 0.0)``.
    """
    n = len(env)
    frames_per_s = rate / hop
    max_lag = int(math.ceil(4 * 60.0 * frames_per_s / lo)) + 2
    if n < max_lag + 8:
        return 120.0, 0.0
    mean = sum(env) / n
    x = [v - mean for v in env]
    if max(abs(v) for v in x) <= _EPS:
        return 120.0, 0.0
    acf = [0.0] * (max_lag + 2)
    for lag in range(1, max_lag + 2):
        acf[lag] = math.sumprod(x[:n - lag], x[lag:]) / (n - lag)

    def a(l: float) -> float:
        i = int(l)
        f = l - i
        return acf[i] * (1 - f) + acf[i + 1] * f

    weights = (1.0, 0.75, 0.5, 0.25)
    scores = []
    bpm = lo
    while bpm <= hi + 1e-9:
        lag = 60.0 * frames_per_s / bpm
        raw = sum(w * a(lag * (m + 1)) for m, w in enumerate(weights))
        prior = math.exp(-0.5 * (math.log(bpm / 120.0) / 0.6) ** 2)
        scores.append((bpm, raw * prior))
        bpm += 0.25
    best_bpm, best = max(scores, key=lambda s: s[1])
    if best <= _EPS:
        return 120.0, 0.0
    ordered = sorted(s for _, s in scores)
    median = ordered[len(ordered) // 2]
    conf = (best - median) / (best + _EPS)
    return round(best_bpm, 2), min(1.0, max(0.0, conf))


# ----------------------------------------------------------------- beats


def track_beats(env, bpm: float, rate: int = RATE, hop: int = HOP,
                tightness: float = 100.0) -> list[int]:
    """Ellis dynamic-programming beat tracker; returns beat frame indices.

    ``C(t) = env(t) + max_prev(C(prev) - tightness * ln^2((t - prev) / P))`` with the
    envelope scaled to unit standard deviation and ``P`` the period in frames. A chain
    starts fresh when no predecessor improves on zero. The backtrace begins at the
    best frame overall (earliest on ties).
    """
    n = len(env)
    if n == 0 or bpm <= 0:
        return []
    period = 60.0 * rate / (hop * bpm)
    mean = sum(env) / n
    std = math.sqrt(max(0.0, sum((v - mean) ** 2 for v in env) / n))
    if std <= _EPS:
        return []
    e = [v / std for v in env]
    lag_lo, lag_hi = max(1, int(round(period / 2))), max(2, int(round(period * 2)))
    pen = {d: tightness * math.log(d / period) ** 2 for d in range(lag_lo, lag_hi + 1)}
    score = [0.0] * n
    back = [-1] * n
    for t in range(n):
        best, arg = 0.0, -1
        for d in range(lag_lo, min(lag_hi, t) + 1):
            s = score[t - d] - pen[d]
            if s > best:
                best, arg = s, t - d
        score[t] = e[t] + best
        back[t] = arg
    end = max(range(n), key=lambda t: (score[t], -t))
    if score[end] <= 0:
        return []
    beats = []
    t = end
    while t >= 0:
        beats.append(t)
        t = back[t]
    beats.reverse()
    return beats


def mark_accents(beats, env) -> list[int]:
    """Beats whose strength (max envelope within +-2 frames) is in the top quartile."""
    if not beats:
        return []
    n = len(env)
    strengths = [max(env[max(0, b - 2):min(n, b + 3)] or [0.0]) for b in beats]
    thr = _percentile(sorted(strengths), 0.75)
    return [b for b, s in zip(beats, strengths) if s >= thr and s > 0]


# ----------------------------------------------------------------- excerpt


def _frame_of(t: float, n: int) -> int:
    return min(max(int(t * RATE / HOP), 0), max(0, n - 1))


def _accent_strength(env, t: float) -> float:
    if not env:
        return 0.0
    k = _frame_of(t, len(env))
    return max(env[max(0, k - 2):k + 3])


def choose_excerpt(duration, beats, accents, env, override=None) -> dict:
    """Pick the 12.0 s excerpt; ``beats``/``accents`` are in seconds.

    Candidates are accents ``a`` with ``a + 12.0 <= duration``. Score is
    ``2.0 * sum(accent strength in [a, a+2]) + mean(env over [a, a+2]) + 1.5 *
    (an accent lies in [a+10.5, a+12])``; ties go to the earlier start. The start is
    the accent time floored to 1 ms. ``override`` skips the search and is still
    recorded with its rationale. Returns ``start``, ``end``, ``overridden``, ``rationale``.
    """
    if duration < EXCERPT_S:
        raise EditingError(f"audio is {duration:.2f} s, shorter than the {EXCERPT_S} s minimum")
    if override is not None:
        if isinstance(override, bool) or not isinstance(override, (int, float)) \
                or not 0 <= override <= duration - EXCERPT_S + _EPS:
            raise EditingError(f"music start must be between 0 and {duration - EXCERPT_S:.3f} s")
        start = float(override)
        return {"start": round(start, 3), "end": round(start + EXCERPT_S, 3), "overridden": True,
                "rationale": "excerpt start set by override; no search performed"}
    n = len(env)
    acc = sorted(float(a) for a in accents)
    best = None
    for a in acc:
        if a + EXCERPT_S > duration:
            continue
        lo_i, hi_i = _frame_of(a, n), _frame_of(a + 2.0, n)
        window = env[lo_i:hi_i + 1] or [0.0]
        strength = sum(_accent_strength(env, x) for x in acc if a <= x <= a + 2.0)
        closing = 1.0 if any(a + 10.5 <= x <= a + EXCERPT_S for x in acc) else 0.0
        score = 2.0 * strength + sum(window) / len(window) + 1.5 * closing
        if best is None or score > best[0] + 1e-12:
            best = (score, a, closing)
    if best is None:
        start = math.floor(max(0.0, duration - EXCERPT_S) * 1000) / 1000
        return {"start": start, "end": round(start + EXCERPT_S, 3), "overridden": False,
                "rationale": "no accent leaves 12.0 s; fell back to the last possible window"}
    start = math.floor(best[1] * 1000) / 1000
    why = "starts on an accent with the strongest first 2.0 s"
    why += " and ends with an accent in the last 1.5 s" if best[2] else "; no accent in the last 1.5 s"
    return {"start": start, "end": round(start + EXCERPT_S, 3), "overridden": False,
            "rationale": why}


# ----------------------------------------------------------------- analysis


def _t(frame: int) -> float:
    return round((frame + 0.5) * HOP / RATE, 3)


def build_analysis(duration: float, env, bpm=None, music_start=None) -> dict:
    """Assemble the Analysis dict from an envelope (pure, no I/O)."""
    if duration < EXCERPT_S:
        raise EditingError(f"audio is {duration:.2f} s, shorter than the {EXCERPT_S} s minimum")
    if bpm is not None:
        if isinstance(bpm, bool) or not isinstance(bpm, (int, float)) or not 20 <= bpm <= 400:
            raise EditingError("bpm override must be a number between 20 and 400")
        tempo = {"bpm": round(float(bpm), 2), "confidence": 1.0, "overridden": True}
    else:
        est, conf = estimate_tempo(env)
        tempo = {"bpm": est, "confidence": round(conf, 3), "overridden": False}
    peaks = pick_peaks(env)
    top = max((env[i] for i in peaks), default=0.0) or 1.0
    beats = track_beats(env, tempo["bpm"])
    accents = mark_accents(beats, env)
    beats_s = [_t(b) for b in beats]
    accents_s = [_t(b) for b in accents]
    excerpt = choose_excerpt(duration, beats_s, accents_s, env, override=music_start)
    rationale = excerpt.pop("rationale")
    return {
        "version": 1, "approximate": True, "note": _NOTE,
        "duration": round(duration, 3), "tempo": tempo,
        "beats": beats_s,
        "onsets": [{"t": _t(i), "s": round(env[i] / top, 3)} for i in peaks],
        "accents": accents_s, "excerpt": excerpt, "rationale": rationale,
    }


def analyze(path, repo_root, bpm=None, music_start=None) -> dict:
    """Guard, decode and analyze ``path``; the guard runs before any read."""
    pcm = decode_pcm(path, repo_root)
    duration = len(pcm) / RATE
    if duration < EXCERPT_S:
        raise EditingError(f"audio is {duration:.2f} s, shorter than the {EXCERPT_S} s minimum")
    env = onset_envelope(pcm)
    return build_analysis(duration, env, bpm=bpm, music_start=music_start)


def _check_no_paths(value) -> None:
    if isinstance(value, str):
        if _ABS_PATH_RE.search(value):
            raise EditingError("analysis contains an absolute path")
    elif isinstance(value, dict):
        for k, v in value.items():
            _check_no_paths(k)
            _check_no_paths(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _check_no_paths(v)


def write_analysis(analysis: dict, run_dir) -> Path:
    """Write ``music_analysis.json`` into ``run_dir`` (create-only; numbers and short text)."""
    _check_no_paths(analysis)
    out_dir = Path(run_dir)
    out = out_dir / "music_analysis.json"
    if out.exists():
        raise EditingError("music_analysis.json already exists in the run directory")
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with open(out, "x", encoding="utf-8") as fh:
            json.dump(analysis, fh, indent=1)
            fh.write("\n")
    except FileExistsError:
        raise EditingError("music_analysis.json already exists in the run directory") from None
    return out
