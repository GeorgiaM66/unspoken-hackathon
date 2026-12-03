# Implementation Plan: Milestone 3B-2b — Human Timing Review and Composition Retiming

## Overview

This plan adds a human timing-review workflow on top of the 3B-2a silence-suggested alignment, then retimes the CompositionPlan from the reviewed alignment. Work proceeds in four layers: the alignment review model (`backend/app/alignment.py`), the alignment review CLI (`backend/samples/align_narration.py`), CompositionPlan integration (`backend/app/composition.py`), and a `retime` subcommand in `backend/samples/compose_plan.py`. Python 3.13, stdlib `unittest`, Windows. Baseline commit `a620622fb950e32a8dd680f27f91634f3c52497d`; baseline suite is 357 run, 356 pass, 1 skip.

## Constraints

- Confirmation fingerprints are consistency and staleness checks. They are NOT proof of human identity and NOT cryptographic authentication. Code, docstrings and notes must not claim that SHA-256 prevents intentional JSON forgery.
- Only explicit CLI operations (`confirm-boundary`, `confirm-boundaries --ids`) create `user_confirmed` records. Generators and `AlignmentResult.from_generated_dict` never do.
- Fidelity statuses are `unverified`, `user_verified`, `mismatch_found`. Never produce `externally_verified`.
- Confirmed sample positions are exact audio samples and are NEVER modified to satisfy frame alignment (1600 samples/frame at 48 kHz / 30 fps). A zero-frame shot is refused with a clear error.
- CaptionCue refinement stays in 3B-2c (out of scope). Keep Narration, VisualShot and CaptionCue tracks separate.
- Legacy 3B-1 CompositionPlan JSON (`char_share_v1`, all estimated) and 3B-2a AlignmentResult JSON must load with unchanged meaning. Legacy `measured` status and `silence_align_v1` method are not reinterpreted. A new method `reviewed_alignment_v1` is added.
- Do not modify StoryPlan or NarrationPlan schemas or fingerprints, or TTS, renderer or audio code. No new dependencies, no network, no paid APIs, no TTS, no rendering.
- Tests use synthetic fixtures only and a socket guard. Private story content never appears in tracked files or stdout.
- Do not read anything under `outputs/`, except the read-only inspection in task 7. Preserve existing `outputs/` and the approved WAV byte-identically (sha256 `bb7300210cf0cc51dd04c30af438a28831f3067c9176129d3aa053778740253d`; outputs snapshot at `$env:TEMP\r_outputs_before.txt`).
- No staging, commits or pushes.

## Tasks

- [x] 1. Alignment review model in alignment.py
  - [x] 1.1 Add confirmation record, fingerprint and relaxed validation
    - Add a confirmation record type bound to: selected sample, boundary ID (`after_claim_id`), `audio_sha256`, narration fingerprint / `narration_text_sha256`, manifest and storyplan fingerprints, estimate hash, and base alignment hash
    - Compute a deterministic fingerprint over those fields; document it strictly as a consistency/staleness check, not authentication or identity proof
    - Relax `AlignmentResult.validate`/`from_dict` to accept `user_confirmed` only with a well-formed, consistent, non-stale confirmation record; replace the '3B-2a' rejection messages
    - Reject malformed, inconsistent or stale confirmation records on load with clear errors
    - Keep `from_generated_dict` rejecting any `user_confirmed` input
    - Keep 3B-2a AlignmentResult JSON loading with unchanged meaning
    - _Requirements: 1, 3, 4, 10_
  - [x] 1.2 Implement per-boundary and explicit-ID batch confirm
    - Add a function returning a NEW AlignmentResult confirming one boundary at a chosen sample (from `--seconds` or `--sample`, converted to exact samples)
    - Add a batch function taking an explicit list of IDs; no "all" shortcut; unknown or duplicate IDs are errors
    - Validate strictly increasing order within (0, audio_samples), minimum claim duration and sample bounds before returning
    - Never mutate the input result
    - _Requirements: 1, 4, 10_
  - [x] 1.3 Add fidelity action with source binding and review rollup
    - Add an explicit fidelity function setting `unverified`, `user_verified` or `mismatch_found`; `user_verified` and `mismatch_found` records bind `audio_sha256` and `narration_text_sha256`
    - A stale binding is rejected or treated as `unverified` explicitly, never silently as verified
    - Timing confirmation, retiming and ordinary saving never change fidelity; `mismatch_found` is cleared only by an explicit fidelity action
    - Compute `alignment_review_status = user_confirmed` only when every required boundary is `user_confirmed`; otherwise `unreviewed`
    - _Requirements: 1, 3, 4, 10_
  - [x] 1.4 Add frame mapping and timing validation helpers
    - Add helpers mapping exact samples to video frames at 1600 samples/frame as a separate step that does not alter samples
    - Validate strictly increasing boundaries within (0, audio_samples), minimum claim duration, no zero-frame shots, no overlaps, and contiguous coverage 0..total_frames
    - Raise a clear error on zero-frame shots instead of nudging samples
    - _Requirements: 2, 4, 10_
  - [x] 1.5 Write unit tests in test_alignment.py (with alignment_fixtures.py)
    - Confirmation fingerprint binding to sample, boundary ID and each source hash
    - Stale-source invalidation (audio hash change, narration hash change) for confirmations and for fidelity
    - Ordering, sample bounds, minimum claim duration and zero-frame refusal
    - Confirmed samples unchanged by frame mapping
    - Rejection of malformed and inconsistent confirmations, and of `user_confirmed` in generated input
    - Fidelity unchanged by timing confirmation; `mismatch_found` not cleared implicitly
    - Legacy 3B-2a alignment JSON loads unchanged
    - Include a socket guard; synthetic fixtures only
    - _Requirements: 1, 2, 4, 10_

