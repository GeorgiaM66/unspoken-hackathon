"""Immutable CompositionPlan: narration-first timing, visual shots and caption cues.

Milestone 3B-1. Offline and deterministic: no FFmpeg, alignment, rendering or
network. StoryPlan and NarrationPlan are read only; their schemas, approval
fingerprints and validation are unchanged.

Three independent tracks, all anchored to narration claims:
- ClaimTiming: provisional per-claim audio sample spans (3B-1: 'estimated').
- VisualShot: a contiguous claim range shown with one asset or a neutral card.
- CaptionCue: an exact character-range partition of one claim's approved text.
Frames are derived from timing. Re-timing (3B-2) moves frames without changing
visual assignments, so shot approvals bind assignments, not frames.

Visual basis is an evidence relationship type, never a probability. It is always
recomputed from actual evidence links and is never accepted as input. Plan files
store claim IDs and character offsets, never narration text. Hashes detect stale
local approvals; they are not signatures or user authentication.
"""
from dataclasses import asdict, dataclass, fields, replace
import hashlib
import json
import math
import re

from backend.app.narration import NarrationPlan, _emotional_wording
from backend.app.storyplan import AssetManifest, StoryPlan, StoryPlanError, choice, identifier

FPS = 30
SAMPLE_RATE = 48000
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS
WIDTH, HEIGHT = 720, 1280
MIN_SHOT_FRAMES = 2 * FPS
LONG_SHOT_FRAMES = 12 * FPS
CUE_LINE_CHARS = 24
CUE_MAX_LINES = 2
CUE_MAX_CHARS = CUE_LINE_CHARS * CUE_MAX_LINES
NEUTRAL_CARD_COLOR = '#101010'
# 3C-4B-4M: restrained still-photo motion, the same presets as the StoryPlan renderer. Presentation only:
# never evidence, never part of a shot's assignment binding, and never on neutral cards.
SHOT_MOTIONS = ('static', 'slow_zoom_in', 'slow_zoom_out', 'gentle_pan')
# 3D-1B: per-shot framing. Presentation only, like motion: never evidence, never part of a shot's
# assignment binding, never on neutral cards, and never chosen automatically. full_bleed is the
# default and is omitted from serialization, so legacy plans keep identical bytes and fingerprints.
FRAMINGS = ('full_bleed', 'editorial')
MOTION_CROP_REVIEW = 'MOTION_CROP_EVIDENCE_VISIBILITY'
VISUAL_REVIEW_NOTE = ('Plan-level visual review covers evidence visibility and misleading emphasis introduced '
                      'by framing and motion preset.')
TIMING_METHODS = ('char_share_v1', 'silence_align_v1', 'reviewed_alignment_v1')
TIMING_STATUSES = ('estimated', 'measured', 'user_confirmed')
# Each timing method permits exactly one claim-timing status. The mapping is explicit and one-to-one;
# no status is ever translated into another:
#   char_share_v1        -> estimated       (3B-1 character-share estimate; legacy, unchanged)
#   silence_align_v1     -> measured        (3B-2a machine silence alignment; legacy, unchanged meaning.
#                                            3B-2b never produces it and never reinterprets it as reviewed)
#   reviewed_alignment_v1 -> user_confirmed (3B-2b person-reviewed alignment boundaries)
# Methods other than char_share_v1 bind an alignment hash; for reviewed_alignment_v1 it is
# alignment.reviewed_alignment_hash(), which changes with any review change.
TIMING_STATUS_FOR_METHOD = {'char_share_v1': 'estimated', 'silence_align_v1': 'measured',
                            'reviewed_alignment_v1': 'user_confirmed'}
SCOPES = ('technical_test', 'final')
RISK_CODES = ('ATMOSPHERIC', 'IMPLIED_DEPICTION', 'ANCHOR_OVERRIDE')
HIGH_RISK = ('IMPLIED_DEPICTION', 'ANCHOR_OVERRIDE')
_HEX64 = re.compile(r'[0-9a-f]{64}')


def canonical_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode('utf-8')).hexdigest()


def text_sha256(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _sha(value, name, optional=False):
    if optional and value is None:
        return
    if not isinstance(value, str) or not _HEX64.fullmatch(value):
        raise StoryPlanError(f'{name}: expected a lowercase SHA-256 hex digest')


def _int(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise StoryPlanError(f'{name}: expected an integer >= {minimum}')


def _strict(cls, data, nested=None):
    if not isinstance(data, dict):
        raise StoryPlanError(f'{cls.__name__}: expected an object')
    extra = data.keys() - {f.name for f in fields(cls)}
    if extra:
        raise StoryPlanError(f'{cls.__name__}: unknown fields: {", ".join(sorted(extra))}')
    values = dict(data)
    for name, convert in (nested or {}).items():
        if name in values:
            values[name] = convert(values[name])
    try:
        return cls(**values)
    except TypeError as error:
        raise StoryPlanError(f'{cls.__name__}: {error}') from None


def _tuple_of(model):
    def convert(value):
        if not isinstance(value, list):
            raise StoryPlanError(f'{model.__name__} collection: expected an array')
        return tuple(model.from_dict(item) for item in value)
    return convert


def _strings(value, name):
    if not isinstance(value, list):
        raise StoryPlanError(f'{name}: expected an array')
    return tuple(value)


# --------------------------------------------------------------------------- sources

@dataclass(frozen=True)
class SourceBinding:
    storyplan_sha256: str
    manifest_sha256: str
    narration_id: str
    narration_version: int
    narration_fingerprint: str | None
    narration_text_sha256: str
    audio_sha256: str
    audio_samples: int
    generation_json_sha256: str
    performance_direction_sha256: str | None
    timing_method: str
    alignment_sha256: str | None
    recommender_version: str

    def __post_init__(self):
        for name in ('storyplan_sha256', 'manifest_sha256', 'narration_text_sha256',
                     'audio_sha256', 'generation_json_sha256'):
            _sha(getattr(self, name), name)
        for name in ('narration_fingerprint', 'performance_direction_sha256', 'alignment_sha256'):
            _sha(getattr(self, name), name, optional=True)
        identifier(self.narration_id, 'narration_id')
        identifier(self.recommender_version, 'recommender_version')
        _int(self.narration_version, 'narration_version', 1)
        _int(self.audio_samples, 'audio_samples', 1)
        choice(self.timing_method, TIMING_METHODS, 'timing_method')
        if (self.timing_method == 'char_share_v1') != (self.alignment_sha256 is None):
            raise StoryPlanError('Estimated timing has no alignment; measured and reviewed timing require '
                                 'an alignment hash')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data)


@dataclass(frozen=True)
class CompositionContext:
    """Trusted, validated read-only inputs. Construction never writes or approves."""
    storyplan: StoryPlan
    manifest: AssetManifest
    narration: NarrationPlan
    audio_sha256: str
    audio_samples: int
    generation_json_sha256: str
    performance_direction_sha256: str | None = None
    recommender_version: str = 'recommender_v1'
    timing_method: str = 'char_share_v1'
    alignment_sha256: str | None = None
    story_only_alignment: bool = False

    def __post_init__(self):
        if not (isinstance(self.storyplan, StoryPlan) and isinstance(self.manifest, AssetManifest)
                and isinstance(self.narration, NarrationPlan)):
            raise StoryPlanError('CompositionContext requires StoryPlan, AssetManifest and NarrationPlan')
        if not self.storyplan.story_id == self.manifest.story_id == self.narration.story_id:
            raise StoryPlanError('StoryPlan, manifest and narration must belong to the same story')
        if self.story_only_alignment:
            self.storyplan.validate_story_draft(self.manifest.evidence, allow_expression=True)
            if any(scene.review_status != "user_confirmed" for scene in self.storyplan.scenes):
                raise StoryPlanError("Approve the story before aligning narration.")
        else:
            self.storyplan.validate(self.manifest)
        self.narration.validate(self.manifest)
        self.binding()

    def binding(self):
        return SourceBinding(
            storyplan_sha256=canonical_hash(asdict(self.storyplan)),
            manifest_sha256=canonical_hash(asdict(self.manifest)),
            narration_id=self.narration.narration_id, narration_version=self.narration.version,
            narration_fingerprint=self.narration.approved_fingerprint,
            narration_text_sha256=text_sha256(self.narration.text),
            audio_sha256=self.audio_sha256, audio_samples=self.audio_samples,
            generation_json_sha256=self.generation_json_sha256,
            performance_direction_sha256=self.performance_direction_sha256,
            timing_method=self.timing_method, alignment_sha256=self.alignment_sha256,
            recommender_version=self.recommender_version)

    def claims(self):
        """Ordered (segment, claim) pairs across the narration."""
        return [(s, c) for s in self.narration.segments for c in s.claims]

    def evidence(self):
        return {e.reference_id: e for e in self.manifest.evidence}

    def asset_ids(self):
        return [a.asset_id for a in self.manifest.assets]

    def storyplan_position(self, asset_id):
        return next((s.position for s in self.storyplan.scenes if s.asset_id == asset_id), None)

    def storyplan_role(self, asset_id):
        return next((s.narrative_role for s in self.storyplan.scenes if s.asset_id == asset_id), None)

    @property
    def anchor(self):
        return self.storyplan.emotional_anchor_asset_id

    def claim_assets(self, claim):
        evidence = self.evidence()
        return {evidence[r.reference_id].asset_id for r in claim.evidence_references} - {None}

    def direct_asset(self, segment):
        """Asset with actual asset-tied citations in this segment (earliest in StoryPlan), or None."""
        found = {a for c in segment.claims for a in self.claim_assets(c) if a in segment.related_asset_ids}
        if not found:
            return None
        return min(found, key=lambda a: (self.storyplan_position(a) is None, self.storyplan_position(a) or 0, a))

    def scene_citations(self):
        return {s.asset_id: {r.reference_id for r in s.evidence_references} for s in self.storyplan.scenes}


# --------------------------------------------------------------------------- timing

@dataclass(frozen=True)
class ClaimTiming:
    claim_id: str
    segment_id: str
    start_sample: int
    end_sample: int
    status: str = 'estimated'

    def __post_init__(self):
        identifier(self.claim_id, 'timing.claim_id')
        identifier(self.segment_id, 'timing.segment_id')
        _int(self.start_sample, 'timing.start_sample')
        _int(self.end_sample, 'timing.end_sample', 1)
        if self.end_sample <= self.start_sample:
            raise StoryPlanError('timing: end_sample must exceed start_sample')
        choice(self.status, TIMING_STATUSES, 'timing.status')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data)


