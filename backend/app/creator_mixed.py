"""Bounded mixed-media Creator intake and approval adapter for the existing worker."""
from contextlib import closing, contextmanager
from dataclasses import replace
from fractions import Fraction
from hashlib import sha256
from io import BytesIO
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
from time import monotonic
import subprocess
import sys
import unicodedata
from array import array
from tempfile import TemporaryDirectory
import wave

from backend.app.caption_layout import CLOSING_PUNCTUATION, SAFE_WIDTH, caption_font_metrics, make_measure
from backend.app.composition import (CUE_LINE_CHARS, SAMPLE_RATE, CompositionContext, build_cues,
                                     pause_aware_cue_frames, sample_to_frame, speech_intervals, wrap_cue_text)
from backend.app.composition_adapter import CaptionEvent, CompositionRender, RenderInstructions, RenderShot, photo_orientation
from backend.app.composition_renderer import (CAPTION_FONT_SIZE, measure_caption_bounds, render_composition,
                                              validate_composition_output)
from backend.app.creator_reference import inspect_video
from backend.app.narration_intake import normalize_audio
from backend.app.creator_music_analysis import MAX_SECONDS as MAX_SOUNDTRACK_SECONDS
from backend.app.story_creation import ProjectNotFound, StaleRevision, canonical, location_compatibility, checked_text
from backend.app.story_photos import checked_uploads
from backend.app.story_render import digest, local_tool
from backend.app.tts import CREATOR_SPEECH_VOICES
from backend.app.storyplan import Asset, AssetManifest, EvidenceRecord, StoryPlan, StoryPlanError

MAX_ASSETS = 25
MAX_PHOTO_BYTES = 25_000_000
MAX_VIDEO_BYTES = 200_000_000
MAX_VIDEO_SECONDS = 60
TOTAL_BYTES = 1_000_000_000
CHUNK_BYTES = 1024 * 1024
FRAMES = 450
MODE = "mixed_no_voice"
MAX_FILM_FRAMES = 60 * 30
STILL_HOLD_FRAMES = 6 * 30
SYSTEM_FONTS = Path(os.environ.get("WINDIR", "")) / "Fonts"
CAPTION_FONT = Path(os.environ.get("UNSPOKEN_CAPTION_FONT", str(SYSTEM_FONTS / "segoeui.ttf")))
CJK = r"[\u3040-\u30ff\u3400-\u9fff]"


def voice_level(pcm, volume):
    if volume == 100:
        return pcm
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    scaled = array("h", (round(sample * volume / 100) for sample in samples))
    if sys.byteorder != "little":
        scaled.byteswap()
    return scaled.tobytes()


def reading_frames(lines, *, aligned=False):
    text = " ".join(lines)
    cjk = len(re.findall(CJK, text))
    words = len(re.findall(r"[^\W\d_]+(?:[’'-][^\W\d_]+)*|\d+", re.sub(CJK, " ", text)))
    return max(24, 10 * words + 5 * cjk) if aligned else max(36, 12 * words + 6 * cjk)


def _ordinary_caption_lines(text, measure):
    """Retain the accepted word wrapping for ordinary captions."""
    line_start = 0
    lines = []
    end = 0
    for match in re.finditer(r"[\u3040-\u30ff\u3400-\u9fff]|[^\s\u3040-\u30ff\u3400-\u9fff]+", text):
        word = match.group()
        if len(word) > CUE_LINE_CHARS or measure(word, CAPTION_FONT_SIZE) > SAFE_WIDTH:
            return None
        candidate = text[line_start:match.end()].lstrip()
        if len(candidate) > CUE_LINE_CHARS or measure(candidate, CAPTION_FONT_SIZE) > SAFE_WIDTH:
            if not _safe_caption_break(text, match.start()):
                return None
            lines.append(text[line_start:end].strip())
            line_start = match.start()
        end = match.end()
    if text[line_start:end].strip():
        lines.append(text[line_start:end].strip())
    return lines


def _safe_caption_break(text, index):
    """Break only before a simple base or whitespace. Keep complex clusters together."""
    previous, following = text[index - 1], text[index]
    if previous.isspace() or following.isspace():
        return True
    if unicodedata.category(previous) == "Cf" or unicodedata.combining(previous) == 9:
        return False
    return (following.isascii() or unicodedata.name(following, "").startswith("LATIN ")
            or bool(re.fullmatch(CJK, following)))


def _adaptive_caption_lines(text, fits, limit, *, forced=False):
    lines = []
    start = 0
    while start < len(text):
        ends = [
            end for end in range(start + 1, min(len(text), start + limit) + 1)
            if fits(text[start:end].rstrip())
            and (end == len(text) or (
                _safe_caption_break(text, end)
                and (forced or text[end].isspace() or text[end - 1] in ".!?;:,/=&"
                     or re.fullmatch(CJK, text[end]))
            ))
        ]
        if not ends:
            return None
        natural = [end for end in ends if end == len(text) or text[end].isspace()
                   or text[end - 1] in ".!?;:,/=&" or re.fullmatch(CJK, text[end])]
        word_safe = [end for end in ends if end == len(text) or text[end] not in CLOSING_PUNCTUATION]
        end = (natural or word_safe or ends)[-1]
        lines.append(text[start:end].rstrip())
        start = end
        while start < len(text) and text[start].isspace():
            start += 1
    return lines


def mixed_caption_event(row):
    cue, start, end, lines, *size = row
    return CaptionEvent(cue, start, end, tuple(lines), font_size=size[0] if size else None)


def silent_caption_track(texts):
    """Lay out approved text and allocate sequential reading time."""
    from backend.app.caption_layout import CLOSING_PUNCTUATION, SAFE_WIDTH, make_measure
    measure = make_measure(CAPTION_FONT)
    events = []
    cursor = 0
    for scene, text in enumerate(texts, 1):
        text = " ".join(text.split())
        lines = _ordinary_caption_lines(text, measure)
        adaptive = lines is None
        size = CAPTION_FONT_SIZE
        if adaptive:
            for size in (CAPTION_FONT_SIZE, 40, 36, 32):
                limit = CUE_LINE_CHARS if size == CAPTION_FONT_SIZE else 32
                lines = _adaptive_caption_lines(text, lambda line: bool(line) and measure(line, size) <= SAFE_WIDTH, limit)
                if lines:
                    break
            if not lines:
                lines = _adaptive_caption_lines(
                    text, lambda line: bool(line) and measure(line, size) <= SAFE_WIDTH, limit, forced=True)
        if not lines:
            raise StoryPlanError(f"Scene {scene} cannot fit in readable captions. Review its wording or split it into shorter phrases.")
        if "".join("".join(lines).split()) != "".join(text.split()):
            raise StoryPlanError(f"Scene {scene} caption formatting would change approved wording.")
        for index in range(0, len(lines), 2):
            pair = lines[index:index + 2]
            frames = reading_frames(pair)
            if adaptive:
                frames = max(frames, 2 * sum(len(line) for line in pair))
            row = [f"scene-{scene}-cue-{index // 2 + 1}", cursor, cursor + frames, pair]
            if size != CAPTION_FONT_SIZE:
                row.append(size)
            try:
                mixed_caption_event(row)
            except StoryPlanError:
                raise StoryPlanError(f"Scene {scene} contains unsupported caption characters. Review its wording.") from None
            events.append(row)
            cursor += frames
    return events, cursor


