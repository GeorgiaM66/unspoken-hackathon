"""Bounded local MP3 inspection and strict FFmpeg-to-PCM conversion.

No network, provider calls, approvals, text or voice changes. Frame validation
cannot prove complete speech if a source lacks a reliable frame-count header.
"""
import json
from pathlib import Path
import shutil
import struct
import subprocess

MAX_SOURCE_BYTES = 48 * 1024 * 1024
MAX_SECONDS = 600
MAX_PCM_BYTES = MAX_SECONDS * 48000 * 2 * 2 + 65536


class AudioDecodeError(ValueError):
    def __init__(self, category, reason, expected=None, actual=None):
        self.category, self.reason = category, reason
        self.expected, self.actual = expected, actual
        super().__init__(f'{category}: {reason}')  # Fixed local strings, no codec stderr/tags.


def inspect_mp3(raw, *, max_bytes=MAX_SOURCE_BYTES):
    def fail(category, reason, expected=None, actual=None):
        raise AudioDecodeError(category, reason, expected, actual)
    if not raw or len(raw) > max_bytes:
        fail('invalid_response_size', 'empty_or_oversized_mp3')
    start, end = 0, len(raw)
    if raw.startswith(b'ID3'):
        if len(raw) < 10:
            fail('truncated_mp3', 'incomplete_id3_header')
        version, flags = raw[3], raw[5]
        if version not in (2, 3, 4) or raw[4] == 255 or any(b & 128 for b in raw[6:10]):
            fail('invalid_mp3_structure', 'invalid_id3_header')
        allowed = {2: 0xc0, 3: 0xe0, 4: 0xf0}[version]
        if flags & ~allowed:
            fail('invalid_mp3_structure', 'reserved_id3_flags')
        size = 0
        for byte in raw[6:10]:
            size = (size << 7) | byte
        start = 10+size+(10 if version == 4 and flags & 16 else 0)
        if start > end:
            fail('truncated_mp3', 'incomplete_id3_tag')
    if end-start >= 128 and raw[end-128:end-125] == b'TAG':
        end -= 128  # Optional ID3v1 tag, never parsed/logged as narrative metadata.
    position, count, duration, profile = start, 0, 0.0, None
    declared_frames, declared_bytes, has_xing = None, None, False
    while position < end:
        if end-position < 4:
            fail('truncated_mp3', 'incomplete_frame_header')
        header = int.from_bytes(raw[position:position+4], 'big')
        version, layer = (header >> 19) & 3, (header >> 17) & 3
        bitrate_index, rate_index = (header >> 12) & 15, (header >> 10) & 3
        if header >> 21 != 0x7ff or version == 1 or layer != 1 or bitrate_index in (0, 15) or rate_index == 3:
            fail('invalid_response_format' if count == 0 else 'invalid_mp3_structure', 'invalid_or_unsupported_layer3_frame')
        rate = (44100, 48000, 32000)[rate_index] // (1 if version == 3 else 2 if version == 2 else 4)
        table = ((0,32,40,48,56,64,80,96,112,128,160,192,224,256,320) if version == 3
                 else (0,8,16,24,32,40,48,56,64,80,96,112,128,144,160))
        length = (144000 if version == 3 else 72000)*table[bitrate_index]//rate + ((header >> 9) & 1)
        channels = 1 if (header >> 6) & 3 == 3 else 2
        if position+length > end:
            fail('truncated_mp3', 'incomplete_mp3_frame', length, end-position)
        current = (version, rate, channels)
        if profile is not None and current != profile:
            fail('unsupported_mp3_structure', 'changing_stream_configuration')
        profile = current
        if count == 0:
            side = (17 if channels == 1 else 32) if version == 3 else (9 if channels == 1 else 17)
            offset = position+4+(0 if (header >> 16) & 1 else 2)+side
            if raw[offset:offset+4] in (b'Xing', b'Info'):
                has_xing = True
                if offset+8 > position+length:
                    fail('invalid_mp3_structure', 'short_xing_header')
                flags = struct.unpack_from('>I', raw, offset+4)[0]
                if flags & ~15:
                    fail('unsupported_mp3_structure', 'unsupported_xing_flags')
                cursor = offset+8
                for bit, field_size in ((1,4), (2,4), (4,100), (8,4)):
                    if flags & bit:
                        if cursor+field_size > position+length:
                            fail('invalid_mp3_structure', 'short_xing_fields')
                        if bit == 1: declared_frames = struct.unpack_from('>I', raw, cursor)[0]
                        if bit == 2: declared_bytes = struct.unpack_from('>I', raw, cursor)[0]
                        cursor += field_size
        position += length
        count += 1
        duration += (1152 if version == 3 else 576)/rate
        if duration > MAX_SECONDS:
            fail('audio_resource_limit', 'encoded_duration_exceeds_local_limit')
    if count == 0:
        fail('invalid_response_format', 'no_mp3_frames')
    # FFmpeg-generated Xing/Info fixtures establish the count convention: the
    # metadata frame is excluded from the declared audio count, included in bytes.
    if declared_frames is not None and declared_frames != count-1:
        fail('inconsistent_mp3_metadata', 'xing_frame_count_mismatch', declared_frames, count-1)
    if declared_bytes is not None and declared_bytes != end-start:
        fail('inconsistent_mp3_metadata', 'xing_byte_count_mismatch', declared_bytes, end-start)
    return {'frame_count': count, 'encoded_duration_seconds': duration,
            'sample_rate': profile[1], 'channels': profile[2],
            'xing_or_info_present': has_xing, 'declared_audio_frames': declared_frames,
            'declared_stream_bytes': declared_bytes,
            'completeness_limit': 'No complete-utterance guarantee; frame-aligned truncation without usable count metadata can be undetectable.'}


