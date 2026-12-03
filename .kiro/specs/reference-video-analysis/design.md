# Design Document

## Overview

CP-6A adds an offline analyzer for one reference video. A new package, `backend/editing/reference/` (Python 3.13 stdlib, FFmpeg and ffprobe 9.0.1), reads one local MP4 or MOV from `test-media/references/` and writes one JSON document, `ReferenceGrammarV1`, into a new directory under `outputs/reference-analysis/`. The document describes the editing grammar of the reference: candidate shot boundaries with the signals behind them, shot rhythm, timing segments, audio rhythm, brightness and fades, and compact diagnostics. It makes no network call, uses no model, renders nothing and matches no media.

No existing module is edited (Requirement 13.7). Reuse is by import of public helpers. Where a helper is private, has the wrong guard or does not fit, the package wraps it or re-implements the few lines locally.

In one paragraph: one FFmpeg pass decodes the video to 160-px `rgb24` raw frames. For each frame Python builds a gray plane (BT.601 integer weights) and a 64-bin RGB histogram with byte-level stdlib operations, and keeps the exact mean luma, the exact mean absolute gray difference to the previous frame, and the histogram. Pure functions turn these series into baselines (median and MAD), Normalized_Strength values, hard-cut, gradual and flash candidates, then resolve conflicts with a fixed ordered rule set, build shots, segments, pace statistics, brightness statistics and diagnostics. Audio is measured with `volumedetect` and `silencedetect` and its rhythm is estimated with the pure functions of `music.py`. A builder assembles the document, a validator checks it, a canonical serializer writes it. The CLI creates the run directory only after the whole document (and every requested optional output) exists in memory or in a temp file, so a failed run leaves nothing behind.

Statements marked "observed in the earlier design pass" come from the first design pass of this spec (FFmpeg 9.0.1 on this machine) and were not re-measured for this revision. No FFmpeg or ffprobe command was run and no media was generated while writing this revision. Cost figures are calculations from stated assumptions, not measurements.

### Reuse audit (state read at design time)

| Existing helper | Used as | Reason |
|---|---|---|
| `qa.run_ffmpeg(args, cwd, timeout)` | direct, for `volumedetect`, `silencedetect`, contact sheet | list args, timeout kill, stderr tail in `EditingError` |
| `qa.probe(path)` | direct | ffprobe JSON of streams and format |
| `qa._tool(name)` | imported (private), see Technical debt | `music.py` already imports it; used as the default tool lookup, for the streaming raw pass and `ffprobe -show_frames` |
| `qa.contact_sheet(path, times, out_png, tile_height, fps)` | direct, `times = frame / fps`, `fps = float(fps)` | it rounds `t * fps` to the frame (observed in the earlier design pass). It tiles `Nx1` and is create-only, so the CLI passes at most 24 frames and writes into the system temp directory |
| `qa.decode_check`, `qa.luma_around` | not used | one text block / one process per time |
| `inventory.asset_id("video", path)` | direct | content-hash ID `paris-video-<sha256[:10]>` |
| `inventory.classify_decode_stderr(text)` | direct | returns `(errors, warnings)` |
| `inventory.source_decode_check(path, has_audio)` | direct with `has_audio=False` | decodes the video stream only. Audio problems belong to Requirement 8.4 |
| `inventory._video_rotation` | not used, re-implemented | it floors any angle to a multiple of 90, but Requirement 2.6 needs an error |
| `inventory._scrub` | not used, re-implemented | it does not remove a bare file name |
| `music.decode_pcm(path, repo_root)` | direct | decodes the audio of a video container to mono 22050 Hz. Its guard needs the file inside `<repo_root>/test-media/`; tests pass a temporary `repo_root` |
| `music.onset_envelope`, `estimate_tempo`, `track_beats`, `mark_accents` | direct | pure functions on PCM or the envelope |
| `music.analyze`, `music.build_analysis` | not used | both raise below 12 s of audio, compute an excerpt we do not need and round times to 3 decimals before frame mapping |
| `render_samples.resolve_run_dir`, `Refused` | pattern only | tied to the real `outputs/` root |
| `paris_hook.media_root_guard` | pattern only | checks `test-media/`, not `test-media/references/`, and importing `paris_hook` pulls in the renderer |
| `paris_hook._scan_frames`, `_YAVG` | not used | regex over `signalstats` text; replaced by the raw pass (Decision 2) |
| `effects.EffectSpec` | pattern only | frozen dataclass with `validate`, `to_json`, `from_json`. `ParameterSet` follows the same pattern |
| `EditingError` | base class | `ReferenceAnalysisError` and `GrammarError` derive from it |

## Architecture

```mermaid
flowchart TD
    CLI["__main__ / pipeline.main<br/>guards for --input, --output-dir, --params"] --> A
    subgraph A["pipeline.analyze_reference(path, repo_root, params, tool_lookup): in memory, no writes"]
      P1["probe.inspect<br/>sniff, ffprobe, rotation, container,<br/>decode check, per-frame pts, CfrTimeline"] --> S["signals.extract<br/>one ffmpeg pass, rgb24 160 px, raw pipe<br/>luma, gray_diff, 64-bin histogram, hist_diff"]
      S --> BL["cuts.baselines<br/>median, MAD, z, Normalized_Strength"]
      S --> V["visual.build<br/>samples, changes, fades, per-shot luma"]
      BL --> C["cuts.detect<br/>hard, gradual, flash raw candidates"]
      V --> R
      C --> R["resolve.resolve<br/>flash, fade context, overlap, min shot length"]
      R --> T["timeline.build<br/>shots, segments, pace, histogram"]
      P1 --> AU["audio.analyze<br/>volumedetect, silencedetect, music.py,<br/>beat to frame, alignment"]
      R --> AU
      BL --> D["diagnostics.build<br/>baseline, counts, near misses"]
      R --> D
      T --> G
      V --> G
      AU --> G["grammar.build + review items"]
      D --> G
      G --> VAL["grammar.validate"] --> SER["grammar.serialize (text in memory)"]
    end
    A --> W{"success?"}
    W -->|yes| OUT["create run dir (create-only)<br/>write analysis.json ('x' mode)<br/>optional: cut_contact_sheet.png from temp,<br/>diagnostics.json"]
    W -->|no| ERR["stderr: error code only<br/>no run dir, no file"]
```

Module layout in `backend/editing/reference/` (four modules are new compared with the first design pass: `params`, `resolve`, `diagnostics`, `evaluate`):

| File | Responsibility | Pure |
|---|---|---|
| `__init__.py` | exports `analyze_reference`, `ReferenceAnalysisError`, `GrammarError`, `ParameterError`, `ANALYZER_VERSION = "reference-analysis/1.1.0"` (1.0.0 until CP-6A.1; the schema stays ReferenceGrammarV1) | |
| `__main__.py` | `from .pipeline import main; sys.exit(main())` | |
| `errors.py` | `ReferenceAnalysisError(code, message, details)` with the eleven codes; imported by every other module | yes |
| `params.py` | frozen `ParameterSet`, defaults, `from_overrides`, `load_params_file`, `fingerprint`, `DEFAULT_FINGERPRINT`, `ParameterError` | yes (file read only in `load_params_file`) |
| `timebase.py` | `q`, `FrameTimeline` protocol, `CfrTimeline`, `frame_seconds`, `seconds_to_frame`, `plan_frames_from_source`, `interval_json` | yes |
| `probe.py` | sniff, ffprobe, metadata, rotation, container, per-frame pts, `classify_timing` (pure), `CfrTimeline` construction | I/O plus a pure classifier |
| `signals.py` | the single raw-frame pass, per-frame byte operations, `FrameSignals` | I/O plus pure per-frame functions |
| `cuts.py` | baselines, Normalized_Strength, hard cuts, gradual windows, flash detection, confidence | yes |
| `resolve.py` | the ordered conflict rules and the suppressed list | yes |
| `timeline.py` | shots, timing segments, pace statistics, histogram | yes |
| `visual.py` | brightness samples, changes, fades, per-shot luma | yes |
| `audio.py` | presence, volume, silence, music analysis, beat to frame, alignment | I/O plus pure parts |
| `diagnostics.py` | diagnostics section, near misses, `diagnostics.json` text | yes |
| `evaluate.py` | one-to-one matching and evaluation results (Requirement 20) | yes |
| `grammar.py` | builder, review items, `validate`, `serialize`, `parse`, `GrammarError`, `ReferenceAnalysisError` | yes |
| `pipeline.py` | guards, orchestration, contact sheet selection and rendering, `main` | I/O plus pure selection |

`ReferenceAnalysisError` lives in the small module `errors.py` (`grammar.py` re-exports it) so `params.py`, which `grammar.py` imports, can raise it without a cycle. The name `ReferenceError` is a Python builtin, so the class is `ReferenceAnalysisError`; "reference error" in the requirements means this class.

### Decisions

**Decision 1: Timebase and rounding.** The source frame grid is the only timebase. `fps_num/fps_den` is the reduced `Fraction` of the nominal rate, which is the ffprobe `r_frame_rate` (Requirement 3.4; Decision 3). A position is an integer frame index. Seconds are derived and never fed back into a computation.

```python
def q(x, ndigits: int) -> float:
    """Round to ndigits decimals, half to even, exactly (Fraction of the exact binary value)."""
    return float(round(Fraction(x), ndigits))

def frame_seconds(timeline, frame: int) -> float:       # q(timeline.time_of(frame), 6)
```

`round(Fraction, n)` is exact and rounds half to even. It is idempotent on values it produced, so the serializer needs one helper and the round trip of Requirement 12.11 holds. The single rounding convention is a table in Data Models.

**Decision 2: One raw pass that carries gray and colour.**

The requirement fixes the signals (mean luma 0 to 255, Gray_Diff, Hist_Diff in 0 to 1) and the stdlib-only constraint. Options for getting colour out of the same pass:

| Option | Gray plane | Colour histogram | Cost per 160x90 frame (calculation) | Full-range gray (Req 4.1, 9.4) | Verdict |
|---|---|---|---|---|---|
| (a) `rgb24` raw, gray and histogram built in Python from byte planes | BT.601 integer weights over R, G, B; defined entirely in our code | 4x4x4 = 64 bins (`r>>6`, `g>>6`, `b>>6`) | about 1.0 ms (below) | yes: RGB is full range by definition, and swscale expands limited-range YUV when converting to RGB | chosen |
| (b) `yuv444p` raw, Y plane is gray | Y as decoded, no weights needed | 8x8 histogram over U and V (+ Y bins) | slightly lower (planar slices, no stride-3 copies) | not guaranteed: Y stays limited range (16 to 235) unless a range flag is set on the scaler. The effect of that flag was not measured | rejected |
| (c) two FFmpeg outputs (a gray stream and a colour stream) | as (a) or (b) | separate stream | about double the decode and scale work, and a second pipe | as above | rejected: Windows has no portable second pipe from `subprocess` |

Choice (a), because gray, luma and fade thresholds all rest on one definition that sits in our code and not in scaler flags, and because the one pass stays one pass. The earlier design pass observed that `scale ... format=gray` expands a limited-range black source to 0; (a) relies on the same conversion semantics (yuv to rgb), and the black and white fixtures assert luma 0 and about 255.

Filter graph (fixed, recorded in `parameters.frame_signals`):

```
scale=160:{h}:flags=area+accurate_rnd+bitexact,format=rgb24    -fps_mode passthrough -f rawvideo -pix_fmt rgb24 pipe:1
```

`h = max(2, 2 * round(Fraction(160 * H, 2 * W)))` from the displayed (rotated) size `W x H`, so the frame size `160 * h * 3` bytes is known to Python. FFmpeg auto-rotates by the display matrix, so signal frames match `source.width` and `source.height`.

Per-frame computation, stdlib only, on `data: bytes` of one frame (`n = 160 * h` pixels):

1. Planes by stride-3 slices: `r, g, b = data[0::3], data[1::3], data[2::3]`.
2. Gray plane without a per-pixel Python loop: three 256-entry `bytes.translate` tables `TR[x] = (77*x + 128) >> 8`, `TG[x] = (150*x + 128) >> 8`, `TB[x] = (29*x + 128) >> 8`. The three results are added byte-wise by adding them as big integers (`int.from_bytes`), which cannot carry between bytes because each sum is at most `77 + 149 + 29 = 255` (value at x = 255 is 77, 149 and 29; every other x gives smaller terms). White maps to 255 and black to 0.
3. `luma = Fraction(sum(gray), n)`.
4. Histogram bin per pixel by the same trick: tables `r>>6 << 4`, `g>>6 << 2`, `b>>6` added as big integers (the maximum is 63, no carry), then `hist[k] = bins.count(k)` for `k` in 0..63 (`bytes.count` of one byte is a native scan). Stored as `array('H')` (counts fit 16 bits up to 65535 pixels; a 9:16 frame has 45440).
5. `gray_diff[i] = Fraction(sum(map(abs, map(sub, gray_i, gray_{i-1}))), n)` (the form measured at 0.6 ms for a 160x90 frame in the earlier design pass).
6. `hist_diff[i] = Fraction(sum(map(abs, map(sub, hist_i, hist_{i-1}))), 2 * n)`.

All stored values are `q(., 3)` once, right after extraction (Requirement 4.8). `gray_diff[0] = hist_diff[0] = 0.0`.

**Histogram distance.** Half-L1 on normalized counts: `Hist_Diff = (1/2) * sum_k |p_k - r_k|` with `p_k = count_k / n`, which is the total variation distance. It lies in `[0, 1]`, is symmetric, is 0 for identical histograms and 1 for disjoint colour support. With integer counts it is computed exactly as `sum|c - c'| / (2n)`. A symmetric chi-square / 2 was rejected because it needs divisions per bin and is not bounded by the same intuition (a flat-colour switch always gives exactly 1.0 with total variation).

**Cost estimate (calculation).** Per 160x90 frame: gray difference 0.6 ms (earlier measurement); histogram counting 64 scans of 14,400 bytes, taken as about 0.3 ms at a conservative 3 GB/s; planes, translates, big-integer adds and sums about 0.1 ms; histogram difference 64 subtractions about 5 microseconds. Total about 1.0 ms. 7,200 frames (120 s at 60 fps): about 7 s. A 9:16 clip (160x284, 3.2 times the pixels): about 23 s. FFmpeg decoding and scaling run in parallel in the child process and are not added. The gradual window search (Decision 4) adds `29 * N` histogram distances at about 5 microseconds, about 1 s for 7,200 frames. If the real figure is 3 times higher the worst case stays under 2 minutes for a 120 s portrait clip; the 600 s timeout of `signals.extract` leaves margin.

**Memory.** The pass keeps two floats and one `array('H', 64)` (128 bytes) per frame: about 1 MB for 7,200 frames. Stderr goes to a temporary file in the system temp directory (no pipe deadlock) and is read after the process ends.

**Memory rule (streaming).** `signals.extract` reads the raw pipe one frame at a time (`160 * h * 3` bytes), computes the features of that frame, keeps only the previous frame's gray plane and histogram for the differences, and discards the frame bytes before the next read. It never accumulates decoded frames, full-resolution or downscaled, and never decodes a second copy of the video. The only per-frame data kept is the compact feature series (luma, gray_diff, hist_diff, the 64-bin histogram). The same rule applies to any future FFmpeg integration.

**Grayscale sources (Requirement 4.9).** When ffprobe reports a pixel format whose name starts with `gray` or `ya`, the same `rgb24` path runs (R = G = B, so gray stays within about one level of the source), the histogram is not built, every `hist_diff` is `null`, and detection runs on gray_diff alone. The unavailable colour evidence is recorded explicitly: `visual_statistics.colour = {available: false, reason: "grayscale_pixel_format", coverage: 0.5}`, `hist_diff` signal entries are `null`, every candidate carries `signals_available: ["gray_diff"]` and `coverage: 0.5`, and `timeline.evidence` carries the same two fields. The review item `colour_signal_unavailable` is one document-level item that covers the reduced coverage. No colour confidence is invented (see the confidence rule in Decision 4).

**Decision 3: Constant frame rate, VFR rejection and the Frame_Timeline.**

All steps follow Requirement 3 literally.

