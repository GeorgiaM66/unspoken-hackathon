# Implementation Plan: Reference Video Analysis (CP-6A)

> Public release copy. Private artifact identifiers and evaluation details were removed. Task IDs, completion marks, and the distinction between development data and independent validation are retained.

## Overview

Add an offline analyzer in the new package `backend/editing/reference/` that reads one local MP4 or MOV from `test-media/references/` and writes one `ReferenceGrammarV1` JSON document, `analysis.json`, into a new directory under `outputs/reference-analysis/`. The plan builds the pure logic first (parameters, time base, grammar, cut detection, conflict resolution, timeline, visual and audio statistics, diagnostics, evaluation) and adds the FFmpeg-dependent I/O after it (probe, raw frame pass, audio measurement, pipeline and CLI). It then adds lavfi fixture tests, the baseline evaluation with frozen defaults, regression and protection checks, and finally the proof of concept on a real reference video.

Standing rules for every task:

- Python 3.13 standard library and the installed FFmpeg and ffprobe only. No new dependency, no network call, no model.
- Logs and scratch files go to `$env:TEMP`, never into the run directory.
- No media file name, absolute path or drive letter in any output, summary or test fixture name.
- Outputs are create-only. A failed run writes nothing.
- Do not commit or push. Do not stage.
- Do not modify `backend/app/*`, `backend/ui/*`, `frontend/`, or any existing module under `backend/editing/` (including `qa.py`, `shots.py`, `transitions.py` and `samples/paris_hook.py`). Reuse them by import only. Private helpers (`qa._tool`) are imported as the design documents.
- Tests are required, not optional. Property tests use seeded `random.Random`, at least 100 iterations, tagged `Feature: reference-video-analysis, Property N` with the numbers of the design. FFmpeg tests use `skipUnless(HAVE_FFMPEG)` and generate media with `lavfi` in temporary directories. No test reads `test-media/`; every function that touches a guarded location takes `repo_root`, and tests pass a temporary root.
- No threshold is tuned in any task of this plan. The defaults are frozen from the synthetic fixtures (Requirement 17.1).
- Task 7.1 needs a reference MP4 and expected facts from the user and must not start without them.

## Tasks

- [x] 1. Pure core: parameters, time base, grammar
  - [x] 1.1 Implement `params.py` and `timebase.py` with tests
    - Create `backend/editing/reference/__init__.py` (exports, `ANALYZER_VERSION = "reference-analysis/1.0.0"`).
    - Create `errors.py` with `ReferenceAnalysisError(code, message, details)` and the eleven codes of the glossary (including `invalid_parameters`).
    - Create `params.py`: frozen `ParameterSet` with the defaults table of Decision 10 (all defaults in this one place, frozen initial defaults), `ParameterError(ReferenceAnalysisError)` with the fixed code `invalid_parameters`, `.name` and `details={"parameter": name}`, `from_overrides` (unknown name, wrong type, boolean for a number, float for an integer parameter, non-positive floor, `k` or MAD floor, fraction outside 0 to 1, window below 1, gradual range outside 2 to 30, `flash_max_frames` outside 1 to 10), `load_params_file`, `to_json`, `overrides_of`, `fingerprint` (SHA-256 of the canonical serialization, independent of mapping order) and the literal `DEFAULT_FINGERPRINT`, computed once the defaults are frozen from the synthetic fixtures only.
    - Create `timebase.py`: `q` (round half to even on the exact value), `FrameTimeline` protocol, `CfrTimeline` (the only implementation, no `PtsTimeline`), `frame_seconds`, `seconds_to_frame`, `plan_frames_from_source`, `interval_json`.
    - Create `backend/tests/test_editing_reference_core.py` with Property 4 (frame index to seconds against an independent `decimal` oracle, `frame_at(time_of(f)) == f`), Property 5 (30 fps mapping within the shot count) and Property 26 (parameter validation, overrides, fingerprint determinism and order independence), plus examples: `DEFAULT_FINGERPRINT` equals `fingerprint(ParameterSet())`, `--params` file errors (unreadable, not an object, unknown name, wrong type, out of range) and invalid keyword overrides raise `ParameterError` with code `invalid_parameters` and the parameter name, a higher `gray_diff_floor` is accepted.
    - Run `python -m unittest backend.tests.test_editing_reference_core`.
    - _Requirements: 1.15, 3.1, 3.2, 3.15, 13.2, 17.1, 17.2, 18.1-18.6, 15.14, 15.25_

  - [x] 1.2 Implement the grammar validator, serializer and parser, with tests
    - Create `grammar.py`: re-export `ReferenceAnalysisError` from `errors.py` (the eleven codes of the glossary), `GrammarError(field, message)`, `provenance`, `resolve_path(doc, path)` (dotted keys with `[n]` indices, key present, `null` counts as present), `validate`, `serialize` (sorted keys, 2 spaces, decimals chosen by key name from the rounding table, one final newline, no BOM, `\n` endings) and `parse` (rejects NaN and Infinity).
    - `validate` checks the 15 top-level keys, strict `version`, Frame_Index and Interval rules, contiguous shots and timing segments, Candidate_Section shape, `unsupported_in_v1` with entries, `confidence` only under `heuristic` and within 0 to 1, `evidence` only on `derived` values and never with a `confidence` key, provenance presence, `signals` with `passed == (strength >= 0.5)`, `coverage` equal to `len(signals_available) / 2` and agreement with `visual_statistics.colour.available`, gradual length 2 to 30, `diagnostics` shape (at most 10 near misses sorted by descending strength then ascending frame, no `series` key, `parameter_fingerprint` equals `parameters.fingerprint`), every `review.items[i].field` resolving to an existing path, NaN and infinity, absolute paths and media file names. It never mutates the document.
    - Extend `test_editing_reference_core.py` with Property 3 (serialize, parse, serialize round trip, format rules), Property 6 (absolute path and media file name rejection in any string field) and Property 11 (mutation catalogue, including a review `field` that does not resolve and a `coverage` that disagrees with `signals_available`, each naming the mutated dotted path, input unchanged), plus examples for `schema`, `version` set to `True`, the Candidate_Section shape as a list, and `resolve_path` on list indices at the boundary.
    - Run `python -m unittest backend.tests.test_editing_reference_core`.
    - _Requirements: 2.8, 10.5, 10.6, 11.1-11.4, 12.1-12.19, 13.4, 15.14, 15.28_

  - [x] 1.3 Implement the grammar builder and the review items, with tests
    - In `grammar.py` add `AnalysisParts`, `build` (all 15 top-level sections, `timebase` from the nominal rate, `plan_mapping`, Candidate_Sections `unsupported_in_v1`, `limitations` naming the five unsupported capabilities, `parameters` with `fingerprint`, `overrides` and `fixed`, `diagnostics` section, empty beat and accent lists when audio is absent, `visual_statistics.colour` with `available`, `reason` and `coverage`, and `signals_available`, `coverage` on candidates and in `timeline.evidence`, with no invented colour confidence on a grayscale source) and `review_items` (the closed trigger list of Requirement 11.5 with real dotted paths: `timebase.frame_rate_class`, `source.frame_count`, `timeline.cut_candidates`, `timeline.cut_candidates[i]`, `timeline.flash_candidates[i]`, `timeline.shots`, `timeline.timing_segments`, `visual_statistics.colour.available`, `diagnostics.baseline`, `audio_rhythm`; sorted by field path with numeric indices, then reason; no duplicates; `review.required` from non-emptiness).
    - Extend `test_editing_reference_core.py` with Property 18 (review items match the trigger list exactly), Property 29 (build and serialize twice give identical text, no volatile data) and Property 31 (every built review item resolves to a path of its document, and unresolved paths are rejected), plus examples: document with no media present is valid (Requirement 13.9), empty-audio shape, `timing_segments` omission for `frame_count < 3`.
    - Run `python -m unittest backend.tests.test_editing_reference_core`.
    - _Requirements: 2.3, 3.11, 3.12, 4.9, 5.16, 5.19, 5.20, 6.6, 8.2, 8.4, 8.6, 8.8, 8.10, 8.12, 10.1-10.4, 11.5-11.9, 13.5, 13.6, 13.9, 14.1, 14.2, 15.14, 15.28_

