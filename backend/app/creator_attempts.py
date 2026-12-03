"""Durable single-dispatch reservations for reviewed Creator requests."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import re
import sqlite3

from backend.app.story_creation import StaleRevision, canonical
from backend.app.storyplan import StoryPlanError
from backend.app.hosted_dispatch import hosted_transport


# Reviewed R7 incident: the original factory rejected its arguments before entering the provider.
SPEECH_RECOVERY = "speech-recovery"
RECOVERY_INCIDENT = ("00000000000000000000000000000000", -1, -1, "0000000000000000000000000000000000000000000000000000000000000000", "0000000000000000000000000000000000000000000000000000000000000000")


def check_speech_recovery(db, project, revision, request_sha256):
    pid, story_revision, version, reviewed, original_sha = RECOVERY_INCIDENT
    if (project, revision, request_sha256) != (pid, story_revision, reviewed):
        raise StoryPlanError("This Speech request is outside the approved recovery scope.")
    head = db.execute("SELECT version FROM creator_mixed_heads WHERE project=?", (project,)).fetchone()
    current = db.execute("SELECT revision FROM projects WHERE id=?", (project,)).fetchone()
    if head != (version,) or current != (revision,):
        raise StaleRevision
    original = db.execute("""SELECT contract,status FROM creator_provider_attempts
                             WHERE project=? AND revision=? AND operation='speech'""",
                          (project, revision)).fetchone()
    if not original or original[1] != "failed" or sha256(original[0].encode()).hexdigest() != original_sha:
        raise StoryPlanError("The original failed Speech attempt does not match the reviewed incident.")
    return dict(operation="speech", contract_sha256=original_sha, collection_version=version,
                reason="confirmed_keyword_only_factory_failure")


def attempt_status(database, project, revision, operation):
    """Read an existing reservation without creating it during preview."""
    with closing(sqlite3.connect(database)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='creator_provider_attempts'").fetchone():
            return "not_reserved"
        row = db.execute("SELECT status FROM creator_provider_attempts WHERE project=? AND revision=? AND operation=?",
                         (project, revision, operation)).fetchone()
    return row[0] if row else "not_reserved"


def story_request_status(database, project, revision, digest):
    with closing(sqlite3.connect(database)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='creator_provider_attempts'").fetchone():
            return "not_reserved", False
        exact = db.execute("""SELECT status FROM creator_provider_attempts WHERE project=?
                            AND revision=? AND operation IN ('story','story-recovery')
                            AND json_extract(contract,'$.request_sha256')=?""",
                           (project, revision, digest)).fetchone()
        consumed = db.execute("""SELECT 1 FROM creator_provider_attempts WHERE project=?
                                AND revision=? AND operation IN ('story','story-recovery')""",
                              (project, revision)).fetchone()
    return (exact[0] if exact else "not_reserved"), bool(consumed)


class CreatorAttempts:
    def __init__(self, projects):
        self.projects = projects
        with closing(sqlite3.connect(projects.database)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS creator_provider_attempts (
                project TEXT NOT NULL, revision INTEGER NOT NULL, operation TEXT NOT NULL,
                contract TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY(project, revision, operation))""")

    def reserve(self, project, revision, operation, request_sha256, provider, model, limits, *, consent):
        if (consent is not True or (operation not in {"story", "story-recovery", "vision", "speech", SPEECH_RECOVERY} and not re.fullmatch(r"vision-batch-(?:[1-9]|1[0-9]|2[0-5])", operation))
                or not re.fullmatch("[0-9a-f]{64}", request_sha256) or not provider or not model or not limits):
            raise StoryPlanError("Confirm the exact provider request and its input limits.")
        self.projects._current(project, revision)
        with closing(sqlite3.connect(self.projects.database)) as db, db:
            linked = {}
            if operation == SPEECH_RECOVERY:
                db.execute("BEGIN IMMEDIATE")
                linked["recovery_of"] = check_speech_recovery(db, project, revision, request_sha256)
            contract = canonical(dict(request_sha256=request_sha256, provider=provider, model=model,
                                      limits=limits, consent=True, max_attempts=1, **linked))
            db.execute("INSERT OR IGNORE INTO creator_provider_attempts VALUES (?, ?, ?, ?, 'reserved')",
                       (project, revision, operation, contract))
            row = db.execute("SELECT contract,status FROM creator_provider_attempts WHERE project=? AND revision=? AND operation=?",
                             (project, revision, operation)).fetchone()
            if row != (contract, "reserved"):
                raise StoryPlanError("This project revision already has a different or consumed request reservation.")
        return contract

    @contextmanager
    def dispatch(self, project, revision, operation, contract):
        self.projects._current(project, revision)
        with closing(sqlite3.connect(self.projects.database)) as db, db:
            if operation == SPEECH_RECOVERY:
                db.execute("BEGIN IMMEDIATE")
                reviewed = json.loads(contract)
                if reviewed.get("recovery_of") != check_speech_recovery(db, project, revision, reviewed["request_sha256"]):
                    raise StoryPlanError("The Speech recovery linkage changed.")
            updated = db.execute("""UPDATE creator_provider_attempts SET status='dispatching'
                WHERE project=? AND revision=? AND operation=? AND contract=? AND status='reserved'""",
                                 (project, revision, operation, contract)).rowcount
            if updated != 1:
                raise StoryPlanError("This provider attempt is unavailable or has already been used.")
        status = "failed"
        try:
            self.projects._current(project, revision)
            reviewed = json.loads(contract)
            with hosted_transport(self.projects,operation,project,revision,reviewed["request_sha256"],
                                  reviewed["provider"],reviewed["model"]):
                yield
            status = "completed"
        finally:
            with closing(sqlite3.connect(self.projects.database)) as db, db:
                db.execute("""UPDATE creator_provider_attempts SET status=?
                    WHERE project=? AND revision=? AND operation=? AND contract=? AND status='dispatching'""",
                           (status, project, revision, operation, contract))