def estimate_timing(context):
    """Provisional character-share timing. This is NOT alignment; always 'estimated'."""
    pairs = context.claims()
    weights = [len(c.text) + 1 for _, c in pairs]
    total, cumulative, start, timings = sum(weights), 0, 0, []
    for index, ((segment, claim), weight) in enumerate(zip(pairs, weights)):
        cumulative += weight
        end = context.audio_samples if index == len(pairs) - 1 else round(context.audio_samples * cumulative / total)
        end = max(end, start + 1)
        timings.append(ClaimTiming(claim.claim_id, segment.segment_id, start, end, 'estimated'))
        start = end
    return tuple(timings)


def sample_to_frame(sample):
    return round(sample / SAMPLES_PER_FRAME)


def total_frames_for(samples):
    return math.ceil(samples / SAMPLES_PER_FRAME)


@dataclass(frozen=True)
class ReviewedAlignmentEvidence:
    """Consistency token tying a plan's reviewed timing to one reviewed AlignmentResult.

    Built only by alignment.review_evidence, which refuses unconfirmed, unverified, mismatched or
    stale alignments. It carries the reviewed alignment hash and the exact (claim_id, start_sample,
    end_sample) spans. It is a consistency and staleness check over local files, NOT authentication,
    and does not identify who reviewed anything. composition.py cannot import alignment (alignment
    imports composition), so the gate compares this plain token.
    """
    alignment_sha256: str
    spans: tuple
    silences: tuple = ()          # the reviewed alignment's silent ranges, compared with pause_aware_v1 plans

    def __post_init__(self):
        _sha(self.alignment_sha256, 'alignment_sha256')
        if not isinstance(self.spans, tuple) or any(
                not isinstance(s, tuple) or len(s) != 3 or not isinstance(s[0], str)
                or type(s[1]) is not int or type(s[2]) is not int for s in self.spans):
            raise StoryPlanError('spans: expected a tuple of (claim_id, start_sample, end_sample)')
        check_silences(self.silences)


# --------------------------------------------------------------------------- cues

@dataclass(frozen=True)
class CaptionCue:
    cue_id: str
    claim_id: str
    char_start: int
    char_end: int

    def __post_init__(self):
        identifier(self.cue_id, 'cue_id')
        identifier(self.claim_id, 'cue.claim_id')
        _int(self.char_start, 'cue.char_start')
        _int(self.char_end, 'cue.char_end', 1)
        if self.char_end <= self.char_start:
            raise StoryPlanError('cue: char_end must exceed char_start')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data)


