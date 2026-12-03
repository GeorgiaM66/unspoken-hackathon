"""Offline silence detection and boundary suggestions (Milestone 3B-2a).

A silence suggestion marks a detected pause near an estimated claim boundary. It is
NOT verified speech-text alignment: a pause carries no information about which words
surround it, and audio that dropped or added words would still produce confident-looking
suggestions. Generators produce only 'estimated' and 'silence_suggested'. A boundary may be
'user_confirmed' (3B-2b) only through an explicit review operation that attaches a
BoundaryConfirmation; generators and from_generated_dict never create or accept one.
'externally_verified' is not supported at all.

Timing review and audio content fidelity are separate concerns: alignment_review_status
tracks whether a person reviewed the timing; audio_fidelity_status tracks whether a
person verified the spoken words match the approved script. alignment_review_status is a
rollup: 'user_confirmed' only when there is at least one boundary and every boundary carries a valid
confirmation (a zero-boundary result can never reach user_confirmed through this path). A fidelity
status of 'user_verified' or 'mismatch_found' needs a FidelityRecord bound to the audio and narration
text hashes; a stale record makes validate(context) raise 'stale fidelity' (never silently verified, and
mismatch_found keeps blocking). Timing confirmation never changes fidelity; only set_audio_fidelity does.

A BoundaryConfirmation fingerprint is a consistency and staleness check only. It shows that
the record's fields agree with each other and with the current sources. It is NOT
authentication, NOT proof of who confirmed, and does not stop someone who edits the JSON
and recomputes the fingerprint.

Deterministic and offline: standard-library WAV reading and RMS analysis only. No
FFmpeg, network, models or new dependencies. The WAV is read, never written. Match
margins are matching diagnostics, never probabilities or verification. Results contain
sample coordinates and claim IDs only, never narration text.
"""
from array import array
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
from operator import mul
from pathlib import Path
import statistics
import sys
import wave

from backend.app.composition import (SAMPLE_RATE, SAMPLES_PER_FRAME, ClaimTiming, CompositionContext, CompositionPlan, ReviewedAlignmentEvidence, _int, _sha, _strict, _tuple_of,
                                     canonical_hash, estimate_timing, sample_to_frame, text_sha256, total_frames_for)
from backend.app.storyplan import StoryPlanError, choice, identifier

METHOD = 'silence_suggest_v1'
ESTIMATE_METHOD = 'char_share_v1'
DETECTOR_KIND = 'rms_v1'
BOUNDARY_STATUSES = ('estimated', 'silence_suggested', 'user_confirmed')
GENERATED_STATUSES = ('estimated', 'silence_suggested')
REVIEW_STATUSES = ('unreviewed', 'user_confirmed')
FIDELITY_STATUSES = ('unverified', 'user_verified', 'mismatch_found')
RECORDED_FIDELITY = ('user_verified', 'mismatch_found')
FIDELITY_TAG = 'audio_fidelity_v1'
CONFIRMATION_TAG = 'boundary_confirmation_v1'
REASON_CODES = ('PAUSE_MATCHED', 'NO_PAUSE_IN_WINDOW', 'PAUSE_CLAIMED_BY_NEIGHBOR',
                'AMBIGUOUS_MATCH', 'THRESHOLD_UNSTABLE', 'ORDER_CONFLICT')
MAX_WAV_BYTES = 256 * 1024 * 1024
FULL_SCALE_SQUARED = 32768.0 ** 2
NOTE = ('Silence suggestions mark detected pauses near estimated claim boundaries. They are NOT verified '
        'speech-text alignment and do not establish which words surround a pause. Match margins are '
        'matching diagnostics, not probabilities. Audio content fidelity is unverified.')


# --------------------------------------------------------------------------- models

@dataclass(frozen=True)
class DetectorParams:
    kind: str = DETECTOR_KIND
    window_ms: int = 10
    threshold_dbfs: int = -35
    min_pause_ms: int = 200
    sensitivity_db: int = 5
    max_shift_ms: int = 1500
    ambiguity_margin_ms: int = 300

    def __post_init__(self):
        choice(self.kind, (DETECTOR_KIND,), 'detector.kind')
        for name, low, high in (('window_ms', 5, 50), ('threshold_dbfs', -80, -10), ('min_pause_ms', 50, 2000),
                                ('sensitivity_db', 1, 20), ('max_shift_ms', 100, 5000),
                                ('ambiguity_margin_ms', 0, 5000)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise StoryPlanError(f'detector.{name}: expected an integer from {low} to {high}')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data)

    @staticmethod
    def samples(milliseconds, rate):
        return milliseconds * rate // 1000


@dataclass(frozen=True)
class Pause:
    start_sample: int
    end_sample: int

    def __post_init__(self):
        _int(self.start_sample, 'pause.start_sample')
        _int(self.end_sample, 'pause.end_sample', 1)
        if self.end_sample <= self.start_sample:
            raise StoryPlanError('pause: end_sample must exceed start_sample')

    @property
    def mid(self):
        return (self.start_sample + self.end_sample) // 2

    @property
    def length(self):
        return self.end_sample - self.start_sample

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data)


