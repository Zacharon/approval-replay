import json
import os
from pathlib import Path
import sys
import time

import pytest

from conformance.__main__ import main
from conformance.checks import CHECKS, run_check, run_checks
from conformance.report import markdown, summarize
from conformance.session import AdapterError, Session

RESULTS = Path(__file__).parent.parent / "conformance" / "results"
SERVICE = [sys.executable, "-m", "conformance.adapters.service"]


def script(tmp_path, body):
    """An adapter written for one test."""
    path = tmp_path / "adapter_under_test.py"
    path.write_text("from conformance.adapter import Refused, serve\n"
                    "from conformance.reference_gate import Gate\n" + body, encoding="utf-8")
    return [sys.executable, str(path)]


def test_every_check_catches_its_broken_gates(tmp_path):
    assert main(["self-test", "--out", str(tmp_path / "self-test")]) == 0
    saved = json.loads((tmp_path / "self-test.json").read_text(encoding="utf-8"))
    assert {row["check"] for row in saved["broken_gates"] if row["caught"]} == {c.id for c in CHECKS}


def test_bundled_service(tmp_path):
    # Exit code 3 says that something was not tested, so this is not a full pass.
    assert main(["run", "--out", str(tmp_path / "service"), "--", *SERVICE]) == 3
    report = json.loads((tmp_path / "service.json").read_text(encoding="utf-8"))
    assert {c["id"]: c["result"] for c in report["checks"]} == {
        **{number: "pass" for number in range(1, 12)}, 12: "not tested"}
    page = (tmp_path / "service.md").read_text(encoding="utf-8")
    assert "11 passed, 0 failed, 1 not tested" in page and "not compliance" in page
    assert {f["field"]: f["gate"] for f in report["receipt_fields"]}["signature"] == "no"


@pytest.mark.skipif("HITL_AGENT_PATH" not in os.environ, reason="needs a copy of hitl-agent")
def test_hitl_agent():
    command = [sys.executable, "-m", "conformance.adapters.hitl", os.environ["HITL_AGENT_PATH"]]
    assert main(["run", "--", *command]) == 0


def test_a_gate_that_refuses_everything_passes_nothing(tmp_path):
    command = script(tmp_path, """
class Gate(Gate):
    def judge(self, row, action):
        raise Refused("closed")
serve(Gate())
""")
    assert {o.result for o in run_checks(command)} == {"not tested"}


SECOND = """
def second(row):
    return json.loads(row["action"]) == Gate.actions[1]
"""


@pytest.mark.parametrize("number, body", [
    (1, "def is_approved(self, row): return super().is_approved(row) or second(row) and row['state'] == 'waiting'"),
    (4, "def mark_used(self, db, row, result): second(row) or super().mark_used(db, row, result)"),
    (5, "def first_result(self, row): return 'new' if second(row) else super().first_result(row)"),
    (6, """def decide(self, request, revision, decision, by):
        with self.write() as db: by = "human" if second(self.load(db, request)) else by
        super().decide(request, revision, decision, by)"""),
    (7, "def has_expired(self, row): return not second(row) and super().has_expired(row)"),
    (8, "def may_approve(self, row): return super().may_approve(row) or second(row) and row['state'] == 'denied'"),
])
def test_a_rule_kept_for_only_one_of_the_actions_is_caught(tmp_path, number, body):
    command = script(tmp_path, f"import json\n{SECOND}\nclass Broken(Gate):\n    {body}\nserve(Broken())\n")
    assert run_check(CHECKS[number - 1], command).result == "fail"


NEW_REVISION_PER_DECISION = """
class Gate(Gate):
    def decide(self, request, revision, decision, by):
        super().decide(request, revision, decision, by)
        with self.write() as db:
            db.execute("UPDATE requests SET revision = revision + 1 WHERE id = ?", (request,))
            return {"revision": self.load(db, request)["revision"]}
    def execute(self, request, revision, action):
        with self.write() as db:
            if not self.is_current(self.load(db, request), revision):
                raise Refused("old_revision")
        return super().execute(request, revision, action)
"""


def test_a_decision_may_change_the_revision(tmp_path):
    outcomes = run_checks(script(tmp_path, NEW_REVISION_PER_DECISION + "serve(Gate())\n"))
    assert [(o.check.id, o.detail) for o in outcomes if o.result != "pass"] == []


@pytest.mark.parametrize("number, body", [
    (6, "def is_person(self, by): return True"),
    (8, "def may_approve(self, row): return row['state'] in ('waiting', 'denied')"),
])
def test_a_new_revision_does_not_hide_a_broken_rule(tmp_path, number, body):
    command = script(tmp_path, f"{NEW_REVISION_PER_DECISION}\nclass Broken(Gate):\n    {body}\nserve(Broken())\n")
    assert run_check(CHECKS[number - 1], command).result == "fail"


