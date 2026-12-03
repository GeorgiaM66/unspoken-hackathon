"""Bounded 30 fps picture pacing for the offline 2C.2A comparison."""
from bisect import bisect_left
from itertools import accumulate
import re
from statistics import mean, median

FPS = 30
WINDOW = 45
EVENT_RADIUS = 4


def nearest(points, value):
    i = bisect_left(points, value)
    return min((abs(point - value) for point in points[max(0, i - 1):i + 1]), default=float("inf"))


def excerpt_rhythm(analysis, start, duration):
    end = start + duration
    beats = [x - start for x in analysis["beats_seconds"] if start <= x < end]
    onsets = [x - start for x in analysis["onsets_seconds"] if start <= x < end]
    energy = analysis["rms_per_second"][start:end]
    if len(energy) != duration:
        raise ValueError("Audio analysis does not cover the comparison excerpt.")
    support = lambda events: round(mean(nearest(onsets, x) <= .055 for x in events), 3) if events else None
    usable = analysis["status"] == "estimated" and len(beats) >= 6 and support(beats) >= .65
    intervals = [b - a for a, b in zip(beats, beats[1:])]
    midpoint = [(a + b) / 2 for a, b in zip(beats, beats[1:])]
    return dict(usable=usable, beats=beats, onsets=onsets, energy=energy,
                median_beat_interval=round(median(intervals), 3) if intervals else None,
                onset_support=dict(grid=support(beats), half_even=support(beats[::2]),
                                   half_odd=support(beats[1::2]), subdivisions=support(midpoint)))


