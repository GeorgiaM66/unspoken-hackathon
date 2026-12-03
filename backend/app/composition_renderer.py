"""Renderer for approved CompositionPlans (3B-3A picture track, 3B-3B full composition). Requires FFmpeg.

render_picture_track (3B-3A): video-only H.264 MP4, 720x1280, 30 fps, exactly total_frames frames.
render_composition (3B-3B): the same picture track with timed captions burned in and the approved
narration WAV as the master audio track: H.264 + AAC, 48 kHz stereo. The WAV is hash-verified,
copied into a private staging directory and padded with exactly pad_samples of silence (filter
graph only; the source file is never written) so audio and video both last total_frames / 30 s.

Captions are a temporary ASS file rendered by libass (FFmpeg's subtitles filter). Event times are
the midpoints between frames at centisecond resolution, so every cue appears exactly on its
first frame and disappears exactly after its last frame. Text is wrapped by the adapter (at most
2 lines of 24 characters) and libass auto-wrapping is disabled (WrapStyle 2). The font is copied
into the staging directory and selected by the family name read from the font file itself.

Photo orientation never relies on FFmpeg autorotation: inputs are decoded with -noautorotate,
the EXIF orientation parsed by the adapter is applied as an explicit transpose/flip, and the
display-matrix side data is deleted so players cannot rotate the result a second time.

Privacy: caption text exists only in memory, in the temporary ASS file and in the burned-in
pixels of the private output. Staging directories are deleted on success and on failure. FFmpeg
stderr is never surfaced because it can contain local paths; errors report the exit code only.
"""
from fractions import Fraction
from math import ceil
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

from backend.app.composition import SHOT_MOTIONS
from backend.app.composition_adapter import (CAPTION_SAFE_REGION, PHOTO_BOX, CaptionEvent, CompositionRender,
                                             RenderInstructions, _check_photo_rect, editorial_photo_header,
                                             editorial_photo_rect, photo_orientation, resolve_photo, resolve_video,
                                             upright_dimensions)
from backend.app.narrated_audio import NarratedMix
from backend.app.mp3_audio import MAX_PCM_BYTES
from backend.app.renderer import executable
from backend.app.storyplan import StoryPlanError
from backend.app.tts import TTSAPIError, wav_info

# EXIF orientation -> filters producing the upright image (TIFF/EXIF 2.3 semantics).
ORIENTATION_FILTERS = {1: 'null', 2: 'hflip', 3: 'hflip,vflip', 4: 'vflip', 5: 'transpose=0',
                       6: 'transpose=1', 7: 'transpose=3', 8: 'transpose=2'}
# Explicit BT.601 limited-range tags: x264 omits the range flag unless the colour description is
# complete, and generated neutral cards carry none. Tags only; pixel values are unchanged.
_TAGS = 'setparams=range=tv:color_primaries=bt470bg:color_trc=smpte170m:colorspace=bt470bg'
_FINISH = 'scale=in_range=auto:out_range=tv,format=yuv420p,setsar=1,' + _TAGS
DEFAULT_FONT = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts' / 'msyh.ttc'
CAPTION_FONT_SIZE = 44
CAPTION_MARGIN_H = 40
CAPTION_MARGIN_V = 120
CAPTION_BOX_PADDING = 14
CAPTION_BOX_ALPHA = '59'               # ASS alpha: 00 opaque .. FF transparent; 0x59 = 65% opaque
AAC_BITRATE = '192k'
_PICTURE_CODEC = ['-c:v', 'libx264', '-preset', 'fast', '-crf', '23', '-pix_fmt', 'yuv420p', '-color_range', 'tv']
_LOSSLESS_CODEC = ['-c:v', 'libx264', '-preset', 'veryfast', '-qp', '0', '-pix_fmt', 'yuv420p', '-color_range', 'tv']


class FFmpegFailure(StoryPlanError):
    """Public error plus a fixed-vocabulary operator diagnostic."""

    def __init__(self, tool, code, stage, stderr):
        super().__init__(f'{tool} failed (exit {code}); details withheld')
        self.tool, self.code, self.stage = tool, code, stage
        snippet = stderr[-4096:].lower()
        signatures = (
            (b'permission denied', 'permission-denied'),
            (b'no space left', 'disk-full'),
            (b'no such file or directory', 'file-missing'),
            (b'does not match', 'filter-input-mismatch'),
            (b'failed to configure output pad', 'filter-output-configuration'),
            (b'error reinitializing filters', 'filter-reinitialization'),
            (b'resource temporarily unavailable', 'resource-unavailable'),
            (b'no such filter', 'filter-unavailable'),
            (b'invalid data found', 'invalid-input-data'),
            (b'invalid argument', 'invalid-argument'),
        )
        self.reason = next((reason for pattern, reason in signatures if pattern in snippet), 'unclassified')