def tools():
    found = {name: shutil.which(name) for name in ('ffmpeg', 'ffprobe')}
    if not all(found.values()):
        raise AudioDecodeError('local_tool_missing', 'ffmpeg_and_ffprobe_required_before_request')
    return found


def decode_mp3(source, output, toolchain):
    """Decode completely into a seekable local WAV; never accept a failed decode."""
    source, output = Path(source), Path(output)
    args = [toolchain['ffmpeg'], '-hide_banner', '-v', 'error', '-nostdin', '-n',
            '-xerror', '-err_detect', 'crccheck+explode', '-protocol_whitelist', 'file',
            '-f', 'mp3', '-i', str(source), '-map', '0:a:0', '-vn', '-sn', '-dn',
            '-threads', '1', '-map_metadata', '-1', '-c:a', 'pcm_s16le', '-ar', '48000', '-ac', '2',
            '-t', str(MAX_SECONDS+1), '-fs', str(MAX_PCM_BYTES+192000), '-f', 'wav', str(output)]
    result = _run(args)
    if result.returncode or result.stderr.strip():
        raise AudioDecodeError('audio_decode_failed', 'ffmpeg_strict_decode_failed', actual=result.returncode)
    if not output.is_file() or output.stat().st_size > MAX_PCM_BYTES:
        raise AudioDecodeError('audio_resource_limit', 'decoded_file_missing_or_oversized')
    raw = output.read_bytes()
    if len(raw) < 12 or raw[:4] != b'RIFF' or int.from_bytes(raw[4:8], 'little') == 0xffffffff:
        raise AudioDecodeError('invalid_local_wav', 'local_wav_header_not_finalized')
    probe = _run([toolchain['ffprobe'], '-v', 'error', '-protocol_whitelist', 'file',
        '-f', 'wav', '-show_entries', 'stream=codec_type,codec_name,sample_rate,channels', '-of', 'json', str(output)])
    if probe.returncode or probe.stderr.strip():
        raise AudioDecodeError('audio_validation_failed', 'local_wav_probe_failed')
    try:
        streams = json.loads(probe.stdout)['streams']
        if len(streams) != 1 or (streams[0]['codec_name'], streams[0]['sample_rate'], streams[0]['channels']) != ('pcm_s16le','48000',2):
            raise ValueError
    except (ValueError, KeyError, TypeError, IndexError):
        raise AudioDecodeError('audio_validation_failed', 'local_wav_stream_mismatch') from None
    return raw


def _run(args):
    try:
        return subprocess.run(args, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise AudioDecodeError('audio_conversion_timeout', 'local_tool_timeout') from None
    except OSError:
        raise AudioDecodeError('local_tool_failed', 'local_tool_execution_failed') from None
