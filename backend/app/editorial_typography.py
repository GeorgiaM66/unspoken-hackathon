"""Frame-bound typography over approved picture and unmodified caption cues."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from backend.app.storyplan import StoryPlanError

TITLE_ZONES = {"upper_left": (72, 164, 7), "upper_center": (360, 164, 8)}
TITLE_FONTS = {"Georgia", "Segoe UI"}


def title_lines(text, size):
    """Wrap a compact editorial title at a word boundary."""
    if len(text) * size <= 540:
        return (text,)
    words = text.split()
    splits = [(' '.join(words[:i]), ' '.join(words[i:])) for i in range(1, len(words))]
    if splits:
        lines = min(splits, key=lambda pair: max(map(len, pair)))
        if max(map(len, lines)) * size / 2 <= 540:
            return lines
    raise StoryPlanError("Title exceeds the two-line safe area")


@dataclass(frozen=True)
class EditorialTitle:
    text: str
    start_frame: int
    end_frame: int
    zone: str = "upper_left"
    size: int = 72
    bold: bool = False
    animation: str = "fade"


@dataclass(frozen=True)
class TypographyPlan:
    picture_sha256: str
    titles: tuple[EditorialTitle, ...] = ()
    # Each entry names a cue and exactly one word from its approved text.
    emphasis: tuple[tuple[str, str], ...] = ()
    version: int = 1

    def validate(self, picture, captions, approved_titles):
        if self.version != 1 or self.picture_sha256 != picture.plan_sha256:
            raise StoryPlanError("Typography does not match the reviewed picture timeline")
        end = 0
        for title in self.titles:
            if (not isinstance(title,EditorialTitle) or not isinstance(title.text,str)
                    or title.text not in approved_titles or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .’-]*",title.text)
                    or type(title.start_frame) is not int or type(title.end_frame) is not int
                    or not end <= title.start_frame < title.end_frame <= picture.total_frames
                    or title.zone not in TITLE_ZONES or title.size not in (56,72,80)
                    or type(title.bold) is not bool or title.animation not in ("static","fade","reveal")
                    or (title.animation!="static" and title.end_frame-title.start_frame<16)):
                raise StoryPlanError("Title is unapproved or exceeds timing or safe-area limits")
            title_lines(title.text, title.size)
            end=title.end_frame
        cues={c.cue_id:c for c in captions}
        seen=set()
        for cue_id,word in self.emphasis:
            if (cue_id in seen or cue_id not in cues or not re.fullmatch(r"[A-Za-z]+(?: [A-Za-z]+)?",word)
                    or sum(len(re.findall(r"(?<!\w)"+re.escape(word)+r"(?!\w)",line)) for line in cues[cue_id].lines)!=1):
                raise StoryPlanError("Emphasis must identify one exact word or two-word phrase in an approved caption")
            seen.add(cue_id)

    def digest(self, render, approved_titles, title_family, caption_family):
        # Includes printed words, exact caption clock, caller-approved text and font selection.
        from dataclasses import asdict
        self.validate(render.picture,render.captions,approved_titles)
        body=dict(plan=asdict(self),cues=[{key: value for key, value in asdict(c).items() if key != "wide_single_line"}
                                            for c in render.captions],
                  titles=sorted(approved_titles),font_families=[title_family,caption_family])
        return sha256(json.dumps(body,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()


def reference_opening(profile, text, fps, available_frames):
    """Adapt reviewed abstract cadence to a new title in the existing safe title zone."""
    cadence = profile.get("variation_cadence_seconds")
    if (profile.get("status") != "ready" or profile.get("variation") != "rapid"
            or profile.get("concentration") != "opening" or type(cadence) not in (int, float)
            or not .08 <= cadence <= .65):
        raise StoryPlanError("Reference has insufficient opening typography evidence")
    step = max(5, round(fps * cadence))
    count = min(10, available_frames // step)
    if count < 3:
        raise StoryPlanError("Opening is too short for the reviewed typography cadence")
    treatments = ((72, False), (80, True), (56, False), (72, True))
    return tuple(EditorialTitle(text, i*step, (i+1)*step, "upper_center",
                                *treatments[i % len(treatments)], animation="static") for i in range(count))


def editorial_ass(plan, render, approved_titles, title_family, caption_family):
    """Produce the existing ASS caption track plus validated title events and inline styling."""
    from backend.app.composition_renderer import ass_document, ass_time
    plan.validate(render.picture,render.captions,approved_titles)
    if title_family not in TITLE_FONTS or caption_family not in TITLE_FONTS:
        raise StoryPlanError("Use the reviewed Georgia and Segoe UI font families")
    base=ass_document(render.captions,caption_family)
    header, events = base.split("[Events]",1)
    styled=[]
    for line,cue in zip(events.splitlines()[2:],render.captions,strict=True):
        word=dict(plan.emphasis).get(cue.cue_id)
        if word:
            *head,caption=line.split(",",9)
            caption=re.sub(r"(?<!\w)"+re.escape(word)+r"(?!\w)",lambda m:r"{\b1\1c&HBDE7F5&}"+m[0]+r"{\b0\1c&HFFFFFF&}",caption)
            line=",".join([*head,caption])
        styled.append(line)
    for title in plan.titles:
        x,y,align=TITLE_ZONES[title.zone]
        placement=rf"\pos({x},{y})"
        if title.animation=="reveal":
            placement=rf"\move({x},{y+12},{x},{y},0,240)"
        animation="" if title.animation=="static" else r"\fad(200,200)"
        tags="{"+rf"\an{align}\fn{title_family}\fs{title.size}\b{int(title.bold)}\bord0\shad2"+placement+animation+"}"
        displayed = r"\N".join(title_lines(title.text, title.size))
        styled.append(f"Dialogue: 1,{ass_time(title.start_frame)},{ass_time(title.end_frame)},Caption,,0,0,0,,{tags}{displayed}")
    return header+"[Events]\n"+events.splitlines()[1]+"\n"+"\n".join(styled)+"\n"