def _run(args, cwd=None, *, stage='media-tool'):
    """Report exit status publicly and keep raw tool output private."""
    result = subprocess.run(args, cwd=cwd, capture_output=True)
    if result.returncode:
        tool = 'ffprobe' if Path(args[0]).stem == 'ffprobe' else 'ffmpeg'
        raise FFmpegFailure(tool, result.returncode, stage, result.stderr)
    return result.stdout


def _probe(path):
    return json.loads(_run([executable('ffprobe'), '-v', 'error', '-show_streams', '-show_format',
                            '-of', 'json', str(Path(path).resolve())], stage='probe-input'))


def photo_filter(orientation, motion='static', frames=None):
    """Upright, display-matrix-free photo fitted over a blurred fill of itself (same look as the
    StoryPlan renderer's static scenes). 'static' returns exactly the 3B-3A graph.

    Other presets (3C-4B-4M) reuse renderer.scene_filter's motion: the foreground is inset to 662x1178 so
    the whole photo stays visible, the composed 720x1280 frame is supersampled to 1440x2560 and zoompan
    emits one 720x1280 frame per input frame (d=1), so -frames:v keeps the shot frame-exact. The zoom is
    at most 4 percent and always stays inside the composed frame, so no black borders appear."""
    if motion == 'static':
        return ('[0:v]' + ORIENTATION_FILTERS[orientation] + ',sidedata=mode=delete:type=DISPLAYMATRIX,'
                'split=2[bg][fg];'
                '[bg]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,gblur=sigma=12,'
                'scale=720:1280,setsar=1[back];'
                '[fg]scale=720:1280:force_original_aspect_ratio=decrease,setsar=1[front];'
                '[back][front]overlay=(W-w)/2:(H-h)/2:shortest=1,' + _FINISH + '[video]')
    if motion not in _MOTION_ZOOM or type(frames) is not int or frames < 1:
        raise StoryPlanError('Unsupported motion preset or frame count')
    progress = f'on/{max(1, frames - 1)}'
    zoom = _MOTION_ZOOM[motion].format(p=progress)
    x, y = '(iw-iw/zoom)/2', '(ih-ih/zoom)/2'
    if motion == 'gentle_pan':
        x, y = f'(iw-iw/zoom)*({progress})', f'(ih-ih/zoom)*(1-{progress})'
    return ('[0:v]' + ORIENTATION_FILTERS[orientation] + ',sidedata=mode=delete:type=DISPLAYMATRIX,'
            'split=2[bg][fg];'
            '[bg]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,gblur=sigma=12,'
            'scale=720:1280,setsar=1[back];'
            '[fg]scale=662:1178:force_original_aspect_ratio=decrease,setsar=1[front];'
            '[back][front]overlay=(W-w)/2:(H-h)/2:shortest=1,'
            f"scale=1440:2560,zoompan=z='{zoom}':x='{x}':y='{y}':d=1:s=720x1280:fps=30,"
            + _FINISH + '[video]')


# Same expressions as renderer.scene_filter (StoryPlan renderer motion presets).
_MOTION_ZOOM = {'slow_zoom_in': '1+0.04*{p}', 'slow_zoom_out': '1.04-0.04*{p}', 'gentle_pan': '1.04'}


def neutral_filter():
    return '[0:v]' + _FINISH + '[video]'


def editorial_filter(orientation, motion, frames, rect):
    """3D-1B editorial frame: the upright photo at its own aspect inside the fixed Photo_Rect on a flat
    #101010 canvas (the neutral card colour). No blur fill, text, graphics or overlays.

    The photo is normalised to limited-range yuv420p before a single-input pad draws the canvas, so the
    canvas goes through the same format chain as the neutral card. Moving presets reuse _MOTION_ZOOM
    and photo_filter's x/y expressions inside the rectangle: the photo is supersampled to 2W x 2H and
    zoompan emits one W x H frame per input frame (d=1), so the rectangle never moves or changes size,
    the crop window always stays inside the photo (no canvas gap) and -frames:v keeps the shot exact."""
    if orientation not in ORIENTATION_FILTERS:
        raise StoryPlanError('Unsupported EXIF orientation')
    if motion not in SHOT_MOTIONS:
        raise StoryPlanError('Unsupported motion preset')
    _check_photo_rect(rect, 'editorial')
    x0, y0, w, h = rect
    head = '[0:v]' + ORIENTATION_FILTERS[orientation] + ',sidedata=mode=delete:type=DISPLAYMATRIX,'
    pad = f'pad=720:1280:{x0}:{y0}:color=0x101010,'
    if motion == 'static':
        return (head + f'scale={w}:{h}:in_range=auto:out_range=tv,format=yuv420p,setsar=1,' + pad
                + _FINISH + '[video]')
    if type(frames) is not int or frames < 1:
        raise StoryPlanError('Unsupported motion preset or frame count')
    progress = f'on/{max(1, frames - 1)}'
    zoom = _MOTION_ZOOM[motion].format(p=progress)
    x, y = '(iw-iw/zoom)/2', '(ih-ih/zoom)/2'
    if motion == 'gentle_pan':
        x, y = f'(iw-iw/zoom)*({progress})', f'(ih-ih/zoom)*(1-{progress})'
    return (head + f'scale={2 * w}:{2 * h}:in_range=auto:out_range=tv,format=yuv420p,setsar=1,'
            f"zoompan=z='{zoom}':x='{x}':y='{y}':d=1:s={w}x{h}:fps=30," + pad + _FINISH + '[video]')