1. `ffprobe -select_streams v:0 -show_entries frame=pts -of default=nw=1` prints `pts=N` per decoded frame in stream `time_base` ticks (observed in the earlier design pass). Parse integers, sort ascending (B-frame reordering), `tb = Fraction(time_base)`.
2. Nominal rate: the reduced `Fraction` of `r_frame_rate`, the stream's base rate (Requirement 3.4). Only if `r_frame_rate` is missing, `0/0` or unparsable, the value of `avg_frame_rate` (frame count over container duration) is used; if both are unusable the run stops with `input_unsupported` naming `timebase`. No default or rounded rate is ever substituted (Requirement 3.13). `d = fps_den / fps_num`, `q = tb`, expected time of frame `i` is `t_0 + i * d`. Drift is measured against this nominal grid anchored at the first frame. The `fps_num/fps_den` written to `timebase` is this nominal rate.
3. Allowances: delta allowance `min(delta_allowance_ticks * q, d / 4)`, drift allowance `min(drift_allowance_ticks * q, d / 2)`, defaults 1 and 2 ticks (Parameter_Set).
4. `cfr` when there are at least 2 frames, every `|delta_i - d|` is at most the delta allowance, and every `|t_i - (t_0 + i*d)|` is at most the drift allowance. All of this is exact `Fraction` arithmetic; seconds are rounded to 6 decimals only when reported. A zero delta or duplicate timestamp is a deviation.
5. `vfr` otherwise, which raises `input_vfr` with: minimum and maximum delta in seconds, maximum absolute drift in seconds, nominal rate `fps_num/fps_den`, and the text of the optional command `ffmpeg -i <in> -vf fps=<n> <out>` with `<n>` the nominal rate (`30` or `30000/1001`). The analyzer never runs this command, never converts the source and never writes to it. The user runs it and places `<out>` in `test-media/references/`.
6. Fewer than 2 frames, a failed ffprobe frame listing, or a missing or non-integer `pts` gives `indeterminate` with the review item `timebase_indeterminate`; `input_vfr` is never raised and `cfr` is never claimed.
7. `r_frame_rate` versus `avg_frame_rate` agreement within 1 percent is recorded in `timebase.evidence` as supporting evidence only. It changes no classification.

The classification is `classify_timing(ticks, time_base, nominal, delta_ticks, drift_ticks) -> TimingResult` in `probe.py`, a pure function (Requirement 3.14).

Worked check of the quantization case: time base 1/1000, 30 fps, `d = 33.333 ms`, `q = 1 ms`. The delta allowance is `min(1 ms, 8.33 ms) = 1 ms`; deltas of 33 and 34 ms deviate by 0.333 and 0.667 ms, accepted. Timestamps rounded to the millisecond drift by at most 0.5 ms from the ideal grid, inside the drift allowance of `min(2 ms, 16.7 ms) = 2 ms`. A frame hold of one frame (delta of 2 `d`) deviates by 33 ms and is rejected.

Why `r_frame_rate` and not `avg_frame_rate`: ffprobe computes `avg_frame_rate` as frame count over container duration, so container duration rounding can make it differ slightly from the true rate, and a long CFR file would then accumulate drift against `t_0 + i*d` and be rejected although its timestamps are regular. `r_frame_rate` is the stream's base rate and does not depend on the container duration. The `input_vfr` error still carries both rates and the drift so any remaining disagreement is visible. A generated CFR fixture whose `avg_frame_rate` differs slightly from `r_frame_rate` must be classified `cfr` (Testing Strategy).

**Frame_Timeline extension point (Requirement 3.15).**

```python
class FrameTimeline(Protocol):
    kind: str                               # "cfr"; a future implementation reports "pts"
    frame_count: int
    def time_of(self, frame: int) -> Fraction: ...       # seconds from the first frame, exact
    def frame_at(self, time: Fraction) -> int: ...       # nearest frame, half to even, no clamp

@dataclass(frozen=True)
class CfrTimeline:                          # the only implementation in CP-6A
    fps_num: int; fps_den: int; frame_count: int
    kind: str = "cfr"
    def time_of(self, frame): return Fraction(frame * self.fps_den, self.fps_num)
    def frame_at(self, time): return round(time * self.fps_num / self.fps_den)
```

Every consumer that turns frames into seconds or seconds into frames takes a `FrameTimeline` and not `fps_num/fps_den`: `frame_seconds`, `interval_json`, `audio.beat_frames`, `audio.silence_intervals`, `timeline.pace` (interval duration), `plan_frames_from_source`. A future `PtsTimeline(pts_ticks, time_base)` would hold the sorted pts list, answer `time_of(i) = pts[i] * tb - pts[0]`, answer `frame_at(t)` with `bisect`, and report `kind = "pts"`. Plugging it in means: `probe.inspect` returns it instead of raising `input_vfr` when a new flag allows VFR, `timebase.frame_rate_class` accepts `"vfr"`, and the 30 fps plan mapping of Requirement 13.2 moves from frame counts to times. Frame-index based rules (Minimum_Shot_Frames, the 20/80 split, the gradual window limits) would need a time-based variant first; that is why VFR analysis is deferred. None of this is implemented in CP-6A, and no `PtsTimeline` class exists.

**Decision 4: Combined hard cut, gradual and flash detection.**

All rules use only the rounded series: `y[i]` (mean luma 0..255), `g[i]` (gray_diff), `h[i]` (hist_diff or `null`), and the stored per-frame histograms (for window distances). Parameters named below are fields of `ParameterSet` (Decision 10).

*Baseline and strength.* For each detection signal `x` in `{gray_diff, hist_diff}` the Baseline is the median and the unscaled MAD of the rounded series over frames `1..N-1` (median of an even count is the mean of the two middle values; both are rounded to 3 decimals once and used rounded). For frame `i`:

```
z_x(i) = (v_x(i) - median_x) / max(MAD_x, mad_floor_x)
n_x(i) = clamp( min( v_x(i) / (2 * floor_x),  z_x(i) / (2 * k_x) ), 0, 1 )
passed_x(i)  <=>  v_x(i) >= floor_x  and  z_x(i) >= k_x   <=>   n_x(i) >= 0.5
S(i) = max of the available n_x(i)           # gray_diff and, when present, hist_diff
```

`luma_delta(i) = |y[i] - y[i-1]|` has `strength = clamp(luma_delta / (2 * luma_delta_floor), 0, 1)` and no relative criterion. It is recorded in `signals` but never decides acceptance.

Both the absolute floor and the relative criterion are required. The floor prevents a cut in a near-static video from passing on a tiny absolute change, and the relative criterion prevents a noisy or fast-moving video from passing on its own baseline motion.

*Hard cut.* Frame `i >= 1` is a raw hard-cut candidate when at least one of the two signals passed and `S(i)` is the maximum of `S` over `[i-2, i+2]` (the window clipped to `[1, N-1]`; the lowest index wins ties). Frame 0 is never evaluated.

*Flash.* For each `s >= 1` with `y[s] - y[s-1] >= flash_min_rise`, the smallest `L` in `1..flash_max_frames` with `e = s + L <= N - 1` such that every `y[m] - y[s-1] >= flash_min_rise` for `m` in `[s, e)`, `|y[e] - y[s-1]| <= flash_return_tolerance`, and (when colour is available) the histogram distance between frames `s-1` and `e` is at most `flash_hist_return`, defines a Flash_Candidate `[s, e)`. A flash needs both the luma and the colour histogram to return to the pre-spike state. Flash strength is `clamp((min_{m in [s,e)} y[m] - y[s-1]) / (2 * flash_min_rise), 0, 1)`, confidence `0.5 + 0.5 * strength`.

*Gradual transition (deterministic window search).* A window `[a, b)` has `a >= 1`, `b <= N`, length `L = b - a` in `gradual_min_frames..gradual_max_frames` (2 to 30). Define `luma_total = |y[b-1] - y[a-1]|` and `hist_total = HistDist(a-1, b-1)`. For each signal the window passes when:

```
total >= gradual_*_floor   and   (total / L - median_x) / max(MAD_x, mad_floor_x) >= gradual_k
```

with `luma_total` judged against the `gray_diff` Baseline and `hist_total` against the `hist_diff` Baseline. The window is sustained when at least one signal passes and at least `gradual_sustained_fraction` of its `L` steps move in the direction of the total change (luma: the sign of `y[k] - y[k-1]` for `k` in `[a, b)`; histogram: `HistDist(a-1, k) >= HistDist(a-1, k-1)`). The strength is the larger of `clamp(min(total/(2*floor_g), z_g/(2*gradual_k)), 0, 1)` over the two signals. The search computes, for each `a`, the 29 distances `HistDist(a-1, k)` once, scores every `L`, and then ranks the sustained windows and selects greedily. Ranking (approved at Checkpoint A.1): windows whose steps all support the direction come before windows with a non-supporting step; then descending length; then descending strength; then ascending `a`. Any window that overlaps an already selected one is skipped. The result is a list of non-overlapping windows, placed at `a`.

*Trimming (approved, Checkpoint A.1).* Checkpoint A found that the literal search places the selected window up to `floor(L/3)` frames early on ramps longer than 8 frames: the strength saturates at 1.0, ties go to the earliest start, and the sustained fraction 0.75 admits calm frames (300 random ramps of 3 to 30 frames: 216 failed "within 2 frames" or "exactly one"). After selection, each window is trimmed deterministically: leading steps and trailing steps that do not support the transition direction are removed one by one from the outside. A luma step supports the direction if and only if its sign equals the sign of the net change and `|step| > min(2.0, mean_step / 2)`, with `mean_step = |net change| / window length` (the tolerance scales down for slow ramps); a histogram step `k` supports it when `HistDist(a-1, k) > HistDist(a-1, k-1)`. The trimmed window `[a', b')` is kept only if `b' - a'` is from `gradual_min_frames` to `gradual_max_frames` and the sustained test (floors, `gradual_k`, `gradual_sustained_fraction`) still passes with the totals recomputed for `[a', b')`; otherwise the original window is dropped, not weakened. Overlap is re-checked after trimming (a trimmed window frees frames, so skipped lower-ranked windows are not reinstated; only the selected windows are compared). The reported Interval and `length_frames` are those of the trimmed window, and the candidate is placed at `a'`. No threshold is lowered.

*Evaluation result at Checkpoint A.1 (approved).* With the ranking rule, the scaled tolerance and trimming, all 3 to 30 frame scenarios of Requirement 15.29 are exact: start and end error 0, IoU 1.0, no duplicate and no false positive. Known limits: shown with calm regions longer than the ramp, a mean step of about 1.7 or more, and noise of at most +/-0.15 in the tests; histogram trimming is covered by unit tests only; two same-direction ramps 4 to 8 calm frames apart give two candidates. Acceptance thresholds stay unchanged, and any miss is reported by the evaluation and not hidden.

*Signals recorded per candidate.* Every candidate stores `signals = {gray_diff, hist_diff, luma_delta}`, each `{value, relative, strength, passed}`, computed at the candidate's frame (first frame of a flash or gradual window). `hist_diff` holds four `null` fields for a grayscale source. A gradual window adds `luma_total` and `hist_total` in the same form.

*Confidence (Requirement 5.7).* A deterministic function of `strength` and of how many signals passed. With `full = (every available detection signal passed)`:

```
confidence = q( 0.7 * strength,         3)      if not full
confidence = q( min(1, 0.3 + 0.7 * strength), 3) if full
near threshold (strength <= 0.5 + near_threshold_margin): confidence = min(confidence, 0.5)
```

It is non-decreasing in `strength` for a fixed `full`. A candidate that only one of two signals confirms and whose strength is below about 0.714 has confidence below 0.5. If it is not near the threshold, it gets the review item `low_confidence`. The constants are first guesses for the synthetic fixtures; they are recorded in `parameters` through the Parameter_Set only as far as they are parameters (the two constants 0.7 and 0.3 are fixed constants listed under `parameters.fixed`). They are frozen initial defaults, derived from the synthetic fixtures only.

*Grayscale and evidence coverage.* `full` means every AVAILABLE detection signal passed. `coverage = len(signals_available) / 2` (1.0 with colour, 0.5 without) is recorded on each candidate next to `signals_available`, and in `timeline.evidence`. On a grayscale source a candidate confirmed by `gray_diff` alone is `full`, and its Confidence comes from the same formula; no colour contribution is added, subtracted or invented. Consequence: the `low_confidence` review rule (Confidence below 0.5 and not near threshold) cannot fire for a `full` candidate, because `0.3 + 0.7 * 0.5 = 0.65`. The reduced coverage is therefore reported by the coverage fields and by the one document-level review item `colour_signal_unavailable`, not by a lower Confidence.

*Behaviour on near-static videos.* In a video with almost no motion the MAD of a signal can be 0. The relative term then divides by `mad_floor` (0.5 for gray_diff, 0.01 for hist_diff), so `z` stays finite and the absolute floor decides. For example gray_diff with median 0 and a cut of 14 gives `z = 28`, passed; a flicker of 3 stays below the floor of 12. When a MAD is below its floor the baseline records `mad_floor_applied: true` and the review item `weak_baseline` is added (only with at least 2 frames).

*Temporal context.* Flash and fade suppression are rule steps of Decision 5, applied after raw detection, so detection itself stays free of context.

*Sustained-fade rule (task 10.1).* Inside `cuts.detect`, a hard-cut candidate whose frame lies in a gradual window of at least 3 frames, and whose neighbouring steps inside that window also pass the `gray_diff` floor, is one step of a sustained ramp and is dropped.

*Known limitation.* The sustained-fade rule drops these in-ramp hard-cut candidates inside `cuts.detect`, before conflict resolution. They are therefore not listed in `timeline.suppressed_candidates` and do not appear in diagnostics. A later revision may record them as suppressed evidence (for example with reason `in_ramp`) without changing detection.

**Decision 5: Ordered conflict resolution on Normalized_Strength.**

`resolve.resolve(cuts, windows, flashes, fades, params) -> (kept, suppressed)` is a pure function. It sorts all inputs by `(frame, kind)` on entry, so the result does not depend on the order of the input lists. Only Normalized_Strength values in `[0, 1]` are compared; raw scores of different signals are never compared. The five rules run in this fixed order:

`kept_frame` always names the FINAL surviving kept candidate. While the rules run, each suppression records its immediate winner. After rule 5 the function resolves every `kept_frame` by following the winner links (`winner -> its own winner -> ...`) until a candidate in the kept list is reached. A winner is either kept or was itself suppressed by a rule that records a winner, and rules only remove candidates, so the chain is finite; a candidate never wins against one that beat it, so there is no cycle. Flash, fade_context and local_prominence suppressions have no winner and keep `kept_frame` `null`; a winner link never points to such a candidate, because rules 4 and 5 compare only candidates that survived rules 1 to 3.

| Order | Rule | Applies to | Winner / action | Suppressed `reason` | `kept_frame` |
|---|---|---|---|---|---|
| 1 | Flash | every hard cut with frame in `[s, e]` (entry frames and the return frame `e`) and every gradual window overlapping `[s, e]` | flash stays, candidates dropped | `flash` | `null` |
| 2 | Fade context | a hard cut inside a fade interval whose `gray_diff` did not pass; every gradual window inside a fade interval | fade stays, candidates dropped | `fade_context` | `null` |
| 3 | Local prominence (CP-6A.1) | a gray-only hard cut whose attached `prominence` evidence is `rejected` (see below) | candidate dropped | `local_prominence` | `null` |
| 4 | Overlap of hard cut and gradual window | pairs where the hard cut frame lies in `[a, b)` of the window; pairs are processed by descending larger strength, then ascending hard cut frame, then ascending window start, skipping pairs with an already suppressed member | higher strength wins; equal strength: the hard cut wins | `overlap_lower_strength`, `overlap_tie` | frame of the winner |
| 5 | Minimum shot length | repeatedly the closest pair of kept candidates with frame difference below `minimum_shot_frames` (lowest first frame on equal gaps; a window is positioned at `a`) | higher strength wins; equal strength: hard cut over gradual; same kind: lower frame | `min_shot_length` | frame of the winner |

**Fade context interval (task 12.1).** For hard cuts, the interval that rule 2 receives (`hard_fades`) is not the reported fade interval; gradual windows keep the detected fade interval, so a black-to-white crossfade is still a crossfade. `visual.fade_context_interval(luma, node, kind)` extends the detected fade-in to the end of the rising luma run that continues from it, and the detected fade-out back to the start of the falling run that leads into it. A step against the direction of at most `RAMP_TOLERANCE` (2) luma levels is tolerated; the run ends at a larger counter-step, after two consecutive frames that are not a new extreme, or at `FADE_MAX_FRAMES` (30) frames beyond the detected interval. Both constants already exist and are not parameters, so the parameter fingerprint is unchanged. `visual_statistics.fade_in_candidate` and `fade_out_candidate` keep the detected intervals, and rule 2 itself is unchanged (only hard cuts whose `gray_diff` did not pass, and windows inside the interval, are dropped). Known limitation: a genuine colour-only cut inside a fade-from/to-black ramp is suppressed; it stays visible as `fade_context` in `suppressed_candidates`.