- [x] 2. Pure analysis on synthetic series (no FFmpeg)
  - [x] 2.1 Implement `cuts.py` with tests
    - Create `signals.py` with the `FrameSignals` dataclass and the pure per-frame byte functions: `gray_plane` (BT.601 integer weights 77/150/29 through `bytes.translate` tables and big-integer addition), `histogram64` (`r>>6, g>>6, b>>6` layout), `gray_diff`, `hist_distance` (half L1 of the integer counts divided by `n`) and `scaled_height`. `signals.extract` is added later in task 4.2.
    - Create `cuts.py` (the confidence function treats `full` as every AVAILABLE detection signal passed, and candidates record `signals_available` and `coverage`; no colour confidence is invented on a grayscale source): `baseline` (median and unscaled MAD of the rounded series over frames 1 to N-1, MAD floor), `relative`, `normalized_strength`, the combined strength `S`, hard-cut detection (floor and relative criterion both required, local maximum within the window, lowest index on ties, frame 0 never evaluated), the deterministic gradual window search (2 to 30 frames, sustained fraction, greedy non-overlapping selection by descending strength, then ascending start, then ascending length), flash detection (luma rise, luma return and histogram return) and `confidence` (bounded, monotone, capped at 0.5 near the threshold). All functions accept series of length 0 or more. Record `signals` for every candidate and `hist_diff` as `null` entries for a grayscale source.
    - Create `backend/tests/test_editing_reference_analysis.py` with Property 25 (exact rounded means of the per-frame byte functions on synthetic `rgb24` byte frames, white 255 and black 0, `gray_diff` and `hist_diff` definitions, bounds, symmetry, zero for identical frames, entry 0 equal to 0.0, one entry per frame), Property 9 (Normalized_Strength bounded, monotone, pass rule equivalence), Property 12 (hard cuts on piecewise-constant series), Property 13 (colour-only change found through the histogram, not found without it), Property 14 (floor and relative criterion both required, near miss reason `below_relative_threshold`), Property 15 (one gradual candidate per ramp, within 2 frames), Property 16 (a flash is never a cut, histogram must return) and Property 17 (confidence bounded, monotone, capped near threshold), plus examples for series of length 0, 1 and 2, a zero MAD with the MAD floor, and `weak_baseline` flags. Add deterministic synthetic tests for the provisionally approved gradual-transition design, without FFmpeg: (a) window ordering (selection by descending strength, then ascending start, then ascending length, with equal and different strengths); (b) direction logic (the luma sign and the histogram monotone-step test against `gradual_sustained_fraction`, at, just above and just below the fraction, for rising, falling and oscillating ramps); (c) overlap skipping (a lower-ranked overlapping window is skipped, a touching non-overlapping window is kept). Add grayscale tests with `hist_diff` unavailable: `signals_available` is `["gray_diff"]`, `coverage` is 0.5, `hist_diff` entries are `null`, and the Confidence equals the colour-source formula applied to the available signal.
    - Run `python -m unittest backend.tests.test_editing_reference_analysis`.
    - _Requirements: 4.1-4.4, 4.8, 4.9, 5.1-5.8, 5.10, 5.16, 5.17, 5.20, 11.3, 13.4, 15.14, 15.18, 15.19, 15.20_

  - [x] 2.2 Implement `resolve.py` with tests
    - Create `resolve.py`: `Suppressed` and `resolve(hard, gradual, flashes, fades, params)`, sorting inputs on entry, the four ordered rules (flash, fade context, overlap of hard cut and gradual window, minimum shot length), the tie-breaking of Decision 5 (equal strength: hard cut over gradual, then lower frame), `kept_frame` for the overlap and minimum-length reasons, and only Normalized_Strength comparisons. The gradual-transition conflict handling is resolved-provisional and needs the deterministic tests named below.
    - Extend `test_editing_reference_analysis.py` with Property 8 (pairwise distance, order independence over every permutation, idempotence, every input kept or suppressed exactly once with the first applicable reason) and a table-driven test with one explicit case for each of: flash entry frame and return frame, fade context for a histogram-only candidate and for a gradual window, hard cut stronger, window stronger, equal strengths (`overlap_tie`, hard cut wins), minimum shot length with different strengths, equal strengths of different kinds (hard cut wins), equal strengths of the same kind (lower frame wins), repeated application on the closest pair, rule precedence, and the worked example of Decision 5. Name these gradual-transition cases explicitly: overlap skipping of gradual windows against hard cuts (rule 3, both strength orders and the `overlap_tie` case), gradual windows inside a fade interval (`fade_context`), gradual windows overlapping a flash, and the minimum shot length rule with a window positioned at its first frame.
    - Run `python -m unittest backend.tests.test_editing_reference_analysis`.
    - _Requirements: 5.9, 5.11-5.15, 15.14, 15.22_

  - [x] 2.3 Implement `timeline.py` and `visual.py` with tests
    - Create `timeline.py`: `Shot`, `build_shots`, `timing_segments` (integer arithmetic, reasons `single_shot`, `no_distinct_boundaries`, `too_short`, omission of empty segments), `pace` (exact `Fraction` mean and median, `cuts_per_second`, `evidence`, `null` statistics for an empty segment) and `histogram` with the fixed bin edges.
    - Create `visual.py`: `brightness_samples`, `overall`, `brightness_changes`, `fade_in`, `fade_out`, `shot_luma`.
    - Extend `test_editing_reference_analysis.py` with Property 1 (shots cover the video), Property 2 (timing segments contiguous, summing to the frame count), Property 19 (pace and histogram agree with the shots, no `confidence` key) and Property 23 (brightness samples, statistics, changes, fades), plus examples for `n` of 1 and 2, one shot, no cuts, and empty segments.
    - Run `python -m unittest backend.tests.test_editing_reference_analysis`.
    - _Requirements: 6.1-6.8, 7.1-7.7, 9.1-9.8, 13.1, 13.3, 15.14, 15.21_

  - [x] 2.4 Implement the pure parts of `audio.py`, `diagnostics.py` and `evaluate.py`, with tests
    - In `audio.py` add the pure functions: `beat_frames` (exact `Fraction` time with audio offset, half to even, out-of-range dropped, ascending and unique), `alignment` (nearest beat, earlier on ties, median, fractions within 1 and 3 frames, `no_cuts`), `silence_intervals` (half-open frame intervals, leading and trailing), the pulse variation rule that caps tempo confidence at 0.3, and the stderr parsers for `volumedetect` and `silencedetect` (parsed through `Decimal`).
    - Create `diagnostics.py`: `build` (baselines with p50, p90, p99 by nearest rank and maximum, threshold counts, `near_misses` at most 10 ordered by descending unrounded `S` then ascending frame with the three reasons, counts by kind and reason, `parameter_fingerprint`) and `series_text` (`ReferenceDiagnosticsV1`).
    - Create `evaluate.py`: `match_cuts` (greedy one-to-one rule of Requirement 20.2, `ValueError` for an invalid marked list), `match_intervals` and `evaluate_flashes`, with `null` for unmarked categories.
    - Extend `test_editing_reference_analysis.py` with Property 7 (one-to-one, deterministic, order independent matching, `TP + FN` and `TP + FP` identities), Property 20 (beat frames valid and ordered), Property 21 (offset definition and fractions), Property 22 (unstable pulse caps confidence), Property 27 (silence intervals) and Property 28 (diagnostics compact, ordered, independent of the diagnostics flag, `series_text` entry counts), plus the evaluation examples of Requirement 15.24 and parser tests on fixed stderr text.
    - Run `python -m unittest backend.tests.test_editing_reference_analysis`.
    - _Requirements: 8.3, 8.5, 8.7-8.12, 13.5, 13.6, 14.6, 15.14, 15.24, 19.1-19.8, 20.1-20.7_