def _streams(info, kind):
    return [s for s in info.get('streams', []) if s.get('codec_type') == kind]


def _safe(value):
    return value if type(value) in (int, float, type(None)) else str(value)[:40]


def _video_errors(info, total_frames):
    errors, video = [], _streams(info, 'video')
    if len(video) != 1:
        return [f'video streams: expected 1, actual {len(video)}']
    stream = video[0]
    for field, value in (('codec_name', 'h264'), ('width', 720), ('height', 1280), ('pix_fmt', 'yuv420p'),
                         ('r_frame_rate', '30/1'), ('color_range', 'tv')):
        if stream.get(field) != value:
            errors.append(f'video.{field}: expected {value!r}, actual {_safe(stream.get(field))!r}')
    if str(stream.get('nb_frames')) != str(total_frames):
        errors.append(f'video.nb_frames: expected {total_frames}, actual {str(stream.get("nb_frames"))[:12]}')
    if any('rotation' in side for side in stream.get('side_data_list', [])):
        errors.append('video: display matrix present; output must be stored upright')
    return errors


def _duration_errors(info, seconds, label='format.duration', value=None, tolerance=0.05):
    try:
        actual = float(info.get('format', {}).get('duration') if value is None else value)
    except (TypeError, ValueError):
        actual = float('nan')
    if not abs(actual - seconds) <= tolerance:
        return [f'{label}: expected {seconds:.3f} +/- {tolerance} seconds, actual {actual}']
    return []


def validate_picture_output(info, total_frames):
    """Fail closed on anything but a single upright 720x1280 30 fps yuv420p H.264 stream, no audio."""
    errors = _video_errors(info, total_frames)
    audio = _streams(info, 'audio')
    if audio:
        errors.append(f'audio streams: expected 0 (picture-only), actual {len(audio)}')
    errors += _duration_errors(info, total_frames / 30)
    if errors:
        raise StoryPlanError('Picture render failed validation: ' + '; '.join(errors))


def validate_composition_output(info, total_frames):
    """One upright H.264 stream (exact frame count) plus one AAC 48 kHz stereo stream; both, and the
    container, last total_frames / 30 seconds. Nothing else (no subtitle or data streams)."""
    errors = _video_errors(info, total_frames)
    audio = _streams(info, 'audio')
    others = [s for s in info.get('streams', []) if s.get('codec_type') not in ('video', 'audio')]
    seconds = total_frames / 30
    if len(audio) != 1:
        errors.append(f'audio streams: expected 1, actual {len(audio)}')
    else:
        for field, value in (('codec_name', 'aac'), ('sample_rate', '48000'), ('channels', 2)):
            if audio[0].get(field) != value:
                errors.append(f'audio.{field}: expected {value!r}, actual {_safe(audio[0].get(field))!r}')
        errors += _duration_errors(info, seconds, 'audio.duration', audio[0].get('duration'), tolerance=0.03)
    if others:
        errors.append(f'other streams: expected 0, actual {len(others)}')
    errors += _duration_errors(info, seconds)
    if errors:
        raise StoryPlanError('Composition render failed validation: ' + '; '.join(errors))


def _check_output(output):
    output = Path(output).resolve()
    if output.exists():
        raise StoryPlanError('Output already exists; choose a new filename')
    if not output.parent.is_dir():
        raise StoryPlanError('Output directory must already exist')
    if output.suffix.lower() != '.mp4':
        raise StoryPlanError('Output must have an .mp4 extension')
    return output