**Local-prominence gate (CP-6A.1, Requirement 5.21 and 5.22).** On footage whose content updates on alternating frames (screen recordings at a doubled frame rate), most `gray_diff` values are near 0, the MAD floor replaces the MAD, and the relative test no longer acts; sustained camera, subject or overlay motion then crosses the absolute `gray_diff_floor` repeatedly and the local maximum picks a "cut" every few frames. The gate removes such gray-only candidates when they do not stand out from their own temporal neighbourhood.

- Eligibility: `kind` `hard_cut`, `gray_diff.passed` true, colour available and `hist_diff.passed` false (`cuts.prominence_eligible`). Hard cuts that passed `hist_diff` (including equal-luma colour-only cuts), gradual windows, flashes and grayscale input are never gated.
- Window: `w = max(1, floor(Fraction(str(prominence_window_seconds)) * fps_num / fps_den + 1/2))` (`cuts.prominence_window_frames`): 5 frames at 24 and 25 fps, 6 at 30 and 30000/1001, 10 at 50, 12 at 60 and 60000/1001. Neighbours are `j != i` in `[max(1, i - w), min(n - 1, i + w)]`; frame 0 has no difference and is never a neighbour, and the window is clipped at both ends without padding.
- Active neighbour: `gray_diff(j) >= prominence_active_epsilon`. Supporting neighbour: active and not a frame of the raw hard-cut snapshot (`raw.hard`, before any rule).
- Local baseline: exact `Fraction` median of all active neighbour values (the floor-passing ones included; mean of the two middle values for an even count). Denominator `max(baseline, epsilon)`.
- Decision: the gate applies when `support_count >= prominence_min_support`; it rejects when `gray_diff(i) < prominence_ratio * max(baseline, epsilon)` in exact arithmetic. Equality keeps the cut; without enough support (static context, isolated cut, rapid static-shot montage whose active neighbours are all other candidates) the gate is skipped and the cut is unchanged.
- Why the support guard and not an exclusion: excluding floor-passing neighbours from the baseline underestimates the activity of sustained motion and leaves too few samples (on Reference 001 it keeps 9 false positives and gives one of them a prominence of 8.53, above the weakest eligible true cut at 7.15). Counting only non-candidate active neighbours as support protects rapid static montages, while the median over all active neighbours keeps sustained motion visible. The adversarial case where every update passes the floor is still gated, because the non-maximum updates are supporting.
- Order and placement: `cuts.apply_prominence(gray_diff, raw.hard, params, w)` attaches a frozen `Prominence` record to each eligible candidate from the immutable series and the snapshot, so decisions do not depend on each other or on the input order. `resolve` applies it as rule 3. Flash detection reads only luma and is independent of the hard candidates; rule 1 still runs first, so a candidate on a flash keeps reason `flash`, and rule 2 keeps reason `fade_context`. Rule 3 runs before the overlap rule, so a gated hard cut no longer suppresses a gradual window; such a window can then survive (reported as a gradual transition, never as a hard cut).
- Evidence: every eligible candidate, kept or suppressed, carries `prominence` = `{applied, rejected, value, local_baseline, active_count, support_count, window_frames, ratio_threshold}` (`value` and `local_baseline` 3 decimals, `null` without an active neighbour). `diagnostics.prominence_gate` = `{window_frames, eligible_count, applied_count, skipped_count, rejected_count}`, and `counts.suppressed_by_reason` lists `local_prominence`. The validator already accepts any non-empty reason and extra objects that follow the generic key rules, so ReferenceGrammarV1 keeps its version and structure; documents written before CP-6A.1 stay valid.
- Development evidence (Reference 001, from the CP-6A diagnostics, not independent validation): eligible true cuts 7 with prominence 7.09 to 89.36; false positives 27 with prominence 0.82 to 2.06; with `prominence_min_support` 2, 3 or 4 the rule rejects 26, 26 or 24 false positives and no true cut. Frame 57 stays because only 1 neighbour is supporting.
- Known limitations: a genuine gray-only cut inside sustained motion of comparable gray magnitude is suppressed (visible as `local_prominence`); the same holds for a colour-similar gray-only cut inside a rapid montage whose shots contain motion; grayscale input is not gated.

Rule 5 repeats until no two kept candidates are closer than `minimum_shot_frames`. Because each rule only removes candidates, applying `resolve` again to the kept list suppresses nothing (idempotence). A fade interval means the Fade_Candidate Interval of Requirement 9; a window is "inside" when `[a, b)` lies within it.

Worked example (defaults: `minimum_shot_frames` 4; strengths are Normalized_Strength):

| Raw candidate | Strength | Rule | Outcome |
|---|---|---|---|
| hard cut 40, hard cut 42; flash `[40, 42)` | 0.90, 0.80 | 1 (the return frame 42 lies in `[40, 42]`) | both `flash`, no kept_frame |
| hard cut 6 (hist_diff only, gray not passed) in fade-in `[0, 12)` | 0.70 | 2 | `fade_context` |
| window `[100, 112)`, hard cut 104 | 0.62, 0.62 | 4 (equal) | window `overlap_tie`, kept_frame 104 |
| hard cut 200, hard cut 202 | 0.90, 0.70 | 5 (gap 2 < 4) | 202 `min_shot_length`, kept_frame 200 |
| hard cut 300, window `[301, 305)` | 0.60, 0.60 | 5 (gap 1; equal strength, hard cut wins) | window `min_shot_length`, kept_frame 300 |

Kept after resolution: 104, 200, 300. Applying the function to these three returns them with an empty suppressed list.

Chain example (rule 5 only, `minimum_shot_frames` 4): hard cuts 10, 12 and 15 with strengths 0.4, 0.5 and 0.9. The closest pair is (10, 12) with gap 2: 10 loses to 12 (immediate winner 12). The pair (12, 15) has gap 3: 12 loses to 15. Kept: 15. Final `kept_frame`: 10 gives 15 (through 12) and 12 gives 15. Every non-null `kept_frame` is a frame of the kept list.

**Decision 6: Audio path.** `audio.present` comes from ffprobe. For a file with audio, two reads of the default audio stream are made (`-vn`, no `-map`, the same selection `music.decode_pcm` uses):

1. `-vn -af volumedetect,silencedetect=noise=<silence_threshold_db>dB:d=<min_silence_seconds> -f null -` at `-v info`. The parser reads `mean_volume: <x> dB` and the `silence_start`, `silence_end | silence_duration` values (a trailing silence is closed at end of stream; observed in the earlier design pass). Values are parsed as `Decimal`, then `Fraction`, so no float enters the frame conversion.
2. `music.decode_pcm(path, repo_root)` gives mono 22050 Hz PCM; its duration is `len(pcm) / 22050`.

Non-silent seconds are `audio_duration - sum(silence_duration)`. Rhythm is attempted only when this exceeds 1.0 s (Requirement 8.5). Then `env = onset_envelope(pcm)`, `bpm, conf = estimate_tempo(env)`, `beats = track_beats(env, bpm)`, `accents = mark_accents(beats, env)`.

`estimate_tempo` returns `(120.0, 0.0)` for an envelope shorter than about 305 frames (about 3.5 s) or a flat one (read from `music.py` in the earlier design pass). A tempo of 120 with confidence 0 is a default, not a measurement. The analyzer treats `conf == 0.0` as no tempo: `tempo` is `null`, `beats.frames` is empty, the reason is `insufficient_beats` (resolved decision G, Requirement 8.8).

Beat to frame: envelope frame `k` is at `t_k = (2k + 1) * HOP / (2 * RATE)` seconds (centre of the hop, exact `Fraction`). With `offset = audio_start_time - video_start_time` (`Fraction`, 0 when missing), `frame = timeline.frame_at(t_k + offset)` (half to even). Frames outside `[0, N - 1]` are dropped, not clamped. The list is sorted and de-duplicated. Accents use the same mapping. Pulse variation is `pstdev(beat intervals in seconds) / mean`; above 0.25 the tempo confidence becomes `min(conf, 0.3)` and `unstable_pulse` is raised. Fewer than 4 beats gives `insufficient_beats` (8.8). Beat and accent confidence equal the final tempo confidence, rounded to 3 decimals like every confidence.

Silence intervals (task 11.1): the parsed silences are merged into their union before use (overlapping, touching, duplicated and nested intervals; empty or reversed ones are dropped), so no span is counted twice in `non_silent_seconds` or `total_seconds` and the frame intervals are disjoint and ascending, independent of input order. ffmpeg `silencedetect` itself does not emit overlaps; the merge makes the pure functions total.`n`nAlignment: for each accepted Cut_Candidate frame `c` (hard cuts, and gradual transitions at their first frame), the nearest beat `b` minimizes `abs(b - c)`, ties to the earlier beat, and `offset = b - c`. Statistics: median of `abs(offset)` (mean of the two middle values for an even count), fraction with `abs(offset) <= 1`, fraction with `<= 3`. The block carries the statement "Offsets are correlation evidence between cut frames and estimated beats. They do not prove that cuts were placed on beats." The envelope hop is 11.6 ms, so a systematic offset of 0 to 1 frame is expected; the within-1-frame fraction is the meaningful figure.

**Decision 7: Run directory lifecycle.** The analysis is built in memory and serialized to a string. The contact sheet (if requested) is rendered into a temp file first, and `diagnostics.json` (if requested) is serialized to a string. Only then `mkdir(exist_ok=False)` and `open(..., "x")` write `analysis.json`, then the optional files are moved or written in. A failed analysis writes nothing, so Requirements 14.10, 14.11 and 14.13 hold. If `mkdir` or a write fails, the CLI removes the directory it just created (holding no analysis output) and exits non-zero. A contact sheet failure is a failure of the analysis (`contact_sheet_failed`), because the flag asked for it. `analysis.json` is computed before and independently of the `--diagnostics` flag, so it is byte-identical with or without it.

**Decision 8: Container and corruption classification.** Observed in the earlier design pass: a text file named `x.mp4` and a truncated MP4 without `moov` both fail ffprobe with `moov atom not found`, so the message cannot separate `input_unsupported` from `input_corrupt`. The analyzer reads the first 12 bytes: an ISO-BMFF file has a box type in bytes 4 to 8 from `{ftyp, moov, mdat, free, skip, wide, pnot}`. If ffprobe fails and the sniff matches, the code is `input_corrupt`; if ffprobe fails and the sniff does not match, the code is `input_unsupported`. If ffprobe succeeds, `format_name` must contain `mp4` or `mov`; Matroska reports `matroska,webm` and gives `input_unsupported`.

**Decision 9: `duration` and the 120 s limit.** `source.duration_seconds` is the ffprobe duration of the video stream (container duration when absent). The limit of Requirement 1.7 is checked twice: early on that value (before heavy work) and authoritatively after the frame count is known, as `Fraction(frame_count * fps_den, fps_num) > 120`. Exactly 120 passes because the comparison is exact.

**Decision 10: Parameter_Set, overrides and the frozen baseline.**

`ParameterSet` is a frozen dataclass in `params.py` that holds every threshold, window, step and allowance of Requirement 18. Defaults live in this one place. `from_overrides(mapping)` validates and returns a new instance; `load_params_file(path)` reads a JSON object (the `--params` file; its path is never recorded). The rationale of every default is reasoning about the synthetic fixtures only (flat colours, steps of known size, ramps, flashes, noise at two levels). No default is tuned on the proof-of-concept video or any real reference video before the baseline evaluation (Requirement 17.1).

| Parameter | Default | Unit | Valid range | Meaning and rationale (synthetic fixtures only) |
|---|---|---|---|---|
| `gray_diff_floor` | 12.0 | gray levels | > 0 | absolute floor of Gray_Diff for a hard cut. Fixture cuts between flat colours differ by 40 or more; static-shot noise stays well below 12 |
| `gray_diff_k` | 6.0 | MADs | > 0 | strength over the video's own baseline |
| `gray_diff_mad_floor` | 0.5 | gray levels | > 0 | lower bound of the MAD denominator; keeps `z` finite on static video |
| `hist_diff_floor` | 0.30 | fraction | > 0, <= 1 | 30 percent of the pixels move to other colour bins; a flat colour switch gives 1.0 |
| `hist_diff_k` | 6.0 | MADs | > 0 | as `gray_diff_k` |
| `hist_diff_mad_floor` | 0.01 | fraction | > 0 | as `gray_diff_mad_floor` |
| `luma_delta_floor` | 25.0 | gray levels | > 0 | normalization of the supporting `luma_delta` strength |
| `luma_delta_mad_floor` | 0.5 | gray levels | > 0 | MAD floor of the `luma_delta` diagnostics baseline only (same value as `gray_diff_mad_floor`, so that baseline is unchanged). `luma_delta` stays supporting evidence with no relative acceptance criterion, and no detection threshold changes |
| `gradual_luma_floor` | 30.0 | gray levels | > 0 | smallest total luma change of a sustained window |
| `gradual_hist_floor` | 0.35 | fraction | > 0, <= 1 | smallest total histogram change of a sustained window |
| `gradual_k` | 3.0 | MADs | > 0 | per-frame mean change over baseline; lower than the `*_k` values because a dissolve spreads its change |
| `gradual_sustained_fraction` | 0.75 | fraction | 0 to 1 | share of steps that must move with the total change |
| `gradual_min_frames`, `gradual_max_frames` | 2, 30 | frames | 2 <= min <= max <= 30 | window length of Requirement 5.8; the upper bound keeps Requirement 13.4 valid |
| `local_maximum_window` | 2 | frames | >= 1 | half-width of the local maximum of `S` |
| `minimum_shot_frames` | 4 | frames | >= 1 | Minimum_Shot_Frames |
| `flash_max_frames` | 3 | frames | 1 to 10 | longest flash |
| `flash_min_rise` | 25.0 | gray levels | > 0 | luma rise above the pre-flash level |
| `flash_return_tolerance` | 10.0 | gray levels | > 0 | allowed luma difference to the pre-flash level after the flash |
| `flash_hist_return` | 0.15 | fraction | 0 to 1 | allowed histogram distance to the pre-flash frame after the flash |
| `near_threshold_margin` | 0.1 | strength | 0 to 0.5 | band above strength 0.5 that counts as near threshold |
| `delta_allowance_ticks`, `drift_allowance_ticks` | 1, 2 | ticks | >= 1 | Requirement 3.5 |
| `silence_threshold_db` | -50 | dB | -90 to 0 | silence level |
| `min_silence_seconds` | 0.1 | seconds | > 0 | shortest silence |
| `prominence_window_seconds` | 0.2 | seconds | > 0, <= 1 | half-width of the local-prominence window (CP-6A.1); converted per frame rate with round half up, at least 1 frame |
| `prominence_ratio` | 3.0 | ratio | >= 1 | a gated gray-only cut must reach this multiple of the local baseline |
| `prominence_active_epsilon` | 0.5 | gray levels | > 0 | smallest `gray_diff` that counts as an active neighbour; also the denominator floor |
| `prominence_min_support` | 3 | neighbours | >= 1 | supporting neighbours (active, not raw hard candidates) needed before the gate applies |

Floats accept ints but not booleans; integer parameters reject floats. An invalid name, type or range raises `ParameterError`, a subclass of `ReferenceAnalysisError` with the fixed code `invalid_parameters`, the attribute `.name` (the parameter) and `details = {"parameter": name}`, before the input is read. The CLI prints `invalid_parameters` and the parameter name to stderr and exits with status 2 (the refusal status; analysis errors exit 1) (Requirements 1.15 and 18.3). The table above and the confidence constants are frozen initial defaults, and the valid ranges are approved for V1.

Fixed constants, not overridable and listed in `parameters.fixed`: downscale width 160, histogram layout 4x4x4, gray weights 77/150/29, brightness sample step 5, brightness-change threshold 25, fade black level 16, fade length 3 to 30, ramp tolerance 2, timing fractions 0.20 and 0.80, shot histogram edges, music analysis minima (1.0 s, 4 beats, 0.25 pulse variation), confidence constants 0.7 and 0.3.

`parameters` records the complete Parameter_Set, the sorted list `overrides` of names that differ from the defaults, and `fingerprint`, the SHA-256 hex digest of the canonical serialization (the Grammar_Serializer rules) of the Parameter_Set in use. `params.DEFAULT_FINGERPRINT` is the fingerprint of the defaults, written into the code as a literal at the moment the defaults are frozen. A test asserts that `fingerprint(ParameterSet())` equals the literal. Adding `luma_delta_mad_floor` changes the canonical serialization of the Parameter_Set, so `DEFAULT_FINGERPRINT` changes: task 8.2 computes the new literal from the code and records it. `poc_result.md` records both; a baseline run has `overrides = []` and the two are equal. CP-6A.1 adds the four `prominence_*` parameters, so the literal changes again, from `277d6bbe…c5f42b` to `ecd4bd669e9740d1ec0abb4bbc1d0affc4b41c5aff2eae207655f0df1df0a694`.

