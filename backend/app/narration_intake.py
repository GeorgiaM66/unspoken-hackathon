"""Bounded, offline narration intake. No provider dependency."""
from fractions import Fraction
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from backend.app.renderer import executable
from backend.app.storyplan import StoryPlanError
from backend.app.tts import TTSAPIError, wav_info

MAX_UPLOAD_BYTES = 32 * 1024 * 1024
MAX_SECONDS = 120
RATE = 48000
FORMATS = {"wav": {"pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_u8", "pcm_f32le"},
           "mp3": {"mp3"}, "mov": {"aac", "alac"}}


def _run(tool, *args):
    result = subprocess.run([executable(tool), "-v", "error", "-protocol_whitelist", "file",
                             "-max_alloc", "67108864", *map(str, args)],
                            stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=45)
    if result.stderr:
        raise ValueError("Decoder reported errors")
    return result.stdout


def normalize_audio(raw, *, max_seconds=MAX_SECONDS):
    max_pcm_bytes = max_seconds * RATE * 4 + 65536
    if not 0 < len(raw) <= MAX_UPLOAD_BYTES:
        raise StoryPlanError("Choose WAV, MP3 or M4A audio of at most 32 MiB.")
    try:
        pcm = wav_info(raw, max_bytes=MAX_UPLOAD_BYTES)
    except TTSAPIError:
        pcm = None
    if pcm and pcm["sample_rate"] == RATE and pcm["sample_width_bytes"] == 2:
        if not 0 < pcm["frames"] <= RATE*max_seconds:
            raise StoryPlanError(f"Decoded audio must last at most {max_seconds} seconds.")
        return raw,pcm

    with TemporaryDirectory(prefix="narration-intake-") as temp:
        source,output=(Path(temp)/name for name in ("recording","normalized.wav"))
        source.write_bytes(raw)
        try:
            probe=json.loads(_run("ffprobe","-format_whitelist","wav,mp3,mov","-show_format","-show_streams","-of","json",source))
            container=probe["format"]["format_name"].split(",")[0]
            audio, = [s for s in probe["streams"] if s["codec_type"]=="audio"]
            if (audio["codec_name"] not in FORMATS.get(container,())
                    or any(s["codec_type"]!="audio" and not
                           (s["codec_type"]=="video" and s.get("disposition",{}).get("attached_pic"))
                           for s in probe["streams"])):
                raise ValueError("Unsupported codec or stream")
            duration=Fraction(audio.get("duration") or probe["format"]["duration"])
        except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError, subprocess.SubprocessError):
            raise StoryPlanError("Choose a decodable PCM WAV, MP3 or AAC/ALAC M4A with one audio track.") from None
        if not 0 < duration <= max_seconds:
            raise StoryPlanError(f"Decoded audio must last at most {max_seconds} seconds.")
        try:
            _run("ffmpeg","-nostdin","-xerror","-err_detect","explode","-f",container,"-i",source,
                 "-map","0:a:0","-map_metadata","-1","-map_chapters","-1","-ar",RATE,"-ac",2,
                 "-c:a","pcm_s16le","-t",max_seconds+1,"-fs",max_pcm_bytes+192000,output)
            if output.stat().st_size > max_pcm_bytes:
                raise StoryPlanError(f"Decoded audio must last at most {max_seconds} seconds.")
            normalized=output.read_bytes()
            pcm=wav_info(normalized,max_bytes=max_pcm_bytes)
        except (OSError, ValueError, TTSAPIError, subprocess.SubprocessError) as error:
            if isinstance(error,StoryPlanError):
                raise
            raise StoryPlanError("The recording could not be fully decoded. Export it again and retry.") from None
        if not 0 < pcm["frames"] <= RATE*max_seconds:
            raise StoryPlanError(f"Decoded audio must last at most {max_seconds} seconds.")
        if abs(Fraction(pcm["frames"],RATE)-duration)>Fraction(1,4):
            raise StoryPlanError("Decoded duration differs from the recording. Export a complete audio file and retry.")
        return normalized,pcm
