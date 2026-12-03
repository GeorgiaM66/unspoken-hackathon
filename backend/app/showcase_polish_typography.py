"""Opt-in single-line captions and recurring title treatment for the Paris polish."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.app.composition_adapter import CaptionEvent
from backend.app.composition_renderer import _caption_luma, _luma_bounds, ass_document, ass_time, font_family
from backend.app.editorial_typography import reference_opening
from backend.app.renderer import executable
from backend.app.storyplan import StoryPlanError

CAPTION_SIZE = 40
MARGIN = 50
TITLE = "Little pieces of Paris."
FOCAL = "Paris."
CAPTION_TAGS = r"{\fs40\bord2\shad1\3c&H202020&\4c&H202020&}"
FREEZE_CAPTION_TAGS = r"{\an5\pos(360,998)\fs52\b600\bord2\shad1\3c&H202020&\4c&H202020&}"
STYLES = (("Georgia", False, False), ("Segoe UI", True, False),
          ("Georgia", True, True), ("Segoe UI", False, True))


def _caption_document(captions, family, *, freeze=False):
    lines = ass_document(captions, family).splitlines()
    for index,line in enumerate(lines):
        if line.startswith("Style: Caption,"):
            parts = line.split(",")
            parts[15] = "1"  # ASS outline instead of opaque or semi-opaque box.
            parts[19] = parts[20] = str(MARGIN)
            lines[index] = ",".join(parts)
        elif line.startswith("Dialogue: 0,"):
            *prefix, text = line.split(",",9)
            lines[index] = ",".join(prefix)+","+(FREEZE_CAPTION_TAGS if freeze else CAPTION_TAGS)+text
    return "\n".join(lines)+"\n"


def caption_bounds(phrases, font, *, freeze=False):
    cues = tuple(CaptionEvent(f"measure-{i}",i,i+1,(phrase,),True) for i,phrase in enumerate(phrases))
    family = font_family(font)
    with TemporaryDirectory() as temp:
        a,b = _caption_luma(_caption_document(cues,family,freeze=freeze),len(cues),font,
                            executable("ffmpeg"),Path(temp)/"measure")
    bounds = [_luma_bounds(p,q) for p,q in zip(a,b)]
    if any(box is None or box[0] < MARGIN or box[0]+box[2] > 720-MARGIN for box in bounds):
        raise StoryPlanError("A showcase caption does not fit the measured horizontal safe area.")
    return tuple(bounds)


def caption_widths(phrases, font):
    return tuple(box[2] for box in caption_bounds(phrases,font))


def title_windows(profile, beats, narration_end, total=450):
    """Place repeat bursts on measured accents after speech, with a quiet closing hold."""
    step = reference_opening(profile,FOCAL,30,120)[0].end_frame
    close = total-42
    opening = (0, min(6, max(3, 36//step))*step)
    last = max(opening[1],narration_end)
    windows = [opening]
    for frame in sorted(set(beats)):
        span = 4*step
        if frame >= last+24 and frame+span <= close-15:
            windows.append((frame,frame+span))
            last = frame+span
        if len(windows)==3:
            break
    return step,tuple(windows),(close,total)


def prepare_scales(font):
    """Match ink height and width around a common center across existing font treatments."""
    base = ass_document((),font_family(font))
    lines=[]
    for i,(family,bold,italic) in enumerate(STYLES):
        tag=rf"{{\an5\pos(360,230)\fn{family}\fs104\b{int(bold)}\i{int(italic)}\bord0\shad0}}"
        lines.append(f"Dialogue: 1,{ass_time(i)},{ass_time(i+1)},Caption,,0,0,0,,{tag}{FOCAL}")
    with TemporaryDirectory() as temp:
        a,b=_caption_luma(base+"\n".join(lines)+"\n",len(lines),font,executable("ffmpeg"),Path(temp)/"measure")
    boxes=[_luma_bounds(p,q) for p,q in zip(a,b)]
    if any(not box for box in boxes):
        raise StoryPlanError("A focal-word font could not be measured.")
    return tuple((round(27500/w),round(7600/h),x+w//2-360,y+h//2-230) for x,y,w,h in boxes)


@dataclass(frozen=True)
class PolishTypography:
    picture_sha256: str
    title: str
    cadence_frames: int
    bursts: tuple
    closing: tuple
    scales: tuple
    freeze_layout: bool = False
    continuous: bool = False

    def digest(self,render,approved_titles,title_family,caption_family):
        self.ass(render,approved_titles,title_family,caption_family)
        body=dict(treatment=asdict(self),captions=[asdict(c) for c in render.captions],
                  families=[title_family,caption_family])
        return sha256(json.dumps(body,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

    def ass(self,render,approved_titles,title_family,caption_family):
        if (self.picture_sha256!=render.picture.plan_sha256 or self.title!=TITLE
                or self.title not in approved_titles or title_family!="Georgia" or caption_family!="Segoe UI"):
            raise StoryPlanError("Showcase typography is not bound to this approved picture and title.")
        if any(not c.wide_single_line for c in render.captions):
            raise StoryPlanError("Showcase polish expects measured single-line captions.")
        doc = _caption_document(render.captions,caption_family,freeze=self.freeze_layout)
        if not self.bursts:  # Baseline A/B: same captions, one stable editorial title.
            tag = r"{\an8\pos(360,170)\fnGeorgia\fs56\bord1\shad2}"
            return doc+f"Dialogue: 1,{ass_time(0)},{ass_time(min(36,render.picture.total_frames))},Caption,,0,0,0,,{tag}Little pieces of Paris.\n"
        if self.continuous and self.bursts != ((0,render.picture.total_frames),):
            raise StoryPlanError("Continuous typography must cover the complete film.")
        windows = self.bursts if self.continuous else (*self.bursts,self.closing)
        if (not 5<=self.cadence_frames<=20 or len(self.scales)!=len(STYLES)
                or any(not 0<=a<b<=render.picture.total_frames for a,b in windows)
                or any(a[1]>b[0] for a,b in zip(windows,windows[1:]))):
            raise StoryPlanError("Invalid recurring title windows.")
        events=[]
        for start,end in windows:
            support_y = 288 if self.freeze_layout else 148
            focal_y = 358 if self.freeze_layout else 230
            support = rf"{{\an5\pos(360,{support_y})\fnGeorgia\fs36\bord1\shad2}}Little pieces of"
            events.append(f"Dialogue: 1,{ass_time(start)},{ass_time(end)},Caption,,0,0,0,,{support}")
            step = end-start if not self.continuous and (start,end)==self.closing else self.cadence_frames
            for index,begin in enumerate(range(start,end,step)):
                style=index%len(STYLES)
                family,bold,italic=STYLES[style]
                sx,sy,dx,dy=self.scales[style]
                x,y=360-round(dx*sx/100),focal_y-round(dy*sy/100)
                tag=rf"{{\an5\pos({x},{y})\fn{family}\fs104\b{int(bold)}\i{int(italic)}\fscx{sx}\fscy{sy}\bord1\shad2}}"
                events.append(f"Dialogue: 2,{ass_time(begin)},{ass_time(min(end,begin+step))},Caption,,0,0,0,,{tag}{FOCAL}")
        return doc+"\n".join(events)+"\n"