Sequence that keeps the baseline honest (Requirement 17): (1) implement and freeze the defaults using the synthetic fixtures only; (2) record `DEFAULT_FINGERPRINT`; (3) run the baseline evaluation on the fixture suite; (4) run the proof-of-concept video once with the defaults; (5) record both in `poc_result.md`; (6) any tuning is a separate later change that reports the baseline and the tuned results side by side.

## Components and Interfaces

All signatures use `from __future__ import annotations`. Documents are plain `dict`/`list` trees of JSON types; `Fraction` and `Decimal` appear only inside computations.

### params.py

```python
@dataclass(frozen=True)
class ParameterSet:
    gray_diff_floor: float = 12.0; gray_diff_k: float = 6.0; gray_diff_mad_floor: float = 0.5
    hist_diff_floor: float = 0.30; hist_diff_k: float = 6.0; hist_diff_mad_floor: float = 0.01
    luma_delta_floor: float = 25.0; luma_delta_mad_floor: float = 0.5
    gradual_luma_floor: float = 30.0; gradual_hist_floor: float = 0.35; gradual_k: float = 3.0
    gradual_sustained_fraction: float = 0.75; gradual_min_frames: int = 2; gradual_max_frames: int = 30
    local_maximum_window: int = 2; minimum_shot_frames: int = 4
    flash_max_frames: int = 3; flash_min_rise: float = 25.0
    flash_return_tolerance: float = 10.0; flash_hist_return: float = 0.15
    near_threshold_margin: float = 0.1
    delta_allowance_ticks: int = 1; drift_allowance_ticks: int = 2
    silence_threshold_db: float = -50.0; min_silence_seconds: float = 0.1
    prominence_window_seconds: float = 0.2; prominence_ratio: float = 3.0      # CP-6A.1
    prominence_active_epsilon: float = 0.5; prominence_min_support: int = 3

class ParameterError(ReferenceAnalysisError):     # code == "invalid_parameters"; .name; details {"parameter": name}
    def __init__(self, name: str, message: str): ...

def from_overrides(overrides: Mapping[str, object]) -> ParameterSet     # unknown name, type or range -> ParameterError
def load_params_file(path: Path) -> ParameterSet                        # unreadable or not an object -> ParameterError
def to_json(p: ParameterSet) -> dict
def overrides_of(p: ParameterSet) -> list[str]                          # sorted names that differ from the defaults
def fingerprint(p: ParameterSet) -> str                                 # sha256 hex of the canonical serialization
DEFAULT_FINGERPRINT: str                                                # literal, set when the defaults are frozen
```

### timebase.py

```python
Interval = tuple[int, int]                                               # half-open [start_frame, end_frame)

def q(x, ndigits: int) -> float: ...
class FrameTimeline(Protocol): ...                                       # Decision 3
class CfrTimeline: ...                                                   # the only implementation
def frame_seconds(timeline: FrameTimeline, frame: int) -> float          # q(time_of(frame), 6)
def seconds_to_frame(timeline: FrameTimeline, seconds: Fraction) -> int  # frame_at, no clamp
def plan_frames_from_source(n: int, timeline: CfrTimeline) -> int:
    """round_half_up(n * 30 * den / num), at least 1. A documentation and test helper, not an adapter."""
def interval_json(timeline: FrameTimeline, start: int, end: int) -> dict # start_frame, end_frame, start_seconds, end_seconds
```

`round_half_up(x) = floor(x + 1/2)` in `Fraction`. Each shot is rounded by at most 0.5 frame, or raised to 1 (at most +0.75 for a 120 fps source), so the sum of mapped shot durations differs from the mapped total by at most the shot count (Requirement 13.2).

### probe.py

```python
@dataclass(frozen=True)
class SourceInfo:
    asset_id: str; width: int; height: int; rotation: int; pixel_format: str
    fps: Fraction; r_frame_rate: str; avg_frame_rate: str; time_base: Fraction
    container: str; duration_seconds: Fraction; declared_frames: int | None
    has_audio: bool; video_start: Fraction; audio_start: Fraction | None

@dataclass(frozen=True)
class TimingResult:
    rate_class: str                          # "cfr" | "vfr" | "indeterminate"
    frame_count: int
    min_delta_s: Fraction | None; max_delta_s: Fraction | None
    max_delta_deviation_s: Fraction | None; max_drift_s: Fraction | None
    delta_allowance_s: Fraction; drift_allowance_s: Fraction; nominal_s: Fraction
    rates_agree: bool | None                 # r_frame_rate vs avg_frame_rate within 1 percent; evidence only

def classify_timing(ticks: Sequence[int] | None, time_base: Fraction, nominal: Fraction,
                    delta_ticks: int, drift_ticks: int) -> TimingResult             # pure
def nominal_rate(r_frame_rate: str | None, avg_frame_rate: str | None) -> Fraction
    """pure: reduced r_frame_rate; avg_frame_rate only when r is missing, 0/0 or unparsable;
    both unusable -> ReferenceAnalysisError('input_unsupported', names 'timebase')"""
def scrub(text: str, path: Path) -> str                                  # path variants and file name -> "<input>"
def check_input(path: Path) -> None                                      # input_missing, input_empty
def inspect(path: Path, params: ParameterSet, tools: Tools) -> SourceInfo
def frame_timing(path: Path, info: SourceInfo, params: ParameterSet, tools: Tools) -> tuple[TimingResult, CfrTimeline]
def video_rotation(stream: dict) -> int                                  # raises input_unsupported naming source.rotation
```

`frame_timing` raises `input_vfr` (with the evidence of Requirement 3.9) when `classify_timing` returns `vfr`. `inspect` order: sniff and probe (Decision 8), video stream present, container, rotation, early duration check, then `inventory.source_decode_check(path, False)`; any returned error gives `input_corrupt` with the classified lines (scrubbed). Rotation reads `side_data_list[].rotation` (counter-clockwise positive in ffprobe, so clockwise is `-value`) or the legacy `rotate` tag and requires a multiple of 90. A video with zero decodable frames is `input_corrupt`. `Tools` is a frozen record `{ffmpeg: str, ffprobe: str}` of resolved executable paths.

### signals.py

```python
@dataclass(frozen=True)
class FrameSignals:
    luma: list[float]               # mean gray 0..255, q(.,3), one per frame
    gray_diff: list[float]          # mean abs gray difference to previous frame, q(.,3), [0] == 0.0
    hist_diff: list[float] | None   # total variation 0..1, q(.,3), [0] == 0.0; None for a grayscale source
    hist: list[array] | None        # per-frame 64-bin counts (array('H')); None for a grayscale source
    width: int; height: int         # scaled size
    filter_graph: str

def scaled_height(width: int, height: int) -> int
def gray_plane(frame: bytes) -> bytes                                    # pure, Decision 2
def histogram64(frame: bytes) -> array                                   # pure, Decision 2
def gray_diff(a: bytes, b: bytes) -> Fraction                            # pure: mean abs difference of two gray planes
def hist_distance(a: array, b: array, n_pixels: int) -> Fraction         # pure: sum|a-b| / (2 n)
def extract(path: Path, info: SourceInfo, expected_frames: int, tools: Tools, timeout: float = 600) -> FrameSignals
```

`extract` raises `signal_mismatch` (both counts in the message) when the frames read differ from `expected_frames`, and `input_corrupt` (with the classification of the stderr file) when FFmpeg exits non-zero, a trailing partial frame is read, or a value is not finite. The rounding of Requirement 4.8 happens once, here. The pure functions take raw `bytes`, so Property 25 runs without FFmpeg.

### cuts.py

```python
@dataclass(frozen=True)
class Baseline:
    median: float; mad: float; mad_floor: float; mad_floor_applied: bool

@dataclass(frozen=True)
class SignalEntry:
    value: float | None; relative: float | None; strength: float | None; passed: bool | None

@dataclass(frozen=True)
class Candidate:
    frame: int; kind: str                    # "hard_cut" | "gradual_transition"
    strength: float; confidence: float
    signals: dict[str, SignalEntry]          # gray_diff, hist_diff, luma_delta (+ luma_total, hist_total for gradual)
    interval: Interval | None                # gradual only: [a, b)

@dataclass(frozen=True)
class Flash:
    interval: Interval; strength: float; confidence: float; signals: dict[str, SignalEntry]

@dataclass(frozen=True)
class RawDetection:
    hard: list[Candidate]; gradual: list[Candidate]; flashes: list[Flash]
    baselines: dict[str, Baseline]; strengths: list[float]       # S(i)
    pass_flags: dict[str, list[bool]]                            # per signal, for diagnostics

def baseline(series: Sequence[float], mad_floor: float) -> Baseline
def relative(v: float, b: Baseline) -> float                     # z
def normalized_strength(v: float, z: float, floor: float, k: float) -> float   # in [0, 1]
def detect(sig: FrameSignals, params: ParameterSet) -> RawDetection            # pure given the series
def confidence(strength: float, full: bool, near_threshold_margin: float) -> float
```

`detect` reads no file and has no hidden state, so it is tested on synthetic series and synthetic histograms.

### resolve.py

```python
@dataclass(frozen=True)
class Suppressed:
    frame: int; interval: Interval | None; kind: str; strength: float
    signals: dict[str, SignalEntry]; reason: str      # flash | fade_context | local_prominence | overlap_lower_strength | overlap_tie | min_shot_length
    kept_frame: int | None
    prominence: Prominence | None = None              # CP-6A.1 evidence, copied from the candidate

def resolve(hard: Sequence[Candidate], gradual: Sequence[Candidate], flashes: Sequence[Flash],
            fades: Sequence[Interval], params: ParameterSet) -> tuple[list[Candidate], list[Suppressed]]
```

CP-6A.1 additions in `cuts.py` (pure): `Prominence(applied, rejected, value, local_baseline, active_count, support_count, window_frames, ratio_threshold)`, the optional field `Candidate.prominence` (default `None`), `prominence_window_frames(fps_num, fps_den, seconds) -> int`, `prominence_eligible(candidate) -> bool` and `apply_prominence(gray_diff, hard, params, window) -> list[Candidate]`. `pipeline.analyze` calls `apply_prominence` between `detect` and `resolve` and passes the result to `diagnostics.build(..., gated=, window=)`. Without attached evidence `resolve` behaves exactly as before.

Rules and tie-breaking are those of Decision 5. The function sorts its inputs on entry, uses only `strength`, `frame` and `kind`, and returns the kept list ordered by frame.

### timeline.py

```python
@dataclass(frozen=True)
class Shot:
    start_frame: int; end_frame: int; closing_boundary: str     # hard_cut | gradual_transition | video_end

def build_shots(cuts: Sequence[tuple[int, str]], frame_count: int) -> list[Shot]
def timing_segments(shot_starts: Sequence[int], frame_count: int) -> tuple[list[tuple[str, Interval]], str | None]
def pace(durations: Sequence[int], cut_count: int, interval_frames: int, timeline: CfrTimeline,
         min_candidate_confidence: float | None) -> dict
def histogram(durations: Sequence[int]) -> list[dict]           # fixed edges [1,4,8,15,30,60,120,240]
```

`timing_segments` uses integer arithmetic only: `lo = (n + 4) // 5` (`ceil(0.20 n)`) and `hi = (4 * n) // 5` (`floor(0.80 n)`). The opening ends at the smallest shot start `>= lo` (frame 0 excluded); the closing starts at the largest shot start `<= hi`. If either does not exist or `opening_end >= closing_start`, the fallback is `(lo, hi)` with reason `single_shot` (one shot) or `no_distinct_boundaries`. For `n = 1` only `opening [0,1)` is reported; for `n = 2`, `opening [0,1)` and `closing [1,2)`; both carry `too_short` (Requirement 6.6). For `n >= 3` the fallback segments are non-empty because `1 <= lo < hi < n`.

`pace` returns the whole-video or segment statistics. `cuts_per_second` is `q(Fraction(cut_count * fps_num, interval_frames * fps_den), 4)`. Mean and median are exact `Fraction`s rounded once; the population standard deviation is `math.sqrt` of the exact variance, then `q`. An empty segment yields `null` statistics (Requirement 7.4).

### visual.py

```python
def brightness_samples(luma: Sequence[float], step: int = 5) -> list[dict]     # frame, luma; every frame when N < 5
def overall(luma: Sequence[float]) -> dict                                     # mean, min, max, population stddev
def brightness_changes(luma: Sequence[float], threshold: float = 25.0) -> list[dict]
def fade_in(luma: Sequence[float]) -> dict | None
def fade_out(luma: Sequence[float]) -> dict | None
def shot_luma(luma: Sequence[float], shots: Sequence[Shot]) -> list[dict]      # start_frame, mean_luma
```

Fade rules are those of Requirements 9.4 and 9.5 (black level 16, length 3 to 30, ramp tolerance 2). Fade confidence is `min(1, 0.4 + rise / 160)`, with `rise` the luma gain from frame 0 to frame `min(N + 3, last)` for a fade-in (mirrored for a fade-out). Fades are computed before conflict resolution because rule 2 needs their intervals.

### audio.py

```python
@dataclass(frozen=True)
class AudioMeasure:
    present: bool; mean_volume_db: float | None
    duration_s: Fraction | None; silence: list[tuple[Fraction, Fraction]]      # seconds, from silencedetect
    start_offset_s: Fraction | None

def measure(path: Path, info: SourceInfo, repo_root: Path, params: ParameterSet, tools: Tools) -> tuple[AudioMeasure, array] | None
def silence_intervals(silence, timeline: FrameTimeline, frame_count: int) -> dict
def rhythm(pcm, timeline: FrameTimeline, frame_count: int, offset_s: Fraction) -> dict
def beat_frames(times: Sequence[Fraction], timeline: FrameTimeline, frame_count: int) -> list[int]
def alignment(cut_frames: Sequence[int], beats: Sequence[int]) -> dict
```

`silence_intervals` converts each silence to a half-open frame interval with `timeline.frame_at`, clamps to `[0, N]`, drops intervals that become empty, marks the first `leading` when it starts at frame 0 and the last `trailing` when it ends at `N`. Any FFmpeg or parse failure inside `measure` and `rhythm` is caught as `EditingError` and becomes `audio_analysis_failed` (Requirement 8.4).

### diagnostics.py

```python
def build(raw: RawDetection, kept: Sequence[Candidate], suppressed: Sequence[Suppressed],
          flashes: Sequence[Flash], sig: FrameSignals, params: ParameterSet, timeline: FrameTimeline) -> dict
def near_misses(sig: FrameSignals, raw: RawDetection, params: ParameterSet, limit: int = 10) -> list[dict]
def series_text(sig: FrameSignals) -> str          # diagnostics.json text (ReferenceDiagnosticsV1)
```

`near_misses` selects frames `i >= 1` with `S(i) > 0` that are local maxima of `S` (window `local_maximum_window`) where neither detection signal passed. It rounds `S` to the serialized `strength` (4 decimals) first, orders the entries by descending serialized `strength` then ascending frame, and keeps at most 10, so the written order always satisfies the validator (ordering by the unrounded value could write two entries whose rounded strengths are equal in the wrong frame order). The `luma_delta` baseline in `diagnostics.baseline` uses `luma_delta_mad_floor`. The reason comes from the signal with the highest Normalized_Strength (`gray_diff` on a tie): `below_absolute_floor` when its `v < floor` and `z >= k`, `below_relative_threshold` when `v >= floor` and `z < k`, `below_both` otherwise. `series_text` writes `schema` `ReferenceDiagnosticsV1`, `version` 1, `frame_count` and `series` `{luma, gray_diff, hist_diff}` with sorted keys, one line per array and a final newline; `hist_diff` entries are `null` for a grayscale source. The validator never reads it. The suppressed and flash lists live in `timeline` (Requirement 12.1); `diagnostics.counts` repeats only their counts.

### evaluate.py

```python
@dataclass(frozen=True)
class Evaluation:
    tp: int; fp: int; fn: int
    recall: float | None; precision: float | None
    mean_abs_offset: float | None; median_abs_offset: float | None; max_abs_offset: int | None
    signed_mean_offset: float | None                    # detected minus marked
    pairs: list[tuple[int, int]]                         # (marked, detected), ascending marked

def match_cuts(marked: Sequence[int], detected: Sequence[int], tolerance: int = 2) -> Evaluation
def match_intervals(marked: Sequence[Interval] | None, detected: Sequence[Interval], tolerance: int = 2) -> dict | None
def evaluate_flashes(marked: Sequence[Interval] | None, flashes: Sequence[Interval],
                     cut_frames: Sequence[int]) -> dict | None
```