def _encode_shots(instructions, media_dir, work, ffmpeg, codec):
    """Encode every shot to shot-{i}.nut and write concat.txt. Photos are re-verified (hash and
    orientation) and staged; FFmpeg never reads the original files."""
    for index, shot in enumerate(instructions.shots):
        if shot.kind == 'photo':
            _, data = resolve_photo(media_dir, shot.media_path, shot.shot_id)
            if hashlib.sha256(data).hexdigest() != shot.media_sha256 \
                    or photo_orientation(shot.media_path, data) != shot.orientation:
                raise StoryPlanError(f'{shot.shot_id}: photo changed after render instructions were built')
            staged = work / f'input-{index}{Path(shot.media_path).suffix.lower()}'
            staged.write_bytes(data)
            inputs = ['-noautorotate', '-loop', '1', '-framerate', '30', '-i', staged.name]
            if shot.framing == 'editorial':
                _check_editorial_input(shot, staged, data)
                graph = editorial_filter(shot.orientation, shot.motion, shot.frames, shot.photo_rect)
            else:
                graph = photo_filter(shot.orientation, shot.motion, shot.frames)
        elif shot.kind == 'video':
            source = resolve_video(media_dir, shot.media_path, shot.shot_id)
            staged = work / f'video-input-{index}{source.suffix.lower()}'
            shutil.copyfile(source, staged)
            with staged.open('rb') as verified:
                if hashlib.file_digest(verified, 'sha256').hexdigest() != shot.media_sha256:
                    raise StoryPlanError(f'{shot.shot_id}: video changed after review')
            inputs, graph = _video_input(staged, shot)
        else:
            inputs = ['-f', 'lavfi', '-i', f'color=c=0x{shot.color[1:]}:s=720x1280:r=30']
            graph = neutral_filter()
        _run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', *inputs,
              '-filter_complex', graph, '-map', '[video]', '-frames:v', str(shot.frames), '-r', '30',
              *codec, '-an', '-map_metadata', '-1', f'shot-{index}.nut'], cwd=work, stage=f'encode-{shot.kind}-shot-{index}')
        if shot.kind == 'video':
            frames = _run([executable('ffprobe'), '-v', 'error', '-count_frames', '-select_streams', 'v:0',
                           '-show_entries', 'stream=nb_read_frames', '-of', 'csv=p=0', str(work / f'shot-{index}.nut')], stage=f'verify-video-shot-{index}')
            if frames.strip() != str(shot.frames).encode():
                raise StoryPlanError(f'{shot.shot_id}: source interval yielded too few decoded frames')
    (work / 'concat.txt').write_text(''.join(
        f"file 'shot-{i}.nut'\nduration {s.frames / 30}\n" for i, s in enumerate(instructions.shots)),
        encoding='utf-8')


def apply_picture_transitions(picture, work, ffmpeg, transitions):
    """Replace only the incoming lead, then splice the original settled geometry back in."""
    substitutions = {}
    for index, kind, count in transitions:
        if (type(index) is not int or not 0 < index < len(picture.shots) or index in substitutions
                or kind not in ("slideleft","slideup","zoom") or type(count) is not int or not 6 <= count <= 10):
            raise StoryPlanError("Invalid picture transition.")
        outgoing, incoming = picture.shots[index-1:index+1]
        if outgoing.kind != "photo" or incoming.frames < count+12:
            raise StoryPlanError("Picture transition needs a still to exit and enough approved incoming frames.")
        lead = count - 1
        zoom = (f"scale=1440:2560,zoompan=z='1+.04*max(0,1-on/{lead})':"
                "x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':d=1:s=720x1280:fps=30,") if kind == "zoom" else ""
        # FFmpeg 7 can lose the declared input rate through this filter chain.
        # Give xfade an explicit constant rate before its common timebase.
        graph=(f"[0:v]trim=start_frame={outgoing.frames-1},setpts=PTS-STARTPTS,fps=30:start_time=0,format=yuv444p,"
               "settb=1/30,tpad=stop_mode=clone:stop_duration=0.5[left];"
               f"[1:v]{zoom}setpts=PTS-STARTPTS,fps=30:start_time=0,format=yuv444p,setsar=1,settb=1/30[right];"
               f"[left][right]xfade=transition={'fade' if zoom else kind}:duration={lead/30}:offset=0,"
               "format=yuv420p,setsar=1[out]")
        _run([ffmpeg,"-v","error","-filter_complex_threads","1","-i",f"shot-{index-1}.nut",
              "-i",f"shot-{index}.nut","-filter_complex",graph,"-map","[out]","-an",
              "-frames:v",str(lead),*_LOSSLESS_CODEC,f"lead-{index}.nut"],cwd=work,stage=f"transition-lead-{index}")
        _run([ffmpeg,"-v","error","-i",f"shot-{index}.nut","-vf",
              f"trim=start_frame={lead},setpts=PTS-STARTPTS","-an",*_LOSSLESS_CODEC,
              f"tail-{index}.nut"],cwd=work,stage=f"transition-tail-{index}")
        substitutions[index]=(lead,incoming.frames-lead)
    names=[]
    for index, shot in enumerate(picture.shots):
        clips = ((f"lead-{index}",substitutions[index][0]),(f"tail-{index}",substitutions[index][1])) \
                if index in substitutions else ((f"shot-{index}",shot.frames),)
        names.extend(f"file '{name}.nut'\nduration {frames/30}\n" for name,frames in clips)
    (work/"concat.txt").write_text("".join(names),encoding="utf-8")


