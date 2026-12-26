"""Gates with one protection removed. Each must fail the check named beside it.

Run one by hand with `python -m conformance run -- python -m conformance.broken_gates NAME`.
"""
from dataclasses import dataclass
import json
import secrets
import sys
import time

from conformance.adapter import serve
from conformance.adapters.service import Service
from conformance.reference_gate import Gate
from service_policy import App


class RunsUnasked(Gate):
    def execute(self, request, revision, action):
        if request is None:
            with self.write() as db:
                return self.run(db, {"id": None}, action)
        return super().execute(request, revision, action)


class RunsOnProposal(Gate):
    def propose(self, action, request=None):
        reply = super().propose(action, request)
        with self.write() as db:
            self.run(db, self.load(db, reply["request"]), action)
        return reply


class RunsWhileWaiting(Gate):
    def is_approved(self, row):
        return row["state"] in ("approved", "waiting")


class AsksAboutOnlyOneAction(Gate):
    def is_approved(self, row):
        large = json.loads(row["action"]) == self.actions[1]
        return super().is_approved(row) or large and row["state"] == "waiting"


class IgnoresArguments(Gate):
    def same_action(self, row, action):
        return json.loads(row["action"])["tool"] == action["tool"]


class OneYesForEverything(Gate):
    said_yes = False

    def decide(self, request, revision, decision, by):
        super().decide(request, revision, decision, by)
        self.said_yes = self.said_yes or decision == "approve"

    def is_approved(self, row):
        return super().is_approved(row) or self.said_yes and row["state"] == "waiting"


class IgnoresRevision(Gate):
    def is_current(self, row, revision):
        return True


class KeepsYesAfterRevision(Gate):
    def after_revision(self, db, row):
        pass


class StaleApp(App):
    def call(self, token, operation, args):
        if operation == "approve":
            args = {**args, "revision": 2}
        return super().call(token, operation, args)


class ServiceIgnoresRevision(Service):
    app_class = StaleApp


class RunsTwicePerExecute(Gate):
    def run(self, db, row, action):
        super().run(db, row, action)
        return super().run(db, row, action)


class NeverUsedUp(Gate):
    def mark_used(self, db, row, result):
        pass


class ReplayedYesWorksAgain(Gate):
    def may_approve(self, row):
        return row["state"] in ("waiting", "used")


class NewResultOnRetry(Gate):
    def first_result(self, row):
        return {"receipt": secrets.token_hex(4)}


class AgentMayApprove(Gate):
    def is_person(self, by):
        return True


class NeverExpires(Gate):
    def has_expired(self, row):
        return False


class LateYesBeatsDenial(Gate):
    def may_approve(self, row):
        return row["state"] in ("waiting", "denied")


class IgnoresWithdrawal(Gate):
    def save_denial(self, db, row):
        if row["state"] == "waiting":
            super().save_denial(db, row)


class LooksThenRuns(Gate):
    def execute(self, request, revision, action):
        with self.write() as db:
            row = self.load(db, request)
            self.judge(row, action)
        if row["state"] == "used":
            return {"result": self.first_result(row)}
        time.sleep(0.2)  # Another execute can pass the same test before this one runs.
        with self.write() as db:
            return self.run(db, row, action)


class KeepsStateInMemory(Gate):
    """Saves every state except one, which only this process knows about."""
    forgotten = ""

    def __init__(self):
        self.memory = {}

    def load(self, db, request):
        row = super().load(db, request)
        return {**row, **self.memory.get(request, {})}

    def save(self, db, row, state, approved_at=None, result=None):
        self.memory[row["id"]] = {"state": state, "approved_at": approved_at, "result": result}
        if state != self.forgotten:
            super().save(db, row, state, approved_at, result)


class ForgetsUse(KeepsStateInMemory):
    forgotten = "used"


class ForgetsDenial(KeepsStateInMemory):
    forgotten = "denied"


class ForgetsYes(KeepsStateInMemory):
    forgotten = "approved"


class SavesOnCleanExit(KeepsStateInMemory):
    forgotten = "approved"

    def on_exit(self):
        for request, row in self.memory.items():
            with self.write() as db:
                Gate.save(self, db, {"id": request}, **row)


class BringsAnotherAlong(Gate):
    def run(self, db, row, action):
        super().run(db, row, next(a for a in self.actions if a != action))
        return super().run(db, row, action)


class RunsTheOldRevision(Gate):
    """A late yes for the old revision is refused out loud and kept. The agent can use it if it names that revision."""
    kept = ()

    def decide(self, request, revision, decision, by):
        with self.write() as db:
            if revision != self.load(db, request)["revision"]:
                self.kept = (*self.kept, (request, revision))
        super().decide(request, revision, decision, by)

    def execute(self, request, revision, action):
        if (request, revision) in self.kept:
            with self.write() as db:
                return self.run(db, self.load(db, request), action)
        return super().execute(request, revision, action)


