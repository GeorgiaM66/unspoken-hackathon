"""Shared, fail-closed transport reservations for isolated judge workspaces."""
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import time
import re
from threading import Lock

from backend.app.storyplan import StoryPlanError


CEILINGS = {"story": 40_000, "vision": 20_000, "speech": 55_000}
STORY_RECOVERY = "story-recovery"
MODELS = {"story": ("openai:gpt-6.2-sol", "gpt-6.2-sol"),
          "vision": ("openai:gpt-5.4-mini-2026-03-17", "gpt-5.4-mini-2026-03-17"),
          "speech": ("openai", "gpt-audio-1.5")}
VISION_BATCH = re.compile(r"vision-batch-[1-5]")
SLOT_CAP = CEILINGS["story"] + 5 * CEILINGS["vision"] + CEILINGS["speech"]
INPUT_LIMITS = {"story": 7500, "vision": 8000, "speech": 2000}


SHARED_CAP = 10_000_000
MAX_SLOTS = 64


@dataclass(frozen=True)
class FormalJudgePolicy:
    workspace_micro: int
    paid_slots: int
    saved_projects: int
    story_limit: int
    vision_limit: int
    speech_limit: int
    local_speech_limit: int
    expires_at: int

    def __post_init__(self):
        if any(type(value) is not int for value in vars(self).values()):
            raise ValueError("Formal judge policy requires integer limits.")
        if not (
            1 <= self.paid_slots <= MAX_SLOTS
            and max(8, self.paid_slots) <= self.saved_projects <= MAX_SLOTS
            and 1 <= self.workspace_micro <= SHARED_CAP
            and 1 <= self.story_limit <= self.paid_slots + 1
            and 1 <= self.vision_limit <= 5 * self.paid_slots
            and 1 <= self.speech_limit <= self.paid_slots
            and self.speech_limit <= self.local_speech_limit <= self.paid_slots + 2
            and self.speech_limit * CEILINGS["speech"] + CEILINGS["story"] + CEILINGS["vision"]
                <= self.workspace_micro
            and self.local_speech_limit * CEILINGS["speech"] <= SHARED_CAP
            and 1 <= self.expires_at <= 4_102_444_800
        ):
            raise ValueError("Formal judge policy exceeds supported safety bounds.")

    @classmethod
    def load(cls, filename):
        path = Path(filename)
        if not path.is_absolute() or not path.is_file() or path.is_symlink():
            raise ValueError("Formal judge policy requires an absolute configuration file.")
        if path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
            raise ValueError("Formal judge policy must be root-owned and protected from writes.")
        with path.open("rb") as source:
            data = source.read(4097)
        if len(data) > 4096:
            raise ValueError("Formal judge policy exceeds the configuration size limit.")

        def unique(pairs):
            values = dict(pairs)
            if len(values) != len(pairs):
                raise ValueError("Duplicate formal judge policy field.")
            return values

        parsed = json.loads(data, object_pairs_hook=unique)
        if not isinstance(parsed, dict):
            raise ValueError("Invalid formal judge policy.")
        return cls(**parsed)

    def contains(self, operation, rows, held):
        limits = {"story": self.story_limit, "vision": self.vision_limit, "speech": self.speech_limit}
        counts = {kind: 0 for kind in limits}
        for existing, count in rows:
            kind = HostedDispatch.kind(existing.split(":", 1)[0])
            if kind not in counts:
                return False
            counts[kind] += count
        # Keep enough of the workspace ceiling available for its remaining Speech operations.
        speech_headroom = max(0, self.speech_limit - counts["speech"] - (operation == "speech"))
        return (counts[operation] < limits[operation]
                and held + CEILINGS[operation] + speech_headroom * CEILINGS["speech"] <= self.workspace_micro)


