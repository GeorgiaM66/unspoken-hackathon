"""Bounded Story diagnostics. No request or response content is recorded."""
from contextlib import closing
import json
import sqlite3


class StoryReceipt:
    def __init__(self, database, operation, project, revision, preview, held_micro_usd):
        self.database = database
        self.key = (operation, project, revision, preview["request_sha256"])
        self.phase = "pre_transport"
        self.data = {
            "model": preview["model"], "held_micro_usd": held_micro_usd,
            "estimated_micro_usd": preview["input_token_estimate"]*2+preview["completion_cap"]*10,
        }
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS creator_story_receipts (
                operation TEXT, project TEXT, revision INTEGER, digest TEXT, metadata TEXT NOT NULL,
                PRIMARY KEY(operation,project,revision,digest))""")
        self.record(phase=self.phase)

    def record(self, *, phase, **metadata):
        self.phase = phase
        self.data.update(metadata, phase=phase)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""INSERT INTO creator_story_receipts VALUES (?,?,?,?,?)
                ON CONFLICT(operation,project,revision,digest) DO UPDATE SET metadata=excluded.metadata""",
                (*self.key, json.dumps(self.data, separators=(",", ":"))))
