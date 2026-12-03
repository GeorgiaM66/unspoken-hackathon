"""Consent-gated, one-request OpenAI Speech prototype. No automatic approvals.

Official Speech reference/guide checked 2026-11-06. These legacy models are
scheduled for shutdown 2027-01-06; recheck docs before a live call. No default
model/voice or unverified pricing. MP3 transport defaults to strict local decode
into finalized PCM WAV. Explicit legacy provider-WAV transport is retained.
"""
from dataclasses import asdict, dataclass, field
import hashlib
import http.client
import json
import os
import ssl
import struct
import urllib.error
import urllib.request

from backend.app.storyplan import StoryPlanError
from backend.app.vision_provider import ConsentRequiredError, _RejectRedirects
from backend.app import mp3_audio, performance_direction


ENDPOINT = 'https://api.openai.com/v1/audio/speech'
MODELS = ('gpt-4o-mini-tts', 'gpt-4o-mini-tts-2025-12-15')
VOICES = ('alloy', 'ash', 'ballad', 'coral', 'echo', 'fable', 'nova', 'onyx',
          'sage', 'shimmer', 'verse', 'marin', 'cedar')
DELIVERY = {'natural': 'Read the input exactly, in natural English. Do not add or omit words.',
            'gentle': 'Read the input exactly, in a gentle English voice. Do not add or omit words.',
            'reflective': 'Read the input exactly, in a reflective English voice. Do not add or omit words.'}
MAX_AUDIO_BYTES = 48 * 1024 * 1024
RESPONSE_FORMATS = ('mp3', 'wav')


@dataclass(frozen=True)
class SpeechResponse:
    body: bytes = field(repr=False)
    status_code: int | None = None
    content_type: str | None = None
    source_info: dict = field(default_factory=dict)


class TTSAPIError(StoryPlanError):
    def __init__(self, category, status_code=None, *, reason=None, expected=None, actual=None, stage='provider'):
        self.category, self.status_code = category, status_code
        # Callers supply only local reason constants and numeric diagnostics;
        # never pass remote messages, headers, audio bytes or narration here.
        self.reason, self.expected, self.actual = reason, expected, actual
        self.stage = stage
        detail = f', reason={reason}' if reason is not None else ''
        if expected is not None or actual is not None:
            detail += f', expected={expected}, actual={actual}'
        super().__init__(f'TTS failed: stage={stage}, category={category}, HTTP={status_code}{detail}')


def preflight(plan, manifest, model, expected_text_sha256, *, response_format='mp3',
              direction_id=None, expected_instructions_sha256=None):
    # Reuse the existing exact content/version/evidence/voice approval gate.
    plan.validate(manifest, for_export=True, scope='final')
    digest = hashlib.sha256(plan.text.encode('utf-8')).hexdigest()
    if digest != expected_text_sha256:
        raise StoryPlanError('Approved narration text does not match the requested SHA-256')
    if model not in MODELS:
        raise StoryPlanError('Choose an explicitly configured supported Speech model')
    if response_format not in RESPONSE_FORMATS:
        raise StoryPlanError('Provider response format must be mp3 or wav')
    if len(plan.text) > 4096:
        raise StoryPlanError('Narration exceeds the single-request 4096-character limit')
    # A non-default direction needs the exact instruction hash BEFORE any provider
    # construction or network access; the default path is the unchanged DELIVERY map.
    direction = performance_direction.resolve(direction_id, expected_instructions_sha256)
    blockers = []
    if plan.voice.voice_id not in VOICES:
        blockers.append('Select a supported concrete voice and explicitly reapprove its binding; no voice override is allowed')
    return {'text_sha256': digest, 'narration_version': plan.version,
            'approved_fingerprint': plan.approved_fingerprint,
            'model': model, 'voice': asdict(plan.voice), 'characters': len(plan.text),
            'words': len(plan.text.split()), 'format': 'wav', 'provider_response_format': response_format,
            'conversion': 'mp3_to_pcm_s16le_48000_stereo' if response_format == 'mp3' else 'none',
            'blockers': blockers,
            'performance_direction': _direction_record(plan, direction),
            'disclosure': 'AI-generated voice, not a human recording',
            'estimated_cost_usd': None,
            'cost_note': 'Published model token rates do not establish this request cost; actual audio-token usage and billed amount are unavailable before generation.'}