- [x] 2. Alignment review CLI in align_narration.py
  - [x] 2.1 Add `boundaries` subcommand
    - Emit a metadata-only report: `after_claim_id`, estimated, suggested and confirmed sample and seconds, shift, reasons, margin, status
    - No narration text and no private paths in output
    - _Requirements: 3, 9, 10_
  - [x] 2.2 Add `labels` subcommand
    - Export Audacity labels as `start<TAB>end<TAB>claim_id`, IDs only, written to a create-only file
    - Refuse to overwrite an existing file; no text or paths in labels or stdout
    - _Requirements: 2, 3, 9, 10_
  - [x] 2.3 Add `confirm-boundary`, `confirm-boundaries` and `fidelity` subcommands
    - `confirm-boundary --after ID [--seconds T | --sample S]`
    - `confirm-boundaries --ids A B ...` with no "all" option; a batch writes exactly ONE new version
    - `fidelity` sets the explicit fidelity status
    - Every review op writes a new create-only `alignment.v{N}.json`; an existing version is never overwritten and the attempt is refused
    - No frontend or browser app
    - _Requirements: 1, 2, 3, 10_
  - [x] 2.4 Write CLI tests in test_align_narration_cli.py
    - Batch creates exactly one version; refused overwrite of an existing version
    - `boundaries` and `labels` output contain no text or paths
    - Fidelity CLI action and mismatch persistence across saves
    - Confirm via `--seconds` and `--sample` yields exact samples
    - Socket guard; synthetic fixtures only
    - _Requirements: 1, 2, 3, 9, 10_

- [x] 3. CompositionPlan integration in composition.py
  - [x] 3.1 Add new timing method and legacy compatibility
    - Add `reviewed_alignment_v1` to `TIMING_METHODS` with status handling for reviewed timings (`user_confirmed`)
    - Update `SourceBinding`/`CompositionContext` rules so `char_share_v1` still requires no alignment hash and `reviewed_alignment_v1` requires the reviewed alignment hash
    - Keep `char_share_v1`, `silence_align_v1`, `estimated`, `measured` loading with unchanged meaning; do not reinterpret legacy values
    - _Requirements: 1, 5, 10_
  - [x] 3.2 Implement retime from a reviewed alignment
    - Extend `CompositionPlan.retime` to take a reviewed AlignmentResult and apply exact confirmed samples via the frame-mapping step
    - Refuse zero-frame shots with a clear error; never adjust confirmed samples
    - Preserve unchanged VisualShot approvals (via `_shot_binding`) and clear CompositionPlan approval
    - Carry fidelity unchanged; `mismatch_found` survives retime
    - Keep Narration, VisualShot and CaptionCue tracks separate; no caption refinement
    - _Requirements: 1, 2, 4, 5, 10_
  - [x] 3.3 Add approval gate
    - Block final approval and `check_export_eligibility` until every required boundary is `user_confirmed` with valid non-stale confirmations and fidelity is `user_verified` with a non-stale binding
    - `mismatch_found` and `unverified` block approval
    - Existing StoryPlan, NarrationPlan and shot-review gates continue to apply
    - _Requirements: 1, 2, 6, 10_
  - [x] 3.4 Write unit tests in test_composition.py (with composition_fixtures.py)
    - Legacy 3B-1 plan JSON loads unchanged
    - Retime preserves shot approvals and clears plan approval
    - Zero-frame refusal and confirmed samples unchanged by frame mapping
    - Fidelity mismatch blocks approval and survives retime and save
    - Stale audio/narration hash invalidates confirmations and fidelity at the gate
    - Socket guard; synthetic fixtures only
    - _Requirements: 1, 2, 5, 6, 10_

