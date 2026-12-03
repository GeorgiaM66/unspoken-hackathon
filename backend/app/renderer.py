"""Small image/video StoryPlan renderer. Requires FFmpeg and a Windows CJK font."""
import argparse
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

try:
    from . import caption_layout
except ImportError:  # run as a script
    import caption_layout

MOTION_PRESETS = ("static", "slow_zoom_in", "slow_zoom_out", "gentle_pan")


def executable(name):
    found = shutil.which(name)
    if not found:
        raise ValueError(f"{name} is not on PATH; restart your shell after installing FFmpeg")
    return found


def run(args, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if result.returncode:
        raise ValueError(f"{Path(args[0]).name} failed:\n{result.stderr[-6000:]}")
    return result.stdout


def load_scenes(plan_path, media_dir):
    root = Path(media_dir).resolve(strict=True)
    scenes = json.loads(Path(plan_path).read_text(encoding="utf-8"))["scenes"]
    if not isinstance(scenes, list) or not scenes:
        raise ValueError("scenes must be a nonempty list")
    validated = []
    for scene in scenes:
        relative = Path(scene["asset_path"])
        if relative.is_absolute() or relative.drive or relative.root:
            raise ValueError("asset_path must be relative to the media directory")
        asset = (root / relative).resolve(strict=True)
        if not asset.is_relative_to(root) or not asset.is_file():
            raise ValueError("Asset escapes the media directory or is not a file")
        is_video = asset.suffix.lower() in {".mp4", ".mov"}
        if not is_video and asset.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
            raise ValueError("Only JPG, PNG, MP4 and MOV assets are supported")
        duration = scene["duration"]
        if isinstance(duration, bool) or not isinstance(duration, (float, int)):
            raise ValueError("duration must be a number")
        if not math.isfinite(duration) or duration <= 0 or duration > 60:
            raise ValueError("duration must be finite, positive and at most 60 seconds")
        frames = round(duration * 30)
        if frames < 1:
            raise ValueError("duration must be at least one frame")
        caption = scene["caption"]
        if not isinstance(caption, str) or not caption.strip() or "\x00" in caption:
            raise ValueError("caption must be nonempty text without NUL characters")
        motion = scene.get("motion", "static")
        if motion not in MOTION_PRESETS:
            raise ValueError(f"motion must be one of {', '.join(MOTION_PRESETS)}")
        start = scene.get("start", 0)
        if (isinstance(start, bool) or not isinstance(start, (int, float))
                or not math.isfinite(start) or start < 0):
            raise ValueError("start must be a finite nonnegative number")
        source = inspect_video(asset) if is_video else None
        if source:
            if motion != "static":
                raise ValueError("Video scenes support only static motion; source movement is preserved")
            if start + max(duration, frames / 30) > source["duration"] + 0.000001:
                raise ValueError(f"Trim range exceeds source duration: {asset.name}")
        elif start != 0:
            raise ValueError("start is supported only for video scenes")
        validated.append((asset, caption, frames, motion, start, source))
    return validated


def scene_filter(frames, motion, video=False, font_size=36, multiline=False):
    # A small inset keeps the entire foreground visible throughout motion.
    width, height = (720, 1280) if motion == "static" else (662, 1178)
    graph = (
        ("[0:v:0]setpts=PTS-STARTPTS,fps=30,"
         "scale=iw*sar:ih,setsar=1,split=2[bg][fg];" if video
         else "[0:v]split=2[bg][fg];") +
        "[bg]scale=180:320:force_original_aspect_ratio=increase,"
        "crop=180:320,gblur=sigma=12,scale=720:1280,setsar=1[back];"
        f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease,"
        "setsar=1[front];"
        "[back][front]overlay=(W-w)/2:(H-h)/2:shortest=1"
    )
    if motion != "static":
        progress = f"on/{max(1, frames - 1)}"
        zoom = {"slow_zoom_in": f"1+0.04*{progress}",
                "slow_zoom_out": f"1.04-0.04*{progress}",
                "gentle_pan": "1.04"}[motion]
        x, y = "(iw-iw/zoom)/2", "(ih-ih/zoom)/2"
        if motion == "gentle_pan":
            x, y = f"(iw-iw/zoom)*({progress})", f"(ih-ih/zoom)*(1-{progress})"
        # Supersampling reduces integer crop-coordinate jitter in zoompan.
        graph += (f",scale=1440:2560,zoompan=z='{zoom}':x='{x}':y='{y}':"
                  "d=1:s=720x1280:fps=30")
    # Wrapped captions are centered line by line; this FFmpeg accepts text_align=center.
    extra = ":text_align=center:line_spacing=8" if multiline else ""
    return graph + (
        # JPEGs can carry full-range color through overlay even with -pix_fmt
        # yuv420p. Convert sample levels as well as declaring limited range so
        # the encoded stream probes as yuv420p rather than yuvj420p.
        ",scale=in_range=auto:out_range=tv,format=yuv420p,setsar=1,"
        "drawtext=fontfile=caption-font.ttc:textfile=caption.txt:"
        f"expansion=none:fontsize={font_size}:fontcolor=white:"
        f"box=1:boxcolor=black@0.65:boxborderw=16{extra}:"
        "x=(w-text_w)/2:y=h-text_h-100[video]"
    )


def probe(path):
    return json.loads(run([executable("ffprobe"), "-v", "error", "-show_streams",
                           "-show_format", "-of", "json", str(Path(path).resolve())]))


def inspect_video(path):
    info = probe(path)
    video = next((s for s in info["streams"] if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if not video or video.get("width", 0) <= 0 or video.get("height", 0) <= 0:
        raise ValueError(f"No usable video stream: {path}")
    duration = float(video.get("duration", info["format"].get("duration", "nan")))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"Video has no valid duration: {path}")
    rotation = float(video.get("tags", {}).get("rotate", 0))
    for side in video.get("side_data_list", []):
        if "rotation" in side:
            rotation = float(side["rotation"])
    audio = next((s["index"] for s in info["streams"]
                  if s["codec_type"] == "audio"), None)
    # FFmpeg's default autorotation applies the display matrix before filtering.
    return {"duration": duration, "width": video["width"], "height": video["height"],
            "rotation": rotation, "audio": audio, "video": video["index"]}


def render(plan_path, media_dir, output, font=None):
    scenes = load_scenes(plan_path, media_dir)
    ffmpeg = executable("ffmpeg")
    font = Path(font or Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc")
    if not font.is_file():
        raise ValueError("CJK font unavailable; specify --font with a CJK TTF/TTC font")
    # Lay out every caption before any FFmpeg work so an over-long caption aborts early.
    layouts = [caption_layout.layout_caption(scene[1], font) for scene in scenes]
    output = Path(output).resolve()
    if output.exists():
        raise ValueError("Output already exists; choose a new filename")
    if not output.parent.is_dir():
        raise ValueError("Output directory must already exist")
    if output.suffix.lower() != ".mp4":
        raise ValueError("Output must have an .mp4 extension")
    # Keeping staging beside the output permits atomic publication after validation.
    with tempfile.TemporaryDirectory(prefix="unspoken-", dir=output.parent) as temp:
        work = Path(temp)
        shutil.copyfile(font, work / "caption-font.ttc")
        for index, (asset, caption, frames, motion, start, source) in enumerate(scenes):
            lines, size = layouts[index]
            (work / "caption.txt").write_text("\n".join(lines), encoding="utf-8", newline="\n")
            duration = frames / 30
            inputs = (["-ss", str(start), "-i", str(asset)] if source else
                      ["-loop", "1", "-framerate", "30", "-i", str(asset)])
            has_audio = source is not None and source["audio"] is not None
            if not has_audio:
                inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            audio = f"0:{source['audio']}" if has_audio else "1:a:0"
            graph = scene_filter(frames, motion, video=source is not None,
                                 font_size=size, multiline=len(lines) > 1)
            if source:
                graph = graph.replace("[0:v:0]", f"[0:{source['video']}]")
            graph += (f";[{audio}]asetpts=PTS-STARTPTS," +
                      ("loudnorm=I=-16:TP=-1.5:LRA=11," if has_audio else "") +
                      f"aresample=48000,apad,atrim=duration={duration},"
                      "asetpts=N/SR/TB[audio]")
            run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                 *inputs, "-filter_complex", graph,
                 "-map", "[video]", "-map", "[audio]",
                 "-t", str(duration), "-r", "30", "-c:v", "libx264",
                 "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p", "-color_range", "tv",
                 "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
                 "-map_metadata", "-1", f"scene-{index}.nut"], cwd=work)
        (work / "concat.txt").write_text("".join(
            f"file 'scene-{i}.nut'\nduration {scene[2] / 30}\n"
            for i, scene in enumerate(scenes)), encoding="utf-8")
        staged = work / "finished.mp4"
        run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-f", "concat", "-safe", "1", "-i", "concat.txt", "-c:v", "copy",
             "-af", "asetpts=N/SR/TB", "-c:a", "aac", "-b:a", "128k",
             "-t", str(sum(scene[2] for scene in scenes) / 30),
             "-movflags", "+faststart", str(staged)], cwd=work)
        info = probe(staged)
        validate_output(info, sum(scene[2] for scene in scenes) / 30)
        # On Windows rename fails if the destination appeared during rendering.
        staged.rename(output)
    return info


