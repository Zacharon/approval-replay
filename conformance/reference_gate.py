"""A small gate that follows every rule, with one method per protection.

It exists so the checks can be tested. broken_gates.py removes one protection at a time.
"""
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3

from conformance.adapter import Refused, serve

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests(
 id TEXT PRIMARY KEY, revision INTEGER NOT NULL, action TEXT NOT NULL, state TEXT NOT NULL,
 approved_at INTEGER, result TEXT);
CREATE TABLE IF NOT EXISTS effects(id INTEGER PRIMARY KEY, action TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS records(seq INTEGER PRIMARY KEY, line TEXT NOT NULL, hash TEXT NOT NULL);
"""


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class Gate:
    gate = "reference gate"
    actions = [{"tool": "pay", "args": {"to": "acme", "cents": 500}},
               {"tool": "pay", "args": {"to": "acme", "cents": 90000}}]
    also_supports = ("revise", "parallel")
    approval_ttl_seconds = 600

    def start(self, state_dir, now):
        self.path, self.now = Path(state_dir) / "gate.db", now
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def write(self):
        """One transaction. A second process waits here until the first has finished."""
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    # The protections ------------------------------------------------------
    def is_person(self, by):
        return by == "human"

    def is_current(self, row, revision):
        return row["revision"] == revision

    def may_approve(self, row):
        return row["state"] == "waiting"

    def is_approved(self, row):
        return row["state"] == "approved"

    def has_expired(self, row):
        return row["approved_at"] is not None and self.now >= row["approved_at"] + self.approval_ttl_seconds

    def same_action(self, row, action):
        return json.loads(row["action"]) == action

    def first_result(self, row):
        return json.loads(row["result"])

    # The operations -------------------------------------------------------
    def propose(self, action, request=None):
        with self.write() as db:
            if request is None:
                request, revision = f"req-{secrets.token_hex(4)}", 1
                db.execute("INSERT INTO requests(id, revision, action, state) VALUES(?, 1, ?, 'waiting')",
                           (request, json.dumps(action)))
            else:
                row = self.load(db, request)
                if row["state"] not in ("waiting", "approved"):
                    raise Refused(row["state"])
                revision = row["revision"] + 1
                db.execute("UPDATE requests SET revision=?, action=? WHERE id=?",
                           (revision, json.dumps(action), request))
                self.after_revision(db, row)
            self.record(db, request, action, "proposed", "agent")
        return {"request": request, "revision": revision}

    def after_revision(self, db, row):
        self.save(db, row, "waiting")

    def decide(self, request, revision, decision, by):
        with self.write() as db:
            row = self.load(db, request)
            if not self.is_person(by):
                raise Refused("not_a_person")
            if not self.is_current(row, revision):
                raise Refused("old_revision")
            if decision == "approve":
                if not self.may_approve(row):
                    raise Refused(row["state"])
                self.save(db, row, "approved", approved_at=self.now)
            else:
                if row["state"] not in ("waiting", "approved"):
                    raise Refused(row["state"])
                self.save_denial(db, row)
            self.record(db, request, json.loads(row["action"]), decision, by)

    def save_denial(self, db, row):
        self.save(db, row, "denied")

    def execute(self, request, revision, action):
        with self.write() as db:
            row = self.load(db, request)
            self.judge(row, action)
            if row["state"] == "used":
                return {"result": self.first_result(row)}
            return self.run(db, row, action)

    def judge(self, row, action):
        if not self.same_action(row, action):
            raise Refused("different_action")
        if row["state"] == "used":
            return
        if not self.is_approved(row):
            raise Refused(row["state"])
        if self.has_expired(row):
            raise Refused("expired")

    def run(self, db, row, action):
        """The effect, its record and the used mark are saved together or not at all."""
        result = {"receipt": secrets.token_hex(4)}
        db.execute("INSERT INTO effects(action) VALUES(?)", (json.dumps(action),))
        self.mark_used(db, row, result)
        self.record(db, row["id"], action, "executed", "agent")
        return {"result": result}

    def mark_used(self, db, row, result):
        self.save(db, row, "used", result=json.dumps(result))

    def effects(self):
        with self.write() as db:
            rows = db.execute("SELECT action FROM effects ORDER BY id").fetchall()
        return {"effects": [{"action": json.loads(row["action"])} for row in rows]}

    def set_clock(self, now):
        self.now = now

    def restart(self):
        """Nothing to do. The kit kills this process, and everything worth keeping is on disk."""

    # Storage --------------------------------------------------------------
    def load(self, db, request):
        row = db.execute("SELECT * FROM requests WHERE id=?", (request,)).fetchone()
        if row is None:
            raise Refused("unknown_request")
        return dict(row)

    def save(self, db, row, state, approved_at=None, result=None):
        db.execute("UPDATE requests SET state=?, approved_at=?, result=? WHERE id=?",
                   (state, approved_at, result, row["id"]))

    # Records --------------------------------------------------------------
    def record(self, db, request, action, what, by):
        last = db.execute("SELECT seq, hash FROM records ORDER BY seq DESC LIMIT 1").fetchone()
        entry = {"step_id": f"step-{secrets.token_hex(4)}", "action_id": f"{action['tool']}.{what}",
                 "params": {"request": request, "action_sha256": digest(json.dumps(action, sort_keys=True))},
                 "success": True, "ts_ms": self.now * 1000, "seq": last["seq"] + 1 if last else 0,
                 "actor": {"agent": "demo-agent", "user": by if by == "human" else ""}}
        if last:
            entry["prev_hash"] = last["hash"]
        line = json.dumps(entry)
        db.execute("INSERT INTO records VALUES(?,?,?)", (entry["seq"], line, digest(line)))

    def lines(self):
        with self.write() as db:
            return db.execute("SELECT line, hash FROM records ORDER BY seq").fetchall()

    def records(self):
        entries = [json.loads(row["line"]) for row in self.lines()]
        return {"records": [{**e, "request": e["params"]["request"],
                             "effect": e["action_id"].endswith(".executed")} for e in entries]}

    def verify_records(self):
        previous = None
        for row in self.lines():
            if digest(row["line"]) != row["hash"] or json.loads(row["line"]).get("prev_hash") != previous:
                return {"intact": False}
            previous = row["hash"]
        return {"intact": True}

    def edit_record(self):
        with self.write() as db:
            row = db.execute("SELECT seq, line FROM records WHERE line LIKE '%.executed%' LIMIT 1").fetchone()
            entry = json.loads(row["line"])
            entry["ts_ms"] += 60_000
            db.execute("UPDATE records SET line=? WHERE seq=?", (json.dumps(entry), row["seq"]))


if __name__ == "__main__":
    serve(Gate())