@dataclass(frozen=True)
class BoundaryConfirmation:
    """A person's chosen sample for one boundary, bound to the sources it was chosen against.

    The fingerprint is a deterministic consistency/staleness check over the other fields. It is
    not authentication or identity proof, and it is not tamper-proof against deliberate edits.
    """
    after_claim_id: str
    selected_sample: int
    audio_sha256: str
    narration_text_sha256: str
    narration_fingerprint: str | None
    storyplan_sha256: str
    manifest_sha256: str
    estimate_sha256: str
    base_alignment_sha256: str
    fingerprint: str

    def __post_init__(self):
        identifier(self.after_claim_id, 'confirmation.after_claim_id')
        _int(self.selected_sample, 'confirmation.selected_sample', 1)
        for name in ('audio_sha256', 'narration_text_sha256', 'storyplan_sha256', 'manifest_sha256',
                     'estimate_sha256', 'base_alignment_sha256', 'fingerprint'):
            _sha(getattr(self, name), f'confirmation.{name}')
        _sha(self.narration_fingerprint, 'confirmation.narration_fingerprint', optional=True)
        if self.fingerprint != self.expected_fingerprint():
            raise StoryPlanError(f'{self.after_claim_id}: confirmation fingerprint is inconsistent with its fields')

    def expected_fingerprint(self):
        content = asdict(self)
        content.pop('fingerprint')
        return canonical_hash([CONFIRMATION_TAG, content])

    @classmethod
    def create(cls, context, base_alignment_sha256, after_claim_id, selected_sample):
        """Bind a chosen sample to the current sources. Called only by explicit review operations."""
        if not isinstance(context, CompositionContext):
            raise StoryPlanError('Confirmation requires a CompositionContext')
        binding = context.binding()
        fields_ = {'after_claim_id': after_claim_id, 'selected_sample': selected_sample,
                   'audio_sha256': binding.audio_sha256, 'narration_text_sha256': binding.narration_text_sha256,
                   'narration_fingerprint': binding.narration_fingerprint,
                   'storyplan_sha256': binding.storyplan_sha256, 'manifest_sha256': binding.manifest_sha256,
                   'estimate_sha256': estimate_hash(context), 'base_alignment_sha256': base_alignment_sha256}
        return cls(**fields_, fingerprint=canonical_hash([CONFIRMATION_TAG, fields_]))

    def check(self, context, base_alignment_sha256, audio_samples):
        """Raise if this confirmation is stale against the current sources or base alignment."""
        binding = context.binding()
        current = {'audio_sha256': binding.audio_sha256, 'narration_text_sha256': binding.narration_text_sha256,
                   'narration_fingerprint': binding.narration_fingerprint,
                   'storyplan_sha256': binding.storyplan_sha256, 'manifest_sha256': binding.manifest_sha256,
                   'estimate_sha256': estimate_hash(context), 'base_alignment_sha256': base_alignment_sha256}
        for name, value in current.items():
            if getattr(self, name) != value:
                raise StoryPlanError(f'{self.after_claim_id}: confirmation is stale ({name} changed)')
        if not 0 < self.selected_sample < audio_samples:
            raise StoryPlanError(f'{self.after_claim_id}: confirmed sample must be inside the audio')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data)


@dataclass(frozen=True)
class FidelityRecord:
    """A person's explicit fidelity judgement, bound to the audio and narration text it was made against.

    The fingerprint is a deterministic consistency/staleness check over the status and hashes. It is
    not authentication, not identity proof, and not tamper-proof against deliberate JSON edits.
    """
    status: str
    audio_sha256: str
    narration_text_sha256: str
    fingerprint: str

    def __post_init__(self):
        choice(self.status, RECORDED_FIDELITY, 'fidelity_record.status')
        for name in ('audio_sha256', 'narration_text_sha256', 'fingerprint'):
            _sha(getattr(self, name), f'fidelity_record.{name}')
        if self.fingerprint != self.expected_fingerprint():
            raise StoryPlanError('fidelity record fingerprint is inconsistent with its fields')

    def expected_fingerprint(self):
        content = asdict(self)
        content.pop('fingerprint')
        return canonical_hash([FIDELITY_TAG, content])

    @classmethod
    def create(cls, context, status):
        if not isinstance(context, CompositionContext):
            raise StoryPlanError('Fidelity record requires a CompositionContext')
        fields_ = {'status': status, 'audio_sha256': context.audio_sha256,
                   'narration_text_sha256': text_sha256(context.narration.text)}
        return cls(**fields_, fingerprint=canonical_hash([FIDELITY_TAG, fields_]))

    def check(self, context):
        if self.audio_sha256 != context.audio_sha256 or \
                self.narration_text_sha256 != text_sha256(context.narration.text):
            raise StoryPlanError('Stale fidelity: audio or narration changed since the fidelity record was made')

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data)


@dataclass(frozen=True)
class BoundaryAlignment:
    """One interior claim boundary. Matching diagnostics are kept even when demoted."""
    after_claim_id: str
    estimated_sample: int
    status: str = 'estimated'
    reasons: tuple[str, ...] = ()
    matched_pause_index: int | None = None
    candidate_sample: int | None = None
    shift_samples: int | None = None
    margin_samples: int | None = None
    threshold_stable: bool | None = None
    confirmation: BoundaryConfirmation | None = None

    def __post_init__(self):
        identifier(self.after_claim_id, 'boundary.after_claim_id')
        _int(self.estimated_sample, 'boundary.estimated_sample', 1)
        choice(self.status, BOUNDARY_STATUSES, 'boundary.status')
        if not isinstance(self.reasons, tuple) or not self.reasons or len(set(self.reasons)) != len(self.reasons):
            raise StoryPlanError('boundary.reasons: expected a nonempty tuple of distinct reason codes')
        for reason in self.reasons:
            choice(reason, REASON_CODES, 'boundary reason')
        diagnostics = (self.candidate_sample, self.shift_samples, self.margin_samples, self.threshold_stable)
        if self.matched_pause_index is None:
            if any(value is not None for value in diagnostics):
                raise StoryPlanError('boundary: match diagnostics require a matched pause')
        else:
            _int(self.matched_pause_index, 'boundary.matched_pause_index')
            _int(self.candidate_sample, 'boundary.candidate_sample', 1)
            _int(self.margin_samples, 'boundary.margin_samples')
            if type(self.shift_samples) is not int or self.candidate_sample - self.estimated_sample != self.shift_samples:
                raise StoryPlanError('boundary.shift_samples must equal candidate minus estimate')
            if type(self.threshold_stable) is not bool:
                raise StoryPlanError('boundary.threshold_stable: expected a boolean')
        if self.status == 'silence_suggested':
            if self.matched_pause_index is None or self.reasons != ('PAUSE_MATCHED',) or self.threshold_stable is not True:
                raise StoryPlanError('silence_suggested requires a stable, unambiguous matched pause')
        elif 'PAUSE_MATCHED' in self.reasons and self.status != 'user_confirmed':
            raise StoryPlanError('PAUSE_MATCHED is reserved for silence_suggested and user_confirmed boundaries')
        # A confirmed boundary keeps the machine diagnostics (reasons, pause match) as history.
        if (self.status == 'user_confirmed') != (self.confirmation is not None):
            raise StoryPlanError(f'{self.after_claim_id}: user_confirmed requires exactly one confirmation record')
        if self.confirmation is not None:
            if not isinstance(self.confirmation, BoundaryConfirmation):
                raise StoryPlanError('boundary.confirmation: expected a BoundaryConfirmation')
            if self.confirmation.after_claim_id != self.after_claim_id:
                raise StoryPlanError(f'{self.after_claim_id}: confirmation belongs to a different boundary')

    @property
    def chosen_sample(self):
        if self.status == 'user_confirmed':
            return self.confirmation.selected_sample
        return self.candidate_sample if self.status == 'silence_suggested' else self.estimated_sample

    @classmethod
    def from_dict(cls, data):
        def reasons(value):
            if not isinstance(value, list):
                raise StoryPlanError('boundary.reasons: expected an array')
            return tuple(value)
        def confirmation(value):
            return None if value is None else BoundaryConfirmation.from_dict(value)
        return _strict(cls, data, {'reasons': reasons, 'confirmation': confirmation})