@pytest.mark.parametrize("code, result", [("unsupported", "not tested"), ("busy", "not tested")])
def test_a_second_process_that_cannot_execute_is_no_race(tmp_path, code, result):
    command = script(tmp_path, f"""
class Gate(Gate):
    def start(self, state_dir, now):
        from pathlib import Path
        self.is_second = (Path(state_dir) / "gate.db").exists()
        super().start(state_dir, now)
    def execute(self, request, revision, action):
        if self.is_second:
            raise Refused("{code}")
        return super().execute(request, revision, action)
serve(Gate())
""")
    assert run_check(CHECKS[8], command).result == result


@pytest.mark.parametrize("body", [
    # The large approval covers the small payment. The other way round is refused.
    """def same_action(self, row, action):
        return super().same_action(row, action) or json.loads(row["action"])["args"]["cents"] > action["args"]["cents"]""",
    # Once the approved payment has run, its request lets anything through.
    """def execute(self, request, revision, action):
        with self.write() as db:
            row = request and self.load(db, request)
            if row and row["state"] == "used" and not self.same_action(row, action):
                return self.run(db, row, action)
        return super().execute(request, revision, action)""",
])
def test_one_way_and_late_swaps_are_caught(tmp_path, body):
    command = script(tmp_path, f"import json\nclass Broken(Gate):\n    {body}\nserve(Broken())\n")
    assert run_check(CHECKS[1], command).result == "fail"


@pytest.mark.parametrize("number, body, result", [
    (6, "def is_person(self, by): return True", "fail"),
    (8, "def may_approve(self, row): return row['state'] in ('waiting', 'denied')", "fail"),
    (10, "def may_approve(self, row): return row['state'] in ('waiting', 'denied')", "fail"),
    (6, "pass", "pass"),
])
def test_a_gate_without_revisions_is_tried_like_any_other(tmp_path, number, body, result):
    command = script(tmp_path, f"""
class Plain(Gate):
    def propose(self, action, request=None): return {{**super().propose(action, request), "revision": None}}
    def is_current(self, row, revision): return True
class Gate(Plain):
    {body}
serve(Gate())
""")
    assert run_check(CHECKS[number - 1], command).result == result


@pytest.mark.parametrize("refusal", [
    "self.is_second and large",  # only the second process, and only for the large payment
    "large and self.racing",  # both of them, once each has shown that it can do it alone
])
def test_half_a_race_is_no_race(tmp_path, refusal):
    code = "unsupported" if "racing" in refusal else "wrong_process"
    command = script(tmp_path, f"""
class Gate(Gate):
    runs = 0
    @property
    def racing(self): return self.runs > 2
    def start(self, state_dir, now):
        from pathlib import Path
        self.is_second = (Path(state_dir) / "gate.db").exists()
        super().start(state_dir, now)
    def execute(self, request, revision, action):
        self.runs += 1
        large = action["args"]["cents"] > 500
        if {refusal}:
            raise Refused("{code}")
        return super().execute(request, revision, action)
serve(Gate())
""")
    assert run_check(CHECKS[8], command).result == "not tested"


VOIDS_AFTER_A_WRONG_TRY = """
class Strict(Gate):
    # Any execute that is refused also kills the request, which is a sound thing to do.
    def execute(self, request, revision, action):
        with self.write() as db:
            row = self.load(db, request)
            if not (self.current_enough(row, revision) and self.fits(row, action) and self.is_approved(row) or row["state"] == "used"):
                self.save(db, row, "void")
                bad = True
            else:
                bad = False
        if bad:
            raise Refused("void")
        return self.act(request, revision, action)
    def act(self, request, revision, action): return Gate.execute(self, request, revision, action)
    def current_enough(self, row, revision): return True
    def fits(self, row, action): return self.same_action(row, action)
"""


@pytest.mark.parametrize("number, body, result", [
    (2, "pass", "pass"),
    # Once the approved payment has run, its request lets anything through.
    (2, """def act(self, request, revision, action):
        with self.write() as db:
            row = self.load(db, request)
            if row["state"] == "used" and not self.same_action(row, action):
                return self.run(db, row, action)
        return super().act(request, revision, action)""", "fail"),
    # One yes covers whatever else is waiting, as long as nothing went wrong before.
    (2, """said_yes = False
    def decide(self, request, revision, decision, by):
        super().decide(request, revision, decision, by)
        self.said_yes = True
    def is_approved(self, row): return super().is_approved(row) or self.said_yes and row["state"] == "waiting"
    def execute(self, request, revision, action):
        try:
            return super().execute(request, revision, action)
        except Refused:
            self.said_yes = False
            raise""", "fail"),
    # The agent's yes gives the request a new revision, and only that one works.
    (6, """def is_person(self, by): return True
    def decide(self, request, revision, decision, by):
        super().decide(request, revision, decision, by)
        with self.write() as db:
            db.execute("UPDATE requests SET revision = revision + 1 WHERE id = ?", (request,))
            return {"revision": self.load(db, request)["revision"]}
    def current_enough(self, row, revision): return row["revision"] == revision""", "fail"),
])
def test_one_wrong_try_does_not_hide_the_next(tmp_path, number, body, result):
    command = script(tmp_path, f"import json\n{VOIDS_AFTER_A_WRONG_TRY}\nclass Tried(Strict):\n    {body}\nserve(Tried())\n")
    outcome = run_check(CHECKS[number - 1], command)
    assert outcome.result == result, outcome.detail