def _direction_record(plan, direction):
    if direction is not None:
        return direction.record()
    text = DELIVERY[plan.voice.delivery]
    return {'id': None, 'version': None, 'source': 'DELIVERY[plan.voice.delivery]',
            'delivery': plan.voice.delivery, 'instructions': text,
            'instructions_sha256': performance_direction.sha256_text(text)}


def _open_request(request, timeout):
    if request.full_url != ENDPOINT:
        raise StoryPlanError('Only the official OpenAI HTTPS speech endpoint is trusted')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RejectRedirects(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    return opener.open(request, timeout=timeout)


CREATOR_SPEECH_VOICES = ("marin", "cedar", "coral")


def speech_payload(plan, manifest, *, model, expected_text_sha256, response_format='mp3',
                   direction_id=None, expected_instructions_sha256=None, voice=None):
    """Pure, offline request construction. No credentials, consent or I/O.

    Inspecting a payload never grants permission to transmit it. Do not log input.
    """
    check = preflight(plan, manifest, model, expected_text_sha256, response_format=response_format,
                      direction_id=direction_id, expected_instructions_sha256=expected_instructions_sha256)
    if check['blockers']:
        raise StoryPlanError(check['blockers'][0])
    if voice is not None and voice not in CREATOR_SPEECH_VOICES:
        raise StoryPlanError("Choose a supported Creator voice.")
    return {'model': model, 'input': plan.text, 'voice': voice or plan.voice.voice_id,
            'instructions': check['performance_direction']['instructions'],
            'response_format': response_format, 'speed': 1.0}


class OpenAISpeechProvider:
    def __init__(self, api_key, *, model, timeout=120, api_url=ENDPOINT, response_format='mp3'):
        if not isinstance(api_key, str) or not api_key or any(not 33 <= ord(c) <= 126 for c in api_key):
            raise StoryPlanError('A printable TTS API key is required')
        if model not in MODELS or type(timeout) is not int or not 1 <= timeout <= 120:
            raise StoryPlanError('Invalid explicit TTS model or timeout')
        if api_url != ENDPOINT:
            raise StoryPlanError('Only the official OpenAI HTTPS speech endpoint is trusted')
        if response_format not in RESPONSE_FORMATS:
            raise StoryPlanError('Provider response format must be mp3 or wav')
        self._key, self.model, self._timeout = api_key, model, timeout
        self.response_format = response_format

    @classmethod
    def from_env(cls, *, model, response_format='mp3'):
        try:
            timeout = int(os.environ.get('UNSPOKEN_TTS_TIMEOUT', '120'))
        except ValueError:
            raise StoryPlanError('UNSPOKEN_TTS_TIMEOUT must be an integer') from None
        return cls(os.environ.get('UNSPOKEN_TTS_API_KEY', ''), model=model, timeout=timeout,
                   api_url=os.environ.get('UNSPOKEN_TTS_API_URL', ENDPOINT), response_format=response_format)

    def synthesize(self, plan, manifest, *, expected_text_sha256,
                   external_consent=False, billing_authorized=False,
                   direction_id=None, expected_instructions_sha256=None, voice=None):
        if external_consent is not True or billing_authorized is not True:
            raise ConsentRequiredError('Separate external-processing consent AND billable-usage authorization are required')
        payload = speech_payload(plan, manifest, model=self.model,
                                 expected_text_sha256=expected_text_sha256, response_format=self.response_format,
                                 direction_id=direction_id,
                                 expected_instructions_sha256=expected_instructions_sha256, voice=voice)
        request = urllib.request.Request(ENDPOINT, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            method='POST', headers={'Authorization': f'Bearer {self._key}',
                                    'Content-Type': 'application/json', 'User-Agent': 'Unspoken/0.1'})
        status = None
        try:
            with _open_request(request, self._timeout) as response:
                code = getattr(response, 'status', None)
                if type(code) is int and 100 <= code <= 599:
                    status = code
                headers = getattr(response, 'headers', {})
                declared = headers.get('Content-Length')
                content_type = headers.get('Content-Type')
                raw = response.read(MAX_AUDIO_BYTES+1)
                if len(raw) > MAX_AUDIO_BYTES:
                    raise TTSAPIError('invalid_response_size', status, reason='body_exceeds_local_limit')
                if declared is not None:
                    try:
                        length = int(declared)
                        if length < 0:
                            raise ValueError
                    except (ValueError, TypeError):
                        raise TTSAPIError('invalid_response_metadata', status, reason='invalid_content_length') from None
                    if len(raw) != length:
                        category = 'truncated_response' if len(raw) < length else 'invalid_response_metadata'
                        raise TTSAPIError(category, status, reason='content_length_mismatch', expected=length, actual=len(raw))
                # Validate while HTTP status is still available. The orchestrator
                # rechecks bytes before atomic publication; neither logs raw data.
                if self.response_format == 'wav':
                    source_info = wav_info(raw, status_code=status, content_type=content_type)
                else:
                    _check_body(raw, status, content_type, ('audio/mpeg', 'audio/mp3', 'application/octet-stream'))
                    try:
                        source_info = mp3_audio.inspect_mp3(raw, max_bytes=MAX_AUDIO_BYTES)
                    except mp3_audio.AudioDecodeError as error:
                        raise _decode_error(error, status, 'mp3_validation') from None
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()  # Never read or log response bodies/reasons.
            category = {400: 'invalid_request', 401: 'authentication', 403: 'permission',
                        404: 'not_found', 408: 'timeout', 429: 'rate_limit'}.get(status, 'http_error')
            if 300 <= status < 400:
                category = 'redirect_blocked'
            elif status >= 500:
                category = 'server_error'
            raise TTSAPIError(category, status) from None
        except urllib.error.URLError as error:
            raise TTSAPIError('timeout' if isinstance(error.reason, TimeoutError) else 'network', status) from None
        except http.client.IncompleteRead:
            raise TTSAPIError('truncated_response', status, reason='incomplete_http_body') from None
        except TimeoutError:
            raise TTSAPIError('timeout', status) from None
        except ssl.SSLError:
            raise TTSAPIError('tls', status) from None
        except (OSError, http.client.HTTPException):
            raise TTSAPIError('network', status) from None
        media_type = content_type.split(';', 1)[0].strip().lower() if isinstance(content_type, str) else None
        return SpeechResponse(raw, status, media_type, source_info)


def _decode_error(error, status=None, stage='local_decode'):
    return TTSAPIError(error.category, status, reason=error.reason,
                       expected=error.expected, actual=error.actual, stage=stage)


def _check_body(raw, status, content_type, accepted_types):
    def fail(category, reason):
        raise TTSAPIError(category, status, reason=reason, stage='response_format')
    if not raw:
        fail('empty_response', 'no_body_bytes')
    if len(raw) > MAX_AUDIO_BYTES:
        fail('invalid_response_size', 'body_exceeds_local_limit')
    if raw.lstrip().startswith((b'{', b'[')):
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            fail('invalid_response_format', 'non_audio_json_like_body')
        if isinstance(value, dict) and 'error' in value:
            fail('provider_error_response', 'json_error_instead_of_audio')
        fail('invalid_response_format', 'json_instead_of_audio')
    if content_type is not None and content_type.split(';', 1)[0].strip().lower() not in accepted_types:
        fail('invalid_response_format', 'unexpected_content_type')


def wav_info(raw, *, status_code=None, content_type=None, max_bytes=None):
    """Strict little-endian RIFF/PCM validation, with safe local diagnostics.

    Extra bounded RIFF chunks and PCM WAVE_FORMAT_EXTENSIBLE are supported.
    Only the outer RIFF size may be unknown: every chunk must still have a
    finite validated length, with a single terminal finite-size data chunk.
    Unknown data lengths are never guessed from EOF. Finite length mismatch,
    partial frames and bad headers fail closed.
    """
    def fail(category, reason, expected=None, actual=None):
        stage = 'response_format' if category in ('empty_response', 'invalid_response_format', 'provider_error_response') else 'wav_validation'
        raise TTSAPIError(category, status_code, reason=reason, expected=expected, actual=actual, stage=stage)

    limit = MAX_AUDIO_BYTES if max_bytes is None else max_bytes
    if len(raw) > limit:
        fail('invalid_response_size', 'body_exceeds_local_limit')
    # Converted local PCM may be larger than the encoded response cap.
    if max_bytes is None:
        _check_body(raw, status_code, content_type,
                    ('audio/wav', 'audio/x-wav', 'audio/wave', 'audio/vnd.wave', 'application/octet-stream'))
    elif not raw:
        fail('empty_response', 'no_body_bytes')
    if len(raw) < 12:
        if b'RIFF'.startswith(raw[:4]):
            fail('truncated_wav', 'short_riff_header', 12, len(raw))
        fail('invalid_response_format', 'missing_riff_wave_header')
    if raw[:4] in (b'RIFX', b'RF64') and raw[8:12] == b'WAVE':
        fail('unsupported_wav_container', 'only_little_endian_riff_supported')
    if raw[:4] != b'RIFF' or raw[8:12] != b'WAVE':
        fail('invalid_response_format', 'missing_riff_wave_header')
    size = struct.unpack_from('<I', raw, 4)[0]
    unknown_riff = size == 0xffffffff
    # Received length is a parsing bound only, not an inferred data length.
    # The compatibility branch still requires a declared finite data length
    # and forbids chunks/trailing bytes after that audio payload.
    end = len(raw) if unknown_riff else size+8
    if end > len(raw):
        fail('truncated_wav', 'riff_length_exceeds_body', end, len(raw))
    if end < len(raw) or end < 12:
        fail('invalid_wav_structure', 'riff_length_mismatch', end, len(raw))
    position, fmt, data_size = 12, None, None
    while position < end:
        if end-position < 8:
            fail('truncated_wav', 'incomplete_chunk_header', 8, end-position)
        chunk, length = struct.unpack_from('<4sI', raw, position)
        if length == 0xffffffff:
            fail('unsupported_wav_length', 'unknown_chunk_length_marker')
        start = position+8
        stop = start+length
        padded = stop+(length % 2)
        if stop > end or padded > end:
            fail('truncated_wav', 'chunk_payload_or_padding_missing', padded, end)
        if chunk == b'fmt ':
            if fmt is not None or length < 16:
                fail('invalid_wav_structure', 'duplicate_or_short_fmt_chunk')
            tag, channels, rate, byte_rate, align, bits = struct.unpack_from('<HHIIHH', raw, start)
            if tag not in (1, 0xfffe):
                fail('unsupported_wav_encoding', 'not_integer_pcm', 1, tag)
            if tag == 0xfffe:
                if length < 40:
                    fail('invalid_wav_structure', 'short_extensible_fmt')
                extension, valid_bits = struct.unpack_from('<HH', raw, start+16)
                if extension < 22 or 18+extension > length:
                    fail('invalid_wav_structure', 'invalid_extensible_fmt_length')
                if raw[start+24:start+40] != bytes.fromhex('0100000000001000800000aa00389b71'):
                    fail('unsupported_wav_encoding', 'extensible_subformat_not_pcm')
                if not 0 < valid_bits <= bits:
                    fail('invalid_wav_parameters', 'invalid_extensible_valid_bits')
            if channels not in (1, 2) or rate <= 0 or bits not in (8, 16, 24, 32):
                fail('unsupported_wav_parameters', 'channels_rate_or_sample_width_not_supported')
            width = bits//8
            if align != channels*width or byte_rate != rate*align:
                fail('invalid_wav_parameters', 'inconsistent_block_alignment_or_byte_rate')
            fmt = (channels, rate, width, align)
        elif chunk == b'data':
            if fmt is None or data_size is not None:
                fail('invalid_wav_structure', 'data_before_fmt_or_duplicate_data')
            if unknown_riff and padded != end:
                fail('unsupported_wav_length', 'unknown_riff_requires_terminal_finite_data')
            data_size = length
        # Unknown chunks are skipped by their validated size plus word padding.
        position = padded
    if fmt is None or data_size is None:
        fail('invalid_wav_structure', 'missing_fmt_or_data_chunk')
    channels, rate, width, align = fmt
    if data_size == 0:
        fail('empty_wav', 'no_pcm_frames')
    if data_size % align:
        fail('truncated_wav', 'partial_pcm_frame')
    frames = data_size//align
    return {'duration_seconds': frames/rate, 'frames': frames,
            'sample_rate': rate, 'channels': channels, 'sample_width_bytes': width}
