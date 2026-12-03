"""Trusted local asset resolution and a thin adapter to the existing renderer."""
import argparse
import json
from pathlib import Path, PureWindowsPath
import tempfile

from backend.app.storyplan import AssetManifest, StoryPlan, StoryPlanError
from backend.app import renderer


def to_renderer_input(plan, manifest, media_dir, *, mode="production"):
    plan.validate(manifest, for_export=True, mode=mode)
    root = Path(media_dir).resolve(strict=True)
    assets = {a.asset_id: a for a in manifest.assets}
    scenes = []
    for scene in plan.scenes:
        relative = assets[scene.asset_id].relative_path
        windows = PureWindowsPath(relative)
        # Reject Windows syntax on every OS, including drive-relative paths,
        # alternate data streams, UNC paths and traversal with either separator.
        if (windows.drive or windows.root or ".." in windows.parts or ":" in relative):
            raise StoryPlanError(f"Asset {scene.asset_id}: unsafe relative media path")
        path = root.joinpath(*windows.parts).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise StoryPlanError(f"Asset {scene.asset_id}: path escapes media directory or is not a file")
        scenes.append({"asset_path": path.relative_to(root).as_posix(), "caption": scene.caption,
                       "duration": scene.duration_seconds, "start": scene.start_seconds,
                       "motion": scene.motion})
    result = {"scenes": scenes}
    # Reuse all existing format, trim and filesystem guards without changing
    # FFmpeg commands or introducing domain-specific fields into the renderer.
    with tempfile.TemporaryDirectory(prefix="unspoken-adapter-") as temp:
        path = Path(temp) / "renderer.json"
        path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        renderer.load_scenes(path, root)
    return result


def render_storyplan(plan, manifest, media_dir, output, *, mode="production", font=None):
    converted = to_renderer_input(plan, manifest, media_dir, mode=mode)
    with tempfile.TemporaryDirectory(prefix="unspoken-adapter-") as temp:
        path = Path(temp) / "renderer.json"
        path.write_text(json.dumps(converted, ensure_ascii=False), encoding="utf-8")
        return renderer.render(path, media_dir, output, font)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--media-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prototype", action="store_true")
    args = parser.parse_args()
    try:
        plan = StoryPlan.from_json(args.plan.read_text(encoding="utf-8"))
        manifest = AssetManifest.from_dict(json.loads(args.manifest.read_text(encoding="utf-8")))
        render_storyplan(plan, manifest, args.media_dir, args.output,
                         mode="prototype" if args.prototype else "production")
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.exit(1, f"StoryPlan failed: {error}\n")
    print(f"Created {args.output.resolve()} ({plan.total_duration_seconds} seconds requested)")


if __name__ == "__main__":
    main()
