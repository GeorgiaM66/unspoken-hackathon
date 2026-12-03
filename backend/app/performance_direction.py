"""Versioned, code-reviewed TTS performance directions and baseline comparison.

Deliberately separate from NarrationPlan/VoiceConfiguration: a direction is a
generation-time parameter, so selecting one never changes a narration approval
fingerprint, the approved words or the approved voice. In exchange, every use
is pinned: a non-default direction is accepted only with the exact SHA-256 of
its instruction text, supplied by the caller, and is recorded in metadata.

Directions are static developer-authored strings. There is no free-text
instruction parameter and nothing here is read from plans, evidence or model
output. No network, provider, credentials or consent handling lives here;
paid-call gates remain in backend.app.tts.

The instruction wording is not checked by the emotional-wording heuristic: the
conversational direction deliberately names warmth/uncertainty/relief, but only
as something to convey where the text already supports it. That heuristic is
for generated claims, not for delivery instructions.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import re
from types import MappingProxyType

from backend.app.storyplan import StoryPlanError, identifier

# Every registered direction must keep a verbatim-reading constraint: one of a closed set of exact,
# reviewed phrasings (plain substring match, no patterns). Adding a phrasing is a code-reviewed change.
FIDELITY_CLAUSE = 'Do not add or omit words'
FIDELITY_CLAUSES = (FIDELITY_CLAUSE, 'Do not add, omit, repeat, or reorder words',
                    'Do not add words or change the approved script.')

_MAX_METADATA_BYTES = 1024 * 1024
_SHA256 = re.compile(r'[0-9a-f]{64}')


def sha256_text(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class PerformanceDirection:
    direction_id: str
    version: int
    instructions: str

    def __post_init__(self):
        identifier(self.direction_id, 'direction_id')
        if type(self.version) is not int or self.version < 1:
            raise StoryPlanError('direction version must be a positive integer')
        if not isinstance(self.instructions, str) or not self.instructions.strip() or '\x00' in self.instructions:
            raise StoryPlanError('direction instructions must be nonempty text')
        if not any(clause in self.instructions for clause in FIDELITY_CLAUSES):
            raise StoryPlanError('every direction must keep the verbatim-reading constraint')

    @property
    def instructions_sha256(self):
        return sha256_text(self.instructions)

    def record(self):
        """Exact metadata to store with a generation. Static text, not user data."""
        return {'id': self.direction_id, 'version': self.version, 'source': 'performance_direction_registry',
                'instructions': self.instructions, 'instructions_sha256': self.instructions_sha256}


# Paragraphs are joined with a single blank line ("\n\n"); no trailing newline.
CONVERSATIONAL_V2 = PerformanceDirection('conversational_v2', 2, '\n\n'.join((
    'Read the input exactly, word for word. Do not add or omit words, filler sounds, laughter, or ad-libs.',
    "Speak as if you're casually sharing a personal memory with a close friend, rather than narrating a "
    'scripted story. Use a relaxed, natural conversational rhythm, with subtle variations in pacing, pitch, '
    'and emphasis that follow the meaning of the words.',
    'Allow moments of warmth, uncertainty, or relief to come through only where supported by the text. '
    'Avoid theatrical delivery, exaggerated emotion, artificial enthusiasm, and a polished announcer voice.',
    'Keep the delivery intimate, sincere, understated, and believable.')))

# v3 (3C-3A): positive, concrete prosody guidance after human listening found v2 too even. Generic by
# design: it names kinds of content (light anecdotes, travel problems, a closing), never story details,
# so the same reviewed text can be used for any approved narration.
CONVERSATIONAL_V3 = PerformanceDirection('conversational_v3', 3, '\n\n'.join((
    'Read the input exactly, word for word. Do not add or omit words, filler sounds, laughter, sighs, crying, '
    'or sound effects, and do not repeat or reorder anything.',
    'Tell it the way you would tell a friend about something that happened to you: remembering out loud in your '
    'own voice, not reading a script and not performing.',
    'Let the pace follow the thought. Move a little more easily through simple details, and slow slightly for '
    'the words that matter most. Do not give every sentence the same speed, the same pause, or the same melody.',
    'In each sentence, lean gently on the one or two words that carry its meaning, such as a surprise, a contrast, '
    'or a result, and keep the rest relaxed. Do not stress every word equally.',
    'Take short, natural pauses at commas and between sentences. Where the story changes direction, leave a '
    'slightly longer pause that is noticeable but still understated.',
    'Let most statements end with a natural, gentle fall rather than an upward lift or a dramatic drop, and let '
    'the pitch move the way it does in real conversation.',
    'For light, happy anecdotes and small surprises, keep the delivery easy and a little brighter. Where the text '
    'describes travel problems or confusion, become calmer and more measured, as if simply explaining what '
    'happened, without complaint or drama. For the closing lines, settle into a quiet, sincere ending.',
    'Keep everything understated and believable: no theatrical acting, no announcer or advertisement voice, and '
    'no exaggerated emotion. Express only the feelings the words themselves state.')))

# v3b (3C-3B-1): a shorter, more direct candidate alongside v3 for the first paid comparison. Same generic
# rule: kinds of moment (lighter moments, travel difficulties, the ending), never story details. Version 4
# keeps (id, version) unique in recorded metadata; v3b is a sibling of v3, not a replacement.
CONVERSATIONAL_V3B = PerformanceDirection('conversational_v3b', 4, '\n\n'.join((
    'Read the text exactly as written. Do not add, omit, repeat, or reorder words. Do not add filler sounds, '
    'laughter, sighs, or sound effects.',
    "Speak like you're telling a close friend about something that really happened to you. Sound spontaneous "
    "and engaged, not like you're reading a prepared script.",
    'Let your pacing and intonation change naturally with the meaning. Move easily through simple details, '
    'emphasize a few important words, and give surprising or difficult moments room to land.',
    'Use short conversational pauses between thoughts and a slightly longer pause when the story changes '
    'direction. Avoid identical pauses or the same melodic pattern at every sentence ending.',
    'For lighter moments, sound a little more animated and curious. For travel difficulties, become more '
    'focused and measured. Let the ending feel like a natural conclusion, not a dramatic finale.',
    "Keep the delivery believable and emotionally responsive to the actual words. Don't exaggerate, perform, "
    "or introduce feelings that aren't expressed in the text.")))

# The default (no override) is NOT a registry entry: it remains the existing
# DELIVERY mapping in backend.app.tts, selected by plan.voice.delivery.
SHOWCASE_SPONTANEOUS = PerformanceDirection('showcase_conversational_v3', 3, '\n\n'.join((
    'Speak as if you have just opened your phone to share a few travel clips with a close friend.',
    'Sound spontaneous, warm, lightly playful, and genuinely engaged.',
    "Deliver Oh, hey! with a natural, slightly lifted intonation and a subtle smile, as if casually getting someone's attention.",
    'Continue with relaxed, connected conversational speech.',
    'Let through my eyes soften naturally toward the ending.',
    'Use varied pitch, natural pauses, and expressive but restrained emphasis.',
    'Avoid documentary narration, commercial voiceover delivery, theatrical sentimentality, exaggerated enthusiasm, overly precise articulation, and uniform emphasis.',
    'Do not rush.',
    'Do not add words or change the approved script.',
)))

CREATOR_SPONTANEOUS = PerformanceDirection("creator_spontaneous_v3", 3, "\n\n".join((
    "Tell this personal story to a close friend. Sound spontaneous, warm and genuinely engaged.",
    "Use relaxed articulation, connected speech, natural pauses and varied but restrained emphasis.",
    "Give contrasts a little room to land. Keep the ending easy and conversational.",
    "Avoid announcer delivery, documentary narration, exaggerated emotion and theatrical sentimentality.",
    "Do not rush. Do not add words or change the approved script.",
)))

REGISTRY = MappingProxyType({d.direction_id: d for d in (CONVERSATIONAL_V2, CONVERSATIONAL_V3,
                                                                CONVERSATIONAL_V3B, SHOWCASE_SPONTANEOUS, CREATOR_SPONTANEOUS)})


def resolve(direction_id, expected_instructions_sha256):
    """Return a pinned direction, or None for the unchanged default behavior.

    Fails closed before any provider construction or network access.
    """
    if direction_id is None:
        if expected_instructions_sha256 is not None:
            raise StoryPlanError('An instruction SHA-256 requires an explicit performance direction')
        return None
    direction = REGISTRY.get(direction_id) if isinstance(direction_id, str) else None
    if direction is None:
        raise StoryPlanError('Unknown performance direction')
    expected = expected_instructions_sha256
    if not isinstance(expected, str) or not _SHA256.fullmatch(expected.lower()):
        raise StoryPlanError('A non-default direction requires the exact instruction SHA-256 (64 hex characters)')
    if not hmac.compare_digest(expected.lower(), direction.instructions_sha256):
        raise StoryPlanError('Instruction SHA-256 does not match the registered direction')
    return direction


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:  # read-only
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def compare_to_baseline(baseline_dir, *, text_sha256, model, voice_id):
    """Validate a prior real generation as a comparison baseline. Read-only.

    Requires the same approved script hash, model and voice, and that the
    baseline audio still matches the hash recorded when it was generated.
    Returns only hashes, identifiers and numbers: no narration, paths or keys.
    """
    def fail(reason):
        raise StoryPlanError(f'Baseline comparison refused: {reason}')

    directory = Path(baseline_dir)
    metadata_path, audio_path = directory / 'generation.json', directory / 'narration.wav'
    if not metadata_path.is_file() or not audio_path.is_file():
        fail('generation.json and narration.wav are required')
    if metadata_path.stat().st_size > _MAX_METADATA_BYTES:
        fail('generation.json is unexpectedly large')
    raw = metadata_path.read_bytes()
    try:
        recorded = json.loads(raw.decode('utf-8-sig'))
    except (ValueError, UnicodeError):
        fail('generation.json is not valid JSON')
    if not isinstance(recorded, dict) or recorded.get('dry_run') is not False:
        fail('baseline must be a completed (non-dry-run) generation')
    voice = recorded.get('voice')
    checks = {
        'script_hash_match': recorded.get('text_sha256') == text_sha256,
        'model_match': recorded.get('model') == model,
        'voice_match': isinstance(voice, dict) and voice.get('voice_id') == voice_id,
    }
    for name, passed in checks.items():
        if not passed:
            fail(f'{name.replace("_match", "").replace("_", " ")} does not match the approved plan')
    audio_hash = _file_sha256(audio_path)
    if audio_hash != recorded.get('audio_sha256'):
        fail('baseline audio does not match the hash recorded at generation')
    direction = recorded.get('performance_direction')
    audio = recorded.get('audio')
    return {'baseline_run': directory.name,
            'baseline_generation_json_sha256': hashlib.sha256(raw).hexdigest(),
            'baseline_audio_sha256': audio_hash,
            'baseline_text_sha256': recorded['text_sha256'],
            'baseline_model': recorded['model'],
            'baseline_voice_id': voice['voice_id'],
            'baseline_voice_delivery': voice.get('delivery'),
            'baseline_duration_seconds': audio.get('duration_seconds') if isinstance(audio, dict) else None,
            'baseline_performance_direction_recorded': isinstance(direction, dict),
            **checks}