def _video_input(staged, shot):
    streams = [s for s in _streams(_probe(staged), 'video') if not s.get('disposition', {}).get('attached_pic')]
    try:
        stream, = streams
        clock = Fraction(stream['time_base'])
        duration = Fraction(stream['duration'])
        rotation = next((side['rotation'] for side in stream.get('side_data_list', []) if 'rotation' in side),
                        stream.get('tags', {}).get('rotate', 0))
        if clock <= 0 or shot.source_interval[1] > duration or Fraction(str(rotation)) % 90:
            raise ValueError
        start, end = (ceil(t / clock) for t in shot.source_interval)
    except (KeyError, ValueError, ZeroDivisionError):
        raise StoryPlanError(f'{shot.shot_id}: source timing is unavailable or too short') from None
    # CP-6D's native PTS trim precedes cadence conversion. FFmpeg handles display
    # rotation once. Use Milestone 1B's aspect-normalized foreground fit.
    graph = (f"[0:{stream['index']}]setpts=PTS-STARTPTS,trim=start_pts={start}:end_pts={end},"
             "setpts=PTS-STARTPTS,fps=30,sidedata=mode=delete:type=DISPLAYMATRIX,"
             "scale=w='ceil(iw*sar/2)*2':h=ih,setsar=1,split=2[bg][fg];"
             "[bg]scale=180:320:force_original_aspect_ratio=increase,crop=180:320,gblur=sigma=12,"
             "scale=720:1280,setsar=1[back];"
             "[fg]scale=720:1280:force_original_aspect_ratio=decrease,setsar=1[front];"
             "[back][front]overlay=(W-w)/2:(H-h)/2:shortest=1," + _FINISH + '[video]')
    return ['-protocol_whitelist', 'file', '-f', 'mov', '-i', staged.name], graph


def _check_editorial_input(shot, staged, data):
    """Editorial photo shots only: re-derive the Photo_Rect from the staged bytes and confirm with
    ffprobe that the stored size equals the header parse. Errors name the shot id only."""
    try:
        width, height, orientation = editorial_photo_header(staged.name, data)
        if orientation != shot.orientation:
            raise StoryPlanError('EXIF orientation changed')
        if editorial_photo_rect(*upright_dimensions(orientation, width, height)) != shot.photo_rect:
            raise StoryPlanError('Photo_Rect differs from the render instructions')
        video = _streams(_probe(staged), 'video')
        if len(video) != 1 or (video[0].get('width'), video[0].get('height')) != (width, height):
            raise StoryPlanError('stored photo size differs from its header')
    except StoryPlanError as error:
        raise StoryPlanError(f'{shot.shot_id}: editorial photo refused: {error}') from None


def render_picture_track(instructions, media_dir, output):
    """Create-only video-only MP4 from verified instructions. Returns metadata (no paths or IDs)."""
    if not isinstance(instructions, RenderInstructions):
        raise StoryPlanError('render_picture_track requires RenderInstructions from composition_adapter')
    ffmpeg = executable('ffmpeg')
    output = _check_output(output)
    with tempfile.TemporaryDirectory(prefix='unspoken-compose-render-', dir=output.parent) as temp:
        work = Path(temp)
        _encode_shots(instructions, media_dir, work, ffmpeg, _PICTURE_CODEC)
        staged = work / 'picture.mp4'
        _run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', '-f', 'concat', '-safe', '1',
              '-i', 'concat.txt', '-c:v', 'copy', '-an', '-frames:v', str(instructions.total_frames),
              '-map_metadata', '-1', '-movflags', '+faststart', staged.name], cwd=work, stage='final-picture-track')
        info = _probe(staged)
        validate_picture_output(info, instructions.total_frames)
        staged.rename(output)            # fails on Windows if the destination appeared meanwhile
    video = _streams(info, 'video')[0]
    return {'frames': int(video['nb_frames']), 'duration_seconds': float(info['format']['duration']),
            'shots': len(instructions.shots), 'audio_streams': 0, 'captions': False}


def render_approved_picture(plan, context, alignment, media_dir, output, *, scope='technical_test'):
    """Gate, build instructions, render the picture track. The gate always runs first."""
    from backend.app.composition_adapter import build_render_instructions
    instructions = build_render_instructions(plan, context, alignment, media_dir, scope=scope)
    return render_picture_track(instructions, media_dir, output)


# --------------------------------------------------------------------------- 3B-3B: audio and captions

def read_verified_wav(path, sha256, samples):
    """Bytes of the approved narration WAV after verifying hash, PCM structure, 48 kHz, 1-2 channels
    and the exact sample count bound in the plan. Read-only; fails closed without paths."""
    path = Path(path).resolve(strict=True)
    if not path.is_file() or path.stat().st_size > MAX_PCM_BYTES:
        raise StoryPlanError('Narration audio is missing or unexpectedly large')
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha256:
        raise StoryPlanError('Narration audio does not match the approved plan (hash changed)')
    try:
        info = wav_info(data, max_bytes=MAX_PCM_BYTES)
    except TTSAPIError:
        raise StoryPlanError('Narration audio is not valid PCM WAV') from None
    if info['sample_rate'] != 48000 or info['channels'] not in (1, 2) or info['frames'] != samples:
        raise StoryPlanError('Narration audio must be 48 kHz mono or stereo with the approved sample count')
    return data