def partition_claim(text, limit=CUE_MAX_CHARS):
    """Deterministic exact partition into (start, end) ranges of whitespace-separated text.

    Breaks prefer sentence ends, then clause punctuation, then word boundaries.
    A single word longer than the limit becomes its own cue.
    """
    ranges, cue_start, previous_end = [], None, None
    for match in re.finditer(r'\S+', text):
        start, end = match.span()
        if cue_start is None:
            cue_start, previous_end = start, end
            continue
        length, last = previous_end - cue_start, text[previous_end - 1]
        if (end - cue_start > limit or (last in '.!?' and length >= limit // 2)
                or (last in ',;:' and length >= limit * 3 // 4)):
            ranges.append((cue_start, previous_end))
            cue_start = start
        previous_end = end
    if cue_start is not None:
        ranges.append((cue_start, previous_end))
    return ranges


def build_cues(context):
    return tuple(CaptionCue(f'{claim.claim_id}-cue-{index}', claim.claim_id, start, end)
                 for _, claim in context.claims()
                 for index, (start, end) in enumerate(partition_claim(claim.text), 1))


# --------------------------------------------------------------------------- caption layout (3B-3C)

_BREAK_COST = {'.': 0, '!': 0, '?': 0, ',': 1, ';': 1, ':': 1}


def wrap_cue_text(text, limit=CUE_LINE_CHARS):
    """Caption layout rule shared by refitting and rendering: one line when the whitespace-normalised
    text fits `limit`, otherwise the two-line (CUE_MAX_LINES) word-boundary split that minimises the
    longest line (ties: shorter second line). None when no split fits. Words are never broken,
    hyphenated or altered."""
    words = text.split()
    if not words:
        raise StoryPlanError('Caption cue is empty')
    single = ' '.join(words)
    if len(single) <= limit:
        return (single,)
    best = None
    for index in range(1, len(words)):
        first, second = ' '.join(words[:index]), ' '.join(words[index:])
        if len(first) <= limit and len(second) <= limit:
            key = (max(len(first), len(second)), len(second))
            if best is None or key < best[0]:
                best = (key, (first, second))
    return None if best is None else best[1]


def refit_cue_range(text, start, end, limit=CUE_LINE_CHARS, label='cue'):
    """Exact word-boundary split of text[start:end] into the fewest consecutive ranges that each satisfy
    wrap_cue_text. Ties prefer breaks after sentence punctuation, then clause punctuation, then the
    split whose longest piece is shortest. Returns [(start, end)] unchanged when the range already fits.
    Every word is covered exactly once; only the whitespace between ranges is excluded, as in
    partition_claim. A single word longer than `limit` cannot be laid out and raises."""
    words = [(start + m.start(), start + m.end()) for m in re.finditer(r'\S+', text[start:end])]
    if not words:
        raise StoryPlanError(f'{label}: caption cue is empty')
    if any(e - s > limit for s, e in words):
        raise StoryPlanError(f'CAPTION_WORD_TOO_LONG: {label} has a word longer than {limit} characters; '
                             'it cannot be laid out without breaking the word')
    if wrap_cue_text(text[start:end], limit) is not None:
        return [(start, end)]
    count = len(words)
    best = [None] * count + [(0, 0, 0, ())]
    for i in range(count - 1, -1, -1):
        for j in range(i + 1, count + 1):
            piece = text[words[i][0]:words[j - 1][1]]
            if wrap_cue_text(piece, limit) is None:
                break                                  # adding words never makes a piece fit again
            cost = 0 if j == count else _BREAK_COST.get(text[words[j - 1][1] - 1], 2)
            pieces, penalty, longest, cuts = best[j]
            candidate = (pieces + 1, penalty + cost, max(longest, len(piece)),
                         ((words[i][0], words[j - 1][1]),) + cuts)
            if best[i] is None or candidate[:3] < best[i][:3]:
                best[i] = candidate
    return list(best[0][3])
# --------------------------------------------------------------------------- shots

@dataclass(frozen=True)
class Reason:
    """Audit record of one deterministic ranking signal. Points order candidates only."""
    code: str
    points: int
    evidence_ids: tuple[str, ...] = ()
    observation_ids: tuple[str, ...] = ()
    matched_term_count: int = 0

    def __post_init__(self):
        identifier(self.code, 'reason.code')
        if type(self.points) is not int:
            raise StoryPlanError('reason.points: expected an integer ranking signal')
        for value in self.evidence_ids + self.observation_ids:
            identifier(value, 'reason evidence id')
        _int(self.matched_term_count, 'reason.matched_term_count')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data, {'evidence_ids': lambda v: _strings(v, 'evidence_ids'),
                                   'observation_ids': lambda v: _strings(v, 'observation_ids')})


@dataclass(frozen=True)
class Acknowledgment:
    risk_code: str
    fingerprint: str

    def __post_init__(self):
        choice(self.risk_code, RISK_CODES, 'acknowledgment.risk_code')
        _sha(self.fingerprint, 'acknowledgment.fingerprint')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data)


@dataclass(frozen=True)
class VisualShot:
    shot_id: str
    first_claim_id: str
    last_claim_id: str
    asset_id: str | None = None          # None selects the neutral solid-color card
    motion: str = 'static'
    proposal_source: str = 'recommender_v1'
    reasons: tuple[Reason, ...] = ()
    acknowledgments: tuple[Acknowledgment, ...] = ()
    assignment_approval: str | None = None
    framing: str = 'full_bleed'          # 3D-1B: appended last so positional construction stays valid

    def __post_init__(self):
        identifier(self.shot_id, 'shot_id')
        identifier(self.first_claim_id, 'shot.first_claim_id')
        identifier(self.last_claim_id, 'shot.last_claim_id')
        if self.asset_id is not None:
            identifier(self.asset_id, 'shot.asset_id')
        choice(self.motion, SHOT_MOTIONS, 'shot.motion')
        if self.asset_id is None and self.motion != 'static':
            raise StoryPlanError(f'{self.shot_id}: neutral cards are always static')
        choice(self.framing, FRAMINGS, 'shot.framing')
        if self.asset_id is None and self.framing != 'full_bleed':
            raise StoryPlanError(f'{self.shot_id}: neutral cards are always full_bleed')
        choice(self.proposal_source, ('recommender_v1', 'user'), 'shot.proposal_source')
        if not isinstance(self.reasons, tuple) or any(not isinstance(r, Reason) for r in self.reasons):
            raise StoryPlanError('shot.reasons: expected a tuple of Reason')
        if not isinstance(self.acknowledgments, tuple) or any(
                not isinstance(a, Acknowledgment) for a in self.acknowledgments):
            raise StoryPlanError('shot.acknowledgments: expected a tuple of Acknowledgment')
        if len({a.risk_code for a in self.acknowledgments}) != len(self.acknowledgments):
            raise StoryPlanError('shot.acknowledgments: duplicate risk code')
        _sha(self.assignment_approval, 'shot.assignment_approval', optional=True)

    @classmethod
    def from_dict(cls, data):
        # Canonical form (serialized input only): full_bleed is the default and is never written, so an
        # explicit "framing": "full_bleed" would give one plan two byte forms. In memory it stays legal.
        if isinstance(data, dict) and data.get('framing') == 'full_bleed':
            raise StoryPlanError('shot.framing: full_bleed is the default and must be omitted from saved plans')
        return _strict(cls, data, {'reasons': _tuple_of(Reason), 'acknowledgments': _tuple_of(Acknowledgment)})

    def cleared(self):
        return replace(self, acknowledgments=(), assignment_approval=None)


# --------------------------------------------------------------------------- matching

# Conservative lexicon: emotion or emotion-implying words never contribute to
# matching, in addition to the narration module's emotional-wording filter.
EMOTION_TERMS = frozenset('''
feel feels felt feeling feelings look looks looked looking seem seems seemed appear appears appeared
mood moods emotion emotions emotional sad sadness happy happiness joy joyful proud pride lonely
loneliness afraid fear scared anxious anxiety nervous calm calmness peace peaceful excited excitement
relief relieved grateful gratitude angry anger upset nostalgic nostalgia hopeful hope content
melancholy elated powerless love loved loving hate miss missed cry cried crying tears smile smiled
smiling laugh laughed laughing frown frowned worried worry tired exhausted confused confusion
'''.split())
_STOP = frozenset('''
the and but for with from into onto over under this that these those there here was were are been
being have has had his her hers him she they them their our ours you your yours its not very just
than then also more most some any all one two when what which who whom where while about after
before again image photo picture shows shown visible appears
'''.split())


def content_terms(text):
    """Lowercase non-emotion content terms used only for in-memory matching."""
    return {w for w in re.findall(r'[a-z]{3,}', text.lower())
            if w not in _STOP and w not in EMOTION_TERMS and not _emotional_wording(w)}


def visual_overlap(context, asset_id, claim_ids):
    """(matched term count, observation IDs) between FACT claim text and the asset's ai_visual
    observations. internal_emotion claims never participate: matching images to stated
    feelings is the inference this module must avoid, and no word list is complete.
    Terms are never stored or reported; only counts and record IDs."""
    claims = {c.claim_id: c for _, c in context.claims()}
    facts = [claims[c].text for c in claim_ids if claims[c].kind == 'fact']
    terms = set().union(*(content_terms(text) for text in facts)) if facts else set()
    matched, observations = set(), []
    for record in context.manifest.evidence:
        if record.source == 'ai_visual' and record.asset_id == asset_id:
            hit = terms & content_terms(record.text)
            if hit:
                matched |= hit
                observations.append(record.reference_id)
    return len(matched), tuple(sorted(observations))


def discriminating_shared(context, asset_id, claim_ids):
    """Citations shared with this asset's StoryPlan scene, weighted by rarity across
    scenes. A record cited by every scene contributes 0."""
    claims = {c.claim_id: c for _, c in context.claims()}
    cited = {r.reference_id for cid in claim_ids for r in claims[cid].evidence_references}
    citations = context.scene_citations()
    scene = citations.get(asset_id, set())
    n = len(citations)
    result = {}
    for ref in sorted(cited & scene):
        frequency = sum(ref in refs for refs in citations.values())
        points = 0 if n <= 1 else 10 * (n - frequency) // (n - 1)
        if points > 0:
            result[ref] = points
    return result


def is_direct(context, asset_id, claim_ids):
    """Every covered segment lists the asset as related AND a covered claim in that
    segment cites a record tied to the asset. Computed, never declared."""
    if asset_id is None or not claim_ids:
        return False
    covered = {}
    for segment, claim in context.claims():
        if claim.claim_id in claim_ids:
            covered.setdefault(segment.segment_id, (segment, []))[1].append(claim)
    return all(asset_id in segment.related_asset_ids and any(asset_id in context.claim_assets(c) for c in claims)
               for segment, claims in covered.values())


def bracketed(context, asset_id, previous_direct, next_direct):
    """True when the asset's StoryPlan position lies strictly between the bracketing
    direct-evidence shots (open bound when there is no direct shot on a side)."""
    position = context.storyplan_position(asset_id)
    if position is None:
        return False
    low = context.storyplan_position(previous_direct) if previous_direct else -1
    high = context.storyplan_position(next_direct) if next_direct else len(context.storyplan.scenes)
    return low is not None and high is not None and low < position < high


def classify(context, asset_id, claim_ids, previous_direct, next_direct):
    """Evidence relationship type, never a probability. None means the neutral card.

    direct_evidence: see is_direct().
    contextual: shares a discriminating citation with the covered claims, or lies in
                StoryPlan order between the bracketing direct-evidence shots.
    atmospheric: any other asset.
    """
    if asset_id is None:
        return None
    if is_direct(context, asset_id, claim_ids):
        return 'direct_evidence'
    if discriminating_shared(context, asset_id, claim_ids):
        return 'contextual'
    if bracketed(context, asset_id, previous_direct, next_direct):
        return 'contextual'
    return 'atmospheric'

# --------------------------------------------------------------------------- cue timing (3C-4B-2)
# pause_aware_v1 spreads each claim's cues over its speech-active samples: the claim span (from
# human-confirmed boundaries) minus the silences recorded by the bound alignment. It is a
# deterministic estimate from silence detection and character counts, NOT word-level alignment.
# Derived cue frames are labelled 'derived' and manual corrections 'manual_override'; neither is
# ever 'user_confirmed' and neither approves anything. Legacy plans (cue_timing None) keep the
# character-share cue_frames rule and serialize and fingerprint exactly as before.

CUE_TIMING_METHODS = ('pause_aware_v1',)
CUE_TIMING_STATUSES = ('derived', 'manual_override')
CUE_OVERRIDE_SOURCE = 'manual_cue_override_v1'
MIN_CUE_FRAMES = 12                    # 0.4 s target minimum; lowered only when a claim has no room
CUE_SNAP_SAMPLES = SAMPLE_RATE // 2    # a cue split within 0.5 s of speech of an interior pause moves to it
CUE_HOLD_SAMPLES = SAMPLE_RATE         # a cue stays up to 1.0 s after its speech, never into the next cue
CUE_TIMING_NOTE = ('Cue frames are estimated from detected silences and character counts inside '
                   'human-confirmed claim spans. They are not word-level alignment and are not '
                   'human-confirmed; manual overrides record provenance only and approve nothing.')


def _sample_pairs(value):
    if not isinstance(value, (list, tuple)) or any(not isinstance(p, (list, tuple)) or len(p) != 2 for p in value):
        raise StoryPlanError('silences: expected an array of [start_sample, end_sample] pairs')
    return tuple(tuple(p) for p in value)


def check_silences(silences, audio_samples=None):
    """Silences must be ordered, separated, non-empty integer sample ranges (inside the audio)."""
    if not isinstance(silences, tuple):
        raise StoryPlanError('silences: expected a tuple of (start_sample, end_sample) pairs')
    previous = -1
    for pair in silences:
        if not isinstance(pair, tuple) or len(pair) != 2 or any(type(v) is not int for v in pair):
            raise StoryPlanError('silences: expected (start_sample, end_sample) integer pairs')
        start, end = pair
        if start < 0 or end <= start or start <= previous:
            raise StoryPlanError('silences must be ordered, separated and non-empty')
        if audio_samples is not None and end > audio_samples:
            raise StoryPlanError('silences must lie inside the audio')
        previous = end
    return silences


@dataclass(frozen=True)
class CueFrameOverride:
    """One explicit manual correction of one cue's frames [start_frame, end_frame).

    base_start_frame/base_end_frame record the derived frames it replaced, so any later change to the
    derived timing makes the override stale instead of silently re-applying it. Provenance only: it
    does not identify who made it and is not a review, confirmation or approval."""
    cue_id: str
    start_frame: int
    end_frame: int
    base_start_frame: int
    base_end_frame: int
    source: str = CUE_OVERRIDE_SOURCE

    def __post_init__(self):
        identifier(self.cue_id, 'override.cue_id')
        for name in ('start_frame', 'end_frame', 'base_start_frame', 'base_end_frame'):
            _int(getattr(self, name), f'override.{name}')
        if self.end_frame <= self.start_frame or self.base_end_frame <= self.base_start_frame:
            raise StoryPlanError(f'{self.cue_id}: override frames must be increasing')
        choice(self.source, (CUE_OVERRIDE_SOURCE,), 'override.source')
        if (self.start_frame, self.end_frame) == (self.base_start_frame, self.base_end_frame):
            raise StoryPlanError(f'{self.cue_id}: override equals the derived frames; clear it instead')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data)