`match_cuts` raises `ValueError` naming the list when `marked` is not a strictly ascending list of non-negative integers. It lists every pair with `|marked - detected| <= tolerance`, orders the pairs by ascending absolute difference, then ascending marked frame, then ascending detected frame, and accepts a pair when neither value is already matched. Recall is `tp / (tp + fn)` and precision `tp / (tp + fp)`, `null` on a zero denominator, rounded to 4 decimals; offsets are `null` without a matched pair. `match_intervals` applies the same rule to intervals (a pair is allowed when both ends are within the tolerance; its distance is the sum of the two end differences) and serves marked gradual transitions and fades (fades compared per `kind`). `evaluate_flashes` counts a marked flash correct when a Flash_Candidate shares at least one frame with it and no accepted cut has a frame from `start_frame` through `end_frame` inclusive. A category the user did not mark (`None`) gives `None`. The detected values passed to `match_cuts` are the frames of accepted `hard_cut` candidates.

### grammar.py

```python
class ReferenceAnalysisError(EditingError):
    def __init__(self, code: str, message: str, details: dict | None = None): ...   # .code, .details

class GrammarError(EditingError):
    def __init__(self, field: str, message: str): ...                                # .field (dotted path)

def provenance(cls: str, method: str, **parameters) -> dict
def build(parts: AnalysisParts) -> dict
def review_items(parts: AnalysisParts) -> list[dict]     # the complete trigger list of Requirement 11.5
def resolve_path(doc: dict, path: str) -> bool            # True when the dotted path with [n] indices exists in doc
def validate(doc: dict) -> None                          # raises GrammarError naming the field path; never mutates doc
def serialize(doc: dict) -> str                          # canonical text
def parse(text: str) -> dict                             # json.loads with parse_constant rejecting NaN and Infinity
```

`serialize` applies `q` with the decimals of the rounding table (chosen by key name), then `json.dumps(sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"`, UTF-8 without BOM, written with `newline="\n"`.

`validate` checks, each with a dotted path such as `timeline.shots[2].end_frame`:

- exactly the 15 top-level keys of Requirement 12.1 (any other key is named); `schema` and `version` (`type(v) is int`, so `True` fails);
- types, ranges (Frame_Index 0 to `frame_count`, `confidence` and `strength` 0 to 1, `hist_diff` 0 to 1, counts and durations at least 0, `fps_num` and `fps_den` at least 1) and non-finite numbers;
- `end_frame > start_frame`; shots contiguous from 0 to `frame_count`; segments contiguous and summing to `frame_count`;
- Candidate_Section shape (Requirement 10), and no entries with `unsupported_in_v1`;
- every Cut_Candidate, Flash_Candidate and Suppressed_Candidate has `signals` and a `strength` in 0 to 1, and for `gray_diff` and `hist_diff` the value of `passed` equals `strength >= 0.5` (Requirement 12.15); a gradual `length_frames` is 2 to 30;
- every Cut_Candidate and Flash_Candidate: `coverage` equals `len(signals_available) / 2`, every signal in `signals_available` has non-`null` `signals` entries, and `visual_statistics.colour.available` agrees with `hist_diff` being in `signals_available` (Requirement 12.19);
- Provenance presence and class; a key named exactly `confidence` only where the effective class (nearest enclosing `provenance`) is `heuristic`, with a value 0 to 1, the top-level section `confidence` being the only exempt key;
- an `evidence` object only on a value whose effective class is `derived`, and never containing a key named exactly `confidence` (Requirement 12.17);
- `diagnostics.near_misses` has at most 10 entries, sorted by descending `strength` then ascending `frame`; no key named `series` inside `diagnostics`; `diagnostics.parameter_fingerprint` equals `parameters.fingerprint` (Requirement 12.16);
- every `review.items[i].field` is a string that resolves to an existing key path in the same document (`resolve_path(doc, path)`: dotted keys, `[n]` zero-based list indices, key must be present, a `null` value counts as present); an unresolved path raises `GrammarError` with field `review.items[i].field` (Requirement 12.18);
- no absolute path (same regex as `music._ABS_PATH_RE`: `(^|[\s"'(=])([A-Za-z]:[\\/]|[\\/]{1,2}[^\s\\/])`) and no token ending in a media extension, case-insensitive.

### pipeline.py

```python
REPO_ROOT = Path(__file__).resolve().parents[3]

def resolve_input(path: str, repo_root: Path) -> Path             # resolve(); is_relative_to(repo/test-media/references); not the directory itself
def resolve_output_dir(path: str, repo_root: Path) -> Path        # resolve(); parent == repo/outputs/reference-analysis; must not exist
def find_tools(lookup: Callable[[str], str] = qa._tool) -> Tools  # failure -> ReferenceAnalysisError("tool_missing", names the tool)
def select_contact_frames(doc: dict, limit: int = 24) -> list[int]    # pure
def analyze_reference(path: Path, repo_root: Path = REPO_ROOT, params: ParameterSet = ParameterSet(),
                      contact_sheet: bool = False, diagnostics: bool = False,
                      tool_lookup: Callable[[str], str] = qa._tool) -> AnalysisResult
def main(argv: list[str] | None = None) -> int

@dataclass(frozen=True)
class AnalysisResult:
    document: dict; text: str; summary: dict
    contact_sheet_tmp: Path | None; diagnostics_text: str | None
```

`resolve_output_dir` requires the resolved parent to equal `(repo_root / "outputs" / "reference-analysis").resolve()`. That one check rejects an existing run, a path outside the root, a path nested inside a previous run and every other `outputs/` folder. `repo_root` is a parameter so tests use a temporary root. `tool_lookup` is the injection point for the `tool_missing` test (Requirement 15.12): `find_tools` resolves `ffmpeg` and `ffprobe` through it first, and the resolved paths in `Tools` are used for the package's own subprocess calls. The reused `qa.run_ffmpeg` and `qa.probe` resolve tools again through `qa._tool` (Technical debt).

CLI: `python -m backend.editing.reference --input <mp4> --output-dir <dir> [--params <json>] [--contact-sheet] [--diagnostics]`. Exit codes: 0 success, 1 analysis error (code on stderr), 2 refusal by a path guard, invalid parameters or usage (message names `--input`, `--output-dir` or `--params`). Success prints five lines to stdout (Source_Asset_ID, decoded frames, shots, frame-rate class, review items). All printed text passes through `scrub`; an error prints its code only, except `invalid_parameters`, which also prints the offending parameter name. Check order: path guards and `--params` first (all exit 2, nothing read), then the input checks in the order of Requirement 1.14.

`select_contact_frames(doc)`: one frame per Flash_Candidate (first frame of its interval, ascending, at most 24); then the accepted cuts in descending `strength` (ties ascending frame) until 24 frames are reached; the result is returned in ascending frame order. The image is a human aid and is not part of the grammar. `qa.contact_sheet` tiles `Nx1`, which is why the cap is 24.

## Data Models

### Rounding convention (single rule)

One helper, `q(x, n)`: round-half-even applied to the exact value (`round(Fraction(x), n)`). It is applied once at the point of storage and once more by the serializer (idempotent).

| Value | Decimals |
|---|---|
| seconds (`*_seconds`) | 6 |
| luma, Gray_Diff, Hist_Diff, Luma_Delta, Baseline statistics, signal `value` | 3 |
| `confidence` everywhere (cuts, flashes, fades, tempo, beats, accents) | 3 |
| Normalized_Strength (`strength`), Relative_Strength (`relative`), aspect ratio, pace statistics, fractions and ratios (alignment, `cuts_per_second`) | 4 |
| `mean_volume_db` | 1 |
| `bpm` | 2 |

The earlier 2-decimal exception for audio confidence is removed.

### Provenance classes, confidence and evidence

| Class | Meaning | Examples | May carry |
|---|---|---|---|
| `measured` | direct observation by ffprobe or decoded per-frame statistics | source facts, frame signals, volume, silence, brightness samples | no `confidence`, no `evidence` |
| `derived` | deterministic calculation from measured values (and, where noted, from heuristic values) | shots, timing segments, pace, baselines, aspect ratio, alignment, timebase evidence | no `confidence`; an `evidence` object when it rests on heuristic values or needs coverage counts |
| `heuristic` | uncertain interpretation | cut, flash and fade candidates, tempo, beats, accents, suppressed candidates | `confidence` (0 to 1, 3 decimals); no `evidence` |

The class of a value is the class of its nearest enclosing `provenance`. `evidence` is a distinct field name, validated apart from `confidence`; it holds counts, coverage and, where useful, `min_candidate_confidence` (a number whose key is not `confidence`). Evidence appears on `timeline` (`cut_count`, `min_candidate_confidence`), each pace entry (`cut_count`, `min_candidate_confidence`, `interval_frames`), `audio_rhythm.beat_cut_alignment` (`cut_count`, `beat_count`, `tempo_confidence`) and `timebase.evidence`. The earlier `min_cut_confidence` field of pace and the earlier decision about pace confidence are gone: pace is `derived`, has no confidence and carries `evidence.min_candidate_confidence`. The top-level `confidence` section is a derived summary with no key named `confidence` inside. Suppressed candidates are `heuristic` and carry `strength` and `signals` but no `confidence`.

### ReferenceGrammarV1 field list

A section-level `provenance` applies to every value in the section unless a nested object carries its own. Provenance is always `{class, method, parameters}`. Frames are integers; `*_seconds` are floats with 6 decimals. A document has exactly 15 top-level keys.

```
schema "ReferenceGrammarV1", version 1
source                    provenance M (ffprobe)
  asset_id                str "paris-video-<10 hex>", role "reference"
  duration_seconds        float, video stream duration
  frame_count             int >= 1, decoded frames (ffprobe frame list)
  declared_frame_count    int | null, stream nb_frames
  width, height, rotation int px after rotation; rotation in {0, 90, 180, 270}
  pixel_format            str, ffprobe name
  aspect_ratio            provenance D: num, den (reduced, gcd 1), value (4 decimals)
timebase                  provenance M
  fps_num, fps_den        int >= 1, reduced nominal rate (r_frame_rate; avg_frame_rate only as fallback)
  frame_rate_class        "cfr" | "indeterminate"  (a "vfr" input never reaches a document)
  evidence                provenance D: frames_checked, min_delta_seconds, max_delta_seconds, nominal_frame_seconds,
                          quantization_tick_seconds, max_delta_deviation_seconds, max_drift_seconds,
                          delta_allowance_seconds, drift_allowance_seconds, r_frame_rate "30/1",
                          avg_frame_rate "30/1", rates_agree bool | null, time_base "1/15360"
  decoded_duration_seconds  float D = frame_count * fps_den / fps_num
  plan_mapping            provenance D: target_fps 30, formula "round_half_up(n * 30 * fps_den / fps_num)",
                          min_frames 1, max_sum_error_frames "shot_count"
timeline                  provenance D, evidence {cut_count, min_candidate_confidence, signals_available, coverage}
  shots[]                 start_frame, end_frame, duration_frames, duration_seconds,
                          closing_boundary "hard_cut" | "gradual_transition" | "video_end"
  cut_candidates[]        provenance H per item: frame, time_seconds, kind, strength 0..1, signals, confidence,
                          signals_available, coverage (0.5 | 1.0),
                          interval (gradual) | null, length_frames 2..30 (gradual) | null
  flash_candidates[]      provenance H per item: interval, strength, signals, confidence, signals_available, coverage
  suppressed_candidates[] provenance H per item, no confidence: frame, interval | null, kind, strength, signals,
                          reason, kept_frame | null
  timing_segments         provenance D, parameters {opening_fraction 0.2, closing_start_fraction 0.8}
    reason                null | "single_shot" | "no_distinct_boundaries" | "too_short"
    segments[]            name "opening" | "middle" | "closing", start_frame, end_frame, start_seconds, end_seconds
shot_rhythm               provenance D
  pace                    whole, opening, middle, closing (present segments only), each: cut_count, shot_count,
                          cuts_per_second, mean_frames, median_frames, min_frames, max_frames, stddev_frames,
                          evidence {cut_count, min_candidate_confidence, interval_frames}
  duration_histogram      bin_edges [1,4,8,15,30,60,120,240], bins[] {from, to (null for the last), count}
audio_rhythm              provenance M (ffprobe, volumedetect, silencedetect)
  present                 bool
  start_offset_seconds    float | null
  mean_volume_db          float, 1 decimal | null
  silence                 null | threshold_db, min_duration_seconds, intervals[] {start_frame, end_frame},
                          leading, trailing (interval | null), total_frames, total_seconds, non_silent_seconds
  tempo                   null | provenance H: bpm (2 decimals), confidence (3), approximate true, pulse_variation
  beats                   provenance H: frames [int, ascending, unique], confidence (3) | null, approximate true,
                          reason null | str
  accents                 provenance H: frames [...], confidence | null, approximate true, reason null | str
  beat_cut_alignment      provenance D, evidence {cut_count, beat_count, tempo_confidence}:
                          status "available" | "unavailable"; reason null | "no_audio" | "audio_analysis_failed" |
                          "insufficient_audio" | "insufficient_beats" | "no_cuts"; statement;
                          offsets[] {cut_frame, beat_frame, offset_frames};
                          median_abs_offset_frames, within_1_frame, within_3_frames (null when unavailable)
visual_statistics         provenance M
  brightness_samples      step_frames 5, samples[] {frame, luma}
  overall                 mean, min, max, stddev (luma 0..255, 3 decimals)
  brightness_changes      provenance D: threshold 25, items[] {frame, delta}
  fade_in_candidate, fade_out_candidate   null | {interval, confidence, provenance H}
  shot_luma[]             start_frame, mean_luma
  colour                  {available bool, reason null | "grayscale_pixel_format", coverage 1.0 | 0.5}
typography_candidates     provenance H; status "unsupported_in_v1", entries [], reason (1..200 chars)
effect_candidates         provenance H; same shape
confidence                provenance D, summary only: cuts {count, lowest_cut_confidence | null,
                          median_cut_confidence | null}, flash_count, fade_count, tempo_confidence | null,
                          low_confidence_count
review                    required bool, items[] {field, reason}; sorted by (field path with numeric indices, reason)
diagnostics               provenance D; size independent of the frame count (Requirement 19)
  baseline                gray_diff, hist_diff (omitted without colour), luma_delta, each: median, mad, mad_floor,
                          mad_floor_applied, p50, p90, p99 (nearest rank on the rounded series), max
  threshold_counts        gray_diff, hist_diff: above_floor, above_relative, above_both, rejected_not_local_max
  near_misses[]           at most 10: frame, time_seconds, strength, signals,
                          reason (below_absolute_floor | below_relative_threshold | below_both)
  counts                  cuts_by_kind {hard_cut, gradual_transition}, flash_count, suppressed_by_reason {...}
  parameter_fingerprint   str, equals parameters.fingerprint
parameters                analyzer_version "reference-analysis/1.1.0", ffmpeg_version (first token after "version"),
                          parameter_set (the complete ParameterSet), overrides [sorted names], fingerprint (sha256 hex),
                          frame_signals {provenance M, filter_graph, width 160, frame_count,
                                         gray "bt601 integer weights 77/150/29",
                                         histogram "rgb 4x4x4, 64 bins, r>>6 g>>6 b>>6",
                                         histogram_distance "total variation, half L1 of normalized counts"},
                          fixed {constants of Decision 10}, decimals (the rounding table)
limitations               list of str: no semantic scene recognition, no font recognition, no object detection,
                          no effect classification, no composition analysis, no typography detection, cuts are
                          candidates and not an edit decision list, beat data approximate, VFR rejected, and the
                          failure modes below
```

The complete per-frame signal series is not stored in `analysis.json` (Requirement 4.11); only provenance, baselines, samples every 5 frames and statistics are. No wall-clock time, process ID, host, user, run directory name, file name or absolute path appears in the document (Requirements 2.8, 14.2). A document is valid with no user media present (Requirement 13.9).

### Abbreviated example

