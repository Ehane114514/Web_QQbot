"""Durable task state with explicit approval and fenced connector leases."""

import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from qq_common import DATA_ROOT


def instance_id():
    return os.environ.get("QQBOT_INSTANCE_ID", "default")


class TaskError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def string(value, label, limit=128):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise TaskError(f"invalid {label}")
    return value.strip()


def identifier(value, label):
    value = string(value, label, 64)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value):
        raise TaskError(f"invalid {label}")
    return value


class Queue:
    def __init__(self, path=None, instance=None, clock=time.time):
        self.path = path or DATA_ROOT / "agent-tasks.sqlite3"
        self.instance = identifier(instance or instance_id(), "instance_id")
        self.clock = clock

    @contextmanager
    def _db(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, instance_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, requester TEXT NOT NULL,
                    source TEXT NOT NULL, agent TEXT NOT NULL,
                    workspace_id TEXT NOT NULL, payload TEXT NOT NULL,
                    status TEXT NOT NULL, created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL, worker TEXT, run_id TEXT,
                    lease_until INTEGER, result TEXT,
                    UNIQUE(instance_id, idempotency_key)
                );
                CREATE TABLE IF NOT EXISTS task_events (
                    seq INTEGER PRIMARY KEY, task_id TEXT NOT NULL,
                    occurred_at INTEGER NOT NULL, action TEXT NOT NULL,
                    detail TEXT
                );
                CREATE INDEX IF NOT EXISTS tasks_poll
                    ON tasks (instance_id, status, agent, workspace_id, created_at);
            """)
            db.execute("BEGIN IMMEDIATE")
            now = int(self.clock())
            expired = db.execute(
                "SELECT id, status FROM tasks WHERE instance_id=? AND lease_until<=? "
                "AND status IN ('claimed','running','cancel_requested')", (self.instance, now)
            ).fetchall()
            for row in expired:
                # A lost lease before start can be retried. Running may have
                # already produced side effects, so preserve its run identifier.
                status = "queued" if row["status"] == "claimed" else "uncertain"
                db.execute("UPDATE tasks SET status=?, updated_at=?, lease_until=NULL WHERE id=?",
                           (status, now, row["id"]))
                self._event(db, row["id"], now, "lease_expired", status)
            yield db, now
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _event(db, task_id, now, action, detail=None):
        db.execute("INSERT INTO task_events(task_id,occurred_at,action,detail) VALUES(?,?,?,?)",
                   (task_id, now, action, detail))

    def _get(self, db, task_id):
        row = db.execute("SELECT * FROM tasks WHERE id=? AND instance_id=?",
                         (task_id, self.instance)).fetchone()
        if row is None:
            raise TaskError("task not found", 404)
        return dict(row)

    @staticmethod
    def _public(row):
        row = dict(row)
        row.pop("run_id", None)
        return row

    def create(self, *, requester, source, agent, workspace_id, payload, idempotency_key):
        agent = identifier(agent, "agent").lower()
        workspace_id = identifier(workspace_id, "workspace_id")
        requester = string(requester, "requester")
        idempotency_key = string(idempotency_key, "idempotency_key", 256)
        payload = string(payload, "payload", 16_000)
        with self._db() as (db, now):
            prior = db.execute("SELECT * FROM tasks WHERE instance_id=? AND idempotency_key=?",
                               (self.instance, idempotency_key)).fetchone()
            fields = (requester, source, agent, workspace_id, payload)
            if prior:
                if tuple(prior[k] for k in ("requester", "source", "agent", "workspace_id", "payload")) != fields:
                    raise TaskError("idempotency key already used for another request", 409)
                return self._public(prior)
            task_id = secrets.token_hex(16)
            db.execute(
                "INSERT INTO tasks(id,instance_id,idempotency_key,requester,source,agent,"
                "workspace_id,payload,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, self.instance, idempotency_key, *fields, "pending_approval", now, now))
            self._event(db, task_id, now, "created")
            return self._public(self._get(db, task_id))

    def list(self):
        with self._db() as (db, _):
            rows = db.execute("SELECT * FROM tasks WHERE instance_id=? ORDER BY created_at DESC, rowid DESC LIMIT 100",
                              (self.instance,))
            return [self._public(row) for row in rows]

    def info(self, task_id):
        with self._db() as (db, _):
            task = self._public(self._get(db, task_id))
            events = db.execute("SELECT occurred_at,action,detail FROM task_events WHERE task_id=? "
                                "ORDER BY seq DESC LIMIT 100", (task_id,)).fetchall()
            return {"task": task, "events": [dict(row) for row in reversed(events)]}

    def reserve_qq_notice(self, task_id, owner):
        """Reserve one delivery attempt for the current QQ owner."""
        with self._db() as (db, now):
            row = self._get(db, task_id)
            if (row["source"] != "qq" or row["requester"] != owner
                    or row["status"] not in ("succeeded", "failed", "cancelled")):
                return None
            if db.execute("SELECT 1 FROM task_events WHERE task_id=? AND action='qq_notice_attempt'",
                          (task_id,)).fetchone():
                return None
            self._event(db, task_id, now, "qq_notice_attempt")
            return self._public(row)

    def record_qq_notice(self, task_id, delivered):
        with self._db() as (db, now):
            self._get(db, task_id)
            self._event(db, task_id, now, "qq_notice_sent" if delivered else "qq_notice_unconfirmed")

    def moderate(self, task_id, action):
        with self._db() as (db, now):
            row = self._get(db, task_id)
            target = {"approve": "queued", "cancel": "cancelled"}[action]
            if action == "cancel" and row["status"] in ("running", "cancel_requested"):
                target = "cancel_requested"
            if row["status"] == target:
                return self._public(row)
            allowed = {"approve": {"pending_approval"}, "cancel": {"pending_approval", "queued", "claimed", "running"}}
            if row["status"] not in allowed[action]:
                raise TaskError("task cannot transition from its current status", 409)
            db.execute("UPDATE tasks SET status=?, updated_at=?, lease_until=? WHERE id=?",
                       (target, now, row["lease_until"] if target == "cancel_requested" else None, task_id))
            self._event(db, task_id, now, action)
            return self._public(self._get(db, task_id))

    def claim(self, worker, agent, workspace, seconds=90):
        worker = identifier(worker, "worker")
        agent = identifier(agent, "agent")
        workspace = identifier(workspace, "workspace_id")
        with self._db() as (db, now):
            row = db.execute(
                "SELECT id FROM tasks WHERE instance_id=? AND status='queued' "
                "AND agent=? AND workspace_id=? ORDER BY created_at, rowid LIMIT 1",
                (self.instance, agent, workspace)).fetchone()
            if row is None:
                return None
            task_id = row["id"]
            db.execute("UPDATE tasks SET status='claimed', worker=?, run_id=?, lease_until=?, updated_at=? WHERE id=?",
                       (worker, secrets.token_urlsafe(24), now + seconds, now, task_id))
            self._event(db, task_id, now, "claimed", worker)
            return self._get(db, task_id)

    def update(self, task_id, action, worker, run_id, *, result=None, detail=None):
        worker = identifier(worker, "worker")
        run_id = string(run_id, "run_id")
        with self._db() as (db, now):
            row = self._get(db, task_id)
            if row["worker"] != worker or row["run_id"] != run_id:
                raise TaskError("lease does not belong to this worker run", 409)
            target = {"start": "running", "complete": "succeeded", "fail": "failed"}.get(action)
            if action == "fail" and row["status"] in ("cancel_requested", "cancelled"):
                target = "cancelled"
            # Exact terminal retries are safe after the response was lost.
            if target == row["status"] and action in ("complete", "fail"):
                if result != row["result"]:
                    raise TaskError("terminal result already recorded", 409)
                return self._public(row)
            if action == "start" and row["status"] == "running":
                raise TaskError("run already started; do not start it again", 409)
            allowed = {"start": {"claimed"}, "renew": {"claimed", "running", "cancel_requested"},
                       "event": {"running"}, "complete": {"running", "uncertain"},
                       "fail": {"running", "uncertain", "cancel_requested"}}
            if row["status"] not in allowed[action]:
                raise TaskError("task cannot transition from its current status", 409)
            if action == "event":
                event = json.dumps(detail, ensure_ascii=False)
                if len(event) > 2000:
                    raise TaskError("event too large")
                if not db.execute("SELECT 1 FROM task_events WHERE task_id=? AND action='event' AND detail=?",
                                  (task_id, event)).fetchone():
                    self._event(db, task_id, now, action, event)
            else:
                if result is not None and (not isinstance(result, str) or len(result) > 32000):
                    raise TaskError("invalid result")
                expiry = None if action in ("complete", "fail") else now + 90
                db.execute("UPDATE tasks SET status=?, updated_at=?, lease_until=?, result=? WHERE id=?",
                           (target or row["status"], now, expiry, result, task_id))
                if action != "renew":
                    self._event(db, task_id, now, action)
            return self._public(self._get(db, task_id))