- [x] 3. Checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 8. Checkpoint A.1: algorithm stabilization (pure Python only)
  - [x] 8.1 Implement gradual-transition trimming and the 3–30-frame evaluation, with tests
    - In `cuts.py`, after the greedy window selection, trim leading and trailing steps that do not support the transition direction (luma: step sign differs from the net direction or magnitude not above the ramp tolerance; histogram: `HistDist(a-1, k)` does not increase), re-check length 2 to 30, the sustained test with the unchanged thresholds and overlap, and report the trimmed Interval and `length_frames`. Do not weaken any acceptance threshold.
    - Add an evaluation test class to `backend/tests/test_editing_reference_analysis.py` with deterministic seeded generators over ramps of 3 to 30 frames and the scenarios: clean monotonic ramps, ramps with small fluctuations, constant regions before and after, different strengths, overlapping candidate windows, hard cuts near gradual transitions. Metrics: start-frame error, end-frame error, interval overlap (IoU), duplicate candidate count, false positives. Print or save the breakdown for short ramps (3 to 8) and long ramps (9 to 30) to `$env:TEMP\cp6a_gradual_eval.txt`. Targets: start and end within 2 frames, exactly one candidate per ramp, no false positive on constant regions. Report every miss; do not hide or relax a target and do not restrict the tested range.
    - Remove the 3..8 restriction from Property 15 so that it covers 3..30.
    - If trimming does not reach the targets, investigate window-selection scoring and tie-breaking (prefer the window whose steps all support the direction; tie-break by fewer non-supporting steps before ascending start), then report the findings to the user.
    - Run `python -m unittest backend.tests.test_editing_reference_analysis`.
    - _Requirements: 5.8, 13.4, 15.8, 15.29_

  - [x] 8.2 Implement near-miss ordering, final-survivor kept_frame and luma_delta_mad_floor, with tests
    - `diagnostics.py`: order near misses by the serialized (4 decimal) strength descending, then ascending frame; use `luma_delta_mad_floor` for the `luma_delta` baseline.
    - `resolve.py`: record the immediate winner per suppression, then resolve every `kept_frame` to the final surviving kept candidate by following winner links (no cycles); `null` for `flash` and `fade_context`.
    - `params.py`: add `luma_delta_mad_floor` (default 0.5, range greater than 0), validation, and the new `DEFAULT_FINGERPRINT` literal computed from the code. `grammar.py`: adjust only if the builder or validator needs it (parameters section, near-miss order check on the serialized value).
    - Tests in `test_editing_reference_analysis.py` and `test_editing_reference_core.py`: update Property 8 (every non-null `kept_frame` is in the kept list; multi-step chains such as 10, 12, 15; permutation invariance; idempotence; no cycles), Property 26 (new parameter, fingerprint literal), Property 28 (serialized ordering, ties after rounding), and add Property 32 (diagnostics builder output through `grammar.build` always passes `validate`).
    - Run `python -m unittest backend.tests.test_editing_reference_core backend.tests.test_editing_reference_analysis`.
    - _Requirements: 5.15, 12.16, 15.25, 15.30, 18.2-18.4, 19.2, 19.4_

  - [x] 8.3 Checkpoint A.1 verification
    - Run the full Checkpoint A pure suite (`test_editing_reference_core` and `test_editing_reference_analysis`) twice and compare the results for determinism. Collect the evaluation results of task 8.1 and report them. Check with `git diff --stat` that no existing CP-5 editing module changed. Run no FFmpeg and no media. Stop for user approval before Checkpoint B (tasks 4.x) starts.
    - _Requirements: 14.1, 13.7, 15.16_

