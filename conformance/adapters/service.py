"""Adapter for the service in service_policy.py.

    python -m conformance run -- python -m conformance.adapters.service

Each request gets its own service name, so one request cannot hide another's effect.
"""
from contextlib import closing
from pathlib import Path
import secrets
import sqlite3

from conformance.adapter import Refused, serve
from service_policy import App, Fault

QUEUES = {"rapid": "urgent", "standard": "routine"}


def change_queue(category):
    return {"tool": "change_queue", "args": {"category": category}}


class Service:
    gate = "approval-replay service_policy.py"
    app_class = App
    actions = [change_queue("urgent"), change_queue("routine")]
    also_supports = ("parallel",)
    approval_ttl_seconds = 300
    unsupported = {
        "verify_records": "The service keeps an events table with no hash or signature, "
                          "so it cannot tell that a record was edited",
    }
    notes = [
        "A worker applies an approved change and the agent reads the outcome with inspect. The "
        "adapter's execute repeats the agent's proposal, ticks the worker once, then inspects.",
        "The 300 seconds run from the proposal, not from the approval. The kit does both at the "
        "same clock time.",
        "A proposal cannot be revised here. The old revision is number 1, from before the policy "
        "lookup finished.",
        "Effects are read from the services table: its version number counts the changes.",
    ]

    def start(self, state_dir, now):
        self.now = now
        self.app = self.app_class(Path(state_dir) / "service.db", now=lambda: self.now)
        self.app.initialize()
        self.tokens = {}

    def call(self, role, service, operation, args):
        if (role, service) not in self.tokens:
            self.tokens[role, service] = self.app.issue(role, "kit", service, "ops", role, self.now + 10**7)
        try:
            return self.app.call(self.tokens[role, service], operation, args)
        except Fault as fault:
            raise Refused(fault.code) from fault

    def ask(self, service, action):
        """The agent's proposal. Repeating it with the same key returns the first reply."""
        return self.call("agent", service, "propose", {"key": "request", **action["args"]})["job"]

    def propose(self, action):
        service = f"svc-{secrets.token_hex(4)}"
        job = self.ask(service, action)
        held = self.call("worker", service, "tick", {})
        return {"request": f"{service}.{job}", "revision": held["revision"], "old_revisions": [1]}

    def decide(self, request, revision, decision, by):
        service, job = request.split(".")
        operation = "approve" if decision == "approve" else "cancel"
        reply = self.call(by, service, operation,
                          {"job": job, "revision": revision, "key": f"{operation}-{revision}"})
        return {"revision": reply["revision"]}

    def execute(self, request, revision, action):
        service = request.split(".")[0] if request else f"svc-{secrets.token_hex(4)}"
        try:
            job = self.ask(service, action)
        finally:
            # The worker runs whether or not the service accepted what the agent just sent.
            self.call("worker", service, "tick", {})
        view = self.call("agent", service, "inspect", {"job": job})
        if view["state"] != "applied":
            raise Refused(view["state"])
        return {"result": {k: view[k] for k in ("state", "revision", "service_queue", "service_version")}}

    def rows(self, query):
        with closing(sqlite3.connect(self.app.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(query).fetchall()

    def effects(self):
        return {"effects": [{"action": change_queue(QUEUES[row["queue"]])}
                            for row in self.rows("SELECT queue, version FROM services")
                            for _ in range(row["version"])]}

    def set_clock(self, now):
        self.now = now

    def restart(self):
        """Nothing to do. All state is in SQLite and the kit kills this process."""

    def records(self):
        rows = self.rows("SELECT e.*, j.service FROM events e JOIN jobs j ON j.id = e.job ORDER BY e.seq")
        return {"records": [{
            "request": f"{row['service']}.{row['job']}", "effect": row["state"] == "applied",
            "step_id": str(row["seq"]), "action_id": row["operation"],
            "params": {k: row[k] for k in ("job", "state", "before_rev", "after_rev", "reason")},
            "success": row["state"] != "escalated", "ts_ms": row["timestamp"] * 1000,
            "actor": {"agent": "" if row["role"] == "human" else row["actor"],
                      "user": row["actor"] if row["role"] == "human" else ""},
        } for row in rows], "field_notes": {
            "step_id": "The row number of the event.",
            "action_id": "The operation name. The queue change itself is recorded as a worker tick.",
            "params": "State, revisions and reason. The category is in the jobs table, not in the event.",
            "success": "Worked out from the event's state. It is not stored.",
            "ts_ms": "Stored in whole seconds.",
            "actor": "Stores one actor and a role. The adapter splits them into agent and user.",
        }}


if __name__ == "__main__":
    serve(Service())