def font_family(path):
    """Family name (OpenType name ID 1) of a TTF/OTF, or of the first font in a TTC collection."""
    try:
        data = Path(path).read_bytes()
        offset = struct.unpack('>I', data[12:16])[0] if data[:4] == b'ttcf' else 0
        tables = struct.unpack('>H', data[offset + 4:offset + 6])[0]
        for index in range(tables):
            tag, _, table, _ = struct.unpack('>4sIII', data[offset + 12 + 16 * index:offset + 28 + 16 * index])
            if tag != b'name':
                continue
            _, count, strings = struct.unpack('>HHH', data[table:table + 6])
            found = {}
            for record in range(count):
                platform, encoding, language, name_id, length, start = struct.unpack(
                    '>HHHHHH', data[table + 6 + 12 * record:table + 18 + 12 * record])
                if name_id == 1 and platform == 3 and encoding in (0, 1, 10):
                    raw = data[table + strings + start:table + strings + start + length]
                    found.setdefault(language, raw.decode('utf-16-be'))
            name = found.get(0x409) or next(iter(found.values()), None)
            if name and name.strip() and ',' not in name and all(ch.isprintable() for ch in name):
                return name.strip()
    except (OSError, struct.error, UnicodeDecodeError, IndexError):
        pass
    raise StoryPlanError('Caption font is unreadable or has no usable family name')


def ass_time(frame):
    """Centisecond ASS timestamp at the midpoint before `frame` (exact for frame-accurate display)."""
    centis = max(0, round(Fraction(5 * (2 * frame - 1), 3)))      # (frame - 0.5) / 30 s in centiseconds
    return f'{centis // 360000}:{centis // 6000 % 60:02d}:{centis // 100 % 60:02d}.{centis % 100:02d}'


def ass_document(captions, family, *, creator_style=False):
    """Complete ASS script for the caption track. Contains narration text: write only to staging."""
    style = (f'Style: Caption,{family},{CAPTION_FONT_SIZE},&H00FFFFFF,&H00FFFFFF,&H{CAPTION_BOX_ALPHA}000000,'
             f'&H{CAPTION_BOX_ALPHA}000000,0,0,0,0,100,100,0,0,3,{CAPTION_BOX_PADDING},0,2,'
             f'{CAPTION_MARGIN_H},{CAPTION_MARGIN_H},{CAPTION_MARGIN_V},1')
    if creator_style:
        style = (f'Style: Caption,{family},{CAPTION_FONT_SIZE},&H00FFFFFF,&H00FFFFFF,&H28000000,'
                 '&H50000000,0,0,0,0,100,100,0,0,1,2.4,1,2,50,50,143,1')
    lines = ['[Script Info]', 'ScriptType: v4.00+', 'PlayResX: 720', 'PlayResY: 1280', 'WrapStyle: 2',
             'ScaledBorderAndShadow: yes', 'YCbCr Matrix: TV.601', '', '[V4+ Styles]',
             'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, '
             'Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, '
             'Shadow, Alignment, MarginL, MarginR, MarginV, Encoding', style, '', '[Events]',
             'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text']
    lines += [f'Dialogue: 0,{ass_time(c.start_frame)},{ass_time(c.end_frame)},Caption,,0,0,0,,' +
              (r'{\fs' + str(c.font_size) + '}' if creator_style and c.font_size is not None else '') +
              '\\N'.join(c.lines)
              for c in captions]
    return '\n'.join(lines) + '\n'


# --------------------------------------------------------------------------- 3D-1B: caption-bounds gate (D1)

CAPTION_GATE_CANVAS = '0x808080'        # mid-grey: white glyphs brighten it, the semi-transparent box darkens it
CAPTION_GATE_THRESHOLD = 16             # luma difference from the caption-free reference that counts as caption


def _caption_luma(ass_text, count, font, ffmpeg, work):
    """Luma planes of `count` frames of the production caption path (libass via the subtitles filter, the
    staged font and fontsdir) over a flat grey 720x1280 canvas, and the same frames without captions."""
    work.mkdir()
    (work / 'fonts').mkdir()
    shutil.copyfile(font, work / 'fonts' / ('caption-font' + Path(font).suffix.lower()))
    (work / 'captions.ass').write_text(ass_text, encoding='utf-8', newline='\n')
    planes = []
    for graph in ('subtitles=filename=captions.ass:fontsdir=fonts,format=yuv420p', 'format=yuv420p'):
        data = _run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-f', 'lavfi',
                     '-i', f'color=c={CAPTION_GATE_CANVAS}:s=720x1280:r=30', '-vf', graph, '-frames:v', str(count),
                     '-f', 'rawvideo', '-pix_fmt', 'gray', '-'], cwd=work, stage='caption-bounds')
        if len(data) != count * 720 * 1280:
            raise StoryPlanError('caption bounds check produced an unexpected frame count')
        planes.append([data[i * 720 * 1280:(i + 1) * 720 * 1280] for i in range(count)])
    return planes


def _luma_bounds(frame, reference, threshold=CAPTION_GATE_THRESHOLD):
    """(x, y, w, h) bounding box of pixels whose luma differs from the reference by at least `threshold`,
    or None when no pixel does."""
    left = top = right = bottom = None
    for y in range(1280):
        row, ref = frame[y * 720:(y + 1) * 720], reference[y * 720:(y + 1) * 720]
        if row == ref:
            continue
        hits = [x for x in range(720) if abs(row[x] - ref[x]) >= threshold]
        if hits:
            top = y if top is None else top
            bottom = y
            left = hits[0] if left is None else min(left, hits[0])
            right = hits[-1] if right is None else max(right, hits[-1])
    return None if top is None else (left, top, right - left + 1, bottom - top + 1)


