"""Private, source-bound pacing profile and restricted transfer projection."""

from dataclasses import asdict
from fractions import Fraction
from pathlib import Path
import hashlib

from backend.editing.reference.timeline import build_shots, pace
from backend.editing.reference.timebase import CfrTimeline
from .binding import load_analysis
from .canonical import canonical_hash, sha256_hex
from .expand import expand
from .params import InterpretationParameters
from .review import parse_review


SCHEMA = "ReferenceStyleProfileV1"
DEFERRED = ("continuous_composition", "compound_lighting_effects", "transition_execution",
            "typography", "audio", "multi_shot_composition")
BANDS_MS = (0, 500, 1000, 2000, 4000)


def build_profile(source, expected_sha256, analysis_bytes, scope, *, review_bytes=None):
    """Project saved analysis without invoking a decoder or detector."""
    with Path(source).open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != expected_sha256:
        raise ValueError("Reference source digest mismatch")
    analysis = load_analysis(analysis_bytes)
    binding = analysis.binding
    doc = analysis.document()
    if binding.asset_id != "paris-video-" + digest[:10] or doc["timebase"]["frame_rate_class"] != "cfr":
        raise ValueError("Saved analysis does not bind the expected source and CFR grid")
    lo, hi = scope
    if type(lo) is not int or type(hi) is not int or not 0 <= lo < hi <= binding.frame_count:
        raise ValueError("Invalid analysis scope")
    timeline = CfrTimeline(binding.fps_num, binding.fps_den, hi - lo)
    rows = [c for c in analysis.candidates if c.section == "accepted" and lo < c.frame < hi]
    selected = [(c.frame, c.kind) for c in rows]
    annotations, regions, decisions = [], [], []
    reviewed = review_bytes is not None
    if reviewed:
        review = parse_review(review_bytes)
        if (review.scope.start_frame, review.scope.end_frame) != (lo, hi):
            raise ValueError("Review scope mismatch")
        resolved = expand(review, analysis, InterpretationParameters())
        if resolved.unresolved_ids or resolved.pending_region_edges:
            raise ValueError("Review has unresolved evidence")
        selected = [(b.frame, "gradual_transition" if b.transition_kind == "gradual" else "hard_cut")
                    for b in resolved.boundaries]
        regions = [asdict(region) for region in review.regions]
        annotations = [asdict(annotation) for annotation in review.annotations]
        decisions = [asdict(record) for record in resolved.records]
        decisions.extend(dict(decision="added_boundary", **asdict(boundary))
                         for boundary in resolved.boundaries if boundary.candidate_id is None)
    shots = build_shots([(f - lo, kind) for f, kind in selected], hi - lo)
    ordinary = [shot for shot in shots if not any(
        shot.start_frame + lo < region["end_frame"] and shot.end_frame + lo > region["start_frame"]
        for region in regions)]
    hard = [frame for frame, kind in selected if kind == "hard_cut"]
    durations = [shot.duration_frames for shot in ordinary]
    stats = pace(durations, len(hard), hi - lo, timeline, None)
    bins = [0] * len(BANDS_MS)
    for duration in durations:
        milliseconds = Fraction(duration * 1000 * binding.fps_den, binding.fps_num)
        bins[max(index for index, edge in enumerate(BANDS_MS) if milliseconds >= edge)] += 1
    phases = {}
    splits = [lo, lo + (hi - lo) // 3, lo + 2 * (hi - lo) // 3, hi]
    for name, begin, end in zip(("opening", "middle", "closing"), splits, splits[1:]):
        if begin < end:
            count = sum(begin <= frame < end for frame in hard)
            phases[name] = dict(frames=end - begin, hard_cuts=count,
                                cuts_per_second=pace([], count, end - begin, timeline, None)["cuts_per_second"])
    emphasis = [name for name in ("opening", "closing") if name in phases
                and phases[name]["hard_cuts"] >= 2
                and 2 * phases[name]["hard_cuts"] * (hi - lo) >= 3 * len(hard) * phases[name]["frames"]]
    median = stats["median_frames"]
    median_ms = None if median is None else round(Fraction(str(median)) * 1000 * binding.fps_den / binding.fps_num)
    visual = doc["visual_statistics"]
    fades = {key: visual[key] for key in ("fade_in_candidate", "fade_out_candidate")
             if visual[key] is not None}
    measured = dict(scope=[lo, hi], excluded=[span for span in ([0, lo], [hi, binding.frame_count]) if span[0] < span[1]],
                    candidates=[dict(id=c.candidate_id, frame=c.frame, kind=c.kind,
                                     confidence=c.entry().get("confidence"), interval=c.entry().get("interval")) for c in rows],
                    selected_boundaries=selected, ordinary_shots=stats, median_hold_ms=median_ms,
                    duration_histogram=dict(edges_ms=BANDS_MS, counts=bins), phases=phases,
                    transition_evidence=dict(selected_gradual=sum(kind == "gradual_transition" for _, kind in selected),
                                             whole_source_fade_candidates=fades, effect_detector=doc["effect_candidates"]["status"]),
                    reviewed_regions=regions, reviewed_annotations=annotations)
    return dict(schema=SCHEMA, source=dict(source_sha256=digest, **binding.to_json(),
                                           ffmpeg_version=doc["parameters"]["ffmpeg_version"]),
                basis="human_reviewed" if reviewed else "automatic",
                review=dict(sha256=sha256_hex(review_bytes), decisions=decisions) if reviewed else None,
                measured=measured,
                inferred=dict(rule="pacing-thresholds-v1", pace=("fast" if median_ms < 1200 else "observational")
                              if median_ms is not None and len(durations) >= 4 else "unavailable",
                              hold_preference="short" if median_ms is not None and median_ms < 1200 else
                              "longer" if median_ms is not None else "unavailable",
                              variability_stddev_frames=stats["stddev_frames"], emphasis=emphasis,
                              transition_preference="unavailable",
                              confidence="review_bound" if reviewed else "heuristic",
                              uncertainty=["cut_quality_and_scope_dependence", "transfer_usefulness_unverified"],
                              evidence=["ordinary_shots", "duration_histogram", "phases"]),
                transferable=dict(status="unapproved", approved_traits=None, deferred=DEFERRED))


def validate_profile(profile, source, expected_sha256, analysis_bytes, scope, *, review_bytes=None):
    """Validate the full document by rederivation from exact bound evidence."""
    expected = build_profile(source, expected_sha256, analysis_bytes, scope, review_bytes=review_bytes)
    if canonical_hash(profile) != canonical_hash(expected):
        raise ValueError("Invalid or stale reference style profile")


def approved_projection(profile, approval, *, expected_profile_sha256, expected_revision):
    """Emit only bounded traits after an explicit, current human approval."""
    if (expected_profile_sha256 != canonical_hash(profile) or profile.get("schema") != SCHEMA
            or profile.get("basis") != "human_reviewed" or not profile.get("review")
            or type(expected_revision) is not int or expected_revision < 0
            or not isinstance(approval, dict)
            or set(approval) != {"profile_sha256", "review_sha256", "revision", "origin", "strength_percent", "traits"}
            or approval["profile_sha256"] != expected_profile_sha256
            or approval["review_sha256"] != profile["review"]["sha256"]
            or type(approval["revision"]) is not int or approval["revision"] != expected_revision
            or approval["origin"] != "user_confirmed"
            or type(approval["strength_percent"]) is not int or not 0 <= approval["strength_percent"] <= 100):
        raise ValueError("Missing, invalid or stale human style approval")
    traits = approval["traits"]
    if (not isinstance(traits, list) or not 1 <= len(traits) <= 2
            or any(trait not in ("duration_bands", "emphasis") for trait in traits)
            or len(set(traits)) != len(traits)):
        raise ValueError("Unsupported transferable trait selection")
    counts = profile["measured"]["duration_histogram"]["counts"]
    emphasis = profile["inferred"]["emphasis"]
    if (len(counts) != len(BANDS_MS) or any(type(n) is not int or n < 0 for n in counts)
            or not sum(counts) or any(name not in ("opening", "closing") for name in emphasis)):
        raise ValueError("Invalid transferable pacing traits")
    if "emphasis" in traits and not emphasis:
        raise ValueError("Opening or closing emphasis is unavailable")
    result = dict(schema="ApprovedStyleSelectionV1", approval_sha256=canonical_hash(approval),
                  strength_percent=approval["strength_percent"])
    if "duration_bands" in traits:
        result.update(duration_bands_ms=BANDS_MS, duration_band_weights=[round(n / sum(counts), 6) for n in counts])
    if "emphasis" in traits:
        result["emphasis"] = list(emphasis)
    return result