def validate_output(info, expected_duration):
    # Whitelist numeric/codec fields only: never include filenames, tags or the
    # complete probe response in errors that may be shared outside this machine.
    errors = []
    for kind, expected in (
        ("video", {"codec_name": "h264", "width": 720, "height": 1280,
                   "pix_fmt": "yuv420p", "r_frame_rate": "30/1"}),
        ("audio", {"codec_name": "aac", "sample_rate": "48000", "channels": 2}),
    ):
        stream = next((s for s in info.get("streams", []) if s.get("codec_type") == kind), None)
        if stream is None:
            errors.append(f"{kind} stream: expected present, actual missing")
            continue
        for field, value in expected.items():
            actual = stream.get(field)
            if actual != value:
                # Restrict strings to short scalar stream values, not arbitrary tags.
                safe = actual if type(actual) in (int, float, type(None)) else str(actual)[:40]
                errors.append(f"{kind}.{field}: expected {value!r}, actual {safe!r}")
    raw_duration = info.get("format", {}).get("duration")
    try:
        duration = float(raw_duration)
    except (TypeError, ValueError):
        duration = math.nan
    if not math.isfinite(duration) or abs(duration - expected_duration) > 0.15:
        errors.append(f"format.duration: expected {expected_duration} +/- 0.15 seconds, actual {duration}")
    if errors:
        raise ValueError("Rendered output failed validation: " + "; ".join(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--media-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--font", type=Path)
    args = parser.parse_args()
    try:
        info = render(args.plan, args.media_dir, args.output, args.font)
    except (ValueError, OSError, KeyError, TypeError, StopIteration) as error:
        parser.exit(1, f"Render failed: {error}\n")
    print(f"Created {args.output.resolve()} ({info['format']['duration']} seconds)")


if __name__ == "__main__":
    main()
