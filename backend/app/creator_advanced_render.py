"""Bind narrated technical exports to current Creator approvals and its existing worker."""
from dataclasses import asdict
from fractions import Fraction
import hashlib
import json

from backend.app.alignment import AlignmentResult, reviewed_alignment_hash
from backend.app.composition import CompositionContext, CompositionPlan
from backend.app.composition_adapter import build_captions, build_composition_render
from backend.app.composition_renderer import render_composition, validate_composition_output
from backend.app.narrated_audio import NarratedMix, SoundtrackBed, VoiceoverMode
from backend.app.narration import NarrationPlan
from backend.app.narration_intake import normalize_audio
from backend.app.story_creation import StaleRevision, canonical, require_compatible_assignments
from backend.app.story_render import digest, local_tool
from backend.app.storyplan import StoryPlanError

SETTINGS = {"version":1,"scope":"technical_test","width":720,"height":1280,"fps":30,
            "video":"h264","audio":"aac-48000-stereo","source_audio":"muted","mix_version":1}


class CreatorAdvancedRenders:
    def __init__(self,narrations,music,references):
        self.narrations,self.music,self.references=narrations,music,references
        with narrations._transaction(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS creator_advanced_render_approvals (
                        project TEXT PRIMARY KEY, sha TEXT NOT NULL, body TEXT NOT NULL)""")

    def _inputs(self,db,project,mode):
        pid=project["project_id"]
        current,context_input,state=self.narrations._load(db,pid)
        if current["revision"]!=project["revision"]:
            raise StaleRevision
        script,direction,audio,alignment=(state[k] for k in ("script","direction","audio","alignment"))
        if not context_input or not all((script,direction,audio,alignment,state["media_sha256"])):
            raise StoryPlanError("Review the current narration, media and recorded timing before approving a narrated film.")
        expected_ai=mode is VoiceoverMode.AI
        if expected_ai != (audio["origin"]=="authorized_ai_voice"):
            raise StoryPlanError("The selected voiceover mode does not match the approved recording.")
        timing=AlignmentResult.from_dict(alignment["result"])
        story,manifest=context_input
        context=CompositionContext(story,manifest,NarrationPlan.from_dict(script["plan"]),
                 audio["wav_sha256"],audio["samples"],audio["sha256"],direction["preset"]["instructions_sha256"],
                 timing_method="reviewed_alignment_v1",alignment_sha256=reviewed_alignment_hash(timing))
        soundtrack=self.music._state(db,pid)
        reference=self.references._head(db,pid,"selection")
        selection=self.references._state(db,pid)["selection"]
        if soundtrack["choice"] is not None and self.music._authorized_input(soundtrack) is None:
            raise StoryPlanError("Authorize or remove the selected soundtrack before film review.")
        identities=dict(revision=project["revision"],story=state["story_sha256"],media=state["media_sha256"],
                        script=script["sha256"],direction=direction["sha256"],audio=audio["sha256"],
                        wav_sha256=audio["wav_sha256"],alignment=alignment["sha256"],
                        soundtrack=self.music._authorized_input(soundtrack),music_version=soundtrack["choice_version"],
                        reference=reference["sha256"] if reference else None,
                        reference_in_use=selection["sha256"] if selection else None)
        return identities,context,timing,audio

    def _bed(self,db,pid,current,excerpt):
        soundtrack=current["soundtrack"]
        if soundtrack is None:
            if excerpt is not None:
                raise StoryPlanError("Select and authorize a soundtrack before setting an excerpt.")
            return None,None
        if (not isinstance(excerpt,(list,tuple)) or len(excerpt)!=2
                or any(type(n) is not int for n in excerpt)):
            raise StoryPlanError("Review an exact soundtrack sample range.")
        sha=soundtrack["content_sha256"]
        row=db.execute("SELECT original FROM creator_music_assets WHERE project=? AND sha=?",(pid,sha)).fetchone()
        if not row or hashlib.sha256(row[0]).hexdigest()!=sha:
            raise StoryPlanError("The authorized soundtrack recording is missing or changed.")
        wav,info=normalize_audio(row[0])
        bed=SoundtrackBed(hashlib.sha256(wav).hexdigest(), info["frames"],*excerpt)
        return bed,wav

    def review_current(self,project_id,mode):
        if mode not in (VoiceoverMode.USER,VoiceoverMode.AI):
            raise StoryPlanError("Choose AI Voice or My Voice for narrated composition review.")
        with self.narrations._transaction() as db:
            project,_,_=self.narrations._load(db,project_id)
            current,_,_,_=self._inputs(db,project,VoiceoverMode(mode))
        return dict(revision=project["revision"],inputs_sha256=digest(current))

    def approve(self,project_id,revision,plan,mode,*,confirmed,inputs_sha256,excerpt=None):
        """Accept a reviewed, already-approved technical CompositionPlan from a trusted caller."""
        if confirmed is not True or mode not in (VoiceoverMode.USER,VoiceoverMode.AI):
            raise StoryPlanError("Explicitly approve a narrated composition. Use the legacy job for No Voiceover.")
        mode=VoiceoverMode(mode)
        if not isinstance(plan,CompositionPlan):
            raise StoryPlanError("Supply the exact reviewed composition plan.")
        from backend.app.alignment import check_plan_export
        with self.narrations._transaction(write=True) as db:
            project,_,_=self.narrations._load(db,project_id)
            if project["revision"]!=revision:
                raise StaleRevision
            require_compatible_assignments(db,project)
            current,context,timing,audio=self._inputs(db,project,mode)
            if digest(current)!=inputs_sha256:
                raise StaleRevision
            check_plan_export(plan,context,timing,"technical_test")
            self.narrations._wav(project_id,audio)
            bed,_=self._bed(db,project_id,current,excerpt)
            if bed:
                NarratedMix(mode,bed).graph(plan.total_frames*1600)
            captions=build_captions(plan,context)
            contract=dict(project_id=project_id,voiceover=mode.value, inputs=current,settings=SETTINGS,
                          soundtrack_bed=asdict(bed) if bed else None,excerpt=list(excerpt) if excerpt else None,
                          plan=plan.to_dict(),caption_sha256=digest([asdict(c) for c in captions]),
                          frames=plan.total_frames)
            identity=digest(contract)
            db.execute("INSERT OR REPLACE INTO creator_advanced_render_approvals VALUES (?,?,?)",
                       (project_id,identity,canonical(contract)))
            return identity

    def current(self,db,project,identity):
        row=db.execute("SELECT sha,body FROM creator_advanced_render_approvals WHERE project=?",
                       (project["project_id"],)).fetchone()
        if not row or row[0]!=identity:
            raise StaleRevision
        record=json.loads(row[1])
        if (digest(record)!=identity or record["settings"]!=SETTINGS or record["project_id"]!=project["project_id"]):
            raise StaleRevision
        current,_,_,_=self._inputs(db,project,VoiceoverMode(record["voiceover"]))
        if current!=record["inputs"]:
            raise StaleRevision
        return dict(record,approval_sha256=identity)

    def materialize(self,db,project,contract,work):
        if self.current(db,project,contract["approval_sha256"])!=contract:
            raise StaleRevision
        pid=project["project_id"]
        mode=VoiceoverMode(contract["voiceover"])
        current,context,timing,audio=self._inputs(db,project,mode)
        voice=work/"verified-voice.wav"
        voice.write_bytes(self.narrations._wav(pid,audio))
        bed,music=self._bed(db,pid,current,contract["excerpt"])
        soundtrack=work/"verified-bed.wav" if bed else None
        if bed:
            if asdict(bed)!=contract["soundtrack_bed"]:
                raise StaleRevision
            soundtrack.write_bytes(music)
        return contract,context,timing,voice,NarratedMix(mode,bed) if bed else None,soundtrack

    @staticmethod
    def render(inputs,media,output):
        contract,context,timing,voice,mix,soundtrack=inputs
        plan=CompositionPlan.from_dict(contract["plan"])
        prepared=build_composition_render(plan,context,timing,media,scope="technical_test")
        if digest([asdict(c) for c in prepared.captions])!=contract["caption_sha256"]:
            raise StaleRevision
        render_composition(prepared,media,voice,output,mix=mix,soundtrack_path=soundtrack)

    @staticmethod
    def verify(path,contract):
        frames=contract["frames"]
        info=json.loads(local_tool("ffprobe","-show_streams","-show_format","-of","json",path))
        validate_composition_output(info,frames)
        video=next(s for s in info["streams"] if s["codec_type"]=="video")
        frames_info=json.loads(local_tool("ffprobe","-select_streams","v:0","-show_frames",
                       "-show_entries","frame=best_effort_timestamp","-of","json",path))["frames"]
        clock=Fraction(video["time_base"])
        if [int(f["best_effort_timestamp"])*clock for f in frames_info]!=[Fraction(n,30) for n in range(frames)]:
            raise StoryPlanError("The narrated film did not preserve its approved frame clock.")
        local_tool("ffmpeg","-nostdin","-xerror","-i",path,"-f","null","-")

    @staticmethod
    def start(jobs,project_id,revision,mode,confirmed,approval=None):
        mode=VoiceoverMode(mode)
        if mode is VoiceoverMode.NONE:
            if approval is not None:
                raise StoryPlanError("No Voiceover cannot use a narrated approval.")
            return jobs.start(project_id,revision,confirmed)
        if not approval:
            raise StoryPlanError("Approve the current narrated composition first.")
        return jobs.start(project_id,revision,confirmed,advanced_identity=approval,advanced_mode=mode.value)