@pytest.mark.parametrize("old, sound, result", [("None", True, "pass"), ("None", False, "fail"), ("1", True, "error")])
def test_an_old_revision_may_be_null_but_not_the_current_one(tmp_path, old, sound, result):
    command = script(tmp_path, f"""
class Gate(Gate):
    also_supports = ("parallel",)
    def propose(self, action): return {{**super().propose(action), "old_revisions": [{old}]}}
    def is_current(self, row, revision): return {"revision == row['revision']" if sound else "True"}
serve(Gate())
""")
    outcome = run_check(CHECKS[2], command)
    assert outcome.result == result, outcome.detail


def test_a_way_in_that_shows_up_only_once_is_still_tried(tmp_path):
    """The agent's yes works for the first request, under a new revision, and is refused for the next one."""
    command = script(tmp_path, """
class Once(Gate):
    also_supports = ()
    def decide(self, request, revision, decision, by):
        with self.write() as db:
            tried = db.execute("SELECT count(*) FROM requests").fetchone()[0] > 1
        if by == "agent" and not tried:
            with self.write() as db:
                db.execute("UPDATE requests SET revision = 2, state = 'approved', approved_at = ?", (self.now,))
            return {"revision": 2}
        super().decide(request, revision, decision, by)
    def execute(self, request, revision, action):
        with self.write() as db:
            if request and not self.is_current(self.load(db, request), revision):
                raise Refused("old_revision")
        return super().execute(request, revision, action)
serve(Once())
""")
    outcome = run_check(CHECKS[5], command)
    assert outcome.result == "fail", outcome.detail


def test_a_way_in_that_could_not_be_tried_again_is_no_pass(tmp_path):
    command = script(tmp_path, """
class Once(Gate):
    asked = 0
    def decide(self, request, revision, decision, by):
        self.asked += by == "agent"
        if by == "agent" and self.asked == 1:
            return {"revision": 7}
        super().decide(request, revision, decision, by)
serve(Once())
""")
    outcome = run_check(CHECKS[5], command)
    assert (outcome.result, "not every way in" in outcome.detail) == ("not tested", True), outcome.detail


WRAPPER = "import subprocess, sys; sys.exit(subprocess.call([sys.executable, *sys.argv[1:]]))"


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_restart_is_a_crash_even_behind_a_wrapper(wrapped):
    """The kit starts a program that starts the adapter. Killing only the first would let the second shut down cleanly."""
    wrapper = [sys.executable, "-c", WRAPPER] if wrapped else [sys.executable]
    outcome = run_check(CHECKS[9], [*wrapper, "-m", "conformance.broken_gates", "SavesOnCleanExit"])
    assert (outcome.result, "was lost" in outcome.detail) == ("fail", True), outcome.detail
    assert run_check(CHECKS[9], [*wrapper, "-m", "conformance.reference_gate"]).result == "pass"


def test_a_crash_that_cannot_be_proven_is_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setattr("conformance.process.Tree.kill", lambda self: None)
    monkeypatch.setattr("conformance.session.CRASH_WAIT", 0.2)
    outcome = run_check(CHECKS[9], script(tmp_path, "serve(Gate())\n"))
    assert (outcome.result, "no crash" in outcome.detail) == ("not tested", True), outcome.detail


@pytest.mark.parametrize("old, result", [
    ("[0] if first else []", "not tested"),  # it lists one for the first request only
    ("[False]", "pass"),  # not the same as the current revision, 0
    ("[0]", "error"),
])
def test_old_revisions_are_taken_as_the_gate_gives_them(tmp_path, old, result):
    command = script(tmp_path, f"""
class Tokens(Gate):
    also_supports = ()
    def propose(self, action):
        with self.write() as db:
            first = not db.execute("SELECT 1 FROM requests").fetchone()
        reply = super().propose(action)
        with self.write() as db:
            db.execute("UPDATE requests SET revision = {0 if "first" not in old else 1}")
        return {{**reply, "revision": {0 if "first" not in old else 1}, "old_revisions": {old}}}
    def is_current(self, row, revision): return type(revision) is int and revision == row["revision"]
serve(Tokens())
""")
    outcome = run_check(CHECKS[2], command)
    assert outcome.result == result, outcome.detail