```json
{
  "schema": "ReferenceGrammarV1",
  "version": 1,
  "timeline": {
    "provenance": {"class": "derived", "method": "shots from accepted cut candidates", "parameters": {}},
    "evidence": {"cut_count": 1, "min_candidate_confidence": 1.0, "signals_available": ["gray_diff", "hist_diff"], "coverage": 1.0},
    "shots": [
      {"start_frame": 0, "end_frame": 45, "duration_frames": 45, "duration_seconds": 1.5, "closing_boundary": "hard_cut"},
      {"start_frame": 45, "end_frame": 120, "duration_frames": 75, "duration_seconds": 2.5, "closing_boundary": "video_end"}
    ],
    "cut_candidates": [
      {"frame": 45, "time_seconds": 1.5, "kind": "hard_cut", "strength": 1.0, "confidence": 1.0,
       "interval": null, "length_frames": null,
       "signals_available": ["gray_diff", "hist_diff"], "coverage": 1.0,
       "signals": {"gray_diff": {"value": 84.213, "relative": 168.4, "strength": 1.0, "passed": true},
                   "hist_diff": {"value": 1.0, "relative": 99.0, "strength": 1.0, "passed": true},
                   "luma_delta": {"value": 80.0, "relative": null, "strength": 1.0, "passed": true}},
       "provenance": {"class": "heuristic", "method": "local maximum of combined Normalized_Strength",
                      "parameters": {"gray_diff_floor": 12.0, "gray_diff_k": 6.0, "local_maximum_window": 2}}}
    ],
    "flash_candidates": [], "suppressed_candidates": []
  },
  "typography_candidates": {"provenance": {"class": "heuristic", "method": "not implemented", "parameters": {}},
                            "status": "unsupported_in_v1", "entries": [],
                            "reason": "V1 does not detect typography."},
  "review": {"required": true, "items": [{"field": "diagnostics.baseline", "reason": "weak_baseline"}]}
}
```

The example is abbreviated: only `schema`, `version`, `timeline` (without segments), `typography_candidates` and `review` are shown, and the review list does not match the shots. A valid document always has all 15 top-level keys.

### Review item reasons (complete list, Requirement 11.5)

The `field` of an item is a real dotted path of a key that exists in the same document (list indices allowed), checked by `validate` and Property 31; one item per condition, one per candidate for the per-candidate reasons, sorted by `(field, reason)` with numeric list indices compared as numbers.

| Field | Reason | Condition |
|---|---|---|
| `timebase.frame_rate_class` | `timebase_indeterminate` | frame-rate class `indeterminate` (fewer than 2 frames, missing or failed timestamps) |
| `source.frame_count` | `frame_count_mismatch` | decoded count differs from `nb_frames` (only when `nb_frames` exists) |
| `source.frame_count` | `few_frames` | fewer than 15 decoded frames |
| `timeline.cut_candidates` | `insufficient_frames` | fewer than 2 decoded frames |
| `visual_statistics.colour.available` | `colour_signal_unavailable` | grayscale pixel format; one document-level item that also covers the reduced evidence coverage (0.5) of every candidate |
| `diagnostics.baseline` | `weak_baseline` | at least 2 frames and the MAD of a detection signal is below its MAD floor |
| `timeline.cut_candidates[i]` | `near_threshold` | strength within `[0.5, 0.5 + near_threshold_margin]` |
| `timeline.cut_candidates[i]` | `low_confidence` | confidence below 0.5 and not near threshold |
| `timeline.flash_candidates[i]` | `flash_candidate` | one per flash |
| `timeline.shots` | `single_shot` | exactly one shot |
| `timeline.timing_segments` | `too_short` | `frame_count < 3` |
| `audio_rhythm` | `no_audio`, `audio_analysis_failed`, `insufficient_audio`, `insufficient_beats`, `no_cuts`, `unstable_pulse` | Requirements 8.2, 8.4, 8.6, 8.8, 8.10, 8.12 |

`review.required` is true exactly when the list is non-empty.

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system-essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

Generated-input testing applies to the pure core: cut detection and conflict resolution over series, shots, segments, pace, evaluation matching, parameter validation, the validator, the serializer and the guards. The FFmpeg-dependent parts (probe, signal pass, audio measurement) are covered by fixtures and examples in the Testing Strategy.

Redundancy review. Criteria 6.1, 6.2, 9.6 and 13.1 collapse into Property 1; 6.4 to 6.7 and 13.3 into Property 2. The validator criteria 10.5, 10.6, 11.3, 11.4, 12.2 to 12.7, 12.9, 12.10, 12.15 to 12.17 and 13.4 collapse into the mutation property (Property 11), except the absolute-path rule, which Requirement 15.14 lists on its own (Property 6). The first ten properties keep the numbering and order that Requirement 15.14 prescribes; Properties 11 and above are additional.

### Property 1: Shots cover the video without gap or overlap

For any frame count `n >= 1` and any strictly increasing list of cut frames in `[1, n - 1]`, `build_shots` returns `len(cuts) + 1` shots, the first starts at 0, the last ends at `n`, each starts at the end of the previous one, every `duration_frames >= 1`, the durations sum to `n`, and the per-shot mean luma equals the mean of the series over that shot.

**Validates: Requirements 6.1, 6.2, 9.6, 13.1**

### Property 2: Timing segments are contiguous and sum to the frame count

For any `n >= 3` and any set of shot starts in `[1, n - 1]` (including the empty set), `timing_segments` returns `opening`, `middle`, `closing` as non-empty half-open intervals, the first starting at 0, each starting where the previous ends, the last ending at `n`, durations summing to `n`. The reason is `single_shot` for one shot, `no_distinct_boundaries` when the fallback applies without one, and `null` otherwise. For `n` in `{1, 2}` the omitted segments are exactly those that would be empty and the reason is `too_short`.

**Validates: Requirements 6.4, 6.5, 6.6, 6.7, 13.3**

### Property 3: Serialization round trip

For any valid ReferenceGrammarV1 document, `serialize(parse(serialize(d)))` equals `serialize(d)` byte for byte, `parse(serialize(d))` equals the document after rounding, the text uses sorted keys, 2-space indentation, `\n` endings and exactly one final newline, and the UTF-8 bytes do not start with `EF BB BF`.

**Validates: Requirements 12.11, 12.12, 12.13**

### Property 4: Frame index to seconds derivation

For any frame index `f >= 0` and positive integers `num` and `den`, `frame_seconds(CfrTimeline(num, den, n), f)` equals `f * den / num` rounded half to even to 6 decimals, computed by an independent `decimal` oracle on the integer arithmetic, and `frame_at(time_of(f))` returns `f`.

**Validates: Requirements 3.1**

### Property 5: The 30 fps mapping stays within the shot count

For any list of shot durations (positive integers) and any source rate `num/den` from 1 to 240 fps, each mapped duration from `plan_frames_from_source` is at least 1, and the absolute difference between the sum of the mapped shot durations and the mapped total is at most the number of shots.

**Validates: Requirements 13.2**

### Property 6: The validator rejects absolute paths and media file names

For any string that contains a drive-letter path (`C:\x`, `c:/x`), a leading `/` or `\` path, a UNC prefix, or a token ending in one of the listed media extensions in any letter case, placing it in any string field of an otherwise valid document makes `validate` raise `GrammarError` naming that field's path, and strings without these patterns are accepted.

**Validates: Requirements 2.8, 12.8**

### Property 7: Evaluation matching is one-to-one, deterministic and order independent

For any strictly ascending list of marked frames and any list of detected frames (any order, duplicates allowed), `match_cuts` returns `tp + fn` equal to the number of marked frames and `tp + fp` equal to the number of detected frames, every matched pair has an absolute difference of at most the tolerance, no marked or detected entry is used twice, the result is identical for every permutation of the detected list, and a greedy-optimality check holds: no unmatched pair within the tolerance has both members unmatched. Recall and precision equal `tp / (tp + fn)` and `tp / (tp + fp)` rounded to 4 decimals and are `null` on a zero denominator. A marked list that is not strictly ascending or contains a negative or non-integer value raises `ValueError`.

**Validates: Requirements 20.1, 20.2, 20.3, 20.4, 16.5**

### Property 8: Conflict resolution is ordered, order independent and idempotent

For any lists of hard cuts, gradual windows, flashes and fade intervals with strengths in `[0, 1]`, `resolve` returns kept candidates that are pairwise at least `minimum_shot_frames` apart, none lies in a flash interval extended to its return frame or overlaps one, none that fails the fade rule lies inside a fade interval, no hard cut lies inside a kept gradual window, every input candidate is either kept or listed exactly once in `suppressed` with the reason of the first rule that applies in the order flash, fade context, overlap, minimum shot length, and for the overlap and minimum-length reasons the `kept_frame` is non-null and refers to a candidate in the kept list (the final survivor reached by following the winner links, which terminate without cycles; it is `null` for `flash` and `fade_context`), including for multi-step chains such as hard cuts 10, 12, 15 with strengths 0.4, 0.5, 0.9 where 10 and 12 both get `kept_frame` 15. The result is identical for every permutation of every input list, and applying `resolve` to the kept list suppresses nothing.

**Validates: Requirements 5.9, 5.10, 5.11, 5.12, 5.13, 5.14, 5.15, 15.22**

### Property 9: Normalized_Strength is bounded, monotone and equivalent to the pass rule

For any signal value `v >= 0`, baseline (median, MAD, MAD floor), floor and `k` greater than 0, `normalized_strength` lies in `[0, 1]`, is non-decreasing in `v` for a fixed baseline, and is at least 0.5 exactly when `v >= floor` and `z >= k`, where `z = (v - median) / max(MAD, mad_floor)`. The combined strength `S` equals the maximum of the available signal strengths.

**Validates: Requirements 5.1, 5.2, 5.4**

### Property 10: CFR classification is robust to tick noise and B-frame order and exact on VFR

For any nominal rate, time base, frame count of at least 2 and any presentation order of the `pts` values, a list whose timestamps equal the ideal grid rounded to a random tick of the time base is classified `cfr` for every tick whose quantization stays within the delta and drift allowances (`min(ticks * q, d / 4)` and `min(2 ticks * q, d / 2)`); a list in which one delta is shifted by more than the delta allowance, or whose cumulative drift exceeds the drift allowance, is classified `vfr` and `frame_timing` raises `input_vfr` with the minimum and maximum delta, the maximum drift, the nominal rate and the normalization command; a list with fewer than 2 entries or a missing `pts` is `indeterminate` and never raises `input_vfr`. The classification depends only on the nominal rate passed in (which `r_frame_rate` supplies, and `avg_frame_rate` only as the fallback of Decision 3) and never on whether the two rates agree.

**Validates: Requirements 3.3, 3.5, 3.6, 3.7, 3.8, 3.9, 3.10, 3.11, 3.12, 3.14**

### Property 11: The validator names the field of every structural violation

For any valid document and any single mutation from the catalogue (add or drop a top-level key, `version` set to `True`, a negative, float or boolean frame index, `end_frame <= start_frame`, a gap or overlap in `timeline.shots`, a shot list that does not start at 0 or end at `frame_count`, a `confidence` outside 0 to 1, a `confidence` under a `measured` or `derived` provenance, an `evidence` object under a `measured` or `heuristic` provenance or containing a `confidence` key, a missing provenance, a `strength` outside 0 to 1, a `passed` value that disagrees with `strength >= 0.5`, a Review_Item `field` that does not resolve to an existing path, a missing `signals`, a `coverage` that disagrees with `signals_available`, NaN or infinity, a Candidate_Section given as a list, non-empty `entries` with `unsupported_in_v1`, a gradual `length_frames` outside 2 to 30, more than 10 near misses, unsorted near misses, a `series` key inside `diagnostics`), `validate` raises `GrammarError` whose `field` is the mutated dotted path, and the input document is unchanged by the call. The unmutated document passes.

**Validates: Requirements 10.5, 10.6, 11.3, 11.4, 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.7, 12.9, 12.10, 12.15, 12.16, 12.17, 12.19, 13.4**

### Property 12: Hard cuts on piecewise-constant series are found exactly

For any piecewise-constant luma series whose segments are at least `minimum_shot_frames` long and whose adjacent levels differ by at least 40 gray levels (histograms either identical within a segment and disjoint between segments, or absent), with `gray_diff` the absolute step and no flash pattern, `detect` followed by `resolve` returns exactly one `hard_cut` per boundary at the boundary frame and no other cut, with `strength` in `[0, 1]`, `signals` recorded and `passed` true for at least one detection signal.

**Validates: Requirements 5.5, 5.6, 5.17**

### Property 13: A colour-only change is found through the histogram

For any two flat-colour segments whose gray planes are identical and whose histograms are disjoint, with segments of at least 4 frames, `detect` returns one `hard_cut` at the boundary whose `hist_diff` entry has `passed` true and whose `gray_diff` entry has `passed` false; on the same series without histograms it returns no cut.

**Validates: Requirements 5.2, 5.4, 4.9**

### Property 14: Absolute floor and relative criterion are both required

For any series with a baseline median `m` and MAD `a`, a frame whose value is below the floor is never accepted, and a frame whose value is at least the floor but whose `z` is below `k` (a high-noise baseline) is never accepted and is reported as a near miss with reason `below_relative_threshold`; raising the baseline `a` (with the frame value fixed) never turns a rejected frame into an accepted one.

**Validates: Requirements 5.1, 5.2, 19.4**

### Property 15: Gradual transitions are one candidate

For any two plateaus separated by a linear ramp of length `L` from 2 to 30 frames, with total luma change at least `gradual_luma_floor`, steps each below the hard-cut floor, and at least 3 calm frames on each side, `detect` followed by `resolve` returns exactly one `gradual_transition`, no `hard_cut` inside the ramp, and an interval that starts and ends within 2 frames of the ramp.

**Validates: Requirements 5.8, 13.4**

### Property 16: A flash is never a cut

For any dark background level, any flash length `L` in 1 to `flash_max_frames`, any flash start at least 4 frames from either end, a flash level at least `flash_min_rise` above the background and histograms that return, `detect` and `resolve` return exactly one flash with interval `[s, s + L)`, no kept cut at any frame in `[s, s + L]`, and the review items contain `flash_candidate` for it. When the histogram does not return, no flash is reported.

**Validates: Requirements 5.9, 5.10, 11.5**

### Property 17: Confidence is bounded, monotone and capped near threshold

For any strength in `[0.5, 1]` and any `full` flag, `confidence` lies in `[0, 1]`, is non-decreasing in strength for a fixed flag, and is at most 0.5 whenever the strength is at most `0.5 + near_threshold_margin`.

**Validates: Requirements 5.7, 5.16, 11.3**

### Property 18: Review items match the trigger list exactly

For any combination of analysis facts (rate class, declared and decoded frame counts, frame count, colour availability, baseline MAD flags, cut candidates with strengths and confidences, flashes, shot count, audio status and reasons, beat count, cut count, pulse variation), `review_items` contains one item for each condition of Requirement 11.5 that holds, none for a condition that does not hold, no duplicates, in sorted order, and `review.required` equals the non-emptiness of the list.

**Validates: Requirements 2.3, 3.11, 3.12, 4.9, 5.16, 5.19, 5.20, 6.6, 8.2, 8.4, 8.6, 8.8, 8.10, 8.12, 11.5, 11.6, 11.7**

### Property 19: Pace statistics and histogram agree with the shots

For any list of shot durations and any partition into segments, the histogram counts sum to the number of shots and each duration falls in exactly the bin with `from <= d < to` (the last bin open), `pace` equals `statistics.fmean`, `statistics.median`, `min`, `max`, `statistics.pstdev` of the durations (rounded to 4 decimals), `cuts_per_second` equals `cut_count * fps_num / (interval_frames * fps_den)` rounded to 4 decimals, an empty segment gives zero counts, `0.0` cuts per second, `null` statistics and `min_candidate_confidence` `null`, and no pace value has a `confidence` key.

**Validates: Requirements 6.3, 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7**

### Property 20: Beat and accent frames are valid and ordered

For any list of beat times in seconds, any rate `num/den`, any frame count and any audio offset, `beat_frames` returns integers in `[0, frame_count - 1]`, strictly ascending, without duplicates, each the nearest frame of its time (half to even), and drops times whose nearest frame is outside the range. With no audio the beat and accent lists are empty.

**Validates: Requirements 8.5, 13.5, 13.6**

### Property 21: Beat-to-cut offsets follow the definition

For any set of accepted cut frames and any beat frames with at least one beat, each offset equals the beat frame minus the cut frame for the beat that minimizes the absolute distance, choosing the earlier beat on a tie; the median absolute offset equals `statistics.median` of the absolute offsets; the two fractions equal the shares of offsets with absolute value at most 1 and at most 3, rounded to 4 decimals. With no cuts the lists are empty, the statistics are `null` and the reason is `no_cuts`.

**Validates: Requirements 8.9, 8.10**

### Property 22: Unstable pulse lowers tempo confidence

For any list of at least 4 beat times and any tempo confidence in 0 to 1, when `pstdev(intervals) / mean(intervals) > 0.25` the reported tempo confidence is `min(confidence, 0.3)` and `unstable_pulse` is raised, otherwise the confidence is unchanged and the item is absent.

**Validates: Requirements 8.12**

### Property 23: Brightness samples, statistics, changes and fades follow the series

For any luma series of length `n >= 1` with values in 0 to 255 (3 decimals), the brightness samples are the frames that are multiples of 5 (every frame when `n < 5`); the overall mean, minimum, maximum and population standard deviation equal the `statistics` results rounded to 3 decimals; the brightness changes are exactly the frames `i >= 1` with `abs(y[i] - y[i-1]) >= 25` with the signed delta; a ramp from below 16 reaching 16 at frame `N` in 3 to 30 with no step down above 2 levels gives a fade-in `[0, N)` and otherwise `null` (mirrored for fade-out).

**Validates: Requirements 9.1, 9.2, 9.3, 9.4, 9.5, 9.7**

### Property 24: Path guards accept exactly the allowed locations

For any path built from segments including `..`, sibling directories with a shared prefix (`references-evil`), absolute paths on another root, the directory itself and nested paths, `resolve_input` accepts it exactly when its resolved form is a strict descendant of `<repo>/test-media/references`, and `resolve_output_dir` accepts it exactly when its resolved parent is `<repo>/outputs/reference-analysis` and it does not exist.

**Validates: Requirements 1.2, 1.8**

### Property 25: Frame signals are exact rounded means

For any sequence of random raw `rgb24` frames of equal size, the stored luma of frame `i` equals the exact mean of the gray plane `(77r + 128) >> 8` + `(150g + 128) >> 8` + `(29b + 128) >> 8` rounded to 3 decimals; white maps to 255 and black to 0; `gray_diff[i]` equals the exact mean absolute difference of the gray planes to frame `i - 1`; `hist_diff[i]` equals `sum|c - c'| / (2n)` over the 64 bin counts, lies in `[0, 1]`, is symmetric and is 0 for identical frames; entry 0 of both diffs is `0.0`; there is one entry per frame.

**Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.8**

### Property 26: Parameters validate, override and fingerprint deterministically

For any mapping of parameter names to values, `from_overrides` raises `ParameterError` (a `ReferenceAnalysisError` with code `invalid_parameters`) naming the parameter for an unknown name, a wrong type, a boolean for a number, a non-positive floor, `k` or MAD floor, a fraction outside 0 to 1, a window below 1 or a gradual range outside 2 to 30, and otherwise returns a `ParameterSet` whose `overrides_of` is exactly the sorted names whose value differs from the default, whose `fingerprint` is identical for equal sets, differs for a set with a changed value, and does not depend on the order of the mapping.

**Validates: Requirements 1.15, 18.3, 18.4, 18.5, 17.2**

### Property 27: Silence intervals map to valid frame intervals

For any list of non-overlapping silences in seconds inside the audio duration, `silence_intervals` returns half-open frame intervals inside `[0, N]`, ascending, without empty intervals, `leading` set exactly when the first starts at frame 0, `trailing` set exactly when the last ends at `N`, and `total_frames` equal to the sum of the interval lengths.

**Validates: Requirements 8.3**

### Property 28: Diagnostics are compact, ordered and independent of the flag

For any series, `near_misses` has at most 10 entries, each a frame `>= 1` where neither detection signal passed, sorted by descending serialized strength (`S` rounded to 4 decimals) then ascending frame, each with a reason from the three allowed values; the baseline `median` and `mad` equal the exact median and unscaled MAD of the rounded series over frames `1..N-1`, the percentiles equal the nearest-rank values, and the three threshold counts are consistent (`above_both <= min(above_floor, above_relative)`). The serialized `analysis.json` is identical whether or not `series_text` is requested, and `series_text` contains exactly `frame_count` entries per array.

**Validates: Requirements 19.1, 19.2, 19.3, 19.4, 19.5, 19.6, 14.1**

### Property 32: The validator accepts every document built from the diagnostics builder

For any series, any parameters and any set of candidates, the diagnostics section produced by `diagnostics.build` and placed into a document by `grammar.build` passes `validate`; in particular the near-miss ordering (descending serialized strength, ascending frame) never causes a `GrammarError`, including when two unrounded strengths round to the same 4-decimal value.

**Validates: Requirements 12.16, 19.4, 15.30**

### Property 29: Building the document is deterministic and free of volatile data

For any set of analysis parts, building and serializing twice gives identical text, and the text contains none of the host name, user name, process ID, temporary directory path, run directory name or a drive-letter path.

**Validates: Requirements 14.1, 14.2, 2.8, 18.5**

### Property 30: Contact sheet selection is bounded and ordered

For any document with any number of flashes and cut candidates, `select_contact_frames` returns at most 24 distinct frames in ascending order that include the first frame of every flash (up to 24) and then accepted cuts in descending strength (ties by ascending frame) until the limit, and depends only on the document.

**Validates: Requirements 14.5, 15.26**

### Property 31: Every review item field resolves to a path of the same document

For any generated valid document and any set of review items built by `review_items`, every item's `field` resolves with `resolve_path` to an existing key path of that document (dotted keys, zero-based list indices, the index within the range of the list). A review item whose `field` is a string that does not resolve (an unknown key, an index equal to the list length, a missing parent), or is not a string, makes `validate` raise `GrammarError` with field `review.items[i].field`. `resolve_path` returns the same result on a document and on its parse of the serialization.

**Validates: Requirements 12.18, 15.28, 11.5, 2.3, 3.11, 3.12, 4.9, 5.16, 5.19, 5.20, 6.6**

## Error Handling

Every failure that stops the analysis raises `ReferenceAnalysisError(code, message, details)`. The CLI prints the code only (no message with paths) to stderr and exits 1; nothing is written (Decision 7). `message` and `details` pass through `scrub`.

| Code | Raised when | Where |
|---|---|---|
| `input_missing` | path does not exist or is not a regular file | `probe.check_input` |
| `input_empty` | size 0 | `probe.check_input` |
| `tool_missing` | `ffmpeg` or `ffprobe` cannot be located or executed; the message names the tool | `pipeline.find_tools` |
| `input_unsupported` | ffprobe fails and the 12-byte sniff is not ISO-BMFF; no video stream; container not mp4/mov; rotation not a multiple of 90 (names `source.rotation`); no usable frame rate (names `timebase`) | `probe.inspect` |
| `input_too_long` | video duration above 120 s (early check on the stream duration, final check on the frame count) | `probe` |
| `input_corrupt` | ffprobe fails on an ISO-BMFF file; `source_decode_check` reports errors; zero decodable frames; FFmpeg exits non-zero, yields a partial frame or a non-finite value in the signal pass. Details carry the `classify_decode_stderr` result | `probe`, `signals` |
| `input_vfr` | the timing test of Decision 3 fails. Details: minimum and maximum delta, maximum drift, nominal rate, normalization command text | `probe.frame_timing` |
| `signal_mismatch` | signal entries differ from the decoded frame count (both counts in the message) | `signals.extract` |
| `contact_sheet_failed` | the optional contact sheet could not be rendered | `pipeline` |
| `internal_grammar_error` | the analyzer's own document fails `validate` (a bug; the field path is in the message) | `pipeline` |
| `output_write_failed` | CLI level: creating or writing the run directory failed (`analysis.json`, contact sheet move, `diagnostics.json`); the directory is removed and nothing is left, including the temporary contact sheet. Stderr: the code only | `pipeline.main` |
| `internal_error` | CLI level: any other `Exception` escaping the CLI path (including `OSError` raised during analysis). Stderr: `internal_error: <ExceptionClassName>` only; no message, path or file name. With `UNSPOKEN_REFERENCE_DEBUG_LOG=1` one structured JSON line (`ReferenceDebugV1`: `error` class name, reference `code` or null, coarse pipeline `stage`, and `frames` of module, function and line) is appended to `unspoken-reference-debug.log` in the system temp directory (default off). The record never holds the exception message, a file path, the input name or media data; frames outside the repository's `backend` package are reported as `<stdlib>` or `<external>`. It is never printed | `pipeline.main` |
| `invalid_parameters` | a `--params` file is unreadable, not a JSON object, names an unknown parameter, or holds a value of the wrong type or out of range; also invalid keyword overrides. `details = {"parameter": name}` | `params` (`ParameterError`) |

The first eleven are the analyzer codes of the glossary; ``output_write_failed`` and ``internal_error`` are CLI-level codes (exit 1) that the analyzer never raises. ``KeyboardInterrupt`` and ``SystemExit`` are not caught, but a write in progress is still cleaned up. The check order is the one of Requirement 1.14: path guards and the `--params` check (before the input is read), `input_missing` and `input_empty`, `tool_missing`, then `input_unsupported`, `input_too_long`, `input_corrupt`, `input_vfr`.

`invalid_parameters` is a reference error like the others. `ParameterError` subclasses `ReferenceAnalysisError`, fixes the code and carries the parameter name. The CLI prints the code and the parameter name to stderr and exits with status 2 before reading the input, because it is a refusal; the other codes print the code only and exit 1. Soft failures never stop the run: any audio problem becomes `audio_analysis_failed` plus a review item and `unavailable` alignment (Requirement 8.4).

Refusals (exit 2, message names the option or, for `invalid_parameters`, the code and parameter name; nothing read or written): `--input` outside `test-media/references/`, `--output-dir` existing, outside `outputs/reference-analysis/`, nested or equal to the root, missing options, invalid `--params`.

Failure after the run directory exists (a write error): the CLI removes the empty directory it created and exits 1; it never removes a directory that already existed.

The guarantee of Requirement 15.11 (a 1, 2, 3 or 5 frame clip gives a valid document or a coded error, never another exception) rests on three rules: `detect`, `resolve`, `timeline` and `visual` accept series of any length from 0; `estimate_tempo`'s short-input branch is handled (Decision 6); and `analyze_reference` converts `EditingError` from FFmpeg or ffprobe into `input_corrupt` instead of letting it escape.

## Testing Strategy

PBT applies to the pure core (Correctness Properties). The FFmpeg parts get fixtures and examples. Tests are stdlib `unittest` in `backend/tests/`:

| File | Content | FFmpeg |
|---|---|---|
| `test_editing_reference_core.py` | Properties 3, 4, 5, 6, 11, 18, 26, 29, 31: time base, parameters, grammar validator, serializer, review items, builder | no |
| `test_editing_reference_analysis.py` | Properties 1, 2, 7, 8, 9, 12 to 17, 19 to 23, 25, 27, 28: per-frame byte functions, cuts, resolve, timeline, visual, pure audio parts, diagnostics, evaluate | no |
| `test_editing_reference_io.py` | Properties 10, 24, 30: `classify_timing`, guards, contact frame selection, sniff and parser examples, CLI refusals | no |
| `test_editing_reference_fixtures.py` | lavfi fixture runs of Requirement 15.3 to 15.21 and 15.27, CLI behavior, determinism, privacy, diagnostics flag identity, and the baseline evaluation class of Requirement 17.3 | `skipUnless(HAVE_FFMPEG)` |

The baseline evaluation lives in the fixtures file as its own test class, so the four-file layout stays unchanged.
`HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))`, as in `test_editing_qa.py`. Each fixture class builds its media once in `setUpClass` inside a `tempfile.TemporaryDirectory`.

**Test tiers (Requirement 21).** The environment variable `UNSPOKEN_TEST_TIER` selects `fast`, `focused` or `full`; unset or empty means `full` and any other value raises a `ValueError` naming `UNSPOKEN_TEST_TIER` at import, so a plain `python -m unittest` keeps the complete behaviour and no test is deleted or weakened. Tiers change only iteration counts, case subsets and which slow classes run; assertions are identical. `backend/tests/reference_tiers.py` provides `TIER`, `iterations(full, fast=..., focused=...)` and skip decorators (for example `skip_unless_tier`) and is used by all four reference test files.

| Tier | Property iterations | Gradual evaluation | FFmpeg tests | Target (pure suite) | Use |
|---|---|---|---|---|---|
| `fast` | reduced, seeded, at least 20 | representative subset (lengths 3, 8, 9, 30; 1 repetition; 1 strength) | at most a few tiny smoke tests, none without FFmpeg | under 15 s | after small edits; not checkpoint evidence |
| `focused` | at least 100 | every length 3 to 30, 1 repetition | fixture suite | under 60 s | after finishing a module |
| `full` (default) | current counts, at least 100 | complete: 4 repetitions, 3 strengths, lengths 3 to 30 | fixture suite, regression and stress | none | end of a checkpoint, or when detection algorithms change |

| Command (PowerShell) | Effect |
|---|---|
| `$env:UNSPOKEN_TEST_TIER='fast'; python -m unittest backend.tests.test_editing_reference_core backend.tests.test_editing_reference_analysis` | fast pure suite |
| `$env:UNSPOKEN_TEST_TIER='focused'; python -m unittest backend.tests.test_editing_reference_analysis` | focused, one module |
| `Remove-Item Env:UNSPOKEN_TEST_TIER; python -m unittest backend.tests.test_editing_reference_core backend.tests.test_editing_reference_analysis` | full |

Workflow: run `fast` after small edits, `focused` after completing a module, `full` once at the end of a checkpoint. After a failing `full` run and a fix, rerun only the failing tests, then one final `full` run. Property minimums of 100 iterations are met by `focused` and `full`; `fast` is never used as checkpoint evidence. Task 9 profiles the suite and may share cached results between assertions and avoid recomputing identical cases, with outputs unchanged.

**Property tests.** Seeded `random.Random(600 + n)` per property, at least 100 iterations, no third-party library, each test tagged in its docstring: `**Feature: reference-video-analysis, Property N: <title>**` and `**Validates: Requirements ...**`, the format of `test_editing_effects.py`. Properties 1 to 10 carry the numbers prescribed by Requirement 15.14. Generators: random strictly ascending frame lists, random piecewise series, random 16-bit histogram arrays, random timestamp lists with a random quantization tick, random parameter mappings, random valid documents built from random `AnalysisParts` and then mutated.

**Guard redirection.** No monkeypatch of module globals. Every function takes `repo_root`. A fixture class creates `<tmp>/test-media/references/` and `<tmp>/outputs/reference-analysis/`, puts the generated files in the first, and passes `repo_root=<tmp>`. `music.decode_pcm` uses the same `repo_root`. The `tool_missing` test passes `tool_lookup` returning no tool. No test reads the real `test-media/` (Requirement 15.1).