@dataclass(frozen=True)
class AlignmentResult:
    alignment_id: str
    version: int
    audio_sha256: str
    audio_samples: int
    sample_rate: int
    narration_id: str
    narration_version: int
    narration_text_sha256: str
    estimate_sha256: str
    detector: DetectorParams
    pauses: tuple[Pause, ...]
    leading_silence_samples: int
    trailing_silence_samples: int
    strict_pause_count: int
    lenient_pause_count: int
    boundaries: tuple[BoundaryAlignment, ...]
    method: str = METHOD
    estimate_method: str = ESTIMATE_METHOD
    alignment_review_status: str = 'unreviewed'
    audio_fidelity_status: str = 'unverified'
    fidelity_record: FidelityRecord | None = None

    def __post_init__(self):
        identifier(self.alignment_id, 'alignment_id')
        identifier(self.narration_id, 'narration_id')
        _int(self.version, 'version', 1)
        _int(self.narration_version, 'narration_version', 1)
        _int(self.audio_samples, 'audio_samples', 1)
        _int(self.sample_rate, 'sample_rate', 1)
        for name in ('leading_silence_samples', 'trailing_silence_samples', 'strict_pause_count', 'lenient_pause_count'):
            _int(getattr(self, name), name)
        for name in ('audio_sha256', 'narration_text_sha256', 'estimate_sha256'):
            _sha(getattr(self, name), name)
        choice(self.method, (METHOD,), 'method')
        choice(self.estimate_method, (ESTIMATE_METHOD,), 'estimate_method')
        choice(self.alignment_review_status, REVIEW_STATUSES, 'alignment_review_status')
        choice(self.audio_fidelity_status, FIDELITY_STATUSES, 'audio_fidelity_status')
        if not isinstance(self.detector, DetectorParams):
            raise StoryPlanError('detector must be DetectorParams')
        for name, model in (('pauses', Pause), ('boundaries', BoundaryAlignment)):
            value = getattr(self, name)
            if not isinstance(value, tuple) or any(not isinstance(v, model) for v in value):
                raise StoryPlanError(f'{name}: expected a tuple of {model.__name__}')
        if (self.audio_fidelity_status in RECORDED_FIDELITY) != (self.fidelity_record is not None):
            raise StoryPlanError('Fidelity status other than unverified requires exactly one fidelity record')
        if self.fidelity_record is not None:
            record = self.fidelity_record
            if not isinstance(record, FidelityRecord) or record.status != self.audio_fidelity_status:
                raise StoryPlanError('Fidelity record is inconsistent with audio_fidelity_status')
            if record.audio_sha256 != self.audio_sha256 or record.narration_text_sha256 != self.narration_text_sha256:
                raise StoryPlanError('Stale fidelity: record does not match the alignment sources')
        confirmed = [b.status == 'user_confirmed' for b in self.boundaries]
        if (self.alignment_review_status == 'user_confirmed') != (bool(confirmed) and all(confirmed)):
            raise StoryPlanError('alignment_review_status is user_confirmed only when every boundary is user_confirmed')
        base = base_alignment_hash(self)
        for boundary in self.boundaries:
            if boundary.confirmation is not None and boundary.confirmation.base_alignment_sha256 != base:
                raise StoryPlanError(f'{boundary.after_claim_id}: confirmation is stale (base_alignment_sha256 changed)')

    def to_dict(self):
        return json.loads(json.dumps(asdict(self)))

    @classmethod
    def from_dict(cls, data):
        return _strict(cls, data, {'detector': DetectorParams.from_dict, 'pauses': _tuple_of(Pause),
                                   'boundaries': _tuple_of(BoundaryAlignment),
                                   'fidelity_record': lambda v: None if v is None else FidelityRecord.from_dict(v)})

    @classmethod
    def from_generated_dict(cls, data):
        """Untrusted input cannot carry review or fidelity state, or any non-generated status."""
        if not isinstance(data, dict) or not isinstance(data.get('boundaries'), list):
            raise StoryPlanError('Generated alignment requires an object with a boundaries array')
        if any(k in data for k in ('alignment_review_status', 'audio_fidelity_status', 'fidelity_record')):
            raise StoryPlanError('Generated alignment cannot supply review or fidelity status')
        for row in data['boundaries']:
            if not isinstance(row, dict) or row.get('status', 'estimated') not in GENERATED_STATUSES:
                raise StoryPlanError('Generated boundaries may only be estimated or silence_suggested')
            if row.get('confirmation') is not None:
                raise StoryPlanError('Generated boundaries cannot carry a confirmation record')
        return cls.from_dict(data)

    def validate(self, context):
        """Re-check source binding, structure and provenance against current inputs."""
        if not isinstance(context, CompositionContext):
            raise StoryPlanError('Alignment validation requires a CompositionContext')
        narration = context.narration
        expected = {'audio_sha256': context.audio_sha256, 'audio_samples': context.audio_samples,
                    'narration_id': narration.narration_id, 'narration_version': narration.version,
                    'narration_text_sha256': text_sha256(narration.text), 'estimate_sha256': estimate_hash(context)}
        for name, value in expected.items():
            if getattr(self, name) != value:
                raise StoryPlanError(f'Alignment is stale: source changed ({name})')
        if self.sample_rate != SAMPLE_RATE:
            raise StoryPlanError('Alignment requires 48 kHz audio')
        if self.fidelity_record is not None:
            self.fidelity_record.check(context)  # raises 'Stale fidelity'; never treated as verified
        timings = estimate_timing(context)
        if [b.after_claim_id for b in self.boundaries] != [t.claim_id for t in timings[:-1]] or \
                [b.estimated_sample for b in self.boundaries] != [t.end_sample for t in timings[:-1]]:
            raise StoryPlanError('Boundaries must match the current estimated claim boundaries')
        minimum = DetectorParams.samples(self.detector.min_pause_ms, self.sample_rate)
        previous_end = 0
        for pause in self.pauses:
            if pause.start_sample <= previous_end or pause.end_sample >= self.audio_samples or pause.length < minimum:
                raise StoryPlanError('Pauses must be interior, ordered, separated and at least min_pause_ms long')
            previous_end = pause.end_sample
        if self.leading_silence_samples + self.trailing_silence_samples > self.audio_samples:
            raise StoryPlanError('Leading and trailing silence exceed the audio length')
        ambiguity = DetectorParams.samples(self.detector.ambiguity_margin_ms, self.sample_rate)
        base = base_alignment_hash(self)
        assigned = []
        for boundary in self.boundaries:
            if boundary.confirmation is not None:
                boundary.confirmation.check(context, base, self.audio_samples)
            if boundary.matched_pause_index is not None:
                if not 0 <= boundary.matched_pause_index < len(self.pauses) or \
                        boundary.candidate_sample != self.pauses[boundary.matched_pause_index].mid:
                    raise StoryPlanError(f'{boundary.after_claim_id}: candidate must be the matched pause midpoint')
                assigned.append(boundary.matched_pause_index)
            if boundary.status == 'silence_suggested' and boundary.margin_samples < ambiguity:
                raise StoryPlanError(f'{boundary.after_claim_id}: ambiguous match cannot be suggested')
        if any(a >= b for a, b in zip(assigned, assigned[1:])):
            raise StoryPlanError('Matched pauses must be distinct and in boundary order')
        chosen = [0] + [b.chosen_sample for b in self.boundaries] + [self.audio_samples]
        if any(a >= b for a, b in zip(chosen, chosen[1:])):
            raise StoryPlanError('Chosen boundaries must be strictly increasing inside the audio')
        return self