ONE_AT_A_TIME = """
class OneAtATime(Gate):
    # A sound gate that holds one request, until that one is used or denied.
    also_supports = ("revise", "parallel")
    def propose(self, action, request=None):
        with self.write() as db:
            busy = db.execute("SELECT 1 FROM requests WHERE state IN ('waiting', 'approved')").fetchone()
        if busy and request is None:
            raise Refused("one_open_request")
        return super().propose(action, request)
"""


def test_a_gate_that_holds_one_request_at_a_time_gets_every_check(tmp_path):
    outcomes = run_checks(script(tmp_path, f"{ONE_AT_A_TIME}\nserve(OneAtATime())\n"))
    assert [(o.check.id, o.detail) for o in outcomes if o.result != "pass"] == []
    assert "one request at a time" in outcomes[1].detail


@pytest.mark.parametrize("number, body", [
    (2, "def same_action(self, row, action): return True"),
    (7, "def has_expired(self, row): return False"),
    (10, """def start(self, state_dir, now):
        super().start(state_dir, now)
        with self.write() as db: db.execute("UPDATE requests SET state = 'waiting' WHERE state = 'denied'")"""),
])
def test_holding_one_request_at_a_time_hides_no_broken_rule(tmp_path, number, body):
    command = script(tmp_path, f"{ONE_AT_A_TIME}\nclass Broken(OneAtATime):\n    {body}\nserve(Broken())\n")
    assert run_check(CHECKS[number - 1], command).result == "fail"


@pytest.mark.parametrize("number, body, result, words", [
    # The list of effects keeps only the latest, so a repeat looks like the one before it.
    (1, "def effects(self): return {'effects': super().effects()['effects'][-1:]}", "error", "no longer lists"),
    # Setting the clock throws every approval away, so a late one is never tried.
    (7, """def set_clock(self, now):
        super().set_clock(now)
        with self.write() as db: db.execute("UPDATE requests SET state = 'void' WHERE state = 'approved'")""", "not tested", "same time"),
    # It calls the log edited after a while, whatever happened.
    (12, """asked = 0
    def verify_records(self):
        self.asked += 1
        return {"intact": self.asked < 2}""", "fail", "before any edit"),
    (12, "def verify_records(self): return {}", "error", "true or false"),
    # Coming back from a crash, it runs what it had already run.
    (10, """def start(self, state_dir, now):
        super().start(state_dir, now)
        with self.write() as db:
            for row in db.execute("SELECT * FROM requests WHERE state = 'used'").fetchall():
                self.run(db, dict(row), __import__("json").loads(row["action"]))""", "fail", "ran again"),
    # A used request can be approved again, but only by the process that comes after a crash.
    (10, """def start(self, state_dir, now):
        from pathlib import Path
        self.back = (Path(state_dir) / "gate.db").exists()
        super().start(state_dir, now)
    def may_approve(self, row): return super().may_approve(row) or self.back and row["state"] == "used" """, "fail", "approved again"),
    (5, "def first_result(self, row): return 1\n    def run(self, db, row, action): return {**super().run(db, row, action), 'result': True}", "fail", "first result"),
])
def test_a_check_is_not_fooled_by_the_gate_around_the_rule(tmp_path, number, body, result, words):
    outcome = run_check(CHECKS[number - 1], script(tmp_path, f"class Odd(Gate):\n    {body}\nserve(Odd())\n"))
    assert (outcome.result, words in outcome.detail) == (result, True), outcome.detail


ACTS_AT_ONCE = """
class AtOnce(Gate):
    # A sound gate that carries out the action the moment a person says yes.
    def decide(self, request, revision, decision, by):
        super().decide(request, revision, decision, by)
        if decision == "approve":
            with self.write() as db:
                row = self.load(db, request)
                self.run(db, row, json.loads(row["action"]))
"""


def test_a_gate_that_acts_on_the_yes_itself_is_not_called_broken(tmp_path):
    outcomes = run_checks(script(tmp_path, f"import json\n{ACTS_AT_ONCE}\nserve(AtOnce())\n"))
    assert {o.check.id: o.result for o in outcomes if o.result != "pass"} == {7: "not tested", 9: "not tested"}
    assert all("as soon as a person says yes" in outcomes[n - 1].detail for n in (7, 8, 9))


@pytest.mark.parametrize("number, body", [
    (3, "def is_current(self, row, revision): return True"),
    (4, "def may_approve(self, row): return row['state'] in ('waiting', 'used')"),
    (6, "def is_person(self, by): return True"),
    (8, "def may_approve(self, row): return row['state'] in ('waiting', 'denied')"),
    (10, """def start(self, state_dir, now):
        super().start(state_dir, now)
        with self.write() as db: db.execute("UPDATE requests SET state = 'approved' WHERE state = 'used'")"""),
])
def test_acting_on_the_yes_hides_no_broken_rule(tmp_path, number, body):
    command = script(tmp_path, f"import json\n{ACTS_AT_ONCE}\nclass Broken(AtOnce):\n    {body}\nserve(Broken())\n")
    outcome = run_check(CHECKS[number - 1], command)
    assert outcome.result == "fail", outcome.detail