@dataclass(frozen=True)
class CueTiming:
    """Explicit, versioned cue-timing method of a plan, with the silences it was derived from."""
    method: str
    silences: tuple
    overrides: tuple = ()

    def __post_init__(self):
        choice(self.method, CUE_TIMING_METHODS, 'cue_timing.method')
        check_silences(self.silences)
        if not isinstance(self.overrides, tuple) or any(not isinstance(o, CueFrameOverride) for o in self.overrides):
            raise StoryPlanError('cue_timing.overrides: expected a tuple of CueFrameOverride')
        if len({o.cue_id for o in self.overrides}) != len(self.overrides):
            raise StoryPlanError('cue_timing.overrides: at most one override per cue')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data, {'silences': _sample_pairs, 'overrides': _tuple_of(CueFrameOverride)})


def speech_intervals(start, end, silences):
    """[start, end) minus the silences, as ordered sample ranges; the whole span if it is all silence.
    Silences that cross the span's edges are clipped to it."""
    out, cursor = [], start
    for s, e in silences:
        if e <= cursor:
            continue
        if s >= end:
            break
        if s > cursor:
            out.append((cursor, s))
        cursor = e
        if cursor >= end:
            break
    if cursor < end:
        out.append((cursor, end))
    return out or [(start, end)]


