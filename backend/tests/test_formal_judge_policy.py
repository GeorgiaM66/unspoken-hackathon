from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import json
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from backend.app import hosted_dispatch as dispatch
from backend.app.hosted_dispatch import FormalJudgePolicy, HostedDispatch, MODELS
from backend.app.storyplan import StoryPlanError


class FormalJudgeBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "shared.sqlite3"
        self.policy = FormalJudgePolicy(1_200_000, 6, 12, 6, 30, 6, 7, 500_000)
        self.now = 100_000
        self.clock = patch.object(dispatch.time, "time", side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.open = True

    def guard(self, principal="first", policy=None):
        return HostedDispatch(self.path, principal, {}, lambda: self.open, mode="judge", policy=policy)

    def args(self, guard, op, project, suffix=""):
        kind = guard.kind(op)
        provider, model = MODELS[kind]
        digest = sha256(f"{project}/{op}/{suffix}".encode()).hexdigest()
        preview = dict(request_sha256=digest, model=model, pool_sha256="a"*64, derivatives=[{}])
        self.assertTrue(guard.issue(op, project, 1, preview, 99))
        return op, project, 1, digest, provider, model

    def call(self, guard, op, project):
        args = self.args(guard, op, project)
        with guard.dispatch(*args):
            pass
        self.now += 65

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT * FROM hosted_ai_attempts ORDER BY principal,slot,operation").fetchall()

    def seed(self, principal, slot, op, project, held, status):
        kind = HostedDispatch.kind(op.split(":",1)[0])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO hosted_ai_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (principal,slot,op,project,1,sha256(f"{project}/{op}".encode()).hexdigest(),
                        *MODELS[kind],held,1,status))

    def test_default_retains_three_slots_and_existing_narrow_schema(self):
        old = self.guard()
        for i in range(3):
            self.call(old,"story",str(i))
        with self.assertRaisesRegex(StoryPlanError,"allowances"):
            self.call(old,"story","four")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIn("BETWEEN 1 AND 3",db.execute("SELECT sql FROM sqlite_master WHERE name='hosted_ai_attempts'").fetchone()[0])

    def test_widen_preserves_all_fields_and_old_runtime_can_reopen(self):
        self.guard()
        self.seed("second",1,"story","old",40_000,"uncertain")
        self.seed("second",2,"speech","another",55_000,"settled")
        before = self.rows()
        runtime = self.guard("second",self.policy)
        self.assertEqual(before,self.rows())
        for n in range(4):
            self.call(runtime,"speech",f"fresh{n}")
        self.assertNotEqual(before,self.rows())
        settled = [r for r in self.rows() if r[-1]=="settled"]
        self.assertEqual(len(settled),5)
        self.assertEqual(self.rows(),self.rows_after_reopen())
        self.assertFalse(self.guard("second").policy)

    def rows_after_reopen(self):
        self.guard("second",self.policy)
        return self.rows()

    def test_formal_limits_are_independent_and_include_uncertain_history(self):
        self.guard()
        self.seed("first",1,"story","old",40_000,"uncertain")
        strict=replace(self.policy,story_limit=1)
        first=self.guard("first",strict)
        second=self.guard("second",strict)
        with self.assertRaisesRegex(StoryPlanError,"operation allowance"):
            self.call(first,"story","fresh")
        self.call(second,"story","fresh")
        self.assertEqual([r[-1] for r in self.rows()],["uncertain","settled"])

    def test_workspace_protects_remaining_speech_budget_and_applies_cap(self):
        guard=self.guard(policy=replace(self.policy,workspace_micro=180_000,speech_limit=2))
        self.call(guard,"story","one")
        self.call(guard,"vision-batch-1","one")
        with self.assertRaisesRegex(StoryPlanError,"workspace"):
            self.call(guard,"vision-batch-2","one")
        self.call(guard,"speech","one")
        self.call(guard,"speech","two")
        self.assertEqual(sum(r[8] for r in self.rows()),170_000)

    def test_vision_and_paid_slot_caps(self):
        guard=self.guard(policy=FormalJudgePolicy(250_000,2,8,2,1,2,2,500_000))
        self.call(guard,"story","one")
        self.call(guard,"vision-batch-1","one")
        with self.assertRaisesRegex(StoryPlanError,"operation allowance"):
            self.call(guard,"vision-batch-2","one")
        self.call(guard,"story","two")
        with self.assertRaisesRegex(StoryPlanError,"already assigned"):
            self.call(guard,"story","three")

    def test_duplicate_uncertainty_and_cutoff(self):
        guard=self.guard(policy=self.policy)
        args=self.args(guard,"speech","one")
        with self.assertRaises(ValueError):
            with guard.dispatch(*args):
                raise ValueError("synthetic uncertain transport")
        self.assertEqual(self.rows()[0][-1],"uncertain")
        self.now+=65
        with self.assertRaises(StoryPlanError):
            with guard.dispatch(*args):
                self.fail("Duplicate dispatched")
        args=self.args(guard,"speech","two")
        self.now=self.policy.expires_at
        with self.assertRaises(StoryPlanError):
            with guard.dispatch(*args):
                self.fail("Expired request dispatched")
        self.assertFalse(self.guard(policy=self.policy).enabled())
        self.assertEqual(len(self.rows()),1)

    def test_concurrent_workspaces_cannot_cross_shared_ceiling(self):
        self.guard()
        self.seed("prior",1,"speech","old",9_940_000,"uncertain")
        first=self.guard("first",self.policy)
        second=self.guard("second",self.policy)
        attempts=[(g,self.args(g,"story",g.principal)) for g in (first,second)]
        start=Barrier(2)

        def reserve(data):
            guard,args=data
            start.wait()
            try:
                with guard.dispatch(*args):
                    return True
            except StoryPlanError as error:
                self.assertIn("shared AI spending cap",str(error))
                return False

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(reserve,attempts)),1)
        self.assertEqual(sum(r[8] for r in self.rows()),9_980_000)

    def test_kill_switch_and_mode_scope(self):
        guard=self.guard(policy=self.policy)
        args=self.args(guard,"story","one")
        self.open=False
        with self.assertRaises(StoryPlanError):
            with guard.dispatch(*args):
                self.fail("Killed request dispatched")
        self.assertEqual(self.rows(),[])
        with self.assertRaises(ValueError):
            HostedDispatch(self.path,"first",{},lambda:True,policy=self.policy)
        self.assertIsNone(HostedDispatch(self.path,"owner",{},lambda:False).policy)

    def test_policy_rejects_invalid_integers_bounds_and_contradictions(self):
        for field,value in (("workspace_micro",float("nan")),("workspace_micro",10_000_001),
                            ("paid_slots",True),("paid_slots",65),("story_limit",-1),
                            ("local_speech_limit",2),("saved_projects",0),("expires_at",0)):
            with self.subTest(field=field,value=value), self.assertRaises(ValueError):
                replace(self.policy,**{field:value})

    def test_policy_file_rejects_unknown_missing_and_duplicate_fields(self):
        path=self.path.with_suffix(".json")
        original_stat=Path.stat
        def stat(file,*a,**kw):
            if file==path:
                return type("Stat",(),{"st_mode":0o100640,"st_uid":0})()
            return original_stat(file,*a,**kw)
        with patch.object(Path,"stat",stat):
            for text in ("{}",'{"paid_slots":1,"paid_slots":2}',"[]","{nope}"):
                path.write_text(text)
                with self.assertRaises((TypeError,ValueError)):
                    FormalJudgePolicy.load(str(path))
            path.write_text(json.dumps(vars(self.policy)))
            self.assertEqual(FormalJudgePolicy.load(str(path)),self.policy)

    def test_ten_five_batch_workflows_with_historical_reservations(self):
        self.guard()
        self.seed("second",1,"story","a",40_000,"uncertain")
        self.seed("second",1,"story-recovery","a",40_000,"settled")
        self.seed("second",1,"vision-batch-1:"+"a"*64,"a",20_000,"settled")
        self.seed("second",1,"speech","a",55_000,"settled")
        self.seed("second",2,"story","b",40_000,"settled")
        self.seed("second",2,"speech","b",55_000,"settled")
        policy=FormalJudgePolicy(2_400_000,13,24,14,53,12,15,500_000)
        second=self.guard("second",policy)
        for i in range(10):
            project=f"fresh{i}"
            self.call(second,"story",project)
            for batch in range(1,6):
                self.call(second,f"vision-batch-{batch}",project)
            self.call(second,"speech",project)
        self.assertEqual(sum(r[8] for r in self.rows()),2_200_000)
        with self.assertRaisesRegex(StoryPlanError,"operation allowance"):
            self.call(second,"speech","overflow")


if __name__ == "__main__":
    unittest.main()