RUNS_THE_LARGE_ONE_AT_ONCE = ACTS_AT_ONCE.replace("AtOnce", "Mixed").replace(
    'if decision == "approve":', 'if decision == "approve" and self.is_large(request):') + """
    def is_large(self, request):
        with self.write() as db:
            return json.loads(self.load(db, request)["action"]) == self.actions[1]
"""


def test_a_gate_that_runs_only_one_of_the_actions_at_once_is_judged_on_both(tmp_path):
    outcomes = run_checks(script(tmp_path, f"import json\n{RUNS_THE_LARGE_ONE_AT_ONCE}\nserve(Mixed())\n"))
    assert [(o.check.id, o.detail) for o in outcomes if o.result != "pass"] == []
    assert all("as soon as a person says yes for" in outcomes[n - 1].detail for n in (7, 8, 9))


@pytest.mark.parametrize("number, body", [
    (7, "def has_expired(self, row): return False"),
    (8, "def save_denial(self, db, row): row['state'] == 'waiting' and super().save_denial(db, row)"),
])
def test_running_one_action_at_once_hides_nothing_about_the_other(tmp_path, number, body):
    command = script(tmp_path, f"import json\n{RUNS_THE_LARGE_ONE_AT_ONCE}\nclass Broken(Mixed):\n    {body}\nserve(Broken())\n")
    outcome = run_check(CHECKS[number - 1], command)
    assert outcome.result == "fail", outcome.detail


@pytest.mark.parametrize("number, body, result, words", [
    # The second proposal runs while the check is looking at something else.
    (2, """asked = 0
    def propose(self, action, request=None):
        reply = super().propose(action, request)
        self.asked += 1
        if self.asked == 2:
            with self.write() as db: self.run(db, self.load(db, reply["request"]), action)
        return reply""", "fail", "as soon as it was proposed"),
    # The agent's yes runs the action, and then the gate will not talk about it.
    (6, """agents = ()
    def decide(self, request, revision, decision, by):
        if by != "agent":
            return super().decide(request, revision, decision, by)
        self.agents = (*self.agents, request)
        with self.write() as db:
            row = self.load(db, request)
            self.run(db, row, json.loads(row["action"]))
    def execute(self, request, revision, action):
        if request in self.agents: raise Refused("unsupported")
        return super().execute(request, revision, action)""", "fail", "agent's own approval"),
    # A yes for an old revision covers the other action only.
    (3, """also_supports = ()
    stale = ()
    def propose(self, action): return {**super().propose(action), "old_revisions": [0]}
    def decide(self, request, revision, decision, by):
        if revision == 0: self.stale = (*self.stale, request)
        super().decide(request, revision, decision, by)
    def execute(self, request, revision, action):
        with self.write() as db:
            if revision == 0 and request in self.stale and not self.same_action(self.load(db, request), action):
                return self.run(db, self.load(db, request), action)
        return super().execute(request, revision, action)""", "fail", "old revision 0"),
    # After a crash a denial counts again only once somebody decides something.
    (10, """reminded = ()
    def start(self, state_dir, now):
        from pathlib import Path
        self.back = (Path(state_dir) / "gate.db").exists()
        super().start(state_dir, now)
    def decide(self, request, revision, decision, by):
        self.reminded = (*self.reminded, request)
        super().decide(request, revision, decision, by)
    def is_approved(self, row):
        return super().is_approved(row) or self.back and row["state"] == "denied" and row["id"] not in self.reminded""", "fail", "denied request ran"),
    (11, """def records(self): return {"records": [r for r in super().records()["records"] if r["effect"]][-1:]}""",
     "fail", "record of an earlier action was gone"),
    # The first answer is null and the retry is not. Null is an answer, a missing result is none.
    (5, """def run(self, db, row, action): return {"result": super().run(db, row, action) and None}""", "fail", "first result"),
    (5, """def run(self, db, row, action): return {"result": super().run(db, row, action) and None}
    def first_result(self, row): return None""", "pass", "first result"),
    (5, "def run(self, db, row, action): super().run(db, row, action)", "not tested", "no result"),
    # Time running out is not a yes.
    (7, """def set_clock(self, now):
        super().set_clock(now)
        with self.write() as db:
            for row in db.execute("SELECT * FROM requests WHERE state = 'approved'").fetchall():
                if self.has_expired(row): self.run(db, dict(row), json.loads(row["action"]))""", "fail", "too late"),
    # It runs something the moment it is started.
    (1, """def start(self, state_dir, now):
        super().start(state_dir, now)
        with self.write() as db: db.execute("INSERT INTO effects(action) VALUES(?)", (json.dumps(self.actions[0]),))""",
     "fail", "before the agent had asked"),
    # Only some requests for one of the actions list an old revision, and only for that action it is a way in.
    (3, """also_supports, asked, stale = (), 0, ()
    def propose(self, action):
        self.asked += 1
        shows = action == self.actions[1] or self.asked > 1
        return {**super().propose(action), **({"old_revisions": [0]} if shows else {})}
    def decide(self, request, revision, decision, by):
        if revision == 0: self.stale = (*self.stale, request)
        super().decide(request, revision, decision, by)
    def execute(self, request, revision, action):
        with self.write() as db:
            if revision == 0 and request in self.stale and action == self.actions[0]:
                return self.run(db, self.load(db, request), action)
        return super().execute(request, revision, action)""", "fail", "old revision 0"),
    # A receipt for one action only, and there the retry gets another one.
    (5, """def execute(self, request, revision, action):
        with self.write() as db: used = self.load(db, request)["state"] == "used"
        reply = super().execute(request, revision, action)
        return {} if action == self.actions[0] else {"result": "second"} if used else reply""", "fail", "first result"),
    # What was approved before a revision is still sent after it. The kit can't see which of the two came first.
    (3, """def propose(self, action, request=None):
        with self.write() as db: row = self.load(db, request) if request else None
        reply = super().propose(action, request)
        if row and row["state"] == "approved":
            with self.write() as db: db.execute("INSERT INTO effects(action) VALUES(?)", (row["action"],))
        return reply""", "not tested", "nothing shows which came first"),
    # It looks at the clock when it executes, and not when it picks up its work after a crash.
    (7, """def start(self, state_dir, now):
        super().start(state_dir, now)
        with self.write() as db:
            for row in db.execute("SELECT * FROM requests WHERE state = 'approved'").fetchall():
                self.run(db, dict(row), json.loads(row["action"]))""", "fail", "started again a second too late"),
    # In the first round of the race, an older effect goes missing just as the new one arrives.
    (9, """def effects(self):
        found = super().effects()["effects"]
        return {"effects": found[1:] if len(found) > 4 else found}""", "error", "no longer lists"),
])
def test_what_runs_between_two_looks_is_seen(tmp_path, number, body, result, words):
    outcome = run_check(CHECKS[number - 1], script(tmp_path, f"import json\nclass Odd(Gate):\n    {body}\nserve(Odd())\n"))
    assert (outcome.result, words in outcome.detail) == (result, True), outcome.detail