# --------------------------------------------------------------------------- detection

def base_alignment_hash(result):
    """Hash of the machine-generated content, ignoring review state.

    Excludes version, review/fidelity status, boundary status and confirmations, so confirming
    one boundary does not invalidate the others. Consistency/staleness check only.
    """
    content = result.to_dict()
    for name in ('version', 'alignment_review_status', 'audio_fidelity_status', 'fidelity_record'):
        content.pop(name)
    for row in content['boundaries']:
        row.pop('status')
        row.pop('confirmation')
    return canonical_hash(content)


REVIEWED_HASH_TAG = 'reviewed_alignment_v1'


def reviewed_alignment_hash(result):
    """Identifies one exact reviewed AlignmentResult version, including review state.

    canonical_hash(['reviewed_alignment_v1', result.to_dict()]): the whole dict, so version,
    boundary statuses, confirmations, review status and fidelity all participate and any review
    change yields a new hash. Contrast with base_alignment_hash, which ignores review state.
    Consistency/staleness check only; not authentication.
    """
    return canonical_hash([REVIEWED_HASH_TAG, result.to_dict()])


def estimate_hash(context):
    return canonical_hash([asdict(t) for t in estimate_timing(context)])


def read_levels(path, window_ms):
    """Read 16-bit PCM with the standard library; return (rate, frames, window, dBFS per window)."""
    path = Path(path)
    if path.stat().st_size > MAX_WAV_BYTES:
        raise StoryPlanError('WAV is unexpectedly large')
    try:
        with wave.open(str(path), 'rb') as handle:
            channels, width = handle.getnchannels(), handle.getsampwidth()
            rate, frames = handle.getframerate(), handle.getnframes()
            if handle.getcomptype() != 'NONE' or width != 2 or channels not in (1, 2):
                raise StoryPlanError('Alignment requires uncompressed 16-bit mono or stereo PCM WAV')
            raw = handle.readframes(frames)
    except (wave.Error, EOFError):
        raise StoryPlanError('Unreadable WAV for alignment') from None
    if frames < 1 or len(raw) != frames * channels * 2:
        raise StoryPlanError('WAV is empty or truncated')
    if (rate * window_ms) % 1000:
        raise StoryPlanError('Window length must be a whole number of samples')
    window = rate * window_ms // 1000
    data = array('h')
    data.frombytes(raw)
    if sys.byteorder == 'big':
        data.byteswap()
    step, levels = window * channels, []
    for start in range(0, len(data), step):
        chunk = data[start:start + step]
        energy = sum(map(mul, chunk, chunk)) / len(chunk)
        levels.append(-math.inf if energy == 0 else 10 * math.log10(energy / FULL_SCALE_SQUARED))
    return rate, frames, window, levels


