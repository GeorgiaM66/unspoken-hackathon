"""Bounded, local audio analysis shared by Creator soundtrack and reference evidence."""
from array import array
from bisect import bisect_left
from fractions import Fraction
import json
from statistics import median
import subprocess

from backend.app.creator_reference import _tool
from backend.app.storyplan import StoryPlanError
from backend.editing import music

MAX_SECONDS = 180
FORMATS = {".mp3": "mp3", ".wav": "wav", ".m4a": "mov"}
REFERENCE_AUDIO_VERSION = 2


def _run(executable, arguments):
    try:
        result = subprocess.run([_tool(executable), "-v", "error", "-protocol_whitelist", "file",
                                 "-max_alloc", "67108864", *arguments], timeout=30,
                                stdin=subprocess.DEVNULL, capture_output=True, check=True)
        if result.stderr:
            raise StoryPlanError("The local audio could not be decoded completely.")
        return result.stdout
    except (OSError, subprocess.SubprocessError):
        raise StoryPlanError("The local audio could not be read. Try a playable, shorter file.") from None


def inspect_and_decode(path, demuxer, *, reference=False):
    info = json.loads(_run("ffprobe", ["-f", demuxer, "-show_entries",
                                     "stream=codec_type,codec_name,start_time,duration:stream_disposition=attached_pic:format=duration",
                                     "-of", "json", str(path)]))
    streams = info.get("streams", [])
    audio = [s for s in streams if s["codec_type"] == "audio"]
    if reference and not audio:
        return None, Fraction(0)
    # MP3/M4A album art is metadata. It is never mapped into the analysis preview.
    non_audio = [s for s in streams if s["codec_type"] != "audio"]
    if len(audio) != 1 or (not reference and any(
            s["codec_type"] != "video" or s.get("disposition", {}).get("attached_pic") != 1 for s in non_audio)):
        raise StoryPlanError("Choose a file with one audio track.")
    track = audio[0]
    if not reference:
        supported = {"mp3": {"mp3"}, "wav": {"pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le", "pcm_u8"},
                     "mov": {"aac", "alac"}}
        if track["codec_name"] not in supported[demuxer]:
            raise StoryPlanError("Choose MP3, PCM WAV or AAC/ALAC M4A audio.")
    try:
        duration = Fraction(track.get("duration") or info["format"]["duration"])
        start = Fraction(track.get("start_time", "0"))
        if reference:
            start -= Fraction(next(s for s in streams if s["codec_type"] == "video").get("start_time", "0"))
    except (KeyError, ValueError, ZeroDivisionError, StopIteration):
        raise StoryPlanError("The audio timing could not be verified.") from None
    limit = 90 if reference else MAX_SECONDS
    if not 0 < duration <= limit:
        raise StoryPlanError(f"Choose audio lasting at most {limit} seconds.")
    raw = _run("ffmpeg", ["-nostdin", "-xerror", "-threads", "2", "-f", demuxer, "-i", str(path),
                          "-map", "0:a:0", "-vn", "-t", str(limit + 1), "-ac", "1",
                          "-ar", str(music.RATE), "-f", "s16le", "pipe:1"])
    pcm = array("h", raw)
    if not pcm or abs(Fraction(len(pcm), music.RATE) - duration) > Fraction(1, 4):
        raise StoryPlanError("Decoded audio timing disagrees with the source.")
    return pcm, start