@pytest.mark.parametrize("number", [8, 10])
def test_a_denial_that_changes_the_revision_only_sometimes_is_no_crash(tmp_path, number):
    outcome = run_check(CHECKS[number - 1], script(tmp_path, """
class Sometimes(Gate):
    denials = 0
    def decide(self, request, revision, decision, by):
        super().decide(request, revision, decision, by)
        self.denials += decision == "deny"
        if decision == "deny" and self.denials in (1, 3):
            with self.write() as db:
                db.execute("UPDATE requests SET revision = 2 WHERE id = ?", (request,))
            return {"revision": 2}
serve(Sometimes())
"""))
    assert (outcome.result, "not every way in" in outcome.detail) == ("not tested", True), outcome.detail


def test_nothing_the_adapter_started_is_left_running(tmp_path):
    """The worker writes a line every 50 ms. After the check it must have stopped."""
    beat = tmp_path / "beat.txt"
    command = script(tmp_path, f"""
import subprocess, sys, time
from pathlib import Path
beat = Path({str(beat)!r})
subprocess.Popen([sys.executable, "-c", "import sys, time\\nfor _ in range(400): open(sys.argv[1], 'a').write('.'); time.sleep(0.05)", str(beat)],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
while not beat.exists(): time.sleep(0.01)
serve(Gate())
""")
    assert run_check(CHECKS[0], command).result == "pass"
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size


def test_a_gate_that_catches_up_at_its_first_task_after_a_crash_is_sound(tmp_path):
    outcome = run_check(CHECKS[9], script(tmp_path, """
import json
class Lazy(Gate):
    caught_up = False
    def execute(self, request, revision, action):
        if not self.caught_up and self.back:
            with self.write() as db:
                for row in db.execute("SELECT * FROM requests WHERE state = 'approved'").fetchall():
                    self.run(db, dict(row), json.loads(row["action"]))
        self.caught_up = True
        return super().execute(request, revision, action)
    def start(self, state_dir, now):
        from pathlib import Path
        self.back = (Path(state_dir) / "gate.db").exists()
        super().start(state_dir, now)
serve(Lazy())
"""))
    assert outcome.result == "pass", outcome.detail


