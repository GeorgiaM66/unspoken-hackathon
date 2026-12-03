from fractions import Fraction
import unittest
from unittest.mock import Mock

from backend.app.creator_mixed import MixedCreator, schedule
from backend.app.storyplan import StoryPlanError


class MixedCreatorScheduleTests(unittest.TestCase):
    def test_narration_phrase_captions_keep_connected_words_and_reading_floors(self):
        from types import SimpleNamespace
        from backend.app.creator_mixed import phrase_caption_track, reading_frames
        text="He stayed close by, so I was surprised by how quickly he got comfortable with me."
        claim=SimpleNamespace(claim_id="claim-1",text=text)
        context=SimpleNamespace(claims=lambda: [(None,claim)])
        timing=SimpleNamespace(spans=[("claim-1",0,480000)],silences=())
        cues=phrase_caption_track(context,timing,318)
        self.assertEqual(" ".join(line for _,_,_,lines in cues for line in lines),text)
        self.assertTrue(any("got comfortable" in line for _,_,_,lines in cues for line in lines))
        for _,start,end,lines in cues:
            self.assertGreaterEqual(end-start,reading_frames(lines,aligned=True))
        self.assertTrue(all(a[2]<=b[1] for a,b in zip(cues,cues[1:])))
        with self.assertRaisesRegex(StoryPlanError,"Readable caption timing cannot fit"):
            phrase_caption_track(context,timing,95)

    def test_voice_modes_reject_other_origins_and_unpinned_ai_voice(self):
        creator = MixedCreator.__new__(MixedCreator)
        creator.narrations = Mock()
        project = {"project_id": "project"}
        state = dict(script={"fixture": True}, direction={"fixture": True}, alignment={"fixture": True})
        for mode, audio, message in (
            ("ai_voice", {"origin": "user_authorized_local_wav"}, "Approve the script"),
            ("my_voice", {"origin": "authorized_ai_voice"}, "Approve the script"),
            ("ai_voice", {"origin": "authorized_ai_voice", "generation": {"voice": "marin", "model": "other"}}, "supported voice"),
        ):
            with self.subTest(mode=mode, audio=audio):
                creator.narrations._load.return_value = (None, ("story", "manifest"), dict(state, audio=audio))
                with self.assertRaisesRegex(StoryPlanError, message):
                    creator._voice(None, project, mode)

    def test_short_clip_stays_native_and_unused_assets_are_allowed(self):
        pool=[dict(kind="video",source_end="2")]+[dict(kind="photo",asset_id=str(i)) for i in range(10)]
        rows=schedule(pool)
        self.assertEqual(sum(n for _,n in rows),450)
        self.assertLessEqual(rows[0][1],60)
        self.assertLess(len(rows),len(pool))

    def test_infeasible_video_collection_fails_without_time_stretch(self):
        with self.assertRaisesRegex(StoryPlanError,"native speed"):
            schedule([dict(kind="video",source_end="5/2")])

    def test_abstract_reference_pacing_rebalances_without_reordering(self):
        items=[dict(kind="photo",asset_id=str(i)) for i in range(4)]
        rhythm={"profile":{"phase_cut_shares":[.8,.1,.1]}}
        original=schedule(items)
        shaped=schedule(items,reference=rhythm)
        self.assertNotEqual(original,shaped)
        self.assertEqual([a for a,_ in shaped],items)
        self.assertEqual(sum(n for _,n in shaped),450)

    def test_new_reference_density_changes_shots_but_respects_capacity(self):
        items=[dict(kind="photo",asset_id=str(i)) for i in range(8)]
        def plan(hold,capacity=180):
            return schedule(items,reference={"planner_version":2,"profile":{
                "median_hold_ms":hold,"phase_cut_shares":[.33,.34,.33]}},
                total_frames=360,still_limit=capacity)
        fast,slow=plan(1000),plan(4000)
        self.assertGreater(len(fast),len(slow))
        self.assertEqual(sum(n for _,n in slow),360)
        self.assertTrue(all(n>=24 for _,n in fast))
        constrained=plan(6000,90)
        self.assertEqual(len(constrained),4)
        self.assertTrue(all(n==90 for _,n in constrained))


    def test_validated_observation_beats_a_misleading_filename_and_uses_full_pool(self):
        pool=[dict(kind="photo",asset_id=f"photo-{i}",name="garden.png" if i==0 else f"opaque-{i}.png")
              for i in range(10)]
        visual={"photo-9":{"visual":{"observations":[{"category":"subject","term":"garden",
                          "certainty":"observed","standardized_term":None}]}}}
        result=schedule(pool,story=["I visited a garden."],evidence=visual)
        self.assertEqual(result[0][0]["asset_id"],"photo-9")
        self.assertEqual(sum(n for _,n in result),450)

    def test_conflicting_reviewed_location_is_excluded(self):
        from backend.app.creator_mixed import rank_assets
        pool=[dict(kind="photo",asset_id="bad",name="Berlin.png"),dict(kind="photo",asset_id="good",name="other.png")]
        visual={"bad":{"reviewed_location":"Madrid","visual":{"observations":[]}}}
        self.assertEqual([a["asset_id"] for a in rank_assets(pool,["I saw a train in Berlin."],visual)],["good"])
