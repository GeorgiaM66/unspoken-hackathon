"""Detect changing light title-like graphics over stable dark footage.

This conservative offline profile is intended for controlled showcase references.
It does not recognize words or fonts.
"""
from statistics import median
import subprocess

WIDTH, HEIGHT = 96, 96


def analyze_frames(frames, fps):
    previous = set()
    prior = prior_box = None
    events, suppressed, boxes = [], [], []
    last = -1000
    margin = max(1, round(fps / 10))
    for index, frame in enumerate(frames):
        ink = {i for i, value in enumerate(frame) if value >= 150}
        box = None
        if 20 <= len(ink) <= WIDTH * HEIGHT * .16:
            xs, ys = zip(*((i % WIDTH, i // WIDTH) for i in ink))
            x, y, w, h = min(xs), min(ys), max(xs)-min(xs)+1, max(ys)-min(ys)+1
            if w >= 10 and 3 <= h <= 32 and w >= h * 1.35 and len(ink) <= .82 * w * h:
                box = (x, y, w, h)
                boxes.append(box)
        if box and previous and prior is not None and index > last:
            changed = ink ^ previous
            if len(changed) >= .16 * len(ink | previous):
                x0 = min(box[0], prior_box[0]) - 3
                y0 = min(box[1], prior_box[1]) - 3
                x1 = max(box[0]+box[2], prior_box[0]+prior_box[2]) + 3
                y1 = max(box[1]+box[3], prior_box[1]+prior_box[3]) + 3
                outside = sum(abs(a-b) >= 18 for i, (a,b) in enumerate(zip(frame, prior))
                              if not (x0 <= i % WIDTH < x1 and y0 <= i // WIDTH < y1))
                if outside <= WIDTH * HEIGHT * .012:
                    suppressed.append(index)
                    if index - last >= margin:
                        events.append(index)
                        last = index
        previous = ink if box else set()
        prior, prior_box = frame, box
    rapid = len(events) >= 3
    cadence = median(b-a for a,b in zip(events, events[1:])) / fps if rapid else None
    rapid = rapid and cadence <= .65
    return dict(version=1, status="ready" if rapid else "insufficient_evidence",
                prominent_title_like_graphics=bool(boxes),
                relative_box_xywh=[round(median(axis)/WIDTH, 3) for axis in zip(*boxes)] if boxes else None,
                variation="rapid" if rapid else None,
                variation_cadence_seconds=round(cadence, 3) if rapid else None,
                concentration=("opening" if median(events) < index / 3 else "elsewhere") if rapid else None,
                confidence="moderate" if rapid else "insufficient",
                observed_change_frames=events, localized_change_frames=suppressed,
                limitations="Detects light title-like shapes over stable dark backgrounds; no OCR or font identification. Logos and some local graphics can look similar.")


def analyze_video(path, ffmpeg, count, fps):
    command = [ffmpeg, "-v", "error", "-protocol_whitelist", "file,pipe", "-max_alloc", "67108864",
               "-i", str(path), "-an", "-sn", "-dn", "-vf", "scale=96:96,format=gray",
               "-frames:v", str(count), "-f", "rawvideo", "pipe:1"]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30)
    size = WIDTH * HEIGHT
    if result.stderr or len(result.stdout) != count * size:
        raise ValueError("Typography sampling did not preserve the reference frame count.")
    return analyze_frames((result.stdout[i:i+size] for i in range(0,len(result.stdout),size)), float(fps))