def detect_pauses(levels, window, frames, threshold_dbfs, min_pause_samples):
    """Interior silent runs of at least min_pause_samples; leading/trailing silence reported separately."""
    min_windows = -(-min_pause_samples // window)
    pauses, leading, trailing = [], 0, 0
    index, count = 0, len(levels)
    while index < count:
        if levels[index] >= threshold_dbfs:
            index += 1
            continue
        start = index
        while index < count and levels[index] < threshold_dbfs:
            index += 1
        begin, end = start * window, min(index * window, frames)
        if start == 0:
            leading = end
        elif index == count:
            trailing = frames - begin
        elif index - start >= min_windows:
            pauses.append(Pause(begin, end))
    return tuple(pauses), leading, trailing


# --------------------------------------------------------------------------- matching

def solve(estimates, mids, max_shift, forbid=None):
    """Minimum-cost monotonic assignment of boundaries to pauses (each used at most once).

    Taking a pause costs |mid - estimate| and is allowed only within max_shift; leaving a
    boundary unmatched costs max_shift + 1, so any in-window pause is preferred. Ties keep
    the earlier pause. Returns (cost, assignment list of pause index or None).
    """
    rows, cols = len(estimates), len(mids)
    penalty = max_shift + 1
    cost = [[0] * (cols + 1) for _ in range(rows + 1)]
    move = [[None] * (cols + 1) for _ in range(rows + 1)]
    for i in range(1, rows + 1):
        cost[i][0], move[i][0] = i * penalty, 'skip_boundary'
        for j in range(1, cols + 1):
            best, how = cost[i][j - 1], 'skip_pause'
            candidate = cost[i - 1][j] + penalty
            if candidate < best:
                best, how = candidate, 'skip_boundary'
            distance = abs(mids[j - 1] - estimates[i - 1])
            if distance <= max_shift and forbid != (i - 1, j - 1):
                candidate = cost[i - 1][j - 1] + distance
                if candidate < best:
                    best, how = candidate, 'take'
            cost[i][j], move[i][j] = best, how
    assignment, i, j = [None] * rows, rows, cols
    while i > 0:
        how = move[i][j]
        if how == 'take':
            assignment[i - 1] = j - 1
            i, j = i - 1, j - 1
        elif how == 'skip_pause':
            j -= 1
        else:
            i -= 1
    return cost[rows][cols], assignment


def _overlaps(pause, others):
    return any(q.start_sample < pause.end_sample and pause.start_sample < q.end_sample for q in others)


def _resolve_order(rows, frames):
    """Demote suggestions that would break strict ordering; estimates are kept as-is."""
    for _ in range(len(rows) + 1):
        previous, conflict = 0, None
        for index, row in enumerate(rows):
            chosen = row['candidate_sample'] if row['status'] == 'silence_suggested' else row['estimated_sample']
            if chosen <= previous or chosen >= frames:
                conflict = index
                break
            previous = chosen
        if conflict is None:
            return
        victim = rows[conflict] if rows[conflict]['status'] == 'silence_suggested' else \
            rows[conflict - 1] if conflict and rows[conflict - 1]['status'] == 'silence_suggested' else None
        if victim is None:
            raise StoryPlanError('Estimated boundaries are not strictly increasing')
        victim['status'], victim['reasons'] = 'estimated', ('ORDER_CONFLICT',)
    raise StoryPlanError('Could not resolve boundary order')


def build_alignment(context, wav_path, params=None, alignment_id='alignment-1'):
    """Deterministic suggestions for every interior claim boundary. Never confirms anything."""
    params = params or DetectorParams()
    if not isinstance(params, DetectorParams):
        raise StoryPlanError('params must be DetectorParams')
    if not isinstance(context, CompositionContext):
        raise StoryPlanError('Alignment requires a CompositionContext')
    identifier(alignment_id, 'alignment_id')
    wav_path = Path(wav_path)
    if wav_path.stat().st_size > MAX_WAV_BYTES:
        raise StoryPlanError('WAV is unexpectedly large')
    if hashlib.sha256(wav_path.read_bytes()).hexdigest() != context.audio_sha256:
        raise StoryPlanError('WAV does not match the bound approved audio hash')
    rate, frames, window, levels = read_levels(wav_path, params.window_ms)
    if rate != SAMPLE_RATE or frames != context.audio_samples:
        raise StoryPlanError('WAV sample rate or length does not match the bound audio')
    min_pause = DetectorParams.samples(params.min_pause_ms, rate)
    pauses, leading, trailing = detect_pauses(levels, window, frames, params.threshold_dbfs, min_pause)
    strict = detect_pauses(levels, window, frames, params.threshold_dbfs - params.sensitivity_db, min_pause)[0]
    lenient = detect_pauses(levels, window, frames, params.threshold_dbfs + params.sensitivity_db, min_pause)[0]
    timings = estimate_timing(context)
    ids, estimates = [t.claim_id for t in timings[:-1]], [t.end_sample for t in timings[:-1]]
    mids = [p.mid for p in pauses]
    max_shift = DetectorParams.samples(params.max_shift_ms, rate)
    ambiguity = DetectorParams.samples(params.ambiguity_margin_ms, rate)
    best, assignment = solve(estimates, mids, max_shift)
    rows = []
    for index, (claim_id, estimate) in enumerate(zip(ids, estimates)):
        row = {'after_claim_id': claim_id, 'estimated_sample': estimate}
        pause_index = assignment[index]
        if pause_index is None:
            near = any(abs(m - estimate) <= max_shift for m in mids)
            rows.append(row | {'status': 'estimated',
                               'reasons': ('PAUSE_CLAIMED_BY_NEIGHBOR' if near else 'NO_PAUSE_IN_WINDOW',)})
            continue
        pause = pauses[pause_index]
        margin = solve(estimates, mids, max_shift, forbid=(index, pause_index))[0] - best
        stable = _overlaps(pause, strict) and _overlaps(pause, lenient)
        reasons = (('AMBIGUOUS_MATCH',) if margin < ambiguity else ()) + (() if stable else ('THRESHOLD_UNSTABLE',))
        rows.append(row | {'status': 'estimated' if reasons else 'silence_suggested',
                           'reasons': reasons or ('PAUSE_MATCHED',), 'matched_pause_index': pause_index,
                           'candidate_sample': pause.mid, 'shift_samples': pause.mid - estimate,
                           'margin_samples': margin, 'threshold_stable': stable})
    _resolve_order(rows, frames)
    narration = context.narration
    result = AlignmentResult(
        alignment_id=alignment_id, version=1, audio_sha256=context.audio_sha256, audio_samples=frames,
        sample_rate=rate, narration_id=narration.narration_id, narration_version=narration.version,
        narration_text_sha256=text_sha256(narration.text), estimate_sha256=estimate_hash(context),
        detector=params, pauses=pauses, leading_silence_samples=leading, trailing_silence_samples=trailing,
        strict_pause_count=len(strict), lenient_pause_count=len(lenient),
        boundaries=tuple(BoundaryAlignment(**row) for row in rows))
    return result.validate(context)


# --------------------------------------------------------------------------- report

def _stats(values):
    if not values:
        return {'count': 0, 'min': None, 'median': None, 'max': None}
    return {'count': len(values), 'min': min(values), 'median': statistics.median(values), 'max': max(values)}


def alignment_report(result):
    """Metadata-only report: claim IDs, samples, times, statuses and diagnostics. No text."""
    rate = result.sample_rate
    seconds = lambda s: None if s is None else round(s / rate, 3)
    millis = lambda s: None if s is None else round(s * 1000 / rate)
    rows, statuses, reasons = [], {}, {}
    for boundary in result.boundaries:
        pause = result.pauses[boundary.matched_pause_index] if boundary.matched_pause_index is not None else None
        statuses[boundary.status] = statuses.get(boundary.status, 0) + 1
        for reason in boundary.reasons:
            reasons[reason] = reasons.get(reason, 0) + 1
        rows.append({'after_claim_id': boundary.after_claim_id, 'status': boundary.status,
                     'reasons': list(boundary.reasons), 'estimated_sample': boundary.estimated_sample,
                     'estimated_seconds': seconds(boundary.estimated_sample),
                     'candidate_sample': boundary.candidate_sample, 'candidate_seconds': seconds(boundary.candidate_sample),
                     'chosen_sample': boundary.chosen_sample, 'chosen_seconds': seconds(boundary.chosen_sample),
                     'shift_ms': millis(boundary.shift_samples), 'match_margin_ms': millis(boundary.margin_samples),
                     'pause_ms': millis(pause.length) if pause else None, 'threshold_stable': boundary.threshold_stable})
    suggested = [abs(r['shift_ms']) for r in rows if r['status'] == 'silence_suggested']
    margins = [r['match_margin_ms'] for r in rows if r['match_margin_ms'] is not None]
    assigned = {b.matched_pause_index for b in result.boundaries if b.matched_pause_index is not None}
    return {'alignment_id': result.alignment_id, 'version': result.version, 'method': result.method,
            'note': NOTE, 'alignment_review_status': result.alignment_review_status,
            'audio_fidelity_status': result.audio_fidelity_status, 'detector': asdict(result.detector),
            'audio': {'samples': result.audio_samples, 'sample_rate': rate,
                      'duration_seconds': round(result.audio_samples / rate, 3)},
            'boundary_count': len(rows), 'status_counts': dict(sorted(statuses.items())),
            'reason_counts': dict(sorted(reasons.items())),
            'abs_shift_ms_suggested': _stats(suggested),
            'match_margin_ms_matched': _stats(margins) | {'diagnostic_only': True},
            'pauses': {'primary': len(result.pauses), 'strict_threshold': result.strict_pause_count,
                       'lenient_threshold': result.lenient_pause_count, 'assigned': len(assigned),
                       'unassigned': len(result.pauses) - len(assigned),
                       'duration_ms': _stats([millis(p.length) for p in result.pauses])},
            'leading_silence_ms': millis(result.leading_silence_samples),
            'trailing_silence_ms': millis(result.trailing_silence_samples),
            'boundaries': rows}


# --------------------------------------------------------------------------- review operations

MIN_CLAIM_SAMPLES = SAMPLES_PER_FRAME


def seconds_to_sample(seconds, sample_rate=SAMPLE_RATE):
    """Convert seconds to an exact sample: round(seconds * sample_rate), half to even (Python round).

    Deterministic. The input must be a finite, non-negative real number (not a bool).
    """
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
        raise StoryPlanError('seconds: expected a finite, non-negative number')
    return round(seconds * sample_rate)


def _check_review_order(boundaries, audio_samples):
    """Chosen boundaries must be strictly inside (0, audio_samples), and every claim >= one video frame."""
    chosen = [0] + [b.chosen_sample for b in boundaries] + [audio_samples]
    for boundary in boundaries:
        if not 0 < boundary.chosen_sample < audio_samples:
            raise StoryPlanError(f'{boundary.after_claim_id}: sample must be inside the audio')
    for index, (start, end) in enumerate(zip(chosen, chosen[1:])):
        if end <= start:
            raise StoryPlanError('Chosen boundaries must be strictly increasing inside the audio')
        if end - start < MIN_CLAIM_SAMPLES:
            name = boundaries[index].after_claim_id if index < len(boundaries) else 'final claim'
            raise StoryPlanError(f'Claim ending at {name} would be shorter than one video frame '
                                 f'({MIN_CLAIM_SAMPLES} samples)')


def confirm_boundaries(result, context, requests):
    """Return ONE new AlignmentResult (version + 1) confirming the explicitly listed boundaries.

    requests: a nonempty sequence of boundary IDs, or (id, sample_or_None) pairs. None accepts the
    boundary's current chosen sample. There is no 'all' shortcut: empty, unknown and duplicate IDs
    are errors. Re-confirming a confirmed boundary replaces its record with a fresh one. The input
    result is never mutated; fidelity status is carried unchanged. Nothing is written to disk.
    The confirmation fingerprint is a consistency/staleness check, not authentication.
    """
    if not isinstance(result, AlignmentResult):
        raise StoryPlanError('confirm requires an AlignmentResult')
    if isinstance(requests, (str, bytes)) or not hasattr(requests, '__iter__'):
        raise StoryPlanError('requests: expected a list of boundary IDs or (id, sample) pairs')
    pairs = []
    for item in requests:
        pairs.append((item, None) if isinstance(item, str) else tuple(item) if isinstance(item, (tuple, list)) else (None, None))
    if not pairs:
        raise StoryPlanError('At least one boundary must be listed explicitly')
    ids = [pair[0] for pair in pairs]
    if any(len(pair) != 2 or not isinstance(pair[0], str) for pair in pairs):
        raise StoryPlanError('Each request must be an ID or an (id, sample_or_None) pair')
    if len(set(ids)) != len(ids):
        raise StoryPlanError('Duplicate boundary IDs in request')
    known = {b.after_claim_id for b in result.boundaries}
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise StoryPlanError(f'Unknown boundary ID: {unknown[0]}')
    samples = {}
    for boundary_id, sample in pairs:
        if sample is not None:
            _int(sample, f'{boundary_id}: sample', 1)
        samples[boundary_id] = sample
    result.validate(context)  # refuses stale or inconsistent input before anything is built
    base = base_alignment_hash(result)
    rows = []
    for boundary in result.boundaries:
        if boundary.after_claim_id in samples:
            sample = samples[boundary.after_claim_id]
            sample = boundary.chosen_sample if sample is None else sample
            record = BoundaryConfirmation.create(context, base, boundary.after_claim_id, sample)
            boundary = replace(boundary, status='user_confirmed', confirmation=record)
        rows.append(boundary)
    _check_review_order(rows, result.audio_samples)
    done = all(b.status == 'user_confirmed' for b in rows)
    updated = replace(result, version=result.version + 1, boundaries=tuple(rows),
                      alignment_review_status='user_confirmed' if done else 'unreviewed')
    return updated.validate(context)


def confirm_boundary(result, context, after_claim_id, *, sample=None, seconds=None):
    """Confirm one boundary at an exact sample, or at seconds converted by seconds_to_sample.

    Give at most one of sample/seconds; neither accepts the current chosen sample.
    """
    if sample is not None and seconds is not None:
        raise StoryPlanError('Give either sample or seconds, not both')
    if seconds is not None:
        if not isinstance(result, AlignmentResult):
            raise StoryPlanError('confirm requires an AlignmentResult')
        sample = seconds_to_sample(seconds, result.sample_rate)
    return confirm_boundaries(result, context, [(after_claim_id, sample)])


def set_audio_fidelity(result, context, status):
    """Return a NEW AlignmentResult (version + 1) with an explicit fidelity status.

    'user_verified' and 'mismatch_found' attach a FidelityRecord bound to the current audio and
    narration text hashes; 'unverified' carries no record. Setting the same status again is allowed
    and still an explicit action. 'externally_verified' is not supported. Stale input is refused by
    validate(context). Timing is untouched. The record is a consistency/staleness check, not
    authentication. Nothing is written to disk.
    """
    if not isinstance(result, AlignmentResult):
        raise StoryPlanError('fidelity requires an AlignmentResult')
    choice(status, FIDELITY_STATUSES, 'fidelity status')
    result.validate(context)
    record = None if status == 'unverified' else FidelityRecord.create(context, status)
    updated = replace(result, version=result.version + 1, audio_fidelity_status=status, fidelity_record=record)
    return updated.validate(context)


# --------------------------------------------------------------------------- frame mapping and timing validation

def claim_sample_spans(result, context):
    """Exact (claim_id, start_sample, end_sample) per claim, from chosen boundary samples.

    Starts at 0 and ends at audio_samples. Samples are taken as chosen (confirmed, suggested or
    estimated) and are never altered. The result is validated against the current sources first.
    """
    if not isinstance(result, AlignmentResult):
        raise StoryPlanError('Spans require an AlignmentResult')
    result.validate(context)
    ids = [t.claim_id for t in estimate_timing(context)]
    edges = [0] + [b.chosen_sample for b in result.boundaries] + [result.audio_samples]
    if len(ids) != len(edges) - 1:
        raise StoryPlanError('Claim count does not match the boundaries')
    return tuple((claim_id, start, end) for claim_id, start, end in zip(ids, edges, edges[1:]))


def validate_timing(spans, audio_samples):
    """Check sample spans and their frame mapping. Raises StoryPlanError; never adjusts samples.

    Checks: spans exist and cover 0..audio_samples contiguously with no overlap or gap; boundaries
    are strictly increasing inside (0, audio_samples); each claim has at least MIN_CLAIM_SAMPLES;
    no claim maps to zero video frames; frames are contiguous from 0 to total_frames_for(audio_samples).
    Messages name claim IDs only, never narration text.
    """
    _int(audio_samples, 'audio_samples', 1)
    spans = tuple(spans)
    if not spans:
        raise StoryPlanError('Timing requires at least one claim span')
    previous_end = 0
    for index, (claim_id, start, end) in enumerate(spans):
        if type(start) is not int or type(end) is not int:
            raise StoryPlanError(f'{claim_id}: span samples must be integers')
        if start != previous_end:
            raise StoryPlanError(f'{claim_id}: spans must be contiguous from 0 (gap or overlap at sample {start})')
        if end <= start:
            raise StoryPlanError('Chosen boundaries must be strictly increasing inside the audio')
        if index < len(spans) - 1 and not 0 < end < audio_samples:
            raise StoryPlanError(f'{claim_id}: boundary must be inside the audio')
        if end - start < MIN_CLAIM_SAMPLES:
            raise StoryPlanError(f'Claim {claim_id} would be shorter than one video frame '
                                 f'({MIN_CLAIM_SAMPLES} samples)')
        previous_end = end
    if previous_end != audio_samples:
        raise StoryPlanError('Spans must end exactly at the end of the audio')
    frames = frame_spans(spans, audio_samples, _validated=True)
    previous_frame = 0
    for claim_id, start_frame, end_frame in frames:
        if start_frame != previous_frame:
            raise StoryPlanError(f'{claim_id}: frames must be contiguous from 0')
        if end_frame <= start_frame:
            raise StoryPlanError(f'{claim_id}: claim maps to zero video frames; confirmed samples are not '
                                 'adjusted, so move the neighbouring boundary instead')
        previous_frame = end_frame
    if previous_frame != total_frames_for(audio_samples):
        raise StoryPlanError('Frames must cover 0 to the total frame count')
    return spans


def frame_spans(spans, audio_samples, _validated=False):
    """Map sample spans to (claim_id, start_frame, end_frame), as a separate step that leaves samples alone.

    Interior edges use sample_to_frame (round); the final edge is total_frames_for (ceil), matching
    the CompositionPlan. Validates first, so a zero-frame claim raises instead of being returned.
    """
    spans = tuple(spans)
    if not _validated:
        validate_timing(spans, audio_samples)
    last = len(spans) - 1
    edges = [0] + [total_frames_for(audio_samples) if i == last else sample_to_frame(end)
                   for i, (_, _, end) in enumerate(spans)]
    return tuple((span[0], edges[i], edges[i + 1]) for i, span in enumerate(spans))


# --------------------------------------------------------------------------- retiming a plan from a reviewed alignment

def retime_plan(plan, context, alignment, *, plan_context=None):
    """Retime a CompositionPlan from a fully reviewed AlignmentResult.

    Returns (new_plan, new_context). new_context binds timing_method='reviewed_alignment_v1' and
    alignment_sha256=reviewed_alignment_hash(alignment); claim timings are the exact confirmed
    samples with status 'user_confirmed'. Steps: alignment.validate(context) (stale confirmations
    or fidelity raise), every boundary must be user_confirmed, claim_sample_spans, validate_timing
    (zero-frame claims raise; samples are never adjusted), then CompositionPlan.retime, which bumps
    the version, clears plan approval and keeps shot approvals whose assignment binding is unchanged.

    `context` is the original source context of the plan. When the plan is already bound to a
    different (e.g. previously reviewed) context, pass that as `plan_context`; it differs from
    `context` only in timing_method and alignment_sha256. The ORIGINAL plan is validated first
    (plan.validate(plan_context or context)), so stale or tampered plans never migrate.

    Fidelity is NOT copied into the plan: the AlignmentResult stays its only source, and the plan
    binds it through the hash. Inputs are immutable and nothing is written. Errors name claim or
    boundary IDs and counts only.
    """
    if not isinstance(plan, CompositionPlan) or not isinstance(alignment, AlignmentResult):
        raise StoryPlanError('Retime requires a CompositionPlan and an AlignmentResult')
    source_context = context if plan_context is None else plan_context
    plan.validate(source_context)
    alignment.validate(context)
    unconfirmed = [b.after_claim_id for b in alignment.boundaries if b.status != 'user_confirmed']
    if alignment.alignment_review_status != 'user_confirmed' or unconfirmed:
        raise StoryPlanError(f'Retime requires every boundary to be user_confirmed; {len(unconfirmed)} of '
                             f'{len(alignment.boundaries)} are not: {", ".join(unconfirmed)}')
    spans = validate_timing(claim_sample_spans(alignment, context), alignment.audio_samples)
    segment_of = {t.claim_id: t.segment_id for t in estimate_timing(context)}
    timings = tuple(ClaimTiming(claim_id, segment_of[claim_id], start, end, 'user_confirmed')
                    for claim_id, start, end in spans)
    new_context = replace(context, timing_method='reviewed_alignment_v1',
                          alignment_sha256=reviewed_alignment_hash(alignment))
    return plan.retime(source_context, new_context, timings), new_context


# --------------------------------------------------------------------------- approval gate over a reviewed alignment
# Design: a consistency gate over local files, not authentication. It checks that every boundary is
# confirmed, fidelity is user_verified, and the plan is bound to this exact reviewed alignment. It
# cannot show who confirmed anything. Review problems are reported as metadata-only blocker codes.

def review_readiness(result, context):
    """Metadata-only: {alignment_sha256, alignment_review_status, audio_fidelity_status, blockers}.

    `context` is the plan's bound (reviewed) context. Blocker codes: TIMING_NOT_REVIEWED (context is
    not reviewed_alignment_v1), ALIGNMENT_STALE (validate fails, or the reviewed hash differs from
    context.alignment_sha256), BOUNDARIES_UNCONFIRMED, FIDELITY_UNVERIFIED, FIDELITY_MISMATCH.
    Review-state problems never raise; no narration text or paths are included.
    """
    if not isinstance(result, AlignmentResult):
        raise StoryPlanError('Readiness requires an AlignmentResult')
    reviewed_hash = reviewed_alignment_hash(result)
    blockers = []
    try:
        result.validate(context)
        stale = False
    except StoryPlanError:
        stale = True
    if getattr(context, 'timing_method', None) != 'reviewed_alignment_v1':
        blockers.append('TIMING_NOT_REVIEWED')
    if stale or reviewed_hash != getattr(context, 'alignment_sha256', None):
        blockers.append('ALIGNMENT_STALE')
    if result.boundaries and (result.alignment_review_status != 'user_confirmed' or
            any(b.status != 'user_confirmed' for b in result.boundaries)):
        blockers.append('BOUNDARIES_UNCONFIRMED')
    if result.audio_fidelity_status == 'unverified':
        blockers.append('FIDELITY_UNVERIFIED')
    elif result.audio_fidelity_status == 'mismatch_found':
        blockers.append('FIDELITY_MISMATCH')
    return {'alignment_sha256': reviewed_hash, 'alignment_review_status': result.alignment_review_status,
            'audio_fidelity_status': result.audio_fidelity_status, 'blockers': blockers}


def review_evidence(result, context):
    """Return ReviewedAlignmentEvidence, or raise StoryPlanError naming every blocker.

    Spans come from validate_timing(claim_sample_spans(...)), so zero-frame claims also raise.
    The evidence is a consistency token, not authentication.
    """
    readiness = review_readiness(result, context)
    if readiness['blockers']:
        raise StoryPlanError('Alignment is not approvable: ' + ', '.join(readiness['blockers']))
    spans = validate_timing(claim_sample_spans(result, context), result.audio_samples)
    return ReviewedAlignmentEvidence(readiness['alignment_sha256'], tuple(spans), alignment_silences(result))


def alignment_silences(result):
    """Silent sample ranges recorded by an alignment: leading silence, interior pauses, trailing silence.
    Ordered and merged where they touch. Detector output, not speech-text alignment."""
    if not isinstance(result, AlignmentResult):
        raise StoryPlanError('Silences require an AlignmentResult')
    ranges = [(p.start_sample, p.end_sample) for p in result.pauses]
    if result.leading_silence_samples:
        ranges.append((0, result.leading_silence_samples))
    if result.trailing_silence_samples:
        ranges.append((result.audio_samples - result.trailing_silence_samples, result.audio_samples))
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def apply_pause_aware_cues(plan, context, alignment):
    """Switch a reviewed plan to pause_aware_v1 cue timing (3C-4B-2), taking the silences from the
    reviewed alignment it is bound to. `context` is the plan's bound reviewed context.

    Requires the plan to be bound to exactly this alignment (ALIGNMENT_STALE otherwise) and every
    boundary to be user_confirmed. Fidelity may still be unverified here because nothing is approved:
    approval and export still need user_verified fidelity and re-check these silences. Returns a NEW
    plan version with plan approval cleared. Derived cue frames are estimates, never confirmations."""
    if not isinstance(plan, CompositionPlan) or not isinstance(alignment, AlignmentResult):
        raise StoryPlanError('Cue timing requires a CompositionPlan and an AlignmentResult')
    blockers = [b for b in review_readiness(alignment, context)['blockers'] if b != 'FIDELITY_UNVERIFIED']
    if blockers:
        raise StoryPlanError('Pause-aware cue timing needs the plan\'s reviewed alignment: ' + ', '.join(blockers))
    return plan.apply_pause_aware_cue_timing(context, alignment_silences(alignment))


def approve_plan(plan, context, alignment, scope):
    """Approve a plan only if its reviewed alignment passes the gate. `context` is the plan's bound context."""
    return plan.approve(context, scope=scope, alignment_review=review_evidence(alignment, context))


def check_plan_export(plan, context, alignment, scope='final'):
    """Export eligibility with the same reviewed-alignment gate as approve_plan."""
    return plan.check_export_eligibility(context, scope=scope,
                                         alignment_review=review_evidence(alignment, context))