- [x] 4. compose_plan.py retime subcommand
  - [x] 4.1 Implement `retime` subcommand
    - Load the existing plan and a reviewed alignment, call `CompositionPlan.retime`, and write a new `composition.v{N}.json` via `_save_version` (create-only)
    - Report only metadata (counts, IDs, versions); no narration text or private paths in stdout
    - Refuse with a clear error on zero-frame shots, stale sources or unreviewed boundaries
    - _Requirements: 2, 5, 9, 10_
  - [x] 4.2 Write CLI tests in test_compose_plan_cli.py
    - Retime writes a new version and refuses overwrite
    - Shot approvals preserved and plan approval cleared in the saved file
    - Zero-frame refusal leaves no file written
    - Output contains no text or paths
    - Socket guard; synthetic fixtures only
    - _Requirements: 2, 5, 9, 10_

- [x] 5. Checkpoint - Full offline suite
  - Run `python -m unittest discover -s backend/tests` and record exact totals (run, passed, failed, skipped) against the baseline of 357 run, 356 pass, 1 skip plus the new tests
  - Fix any failures; ask the user if questions arise
  - _Requirements: 10_

- [x] 6. Synthetic end-to-end smoke
  - [x] 6.1 Run a synthetic smoke in a temp `outputs/smoke-*` directory
    - Build synthetic inputs, run alignment, `boundaries`, `labels`, `confirm-boundaries`, `fidelity`, then `compose_plan.py retime`, and check the approval gate
    - Assert exactly one version per batch and the expected `composition.v{N}.json`
    - Delete the temp `outputs/smoke-*` directory afterward; confirm no other `outputs/` entries changed
    - _Requirements: 2, 3, 5, 6, 10_

- [x] 7. Read-only real inspection and close-out
  - [x] 7.1 Read-only real inspection
    - Run the metadata-only `boundaries` listing against real data with no writes
    - Verify the approved WAV sha256 equals `bb7300210cf0cc51dd04c30af438a28831f3067c9176129d3aa053778740253d`
    - Compare the current outputs listing to `$env:TEMP\r_outputs_before.txt` and confirm it is unchanged
    - _Requirements: 3, 9, 10_
  - [x] 7.2 Privacy scan and notes
    - Scan changed and new tracked files plus `.kiro/notes/3b2b-review.md` for private story content, absolute private paths and claims that SHA-256 prevents forgery; report metadata only
    - Write `.kiro/notes/3b2b-review.md` stating that fingerprints are consistency checks, not authentication
    - Do not stage, commit or push
    - _Requirements: 7, 8, 9, 10_

## Notes

- Dependencies are sequential top to bottom; sub-tasks writing the same file are ordered within their task.
- Checkpoints ensure incremental validation.

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2"] },
    { "id": 2, "tasks": ["1.3"] },
    { "id": 3, "tasks": ["1.4"] },
    { "id": 4, "tasks": ["1.5"] },
    { "id": 5, "tasks": ["2.1"] },
    { "id": 6, "tasks": ["2.2"] },
    { "id": 7, "tasks": ["2.3"] },
    { "id": 8, "tasks": ["2.4"] },
    { "id": 9, "tasks": ["3.1"] },
    { "id": 10, "tasks": ["3.2"] },
    { "id": 11, "tasks": ["3.3"] },
    { "id": 12, "tasks": ["3.4"] },
    { "id": 13, "tasks": ["4.1"] },
    { "id": 14, "tasks": ["4.2"] },
    { "id": 15, "tasks": ["6.1"] },
    { "id": 16, "tasks": ["7.1"] },
    { "id": 17, "tasks": ["7.2"] }
  ]
}
```