def _cue_speech(speech, ranges):
    """(speech_start, speech_end) samples per cue: character offsets mapped onto speech-only time.

    A split that falls within CUE_SNAP_SAMPLES (of speech) of an interior pause moves to that pause,
    preferring the nearer pause and, on a tie, the earlier one; snapping never reorders splits.
    A split exactly at a pause edge belongs to the speech after the pause, so no cue starts in silence."""
    lengths = [b - a for a, b in speech]
    offsets = [sum(lengths[:j]) for j in range(len(speech))]
    total = sum(lengths)
    base, chars = ranges[0][0], ranges[-1][1] - ranges[0][0]

    def at(position):
        for (a, _), offset, length in zip(speech, offsets, lengths):
            if position < offset + length:
                return a + position - offset
        return speech[-1][1]

    raw = [(r[0] - base) * total // chars for r in ranges[1:]]
    starts, ends, previous = [speech[0][0]], [], 0
    for i, position in enumerate(raw):
        upper = raw[i + 1] if i + 1 < len(raw) else total
        j = max(k for k in range(len(speech)) if offsets[k] <= position)
        options = []
        if j > 0:
            options.append((position - offsets[j], j))
        if j + 1 < len(speech):
            options.append((offsets[j] + lengths[j] - position, j + 1))
        snap = next((k for distance, k in sorted(options)
                     if distance <= CUE_SNAP_SAMPLES and previous < offsets[k] < upper), None)
        if snap is None:
            ends.append(at(position))
            starts.append(at(position))
            previous = position
        else:
            ends.append(speech[snap - 1][1])
            starts.append(speech[snap][0])
            previous = offsets[snap]
    ends.append(speech[-1][1])
    return list(zip(starts, ends))


def pause_aware_cue_frames(claims, silences, total_frames):
    """Deterministic pause_aware_v1 cue frames. Pure: no I/O and no audio access.

    claims: ordered (claim_id, start_sample, end_sample, ((cue_id, char_start, char_end), ...)).
    Returns ({cue_id: (start_frame, end_frame)}, {claim_id: (first_frame, end_limit_frame, min_frames)}).
    Each claim's cues stay inside a window from the claim's first speech onset to the next claim's
    first speech onset (the last claim: total_frames), so a caption never reaches the next claim's
    speech. A cue starts at its estimated speech onset and is held through a following pause for up
    to CUE_HOLD_SAMPLES, but never past the next cue's start. Within a claim, cues are ordered,
    non-overlapping and at least min_frames long (MIN_CUE_FRAMES, lowered only for a short window)."""
    silences = check_silences(tuple(silences))
    speech = [speech_intervals(start, end, silences) for _, start, end, _ in claims]
    onsets = [s[0][0] for s in speech]
    frames, windows = {}, {}
    for k, (claim_id, _, _, cues) in enumerate(claims):
        last = k + 1 == len(claims)
        lo = sample_to_frame(onsets[k])
        hi = total_frames if last else sample_to_frame(onsets[k + 1])
        n = len(cues)
        minimum = min(MIN_CUE_FRAMES, (hi - lo) // n)
        if minimum < 1:
            raise StoryPlanError(f"{claim_id}: no room for {n} caption cue(s) before the next claim's speech")
        spans = _cue_speech(speech[k], [(c[1], c[2]) for c in cues])
        starts, ends = [], []
        for i, (s, e) in enumerate(spans):
            limit = spans[i + 1][0] if i + 1 < n else (None if last else onsets[k + 1])
            held = e + CUE_HOLD_SAMPLES if limit is None else min(e + CUE_HOLD_SAMPLES, limit)
            starts.append(min(max(sample_to_frame(s), lo), hi))
            ends.append(min(sample_to_frame(held), hi))
        for i in range(n):                                   # forward: order and minimum length
            starts[i] = max(starts[i], ends[i - 1] if i else lo)
            ends[i] = max(ends[i], starts[i] + minimum)
        for i in reversed(range(n)):                         # backward: stay inside the window
            ends[i] = min(ends[i], hi if i + 1 == n else starts[i + 1])
            starts[i] = min(starts[i], ends[i] - minimum)
        if starts[0] < lo or any(e - s < minimum for s, e in zip(starts, ends)) \
                or any(a > b for a, b in zip(ends, starts[1:])):
            raise StoryPlanError(f'{claim_id}: cue timing could not be fitted')
        for cue, s, e in zip(cues, starts, ends):
            frames[cue[0]] = (s, e)
        windows[claim_id] = (lo, hi, minimum)
    return frames, windows

# --------------------------------------------------------------------------- plan

_PLAN_APPROVAL_FIELDS = ('review_status', 'approval_scope', 'approved_fingerprint', 'storyplan_final_use_sha256')
_SHOT_APPROVAL_FIELDS = ('assignment_approval', 'acknowledgments')
_DERIVED_FIELDS = ('visual_basis', 'basis', 'risk', 'risk_codes', 'risk_tier', 'warnings',
                   'confidence', 'probability', 'evidence_strength')


@dataclass(frozen=True)
class CompositionPlan:
    composition_id: str
    version: int
    story_id: str
    sources: SourceBinding
    total_frames: int
    claim_timings: tuple[ClaimTiming, ...]
    shots: tuple[VisualShot, ...]
    cues: tuple[CaptionCue, ...]
    fps: int = FPS
    sample_rate: int = SAMPLE_RATE
    width: int = WIDTH
    height: int = HEIGHT
    lead_in_frames: int = 0
    tail_frames: int = 0
    neutral_card_color: str = NEUTRAL_CARD_COLOR
    storyplan_final_use_sha256: str | None = None
    review_status: str = 'unreviewed'
    approval_scope: str | None = None
    approved_fingerprint: str | None = None
    # 3C-4B-2: None means legacy char_share_v1 cue frames; the key is then omitted from to_dict()
    # and from the approval fingerprint, so legacy plans serialize and fingerprint as before.
    cue_timing: CueTiming | None = None

    def __post_init__(self):
        identifier(self.composition_id, 'composition_id')
        identifier(self.story_id, 'story_id')
        _int(self.version, 'version', 1)
        if not isinstance(self.sources, SourceBinding):
            raise StoryPlanError('sources must be a SourceBinding')
        for name, model in (('claim_timings', ClaimTiming), ('shots', VisualShot), ('cues', CaptionCue)):
            value = getattr(self, name)
            if not isinstance(value, tuple) or not value or any(not isinstance(v, model) for v in value):
                raise StoryPlanError(f'{name}: expected a nonempty tuple of {model.__name__}')
        if (self.fps, self.sample_rate, self.width, self.height) != (FPS, SAMPLE_RATE, WIDTH, HEIGHT):
            raise StoryPlanError('3B-1 supports only 720x1280 at 30 fps with 48 kHz audio')
        if (self.lead_in_frames, self.tail_frames) != (0, 0):
            raise StoryPlanError('3B-1 lead-in and tail must be zero')
        if self.neutral_card_color != NEUTRAL_CARD_COLOR:
            raise StoryPlanError('3B-1 uses a fixed solid-color neutral card')
        if self.total_frames != total_frames_for(self.sources.audio_samples):
            raise StoryPlanError('total_frames must equal ceil(audio_samples / samples_per_frame)')
        for collection, key in ((self.shots, 'shot_id'), (self.cues, 'cue_id')):
            ids = [getattr(v, key) for v in collection]
            if len(ids) != len(set(ids)):
                raise StoryPlanError(f'duplicate {key}')
        _sha(self.storyplan_final_use_sha256, 'storyplan_final_use_sha256', optional=True)
        choice(self.review_status, ('unreviewed', 'user_confirmed'), 'review_status')
        if self.approval_scope is not None:
            choice(self.approval_scope, SCOPES, 'approval_scope')
        _sha(self.approved_fingerprint, 'approved_fingerprint', optional=True)
        state = (self.review_status, self.approval_scope is not None, self.approved_fingerprint is not None)
        if state not in (('unreviewed', False, False), ('user_confirmed', True, True)):
            raise StoryPlanError('Plan approval fields are inconsistent')
        if self.cue_timing is not None and not isinstance(self.cue_timing, CueTiming):
            raise StoryPlanError('cue_timing must be a CueTiming or None')

    # ---- serialization
    def _content(self):
        content = asdict(self)
        if content['cue_timing'] is None:
            content.pop('cue_timing')        # legacy plans: byte-identical files and unchanged fingerprints
        for shot in content['shots']:
            if shot['framing'] == 'full_bleed':
                shot.pop('framing')              # 3D-1B: same rule for the default framing
        return content

    def to_dict(self):
        """JSON-native dict (lists, not tuples)."""
        return json.loads(json.dumps(self._content()))

    def review_content_digest(self):
        """Read-only digest of the plan's reviewable content (3D-1B, D5): the canonical content without
        approval state and version, so approving a reviewed plan does not make its review record stale.
        Used only by human review records; it is not an approval and affects no approval."""
        content = self._content()
        for key in _PLAN_APPROVAL_FIELDS + ('version',):
            content.pop(key)
        return canonical_hash(content)

    @classmethod
    def from_dict(cls, data):
        """Loader for locally saved plans. Every approval is re-verified by validate()."""
        return _strict(cls, data, {'sources': SourceBinding.from_dict, 'claim_timings': _tuple_of(ClaimTiming),
                                   'shots': _tuple_of(VisualShot), 'cues': _tuple_of(CaptionCue),
                                   'cue_timing': lambda v: None if v is None else CueTiming.from_dict(v)})

    @classmethod
    def from_generated_dict(cls, data):
        """Untrusted/generated input cannot carry approvals, acknowledgments or derived labels."""
        if not isinstance(data, dict) or not isinstance(data.get('shots'), list):
            raise StoryPlanError('Generated composition requires an object with a shots array')
        if any(k in data for k in _PLAN_APPROVAL_FIELDS + _DERIVED_FIELDS + ('cue_timing',)):
            raise StoryPlanError('Generated composition cannot supply approval, derived or cue-timing fields')
        for shot in data['shots']:
            if not isinstance(shot, dict) or any(k in shot for k in _SHOT_APPROVAL_FIELDS + _DERIVED_FIELDS):
                raise StoryPlanError('Generated shots cannot supply approval, acknowledgment or derived fields')
            if shot.get('motion', 'static') != 'static':
                raise StoryPlanError('Generated shots are always static; motion is an explicit user edit')
            if 'framing' in shot:
                raise StoryPlanError('Generated shots cannot supply framing; framing is an explicit user edit')
        return cls.from_dict(data)

    # ---- derived structure (never stored)
    @staticmethod
    def _order(context):
        return [c.claim_id for _, c in context.claims()]

    def shot_claims(self, context, shot):
        order = self._order(context)
        return order[order.index(shot.first_claim_id):order.index(shot.last_claim_id) + 1]

    def neighbors(self, context, index):
        """Assets of the nearest direct-evidence shots before and after this shot."""
        def direct(j):
            shot = self.shots[j]
            return shot.asset_id is not None and is_direct(context, shot.asset_id, self.shot_claims(context, shot))
        before = next((self.shots[j].asset_id for j in range(index - 1, -1, -1) if direct(j)), None)
        after = next((self.shots[j].asset_id for j in range(index + 1, len(self.shots)) if direct(j)), None)
        return before, after

    def shot_frames(self, index):
        timings = {t.claim_id: t for t in self.claim_timings}
        shot = self.shots[index]
        start = 0 if index == 0 else sample_to_frame(timings[shot.first_claim_id].start_sample)
        end = self.total_frames if index == len(self.shots) - 1 else sample_to_frame(timings[shot.last_claim_id].end_sample)
        return start, end

    def cue_frames(self, context, cue):
        if self.cue_timing is not None:
            start, end, _ = self.resolved_cue_timing()[cue.cue_id]
            return start, end
        timing = next(t for t in self.claim_timings if t.claim_id == cue.claim_id)
        length = len(next(c for _, c in context.claims() if c.claim_id == cue.claim_id).text)
        span = timing.end_sample - timing.start_sample
        start = sample_to_frame(timing.start_sample + span * cue.char_start // length)
        end = sample_to_frame(timing.start_sample + span * cue.char_end // length)
        return start, max(end, start + 1)

    def analyze(self, context):
        """Derived facts per shot: basis, risks, tier, frames, warnings, binding."""
        claims = {c.claim_id: c for _, c in context.claims()}
        segment_of = {c.claim_id: s.segment_id for s, c in context.claims()}
        result = []
        for index, shot in enumerate(self.shots):
            ids = self.shot_claims(context, shot)
            basis = classify(context, shot.asset_id, ids, *self.neighbors(context, index))
            risks = []
            if basis == 'atmospheric':
                risks.append('ATMOSPHERIC')
            if basis in ('contextual', 'atmospheric') and any(claims[c].kind == 'internal_emotion' for c in ids):
                risks.append('IMPLIED_DEPICTION')
            if shot.asset_id is not None and shot.asset_id == context.anchor and basis != 'direct_evidence':
                risks.append('ANCHOR_OVERRIDE')
            tier = 'high' if any(r in HIGH_RISK for r in risks) else 'medium' if risks else 'low'
            start, end = self.shot_frames(index)
            warnings = (['SHOT_TOO_SHORT'] if end - start < MIN_SHOT_FRAMES else []) + \
                       (['SHOT_LONG'] if end - start > LONG_SHOT_FRAMES else [])
            result.append({'shot_id': shot.shot_id, 'claim_ids': ids,
                           'segment_ids': list(dict.fromkeys(segment_of[c] for c in ids)),
                           'basis': basis, 'risk_codes': risks, 'risk_tier': tier,
                           'start_frame': start, 'end_frame': end, 'warnings': warnings,
                           'binding': self._shot_binding(context, shot, ids, basis, risks)})
        return result

    def _shot_binding(self, context, shot, claim_ids, basis, risks):
        # Binds the assignment and its evidence, NOT frames, so measured re-timing
        # keeps assignment approvals while still clearing plan approval.
        evidence = context.evidence()
        claims = {c.claim_id: c for _, c in context.claims()}
        cited = sorted({r.reference_id for cid in claim_ids for r in claims[cid].evidence_references})
        asset_records = sorted((asdict(e) for e in context.manifest.evidence
                                if shot.asset_id is not None and e.asset_id == shot.asset_id),
                               key=lambda e: e['reference_id'])
        return canonical_hash({'composition_id': self.composition_id, 'shot_id': shot.shot_id,
                               'asset_id': shot.asset_id, 'claim_ids': claim_ids, 'basis': basis,
                               'risk_codes': risks, 'cited_evidence': [asdict(evidence[r]) for r in cited],
                               'asset_evidence': asset_records,
                               'storyplan_sha256': self.sources.storyplan_sha256,
                               'narration_text_sha256': self.sources.narration_text_sha256})

    @staticmethod
    def _ack_fingerprint(code, binding):
        return canonical_hash({'acknowledge': code, 'shot_binding': binding})

    def _plan_binding(self, scope):
        content = self._content()
        content.update(review_status='user_confirmed', approval_scope=scope)
        content.pop('approved_fingerprint')
        content.pop('version')
        return canonical_hash(content)

    # ---- validation
    def validate(self, context):
        """Full structural, source-hash and approval-fingerprint validation. Returns analysis."""
        if not isinstance(context, CompositionContext):
            raise StoryPlanError('Composition validation requires a CompositionContext')
        if self.story_id != context.storyplan.story_id:
            raise StoryPlanError('Composition belongs to a different story')
        current = context.binding()
        for name in (f.name for f in fields(SourceBinding)):
            if getattr(current, name) != getattr(self.sources, name):
                raise StoryPlanError(f'Composition is stale: source changed ({name})')
        order = self._order(context)
        segment_of = {c.claim_id: s.segment_id for s, c in context.claims()}
        if [t.claim_id for t in self.claim_timings] != order:
            raise StoryPlanError('Claim timings must cover every narration claim in order')
        position, expected_status = 0, TIMING_STATUS_FOR_METHOD[self.sources.timing_method]
        for timing in self.claim_timings:
            if timing.segment_id != segment_of[timing.claim_id] or timing.start_sample != position:
                raise StoryPlanError('Claim timings must be contiguous and match their segments')
            if timing.status != expected_status:
                raise StoryPlanError('Timing status must match the timing method')
            position = timing.end_sample
        if position != self.sources.audio_samples:
            raise StoryPlanError('Claim timings must end at the last audio sample')
        covered = []
        for shot in self.shots:
            if shot.first_claim_id not in order or shot.last_claim_id not in order \
                    or order.index(shot.last_claim_id) < order.index(shot.first_claim_id):
                raise StoryPlanError(f'{shot.shot_id}: invalid claim range')
            if shot.asset_id is not None and shot.asset_id not in context.asset_ids():
                raise StoryPlanError(f'{shot.shot_id}: unknown asset')
            covered += self.shot_claims(context, shot)
        if covered != order:
            raise StoryPlanError('Shots must tile every narration claim exactly once, in order')
        frames = [self.shot_frames(i) for i in range(len(self.shots))]
        if frames[0][0] != 0 or frames[-1][1] != self.total_frames or any(e <= s for s, e in frames) \
                or any(a[1] != b[0] for a, b in zip(frames, frames[1:])):
            raise StoryPlanError('Shot frames must tile the timeline without gaps, overlaps or empty shots')
        claims = {c.claim_id: c for _, c in context.claims()}
        by_claim = {}
        for cue in self.cues:
            if cue.claim_id not in claims:
                raise StoryPlanError(f'{cue.cue_id}: unknown claim')
            by_claim.setdefault(cue.claim_id, []).append((cue.char_start, cue.char_end))
        if list(by_claim) != order:
            raise StoryPlanError('Cues must cover every claim, in order')
        for cid, spans in by_claim.items():
            text = claims[cid].text
            lead = len(text) - len(text.lstrip())
            if spans[0][0] != lead or spans[-1][1] != len(text.rstrip()) or any(
                    e > len(text) or not text[s:e] or text[s:e] != text[s:e].strip() for s, e in spans) or any(
                    a[1] >= b[0] or text[a[1]:b[0]].strip() for a, b in zip(spans, spans[1:])):
                raise StoryPlanError(f'Cues for {cid} must exactly partition the approved claim text')
        if self.cue_timing is not None:
            if self.sources.timing_method != 'reviewed_alignment_v1':
                raise StoryPlanError('pause_aware_v1 cue timing requires human-reviewed claim timing (reviewed_alignment_v1)')
            check_silences(self.cue_timing.silences, self.sources.audio_samples)
            self.resolved_cue_timing()
        analysis = self.analyze(context)
        for shot, info in zip(self.shots, analysis):
            required = set(info['risk_codes'])
            for ack in shot.acknowledgments:
                if ack.risk_code not in required or ack.fingerprint != self._ack_fingerprint(ack.risk_code, info['binding']):
                    raise StoryPlanError(f'{shot.shot_id}: stale or unsupported acknowledgment')
            if shot.assignment_approval is not None:
                if shot.assignment_approval != info['binding']:
                    raise StoryPlanError(f'{shot.shot_id}: visual assignment approval is stale')
                if required - {a.risk_code for a in shot.acknowledgments}:
                    raise StoryPlanError(f'{shot.shot_id}: approval is missing a required acknowledgment')
        if self.storyplan_final_use_sha256 not in (None, current.storyplan_sha256):
            raise StoryPlanError('StoryPlan final-use confirmation is stale')
        if self.review_status == 'user_confirmed' and self.approved_fingerprint != self._plan_binding(self.approval_scope):
            raise StoryPlanError('Composition approval is stale')
        return analysis

    # ---- review actions: explicit trusted human actions; never called by the recommender
    def _reconcile(self, context, shots, **changes):
        """New version: clears plan approval and any shot approval that no longer matches."""
        candidate = replace(self, shots=tuple(shots), version=self.version + 1, review_status='unreviewed',
                            approval_scope=None, approved_fingerprint=None, **changes)
        kept = []
        for shot, info in zip(candidate.shots, candidate.analyze(context)):
            acks_ok = all(a.risk_code in info['risk_codes'] and
                          a.fingerprint == self._ack_fingerprint(a.risk_code, info['binding'])
                          for a in shot.acknowledgments)
            if shot.assignment_approval not in (None, info['binding']) or not acks_ok:
                shot = shot.cleared()
            kept.append(shot)
        result = replace(candidate, shots=tuple(kept))
        result.validate(context)
        return result

    def _index(self, shot_id):
        for index, shot in enumerate(self.shots):
            if shot.shot_id == shot_id:
                return index
        raise StoryPlanError('Unknown shot')

    def replace_asset(self, context, shot_id, asset_id):
        """User replacement. asset_id=None selects the neutral card."""
        self.validate(context)
        index = self._index(shot_id)
        if asset_id is not None and asset_id not in context.asset_ids():
            raise StoryPlanError('Replacement asset is not in the manifest')
        shots = list(self.shots)
        # Motion and framing were chosen for the previous photo, so a replacement always starts
        # static and full_bleed.
        shots[index] = replace(shots[index], asset_id=asset_id, motion='static', framing='full_bleed',
                               proposal_source='user', reasons=()).cleared()
        return self._reconcile(context, shots)

    def set_shot_motion(self, context, shot_id, motion):
        """Explicit user action (3C-4B-4M): a NEW version with one photo shot's motion preset changed.
        Motion is presentation only: claims, frames, evidence, basis and risk are unchanged, so shot
        assignment approvals (which do not bind motion) are kept, while plan approval is cleared because
        its fingerprint covers the whole plan. Neutral cards stay static; a no-op change is refused."""
        self.validate(context)
        index = self._index(shot_id)
        choice(motion, SHOT_MOTIONS, 'motion')
        shot = self.shots[index]
        if shot.asset_id is None and motion != 'static':
            raise StoryPlanError('Neutral cards are always static')
        if shot.motion == motion:
            raise StoryPlanError(f'{shot_id} already uses {motion} motion')
        shots = list(self.shots)
        shots[index] = replace(shot, motion=motion)
        return self._reconcile(context, shots)

    def set_shot_framing(self, context, shot_id, framing):
        """Explicit user action (3D-1B): a NEW version with one photo shot's framing changed.
        Framing is presentation only: claims, frames, evidence, basis, risk and motion are unchanged, so
        shot assignment approvals and still-valid acknowledgments (which do not bind framing) are kept,
        while plan approval is cleared because its fingerprint covers the whole plan. Neutral cards stay
        full_bleed; a no-op change is refused. Creates no acknowledgment and approves nothing."""
        self.validate(context)
        index = self._index(shot_id)
        choice(framing, FRAMINGS, 'framing')
        shot = self.shots[index]
        if shot.asset_id is None and framing != 'full_bleed':
            raise StoryPlanError('Neutral cards are always full_bleed')
        if shot.framing == framing:
            raise StoryPlanError(f'{shot_id} already uses {framing} framing')
        shots = list(self.shots)
        shots[index] = replace(shot, framing=framing)
        return self._reconcile(context, shots)

    def split_shot(self, context, shot_id, after_claim_id, new_shot_id):
        self.validate(context)
        index = self._index(shot_id)
        identifier(new_shot_id, 'new_shot_id')
        if new_shot_id in {s.shot_id for s in self.shots}:
            raise StoryPlanError('Shot ID already exists')
        shot = self.shots[index]
        ids = self.shot_claims(context, shot)
        if after_claim_id not in ids[:-1]:
            raise StoryPlanError('Split point must be an interior claim of the shot')
        cut = ids.index(after_claim_id)
        first = replace(shot, last_claim_id=ids[cut], proposal_source='user').cleared()
        second = replace(shot, shot_id=new_shot_id, first_claim_id=ids[cut + 1], proposal_source='user').cleared()
        return self._reconcile(context, list(self.shots[:index]) + [first, second] + list(self.shots[index + 1:]))

    def merge_with_next(self, context, shot_id):
        """Merge a shot with the next one. The merged shot keeps the first shot's asset and motion (the
        second shot's motion is dropped). 3D-1B (D4): shots with different framing are never merged, so an
        explicit editorial choice cannot be lost silently."""
        self.validate(context)
        index = self._index(shot_id)
        if index == len(self.shots) - 1:
            raise StoryPlanError('The last shot has no next shot to merge')
        if self.shots[index].framing != self.shots[index + 1].framing:
            raise StoryPlanError(f'{shot_id} and {self.shots[index + 1].shot_id} use different framing; '
                                 'set the same framing on both before merging')
        merged = replace(self.shots[index], last_claim_id=self.shots[index + 1].last_claim_id,
                         proposal_source='user').cleared()
        return self._reconcile(context, list(self.shots[:index]) + [merged] + list(self.shots[index + 2:]))

    def retime(self, source_context, context, claim_timings):
        """Timing-only migration (3B-2). `source_context` is the context the plan is currently
        bound to; `context` is the new, measured or reviewed, context.

        Order: (1) validate THIS plan against source_context, so a stale or tampered plan (sources,
        timings, cues, acknowledgments, shot approvals, plan approval) is refused before any
        migration; (2) require source_context and context to differ ONLY in timing_method and
        alignment_sha256; (3) refuse a char_share_v1 target; (4) rebind and reconcile. Shot approvals
        survive only if their assignment bindings are unchanged; plan approval is always cleared."""
        if not isinstance(source_context, CompositionContext) or not isinstance(context, CompositionContext):
            raise StoryPlanError('Retiming requires the original and the new CompositionContext')
        self.validate(source_context)
        old, new = source_context.binding(), context.binding()
        changed = [f.name for f in fields(SourceBinding)
                   if f.name not in ('timing_method', 'alignment_sha256')
                   and getattr(old, f.name) != getattr(new, f.name)]
        if changed:
            raise StoryPlanError('Retiming is a timing-only migration; sources changed: ' + ', '.join(changed))
        if context.timing_method == 'char_share_v1':
            raise StoryPlanError('Retiming requires measured timing from a bound alignment')
        candidate = replace(self, sources=new, claim_timings=tuple(claim_timings))
        return candidate._reconcile(context, candidate.shots)

    def acknowledge(self, context, shot_id, risk_code):
        """Explicit, individual acknowledgment of one risk code on one shot."""
        analysis = self.validate(context)
        index = self._index(shot_id)
        choice(risk_code, RISK_CODES, 'risk_code')
        info, shot = analysis[index], self.shots[index]
        if risk_code not in info['risk_codes']:
            raise StoryPlanError('This shot does not carry that risk code')
        if risk_code in {a.risk_code for a in shot.acknowledgments}:
            raise StoryPlanError('Risk already acknowledged for this shot')
        ack = Acknowledgment(risk_code, self._ack_fingerprint(risk_code, info['binding']))
        shots = list(self.shots)
        shots[index] = replace(shot, acknowledgments=shot.acknowledgments + (ack,))
        return self._reconcile(context, shots)

    def confirm_shot(self, context, shot_id):
        """Confirm one visual assignment; risky shots need every acknowledgment first."""
        analysis = self.validate(context)
        index = self._index(shot_id)
        info, shot = analysis[index], self.shots[index]
        missing = set(info['risk_codes']) - {a.risk_code for a in shot.acknowledgments}
        if missing:
            raise StoryPlanError('Acknowledge required risks first: ' + ', '.join(sorted(missing)))
        shots = list(self.shots)
        shots[index] = replace(shot, assignment_approval=info['binding'])
        return self._reconcile(context, shots)

    def confirm_low_risk_shots(self, context, shot_ids):
        """Batch confirmation for future UIs. Refuses the whole batch if any shot is not low risk."""
        analysis = {info['shot_id']: info for info in self.validate(context)}
        ids = list(shot_ids)
        if not ids or len(set(ids)) != len(ids) or any(i not in analysis for i in ids):
            raise StoryPlanError('Batch confirmation requires distinct known shot IDs')
        if any(analysis[i]['risk_tier'] != 'low' for i in ids):
            raise StoryPlanError('Only low-risk shots can be batch-confirmed; acknowledge risky shots individually')
        shots = [replace(s, assignment_approval=analysis[s.shot_id]['binding']) if s.shot_id in ids else s
                 for s in self.shots]
        return self._reconcile(context, shots)

    def caption_layout_issues(self, context):
        """Cue IDs whose text cannot be laid out in CUE_MAX_LINES lines of CUE_LINE_CHARS characters."""
        claims = {c.claim_id: c for _, c in context.claims()}
        return [cue.cue_id for cue in self.cues
                if wrap_cue_text(claims[cue.claim_id].text[cue.char_start:cue.char_end]) is None]

    def refit_caption_cues(self, context):
        """Explicit user action (3B-3C): a new version in which every cue fits the caption layout.

        Only cues that do not fit are split, at word boundaries, by refit_cue_range; every other cue
        keeps its exact range and ID. Cue IDs are renumbered ({claim_id}-cue-{n}) only within claims
        that gained cues. Narration text, claim timings, shots and sources are unchanged, and cue frames
        keep coming from cue_frames(). Plan approval is cleared because its fingerprint covers the cues;
        shot assignment approvals and acknowledgments are kept only while their bindings (which do not
        include captions) still match, exactly as for every other edit."""
        self.validate(context)
        claims = {c.claim_id: c for _, c in context.claims()}
        grouped = {}
        for cue in self.cues:
            grouped.setdefault(cue.claim_id, []).append(cue)
        cues, split = [], []
        for claim_id, claim_cues in grouped.items():
            text = claims[claim_id].text
            ranges = []
            for cue in claim_cues:
                pieces = refit_cue_range(text, cue.char_start, cue.char_end, label=cue.cue_id)
                if len(pieces) > 1:
                    split.append(cue.cue_id)
                ranges += pieces
            if len(ranges) == len(claim_cues):
                cues += claim_cues
            else:
                cues += [CaptionCue(f'{claim_id}-cue-{index}', claim_id, s, e)
                         for index, (s, e) in enumerate(ranges, 1)]
        if not split:
            raise StoryPlanError('Every caption cue already fits the caption layout; no new version is needed')
        return self._reconcile(context, self.shots, cues=tuple(cues))

    # ---- cue timing (3C-4B-2): explicit user actions; derived frames are estimates, never confirmations
    def _cue_claims(self):
        grouped = {}
        for cue in self.cues:
            grouped.setdefault(cue.claim_id, []).append((cue.cue_id, cue.char_start, cue.char_end))
        return [(t.claim_id, t.start_sample, t.end_sample, tuple(grouped.get(t.claim_id, ())))
                for t in self.claim_timings]

    def derived_cue_frames(self):
        """pause_aware_v1 frames before manual overrides, plus each claim's (first, limit, minimum) window."""
        if self.cue_timing is None:
            raise StoryPlanError('This plan uses legacy character-share cue timing (char_share_v1)')
        return pause_aware_cue_frames(self._cue_claims(), self.cue_timing.silences, self.total_frames)

    def resolved_cue_timing(self):
        """{cue_id: (start_frame, end_frame, status)} after strictly validated manual overrides.
        status is 'derived' or 'manual_override'; never 'user_confirmed'."""
        derived, windows = self.derived_cue_frames()
        order = [c.cue_id for c in self.cues]
        claim_of = {c.cue_id: c.claim_id for c in self.cues}
        timing = {t.claim_id: t for t in self.claim_timings}
        result = {cue_id: (start, end, 'derived') for cue_id, (start, end) in derived.items()}
        positions = []
        for override in self.cue_timing.overrides:
            if override.cue_id not in derived:
                raise StoryPlanError(f'{override.cue_id}: override for an unknown cue')
            positions.append(order.index(override.cue_id))
            if (override.base_start_frame, override.base_end_frame) != derived[override.cue_id]:
                raise StoryPlanError(f'CUE_OVERRIDE_STALE: {override.cue_id}: the derived timing changed since '
                                     'the override was made; clear it and re-apply')
            claim_id = claim_of[override.cue_id]
            _, limit, minimum = windows[claim_id]
            first = sample_to_frame(timing[claim_id].start_sample)
            if override.start_frame < first or override.end_frame > limit \
                    or override.end_frame - override.start_frame < minimum:
                raise StoryPlanError(f"CUE_OVERRIDE_OUT_OF_RANGE: {override.cue_id} must start inside its claim "
                                     f"(frame {first} or later), end by frame {limit} (before the next claim's "
                                     f"speech) and last at least {minimum} frames")
            result[override.cue_id] = (override.start_frame, override.end_frame, 'manual_override')
        if positions != sorted(positions):
            raise StoryPlanError('cue_timing.overrides must follow cue order')
        track = [result[cue_id] for cue_id in order]
        if any(a[1] > b[0] for a, b in zip(track, track[1:])):
            raise StoryPlanError('CUE_OVERRIDE_OVERLAP: caption cues must stay ordered and must not overlap')
        return result

    def apply_pause_aware_cue_timing(self, context, silences):
        """Explicit user action. Use alignment.apply_pause_aware_cues, which takes the silences from the
        reviewed alignment this plan is bound to (the approval gate re-checks them). A NEW version: plan
        approval is cleared because its fingerprint covers cue timing; earlier manual overrides are
        discarded. Shot approvals are kept while their bindings (which exclude captions) still match."""
        self.validate(context)
        if self.sources.timing_method != 'reviewed_alignment_v1':
            raise StoryPlanError('pause_aware_v1 cue timing requires human-reviewed claim timing (reviewed_alignment_v1)')
        timing = CueTiming(CUE_TIMING_METHODS[0], check_silences(tuple(tuple(p) for p in silences),
                                                                 self.sources.audio_samples))
        if self.cue_timing == timing:
            raise StoryPlanError('The plan already uses exactly this pause_aware_v1 cue timing')
        return self._reconcile(context, self.shots, cue_timing=timing)

    def override_cue_frames(self, context, cue_id, start_frame, end_frame):
        """Explicit user action: set ONE cue's frames [start_frame, end_frame). Strictly validated (inside
        its claim, ending before the next claim's speech, minimum length, no overlap). A NEW version that
        clears plan approval. Records provenance (source and replaced derived frames), not review."""
        self.validate(context)
        if self.cue_timing is None:
            raise StoryPlanError('Manual cue overrides require pause_aware_v1 cue timing')
        derived, _ = self.derived_cue_frames()
        if cue_id not in derived:
            raise StoryPlanError('Unknown cue')
        override = CueFrameOverride(cue_id, start_frame, end_frame, *derived[cue_id])
        if override in self.cue_timing.overrides:
            raise StoryPlanError('This cue already has exactly this override')
        order = [c.cue_id for c in self.cues]
        overrides = sorted([o for o in self.cue_timing.overrides if o.cue_id != cue_id] + [override],
                           key=lambda o: order.index(o.cue_id))
        return self._reconcile(context, self.shots, cue_timing=replace(self.cue_timing, overrides=tuple(overrides)))

    def clear_cue_override(self, context, cue_id):
        """Explicit user action: remove ONE cue's manual override. A NEW version that clears plan approval."""
        self.validate(context)
        if self.cue_timing is None or cue_id not in {o.cue_id for o in self.cue_timing.overrides}:
            raise StoryPlanError('This cue has no manual override')
        kept = tuple(o for o in self.cue_timing.overrides if o.cue_id != cue_id)
        return self._reconcile(context, self.shots, cue_timing=replace(self.cue_timing, overrides=kept))

    def cue_timing_summary(self, context):
        """Metadata only (IDs, frames, labels): never narration text."""
        self.validate(context)
        if self.cue_timing is None:
            rows = [(c.cue_id, c.claim_id, *self.cue_frames(context, c), 'estimated') for c in self.cues]
            method = 'char_share_v1'
        else:
            resolved = self.resolved_cue_timing()
            rows = [(c.cue_id, c.claim_id, *resolved[c.cue_id]) for c in self.cues]
            method = self.cue_timing.method
        cues = [{'cue_id': r[0], 'claim_id': r[1], 'start_frame': r[2], 'end_frame': r[3], 'status': r[4]}
                for r in rows]
        return {'cue_timing_method': method, 'cue_count': len(cues),
                'derived': sum(r['status'] == 'derived' for r in cues),
                'manual_override': sum(r['status'] == 'manual_override' for r in cues),
                'silences': 0 if self.cue_timing is None else len(self.cue_timing.silences),
                'cues': cues, 'note': CUE_TIMING_NOTE}
    def confirm_storyplan_final_use(self, context):
        """Explicit user action. Technical-scope StoryPlan approval is NOT final authorization."""
        self.validate(context)
        context.storyplan.validate(context.manifest, for_export=True)
        return self._reconcile(context, self.shots, storyplan_final_use_sha256=context.binding().storyplan_sha256)

    # Approval gate design (3B-2b): a consistency gate over local files, NOT authentication. Only
    # reviewed_alignment_v1 timing is approvable, and only with ReviewedAlignmentEvidence whose
    # alignment hash and spans match this plan. Nothing here proves who confirmed a boundary; it
    # detects stale or inconsistent local state. Estimated and machine-measured timing never pass.
    def _require_reviewed_timing(self, context, alignment_review):
        method = self.sources.timing_method
        if method == 'char_share_v1':
            raise StoryPlanError('Estimated timing cannot be approved; measured alignment (3B-2) is required')
        if method != 'reviewed_alignment_v1':
            raise StoryPlanError('TIMING_NOT_REVIEWED: machine-measured timing (' + method + ') is never '
                                 'approvable; human-reviewed alignment (reviewed_alignment_v1) is required')
        if not isinstance(alignment_review, ReviewedAlignmentEvidence):
            raise StoryPlanError('ALIGNMENT_EVIDENCE_MISSING: reviewed timing needs reviewed-alignment '
                                 'evidence (use alignment.approve_plan)')
        spans = tuple((t.claim_id, t.start_sample, t.end_sample) for t in self.claim_timings)
        if alignment_review.alignment_sha256 != self.sources.alignment_sha256 \
                or alignment_review.spans != spans:
            raise StoryPlanError('ALIGNMENT_STALE: reviewed-alignment evidence does not match this plan')
        if self.cue_timing is not None and alignment_review.silences != self.cue_timing.silences:
            raise StoryPlanError('ALIGNMENT_STALE: cue-timing silences do not match the reviewed alignment')

    def approve(self, context, *, scope, alignment_review=None):
        """Plan-level approval of visual assignments. Never bypasses export validation."""
        choice(scope, SCOPES, 'approval scope')
        analysis = self.validate(context)
        self._require_reviewed_timing(context, alignment_review)
        if any(s.assignment_approval is None for s in self.shots):
            raise StoryPlanError('Every shot assignment must be confirmed before plan approval')
        if any('SHOT_TOO_SHORT' in info['warnings'] for info in analysis):
            raise StoryPlanError('Shots shorter than 2 seconds block approval')
        if scope == 'final' and self.storyplan_final_use_sha256 != context.binding().storyplan_sha256:
            raise StoryPlanError('Final scope requires explicit StoryPlan final-use confirmation')
        return replace(self, version=self.version + 1, review_status='user_confirmed', approval_scope=scope,
                       approved_fingerprint=self._plan_binding(scope))

    def check_export_eligibility(self, context, *, scope, alignment_review=None):
        """Composition approval is additive: StoryPlan and narration export gates still apply.
        The reviewed-timing evidence requirement mirrors approve()."""
        choice(scope, SCOPES, 'export scope')
        self.validate(context)
        self._require_reviewed_timing(context, alignment_review)
        if self.review_status != 'user_confirmed' or self.approval_scope != scope:
            raise StoryPlanError('Composition requires explicit approval for the requested export scope')
        context.storyplan.validate(context.manifest, for_export=True)
        context.narration.validate(context.manifest, for_export=True, scope='final')
        if scope == 'final' and self.storyplan_final_use_sha256 != context.binding().storyplan_sha256:
            raise StoryPlanError('Final export requires explicit StoryPlan final-use confirmation')
        return True

    def review_summary(self, context, alignment_status=None):
        """Metadata-only status: IDs, frames, labels and requirements. Never narration text.

        alignment_status is the optional mapping from alignment.review_readiness (metadata only)."""
        if alignment_status is not None and not isinstance(alignment_status, dict):
            raise StoryPlanError('alignment_status: expected the review_readiness mapping')
        analysis = self.validate(context)
        rows = []
        for shot, info in zip(self.shots, analysis):
            acked = {a.risk_code for a in shot.acknowledgments}
            rows.append({'shot_id': shot.shot_id, 'segment_ids': info['segment_ids'],
                         'claim_ids': info['claim_ids'], 'asset_id': shot.asset_id,
                         'neutral_card': shot.asset_id is None, 'visual_basis': info['basis'],
                         'risk_codes': info['risk_codes'], 'risk_tier': info['risk_tier'],
                         'required_acknowledgments': [r for r in info['risk_codes'] if r not in acked],
                         'individual_acknowledgment_required': info['risk_tier'] != 'low',
                         'batch_confirmable': info['risk_tier'] == 'low',
                         'start_frame': info['start_frame'], 'end_frame': info['end_frame'],
                         'duration_seconds': round((info['end_frame'] - info['start_frame']) / FPS, 3),
                         'warnings': info['warnings'], 'proposal_source': shot.proposal_source, 'motion': shot.motion,
                         'framing': shot.framing,
                         'human_review': [MOTION_CROP_REVIEW] if shot.framing == 'editorial' and shot.motion != 'static'
                         else [],
                         'assignment_confirmed': shot.assignment_approval is not None})
        blockers = []
        if self.sources.timing_method == 'char_share_v1':
            blockers.append('TIMING_ESTIMATED')
        elif self.sources.timing_method != 'reviewed_alignment_v1':
            blockers.append('TIMING_NOT_REVIEWED')
        elif alignment_status is None:
            blockers.append('ALIGNMENT_NOT_SUPPLIED')
        if alignment_status is not None:
            blockers += [b for b in alignment_status.get('blockers', ()) if b not in blockers]
            if self.sources.timing_method != 'char_share_v1' and 'ALIGNMENT_STALE' not in blockers \
                    and alignment_status.get('alignment_sha256') != self.sources.alignment_sha256:
                blockers.append('ALIGNMENT_STALE')
        if any(not r['assignment_confirmed'] for r in rows):
            blockers.append('UNCONFIRMED_SHOTS')
        if any('SHOT_TOO_SHORT' in r['warnings'] for r in rows):
            blockers.append('SHOT_TOO_SHORT')
        if self.storyplan_final_use_sha256 is None:
            blockers.append('STORYPLAN_FINAL_USE_NOT_CONFIRMED')
        summary = {'composition_id': self.composition_id, 'version': self.version,
                   'total_frames': self.total_frames, 'duration_seconds': round(self.total_frames / FPS, 3),
                   'profile': f'{self.width}x{self.height}@{self.fps}', 'timing_method': self.sources.timing_method,
                   'timing_status': sorted({t.status for t in self.claim_timings}),
                   'cue_count': len(self.cues), 'review_status': self.review_status,
                   'approval_scope': self.approval_scope, 'approval_blockers': blockers, 'shots': rows,
                   'human_review_shots': [r['shot_id'] for r in rows if r['human_review']],
                   'visual_review_note': VISUAL_REVIEW_NOTE}
        if alignment_status is not None:
            summary['alignment_review_status'] = alignment_status.get('alignment_review_status')
            summary['audio_fidelity_status'] = alignment_status.get('audio_fidelity_status')
        return summary