def measure_caption_bounds(line_sets, font, work, *, creator_style=False, sizes=None):
    """Rendered_Caption_Bounds of each caption (a tuple of 1 or 2 lines), measured from pixels: every
    caption is drawn once, in its own one-frame time slot, through the production ass_document and
    subtitles path in one batched run, then compared with a caption-free reference run."""
    events = tuple(CaptionEvent(f'gate-{i}', i, i + 1, tuple(lines), font_size=sizes[i] if sizes is not None else None)
                   for i, lines in enumerate(line_sets))
    if not events:
        return []
    captioned, reference = _caption_luma(ass_document(events, font_family(font), creator_style=creator_style), len(events), font,
                                         executable('ffmpeg'), Path(work))
    return [_luma_bounds(a, b) for a, b in zip(captioned, reference)]


def _bounds_allowed(box):
    sx, sy, sw, sh = CAPTION_SAFE_REGION
    px, py, pw, ph = PHOTO_BOX
    if box is None:
        return False
    x, y, w, h = box
    inside = sx <= x and sy <= y and x + w <= sx + sw and y + h <= sy + sh
    touches_photo = x < px + pw and px < x + w and y < py + ph and py < y + h
    return inside and not touches_photo


def _check_caption_bounds(render, font, work):
    """Refuse an editorial render whose captions, as rendered, would leave CAPTION_SAFE_REGION or touch
    PHOTO_BOX. Only cues overlapping an editorial shot are checked; each distinct caption is rendered once.
    The error names cue ids only, never caption text."""
    editorial = [(s.start_frame, s.end_frame) for s in render.picture.shots if s.framing == 'editorial']
    by_lines = {}
    for cue in render.captions:
        if any(cue.start_frame < end and start < cue.end_frame for start, end in editorial):
            by_lines.setdefault(cue.lines, []).append(cue.cue_id)
    if not by_lines:
        return
    line_sets = list(by_lines)
    bounds = measure_caption_bounds(line_sets, font, work)
    refused = sorted(cue for lines, box in zip(line_sets, bounds) if not _bounds_allowed(box) for cue in by_lines[lines])
    if refused:
        raise StoryPlanError(f'CAPTION_BOUNDS: {len(refused)} cue(s) would leave the caption safe region or touch the '
                             f'editorial photo box: {", ".join(refused)}')