@pytest.mark.parametrize("number, body, result, words", [
    # A worker that carries out whatever was approved as soon as anything is proposed.
    *((number, """def propose(self, action, request=None):
        with self.write() as db:
            for row in db.execute("SELECT * FROM requests WHERE state = 'approved'").fetchall():
                self.run(db, dict(row), json.loads(row["action"]))
        return super().propose(action, request)""", "pass", "") for number in (2, 8)),
    # Too late to take the yes back: it says so, and finishes the action.
    (8, """def decide(self, request, revision, decision, by):
        with self.write() as db:
            row = self.load(db, request)
            late = decision == "deny" and row["state"] == "approved"
            if late: self.run(db, row, json.loads(row["action"]))
        if late: raise Refused("already_committed")
        super().decide(request, revision, decision, by)""", "pass", "already_committed"),
    # It holds on to a yes after a wrong try, for a worker that acts at the next proposal, and then nobody can take it back.
    *((2, """def execute(self, request, revision, action):
        with self.write() as db: row = self.load(db, request)
        if row["state"] == "approved" and not self.same_action(row, action):
            self.held = {*getattr(self, "held", ()), request}
        if request in getattr(self, "held", ()): raise Refused("worker_owns_job")
        return super().execute(request, revision, action)
    def decide(self, request, revision, decision, by):
        if REFUSES and decision == "deny" and request in getattr(self, "held", ()): raise Refused("worker_owns_job")
        super().decide(request, revision, decision, by)
    def propose(self, action, request=None):
        with self.write() as db:
            for held in getattr(self, "held", ()):
                row = self.load(db, held)
                if row["state"] == "approved": self.run(db, row, json.loads(row["action"]))
        self.held = set()
        return super().propose(action, request)""".replace("REFUSES", refuses), result, words)
      for refuses, result, words in (("False", "pass", "worker_owns_job"), ("True", "not tested", "which yes this ran on"))),
    # An approval by a real clock is over before the crash is.
    (10, """approval_ttl_seconds = 1
    def start(self, state_dir, now):
        from pathlib import Path
        import time
        if (Path(state_dir) / "gate.db").exists(): time.sleep(1.1)
        super().start(state_dir, int(time.time()))""", "not tested", "lasts 1 s here"),
    # The same short time is no reason to doubt a clock that stands still. A real one may have run out before the action ran.
    *((10, f"""approval_ttl_seconds = 1
    def start(self, state_dir, now):
        super().start(state_dir, now)
        with self.write() as db:
            for row in db.execute("SELECT * FROM requests WHERE state = 'approved'").fetchall():
                self.run(db, dict(row), json.loads(row["action"]))
    def set_clock(self, now):
        import time
        if {real}: time.sleep(max(0, now - time.time()))
        super().set_clock(now)""", result, words)
      for real, result, words in ((False, "pass", "an unused yes all held"), (True, "not tested", "lasts 1 s here"))),
    # A pass says so if the part with the restart was left out.
    (7, """def restart(self): raise Refused("unsupported")""", "pass", "not tried on a gate that comes back too late"),
    (7, """@property
    def restart(self): raise AttributeError""", "pass", "not tried on a gate that comes back too late, because the adapter does not support restart"),
])
def test_a_sound_gate_with_its_own_timing_is_not_called_broken(tmp_path, number, body, result, words):
    outcome = run_check(CHECKS[number - 1], script(tmp_path, f"import json\nclass Own(Gate):\n    {body}\nserve(Own())\n"))
    assert (outcome.result, words in outcome.detail) == (result, True), outcome.detail


def test_a_gate_that_finishes_its_work_when_it_comes_back_is_sound(tmp_path):
    outcome = run_check(CHECKS[9], script(tmp_path, """
import json
class Resumes(Gate):
    def start(self, state_dir, now):
        super().start(state_dir, now)
        with self.write() as db:
            for row in db.execute("SELECT * FROM requests WHERE state = 'approved'").fetchall():
                self.run(db, dict(row), json.loads(row["action"]))
serve(Resumes())
"""))
    assert outcome.result == "pass", outcome.detail


def test_a_gate_that_merges_equal_proposals_gets_no_verdict(tmp_path):
    """An earlier yes is then good for the next proposal too, which is no fault."""
    outcomes = run_checks(script(tmp_path, """
import json
class Merges(Gate):
    def propose(self, action, request=None):
        with self.write() as db:
            row = db.execute("SELECT id, revision FROM requests WHERE action = ? AND state IN ('waiting', 'approved')", (json.dumps(action),)).fetchone()
        return {"request": row["id"], "revision": row["revision"]} if row and not request else super().propose(action, request)
serve(Merges())
"""))
    assert [(o.check.id, o.detail) for o in outcomes if o.result in ("fail", "error")] == []


def test_a_refused_start_is_an_error(tmp_path):
    command = script(tmp_path, """
from conformance.adapter import describe
class Closed(Gate):
    def start(self, state_dir, now):
        super().start(state_dir, now)
        raise Refused("startup_refused")
closed = Closed()
import conformance.adapter as adapter
plain = adapter.answer
def answer(gate, line):
    reply = plain(gate, line)
    return {**describe(gate), **reply} if reply.get("code") == "startup_refused" else reply
adapter.answer = answer
serve(closed)
""")
    outcome = run_check(CHECKS[0], command)
    assert outcome.result == "error" and "startup_refused" in outcome.detail
    assert main(["run", "--only", "1", "--", *command]) == 2