def allocate_frames(base, minimums, rhythm, *, maximums=None):
    """Keep the scene order/count, honoring reading and total-duration constraints."""
    if len(base) != len(minimums) or any(a < b for a, b in zip(base, minimums)):
        raise ValueError("The source pacing violates a reading floor.")
    if rhythm is None:
        return list(base)
    total = sum(base)
    targets = list(accumulate(base))
    energy = rhythm["energy"]
    typical = median(energy)
    low, high = min(energy), max(energy)
    scale = max(high - low, .01)
    # Shorten high-energy pictured spans relative to the base, then preserve exact output duration.
    start = 0
    offsets = []
    for end in targets:
        local = energy[start // FPS:(end + FPS - 1) // FPS]
        offsets.append(-28 * (mean(local) - typical) / scale)
        start = end
    center = mean(offsets)
    preferred = list(accumulate(frames + delta - center for frames, delta in zip(base, offsets)))
    beats = [x * FPS for x in rhythm["beats"]] if rhythm["usable"] else []
    onsets = [x * FPS for x in rhythm["onsets"]] if rhythm["usable"] else []

    states = {0: (0., ())}
    for i, target in enumerate(targets):
        choices = [total] if i == len(base) - 1 else range(max(1, target - WINDOW), min(total, target + WINDOW + 1))
        next_states = {}
        for frame in choices:
            best = None
            for previous, (score, path) in states.items():
                span = frame - previous
                if span < minimums[i] or (maximums is not None and span > maximums[i]):
                    continue
                cost = ((span - (base[i] + offsets[i] - center)) / 24) ** 2
                if frame != total:
                    cost += ((frame - preferred[i]) / 30) ** 2
                    cost -= 1.45 * max(0, 1 - nearest(beats, frame) / EVENT_RADIUS)
                    cost -= .55 * max(0, 1 - nearest(onsets, frame) / EVENT_RADIUS)
                option = (score + cost, (*path, frame))
                if best is None or option < best:
                    best = option
            if best is not None:
                next_states[frame] = best
        states = next_states
    if total not in states:
        raise ValueError("No pacing meets the fixed duration and reading floors.")
    return [b - a for a, b in zip((0, *states[total][1]), states[total][1])]

# 2C.2A-R uses a separate visual plan. The fixed-scene baseline above remains intact.
MIN_VISUAL_HOLD = 45
MIN_RHYTHMIC_CLIP = 18
MAX_RHYTHMIC_CLIP = 36
RHYTHMIC_CUT_SCORE = .70
MAX_SHOTS_PER_SCENE = 3


def excerpt_options(analysis, candidates, duration=30):
    """Rank specified windows without assuming tempo or excerpt taste."""
    options = []
    for start in sorted(set(candidates)):
        if start < 0 or start + duration > analysis["duration_seconds"]:
            continue
        rhythm = excerpt_rhythm(analysis, start, duration)
        energy = rhythm["energy"]
        peak = max(energy)
        head = energy[0] / max(.001, peak)
        tail = energy[-1] / max(.001, peak)
        contrast = (max(energy) - min(energy)) / max(.001, peak)
        support = rhythm["onset_support"]["grid"] if rhythm["usable"] else 0
        # A low terminal RMS screens potential openings/endings. Full musical phrase
        # closure and story fit still need listening review.
        score = .55 * support + .25 * contrast + .2 * (1 - (head + tail) / 2)
        options.append(dict(start_seconds=start, end_seconds=start + duration,
                            score=round(score, 4), head_relative_rms=round(head, 3),
                            tail_relative_rms=round(tail, 3), energy_contrast=round(contrast, 3),
                            **rhythm))
    return sorted(options, key=lambda item: (-item["score"], item["start_seconds"]))


def plan_visual_shots(scene_frames, scenes, asset_pool, excerpt=None, *, reference_strength=0.,
                      reference_sha256=None, source_sha256=None, clip_ranges=None):
    """Construct an offline proposal from explicitly reviewed scene asset candidates.

    Each scene supplies a primary asset, ordered relevant alternatives, its caption
    minimum, optional protected narration frame windows, and an optional exact
    manual partition. Caption timing belongs to the scene, not each picture shot.
    """
    if not 1 <= len(scenes) <= 20 or len(scene_frames) != len(scenes) or sum(scene_frames) != 900:
        raise ValueError("Expected approved scenes covering exactly 900 frames.")
    if not 0 <= reference_strength <= .5:
        raise ValueError("Reference transfer strength exceeds the reviewed limit.")
    if reference_strength and (not isinstance(reference_sha256, str) or
                               not re.fullmatch(r"[0-9a-f]{64}", reference_sha256)):
        raise ValueError("Reference-guided timing requires its approved projection digest.")
    if excerpt is not None and (not isinstance(source_sha256, str) or
                                not re.fullmatch(r"[0-9a-f]{64}", source_sha256)):
        raise ValueError("A music excerpt requires its exact source digest.")
    primaries = {scene["primary"] for scene in scenes}
    referenced = primaries | {asset for scene in scenes for asset in scene["alternatives"]}
    if (not 10 <= len(asset_pool) <= 25 or not referenced <= asset_pool.keys()
            or any(not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha)
                   for sha in asset_pool.values())
            or len(set(asset_pool.values())) != len(asset_pool)):
        raise ValueError("A 10–25 distinct asset reviewed visual pool is required.")
    if len({scene["scene_id"] for scene in scenes}) != len(scenes):
        raise ValueError("Duplicate scene identity.")
    # Approved source-clock ranges use the normalized 30 fps source map, and never
    # request a retime. Source-audio metadata belongs to intake, outside the planner.
    clip_ranges = clip_ranges or {}
    if not clip_ranges.keys() <= asset_pool.keys() or any(
            not ranges or any(type(lo) is not int or type(hi) is not int or not 0 <= lo < hi
                              for lo, hi in ranges)
            for ranges in clip_ranges.values()):
        raise ValueError("Invalid approved source clip windows.")
    spent_ranges = {}

    def source_range(asset, hold):
        if asset not in clip_ranges:
            return None
        for lo, hi in clip_ranges[asset]:
            cursor = lo
            for a, b in sorted(spent_ranges.get(asset, ())):
                if a >= cursor + hold:
                    break
                if b > cursor:
                    cursor = b
            if cursor + hold <= hi:
                return cursor, cursor + hold
        return None
    used = set(primaries)
    shots, diagnostics = [], []
    energy = excerpt["energy"] if excerpt else []
    beats = excerpt["beats"] if excerpt and excerpt["usable"] else []
    onsets = excerpt["onsets"] if excerpt else []
    support = excerpt["onset_support"] if excerpt else {}
    half_candidates = [(support.get(key) or 0, index) for index, key in enumerate(("half_even", "half_odd"))]
    half_confidence, half_phase = max(half_candidates)
    accented_beats = beats[half_phase::2] if half_confidence >= .8 else []
    start = 0
    for count, scene in zip(scene_frames, scenes, strict=True):
        end = start + count
        if type(count) is not int or count < max(MIN_VISUAL_HOLD, scene["caption_floor"]):
            raise ValueError("A scene does not meet its caption or visual hold.")
        protected = scene.get("protected_windows", ())
        shot_limit = min(12, max(MAX_SHOTS_PER_SCENE, count // 90 + 1))
        if any(not 0 <= lo < hi <= 900 or lo < start < hi or lo < end < hi for lo, hi in protected):
            raise ValueError("A scene boundary intersects protected narration.")
        eligible = list(dict.fromkeys(asset for asset in scene["alternatives"] if asset not in used))
        candidates = {}
        if excerpt:
            origin = median(energy)
            scale = max(max(energy) - min(energy), .01)
            for instant in sorted(set(beats + onsets)):
                frame = round(instant * FPS)
                if not start + MIN_VISUAL_HOLD <= frame <= end - MIN_RHYTHMIC_CLIP:
                    continue
                if any(lo <= frame < hi for lo, hi in protected):
                    continue
                i = min(len(energy)-1, frame // FPS)
                level = max(0., (energy[i] - origin) / scale)
                rise = max(0., (energy[i] - energy[max(0, i-1)]) / scale)
                # Stronger onsets can be supplied by the local waveform analysis.
                strengths = excerpt.get("onset_strengths", {})
                onset_score = strengths.get(round(instant, 3), .35 if nearest(onsets, instant) <= .035 else 0.)
                beat = .24 if nearest(beats, instant) <= .035 else 0.
                accent = .10 if nearest(accented_beats, instant) <= .035 else 0.
                score = .48*level + .30*rise + .26*onset_score + beat + accent
                if score >= .56:
                    candidates[frame] = max(score, candidates.get(frame, 0.))
        def hold_allowed(asset, frame, stop):
            hold = stop - frame
            if hold >= MIN_VISUAL_HOLD:
                return True
            # Short accents require independently reviewed video, a strong local
            # event, reliable rhythm, and a real source window. No photo flashes.
            if asset not in clip_ranges or not excerpt or not excerpt["usable"] or hold < MIN_RHYTHMIC_CLIP:
                return False
            threshold = RHYTHMIC_CUT_SCORE if hold <= MAX_RHYTHMIC_CLIP else .62
            return candidates.get(frame, 0) >= threshold

        selected = []
        if "manual" in scene:
            manual = scene["manual"]
            if not 1 <= len(manual) <= shot_limit:
                raise ValueError("Invalid manual shot count.")
            entries = [(start, scene["primary"]), *manual[1:]]
            if manual[0] != entries[0] or any(a not in {scene["primary"], *scene["alternatives"]} for _, a in entries):
                raise ValueError("Manual shot must use a reviewed scene asset.")
            if any(any(lo <= f < hi for lo, hi in protected) for f, _ in entries[1:]):
                raise ValueError("Manual cut intersects protected narration.")
        else:
            for frame, _ in sorted(candidates.items(), key=lambda item: (-item[1], item[0])):
                if len(selected) >= min(len(eligible), shot_limit - 1):
                    break
                if all(abs(frame-other) >= MIN_RHYTHMIC_CLIP for other in selected):
                    selected.append(frame)
            tails = []
            stop = end
            for frame in sorted(selected, reverse=True):
                asset = next((a for a in eligible if hold_allowed(a, frame, stop)
                              and (a not in clip_ranges or source_range(a, stop-frame))), None)
                if asset:
                    tails.append((frame, asset))
                    eligible.remove(asset)
                    stop = frame
            entries = [(start, scene["primary"]), *reversed(tails)]
        for (frame, asset), stop in zip(entries, [*(f for f, _ in entries[1:]), end], strict=True):
            if not hold_allowed(asset, frame, stop):
                raise ValueError("A proposed or manual shot violates the minimum hold.")
            # Motion remains deliberately conservative. Tight montage shots stay static.
            source = source_range(asset, stop-frame)
            if asset in clip_ranges and not source:
                raise ValueError("A video shot exceeds its approved unused source interval.")
            motion = "source" if source else "slow_zoom_in" if stop-frame >= 120 and scene.get("safe_motion") else "static"
            shot = dict(scene_id=scene["scene_id"], asset_id=asset, start_frame=frame, end_frame=stop,
                        motion=motion, manual="manual" in scene, kind="video" if source else "photo")
            if source:
                spent_ranges.setdefault(asset, []).append(source)
                shot.update(source_frames=list(source), source_audio="mute")
            shots.append(shot)
            used.add(asset)
        diagnostics.append(dict(scene_id=scene["scene_id"], start_frame=start, end_frame=end,
                                eligible_alternatives=len(eligible), candidates=len(candidates),
                                selected_interior_cuts=len(entries)-1))
        start = end
    return dict(schema="EditorialVisualPlanV1", total_frames=900, fps=FPS, asset_pool=dict(asset_pool), scenes=diagnostics,
                reference=None if not reference_strength else
                dict(selection_sha256=reference_sha256, strength=reference_strength),
                shots=shots, music=None if excerpt is None else dict(
                    source_sha256=source_sha256, start_seconds=excerpt["start_seconds"],
                    end_seconds=excerpt["end_seconds"], usable_beat_grid=excerpt["usable"]))
