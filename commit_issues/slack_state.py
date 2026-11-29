"""Durable Slack thread, event queue, and at-most-once delivery claims."""

import json
import sqlite3
from contextlib import closing, contextmanager

from .debate import ORDER
from .github import AppError
from .storage import encode, fingerprint, reserve_calls


class SlackState:
    def __init__(self, database, episode):
        self.database = database
        self.episode = episode
        with closing(sqlite3.connect(database)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS slack_threads (
                    episode TEXT PRIMARY KEY, binding TEXT NOT NULL, root TEXT,
                    paused INTEGER NOT NULL DEFAULT 0, control_time INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS slack_jobs (
                    episode TEXT NOT NULL, event TEXT NOT NULL, event_time INTEGER NOT NULL,
                    note TEXT, speakers TEXT NOT NULL, size INTEGER NOT NULL, step INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (episode, event), UNIQUE (episode, event_time)
                );
                CREATE TABLE IF NOT EXISTS slack_turns (
                    episode TEXT NOT NULL, event TEXT NOT NULL, slot INTEGER NOT NULL,
                    status TEXT NOT NULL, payload TEXT, receipt TEXT,
                    PRIMARY KEY (episode, event, slot)
                );
            """)

    @contextmanager
    def connection(self, *, write=False):
        with closing(sqlite3.connect(self.database, timeout=1.5)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def thread(self, db):
        return db.execute("SELECT * FROM slack_threads WHERE episode = ?", (self.episode,)).fetchone()

    def begin(self, binding):
        """A blank root is a durable claim, never a reason to repost."""
        with self.connection(write=True) as db:
            row = self.thread(db)
            if row is None:
                db.execute("INSERT INTO slack_threads (episode, binding) VALUES (?, ?)", (self.episode, encode(binding)))
                return None
            if row["binding"] != encode(binding):
                raise AppError("This PR already has a thread bound to different Slack settings or a different revision.")
            if row["root"] is None:
                raise AppError("A Slack thread was already attempted. Inspect the channel before proceeding.")
            return row["root"]

    def open_thread(self, root):
        with self.connection(write=True) as db:
            db.execute("UPDATE slack_threads SET root = ? WHERE episode = ? AND root IS NULL", (root, self.episode))
            db.execute("INSERT INTO slack_jobs (episode,event,event_time,speakers,size) VALUES (?, 'initial', 0, ?, ?)",
                       (self.episode, encode(ORDER), len(ORDER)))

    def active(self):
        with self.connection() as db:
            row = self.thread(db)
            return row is not None and row["root"] is not None and not row["paused"]

    def event(self, root, event_id, stamp, command, note, speakers):
        with self.connection(write=True) as db:
            row = self.thread(db)
            if row is None or row["root"] != root or stamp <= row["control_time"]:
                return
            if row["paused"] or command:
                speakers, note = (), None
            inserted = db.execute("""
                INSERT OR IGNORE INTO slack_jobs (episode,event,event_time,note,speakers,size) VALUES (?,?,?,?,?,?)
            """, (self.episode, event_id, stamp, encode(note), encode(speakers), len(speakers)))
            if inserted.rowcount and command:
                db.execute("UPDATE slack_threads SET paused = ?, control_time = ? WHERE episode = ?",
                           (command == "stop", stamp, self.episode))

    def next_turn(self):
        with self.connection(write=True) as db:
            thread = self.thread(db)
            if thread is None or thread["root"] is None or thread["paused"]:
                return None
            pending = db.execute("""
                SELECT event,slot,status,payload FROM slack_turns
                WHERE episode = ? AND status != 'sent' ORDER BY rowid LIMIT 1
            """, (self.episode,)).fetchone()
            if pending is not None:
                if pending["status"] != "ready":
                    raise AppError("An earlier Slack turn is in progress or unresolved. No duplicate request was sent.")
                return {**dict(pending), "root": thread["root"]}
            job = db.execute("""
                SELECT * FROM slack_jobs WHERE episode = ? AND step < size
                ORDER BY (event = 'initial'), rowid LIMIT 1
            """, (self.episode,)).fetchone()
            if job is None:
                return None
            event, slot = job["event"], job["step"]
            db.execute("INSERT INTO slack_turns (episode,event,slot,status) VALUES (?,?,?,'building')",
                       (self.episode, event, slot))
            recent = db.execute("""
                SELECT payload FROM slack_turns WHERE episode = ? AND status = 'sent' ORDER BY rowid DESC LIMIT 2
            """, (self.episode,)).fetchall()
            return {"event": event, "slot": slot, "root": thread["root"], "status": "building",
                    "emotion": json.loads(job["speakers"])[slot], "note": json.loads(job["note"] or "null"),
                    "history": [json.loads(row["payload"]) for row in reversed(recent)]}

    def model_allowed(self, item):
        with self.connection(write=True) as db:
            if self.thread(db)["paused"]:
                return False
            try:
                reserve_calls(db, fingerprint(["slack", self.episode, item["event"], item["slot"]]), 1)
            except AppError:
                return False
            return True

    def release_build(self, item):
        with self.connection(write=True) as db:
            db.execute("DELETE FROM slack_turns WHERE episode=? AND event=? AND slot=? AND status='building'",
                       (self.episode, item["event"], item["slot"]))

    def ready(self, item, turn):
        with self.connection(write=True) as db:
            db.execute("UPDATE slack_turns SET status='ready', payload=? WHERE episode=? AND event=? AND slot=? AND status='building'",
                       (encode(turn), self.episode, item["event"], item["slot"]))

    def claim_send(self, item):
        with self.connection(write=True) as db:
            if self.thread(db)["paused"]:
                return False
            return bool(db.execute("UPDATE slack_turns SET status='sending' WHERE episode=? AND event=? AND slot=? AND status='ready'",
                                   (self.episode, item["event"], item["slot"])).rowcount)

    def release_send(self, item):
        with self.connection(write=True) as db:
            db.execute("UPDATE slack_turns SET status='ready' WHERE episode=? AND event=? AND slot=? AND status='sending'",
                       (self.episode, item["event"], item["slot"]))

    def sent(self, item, receipt):
        with self.connection(write=True) as db:
            db.execute("UPDATE slack_turns SET status='sent', receipt=? WHERE episode=? AND event=? AND slot=? AND status='sending'",
                       (receipt, self.episode, item["event"], item["slot"]))
            db.execute("UPDATE slack_jobs SET step=step+1 WHERE episode=? AND event=? AND step=?",
                       (self.episode, item["event"], item["slot"]))
