"""Versioned frame render contract and server-curated style review surface."""

from contextlib import closing
from fractions import Fraction
from itertools import accumulate
from pathlib import Path
import json
import os
import shutil
import sqlite3

from backend.app import renderer
from backend.app.creator_pacing import PacingReviews, ReadabilityV1
from backend.app.story_creation import StaleRevision
from backend.app.story_render import check_approval, digest, verify_film
from backend.app.storyplan import StoryPlanError
from backend.app.storyplan_adapter import to_renderer_input
from backend.editing.reference_structure.canonical import canonical_hash
from backend.editing.reference_structure.style_profile import approved_projection


PROFILE_ID = "chicago-reviewed"
PROFILE_SHA = "a0f231cf7d039922097ac4bfcf90d6f327470a91d8db5589289f79376c831390"
SELECTION_SHA = "da2083d374191df62aa2ed2cb8e99a51a874b573814254115a0561941ef57732"


class ReviewedPacing:
    def __init__(self, projects, profile_dir):
        profile = json.loads((profile_dir / "reviewed-profile.json").read_bytes())
        approval = json.loads((profile_dir / "d3-style-approval-v1.json").read_bytes())
        self.style = approved_projection(profile, approval, expected_profile_sha256=PROFILE_SHA, expected_revision=1)
        if canonical_hash(self.style) != SELECTION_SHA:
            raise StoryPlanError("The curated style approval changed.")
        self.reviews = PacingReviews(projects)
        self.catalog = dict(id=PROFILE_ID, title="Chicago · Human-reviewed pacing", profile_sha256=PROFILE_SHA,
                            source_sha256=profile["source"]["source_sha256"], strength_percent=50,
                            traits=["Relative duration bands"], deferred=profile["transferable"]["deferred"])

    def apply(self, project_id, revision, profile_id, edited_frames, *, approval_digest=None):
        if profile_id is None and edited_frames is None and approval_digest is None:
            self.reviews.projects._current(project_id, revision)
            with closing(sqlite3.connect(self.reviews.projects.database)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self.reviews._require_revision(db, project_id, revision)
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='creator_pacing_reviews'").fetchone():
                    db.execute("DELETE FROM creator_pacing_reviews WHERE project=? AND revision=?", (project_id, revision))
            return dict(cleared=True)
        if profile_id != PROFILE_ID:
            raise StoryPlanError("Select an available reviewed reference style.")
        inputs = dict(target_frames=900, fps=Fraction(30), readability=ReadabilityV1(180, 400, 1500),
                      style=self.style, style_identity=SELECTION_SHA, edited_frames=edited_frames)
        if approval_digest is None:
            return self.reviews.save(project_id, revision, **inputs)
        return self.reviews.approve(project_id, revision, approval_digest, True, **inputs)

    def current(self, project_id):
        project = self.reviews.projects.get(project_id)
        with closing(sqlite3.connect(self.reviews.projects.database)) as db:
            db.execute("BEGIN")
            self.reviews._require_revision(db, project_id, project["revision"])
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='creator_pacing_reviews'").fetchone():
                return dict(catalog=self.catalog, proposal=None, approval=None)
            row = db.execute("SELECT identity,proposal,approval FROM creator_pacing_reviews WHERE project=? AND revision=?",
                             (project_id, project["revision"])).fetchone()
        if row and json.loads(row[1])["binding"]["style_sha256"] != SELECTION_SHA:
            row = None
        return dict(catalog=self.catalog, proposal_sha256=row[0] if row else None,
                    proposal=json.loads(row[1]) if row else None, approval=json.loads(row[2]) if row and row[2] else None)


def timing_contract(db, project, identity):
    if not isinstance(identity, str) or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='creator_pacing_reviews'").fetchone():
        raise StaleRevision
    row = db.execute("SELECT proposal,approval FROM creator_pacing_reviews WHERE project=? AND revision=? AND identity=?",
                     (project["project_id"], project["revision"], identity)).fetchone()
    if not row or not row[1]:
        raise StaleRevision
    proposal, approval = map(json.loads, row)
    if (digest(proposal) != identity or approval != dict(schema="CreatorPacingApprovalV1",
            project_id=project["project_id"], revision=project["revision"], proposal_sha256=identity,
            origin="user_confirmed")):
        raise StaleRevision
    media, plan, _ = check_approval(project)
    story = project.get("approval")
    if not story:
        raise StaleRevision
    archive = db.execute("SELECT body FROM story_approvals WHERE project_id=? AND revision=?",
                         (project["project_id"], story["draft_revision"])).fetchone()
    if not archive or json.loads(archive[0])["approval"] != story:
        raise StaleRevision
    if proposal["binding"] != dict(project_id=project["project_id"], revision=project["revision"],
                                   story_sha256=digest(project["approval"]), media_sha256=digest(media),
                                   approved_plan_sha256=media["plan_sha256"], style_sha256=SELECTION_SHA):
        raise StaleRevision
    target = proposal["target"]
    if target["fps"] != [30, 1] or target["frames"] != 900:
        raise StoryPlanError("This render configuration supports 900 frames at 30 FPS.")
    scenes = proposal["scenes"]
    if ([(s["scene_id"], s["asset_id"]) for s in scenes] != [(s.scene_id, s.asset_id) for s in plan.scenes]
            or any(type(s["frames"]) is not int or s["frames"] < max(1, s["minimum_frames"]) for s in scenes)
            or sum(s["frames"] for s in scenes) != target["frames"]):
        raise StaleRevision
    allocations = [dict(scene_id=s["scene_id"], asset_id=s["asset_id"], frames=s["frames"]) for s in scenes]
    return dict(schema="CreatorVariableRenderV1", binding=proposal["binding"], fps=target["fps"],
                total_frames=target["frames"], allocations=allocations,
                boundaries=list(accumulate(s["frames"] for s in scenes)),
                proposal_sha256=identity, timing_approval=approval)


def filter_graph(allocations, layouts):
    parts = []
    for index, (scene, (lines, size)) in enumerate(zip(allocations, layouts, strict=True)):
        graph = renderer.scene_filter(scene["frames"], "static", font_size=size, multiline=len(lines) > 1)
        for label in ("bg", "fg", "back", "front", "video"):
            graph = graph.replace(f"[{label}]", f"[{label}{index}]")
        parts.append(graph.replace("[0:v]", f"[{index}:v]").replace("textfile=caption.txt", f"textfile=caption-{index}.txt"))
        parts.append(f"[video{index}]trim=end_frame={scene['frames']},setpts=PTS-STARTPTS[s{index}]")
    inputs = "".join(f"[s{i}]" for i in range(len(allocations)))
    parts.append(f"{inputs}concat=n={len(allocations)}:v=1:a=0,settb=1/30,setpts=N[film]")
    return ";".join(parts)


def render_variable(plan, manifest, media, output, contract):
    work = output.parent
    scene_inputs = to_renderer_input(plan, manifest, media)["scenes"]
    font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc"
    layouts = [renderer.caption_layout.layout_caption(scene["caption"], font) for scene in scene_inputs]
    shutil.copyfile(font, work / "caption-font.ttc")
    command = [renderer.executable("ffmpeg"), "-v", "error", "-nostdin", "-n", "-filter_complex_threads", "1"]
    for index, (scene, (lines, _)) in enumerate(zip(scene_inputs, layouts, strict=True)):
        (work / f"caption-{index}.txt").write_text("\n".join(lines), encoding="utf-8")
        command.extend(["-threads", "1", "-loop", "1", "-framerate", "30", "-i", str(media / scene["asset_path"])])
    keys = "+".join(f"eq(n,{boundary})" for boundary in [0, *contract["boundaries"][:-1]])
    renderer.run([*command, "-filter_complex", filter_graph(contract["allocations"], layouts),
                  "-map", "[film]", "-an", "-fps_mode", "passthrough", "-c:v", "libx264",
                  "-pix_fmt", "yuv420p", "-color_range", "tv", "-threads", "2", "-preset", "fast", "-crf", "23",
                  "-force_key_frames", f"expr:{keys}", "-video_track_timescale", "30000",
                  "-map_metadata", "-1", "-movflags", "+faststart", str(output)], cwd=work)


def verify_variable(path, contract):
    verify_film(path, expected_frames=contract["total_frames"], required_keys=[0, *contract["boundaries"][:-1]])