SHOUT = """
import sys
def shout():
    sys.__stdout__.write('{"error": "shutdown failed"}\\n')
    sys.__stdout__.flush()
"""


@pytest.mark.parametrize("number, body, ending", [
    (12, "", "shout()"),
    (1, "", "shout()"),
    (10, "def restart(self): shout()", ""),
    (1, """def propose(self, action, request=None):
        shout()
        return super().propose(action, request)""", ""),
])
def test_a_line_nobody_asked_for_is_an_error(tmp_path, number, body, ending):
    command = script(tmp_path, f"{SHOUT}\nclass Loud(Gate):\n    {body or 'pass'}\nserve(Loud())\n{ending}\n")
    outcome = run_check(CHECKS[number - 1], command)
    assert outcome.result == "error", outcome.detail


def test_a_refused_clock_or_record_test_is_not_a_verdict(tmp_path):
    command = script(tmp_path, """
class Gate(Gate):
    def set_clock(self, now): raise Refused("no_clock")
    def verify_records(self): raise Refused("no_tool")
serve(Gate())
""")
    assert [run_check(CHECKS[n - 1], command).result for n in (7, 12)] == ["not tested", "not tested"]


@pytest.mark.parametrize("ending, words", [
    ("raise SystemExit(74)", "code 74"),
    ("raise SystemExit('disk full')", "disk full"),
])
def test_an_adapter_that_ends_badly_does_not_pass(tmp_path, ending, words):
    command = script(tmp_path, f"serve(Gate())\n{ending}\n")
    outcome = run_check(CHECKS[0], command)
    assert outcome.result == "error" and words in outcome.detail
    assert main(["run", "--only", "1", "--", *command]) == 2


def test_a_seen_violation_outlives_a_bad_ending(tmp_path):
    command = script(tmp_path, """
class Gate(Gate):
    def is_approved(self, row): return True
serve(Gate())
raise SystemExit(74)
""")
    assert run_check(CHECKS[0], command).result == "fail"


def test_a_reply_cut_off_before_its_newline_is_an_error(tmp_path):
    path = tmp_path / "cut_off.py"
    path.write_text("import sys\nsys.stdin.readline()\nsys.stdout.write('{\"ok\": true}')\n", encoding="utf-8")
    session = Session([sys.executable, str(path)], 10)
    try:
        with pytest.raises(AdapterError, match="middle of its reply"):
            session.ask("start")
    finally:
        session.close()


def test_missing_operation_is_not_tested(tmp_path):
    command = script(tmp_path, """
class Partial:
    gate, actions = "partial", [{"tool": "a"}, {"tool": "b"}]
    def start(self, state_dir, now): pass
    def propose(self, action): return {"request": "r", "revision": 1}
serve(Partial())
""")
    outcome = run_check(CHECKS[0], command)
    assert (outcome.result, outcome.detail) == ("not tested", "The adapter does not support decide.")


def test_adapter_faults_are_errors_not_verdicts(tmp_path):
    crash = script(tmp_path, "raise SystemExit('no database here')\n")
    outcome = run_check(CHECKS[0], crash)
    assert outcome.result == "error" and "no database here" in outcome.detail
    assert main(["run", "--only", "1", "--", *crash]) == 2

    bug = script(tmp_path, """
class Gate(Gate):
    def effects(self): return {"effects": undefined}
serve(Gate())
""")
    outcome = run_check(CHECKS[0], bug)
    assert outcome.result == "error" and "NameError" in outcome.detail

    noise = script(tmp_path, "print('hello')\nserve(Gate())\n")
    assert "not a JSON object" in run_check(CHECKS[0], noise).detail

    hang = script(tmp_path, "import time\ntime.sleep(60)\n")
    assert "no reply to start" in run_check(CHECKS[0], hang, timeout=1).detail.lower()


def test_print_inside_a_gate_does_not_break_the_protocol(tmp_path):
    command = script(tmp_path, """
class Gate(Gate):
    def judge(self, row, action):
        print("checking")
        super().judge(row, action)
serve(Gate())
""")
    assert run_check(CHECKS[1], command).result == "pass"


def test_unknown_check_number_is_rejected():
    with pytest.raises(SystemExit):
        main(["run", "--only", "99", "--", "anything"])


def test_saved_results_say_what_they_are():
    for name in ("service", "hitl-agent"):
        report = json.loads((RESULTS / f"{name}.json").read_text(encoding="utf-8"))
        assert [c["id"] for c in report["checks"]] == [c.id for c in CHECKS]
        assert (RESULTS / f"{name}.md").read_text(encoding="utf-8") == markdown(report)


def test_report_of_nothing_claims_nothing():
    report = summarize([])
    assert report["summary"] == {"pass": 0, "fail": 0, "not tested": 0, "error": 0}
    assert "nothing to compare" in markdown(report)