**Fixtures.** The fixtures below are described only. They are not generated during spec work and no FFmpeg command was run for this revision. The intended lavfi approach is given so the implementer can build them; `ENC = -c:v libx264 -pix_fmt yuv420p`, 320x180, 30 fps unless noted. The pixel values that the tests rely on are computed from the decoded files inside the tests (for example the mean luma of the two colours in the colour-only fixture), never assumed from the generating command.
| `cfr`, maximum delta deviation not above the delta allowance (15.17) |
| CFR with `avg_frame_rate` differing slightly from `r_frame_rate` | a generated CFR stream whose container duration is trimmed or padded (for example with `-t` or an edit list) so that ffprobe's frame count over duration is not exactly the base rate; the test reads both rates from ffprobe on the generated file and skips the assertion about the difference if this build reports equal rates | `cfr`; `timebase` equals the reduced `r_frame_rate`; `rates_agree` recorded (15.27). A pure test of the nominal-rate choice covers the fallback to `avg_frame_rate` and the `input_unsupported` case naming `timebase` |
| Fixture | Intended lavfi approach | Asserts |
|---|---|---|
| CFR 60 frames | `testsrc=s=320x180:r=30:d=2`, `-g 30 -bf 2` | `cfr`, `fps_num` 30, `fps_den` 1, `frame_count` 60 (15.3) |
| Quantized CFR, time base 1/1000 | the CFR source with the MP4 muxer track timescale set to 1000 (for example `-video_track_timescale 1000`), 30 fps, 60 frames or more | `cfr`, maximum delta deviation not above the delta allowance (15.17) |
| VFR | `testsrc` with `setpts` that doubles the spacing from frame 30 on, `-fps_mode passthrough` (spacings 512 and 1024 ticks of 1/15360 were observed in the earlier design pass) | `input_vfr`; delta range within one tick of the generated spacings, maximum drift, nominal rate, normalization command (15.4) |
| No audio | the CFR file | `present` false, alignment `unavailable`/`no_audio`, review item `audio_rhythm` (15.5) |
| Click 120 BPM, 8 s | `aevalsrc` click train at 120 BPM encoded AAC; video of alternating flat grey levels that switch every 15 frames (hard cuts on beat frames) | tempo 114 to 126, offsets, median, both fractions present (15.6) |
| Hard cuts | three `color` sources of different luma, each `trim=end_frame=20,setpts=PTS-STARTPTS`, joined with `concat` (a `d=` duration instead of `trim` produced 21 frames per segment in the earlier design pass, so `trim` is required) | `hard_cut` frames exactly `{20, 40}`, offset 0, no other accepted cut (15.7) |
| Colour-only cut | two flat `color` sources whose decoded mean luma differs by at most 1 level (colours chosen with equal BT.601 luma, verified in the test), 30 frames each | one `hard_cut` at 30, `hist_diff.passed` true, `gray_diff.passed` false (15.18) |
| Noise levels | the same two-scene content with a luma step slightly above the gray floor, with the `noise` filter at a low and at a high level (`alls`, temporal flag) and a high-quality encode (`-crf 12`), the strengths calibrated on these fixtures only | high noise: the step is not accepted and appears as a near miss with `below_relative_threshold`; low noise: accepted (15.19) |
| Grayscale | the hard-cuts source encoded as MP4 with `libx264 -pix_fmt gray`. Preservation of `gray` by the decoder is not assumed; the test reads the pixel format that ffprobe reports first. Verified at the FFmpeg integration checkpoint (Checkpoint B) | if a grayscale format is reported: `hist_diff` all `null`, `colour.available` false with its reason, `coverage` 0.5, `colour_signal_unavailable`, the luma cut still detected. If a colour format is reported: the test asserts the colour-available path (`coverage` 1.0, no `colour_signal_unavailable`) and records the observed format; no alternative codec or container is used (the container rule allows only MP4 and MOV), and the grayscale path stays covered by the pure tests with `hist_diff` unavailable (15.20) |
| Fade-in over colour | `testsrc2` with `fade=in:0:12` | one fade-in candidate, no accepted cut inside it, `fade_context` only where the rule applies (15.21) |
| Dissolve | two plateau `color` sources of 45 frames each joined with `xfade=transition=fade:duration=0.5:offset=1` | one `gradual_transition` within 2 frames of `[30, 45)` (15.8) |
| Flashes of 1, 2, 3 frames | dark `color` with a white `drawbox` enabled for 1, 2 or 3 frames at frame 30 | one flash at frame 30, no accepted cut at 30 to 33, suppressed with `flash`, review item (15.9) |
| Single shot | flat `color`, 60 frames | one shot `[0, 60)`, `single_shot`, `weak_baseline` also allowed (15.10) |
| 1, 2, 3, 5 frames | `testsrc` with `-frames:v N` | valid document with `few_frames` or a coded error, no other exception (15.11) |
| Rotated | CFR file with `-display_rotation 90 -c copy` | width and height swapped, rotation reported |
| Error files | missing path; 0-byte file; text written to `x.mp4`; CFR file truncated to 50 percent; a Matroska file; `tool_lookup` finding nothing | `input_missing`, `input_empty`, `input_unsupported`, `input_corrupt`, `input_unsupported`, `tool_missing` (15.12) |
| 24 and 29.97 fps | `testsrc` at `r=24` and `r=30000/1001` | the rate is exactly `24/1` and `30000/1001` |

Additional example tests:

- **Determinism** (15.13): two runs into two output directories give byte-identical `analysis.json`; no document string contains a drive letter, a leading `/` or `\`, the temporary directory path or the fixture file name (15.15).
- **Diagnostics** (15.23): a run without `--diagnostics` writes no `diagnostics.json`; with the flag it writes one with `frame_count` entries per array; `analysis.json` is byte-identical with and without the flag; the file is never read by the validator.
- **Conflict rules** (15.22): a table-driven test of `resolve` over the cases of Requirement 15.22 (flash entry and return frame, fade context for a histogram-only candidate and for a window, hard cut stronger, window stronger, equal strengths with the hard cut winning as `overlap_tie`, minimum shot length with different strengths, equal strengths of different kinds, equal strengths of the same kind with the lower frame winning, precedence flash then fade then overlap then minimum shot length, input-order independence) including the worked example of Decision 5.
- **Gradual transition logic** (approved, deterministic synthetic tests in the analysis file, no FFmpeg): window ranking (all-supporting windows first, then descending length, descending strength, ascending start, on windows of equal and different strength); direction logic (the luma sign and the histogram monotone-step test against `gradual_sustained_fraction`, at, just above and just below the fraction, for rising, falling and oscillating ramps); overlap skipping (a lower-ranked window that overlaps a selected one is skipped, and a window that touches without overlapping is kept); conflict resolution with hard cuts (rule 3 and rule 4 of Decision 5 on gradual windows).
- **Evaluation** (15.24): exact matches, offsets of 1 and 2 frames, an offset of 3 frames (not matched), duplicate detections near one marked cut, no detections, no marked cuts, equal-distance ties.
- **Parameters** (15.25): a higher `gray_diff_floor` removes a weak candidate through the keyword interface and through `--params`; the recorded `parameters` section and `overrides` change; an unknown or out-of-range parameter is rejected with a message naming it; the default fingerprint equals the frozen literal.
- **CLI**: a success run writes exactly `analysis.json` (plus `cut_contact_sheet.png` with the flag, plus `diagnostics.json` with the flag); a failing run leaves `outputs/reference-analysis/` without a new directory; stdout has five lines and no path; protected sentinel files in the temporary repo keep their bytes and mtime; a source scan finds no `socket`, `urllib`, `http` or `requests` import in the package; `git diff --stat` against the starting commit shows no change in the Requirement 13.7 paths.
- **Baseline evaluation** (Requirement 17.3): `test_editing_reference_baseline.py` runs every detection fixture with known boundaries with the default Parameter_Set and prints, per fixture and in total, the true positives, false positives, false negatives, recall and precision. It asserts only the exact outcomes of Requirements 15.7 to 15.9 and reports precision as an experimental figure.

**Runtime budget.** Fixtures are 2 to 8 s at 320x180, so the media generation takes under 20 s and each analysis under 2 s by calculation (the 8 s click fixture dominates through `onset_envelope` and `track_beats`). Pure tests run at least 100 iterations each. The full regression suite must still report the existing 207 tests OK with 0 failures and 0 errors (Requirement 15.16).

## Proof-of-Concept Plan

Division of work: the user supplies the reference video and the expected facts; the agent runs the CLI twice and prepares the comparison; the user judges the contact sheet and the review items.

1. **User** places one MP4 (5 to 60 s, CFR) in `test-media/references/` and confirms the reference role. If it is VFR the CLI stops with `input_vfr` and prints the normalization command; the user runs it and places the output in the same folder.
2. **User** writes `poc_expected.json` before the first run and the agent copies it into the Analysis_Run after the CLI created it (the CLI never writes it):
   ```json
   {
     "approx_duration_seconds": 14.0,
     "approx_shot_count": 9,
     "music_present": true,
     "marked_cuts": [87, 201, 318],
     "marked_flashes": [{"start_frame": 150, "end_frame": 151}],
     "marked_gradual_transitions": [{"start_frame": 240, "end_frame": 252}],
     "marked_fades": [{"kind": "fade_out", "start_frame": 400, "end_frame": 414}]
   }
   ```
   `marked_cuts` is a strictly ascending list of at least 3 frame indices (the frame where the new shot first appears). The three other lists are optional; a list the user did not mark is reported as not marked, not as zero.
3. **Agent** runs `python -m backend.editing.reference --input test-media/references/<file>.mp4 --output-dir outputs/reference-analysis/<yyyymmdd-HHmmss> --contact-sheet` with the default Parameter_Set (optionally `--diagnostics`), then a second run into a second new directory, and compares the two `analysis.json` files byte for byte.
4. **Agent** computes the QA checks (Requirement 16.4) with the pure functions of `evaluate.py` and a throwaway script kept in the temp directory: duration within 1 frame of `decoded_duration_seconds`; frame count equals the decoded count; shot count within 20 percent of the expected count; `match_cuts(marked_cuts, accepted hard cut frames)`; the separate results for flashes, gradual transitions and fades when marked; absence of paths and the file name; validator pass.
5. **User** looks at `cut_contact_sheet.png` for every flash candidate and the lowest-confidence cuts, and reads every review item and near miss.
6. **Agent** writes `poc_result.md` (at most 100 lines) into the first run directory:

   ```
   # CP-6A proof of concept
   Reference: paris-video-<id>   Frames: N   Fps: a/b   Shots: n   Review items: k
   Parameters: fingerprint <hex>   default fingerprint <hex>   overrides: none
   ## Cut evaluation (tolerance 2 frames, default parameters, before any tuning)
   TP: t   FP: f   FN: n   Recall: r (gate >= 0.90 and TP >= 3)   Precision: p (experimental target 0.80, not a gate)
   Timing error: mean m, median d, max x, signed mean s (frames)
   Flashes: ... / Gradual transitions: ... / Fades: ... (or "not marked")
   ## Baseline on the synthetic fixture suite (Requirement 17.3)
   | fixture | TP | FP | FN | recall | precision |  (one row per fixture and a total row)
   ## QA checks
   | QA check | Outcome (pass / fail / n/a) | Note |
   | duration within 1 frame | | |
   | frame count equals decoded | | |
   | shot count within 20 % of expected (expected E, found F) | | |
   | cut recall >= 0.90 and >= 3 matched | | |
   | flash candidates checked by eye | | |
   | review items and near misses read | | |
   | validator passes | | |
   | two runs byte-identical | | |
   | no path or file name in analysis.json | | |
   Pass: yes/no. Failed conditions: ...
   Known limitations: (the list below)
   ```
7. **Pass condition** (Requirement 16.5): validator passes; the two runs are byte-identical; recall of the marked cuts within 2 frames is at least 0.90 with at least 3 marked cuts matched; no absolute path and no file name in `analysis.json`. Precision is reported with the false-positive count and the timing errors, and 0.80 is an experimental target that is not a pass condition. A failed condition is named in the note and the run directory stays unchanged. Tuning after a run is a separate later change that reports baseline and tuned results side by side on the same material.
8. The video, its name, its frames and the contact sheet stay out of Git, tests and uploads; the sheet stays in the run directory. The PoC renders nothing and writes no video.

## Resolved Decisions

Approved by the user; they are no longer open.

| ID | Decision | Where it shows in this design |
|---|---|---|
| B | Inputs under `test-media/references/`, outputs under `outputs/reference-analysis/<yyyymmdd-HHmmss>/`, direct child only | `resolve_input`, `resolve_output_dir`, Property 24 |
| C | Package `backend/editing/reference/`, schema `ReferenceGrammarV1`, error class `ReferenceAnalysisError` (`ReferenceError` is a builtin) | module layout, `grammar.py` |
| D | Contact sheet optional, at most 24 frames, for human review only | `select_contact_frames`, Property 30 |
| G | Audio with less than about 3.5 s of non-silent content reports `insufficient_beats` (the tempo estimator returns a default with confidence 0 there) | Decision 6 |
| K | Extra error codes `tool_missing`, `contact_sheet_failed`, `internal_grammar_error`; CLI-level `output_write_failed`, `internal_error` (task 11.1) | Error Handling |
| N | Reuse of `qa._tool` is accepted as documented technical debt | Technical Debt |
| VFR | Variable frame rate input is rejected with `input_vfr`; timestamp-based analysis is deferred behind the `FrameTimeline` extension point | Decision 3 |
| Thresholds | Configurable, absolute floor plus relative criterion against the video's own baseline, not tuned on the PoC video before the baseline evaluation | Decisions 4 and 10 |
| 1 | Histogram: 64-bin RGB (4x4x4) with half-L1 (total variation) distance is the V1 baseline | Decision 2 |
| 2 | Decision 10 defaults and the confidence constants (0.7, 0.3, `full` rule) are frozen initial defaults, no tuning on real reference media before the baseline evaluation | Decisions 4 and 10 |
| 3 | `invalid_parameters` is a reference error code (11 codes); `ParameterError` subclasses `ReferenceAnalysisError` with `.name`; CLI exit 2 | `errors.py`, `params.py`, Error Handling |
| 4 | Gradual window rules (direction test, ranking and greedy selection, windows around hard cuts) approved. Deterministic synthetic tests for window ordering, direction logic and overlap skipping stay required (tasks 2.1, 2.2, 8.1) | Decision 4, Testing Strategy |
| 5 | Grayscale: unavailable colour evidence is recorded (`colour.available` false with reason, `signals_available`, `coverage`); `full` means every available signal passed; no invented colour confidence; `colour_signal_unavailable` is the document-level item for the reduced coverage | Decisions 2 and 4 |
| 6 | Parameter validation ranges of Decision 10 (including `flash_max_frames` 1 to 10) approved for V1 | Decision 10 |
| A.1-1 | Gradual placement (approved): ranking all-supporting windows first, then descending length, descending strength, ascending start; greedy non-overlapping selection; trimming of non-supporting leading and trailing steps, re-scoring with unchanged thresholds, drop if shorter than `gradual_min_frames` or not sustained, overlap re-check. Scaled luma step support `|step| > min(2.0, mean_step / 2)`; histogram step support `HistDist(a-1,k) > HistDist(a-1,k-1)`. Evaluation over 3 to 30 frame ramps is exact (error 0, IoU 1.0, no duplicates or false positives); known limits recorded in Decision 4 |
| A.1-5 | Test tiers `fast`, `focused`, `full` selected by `UNSPOKEN_TEST_TIER` (unset means `full`); tiers change only iteration counts, case subsets and slow classes, never assertions (Requirement 21) | Decision 4 |
| A.1-2 | Near misses sorted by serialized (4 decimal) strength descending, then ascending frame | diagnostics, Property 28, Property 32 |
| A.1-3 | `kept_frame` is the final surviving kept candidate; null for flash and fade_context | Decision 5, Property 8 |
| A.1-4 | New parameter `luma_delta_mad_floor` 0.5 for the `luma_delta` diagnostics baseline; `DEFAULT_FINGERPRINT` changes | Decision 10 |
| 7 | Grayscale fixture: preservation of `gray` by the decoder is not assumed. The test checks the reported pixel format and asserts the matching path. Verified at the FFmpeg integration checkpoint (Checkpoint B) | Testing Strategy |

## Technical Debt

- `qa._tool` is a private helper reused to locate FFmpeg and ffprobe (resolved decision N). `music.py` already imports it. CP-6A leaves `backend/editing/qa.py` unchanged. A later, separate change should add a public tool-resolution function to `qa.py` and switch the callers. `find_tools` takes the lookup function as a parameter, so that change touches only one default argument here.
- `qa.run_ffmpeg` and `qa.probe` resolve the tools again through `qa._tool`, so `tool_lookup` injection covers the pre-flight check and the package's own subprocess calls, not the reused helpers.
- `qa.contact_sheet` tiles `Nx1` and its `fps` parameter is typed as an integer; the cap of 24 frames and a float `fps` work around this. A grid layout would need a local tile command.

## Limitations

- Candidates, not an edit decision list. Defaults are first guesses from synthetic fixtures and are tuned only after the baseline evaluation.
- No semantic content understanding, no typography or font recognition, no effect classification, no composition analysis, no object detection.
- Cuts between shots with a similar gray plane and similar colour histogram, whip pans, matched-motion cuts and same-colour content are missed. Fast camera moves, text and light flicker or strobing can raise false candidates. A 2 to 30 frame camera move that starts and ends calm can look like a gradual transition. A dissolve that begins or ends inside fast motion is not found by the calm baseline of the window search or is judged against a high baseline.
- Dark flashes (a dip to black and back) are not flash candidates.
- The 4x4x4 histogram is coarse; two colours in the same 64-bin cell look identical to it.
- Beat data is a local approximation (`music.py`). Tempo octave errors (half or double) are possible; the alignment offsets carry a systematic 0 to 1 frame uncertainty. Audio shorter than about 3.5 s of non-silent content has no tempo.
- VFR input is rejected, not analyzed. CFR classification relies on `r_frame_rate` as the nominal rate; a file whose base rate is wrong in the container would be judged against that wrong grid.
- The aspect ratio ignores sample aspect ratio (it uses the rotated coded size).
- Determinism holds for the same machine, the same FFmpeg build and the same Python. A different FFmpeg version can change decoded pixels, the scaler output or audio decoding, and therefore signal values and beats; the analyzer and FFmpeg versions are recorded in `parameters`.

## Decisions Requiring Approval

None. The open points of the earlier revision (histogram layout and distance, defaults and confidence constants, parameter error code, gradual window rules, grayscale confidence, parameter ranges, grayscale fixture) are resolved in the table under Resolved Decisions. The grayscale fixture pixel format and the gradual-transition tests stay as verification items for Checkpoint B and task 2.1 and 2.2 respectively.