- [x] 9. Test tiers and profiling (pure Python, before Checkpoint B)
  - [x] 9.1 Profile the reference test suite and implement the test tiers
    - Profile the two reference pure test files per test class and function (runtime per major group). Identify cacheable repeated calculations, duplicate evaluations and avoidable algorithmic complexity, for example in `cuts.score_windows` and `cuts.supporting_steps` and in the gradual evaluation scenarios.
    - Implement safe optimizations that keep outputs byte-identical: caching inside tests, sharing evaluation results between assertions, not recomputing identical cases. Change `cuts.py` algorithms only if the existing tests prove the outputs identical. Do not delete or weaken any test or assertion.
    - Create `backend/tests/reference_tiers.py` with `TIER` (from `UNSPOKEN_TEST_TIER`: `fast`, `focused`, `full`; unset or empty means `full`, any other value raises an error), `iterations(full, fast=..., focused=...)` (fast at least 20 seeded iterations, focused at least 100) and skip decorators, plus a command table in its docstring (PowerShell `$env:UNSPOKEN_TEST_TIER='fast'; python -m unittest ...`). Wire it into `test_editing_reference_core.py` and `test_editing_reference_analysis.py`, and reduce the gradual evaluation by tier (fast: lengths 3, 8, 9, 30 with one repetition and one strength; focused: every length 3 to 30 with one repetition; full: 4 repetitions and 3 strengths). Assertions stay identical in every tier.
    - Report the runtime of each tier.
    - _Requirements: 21.1-21.9, 15.14, 15.29_

  - [x] 9.2 Verify the tiers
    - Run `fast`, `focused` and `full` once each on the reference pure suite, with no FFmpeg, and report runtimes and test counts. Confirm that `full` equals the previous 158-test behaviour (same test count or more, all passing) and that a plain run without the variable behaves as `full`. Use only `focused` or `full` results as checkpoint evidence.
    - _Requirements: 21.1-21.5, 21.8, 15.16_