def aligned_caption_track(context, timing, frames, *, check_readability=False):
    cues = build_cues(context)
    claims = {claim.claim_id: claim.text for _, claim in context.claims()}
    ranges = [(cid, lo, hi, tuple((c.cue_id, c.char_start, c.char_end) for c in cues if c.claim_id == cid))
              for cid, lo, hi in timing.spans]
    times, _ = pause_aware_cue_frames(ranges, timing.silences, min(frames, (context.audio_samples + 1599) // 1600))
    track = []
    for cue in cues:
        lines = wrap_cue_text(claims[cue.claim_id][cue.char_start:cue.char_end])
        if not lines:
            raise StoryPlanError("A narration cue does not fit the portrait frame. Review the script and recording.")
        event = CaptionEvent(cue.cue_id, *times[cue.cue_id], tuple(lines))
        if check_readability and event.frames < reading_frames(lines, aligned=True):
            raise StoryPlanError(f"Narration cue {event.cue_id} moves too quickly to read. Review the timing or use a naturally paced recording.")
        track.append([event.cue_id, event.start_frame, event.end_frame, lines])
    return track


def phrase_caption_ranges(text):
    """Choose word-safe breaks, preferring sentence and clause boundaries."""
    words=list(re.finditer(r"\S+",text))
    weak_end={"a","an","the","to","of","with","on","in","by","for","my","his","their","he","she","they","i",
              "got","get","was","were","is","are","so","and","but","how","very","really","not"}
    weak_start={"of","to","with","on","in","by","for","it","him","her","them"}
    best={len(words):(0,[])}
    for start in reversed(range(len(words))):
        lo=words[start].start()
        for end in range(start+1,len(words)+1):
            hi=words[end-1].end()
            if hi-lo>2*CUE_LINE_CHARS+1:
                break
            excerpt=text[lo:hi]
            if end not in best or not (lines:=wrap_cue_text(excerpt)):
                continue
            previous=words[end-1].group().lower().strip(".,;:?!")
            following=words[end].group().lower().strip(".,;:?!") if end<len(words) else ""
            if excerpt[-1] in ".!?" or end==len(words):
                cut=0
            elif excerpt[-1] in ",;:":
                cut=2
            else:
                cut=12+16*(previous in weak_end or previous.endswith("ly"))+10*(following in weak_start)
            if len(lines)==2:
                options=[]
                for pos in range(start+1,end):
                    first=text[lo:words[pos-1].end()]
                    second=text[words[pos].start():hi]
                    if len(first)<=CUE_LINE_CHARS and len(second)<=CUE_LINE_CHARS:
                        last=words[pos-1].group().lower().strip(".,;:?!")
                        penalty=3 if last in {"got","get","was","were","is","are","to"} else int(last in weak_end or last.endswith("ly"))
                        if first[-1] in ".!?,;:":
                            penalty=-1
                        options.append((penalty,max(len(first),len(second)),first,second))
                if options:
                    _,_,first,second=min(options)
                    lines=(first,second)
            orphan=8 if end-start<=2 and excerpt[-1] not in ".!?" else 0
            score=8+cut+orphan+best[end][0]
            if start not in best or score<best[start][0]:
                best[start]=(score,[(lo,hi,lines),*best[end][1]])
    if 0 not in best:
        raise StoryPlanError("A narration phrase cannot fit the portrait caption.")
    return best[0][1]


def phrase_caption_track(context, timing, frames):
    claims={claim.claim_id:claim.text for _,claim in context.claims()}
    layouts={}
    ranges=[]
    for cid,lo,hi in timing.spans:
        entries=[(f"{cid}-cue-{index}",start,end,lines)
                 for index,(start,end,lines) in enumerate(phrase_caption_ranges(claims[cid]),1)]
        layouts[cid]=entries
        ranges.append((cid,lo,hi,tuple((key,start,end) for key,start,end,_ in entries)))
    times,windows=pause_aware_cue_frames(ranges,timing.silences,frames)
    try:
        events=[]
        for cid,_,_,_ in ranges:
            entries=layouts[cid]
            lo,hi,_=windows[cid]
            floors=[reading_frames(lines,aligned=True) for _,_,_,lines in entries]
            if sum(floors)>hi-lo:
                raise StoryPlanError(f"Narration phrase group {cid} needs more reading time. Review its timing.")
            preferred=[times[key][0] for key,_,_,_ in entries]
            latest=[0]*len(entries)
            limit=hi
            for index in reversed(range(len(entries))):
                latest[index]=min(limit-floors[index],preferred[index]+18)
                limit=latest[index]
            starts=[]
            earliest=lo
            for index,(key,_,_,_) in enumerate(entries):
                start=max(earliest,min(preferred[index],latest[index]))
                if start>latest[index] or abs(start-preferred[index])>18:
                    raise StoryPlanError(f"Narration cue {key} needs an explicit spoken-sync timing review.")
                starts.append(start)
                earliest=start+floors[index]
            for index,(key,_,_,lines) in enumerate(entries):
                start=starts[index]
                end_limit=starts[index+1] if index+1<len(entries) else hi
                end=min(end_limit,max(start+floors[index],times[key][1]))
                event=CaptionEvent(key,start,end,tuple(lines))
                events.append([event.cue_id,event.start_frame,event.end_frame,list(event.lines)])
        return events
    except StoryPlanError:
        # Adjacent phrases can borrow a small amount of display time across a claim
        # boundary. Keep the existing reading floors and estimated sync tolerance.
        entries = [(key, lines, windows[cid][1], None) for cid, _, _, _ in ranges
                   for key, _, _, lines in layouts[cid]]
        return _schedule_shared_captions(entries, {key: value[0] for key,value in times.items()}, frames)


def _schedule_shared_captions(entries, estimates, frames):
    floors = [reading_frames(lines, aligned=True) for _,lines,_,_ in entries]
    latest = [0] * len(entries)
    end_limit = frames
    for index in reversed(range(len(entries))):
        key, _, claim_end, _ = entries[index]
        latest[index] = min(end_limit-floors[index], claim_end+18-floors[index], estimates[key]+18)
        end_limit = latest[index]
    events = []
    cursor = 0
    for (key,lines,_,size), minimum, limit in zip(entries,floors,latest):
        preferred = estimates[key]
        start = max(cursor,min(preferred,limit),preferred-18)
        if start > limit:
            raise StoryPlanError("Readable caption timing cannot fit close enough to this recording.")
        cursor = start + minimum
        event = CaptionEvent(key,start,cursor,tuple(lines),font_size=size)
        row = [event.cue_id,event.start_frame,event.end_frame,list(event.lines)]
        if size is not None:
            row.append(size)
        events.append(row)
    return events


def _onset_caption_track(context, timing, frames):
    """Try bounded regrouping, using acoustic claim onsets and estimated interior words."""
    claims = {claim.claim_id:claim.text for _,claim in context.claims()}
    layouts = {cid:[(lo,hi,lines,None) for lo,hi,lines in phrase_caption_ranges(claims[cid])]
               for cid,_,_ in timing.spans}
    original_ranges = [(cid,lo,hi,tuple((f"{cid}-cue-{i}",left,right)
                       for i,(left,right,_,_) in enumerate(layouts[cid],1)))
                       for cid,lo,hi in timing.spans]
    original, windows = pause_aware_cue_frames(original_ranges,timing.silences,frames)
    measure = make_measure(CAPTION_FONT)
    layouts_to_try = [layouts]
    for cid,_,_ in reversed(timing.spans):
        if len(layouts[cid]) < 2:
            continue
        text = claims[cid]
        for size in (40,36,32):
            pairs = [(text[:gap.start()],text[gap.end():]) for gap in re.finditer(r"\s+",text)]
            fitting = [pair for pair in pairs if all(0<len(line)<=32 and measure(line,size)<=SAFE_WIDTH for line in pair)]
            if fitting:
                lines = min(fitting,key=lambda pair:max(measure(line,size) for line in pair))
                layouts_to_try.append({**layouts,cid:[(0,len(text),lines,size)]})
        if len(layouts_to_try) >= 8:
            break

    for layout in layouts_to_try[:8]:
        entries, estimates, provenance = [], {}, []
        for index,(cid,lo,hi) in enumerate(timing.spans):
            first, next_onset, _ = windows[cid]
            end = next_onset
            if index == len(timing.spans)-1:
                end = sample_to_frame(speech_intervals(lo,hi,timing.silences)[-1][1])
            if end <= first:
                raise StoryPlanError("Caption fallback needs a measured speech window.")
            words = list(re.finditer(r"\S+",claims[cid]))
            for number,(left,right,lines,size) in enumerate(layout[cid],1):
                key = f"{cid}-cue-{number}"
                preceding = sum(word.end() <= left for word in words)
                estimates[key] = first + (end-first)*preceding//len(words)
                entries.append((key,lines,next_onset,size))
                provenance.append(dict(cue=key,characters=[left,right],window_frames=[first,end],estimate_frame=estimates[key]))
        try:
            track = _schedule_shared_captions(entries,estimates,frames)
            expected = " ".join(" ".join(claims[cid].split()) for cid,_,_ in timing.spans)
            spoken = " ".join(line for row in track for line in row[3])
            if " ".join(spoken.split()) != expected:
                raise StoryPlanError("Caption fallback would change the approved wording.")
            check_mixed_caption_bounds(track)
            return track, dict(primary_cue_frames={key:list(value) for key,value in original.items()},
                               revised_estimates=provenance)
        except StoryPlanError:
            continue
    raise StoryPlanError("Readable caption timing cannot fit close enough to this recording.")


def automatic_caption_timing(result, context, *, measure_layout=False):
    """Prefer stable pauses and conservative progression estimates, then test phrase timing."""
    from itertools import product
    from backend.app.alignment import alignment_silences, claim_sample_spans, reviewed_alignment_hash, validate_timing
    from backend.app.composition import ReviewedAlignmentEvidence

    spans=claim_sample_spans(result,context)
    silences=alignment_silences(result)
    options=[]
    alternatives=0
    for boundary in result.boundaries:
        estimated=boundary.estimated_sample
        candidate=boundary.candidate_sample
        eligible=(candidate is not None and boundary.threshold_stable
                  and abs(candidate-estimated)<=SAMPLE_RATE)
        if not eligible or candidate==estimated:
            options.append((estimated,))
            continue
        pair=(candidate,estimated) if boundary.status=="silence_suggested" else (estimated,candidate)
        options.append(pair if alternatives<8 else pair[:1])
        alternatives+=1
    frames=min(MAX_FILM_FRAMES,(context.audio_samples+1599)//1600+18)
    preferred=tuple(row[0] for row in options)
    ranked=sorted(product(*options),key=lambda choices: (
        sum(a!=b for a,b in zip(choices,preferred)),
        sum(abs(choice-b.estimated_sample) for choice,b in zip(choices,result.boundaries)),
    ))
    def trial(choices, fallback):
        edges=(0,*choices,context.audio_samples)
        proposed=tuple((span[0],start,end) for span,start,end in zip(spans,edges[:-1],edges[1:]))
        decisions=[dict(after_claim_id=b.after_claim_id,sample=choice,
                        basis=("pause_suggestion" if b.status=="silence_suggested" else "alternate_pause")
                              if choice==b.candidate_sample and choice!=b.estimated_sample else "progression_estimate",
                        original_status=b.status,reasons=list(b.reasons))
                   for b,choice in zip(result.boundaries,choices)]
        automatic=dict(method="automatic_onset_fallback_v1" if fallback else "automatic_phrase_v1",decisions=decisions)
        timing=ReviewedAlignmentEvidence(reviewed_alignment_hash(result),validate_timing(proposed,context.audio_samples),silences)
        if fallback:
            _, automatic["cue_estimate_evidence"] = _onset_caption_track(context,timing,frames)
        else:
            track=phrase_caption_track(context,timing,frames)
            if measure_layout:
                check_mixed_caption_bounds(track)
        identity=digest(dict(alignment=reviewed_alignment_hash(result),automatic=automatic))
        return automatic,replace(timing,alignment_sha256=identity)

    for fallback, choices_list in ((False,ranked),(True,ranked[:8])):
        for choices in choices_list:
            try:
                return trial(choices,fallback)
            except StoryPlanError:
                continue
    raise StoryPlanError("We could not fit readable captions close enough to the spoken phrases. Review the recording and adjust timing in Advanced timing settings.")


def check_mixed_caption_bounds(track):
    if not track:
        return
    from backend.app.caption_layout import caption_font_metrics
    metrics = caption_font_metrics(CAPTION_FONT)
    if metrics is None:
        raise StoryPlanError("The local portrait caption font is unavailable or unreadable.")
    for cue in track:
        if any(metrics.advance(ord(ch)) is None for line in cue[3] for ch in line):
            label = "Scene " + cue[0].split("-")[1] if cue[0].startswith("scene-") else f"Narration cue {cue[0]}"
            raise StoryPlanError(f"{label} contains characters the current caption font cannot display. Use supported wording.")
    try:
        with TemporaryDirectory() as work:
            bounds = measure_caption_bounds([cue[3] for cue in track], CAPTION_FONT, Path(work) / "bounds",
                                            creator_style=True, sizes=[cue[4] if len(cue) == 5 else None for cue in track])
    except (OSError, ValueError):
        raise StoryPlanError("The local caption check needs FFmpeg on the Creator service PATH.") from None
    for cue, box in zip(track, bounds):
        if not box or box[0] < 40 or box[0]+box[2] > 680 or box[1] < 900 or box[1]+box[3] > 1200:
            label = "Scene " + cue[0].split("-")[1] if cue[0].startswith("scene-") else f"Narration cue {cue[0]}"
            raise StoryPlanError(f"{label} has a caption outside the portrait safe area. Review its wording.")


class MixedCreator:
    def __init__(self, projects, music, references, narrations, legacy=None):
        self.projects,self.music,self.references,self.legacy=projects,music,references,legacy
        self.narrations=narrations
        narrations.mixed_context=self.narration_context
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS creator_mixed_sources (
                project TEXT, id TEXT, body TEXT, raw BLOB, preview BLOB, PRIMARY KEY(project,id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS creator_mixed_blobs (
                project TEXT NOT NULL, id TEXT NOT NULL, raw BLOB NOT NULL, PRIMARY KEY(project,id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS creator_mixed_evidence (
                project TEXT, revision INTEGER, asset TEXT, body TEXT, PRIMARY KEY(project,revision,asset))""")
            db.execute("""CREATE TABLE IF NOT EXISTS creator_mixed_film_settings (
                project TEXT PRIMARY KEY, approval TEXT NOT NULL, duration_limit TEXT NOT NULL,
                voice_mode TEXT NOT NULL, transitions INTEGER NOT NULL DEFAULT 0)""")
            if "transitions" not in {row[1] for row in db.execute("PRAGMA table_info(creator_mixed_film_settings)")}:
                db.execute("ALTER TABLE creator_mixed_film_settings ADD COLUMN transitions INTEGER NOT NULL DEFAULT 0")
            if "editing" not in {row[1] for row in db.execute("PRAGMA table_info(creator_mixed_film_settings)")}:
                db.execute("""ALTER TABLE creator_mixed_film_settings ADD COLUMN editing TEXT NOT NULL DEFAULT '{}'""")
            db.execute("""CREATE TABLE IF NOT EXISTS creator_mixed_heads (
                project TEXT PRIMARY KEY, version INTEGER NOT NULL, reviewed TEXT)""")

            db.execute("""CREATE TABLE IF NOT EXISTS creator_mixed_excluded (
                project TEXT NOT NULL, asset TEXT NOT NULL, PRIMARY KEY(project,asset))""")

    @staticmethod
    def _selected(db,pid,assets):
        excluded={row[0] for row in db.execute("SELECT asset FROM creator_mixed_excluded WHERE project=?",(pid,))}
        return [asset for asset in assets if asset["asset_id"] not in excluded]

    def select_media(self,pid,revision,version,selected):
        if not isinstance(selected,list) or len(selected)>25 or any(not isinstance(a,str) for a in selected):
            raise StoryPlanError("Choose photos and videos from this project.")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._project(db,pid)["revision"]!=revision or self._state(db,pid)[0]!=version:
                raise StaleRevision
            assets=self._assets(db,pid)
            ids={a["asset_id"] for a in assets}
            if set(selected)-ids:
                raise StaleRevision
            if set(selected)!={a["asset_id"] for a in self._selected(db,pid,assets)}:
                db.execute("DELETE FROM creator_mixed_excluded WHERE project=?",(pid,))
                db.executemany("INSERT INTO creator_mixed_excluded VALUES (?,?)",((pid,a) for a in ids-set(selected)))
                self._head(db,pid,version)
        return self.get(pid)

    def connect(self):
        return sqlite3.connect(self.projects.database)

    @staticmethod
    def _project(db,pid):
        row=db.execute("""SELECT body FROM projects LEFT JOIN project_details ON id=project_id
                            WHERE id=? AND COALESCE(deleted,0)=0""",(pid,)).fetchone()
        if not row:
            raise ProjectNotFound
        return json.loads(row[0])

    @staticmethod
    def _state(db,pid):
        row=db.execute("SELECT version,reviewed FROM creator_mixed_heads WHERE project=?",(pid,)).fetchone()
        return row or (0,None)

    @staticmethod
    def _assets(db,pid):
        return [json.loads(row[0]) for row in db.execute(
            "SELECT body FROM creator_mixed_sources WHERE project=? ORDER BY rowid",(pid,))]

    @staticmethod
    def _head(db,pid,version,approved=None):
        db.execute("INSERT OR REPLACE INTO creator_mixed_heads VALUES (?,?,?)",(pid,version,approved))

    def get(self,pid):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            project=self._project(db,pid)
            version,approved=self._state(db,pid)
            current=None
            if approved:
                try:
                    record=self.current(db,project,approved)
                    current=record["approval_sha256"]
                except (StaleRevision,StoryPlanError):
                    pass
            settings = db.execute("SELECT duration_limit,voice_mode,transitions,editing FROM creator_mixed_film_settings WHERE project=?",
                                  (pid,)).fetchone()
            history=self._history(db,pid)
            assets=self._assets(db,pid)
            latest=self._rendered_contract(db,pid,history[0]["job_id"]) if history else None
            analysed=self._evidence(db,project,assets,include_withdrawn=True)
            withdrawn=[key for key,row in analysed.items() if row.get("withdrawn")]
            failed=set()
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='creator_provider_attempts'").fetchone():
                pool=digest(assets)
                for (raw,) in db.execute("""SELECT contract FROM creator_provider_attempts WHERE project=?
                    AND revision=? AND operation LIKE 'vision-batch-%' AND status='failed'""",
                    (pid,project["revision"])):
                    limits=json.loads(raw)["limits"]
                    if limits.get("pool")==pool:
                        failed.update(limits["assets"])
            return dict(version=version,revision=project["revision"],assets=assets,
                        selected_asset_ids=[a["asset_id"] for a in self._selected(db,pid,assets)],
                        used_asset_ids=sorted({shot[0] for shot in latest["shots"]}) if latest else [],
                        approval=current,duration_limit=settings[0] if settings else None,
                        editing=json.loads(settings[3]) if settings else {},
                        duration_frames=record["frames"] if current else None, transitions=bool(settings[2]) if settings else None,voiceover=bool(record.get("narration")) if current else None,
                        voice_mode=settings[1] if settings else (record.get("narration") or {}).get("mode") if current else None,
                        analysed_asset_ids=list(analysed), withdrawn_observation_ids=withdrawn,
                        failed_analysis_asset_ids=sorted(failed-set(analysed)),history=[j for j in history if j["approval"]!=current],
                        film_history=self._film_history(db,pid,history),
                        current_film=next((j["job_id"] for j in history if j["approval"]==current),None))

    @staticmethod
    def _history(db,pid):
        rows=db.execute("""SELECT id,sha256,revision,snapshot FROM creator_render_jobs
            WHERE project=? AND state='succeeded' ORDER BY rowid DESC""",(pid,))
        return [dict(job_id=jid,sha256=checksum,revision=revision,approval=contract["approval_sha256"])
                for jid,checksum,revision,snapshot in rows
                if (contract:=json.loads(snapshot).get("advanced_render") or {}).get("voiceover")==MODE]

    def _film_history(self,db,pid,history):
        if not history:
            return []
        versions={jid:number for number,jid in enumerate((
            jid for jid,snapshot in db.execute("""SELECT id,snapshot FROM creator_render_jobs
                WHERE project=? AND state IN ('succeeded','deleted') ORDER BY rowid""",(pid,))
            if (json.loads(snapshot).get("advanced_render") or {}).get("voiceover")==MODE
        ),1)}
        dates=dict(db.execute("""SELECT job,completed_at FROM creator_render_dates
            JOIN creator_render_jobs ON id=job WHERE project=?""",(pid,))) if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='creator_render_dates'").fetchone() else {}
        names={}
        for (raw,) in db.execute("SELECT body FROM creator_music_records WHERE project=? ORDER BY seq",(pid,)):
            choice=json.loads(raw)
            if choice and choice.get("name"):
                names[choice["content_sha256"]]=choice["name"]
        latest_audio=self.narrations.get(pid).get("audio") if self.narrations else None
        result=[]
        previous=None
        for row in reversed(history):
            job=row["job_id"]
            contract=self._rendered_contract(db,pid,job)
            music=contract.get("music")
            voice=contract.get("narration")
            soundtrack=names.get(music.get("content_sha256")) if music else None
            voiceover="No voiceover"
            if voice:
                voiceover="AI Voice" if voice.get("mode")=="ai_voice" else "My Voice"
                if voice.get("audio") and latest_audio and latest_audio.get("sha256")==voice["audio"]:
                    name=(latest_audio.get("generation") or {}).get("voice")
                    if name:
                        voiceover=name.capitalize()
            changes=[]
            if previous:
                music_key=lambda c: ((c.get("music") or {}).get("content_sha256"),(c.get("music") or {}).get("excerpt_start",0))
                if music_key(previous)!=music_key(contract):
                    changes.append("Soundtrack changed")
                if previous.get("shots")!=contract.get("shots") or previous.get("transitions",[])!=contract.get("transitions",[]):
                    changes.append("Visuals updated")
                mix=lambda c: (c.get("music_volume",100),c.get("narrated_music_gain_db",-12),c.get("voice_volume",100))
                if music_key(previous)==music_key(contract) and music and mix(previous)!=mix(contract):
                    changes.append("Sound balance adjusted")
                if previous.get("narration")!=voice:
                    changes.append("Voiceover changed")
            if previous and previous.get("caption_track")!=contract.get("caption_track") and voice and latest_audio and (
                    voice.get("audio")==latest_audio["sha256"] and
                    (previous.get("narration") or {}).get("audio")==voice["audio"]):
                changes=[label for label in changes if label!="Voiceover changed"]+["Caption timing adjusted"]
            result.append(dict(job_id=job,version=versions[job],created_at=dates.get(job),frames=contract.get("frames"),
                               rendered_alignment=(voice or {}).get("alignment"),
                               can_edit_timing=bool(voice and latest_audio and voice.get("audio")==latest_audio["sha256"]
                                   and contract["revision"]==self._project(db,pid)["revision"] and contract.get("caption_track")),
                               soundtrack=soundtrack or ("Soundtrack name unavailable" if music else "No soundtrack"),
                               voiceover=voiceover,changes=changes))
            previous=contract
        return list(reversed(result))

    def delete_film(self,jobs,pid,jid):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._project(db,pid)
            row=db.execute("""SELECT state,snapshot FROM creator_render_jobs
                WHERE project=? AND id=? AND state IN ('succeeded','deleted')""",(pid,jid)).fetchone()
            if not row or (json.loads(row[1]).get("advanced_render") or {}).get("voiceover")!=MODE:
                raise ProjectNotFound
            if db.execute("""SELECT 1 FROM creator_render_jobs WHERE project=?
                AND state IN ('queued','running','verifying')""",(pid,)).fetchone():
                raise StoryPlanError("Wait for the current film to finish before deleting a version.")
            db.execute("UPDATE creator_render_jobs SET state='deleted',sha256=NULL WHERE id=?",(jid,))
        # Thumbnails are generated from the verified MP4 on demand.
        artifact=jobs.root/pid/f"{jid}.mp4"
        try:
            if artifact.parent.resolve()!=jobs.root.resolve()/pid:
                raise OSError("Unexpected artifact directory")
            artifact.unlink(missing_ok=True)
        except OSError:
            raise StoryPlanError("Film removed from playback. Try Delete version again to finish removing its file.") from None
        return self.get(pid)

    def film_thumbnail(self,jobs,pid,jid):
        raw=self.historical(jobs,pid,jid)
        from backend.app.renderer import executable
        try:
            result=subprocess.run([executable("ffmpeg"),"-v","error","-f","mov","-i","pipe:0",
                "-map","0:v:0","-frames:v","1","-vf","scale=144:256:force_original_aspect_ratio=decrease,pad=144:256:(ow-iw)/2:(oh-ih)/2",
                "-f","image2pipe","-c:v","mjpeg","pipe:1"],input=raw,capture_output=True,timeout=15,check=True)
        except (ValueError,OSError,subprocess.SubprocessError):
            raise ProjectNotFound from None
        if not result.stdout.startswith(b"\xff\xd8"):
            raise ProjectNotFound
        return result.stdout

    @staticmethod
    def _rendered_contract(db,pid,jid,*,include_deleted=False):
        row=db.execute("""SELECT snapshot FROM creator_render_jobs WHERE project=? AND id=?
            AND (state='succeeded' OR (? AND state='deleted'))""",(pid,jid,include_deleted)).fetchone()
        contract=json.loads(row[0]).get("advanced_render") if row else None
        if not contract or contract.get("voiceover")!=MODE:
            raise ProjectNotFound
        return contract

    def rendered_shots(self,jobs,pid,jid):
        self.historical(jobs,pid,jid)
        with closing(self.connect()) as db:
            contract=self._rendered_contract(db,pid,jid)
        assets={asset["asset_id"]:asset for asset in contract["assets"]}
        cursor=0
        shots=[]
        for asset,frames,start in contract["shots"]:
            phrases=[" ".join(lines) for _,a,b,lines,*_size in contract.get("caption_track") or () if a<cursor+frames and b>cursor]
            shots.append(dict(asset_id=asset,kind=assets[asset]["kind"],frames=frames,at=cursor,source_start=start,
                              context=" ".join(phrases)))
            cursor+=frames
        music=contract.get("music")
        name=None
        if music:
            with closing(self.connect()) as db:
                rows=db.execute("SELECT body FROM creator_music_records WHERE project=? ORDER BY seq DESC",(pid,))
                for (body,) in rows:
                    choice=json.loads(body)
                    if choice and choice.get("content_sha256")==music["content_sha256"]:
                        name=choice.get("name")
                        break
        voice=contract.get("narration")
        identity="No voiceover"
        if voice:
            identity="My Voice" if voice["mode"]=="my_voice" else "AI Voice"
            if voice["mode"]=="ai_voice":
                recording=self.narrations.get(pid).get("audio")
                if recording and recording.get("sha256")==voice["audio"]:
                    label=(recording.get("generation") or {}).get("voice")
                    if label:
                        identity=label.capitalize()
        return dict(shots=shots, soundtrack=(name or "Selected soundtrack") if music else None,
                    voiceover=identity, music_volume=contract.get("music_volume",100),
                    ai_voice=bool(voice and voice["mode"]=="ai_voice"), has_voice=bool(voice),
                    voice_volume=contract.get("voice_volume",100),
                    legacy_music_level=bool(voice and music and contract.get("narrated_music_gain_db",-12)!=-28))

    def historical_voice(self, pid, jid):
        with closing(self.connect()) as db:
            self._project(db,pid)
            contract=self._rendered_contract(db,pid,jid)
            voice=contract.get("narration")
            if not voice or voice["mode"] not in ("ai_voice","my_voice"):
                raise ProjectNotFound
            row=db.execute("SELECT body FROM creator_narration_records WHERE project=? AND kind='audio' AND sha=?",
                           (pid,voice["audio"])).fetchone()
            if not row:
                raise ProjectNotFound
            recording=json.loads(row[0])
            origins = ("authorized_ai_voice",) if voice["mode"]=="ai_voice" else ("user_authorized_local_wav","user_authorized_recording")
            if recording.get("origin") not in origins or recording.get("wav_sha256")!=voice.get("wav"):
                raise ProjectNotFound
            return self.narrations._wav(pid,recording)

    def historical(self, jobs, pid, jid):
        with closing(self.connect()) as db:
            self._project(db,pid)
            record=next((row for row in self._history(db,pid) if row["job_id"]==jid),None)
        if not record:
            raise ProjectNotFound
        try:
            raw=(jobs.root/pid/f"{jid}.mp4").read_bytes()
        except OSError:
            raise ProjectNotFound from None
        if sha256(raw).hexdigest()!=record["sha256"]:
            raise ProjectNotFound
        return raw

    def preview(self,pid,asset):
        with closing(self.connect()) as db:
            self._project(db,pid)
            row=db.execute("SELECT preview FROM creator_mixed_sources WHERE project=? AND id=?",(pid,asset)).fetchone()
            if not row:
                raise ProjectNotFound
            return row[0]

    def _source(self, db, pid, asset):
        row = db.execute("SELECT rowid,body FROM creator_mixed_sources WHERE project=? AND id=?",
                         (pid, asset)).fetchone()
        if not row:
            raise ProjectNotFound
        return row[0], json.loads(row[1])

    def _open_source(self,db,pid,asset,legacy_rowid):
        row=db.execute("SELECT rowid FROM creator_mixed_blobs WHERE project=? AND id=?",(pid,asset)).fetchone()
        return db.blobopen("creator_mixed_blobs" if row else "creator_mixed_sources","raw",
                           row[0] if row else legacy_rowid,readonly=True)

    @contextmanager
    def clip(self,pid,asset):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            self._project(db,pid)
            rowid, item = self._source(db,pid,asset)
            if item["kind"] != "video":
                raise ProjectNotFound
            with self._open_source(db,pid,asset,rowid) as source:
                checksum=sha256()
                while block := source.read(CHUNK_BYTES):
                    checksum.update(block)
                if checksum.hexdigest()!=item["sha256"]:
                    raise ProjectNotFound
                source.seek(0)
                yield source, len(source), "video/quicktime" if item["suffix"]==".mov" else "video/mp4"

    def _copy_source(self,db,pid,asset,path):
        rowid,_ = self._source(db,pid,asset["asset_id"])
        checksum=sha256()
        with self._open_source(db,pid,asset["asset_id"],rowid) as source, path.open("wb") as target:
            while block := source.read(CHUNK_BYTES):
                checksum.update(block)
                target.write(block)
        if checksum.hexdigest()!=asset["sha256"]:
            raise StoryPlanError("Original media no longer matches its saved checksum.")

    def _check_upload(self,db,pid,revision,version,size,replacing):
        if self._project(db,pid)["revision"]!=revision or self._state(db,pid)[0]!=version:
            raise StaleRevision
        assets=self._assets(db,pid)
        if replacing and not any(asset["asset_id"]==replacing for asset in assets):
            raise ProjectNotFound
        remaining=[asset for asset in assets if asset["asset_id"]!=replacing]
        if len(remaining)>=MAX_ASSETS or sum(asset["bytes"] for asset in remaining)+size>TOTAL_BYTES:
            raise StoryPlanError("The collection is limited to 25 assets and 1 GB.")
        return assets

    def upload(self,pid,revision,version,name,raw):
        return self.upload_stream(pid,revision,version,name,len(raw),BytesIO(raw))

    def upload_stream(self,pid,revision,version,name,size,stream,*,replacing=None):
        from backend.app.story_render import _try_job_lock
        # Display names are never used as a storage path.
        name="".join(char for char in name.replace("\\","/").rsplit("/",1)[-1] if char.isprintable()).lstrip(". ")
        if len(name)>255:
            raise StoryPlanError("Choose a file with a shorter name.")
        ext=Path(name).suffix.lower()
        photo=ext in {".jpg",".jpeg",".png"}
        if not photo and ext not in {".mp4",".mov"}:
            raise StoryPlanError("Use JPG, PNG, MP4 or MOV.")
        if not 0<size<=(MAX_PHOTO_BYTES if photo else MAX_VIDEO_BYTES):
            raise StoryPlanError("Photos can be up to 25 MB and videos up to 200 MB.")
        lock=_try_job_lock(self.projects.database.with_suffix(".mixed-upload.lock"),create=True)
        if lock is None:
            raise StoryPlanError("Another upload is being checked. Try again when it finishes.")
        with lock, TemporaryDirectory(dir=self.projects.database.parent,prefix="mixed-upload-") as folder:
            with closing(self.connect()) as db:
                self._check_upload(db,pid,revision,version,size,replacing)
            # The temporary original and SQLite transaction journal both require disk headroom.
            if shutil.disk_usage(folder).free < 3*size+32*1024*1024:
                raise StoryPlanError("Free local disk space before uploading this file.")
            path=Path(folder)/("original"+ext)
            checksum=sha256()
            remaining=size
            deadline=monotonic()+180
            try:
                with path.open("wb") as target:
                    while remaining:
                        block=stream.read(min(CHUNK_BYTES,remaining))
                        if not block or monotonic()>deadline:
                            raise StoryPlanError("The upload was incomplete or timed out.")
                        target.write(block)
                        checksum.update(block)
                        remaining-=len(block)
            except OSError:
                raise StoryPlanError("The upload stopped. Check the connection and local disk space.") from None
            identity=checksum.hexdigest()
            if photo:
                import base64
                record,_,preview=checked_uploads([{"name":name,"data":base64.b64encode(path.read_bytes()).decode()}],
                                                expected_count=1,max_bytes=MAX_PHOTO_BYTES)[0]
                record.update(kind="photo",name=name,suffix=".png" if ext==".png" else ".jpg")
            else:
                info,metadata=inspect_video(path)
                if not 1<=info.duration_seconds<=MAX_VIDEO_SECONDS:
                    raise StoryPlanError("Choose a video clip from 1 to 60 seconds.")
                try:
                    preview=local_tool("ffmpeg","-nostdin","-protocol_whitelist","file,pipe","-xerror","-threads","2",
                                       "-i",path,"-map","0:v:0","-an","-f","null","-",
                                       "-map","0:v:0","-an","-frames:v","1",
                                       "-vf","scale=320:320:force_original_aspect_ratio=decrease",
                                       "-f","image2pipe","-c:v","png","pipe:1")
                except (subprocess.SubprocessError,OSError):
                    raise StoryPlanError("This clip could not be decoded. Try an H.264 MP4.") from None
                if not preview.startswith(b"\x89PNG"):
                    raise StoryPlanError("A video preview could not be decoded.")
                record=dict(asset_id="video-"+identity,sha256=identity,name=name,bytes=size,kind="video",
                            suffix=ext,width=metadata["width"],height=metadata["height"],
                            rotation=metadata.get("rotation",0),source_end=str(info.duration_seconds))
            with closing(self.connect()) as db,db:
                db.execute("BEGIN IMMEDIATE")
                assets=self._check_upload(db,pid,revision,version,size,replacing)
                if any(asset["asset_id"]==record["asset_id"] for asset in assets):
                    raise StoryPlanError("This file is already in the collection.")
                if replacing:
                    self._delete_source(db,pid,replacing)
                db.execute("INSERT INTO creator_mixed_sources VALUES (?,?,?,NULL,?)",
                           (pid,record["asset_id"],canonical(record),preview))
                # Keep the zero-filled BLOB last so SQLite can write it incrementally
                # instead of materializing it while serializing a following field.
                row=db.execute("INSERT INTO creator_mixed_blobs VALUES (?,?,zeroblob(?))",(pid,record["asset_id"],size))
                with db.blobopen("creator_mixed_blobs","raw",row.lastrowid) as stored, path.open("rb") as source:
                    shutil.copyfileobj(source,stored,CHUNK_BYTES)
                self._head(db,pid,version+1)
        return self.get(pid)

    @staticmethod
    def _delete_source(db,pid,asset):
        if not db.execute("DELETE FROM creator_mixed_sources WHERE project=? AND id=?",(pid,asset)).rowcount:
            raise ProjectNotFound
        db.execute("DELETE FROM creator_mixed_blobs WHERE project=? AND id=?",(pid,asset))

    def remove(self,pid,revision,version,asset):
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            if self._project(db,pid)["revision"]!=revision or self._state(db,pid)[0]!=version:
                raise StaleRevision
            self._delete_source(db,pid,asset)
            self._head(db,pid,version+1)
        return self.get(pid)

    def vision_batches(self,pid,revision,*,hosted=False):
        with closing(self.connect()) as db,db:
            db.execute("BEGIN")
            project=self._project(db,pid)
            if project["revision"]!=revision:
                raise StaleRevision
            assets=self._assets(db,pid)
            if hosted:
                assets=self._selected(db,pid,assets)
        batches=[]
        batch=[]
        for asset in assets:
            item=dict(asset_id=asset["asset_id"])
            if asset["kind"]=="photo":
                group=[item]
            else:
                length=Fraction(asset["source_end"])
                points=(Fraction(1,2),) if length<4 else (Fraction(1,4),Fraction(3,4))
                if hosted:
                    points=(Fraction(1,2),)
                elif length>=12:
                    points=(Fraction(1,6),Fraction(1,2),Fraction(5,6))
                group=[dict(item,timestamp=str(length*point)) for point in points]
            if len(batch)+len(group)>5:
                batches.append(batch)
                batch=[]
            batch.extend(group)
        if batch:
            batches.append(batch)
        return digest(dict(revision=revision, assets=assets)) if hosted else digest(assets),batches

    def prepare_visual_evidence(self,pid,revision,records,prepare_photo,*,allow_frames=False):
        if (not isinstance(records,list) or not 1<=len(records)<=5
                or any(not isinstance(item,dict) or not isinstance(item.get("asset_id"),str) for item in records)
                or (not allow_frames and len({item["asset_id"] for item in records})!=len(records))):
            raise StoryPlanError("Select one to five distinct project assets.")
        with closing(self.connect()) as db:
            if self._project(db,pid)["revision"]!=revision:
                raise StaleRevision
            version=self._state(db,pid)[0]
            inputs=[(item,self._source(db,pid,item["asset_id"])[1]) for item in records]
        ready=[]
        for index,(item,asset) in enumerate(inputs,1):
            neutral_id=f"image-{index}"
            timestamp=None
            with TemporaryDirectory(dir=self.projects.database.parent) as directory:
                path=Path(directory)/("source"+asset["suffix"])
                with closing(self.connect()) as db:
                    db.execute("BEGIN")
                    self._copy_source(db,pid,asset,path)
                if asset["kind"]=="video":
                    try:
                        timestamp=Fraction(str(item.get("timestamp","0")))
                    except (ValueError,ZeroDivisionError):
                        raise StoryPlanError("Use a valid video preview timestamp.") from None
                    if not 0<=timestamp<Fraction(asset["source_end"]):
                        raise StoryPlanError("A video preview timestamp falls outside the source.")
                    frame=local_tool("ffmpeg","-nostdin","-protocol_whitelist","file,pipe","-ss",f"{float(timestamp):.9f}","-i",path,
                              "-frames:v","1","-vf","scale=512:512:force_original_aspect_ratio=decrease",
                              "-map_metadata","-1","-c:v","png","-pix_fmt","rgb24","-f","image2pipe","pipe:1")
                    prepared=prepare_photo(pid,neutral_id,frame,".png")
                    source_hash=sha256(frame).hexdigest()
                else:
                    prepared=prepare_photo(pid,neutral_id,path.read_bytes(),asset["suffix"])
                    source_hash=asset["sha256"]
            if (prepared.project_id,prepared.asset_id,prepared.source_sha256)!=(pid,neutral_id,source_hash):
                raise StoryPlanError("The prepared image does not match the reviewed input.")
            ready.append((prepared,dict(asset_id=asset["asset_id"],sha256=asset["sha256"],
                         derivative_sha256=prepared.derivative_sha256,source_time=str(timestamp) if timestamp is not None else None,
                         
                         reviewed_location=checked_text(item["reviewed_location"],"Reviewed location",80)
                             if item.get("reviewed_location") else None)))
        return version,ready

    def record_fixture_evidence(self,pid,revision,records):
        """Trusted offline fixture seam. No HTTP write route."""
        from backend.app.creator_vision_provider import prepare_image, validate_visible_photo
        version,prepared=self.prepare_visual_evidence(pid,revision,records,prepare_image)
        self.save_visual_evidence(pid,revision,version,[
            dict(row,provider="offline-vision-fixture",visual=validate_visible_photo(item["visual"]))
            for (_,row),item in zip(prepared,records,strict=True)])

    def save_visual_evidence(self,pid,revision,version,ready):
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            if self._project(db,pid)["revision"]!=revision or self._state(db,pid)[0]!=version:
                raise StaleRevision
            previous=self._evidence(db,self._project(db,pid),self._assets(db,pid),include_withdrawn=True)
            db.executemany("INSERT OR REPLACE INTO creator_mixed_evidence VALUES (?,?,?,?)",
                           [(pid,revision,row["asset_id"],canonical(dict(row,withdrawn=True)
                            if previous.get(row["asset_id"],{}).get("withdrawn") else row)) for row in ready])
            self._head(db,pid,version+1)

    @staticmethod
    def _evidence(db,project,assets,*,include_withdrawn=False):
        identities={a["asset_id"]:a["sha256"] for a in assets}
        rows=(json.loads(row[0]) for row in db.execute(
            "SELECT body FROM creator_mixed_evidence WHERE project=? AND revision=? ORDER BY asset",
            (project["project_id"],project["revision"])))
        return {row["asset_id"]:row for row in rows if identities.get(row["asset_id"])==row["sha256"]
                and (include_withdrawn or not row.get("withdrawn"))}

    def review_observation(self,pid,revision,version,asset_id,confirmed):
        if not isinstance(asset_id,str) or type(confirmed) is not bool:
            raise StoryPlanError("Choose a saved observation to review.")
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            project=self._project(db,pid)
            if project["revision"]!=revision or self._state(db,pid)[0]!=version:
                raise StaleRevision
            row=self._evidence(db,project,self._assets(db,pid),include_withdrawn=True).get(asset_id)
            if row is None:
                raise StoryPlanError("That observation is unavailable.")
            if bool(row.get("withdrawn"))==confirmed:
                if confirmed:
                    row.pop("withdrawn")
                else:
                    row["withdrawn"]=True
                db.execute("UPDATE creator_mixed_evidence SET body=? WHERE project=? AND revision=? AND asset=?",
                           (canonical(row),pid,revision,asset_id))
                self._head(db,pid,version+1)
        return self.get(pid)

    def narration_context(self,db,project):
        assets=self._assets(db,project["project_id"])
        if not assets:
            return None
        story=StoryPlan.from_dict(project["plan"])
        manifest=AssetManifest(story.story_id,tuple(Asset(a["asset_id"],a["asset_id"]+a["suffix"]) for a in assets),
                               tuple(EvidenceRecord.from_dict(e) for e in project["evidence"]))
        return digest(assets),(story,manifest)

    def _voice(self,db,project,mode="my_voice"):
        from backend.app.alignment import AlignmentResult, review_evidence, reviewed_alignment_hash
        from backend.app.narration import NarrationPlan
        _,source,state=self.narrations._load(db,project["project_id"])
        script,direction,audio,alignment=(state[key] for key in ("script","direction","audio","alignment"))
        origins=("authorized_ai_voice",) if mode=="ai_voice" else ("user_authorized_local_wav","user_authorized_recording")
        if not source or not all((script,direction,audio,alignment)) or audio["origin"] not in origins:
            raise StoryPlanError("Approve the script, attach your recording and confirm listening and timing first.")
        if mode=="ai_voice" and (audio.get("generation",{}).get("voice") not in CREATOR_SPEECH_VOICES or
                audio["generation"].get("model") not in ("gpt-4o-mini-tts-2025-12-15","gpt-audio-1.5") or
                audio["generation"].get("wav_sha256")!=audio.get("source_audio_sha256")):
            raise StoryPlanError("The AI recording does not match the supported voice configuration.")
        narration=NarrationPlan.from_dict(script["plan"])
        story,manifest=source
        narration.validate(manifest,for_export=True,scope=narration.approval_scope or "technical_test")
        result=AlignmentResult.from_dict(alignment["result"])
        context=CompositionContext(story,manifest,narration,audio["wav_sha256"],audio["samples"],audio["sha256"],
              direction["preset"]["instructions_sha256"],timing_method="reviewed_alignment_v1",
              alignment_sha256=reviewed_alignment_hash(result),
              story_only_alignment=state.get("story_only_alignment",False))
        use_onset_fallback = False
        if alignment.get("automatic"):
            if result.audio_fidelity_status!="user_verified":
                raise StoryPlanError("Listen to the full recording and select Use this voiceover before checking film settings.")
            use_onset_fallback = alignment["automatic"]["method"] == "automatic_onset_fallback_v1"
            automatic,timing=automatic_caption_timing(result,context,measure_layout=use_onset_fallback)
            if automatic!=alignment["automatic"]:
                raise StaleRevision
            context=replace(context,alignment_sha256=timing.alignment_sha256)
        else:
            if result.audio_fidelity_status != "user_verified":
                raise StoryPlanError("Listen to the full recording and select Use this voiceover before checking film settings.")
            if result.alignment_review_status != "user_confirmed":
                raise StoryPlanError("Recording confirmed. Review caption timing in Fine-tune your captions before creating the film.")
            timing=review_evidence(result,context)
        return audio,timing,context,use_onset_fallback

    def _contract(self,db,project,narrated=False,duration_limit=None,transitions=False,editing=None):
        editing = editing or {}
        pid=project["project_id"]
        approval=project.get("approval")
        if not approval or approval["scope"]!="story_only":
            raise StoryPlanError("Review and approve the current story before reviewing the film.")
        row=db.execute("SELECT body FROM story_approvals WHERE project_id=? AND revision=?",
                       (pid,approval["draft_revision"])).fetchone()
        if not row:
            raise StaleRevision
        archive=json.loads(row[0])
        if any(archive.get(k)!=project.get(k) for k in ("approval","plan","evidence")):
            raise StaleRevision
        assets=self._selected(db,pid,self._assets(db,pid))
        if not assets:
            raise StoryPlanError("Select at least one photo or video in Begin & Gather.")
        music=self.music._state(db,pid)
        selected=self.music._authorized_input(music)
        if music["choice"] and not selected:
            raise StoryPlanError("Authorize or remove the selected soundtrack.")
        reference=self.references._state(db,pid)["selection"]
        title=None
        if reference and reference.get("typography"):
            named=db.execute("SELECT title FROM project_details WHERE project_id=?",(pid,)).fetchone()
            title=named[0] if named else None
            if not title or len(title)>22 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .’-]*",title):
                raise StoryPlanError("Give the story a short Latin-script title to use the reference title cadence, or turn reference transfer off.")
            from backend.app.editorial_typography import title_lines
            title_lines(title,80)
        voice=None
        if narrated:
            mode="ai_voice" if narrated=="ai_voice" else "my_voice"
            record,timing,context,use_onset_fallback=self._voice(db,project,mode)
            voice={"mode":mode,"audio":record["sha256"],"alignment":timing.alignment_sha256,"wav":record["wav_sha256"]}
        captions=[s["caption"] for s in project["plan"]["scenes"]]
        frames = FRAMES
        cue_track = None
        if duration_limit is not None:
            if duration_limit not in ("auto", "15", "30", "60"):
                raise StoryPlanError("Choose Automatic or a film duration limit of 15, 30 or 60 seconds.")
            maximum = MAX_FILM_FRAMES if duration_limit == "auto" else int(duration_limit) * 30
            if voice:
                spoken_frames = (context.audio_samples + 1599) // 1600
                frames = min(maximum,spoken_frames+18) if spoken_frames <= maximum else spoken_frames
            else:
                cue_track, frames = silent_caption_track(captions)
            if frames > maximum:
                detail = (f"Scene {next(i for i in range(1,len(captions)+1) if any(c[0].startswith(f'scene-{i}-') and c[2]>maximum for c in cue_track))}"
                          if not voice else "The approved recording")
                action = "Choose a longer limit or review a condensed version." if maximum < MAX_FILM_FRAMES else "Review a condensed version for the current 60-second limit."
                raise StoryPlanError(f"{detail} exceeds the {maximum // 30}-second limit. The film needs {frames / 30:.1f} seconds. {action}")
            if voice:
                cue_track = (_onset_caption_track(context,timing,frames)[0] if use_onset_fallback
                             else phrase_caption_track(context,timing,frames))
        elif voice and context.audio_samples > FRAMES * 1600:
            raise StoryPlanError("The recording exceeds the existing 15-second film.")
        excerpt = editing.get("excerpt_start")
        if excerpt is not None:
            if (not selected or type(excerpt) is not int or excerpt < 0
                    or excerpt + frames / 30 > selected["analysis"]["duration_seconds"]):
                raise StoryPlanError("Choose a soundtrack start that leaves enough music for the whole film.")
            selected = dict(selected, excerpt_start=excerpt)
        evidence=self._evidence(db,project,assets)
        base=editing.get("base_job")
        volume=editing.get("music_volume")
        narration_volume=editing.get("voice_volume")
        if narration_volume is not None and (not base or not voice
                or type(narration_volume) is not int or not 0<=narration_volume<=100):
            raise StoryPlanError("Adjust the AI voiceover of an existing film between 0 and 100%.")
        music_adjusted=volume is not None
        music_gain=-28 if voice and selected and duration_limit is not None else None
        if volume is not None and (not selected or type(volume) is not int or not 0<=volume<=200):
            raise StoryPlanError("Choose a background music level between 0 and 200.")
        ending=editing.get("ending_asset")
        if not base:
            shot_plan=schedule(assets,selected,reference,story=captions,evidence=evidence,total_frames=frames,
                               still_limit=STILL_HOLD_FRAMES if duration_limit is not None else None)
            ending = editing.get("ending_asset")
            ending_start = editing.get("ending_start")
            if ending and db.execute("SELECT 1 FROM creator_mixed_excluded WHERE project=? AND asset=?",(pid,ending)).fetchone():
                ending=ending_start=None
            if ending_start is not None and (not ending or type(ending_start) is not int or ending_start < 0):
                raise StoryPlanError("Enter a valid start time for the ending clip.")
            if ending:
                asset = next((item for item in assets if item["asset_id"] == ending), None)
                if asset is None:
                    raise StoryPlanError("Choose an ending memory from this project.")
                existing = next((i for i, (item, _) in enumerate(shot_plan) if item["asset_id"] == ending), None)
                closing_asset, hold = shot_plan[-1]
                def fits(item, frames):
                    return (item["kind"] == "photo" or Fraction(item["source_end"])*30 >= frames)
                if ending_start is not None and (asset["kind"] != "video"
                        or Fraction(ending_start) + Fraction(hold,30) > Fraction(asset["source_end"])):
                    raise StoryPlanError("Choose an earlier start so the ending clip has enough footage.")
                if not fits(asset, hold) or (existing is not None and not fits(closing_asset, shot_plan[existing][1])):
                    raise StoryPlanError("This clip is too short for the ending with the current timing. Choose a longer clip or a photo.")
                if existing is not None:
                    shot_plan[existing] = (closing_asset, shot_plan[existing][1])
                shot_plan[-1] = (asset, hold)
            shots=[]
            for index,(asset,shot_frames) in enumerate(shot_plan):
                start=None
                visual=evidence.get(asset["asset_id"])
                if asset["kind"]=="video":
                    preferred=Fraction(visual["source_time"]) if visual and visual["source_time"] else Fraction(0)
                    start = (Fraction(ending_start) if ending_start is not None and index == len(shot_plan)-1
                             else max(Fraction(0),min(preferred,Fraction(asset["source_end"])-Fraction(shot_frames,30))))
                shots.append([asset["asset_id"],shot_frames,str(start) if start is not None else None])
            transition_plan=picture_transitions(shot_plan,selected) if transitions else []
        if base:
            prior=self._rendered_contract(db,pid,base,include_deleted=True)
            caption_update=editing.get("caption_update") is True
            same_voice=prior.get("narration")==voice
            if caption_update:
                previous_voice=prior.get("narration") or {}
                if not voice or any(previous_voice.get(key)!=voice[key] for key in ("mode","audio","wav")):
                    raise StoryPlanError("Caption edits need the same saved recording as this film.")
                if prior.get("evidence_sha256")!=digest(evidence):
                    raise StoryPlanError("Visual observation choices have changed. Review film settings before creating a new version.")
                same_voice=True
            if not music_adjusted:
                music_gain=prior.get("narrated_music_gain_db")
            if (prior["revision"]!=project["revision"] or prior["story"]!=digest(archive)
                    or prior["frames"]!=frames or not same_voice or prior.get("music")!=selected
                    or prior.get("reference")!=reference or (not caption_update and prior.get("caption_track")!=cue_track)):
                raise StoryPlanError("This film uses different story, voiceover or music settings. Create a film with your current settings first.")
            shots=[list(shot) for shot in prior["shots"]]
            idx=editing.get("shot_index")
            pool={asset["asset_id"]:asset for asset in assets}
            candidate=editing.get("shot_asset")
            chosen=pool.get(candidate) if isinstance(candidate,str) else None
            if idx is None and candidate is None:
                if volume is None and narration_volume is None and not caption_update:
                    raise StoryPlanError("Choose a replacement or adjust the sound balance.")
            else:
                if type(idx) is not int or not 0<=idx<len(shots) or chosen is None:
                    raise StoryPlanError("Choose a shot and a selected photo or video.")
                source=None
                if chosen["kind"]=="video":
                    last=Fraction(chosen["source_end"])-Fraction(shots[idx][1],30)
                    start=editing.get("shot_start")
                    if last<0 or (start is not None and (type(start) is not int or start<0 or Fraction(start,30)>last)):
                        raise StoryPlanError("Choose a part of the clip with enough footage for this shot.")
                    source=str(Fraction(start,30) if start is not None else min(last,max(Fraction(0),Fraction(
                        (evidence.get(chosen["asset_id"]) or {}).get("source_time") or 0))))
                shots[idx]=[chosen["asset_id"],shots[idx][1],source]
            if any(shot[0] not in pool for shot in shots):
                raise StoryPlanError("Select the other memories used in this film before updating a single shot.")
            transition_plan=[t for t in prior.get("transitions",[]) if pool[shots[t[0]-1][0]]["kind"]=="photo"]
            if volume is None:
                volume=prior.get("music_volume")
            if narration_volume is None:
                narration_volume=prior.get("voice_volume")
            if idx is None:
                result={k:v for k,v in prior.items() if k!="approval_sha256"}
                result.update(assets=assets,version=self._state(db,pid)[0],music_volume=volume)
                if caption_update:
                    result.update(narration=voice,caption_track=cue_track)
                if narration_volume is not None:
                    result["voice_volume"]=narration_volume
                if voice and music_adjusted:
                    result["narrated_music_gain_db"]=-28
                return result
        return dict(voiceover=MODE,**({"narration":voice} if voice else {}),revision=project["revision"],version=self._state(db,pid)[0],
                    assets=assets,story=digest(archive),music=selected,reference=reference,frames=frames,
                    **({"duration_limit":duration_limit,"caption_track":cue_track,
                        "caption_style":"outlined-v1", "caption_font_sha256":sha256(CAPTION_FONT.read_bytes()).hexdigest() if CAPTION_FONT.is_file() else None}
                       if duration_limit is not None else {}),
                    **({"music_removed_revision":music["choice_version"]} if not selected and music["choice_version"] is not None else {}),
                    **({"reference_removed_revision":self.references._head(db,pid,"selection")["sha256"]}
                       if not reference and self.references._head(db,pid,"selection") else {}),
                    **({"title":title} if title else {}),
                    captions=captions,shots=shots,evidence_sha256=digest(evidence),
                    **({"ending_asset":ending} if ending else {}),
                    **({"music_volume":volume} if volume is not None else {}),
                    **({"voice_volume":narration_volume} if narration_volume is not None else {}),
                    **({"narrated_music_gain_db":music_gain} if music_gain is not None else {}),
                    **({"transitions":transition_plan} if transitions or base else {}))

    def review_mixed(self,pid,revision,version,*,narrated=False,duration_limit="auto",transitions=False,editing=None):
        with closing(self.connect()) as db,db:
            db.execute("BEGIN")
            project=self._project(db,pid)
            if project["revision"]!=revision or self._state(db,pid)[0]!=version:
                raise StaleRevision
            contract=self._contract(db,project,narrated,duration_limit,transitions,editing)
        check_mixed_caption_bounds(contract.get("caption_track"))
        return dict(frames=contract["frames"], cue_count=len(contract.get("caption_track") or ()),
                    review_sha256=digest(contract), transitions=contract.get("transitions", []))

    def approve_mixed(self,pid,revision,version,confirmed,*,narrated=False,duration_limit=None,review_sha256=None,transitions=False,editing=None):
        if confirmed is not True:
            raise StoryPlanError("Explicitly approve this collection and the No Voice film.")
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            project=self._project(db,pid)
            if project["revision"]!=revision or self._state(db,pid)[0]!=version:
                raise StaleRevision
            contract=self._contract(db,project,narrated,duration_limit,transitions,editing)
            if duration_limit is None and not narrated and any(wrap_cue_text(text) is None for text in contract["captions"]):
                raise StoryPlanError("Shorten the scene captions to fit the portrait frame.")
            identity=digest(contract)
            if review_sha256 is not None and review_sha256 != identity:
                raise StaleRevision
            check_mixed_caption_bounds(contract.get("caption_track"))
            if duration_limit is not None:
                db.execute("INSERT OR REPLACE INTO creator_mixed_film_settings VALUES (?,?,?,?,?,?)",
                           (pid,identity,duration_limit,narrated or "none",int(transitions),json.dumps(editing or {})))
            self._head(db,pid,version,identity)
        return self.get(pid)

    def library_status(self,db,project,jobs):
        pid=project["project_id"]
        if not self._assets(db,pid):
            return None
        _,identity=self._state(db,pid)
        if not identity:
            return "Review required", None
        try:
            self.current(db,project,identity)
        except (StoryPlanError,StaleRevision):
            return "Review required", None
        rows=db.execute("""SELECT id,state,sha256,snapshot FROM creator_render_jobs WHERE project=? AND revision=? AND state!='deleted'
                            ORDER BY rowid DESC""",(pid,project["revision"]))
        for jid,state,checksum,snapshot in rows:
            if (json.loads(snapshot).get("advanced_render") or {}).get("approval_sha256")!=identity:
                continue
            if state in ("queued","running","verifying"):
                return "Creating film", None
            return ("Film ready", jid) if state=="succeeded" and jobs._available(pid,jid,checksum) else ("Creation failed", None)
        return "Ready to create", None

    def library_media(self,db,project,jobs,current):
        pid=project["project_id"]
        assets=self._assets(db,pid)
        history=[dict(job_id=row["job_id"],revision=row["revision"])
                 for row in self._history(db,pid)
                 if row["job_id"]!=current and jobs._available(pid,row["job_id"],row["sha256"])]
        details=dict(historical_films=history)
        if assets:
            details.update(photo_count=sum(asset["kind"]=="photo" for asset in assets),
                           video_count=sum(asset["kind"]=="video" for asset in assets))
        if current and assets:
            row=db.execute("SELECT snapshot FROM creator_render_jobs WHERE project=? AND id=?",(pid,current)).fetchone()
            shots=(json.loads(row[0]).get("advanced_render") or {}).get("shots",[]) if row else []
            if shots:
                details["preview_path"]=f"/api/story-projects/{pid}/mixed/{shots[0][0]}"
        return details

    def review_current(self,*args):
        if self.legacy is None:
            raise StoryPlanError("Narrated rendering is disabled.")
        return self.legacy.review_current(*args)

    def approve(self,*args,**kwargs):
        if self.legacy is None:
            raise StoryPlanError("Narrated rendering is disabled.")
        return self.legacy.approve(*args,**kwargs)

    def start(self,jobs,pid,revision,mode,confirmed,approval=None):
        if mode==MODE:
            if not approval:
                raise StoryPlanError("Review the current mixed-media film first.")
            return jobs.start(pid,revision,confirmed,advanced_identity=approval,advanced_mode=MODE)
        if self.legacy is None:
            raise StoryPlanError("Narrated rendering is disabled.")
        return self.legacy.start(jobs,pid,revision,mode,confirmed,approval)

    def current(self,db,project,identity):
        if identity==self._state(db,project["project_id"])[1]:
            settings=db.execute("SELECT duration_limit,voice_mode,transitions,editing FROM creator_mixed_film_settings WHERE project=? AND approval=?",
                                (project["project_id"],identity)).fetchone()
            if settings:
                limit,voice,motion,editing=settings
                current=self._contract(db,project,voice if voice!="none" else False,limit,bool(motion),json.loads(editing))
                if digest(current)!=identity:
                    raise StaleRevision
                return dict(current,approval_sha256=identity)
            current=self._contract(db,project)
            if digest(current)!=identity:
                for mode in ("my_voice","ai_voice"):
                    try:
                        current=self._contract(db,project,mode)
                    except StoryPlanError:
                        continue
                    if digest(current)==identity:
                        break
                else:
                    raise StaleRevision
            return dict(current,approval_sha256=identity)
        if self.legacy:
            return self.legacy.current(db,project,identity)
        raise StaleRevision

    def materialize(self,db,project,contract,work):
        if contract["voiceover"]!=MODE:
            return self.legacy.materialize(db,project,contract,work)
        if self.current(db,project,contract["approval_sha256"])!=contract:
            raise StaleRevision
        pid=project["project_id"]
        files={}
        selected={shot[0] for shot in contract["shots"]}
        for asset in contract["assets"]:
            if asset["asset_id"] not in selected:
                continue
            path=work/"photos"/(asset["asset_id"]+asset["suffix"])
            self._copy_source(db,pid,asset,path)
            files[asset["asset_id"]]=path
        total_frames=contract["frames"]
        master=work/"master.wav"
        if contract["music"]:
            checksum=contract["music"]["content_sha256"]
            row=db.execute("SELECT original FROM creator_music_assets WHERE project=? AND sha=?",(pid,checksum)).fetchone()
            if not row or sha256(row[0]).hexdigest()!=checksum:
                raise StaleRevision
            wav,_=normalize_audio(row[0],max_seconds=MAX_SOUNDTRACK_SECONDS)
            from io import BytesIO
            with wave.open(BytesIO(wav),"rb") as source:
                source.setpos(contract["music"].get("excerpt_start", 0)*48000)
                pcm=source.readframes(total_frames*1600)
            pcm=pcm.ljust(total_frames*1600*4,b"\x00")
            volume=contract.get("music_volume",100)
            if volume==0:
                pcm=bytes(len(pcm))
            elif volume<100:
                from array import array
                import sys
                # UI steps map to up to 24 dB of additional attenuation before ducking.
                gain=10**(-24*(100-volume)/2000)
                samples=array("h")
                samples.frombytes(pcm)
                if sys.byteorder!="little":
                    samples.byteswap()
                samples=array("h",(round(sample*gain) for sample in samples))
                if sys.byteorder!="little":
                    samples.byteswap()
                pcm=samples.tobytes()
        else:
            pcm=bytes(total_frames*1600*4)
        with wave.open(str(master),"wb") as target:
            target.setparams((2,2,48000,0,"NONE","not compressed"))
            target.writeframes(pcm)
        result=dict(contract=contract,files=files,master=master)
        if contract.get("narration"):
            from backend.app.narrated_audio import NarratedMix,SoundtrackBed,VoiceoverMode
            record,timing,context,_=self._voice(db,project,contract["narration"]["mode"])
            voice=work/"narration.wav"
            voice.write_bytes(self.narrations._wav(pid,record))
            from io import BytesIO
            voice_buffer=BytesIO(voice.read_bytes())
            with wave.open(voice_buffer,"rb") as source:
                samples=source.readframes(source.getnframes())
                channels=source.getnchannels()
            if not contract["music"]:
                samples=voice_level(samples,contract.get("voice_volume",100))
            with wave.open(str(voice),"wb") as out:
                out.setparams((channels,2,48000,0,"NONE","not compressed"))
                out.writeframes(samples.ljust(total_frames*1600*channels*2,b"\x00"))
            result["master"]=voice
            if contract["music"]:
                result["soundtrack_path"]=master
                result["mix"]=NarratedMix(VoiceoverMode(contract["narration"]["mode"]),
                    SoundtrackBed(sha256(master.read_bytes()).hexdigest(),total_frames*1600,0,total_frames*1600,
                                  gain_db=contract.get("narrated_music_gain_db",-12) + round(.06*max(0,contract.get("music_volume",100)-100))),
                    voice_volume=contract.get("voice_volume",100))
            track = contract.get("caption_track") or aligned_caption_track(context, timing, total_frames)
            result["captions"] = tuple(mixed_caption_event(row) for row in track)
        return result

    def render(self,inputs,media,output):
        if not isinstance(inputs,dict):
            return self.legacy.render(inputs,media,output)
        contract=inputs["contract"]
        shots=[]
        cursor=0
        assets={a["asset_id"]:a for a in contract["assets"]}
        for i,(asset_id,frames,source_start) in enumerate(contract["shots"],1):
            asset=assets[asset_id]
            path=inputs["files"][asset["asset_id"]]
            fields=dict(media_path=path.name,media_sha256=asset["sha256"],asset_id=asset["asset_id"])
            if asset["kind"]=="video":
                fields.update(source_interval=(Fraction(source_start),Fraction(source_start)+Fraction(frames,30)),
                              approved_source_interval=(Fraction(0),Fraction(asset["source_end"])))
            else:
                fields.update(alias=f"P{i}",orientation=photo_orientation(path.name,path.read_bytes()))
            shots.append(RenderShot(f"shot-{i}",asset["kind"],cursor,cursor+frames,**fields))
            cursor+=frames
        total_frames=contract["frames"]
        identity=contract["approval_sha256"]
        picture=RenderInstructions("creator-mixed",1,"technical_test",identity,identity,identity,total_frames,tuple(shots))
        captions=[mixed_caption_event(row) for row in contract.get("caption_track") or ()]
        for i,text in enumerate(contract["captions"] if not contract.get("narration") and "caption_track" not in contract else []):
            lines=wrap_cue_text(text)
            if lines is None:
                raise StoryPlanError("Shorten the scene captions before creating a 15-second film.")
            count=len(contract["captions"])
            captions.append(CaptionEvent(f"caption-{i}",i*total_frames//count,(i+1)*total_frames//count,tuple(lines)))
        master=inputs["master"]
        prepared=CompositionRender(picture,sha256(master.read_bytes()).hexdigest(),total_frames*1600,inputs.get("captions",tuple(captions)))
        font=CAPTION_FONT
        options={}
        if contract.get("title"):
            from backend.app.editorial_typography import TypographyPlan, reference_opening
            title=contract["title"]
            titles=reference_opening(contract["reference"]["typography"],title,30,min(60,total_frames))
            typography=TypographyPlan(picture.plan_sha256,titles)
            options=dict(typography=typography,title_font=SYSTEM_FONTS / "georgia.ttf",
                         approved_titles=(title,),typography_sha256=typography.digest(prepared,(title,),"Georgia","Segoe UI"))
        render_composition(prepared,media,master,output,font=font if font.exists() else None,
                           mix=inputs.get("mix"),soundtrack_path=inputs.get("soundtrack_path"),
                           transitions=contract.get("transitions",()),
                           music_only_boost=round(.06*max(0,contract.get("music_volume",100)-100)) if not contract.get("narration") else 0,
                           creator_caption_style=contract.get("caption_style")=="outlined-v1",**options)

    def verify(self,path,contract):
        if contract["voiceover"]!=MODE:
            return self.legacy.verify(path,contract)
        streams=json.loads(local_tool("ffprobe","-show_streams","-show_format","-of","json",path))
        validate_composition_output(streams,contract["frames"])
        local_tool("ffmpeg","-nostdin","-xerror","-i",path,"-f","null","-")


def rank_assets(assets, story, evidence=None):
    """Use user-visible filenames as hints, never as evidence of depicted events."""
    stop={"the","and","was","with","from","this","that","for","photo","video","clip","img","jpeg","jpg","png","mp4"}
    def words(text):
        return set(re.findall(r"[^\W_]{3,}",text.casefold()))-stop
    from backend.app.creator_semantic_matching import semantic_candidates
    scenes=[words(text) for text in story]
    scores={}
    for i,caption in enumerate(story):
        reviewed=semantic_candidates(caption,None,{key:row["visual"] for key,row in (evidence or {}).items()})
        for match in reviewed["candidates"]:
            score=(len(match["shared_concepts"]),-i)
            scores[match["asset_id"]]=max(scores.get(match["asset_id"],(0,0)),score)
    def rank(item):
        index,asset=item
        hints=words(asset.get("name",""))
        matches=[len(hints & caption) for caption in scenes]
        strongest=max(matches,default=0)
        strength,position=scores.get(asset.get("asset_id"),(0,0))
        return (-strength,-position,-strongest,matches.index(strongest) if strongest else len(scenes),index)
    eligible=[]
    for i,asset in enumerate(assets):
        location=(evidence or {}).get(asset.get("asset_id"),{}).get("reviewed_location")
        if location and any(location_compatibility(caption,location)=="conflicting" for caption in story):
            continue
        eligible.append((i,asset))
    return [asset for _,asset in sorted(eligible,key=rank)]


def picture_transitions(shots, music):
    from itertools import accumulate
    anchors=list(accumulate(frames for _,frames in shots))
    accents=([event-music.get("excerpt_start",0) for event in music["analysis"]["onsets_seconds"]
              if event>=music.get("excerpt_start",0)] if music and music["sync"] else ())
    candidates=[]
    for i, (asset, frames) in enumerate(shots[1:], 1):
        if shots[i-1][0]["kind"]!="photo" or frames<32:
            continue
        if i==1 and not accents:
            continue
        distance=min((abs(anchors[i-1]/30-event) for event in accents),default=None)
        if accents and distance>.15:
            continue
        candidates.append((distance if distance is not None else 0,i,asset["kind"]))
    selected=[]
    for _,i,kind in sorted(candidates):
        if any(abs(i-other[0]) < 2 for other in selected):
            continue
        selected.append([i,"zoom" if kind=="photo" and len(selected)%3==2 else
                         "slideleft" if len(selected)%2==0 else "slideup",8])
        if len(selected)==3 or (not accents and len(selected)==1):
            break
    return sorted(selected)


def schedule(assets, music=None, reference=None, *, story=(), evidence=None, total_frames=FRAMES, still_limit=None):
    """Rank the full pool, then allocate the approved frame count within source bounds."""
    ranked=rank_assets(assets,story,evidence)
    shot_count = 8 if still_limit is None else min(8,max(1,total_frames//24))
    if reference and reference.get("planner_version")==2 and reference.get("profile"):
        hold=reference["profile"].get("median_hold_ms")
        if type(hold) is int and hold>0:
            shot_count=min(shot_count,max(1,round(total_frames*1000/(hold*30))))
    selected=ranked[:shot_count]
    capacity=[min(total_frames,int(Fraction(a["source_end"])*30)) if a["kind"]=="video" else min(total_frames,still_limit or total_frames) for a in selected]
    if sum(capacity)<total_frames:
        # Use additional reviewed assets only when needed to cover the output duration.
        remaining=ranked[shot_count:]
        for asset in remaining:
            selected.append(asset)
            capacity.append(min(total_frames,int(Fraction(asset["source_end"])*30)) if asset["kind"]=="video"
                            else min(total_frames,still_limit or total_frames))
            if reference and reference.get("planner_version")==2 and sum(capacity)>=total_frames:
                break
    if sum(capacity)<total_frames:
        raise StoryPlanError("Add more footage or a still to cover the film at native speed without repeating footage or extending still holds.")
    frames=[0]*len(selected)
    for _ in range(total_frames):
        i=min((i for i in range(len(frames)) if frames[i]<capacity[i]),key=frames.__getitem__)
        frames[i]+=1
    minimums=[min(24,n) for n in frames]
    if reference and reference.get("profile") and len(selected)>1:
        # Transfer only abstract density by phase. Retain asset order and exact frame total.
        shares=reference["profile"]["phase_cut_shares"]
        for _ in range(24):
            donors=[i for i,n in enumerate(frames) if n>minimums[i]]
            receivers=[i for i,n in enumerate(frames) if n<capacity[i]]
            if not donors or not receivers:
                break
            phase=lambda i: shares[min(2,i*3//len(frames))]
            source=max(donors,key=phase)
            target=min(receivers,key=phase)
            if phase(source)<=phase(target):
                break
            frames[source]-=1
            frames[target]+=1
    seconds=(total_frames+29)//30
    if music and music["sync"] and len(music["analysis"]["rms_per_second"])>=seconds+music.get("excerpt_start",0):
        from backend.app.music_visual_experiment import allocate_frames, excerpt_rhythm
        rhythm=excerpt_rhythm(music["analysis"],music.get("excerpt_start",0),seconds)
        proposal=allocate_frames(frames,minimums,rhythm,maximums=capacity)
        if all(n<=limit for n,limit in zip(proposal,capacity)):
            frames=proposal
    return [(a,n) for a,n in zip(selected,frames) if n]