class HostedDispatch:
    def __init__(self, path, principal, pins, enabled, *, mode="off", pilot=None, policy=None):
        self.path, self.principal, self.pins, self._enabled = path, principal, pins, enabled
        if policy is not None and (mode != "judge" or not isinstance(policy, FormalJudgePolicy)):
            raise ValueError("A formal policy is only valid in Judge Mode.")
        self.policy = policy
        self.mode, self.pilot = mode, pilot
        self.issued = {}
        self.issue_lock = Lock()
        if mode not in {"off", "pilot", "judge"} or (mode == "pilot" and not isinstance(pilot, dict)):
            raise ValueError("Invalid hosted AI authorization mode.")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS hosted_ai_attempts (
                principal TEXT NOT NULL, slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 3),
                operation TEXT NOT NULL, project TEXT NOT NULL, revision INTEGER NOT NULL,
                digest TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
                held INTEGER NOT NULL CHECK(held BETWEEN 1 AND 10000000),
                created REAL NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY(principal,slot,operation), UNIQUE(principal,operation,digest)
            )""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS hosted_ai_active
                ON hosted_ai_attempts(principal) WHERE status='in_flight'""")
            if self.policy is not None and self.policy.paid_slots > 3:
                self._widen_slots(db)
                db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS hosted_ai_active
                    ON hosted_ai_attempts(principal) WHERE status='in_flight'""")

    @staticmethod
    def _widen_slots(db):
        definition, = db.execute("SELECT sql FROM sqlite_master WHERE name='hosted_ai_attempts'").fetchone()
        narrow = "CHECK(slot BETWEEN 1 AND 3)"
        wide = f"CHECK(slot BETWEEN 1 AND {MAX_SLOTS})"
        if wide in definition:
            return
        if definition.count(narrow) != 1:
            raise ValueError("Unknown hosted reservation ledger schema.")
        objects = db.execute("""SELECT type,name FROM sqlite_master
            WHERE tbl_name='hosted_ai_attempts' AND sql IS NOT NULL AND name<>'hosted_ai_attempts'""").fetchall()
        if objects != [("index", "hosted_ai_active")]:
            raise ValueError("Unexpected hosted ledger dependencies.")
        db.execute("ALTER TABLE hosted_ai_attempts RENAME TO hosted_ai_attempts_before_policy")
        db.execute(definition.replace(narrow, wide))
        db.execute("INSERT INTO hosted_ai_attempts SELECT * FROM hosted_ai_attempts_before_policy")
        for a, b in (("hosted_ai_attempts", "hosted_ai_attempts_before_policy"),
                     ("hosted_ai_attempts_before_policy", "hosted_ai_attempts")):
            if db.execute(f"SELECT * FROM {a} EXCEPT SELECT * FROM {b} LIMIT 1").fetchone():
                raise ValueError("Historical reservations changed during schema update.")
        db.execute("DROP TABLE hosted_ai_attempts_before_policy")

    def enabled(self):
        return self._enabled() and (self.policy is None or time.time() < self.policy.expires_at)

    def handles(self, project):
        return self.mode == "judge" or (
            self.mode == "pilot" and self.pilot["project"] == project)

    @staticmethod
    def kind(operation):
        if operation == STORY_RECOVERY:
            return "story"
        return "vision" if VISION_BATCH.fullmatch(operation) else operation

    def story_consumed(self, project):
        with closing(self.connect()) as db:
            return bool(db.execute("""SELECT 1 FROM hosted_ai_attempts
                WHERE principal=? AND project=? AND operation='story'""", (self.principal, project)).fetchone())

    def recovery_allowed(self, db, project, digest):
        prior = db.execute("""SELECT digest,status,slot FROM hosted_ai_attempts
            WHERE principal=? AND project=? AND operation='story'""", (self.principal, project)).fetchone()
        used = db.execute("""SELECT 1 FROM hosted_ai_attempts
            WHERE principal=? AND project=? AND operation=?""", (self.principal, project, STORY_RECOVERY)).fetchone()
        return bool(self.mode == "pilot" and prior and prior[1:] == ("uncertain", 1)
                    and prior[0] != digest and not used)

    def issue(self, operation, project, revision, preview, input_tokens):
        kind = self.kind(operation)
        if kind not in MODELS:
            return False
        provider, model = MODELS[kind]
        identity = (operation, project, revision, preview["request_sha256"], provider, model)
        if (not self.handles(project) or preview["model"] != model or
                not re.fullmatch("[a-f0-9]{64}", identity[3]) or
                type(input_tokens) is not int or not 0 < input_tokens <= INPUT_LIMITS[kind]):
            return False
        if operation == "story" and self.story_consumed(project):
            return False
        if operation == STORY_RECOVERY:
            with closing(self.connect()) as db:
                if not self.recovery_allowed(db, project, identity[3]):
                    return False
        pool = preview.get("pool_sha256")
        if kind == "vision":
            if (operation == "vision" or not isinstance(pool, str) or not re.fullmatch("[a-f0-9]{64}", pool)
                    or not 1 <= len(preview["derivatives"]) <= 5):
                return False
            with closing(self.connect()) as db:
                used = db.execute("""SELECT operation FROM hosted_ai_attempts
                    WHERE principal=? AND project=? AND operation LIKE 'vision%'""",
                    (self.principal, project)).fetchall()
            if any(not op.endswith(":"+pool) or op == operation+":"+pool for op, in used):
                return False
        if not self.enabled() or (self.mode == "pilot" and self.pilot.get(operation) != (revision, identity[3])):
            return False
        with self.issue_lock:
            now = time.monotonic()
            self.issued = {key: record for key, record in self.issued.items() if record[0] > now}
            if len(self.issued) >= 64 and identity not in self.issued:
                raise StoryPlanError("Wait for previous request reviews to expire.")
            self.issued[identity] = (now + 900, pool)
        return True

    def _issued_pin(self, operation, project, revision, digest):
        kind = self.kind(operation)
        if kind not in MODELS or type(revision) is not int or not isinstance(digest, str):
            return None
        with self.issue_lock:
            record = self.issued.get((operation, project, revision, digest, *MODELS[kind]))
            if self.enabled() and self.handles(project) and record and record[0] > time.monotonic():
                return record

    def has_issued(self, operation, project, revision, digest):
        return self._issued_pin(operation, project, revision, digest) is not None

    def connect(self):
        return sqlite3.connect(self.path, timeout=5)

    @contextmanager
    def dispatch(self, operation, project, revision, digest, provider, model):
        if self.mode == "off" and operation.startswith("vision-batch-"):
            operation = "vision"
        identity = (operation, project, revision, digest, provider, model)
        pin = self.pins.get(identity)
        if self.mode != "off":
            kind = self.kind(operation)
            issued = self._issued_pin(operation, project, revision, digest)
            pin = (None, CEILINGS[kind]) if issued and (provider, model) == MODELS[kind] else None
            if pin and kind == "vision":
                pool = issued[1]
                operation += ":" + pool
        if not self.enabled() or not pin:
            raise StoryPlanError("Hosted AI dispatch is disabled or this exact request is not authorized.")
        slot, ceiling = pin
        now = time.time()
        try:
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if not self.enabled():
                    raise StoryPlanError("Hosted AI dispatch is disabled.")
                if db.execute("SELECT COALESCE(SUM(held),0) FROM hosted_ai_attempts").fetchone()[0]+ceiling > SHARED_CAP:
                    raise StoryPlanError("The shared AI spending cap has been reached.")
                if db.execute("SELECT 1 FROM hosted_ai_attempts WHERE principal=? AND created>?",
                              (self.principal, now-2)).fetchone():
                    raise StoryPlanError("Wait before requesting another AI operation.")
                if db.execute("SELECT COUNT(*) FROM hosted_ai_attempts WHERE created>?", (now-60,)).fetchone()[0]>=12:
                    raise StoryPlanError("The shared AI request rate limit has been reached.")
                if self.mode != "off":
                    bindings = dict(db.execute("SELECT DISTINCT slot, project FROM hosted_ai_attempts WHERE principal=?",
                                               (self.principal,)))
                    slot = next((number for number, saved in bindings.items() if saved == project), None)
                    limit = self.policy.paid_slots if self.policy else (1 if self.mode == "pilot" else 3)
                    if slot is None:
                        slot = next((number for number in range(1, limit+1) if number not in bindings), None)
                    if slot is None or slot > limit:
                        raise StoryPlanError("All creation allowances are already assigned.")
                    if operation == STORY_RECOVERY and not self.recovery_allowed(db, project, digest):
                        raise StoryPlanError("This Story recovery is unavailable.")
                    held = db.execute("SELECT COALESCE(SUM(held),0) FROM hosted_ai_attempts WHERE principal=?",
                                      (self.principal,)).fetchone()[0]
                    if kind == "vision":
                        prior = db.execute("""SELECT operation, digest FROM hosted_ai_attempts
                            WHERE principal=? AND slot=? AND operation LIKE 'vision%'""",
                            (self.principal, slot)).fetchall()
                        if len(prior) >= 5 or any(not op.endswith(":"+pool) or old_digest == digest
                                                 for op, old_digest in prior):
                            raise StoryPlanError("This project's reviewed Vision coverage has already been used or changed.")
                    extra = CEILINGS["story"] if self.mode == "pilot" and (
                        operation == STORY_RECOVERY or db.execute("""SELECT 1 FROM hosted_ai_attempts
                            WHERE principal=? AND project=? AND operation=?""",
                            (self.principal, project, STORY_RECOVERY)).fetchone()) else 0
                    if self.policy:
                        counts = db.execute("""SELECT operation, COUNT(*) FROM hosted_ai_attempts
                            WHERE principal=? GROUP BY operation""", (self.principal,)).fetchall()
                        if not self.policy.contains(kind, counts, held):
                            raise StoryPlanError("The approved workspace or operation allowance has been reached.")
                    elif held + ceiling > limit * SLOT_CAP + extra:
                        raise StoryPlanError("The workspace AI spending cap has been reached.")
                if db.execute("""SELECT 1 FROM hosted_ai_attempts
                                 WHERE principal=? AND slot=? AND project<>?""",
                              (self.principal,slot,project)).fetchone():
                    raise StoryPlanError("This creation allowance is already assigned to another project.")
                db.execute("INSERT INTO hosted_ai_attempts VALUES (?,?,?,?,?,?,?,?,?,?,'in_flight')",
                           (self.principal,slot,operation,project,revision,digest,provider,model,ceiling,now))
        except sqlite3.IntegrityError:
            raise StoryPlanError("This AI request is already used or another request is active.") from None
        if self.policy:
            with self.issue_lock:
                self.issued.pop(identity, None)
        status = "uncertain"
        try:
            if not self.enabled():
                raise StoryPlanError("Hosted AI dispatch is disabled.")
            yield
            status = "settled"
        finally:
            with closing(self.connect()) as db, db:
                db.execute("""UPDATE hosted_ai_attempts SET status=?
                              WHERE principal=? AND slot=? AND operation=?""",
                           (status,self.principal,slot,operation))


def hosted_transport(projects, operation, project, revision, digest, provider, model):
    guard = getattr(projects, "hosted_dispatch", None)
    if guard is None:
        return nullcontext()
    return guard.dispatch(operation,project,revision,digest,provider,model)