- [x] 4. I/O: probe, signals, audio measurement, pipeline, CLI and fixtures
  - [x] 4.1 Implement `probe.py` with tests
    - Create `probe.py`: `scrub`, `check_input`, `nominal_rate` (pure: reduced `r_frame_rate`; `avg_frame_rate` only when `r_frame_rate` is missing, `0/0` or unparsable; both unusable gives `input_unsupported` naming `timebase`), `video_rotation` (raises `input_unsupported` naming `source.rotation` for angles that are not multiples of 90), pure `classify_timing` (exact `Fraction` deltas and drift against the nominal grid anchored at the first frame, allowances `min(ticks * q, d / 4)` and `min(2 ticks * q, d / 2)`, duplicate timestamp counts as deviation, fewer than 2 frames or missing `pts` gives `indeterminate`, `rates_agree` as evidence only), `inspect` (12-byte ISO-BMFF sniff, ffprobe, container check, rotation, early duration check, `inventory.source_decode_check(path, False)`) and `frame_timing` (integer `pts` from ffprobe, sorted, `input_vfr` details with min and max delta, max drift, nominal rate and the normalization command text, never run).
    - Create `backend/tests/test_editing_reference_io.py` with Property 10 (CFR classification robust to tick noise and B-frame order, exact on VFR, never `input_vfr` for `indeterminate`), plus pure examples: the 1/1000 time base with deltas of 33 and 34 ms at 30 fps is `cfr`, a one-frame hold is `vfr`, a long CFR list is `cfr` with `r_frame_rate` as the nominal rate even when `avg_frame_rate` is slightly different, nominal rate fallback and `input_unsupported` for both unusable, rotation values, sniff results and `scrub`.
    - Checkpoint B slice B.1 (tasks 4.1 and 4.2): tests use only lavfi-generated synthetic media in temporary directories and never access a private reference video. FFmpeg-dependent tests follow the tiers of task 9: `fast` runs at most a couple of tiny fixture smoke tests (none when FFmpeg is missing), `focused` and `full` run the fixture suite, with identical assertions.
    - Run `python -m unittest backend.tests.test_editing_reference_io`.
    - _Requirements: 1.3-1.7, 2.1-2.6, 2.9, 3.3-3.14, 15.14, 15.27, 21.6, 21.10_

  - [x] 4.2 Implement the frame signal pass in `signals.py`, with tests
    - In `signals.py` add `extract` on top of the pure per-frame functions of task 2.1, with streaming processing: read the raw pipe one frame at a time, keep only the previous gray plane and histogram, never accumulate decoded frames (full-resolution or downscaled), and keep only the compact per-frame feature series (one FFmpeg pass with `scale=160:{h}` and `format=rgb24`, `-fps_mode passthrough`, raw pipe, stderr to a temp file, rounding to 3 decimals once, `signal_mismatch` and `input_corrupt`, grayscale sources produce no histogram and `null` `hist_diff`).
    - Property 25 and the pure byte-function tests already exist from task 2.1 in `test_editing_reference_analysis.py`. Extend `test_editing_reference_io.py` with a `skipUnless(HAVE_FFMPEG)` smoke test of `extract` on a generated 5-frame clip (entry count equals the frame count, entry 0 equals 0.0, no frame buffers retained after the pass) and with examples of the `signal_mismatch` and `input_corrupt` paths.
    - Tiered FFmpeg tests: the `fast` tier runs only the tiny smoke test, `focused` and `full` run all `extract` tests; assertions are identical. Use only lavfi-generated media in temporary directories.
    - Add a minimal end-to-end smoke test (no pipeline, no CLI): on a generated hard-cut fixture, `probe.inspect` and `frame_timing`, then `signals.extract`, then `cuts.detect` and `resolve.resolve`, asserting the known cut frames. Stop after slice B.1 (tasks 4.1 and 4.2) for user approval before slice B.2.
    - Run `python -m unittest backend.tests.test_editing_reference_io`.
    - _Requirements: 4.1-4.11, 15.14, 21.6, 21.10_

  - [x] 4.3 Implement `audio.measure` and `audio.rhythm`, with tests
    - In `audio.py` add `measure` (ffprobe presence, `volumedetect` and `silencedetect` through `qa.run_ffmpeg`, `music.decode_pcm` with `repo_root`, offset between audio and video start) and `rhythm` (`onset_envelope`, `estimate_tempo`, `track_beats`, `mark_accents`; tempo confidence 0 means no tempo and reason `insufficient_beats`; fewer than 4 beats gives `insufficient_beats`; 1.0 s or less of non-silent audio gives `insufficient_audio`; every `EditingError` becomes `audio_analysis_failed`).
    - Extend `test_editing_reference_io.py` with examples that need no FFmpeg (injected measurement results and stubs for the failing paths): each reason and review item of Requirements 8.2, 8.4, 8.6, 8.8, 8.10 and 8.12.
    - Run `python -m unittest backend.tests.test_editing_reference_io`.
    - _Requirements: 8.1-8.12, 13.5, 13.6_

  - [x] 4.4 Implement `pipeline.py` and `__main__.py`, with guard tests
    - Create `pipeline.py`: `resolve_input` and `resolve_output_dir` (take `repo_root`; the input must be a strict descendant of `test-media/references`; the output parent must equal `outputs/reference-analysis` and the path must not exist), `find_tools` (injected `tool_lookup`, `tool_missing` naming the tool), `select_contact_frames` (pure, at most 24 frames, flashes first, then cuts by descending strength, ascending output), `analyze_reference` (all steps in memory, final `validate` raising `internal_grammar_error`, `serialize`), the contact sheet rendered to `$env:TEMP` through `qa.contact_sheet`, and `main`.
    - `main`: `--input`, `--output-dir`, `--params`, `--contact-sheet`, `--diagnostics` (off by default); exit 0 on success, 1 on a reference error with the code only on stderr, 2 for guard refusals (message names `--input` or `--output-dir`) and for `invalid_parameters` from `--params` (prints the code `invalid_parameters` and the offending parameter name, before the input is read); create-after-success writing (`mkdir(exist_ok=False)`, `open(..., "x")`, move the sheet in, write `diagnostics.json` only on request, remove the empty directory on a write failure, `analysis.json` computed independently of the flags); five-line stdout summary through `scrub`. Create `__main__.py`.
    - Extend `test_editing_reference_io.py` with Property 24 (guards accept exactly the allowed locations: `..`, sibling prefix such as `references-evil`, another root, the directory itself, nested paths) and Property 30 (contact sheet selection bounded and ordered), CLI refusal tests (input outside the root, existing output directory, output outside the root, nested output, missing options, invalid `--params` for each case (unreadable, not an object, unknown name, wrong type, out of range) printing `invalid_parameters` and the parameter name with exit status 2) that each write nothing, and a source scan that finds no `socket`, `urllib`, `http` or `requests` import in the package.
    - Run `python -m unittest backend.tests.test_editing_reference_io`.
    - _Requirements: 1.1, 1.2, 1.8-1.15, 14.3-14.13, 15.1, 15.14, 15.26_

  - [x] 4.5 Add lavfi fixture tests
    - Create `backend/tests/test_editing_reference_fixtures.py` (`skipUnless(HAVE_FFMPEG)`, media generated once per class in a temporary directory, `repo_root` set to the temporary root). Fixtures, each generated by lavfi and each asserting the outcome stated in Requirement 15: CFR 30 fps 60 frames; quantized CFR with time base 1/1000; CFR whose `avg_frame_rate` differs slightly from `r_frame_rate` (still `cfr`, `timebase` equal to the reduced `r_frame_rate`); VFR via `setpts` (delta range within one tick, drift, nominal rate, normalization command); no audio; at least 8 s of 120 BPM clicks with cuts on beats (tempo 114 to 126, offsets, median, both fractions); hard cuts at known frames (offset 0, no extra cut); colour-only cut with equal luma (`hist_diff.passed` true, `gray_diff.passed` false); two noise levels (high noise gives a `below_relative_threshold` near miss, low noise accepts the cut); `xfade` gradual within 2 frames; flashes of 1, 2 and 3 frames (one flash, no accepted cut at the flash, suppressed with `flash`, review item); fade-in and fade-out candidates with no accepted cut inside and `fade_context` only where the rule applies; single shot; clips of 1, 2, 3 and 5 frames (valid document with `few_frames` or a coded error, no other exception); grayscale (encode as MP4 with `libx264 -pix_fmt gray`; do not assume the decoder preserves `gray`: read the pixel format ffprobe reports first. If it is a grayscale format, assert `hist_diff` all `null`, `colour.available` false with its reason, `coverage` 0.5, `colour_signal_unavailable` and the luma cut still found. If it is a colour format, assert the colour-available path (`coverage` 1.0, no `colour_signal_unavailable`) and record the observed format. No other codec or container is used. Verified at Checkpoint B); rotated input; 24 fps and 30000/1001 fps; error inputs (missing, 0 bytes, text named `.mp4`, truncated MP4, Matroska, `tool_lookup` finding nothing).
    - Run `python -m unittest backend.tests.test_editing_reference_fixtures`.
    - _Requirements: 1.3-1.7, 1.13, 2.1-2.6, 3.3-3.12, 4.9, 5.5-5.10, 6.5, 8.2, 8.5, 8.9, 9.4, 9.5, 11.5, 15.3-15.12, 15.17-15.21, 15.27_

  - [x] 4.6 Add determinism, privacy, flag identity and sentinel tests
    - Extend `test_editing_reference_fixtures.py`: two runs into two output directories give byte-identical `analysis.json`; the privacy scan (no drive letter, leading `/` or `\`, temp path or fixture file name in any string of any fixture document); every Review_Item `field` of every fixture document resolves to an existing path; `analysis.json` is byte-identical with and without `--diagnostics` and `--contact-sheet`; a run without `--diagnostics` writes no `diagnostics.json`, a run with it writes one entry per frame in each series; `--params` and keyword overrides change the recorded `parameters` and the result in the expected direction; CLI success writes only `analysis.json` (plus the sheet or `diagnostics.json` on request) with a five-line stdout without a path; a failing run leaves the output root without a new directory and prints only the code; protected sentinel files in the temporary repo keep content and mtime.
    - Run `python -m unittest backend.tests.test_editing_reference_fixtures`.
    - _Requirements: 1.9-1.12, 2.8, 14.1-14.13, 15.13, 15.15, 15.23, 15.25, 15.28, 18.5, 19.7, 19.8_

- [x] 5. Checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 6. Baseline evaluation, regression and protection checks
  - [x] 6.1 Run the baseline evaluation on the synthetic fixture suite with the frozen defaults
    - Add a baseline test class to `test_editing_reference_fixtures.py` that runs every detection fixture with known boundaries (hard cuts, colour-only, noise levels, gradual, flashes, fades) with the default Parameter_Set and no per-fixture override, asserts `overrides == []` and that the recorded fingerprint equals `DEFAULT_FINGERPRINT`, and prints per fixture and in total the true positives, false positives, false negatives, recall and precision through `evaluate.py`. It asserts only the exact outcomes of Requirements 15.7 to 15.9; precision is an experimental figure, not a gate.
    - Save the printed table to `$env:TEMP\cp6a_baseline.txt` for the later result note. Change no threshold.
    - Run `python -m unittest backend.tests.test_editing_reference_fixtures`.
    - _Requirements: 17.1-17.3, 17.5, 17.6, 20.1-20.7_

  - [x] 6.2 Run the full regression suite
    - Run `python -m unittest backend.tests.test_editing_reference_core backend.tests.test_editing_reference_analysis backend.tests.test_editing_reference_io backend.tests.test_editing_reference_fixtures`.
    - Run the existing suite by module name: `python -m unittest backend.tests.test_editing_effects backend.tests.test_editing_timing backend.tests.test_editing_crop_transitions backend.tests.test_editing_typography backend.tests.test_editing_qa backend.tests.test_editing_sample_a backend.tests.test_editing_sample_b backend.tests.test_editing_cli backend.tests.test_editing_inventory backend.tests.test_editing_paris_hook backend.tests.test_editing_music backend.tests.test_renderer backend.tests.test_caption_overflow_layout backend.tests.test_mixed_renderer`. The 207 existing tests stay green with 0 failures and 0 errors.
    - _Requirements: 15.16_

  - [x] 6.3 Verify protected paths, repository state and privacy
    - Check `git status` and `git diff --stat`: only new files under `backend/editing/reference/`, `backend/tests/test_editing_reference_*.py` and `.kiro/specs/reference-video-analysis/` are new; no existing tracked editing file changed (`qa.py`, `inventory.py`, `music.py`, `effects.py`, `shots.py`, `transitions.py`, `samples/paris_hook.py` and the other existing modules show no diff); `backend/app/*`, CP-4C and CP-5A files, `backend/ui/*` and `frontend/` untouched beyond their state at the start; nothing staged; no commit.
    - Verify the protected outputs are unchanged (names, sizes, newest modification time). `test-media/` and `outputs/` remain git-ignored. [Private output identifiers omitted.]
    - Scan the new sources and tests for media file names and absolute paths, and confirm the package has no Editing_Plan_Adapter, no media matching, no rendering code and no `PtsTimeline`.
    - _Requirements: 1.10-1.12, 13.7, 13.8, 13.9, 15.1_

- [x] 7. Proof of concept on a local reference video (WAITS ON USER INPUT)
  - [x] 7.1 Run the proof of concept after the user supplies the reference and the expected facts
    - **Do not start this task until the user has placed one CFR MP4 (5 to 60 seconds) in `test-media/references/`, confirmed its reference role, and supplied the facts for `poc_expected.json`: `approx_duration_seconds`, `approx_shot_count`, `music_present`, at least 3 strictly ascending `marked_cuts`, and optionally `marked_flashes`, `marked_gradual_transitions` and `marked_fades`.** If anything is missing, stop and ask. If the CLI reports `input_vfr`, show the normalization command and wait for the user.
    - Run `python -m backend.editing.reference --input test-media/references/<file>.mp4 --output-dir outputs/reference-analysis/<yyyymmdd-HHmmss> --contact-sheet` with the frozen defaults and no `--params` (optionally `--diagnostics`), then a second run into a second new directory, and compare the two `analysis.json` files byte for byte.
    - Place the user-written `poc_expected.json` in the first run directory. Compute the QA checks with a throwaway script kept in `$env:TEMP` using the functions of `evaluate.py`: duration within 1 frame of the decoded duration, frame count equal to the decoded count, shot count within 20 percent, cut metrics within 2 frames (true positives, false positives, false negatives, recall, precision, mean, median, maximum and signed timing error), flash, gradual and fade results for the categories the user marked, validator pass, no path or file name in `analysis.json`.
    - Ask the user to look at `cut_contact_sheet.png` for every flash candidate and the lowest-confidence cuts, and to read every review item and near miss. Then write `poc_result.md` (at most 100 lines) into the first run directory: Source_Asset_ID only, parameter fingerprint and default fingerprint, the evaluation, the baseline table of task 6.1, the QA table and the known limitations of Requirement 16.8.
    - The proof of concept passes only if the document validates, the two runs are byte-identical, recall within 2 frames is at least 0.90 with at least 3 marked cuts matched, and no path or file name appears. Report precision (experimental target 0.80, not a gate) and the false-positive count. Record each failed condition and leave the run directory unchanged. Render no edit and write no video. Keep the video, its name, its frames and the sheet out of Git, tests and uploads. Do not tune any threshold. Stop for user review.
    - _Requirements: 16.1-16.11, 17.2, 17.4, 17.6, 20.1-20.7_

- [x] 10. Focused bug: synthetic fade detected as hard cuts
  - [x] 10.1 Fix hard-cut versus gradual precedence for sustained fades, with focused tests
    - Reproduce with the 4.2 xfade fixture (black to white, true interval [18, 30)): raw detect gives hard cuts at 22, 25, 28 and no gradual candidate.
    - Inspect hard-cut versus gradual precedence; check whether local temporal continuity separates sustained fades from isolated cuts. Smallest justified fix; frozen default thresholds unchanged.
    - Focused regression tests: one genuine hard cut, one gradual fade, a hard cut near a fade, a short flash. FAST tier plus the relevant io integration tests only; no FULL run.
    - _Requirements: 5.5, 5.8, 5.11-5.15, 15.8_

- [x] 11. Checkpoint B.3a: CLI hardening
  - [x] 11.1 Harden the CLI error handling and output writing, with focused tests
    - Catch every unexpected exception in the CLI: no raw traceback, no absolute path in user-facing output; stable documented error codes; internal classification kept without exposing input details.
    - Add `output_write_failed` to the error codes, the validator (if it lists codes) and the specs.
    - Verify that failed analysis or failed output writing leaves no partial output directory.
    - Generated-media integration test with a nonzero audio/video start offset; pure test for overlapping silence intervals (support them, or document and validate the precondition).
    - FAST tier plus focused CLI/audio integration tests only; no FULL run.
    - _Requirements: 1.9, 1.11, 8.3, 8.5, 14.9, 14.10_

- [x] 12. Checkpoint C.2: colourful fade false-cut fix
  - [x] 12.1 Extend fade-context suppression across the adjacent brightness ramp, with regression tests
    - The fade_context rule of resolve applies over the continuous brightness ramp next to a detected fade-in or fade-out (cap 30 frames, counter-movement tolerance 2 levels); reported fade intervals unchanged.
    - Only hard-cut candidates whose gray_diff did not pass are suppressed; they stay listed with reason `fade_context`. Frozen thresholds and DEFAULT_FINGERPRINT unchanged.
    - Regression cases: orange fade (7 false cuts removed), colour-only cut on a flat background, brightness hard cut, brightness hard cut near a fade boundary, colour-only cut inside a brightness ramp (characterized, not hidden), crossfade, flashes, noise.
    - Recompute the frozen baseline with the same matching rules and tolerance; report before/after. FAST and targeted tests only.
    - _Requirements: 5.11-5.15, 9.4, 9.5, 15.21, 17.1-17.6_

- [x] 13. Checkpoint C.3: final acceptance
  - [x] 13.1 Add missing fade-context boundary tests
    - Verify and, only where missing, test: resolve with hard_fades=None keeps previous behaviour; hard cuts use the extended fade context; gradual transitions use the detected fade intervals; plateau stop after two consecutive non-maximum frames; a one-frame plateau does not stop the ramp; counter-movement at and beyond 2 levels; the 30-frame cap; brightness cuts near and inside fade contexts stay detectable; colour-only cut inside a ramp stays a documented limitation. No refactor unless a blocking defect is found.
    - _Requirements: 5.11-5.15, 9.4, 9.5_
  - [x] 13.2 Run the final regression and recompute the frozen baseline
    - FULL CP-6A reference suite once, CP-5 editing suite once, validate_spec_format on the three spec documents; recompute the frozen baseline; confirm fingerprint unchanged and byte-identical determinism.
    - _Requirements: 15.13, 15.16, 17.1-17.6_

- [x] 14. CP-6A.1: real-video precision recovery (local-prominence gate)
  - [x] 14.1 Preflight the prominence rule on existing development-reference diagnostics
    - [Private diagnostic comparison omitted. The development reference informed tuning.]
    - _Requirements: 5.21, 17.1-17.6_
  - [x] 14.2 Implement the gate, its parameters, evidence and diagnostics
    - `cuts.prominence_window_frames`, `prominence_eligible`, `apply_prominence`; resolve rule 3 `local_prominence`; `prominence` evidence on eligible candidates and suppressed entries; `diagnostics.prominence_gate`; four `prominence_*` parameters with ranges; new DEFAULT_FINGERPRINT; `ANALYZER_VERSION` 1.0.0 -> 1.1.0 (schema unchanged).
    - _Requirements: 5.5, 5.12-5.15, 5.21, 5.22, 18.1-18.3_
  - [x] 14.3 Add targeted deterministic tests in `test_editing_reference_prominence.py`
    - Isolated sparse cut, sustained alternating motion, large cut in motion, equal-luma colour cut in motion, rapid static montage, duplicate cadence with one cut, the adversarial all-floor-passing case, time windows at 24, 30, 60 and 30000/1001 fps, boundaries, equality, insufficient support, invalid parameters, order independence, evidence and diagnostics, fingerprint, flash, fade-context and gradual preservation. Run the CP-6A FAST and FOCUSED tiers.
    - _Requirements: 5.21, 5.22, 18.3, 21_
  - [x] 14.4 Re-evaluate the development reference
    - Check determinism, validation, privacy and unchanged audio fields. [Private evaluation procedure omitted.] Full CP-5 and CP-6A regressions are deferred to final acceptance.
    - _Requirements: 16, 17.1-17.6_

## Notes

- Test tasks are required and sit inside the sub-tasks that implement the code; no task is optional.
- Test files: `test_editing_reference_core.py` (Properties 3 to 6, 11, 18, 26, 29, 31), `test_editing_reference_analysis.py` (Properties 1, 2, 7 to 9, 12 to 17, 19 to 23, 25, 27, 28), `test_editing_reference_io.py` (Properties 10, 24, 30) and `test_editing_reference_fixtures.py` (lavfi fixtures, determinism, privacy and the baseline evaluation class). Tests that need FFmpeg or ffprobe are marked `skipUnless(HAVE_FFMPEG)`; all fixtures are generated with `lavfi` and no test reads `test-media/`.
- Technical debt: the package reuses the private helper `qa._tool` to locate FFmpeg and ffprobe (resolved decision N), as `music.py` already does. `qa.run_ffmpeg` and `qa.probe` also resolve tools through it. A public tool-resolution function in `qa.py` is a later, separate change; `find_tools` takes the lookup as a parameter so that change touches one default argument.
- The nominal frame rate is the reduced `r_frame_rate`; `avg_frame_rate` is only a fallback. Every Review_Item `field` is a real dotted path in the same document.
- Defaults are first guesses derived from synthetic fixtures only. Tuning happens only after the proof of concept, in a separate change that reports baseline and tuned results side by side.
- The workflow only creates spec documents. Run tasks from this file to implement.
- Memory rule for FFmpeg integration: process frames as a stream. Never accumulate decoded frames (full-resolution or downscaled); keep only the compact per-frame feature series (luma, `gray_diff`, `hist_diff`, 64-bin histogram) and the previous frame's gray plane and histogram.
- Checkpoint A (pure Python, no FFmpeg): tasks 1.1 to 1.3 and 2.1 to 2.4, closed by checkpoint task 3. Task 2.1 also adds the pure per-frame byte functions of `signals.py` and Property 25 (in the analysis test file); `signals.extract` stays in task 4.2.
- Checkpoint A.1 (algorithm stabilization, pure Python, no FFmpeg): tasks 8.1 to 8.3. Decisions: gradual trimming (provisional), near-miss ordering by serialized strength, final-survivor `kept_frame`, and `luma_delta_mad_floor` (new `DEFAULT_FINGERPRINT`). Checkpoint B starts only after A.1 approval.
- Test tiers (Requirement 21): `UNSPOKEN_TEST_TIER` = `fast` | `focused` | `full` (unset = `full`). Run `fast` after small edits, `focused` after finishing a module, `full` once at the end of a checkpoint; after a failing `full` run, rerun only the failing tests after the fix, then one final `full` run. `fast` is a development tier and is never checkpoint evidence. Task 9 comes after Checkpoint A.1 and before Checkpoint B.
- Checkpoint B is executed incrementally and never accesses a private reference video (only lavfi-generated media in temporary directories). Slice B.1 = tasks 4.1 and 4.2, with a minimal end-to-end smoke (probe, frame_timing, extract, cuts.detect, resolve on a generated hard-cut fixture, no pipeline or CLI); stop for user approval after B.1. Slice B.2 = tasks 4.3 and 4.4 (audio measure and rhythm, pipeline and CLI end to end). Slice B.3 = tasks 4.5, 4.6 and checkpoint task 5.
- Checkpoint B (FFmpeg integration): tasks 4.1 to 4.6, closed by checkpoint task 5. It verifies the grayscale fixture pixel format reported by ffprobe (task 4.5) and the streaming memory behaviour of `signals.extract`.
- Checkpoint C: tasks 6.1 to 6.3 (baseline evaluation, regression, protection checks). Task 7.1 waits on user input.
- Decisions resolved before implementation: 64-bin histogram with half-L1 distance, frozen initial defaults and confidence constants, parameter ranges, and `invalid_parameters` as the eleventh error code. The gradual-transition design (ranking, scaled step tolerance, trimming) is approved at Checkpoint A.1 and is backed by the deterministic tests of tasks 2.1, 2.2 and 8.1. Grayscale sources record `colour.available: false`, `signals_available` and `coverage` and invent no colour confidence.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "2.1"] },
    { "id": 2, "tasks": ["1.3", "2.2"] },
    { "id": 3, "tasks": ["2.3"] },
    { "id": 4, "tasks": ["2.4"] },
    { "id": 5, "tasks": ["8.1"] },
    { "id": 6, "tasks": ["8.2"] },
    { "id": 7, "tasks": ["8.3"] },
    { "id": 8, "tasks": ["9.1"] },
    { "id": 9, "tasks": ["9.2"] },
    { "id": 10, "tasks": ["4.1"] },
    { "id": 11, "tasks": ["4.2"] },
    { "id": 12, "tasks": ["4.3"] },
    { "id": 13, "tasks": ["4.4"] },
    { "id": 14, "tasks": ["4.5"] },
    { "id": 15, "tasks": ["4.6"] },
    { "id": 16, "tasks": ["6.1"] },
    { "id": 17, "tasks": ["6.2", "6.3"] },
    { "id": 18, "tasks": ["7.1"] }
  ,
    { "id": 99, "tasks": ["10.1"] }
  ,
    { "id": 100, "tasks": ["11.1"] }
  ,
    { "id": 101, "tasks": ["12.1"] }
  ,
    { "id": 102, "tasks": ["13.1"] },
    { "id": 103, "tasks": ["13.2"] }
  ,
    { "id": 104, "tasks": ["14.1"] },
    { "id": 105, "tasks": ["14.2"] },
    { "id": 106, "tasks": ["14.3"] },
    { "id": 107, "tasks": ["14.4"] }
  ]
}
```