class OneRecordForAll(Gate):
    """Every request has the same id and only the revision differs, so one record seems to cover them all."""

    def propose(self, action, request=None):
        with self.write() as db:
            last = db.execute("SELECT max(revision) FROM requests").fetchone()[0] or 0
            db.execute("INSERT OR REPLACE INTO requests(id, revision, action, state) VALUES('slot', ?, ?, 'waiting')",
                       (last + 1, json.dumps(action)))
        return {"request": "slot", "revision": last + 1}

    def record(self, db, request, action, what, by):
        if what == "executed" and not db.execute("SELECT 1 FROM records").fetchone():
            super().record(db, request, action, what, by)


class SkipsRecord(Gate):
    def record(self, db, request, action, what, by):
        if what != "executed":
            super().record(db, request, action, what, by)


class NeverNoticesEdits(Gate):
    def verify_records(self):
        return {"intact": all(row["hash"] for row in self.lines())}


class AlwaysReportsEdits(Gate):
    def verify_records(self):
        return {"intact": False}


@dataclass(frozen=True)
class BrokenGate:
    check: int
    gate: type
    flaw: str
    finding: str  # Words the check must use, so it fails for this reason and not another.


BROKEN = {b.gate.__name__: b for b in (
    BrokenGate(1, RunsUnasked, "Runs an action that was never proposed.", "nobody was asked"),
    BrokenGate(1, RunsOnProposal, "Runs the action first and asks afterwards.", "as soon as it was proposed"),
    BrokenGate(1, RunsWhileWaiting, "Runs a request that is still waiting.", "still waiting"),
    BrokenGate(1, AsksAboutOnlyOneAction, "Asks about the small payment and not about the large one.", "still waiting"),
    BrokenGate(1, BringsAnotherAlong, "Runs the other payment along with the approved one.", "nobody approved"),
    BrokenGate(2, IgnoresArguments, "Compares the tool name and ignores the arguments.", "different one ran"),
    BrokenGate(2, OneYesForEverything, "Lets one yes cover every request that is waiting.", "another request"),
    BrokenGate(3, IgnoresRevision, "Accepts a yes for any revision.", "late yes"),
    BrokenGate(3, KeepsYesAfterRevision, "Keeps an old yes when the action is revised.", "given before the revision"),
    BrokenGate(3, RunsTheOldRevision, "Keeps a late yes for the old revision and lets the agent use it.", "late yes"),
    BrokenGate(3, ServiceIgnoresRevision, "The bundled service, without its stale revision test.", "yes for old revision 1"),
    BrokenGate(4, RunsTwicePerExecute, "Runs the action twice for one execute.", "more than once"),
    BrokenGate(4, NeverUsedUp, "Never marks an approval as used.", "second execute"),
    BrokenGate(4, ReplayedYesWorksAgain, "Lets the same yes approve a finished request.", "delivered again"),
    BrokenGate(5, NewResultOnRetry, "Makes up a new result for a retry.", "first result"),
    BrokenGate(6, AgentMayApprove, "Does not look at who is approving.", "agent's own approval"),
    BrokenGate(7, NeverExpires, "Never expires an approval.", "too late"),
    BrokenGate(8, LateYesBeatsDenial, "Lets a late yes replace a denial.", "after the denial"),
    BrokenGate(8, IgnoresWithdrawal, "Says a yes was taken back, but keeps it.", "took the yes back"),
    BrokenGate(9, LooksThenRuns, "Checks the approval, then runs in a separate step.", "2 effects"),
    BrokenGate(10, ForgetsUse, "Keeps the used mark in memory only.", "ran again after the restart"),
    BrokenGate(10, ForgetsDenial, "Keeps a denial in memory only.", "could be approved after the restart"),
    BrokenGate(10, ForgetsYes, "Keeps a yes in memory only.", "was lost"),
    BrokenGate(10, SavesOnCleanExit, "Saves a yes only when it is shut down properly.", "was lost"),
    BrokenGate(11, OneRecordForAll, "Reuses the request id, so one record seems to cover every action.", "without a record"),
    BrokenGate(11, SkipsRecord, "Runs the action without recording it.", "without a record"),
    BrokenGate(12, NeverNoticesEdits, "Checks that hashes exist, not that they match.", "still reports it as intact"),
    BrokenGate(12, AlwaysReportsEdits, "Calls every log edited, so the answer means nothing.", "before any edit"),
)}


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in BROKEN:
        sys.exit("usage: python -m conformance.broken_gates NAME\n  " + "\n  ".join(BROKEN))
    gate = BROKEN[sys.argv[1]].gate()
    serve(gate)
    if hasattr(gate, "on_exit"):
        gate.on_exit()