def render_composition(render, media_dir, audio_path, output, *, font=None, mix=None, soundtrack_path=None,
                       typography=None, title_font=None, approved_titles=(), typography_sha256=None, transitions=(), creator_caption_style=False, music_only_boost=0):
    """Create-only H.264 + AAC MP4 with burned-in timed captions. Returns metadata (no paths or text)."""
    if not isinstance(render, CompositionRender):
        raise StoryPlanError('render_composition requires a CompositionRender from composition_adapter')
    ffmpeg = executable('ffmpeg')
    output = _check_output(output)
    font = Path(font) if font is not None else DEFAULT_FONT
    if (render.captions or typography is not None) and not font.is_file():
        raise StoryPlanError('Caption font unavailable; specify a TTF/OTF/TTC font')
    family = font_family(font) if render.captions or typography is not None else None
    editorial_document = None
    if typography is not None:
        from backend.app.editorial_typography import TypographyPlan, editorial_ass
        from backend.app.showcase_polish_typography import PolishTypography, caption_widths
        if not isinstance(typography,(TypographyPlan,PolishTypography)) or title_font is None:
            raise StoryPlanError('Typography needs its reviewed plan and local title font')
        title_font=Path(title_font)
        title_family=font_family(title_font)
        if typography.digest(render, approved_titles,title_family,family)!=typography_sha256:
            raise StoryPlanError('Typography approval digest changed')
        if isinstance(typography,PolishTypography):
            if render.captions:
                caption_widths(tuple(c.lines[0] for c in render.captions),font)
            editorial_document=typography.ass(render,approved_titles,title_family,family)
        else:
            editorial_document=editorial_ass(typography,render,approved_titles,title_family,family)
    if any(c.wide_single_line for c in render.captions) and (
            typography is None or not isinstance(typography, PolishTypography)):
        raise StoryPlanError("Wide single-line captions require the measured showcase typography path")
    audio = read_verified_wav(audio_path, render.audio_sha256, render.audio_samples)
    picture, total = render.picture, render.picture.total_frames
    if (mix is None) != (soundtrack_path is None) or (mix is not None and not isinstance(mix,NarratedMix)):
        raise StoryPlanError('Narrated mix and verified soundtrack WAV must be supplied together')
    soundtrack = None
    if mix is not None:
        audio_graph = mix.graph(render.padded_samples)
        bed = mix.soundtrack
        soundtrack = read_verified_wav(soundtrack_path, bed.normalized_sha256, bed.source_samples)
    else:
        padded = render.padded_samples
        if type(music_only_boost) is not int or not 0<=music_only_boost<=6:
            raise StoryPlanError("Music-only boost must be between 0 and 6 dB")
        dynamics = (f'volume={music_only_boost}dB,alimiter=limit=0.84:attack=5:release=80:level=false:latency=true,'
                    if music_only_boost else '')
        audio_graph = (f'[1:a]aresample=48000,apad=whole_len={padded},{dynamics}atrim=end_sample={padded},'
                       'asetpts=N/SR/TB[audio]')
    with tempfile.TemporaryDirectory(prefix='unspoken-compose-render-', dir=output.parent) as temp:
        work = Path(temp)
        # FFmpeg reads the verified copy only, with the WAV demuxer forced: content probing can
        # misdetect periodic PCM as MPEG-TS.
        (work / 'narration.wav').write_bytes(audio)
        music_input = []
        if soundtrack is not None:
            (work / 'soundtrack.wav').write_bytes(soundtrack)
            music_input = ['-f','wav','-i','soundtrack.wav']
        if render.captions and any(s.framing == 'editorial' for s in picture.shots):
            _check_caption_bounds(render, font, work / 'caption-gate')   # 3D-1B (D1): before any shot is encoded
        _encode_shots(picture, media_dir, work, ffmpeg, _LOSSLESS_CODEC)
        if transitions:
            apply_picture_transitions(picture, work, ffmpeg, transitions)
        video_graph = '[0:v]'
        if render.captions or editorial_document is not None:
            (work / 'fonts').mkdir()
            shutil.copyfile(font, work / 'fonts' / ('caption-font' + font.suffix.lower()))
            if editorial_document is not None:
                shutil.copyfile(title_font, work / 'fonts' / ('title-font' + title_font.suffix.lower()))
            caption_doc=editorial_document if editorial_document is not None else ass_document(render.captions,family,creator_style=creator_caption_style)
            (work / 'captions.ass').write_text(caption_doc, encoding='utf-8', newline='\n')
            video_graph += 'subtitles=filename=captions.ass:fontsdir=fonts,'
        video_graph += 'format=yuv420p,setsar=1,' + _TAGS + '[video]'
        staged = work / 'composition.mp4'
        cut_keys = ['-force_key_frames', 'expr:' + '+'.join(
            f'eq(n,{shot.start_frame})' for shot in picture.shots[1:]
        )] if len(picture.shots) > 1 and any(shot.kind == 'video' for shot in picture.shots) else []
        _run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', '-f', 'concat', '-safe', '1',
              '-i', 'concat.txt', '-f', 'wav', '-i', 'narration.wav', *music_input,
              '-filter_complex', video_graph + ';' + audio_graph,
              '-map', '[video]', '-map', '[audio]', '-frames:v', str(total), '-r', '30', *_PICTURE_CODEC, *cut_keys,
              '-c:a', 'aac', '-b:a', AAC_BITRATE, '-ar', '48000', '-ac', '2', '-sn', '-dn',
              '-map_metadata', '-1', '-movflags', '+faststart', staged.name], cwd=work, stage='final-subtitles-and-audio')
        info = _probe(staged)
        validate_composition_output(info, total)
        staged.rename(output)            # fails on Windows if the destination appeared meanwhile
    video, audio_stream = _streams(info, 'video')[0], _streams(info, 'audio')[0]
    result = {'frames': int(video['nb_frames']), 'width': video['width'], 'height': video['height'],
            'fps': video['r_frame_rate'], 'video_codec': video['codec_name'], 'pix_fmt': video['pix_fmt'],
            'audio_codec': audio_stream['codec_name'], 'sample_rate': int(audio_stream['sample_rate']),
            'channels': audio_stream['channels'], 'audio_duration_seconds': float(audio_stream['duration']),
            'duration_seconds': float(info['format']['duration']), 'shots': len(picture.shots),
            'captions': len(render.captions), 'pad_samples': render.pad_samples}
    if mix is not None:
        result["mix"] = {
            "voiceover_mode": mix.voiceover.value,
            "voiceover_sha256": render.audio_sha256,
            "soundtrack_wav_sha256": bed.normalized_sha256,
            "soundtrack_range_samples": [bed.start_sample, bed.end_sample],
            "soundtrack_gain_db": bed.gain_db,
        }
    return result


def render_approved_composition(plan, context, alignment, media_dir, audio_path, output, *, font=None,
                                scope='technical_test', mix=None, soundtrack_path=None):
    """Gate first (inside build_composition_render), then render. No bypass parameter exists."""
    from backend.app.composition_adapter import build_composition_render
    render = build_composition_render(plan, context, alignment, media_dir, scope=scope)
    if mix is None and soundtrack_path is None:
        return render_composition(render, media_dir, audio_path, output, font=font)
    return render_composition(render, media_dir, audio_path, output, font=font,
                              mix=mix, soundtrack_path=soundtrack_path)