def analyze_pcm(pcm):
    env = music.onset_envelope(pcm)
    peaks = music.pick_peaks(env)
    bpm, strength = music.estimate_tempo(env)
    beats = music.track_beats(env, bpm) if len(peaks) >= 6 and strength >= .25 else []
    # A grid can extrapolate through silence or speech. Publish only when observed
    # transients support most of it, across multiple cycles.
    event_time = lambda i: round((i + .5) * music.HOP / music.RATE, 3)
    onsets = [event_time(i) for i in peaks]
    raw_beats = [event_time(i) for i in beats]
    def supported(beat):
        i = bisect_left(onsets, beat)
        return any(abs(t - beat) <= .055 for t in onsets[max(0, i-1):i+1])
    support = sum(supported(b) for b in raw_beats) / max(1, len(raw_beats))
    reliable = len(raw_beats) >= 6 and support >= .7
    energy = [round((sum(sample * sample for sample in chunk) / len(chunk)) ** .5 / 32768, 4)
              for i in range(0, len(pcm), music.RATE)
              if (chunk := pcm[i:i+music.RATE])]
    return dict(version=1, duration_seconds=round(len(pcm) / music.RATE, 3),
                status="estimated" if reliable else "insufficient_evidence",
                bpm=bpm if reliable else None, beats_seconds=raw_beats if reliable else [],
                onset_supported_beat_share=round(support, 3),
                onsets_seconds=onsets, rms_per_second=energy,
                limitations="Timing and tempo are estimates. Periodic speech or other sound can resemble beats."
                if reliable else "Too little regular onset evidence for a beat grid.")


def _alignment(cuts, events, start, finish, tolerance):
    if not cuts or not events:
        return None
    covered = [cut for cut in cuts if start <= cut <= finish]
    if not covered:
        return None
    offsets = [min(events, key=lambda event: abs(cut-event)) - cut for cut in covered]
    intervals = sorted((max(start, t-tolerance), min(finish, t+tolerance)) for t in events
                       if start <= t <= finish)
    end = start
    coverage = 0
    for lo, hi in intervals:
        coverage += max(0, hi-max(lo, end))
        end = max(end, hi)
    return dict(eligible_cuts=len(covered), matches=sum(abs(t) <= tolerance for t in offsets),
                offsets_ms=[round(1000*t) for t in offsets], median_absolute_offset_ms=round(1000*median(map(abs, offsets))),
                uniform_time_coverage=round(coverage/(finish-start), 4))


def reference_audio(path, visual_report):
    pcm, offset = inspect_and_decode(path, "mov", reference=True)
    if pcm is None:
        return {"version": REFERENCE_AUDIO_VERSION, "status": "no_audio"}
    rhythm = analyze_pcm(pcm)
    fps = Fraction(*visual_report["metadata"]["fps"])
    cuts = [float(frame / fps) for frame in visual_report["boundaries_frames"][1:-1]]
    start = float(offset)
    end = start + len(pcm) / music.RATE
    tolerance = .055  # 30-fps rounding plus onset/envelope sampling and onset jitter.
    beats = [start+t for t in rhythm["beats_seconds"]]
    covered_pairs = [(a, b) for a, b in zip(cuts, cuts[1:]) if start <= a < b <= end]
    counts = [bisect_left(beats, b) - bisect_left(beats, a) for a, b in covered_pairs] if beats else []
    duration = visual_report["boundaries_frames"][-1] / fps
    energy_by_phase = []
    for phase in range(3):
        left, right = phase * duration / 3, (phase + 1) * duration / 3
        energy = [rms for i, rms in enumerate(rhythm["rms_per_second"]) if left <= start+i+.5 < right]
        energy_by_phase.append(dict(cut_count=sum(left <= cut < right for cut in cuts),
                                    median_audio_rms=round(median(energy), 4) if energy else None))
    return dict(rhythm, version=REFERENCE_AUDIO_VERSION, audio_to_video_offset_seconds=start, matching_tolerance_seconds=tolerance,
                beat_alignment=_alignment(cuts, beats, start, end, tolerance),
                onset_alignment=_alignment(cuts, [start+t for t in rhythm["onsets_seconds"]], start, end, tolerance),
                median_estimated_beats_between_cuts=median(counts) if counts else None,
                opening_middle_ending=energy_by_phase,
                interpretation="Coincidence and uniform-time coverage are descriptive. They do not establish editing intent.")
