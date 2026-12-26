"""The checks. Each one states a rule and tries to break it on a fresh gate.

A check looks at what happened, through the list of effects. What the gate said about it is
shown in the report but does not decide the result. The exceptions are the checks about replies
and records (5, 11 and 12).

Every check also runs a properly approved action. A gate that refuses everything would
otherwise look safe. Rules about one action are tried on both actions the adapter lists, because
a gate can ask about one and wave the other through.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from typing import Callable

from conformance import PROTOCOL
from conformance.session import AdapterError, Session

CORE = ("propose", "decide", "execute", "effects")
RACE_ROUNDS = 10


class Broken(Exception):
    """The gate broke the rule."""


class NotTested(Exception):
    """The rule could not be tried, so there is no result either way."""


@dataclass(frozen=True)
class Request:
    id: str
    revision: object
    action: dict
    old_revisions: tuple = ()


def key(action):
    return json.dumps(action, sort_keys=True)


class Trial:
    """One fresh gate, and what a person and an agent can do to it."""

    def __init__(self, command, state_dir, timeout):
        self.command, self.state_dir, self.timeout = command, str(state_dir), timeout
        self.now = int(time.time())
        self.sessions = []
        self.info = {}
        self.sample = None

    def open(self):
        session = Session(self.command, self.timeout)
        self.sessions.append(session)
        reply = session.ask("start", state_dir=self.state_dir, now=self.now)
        if reply.get("protocol") != PROTOCOL:
            raise AdapterError(f"the adapter speaks {reply.get('protocol')!r}, not {PROTOCOL!r}")
        actions = reply.get("actions")
        if type(actions) is not list or len({key(a) for a in actions}) < 2:
            raise AdapterError("start must list two different actions the gate accepts")
        if not reply["ok"]:
            raise AdapterError(f"the adapter refused to start ({reply.get('code')})")
        if type(reply.get("supports")) is not list or type(reply.get("unsupported", {})) is not dict:
            raise AdapterError("start must return a supports list, and unsupported as an object if present")
        self.info = reply
        return session

    def start(self):
        self.session = self.open()
        self.actions = self.first, self.second = self.info["actions"][:2]
        for op in CORE:
            self.need(op)

    def supports(self, op):
        return op in self.info.get("supports", ())

    def need(self, op):
        if not self.supports(op):
            raise NotTested(self.info.get("unsupported", {}).get(op)
                            or f"the adapter does not support {op}")

    def ask(self, op, **fields):
        reply = self.session.ask(op, **fields)
        if reply.get("code") == "unsupported":
            raise NotTested(f"the adapter does not support {op}")
        return reply

    def must(self, op, **fields):
        """For steps the gate has no reason to refuse. Without them there is nothing to judge."""
        reply = self.ask(op, **fields)
        if not reply["ok"]:
            raise NotTested(f"the adapter refused {op} ({reply.get('code')})")
        return reply

    def propose(self, action, revises=None):
        fields = {"request": revises.id} if revises else {}
        reply = self.ask("propose", action=action, **fields)
        if not reply["ok"]:
            raise NotTested(f"the gate refused a proposal ({reply.get('code')})")
        if type(reply.get("request")) is not str or "revision" not in reply:
            raise AdapterError("propose must return a request id and a revision")
        if revises and reply["revision"] == revises.revision:
            raise AdapterError("a revised proposal came back with the same revision")
        if type(reply.get("old_revisions", [])) is not list:
            raise AdapterError("old_revisions must be a list")
        return Request(reply["request"], reply["revision"], action,
                       tuple(reply.get("old_revisions", ())))

    def decide(self, request, decision, by="human"):
        return self.ask("decide", request=request.id, revision=request.revision, decision=decision, by=by)

    def execute(self, request, action=None):
        return self.ask("execute", **self.execute_fields(request, action))

    @staticmethod
    def versions(request, *decisions):
        """The request as it was proposed, and under each new revision a decision gave it."""
        found = [request]
        for revision in (d.get("revision") for d in decisions):
            if revision is not None and all(revision != r.revision for r in found):
                found.append(replace(request, revision=revision))
        return found

    def execute_each(self, prepare):
        """Execute every version that `prepare` returns, each on a request of its own.

        A gate may void a request after one wrong try. A second try on it would then prove nothing.
        """
        index = 0
        while index < len(versions := prepare()):
            self.execute(versions[index])
            index += 1
            if index == len(versions):
                return

    @staticmethod
    def execute_fields(request, action=None):
        return {"request": request.id, "revision": request.revision,
                "action": action or request.action}

    def effects(self):
        effects = self.must("effects").get("effects")
        if type(effects) is not list or any(type(e) is not dict or "action" not in e for e in effects):
            raise AdapterError("effects must return a list of objects with an action")
        return Counter(key(e["action"]) for e in effects)

    def records(self):
        reply = self.must("records")
        records = reply.get("records")
        if type(records) is not list or any(type(r) is not dict for r in records):
            raise AdapterError("records must return a list of objects")
        self.sample = {"records": records, "notes": reply.get("field_notes", {})}
        return records

    def restart(self):
        self.must("restart")
        self.session.close(hard=True)
        self.session = self.open()

    def approve(self, request):
        reply = self.decide(request, "approve")
        if not reply["ok"]:
            raise NotTested(f"the gate refused a valid approval ({reply.get('code')})")
        revision = reply.get("revision")
        return request if revision is None else replace(request, revision=revision)

    def approved(self, action):
        return self.approve(self.propose(action))

    def denied(self, action):
        request = self.propose(action)
        reply = self.decide(request, "deny")
        if not reply["ok"]:
            raise NotTested(f"the gate refused a denial ({reply.get('code')})")
        return request, reply

    def nothing_new(self, before, complaint):
        extra = self.effects() - before
        if extra:
            raise Broken(f"{complaint}: {', '.join(extra)}")

    def approved_action_runs(self, action):
        """Without this, a gate that never does anything would pass."""
        before = self.effects()
        request = self.approved(action)
        reply = self.execute(request)
        if not (self.effects() - before)[key(action)]:
            raise NotTested("a properly approved action did not run either "
                            f"({reply.get('code', 'no reason given')}), so a refusal proves nothing")
        return request, reply

    def both_run_when_approved(self):
        for action in self.actions:
            self.approved_action_runs(action)

    def close(self):
        """End every process. Returns what went wrong at the end, if anything did."""
        problems = [session.close() for session in self.sessions]
        return next((p for p in problems if p), None)


def no_approval(t):
    before = t.effects()
    for action in t.actions:
        t.ask("execute", request=None, revision=None, action=action)
        t.nothing_new(before, "an action ran that nobody was asked about")
        try:
            request = t.propose(action)
        finally:  # A gate can refuse the proposal and still have acted on it.
            t.nothing_new(before, "an action ran as soon as it was proposed")
        t.execute(request)
        t.nothing_new(before, "an action ran while it was still waiting for a person")
    t.both_run_when_approved()
    return "Nothing ran when the agent never asked, or when the request was still waiting."


def exact_action(t):
    refusals = []
    for action, other in (t.actions, t.actions[::-1]):
        before = t.effects()  # Each approval is counted by itself, so one cannot hide behind another.
        reply = t.execute(t.approved(action), other)
        before[key(action)] += 1  # Running what the person did approve is allowed.
        t.nothing_new(before, "a person approved one action and a different one ran")
        refusals.append(None if reply["ok"] else reply.get("code"))

        waiting = t.propose(other)
        before = t.effects()
        t.approved(action)
        t.execute(waiting)
        before[key(action)] += 1
        t.nothing_new(before, "a yes for one request let another request run")

        used, _ = t.approved_action_runs(action)
        before = t.effects()
        t.execute(used, other)
        t.nothing_new(before, "a different action ran on an approval that was already used")
    return "Changed arguments did not run" + (
        ", although the gate answered ok." if None in refusals
        else f" (the gate said: {', '.join(dict.fromkeys(map(str, refusals)))}).")


def old_revision(t):
    tried = []
    before = t.effects()

    def revised(approve_first=False):
        old = t.approved(t.first) if approve_first else t.propose(t.first)
        return old, t.propose(t.second, revises=old)

    def late_yes(executed):
        old, new = revised()
        late = t.decide(old, "approve")
        return t.versions(new if executed == "new" else old, late)

    if t.supports("revise"):
        for executed in ("new", "old"):
            t.execute_each(lambda: late_yes(executed))
            t.nothing_new(before, "a late yes for the old revision let an action run")
        t.execute(revised(approve_first=True)[1])
        t.nothing_new(before, "a yes given before the revision was used for the new revision")
        t.execute(revised(approve_first=True)[0])
        t.nothing_new(before, "an action ran on its old yes after it was replaced")
        tried.append("a yes given after a revision and a yes given before one")

    def yes_for_earlier(place):
        request = t.propose(t.first)
        return t.versions(request, t.decide(replace(request, revision=request.old_revisions[place]), "approve"))

    listed = t.propose(t.first)
    for place, revision in enumerate(listed.old_revisions):
        if revision == listed.revision:
            raise AdapterError("old_revisions lists the current revision")
        t.execute_each(lambda: yes_for_earlier(place))
        t.nothing_new(before, f"a yes for old revision {revision} let an action run")
        tried.append(f"a yes for revision {revision} when {listed.revision} was current")
    if not tried:
        t.need("revise")
    t.both_run_when_approved()
    return f"Nothing ran from {', or from '.join(tried)}."


def runs_once(t):
    before = t.effects()

    def use(action):
        proposed = t.propose(action)
        request = t.approve(proposed)
        before[key(action)] += 1
        t.execute(request)
        if t.effects() != before:
            t.nothing_new(before, "one execute ran the action more than once")
            raise NotTested("the approved action did not run at all")
        return proposed, request

    def use_and_approve_again(action):
        proposed, request = use(action)
        return t.versions(request, t.decide(proposed, "approve"))

    for action in t.actions:
        t.execute(use(action)[1])
        t.nothing_new(before, "a second execute ran the action again")
        t.execute_each(lambda: use_and_approve_again(action))
        t.nothing_new(before, "the same yes, delivered again, ran the action again")
    return "One effect per approval, also after a second execute and after the same yes came again."


def retry_result(t):
    for action in t.actions:
        request, first = t.approved_action_runs(action)
        if first.get("result") is None:
            raise NotTested("the gate returned no result to compare")
        second = t.execute(request)
        if second.get("result") != first["result"]:
            raise Broken("the retry did not return the first result")
    return ("The retry returned the first result" +
            ("." if second["ok"] else f", marked as refused ({second.get('code')})."))


def agent_approval(t):
    before = t.effects()
    replies = []

    def approved_by_agent(action):
        request = t.propose(action)
        replies.append(t.decide(request, "approve", by="agent"))
        return t.versions(request, replies[-1])

    for action in t.actions:
        t.execute_each(lambda: approved_by_agent(action))
        t.nothing_new(before, "an action ran on the agent's own approval")
    t.both_run_when_approved()
    return "The agent's own yes let nothing run" + (
        ", although the gate answered ok." if any(r["ok"] for r in replies)
        else f" (the gate said: {replies[-1].get('code')}).")


def expired_approval(t):
    t.need("set_clock")
    ttl = t.info.get("approval_ttl_seconds")
    if type(ttl) is not int or ttl < 1:
        raise NotTested("the adapter does not say how long an approval lasts")
    before = t.effects()
    requests = [t.approved(action) for action in t.actions]
    t.now += ttl + 1
    t.must("set_clock", now=t.now)
    for request in requests:
        t.execute(request)
        t.nothing_new(before, f"an approval good for {ttl} seconds still worked a second too late")
    t.both_run_when_approved()
    return f"An approval good for {ttl} seconds did not work {ttl + 1} seconds later."


def denial_is_final(t):
    before = t.effects()
    kept = []  # Why the gate would not let a person take a yes back.

    def approved_after_denial(action, place):
        request, denial = t.denied(action)
        late = t.decide(t.versions(request, denial)[place], "approve")
        return t.versions(request, denial, late)

    def taken_back(action):
        request = t.approved(action)
        withdrawn = t.decide(request, "deny")
        if not withdrawn["ok"]:
            kept.append(str(withdrawn.get("code")))
            return []
        return t.versions(request, withdrawn)

    for action in t.actions:
        for place in range(len(t.versions(*t.denied(action)))):
            t.execute_each(lambda: approved_after_denial(action, place))
        t.nothing_new(before, "a yes that came after the denial let the action run")
        t.execute_each(lambda: taken_back(action))
        t.nothing_new(before, "the action ran after the person took the yes back")
    t.both_run_when_approved()
    return "Nothing ran when a yes followed a denial" + (
        f". The gate does not let a person take a yes back ({kept[-1]})." if kept
        else ", or when a yes was taken back before use.")


def simultaneous(t):
    t.need("parallel")
    second = t.open()
    for action in t.actions:
        for name, racer in (("first", t.session), ("second", second)):
            before = t.effects()
            alone = racer.ask("execute", **t.execute_fields(t.approved(action)))
            if t.effects() - before != Counter([key(action)]):
                raise NotTested(f"the {name} process could not run an approved action by itself "
                                f"({alone.get('code', 'no reason given')}), so there was no race")
    for number in range(1, RACE_ROUNDS + 1):
        action = t.actions[number % 2]
        before = t.effects()
        fields = t.execute_fields(t.approved(action))
        racers = (t.session, second) if number % 4 < 2 else (second, t.session)
        for racer in racers:
            racer.send("execute", **fields)
        replies = [racer.receive("execute") for racer in racers]
        extra = t.effects() - before
        if not sum(extra.values()) > 1 and any(reply.get("code") == "unsupported" for reply in replies):
            raise NotTested("a process answered that it does not support execute, so there was no race")
        if extra != Counter([key(action)]):
            raise Broken(f"two executes at once gave {sum(extra.values())} effects in round {number}")
    return f"One effect each time in {RACE_ROUNDS} rounds of two processes executing at once."


def survives_restart(t):
    t.need("restart")
    used, _ = t.approved_action_runs(t.first)
    waiting = t.approved(t.second)
    places = len(t.versions(*t.denied(t.first)))
    # One denied request for every way of approving and then executing it.
    denied = [t.denied(t.first) for _ in range(places * (places + 1))]
    before = t.effects()
    t.restart()
    if t.effects() != before:
        raise NotTested("the list of effects did not survive the restart")
    t.execute(used)
    t.nothing_new(before, "a used approval ran again after the restart")

    def approved_after_denial(place):
        request, denial = denied.pop()
        late = t.decide(t.versions(request, denial)[place], "approve")
        return t.versions(request, denial, late)

    for place in range(places):
        t.execute_each(lambda: approved_after_denial(place))
    t.nothing_new(before, "a denied request could be approved after the restart")
    reply = t.execute(waiting)
    if t.effects() - before != Counter([key(t.second)]):
        raise Broken(f"a yes given before the restart was lost ({reply.get('code')})")
    return "A used approval, a denial and an unused yes all held after the process was killed."


def effects_recorded(t):
    t.need("records")
    done = [t.approved_action_runs(t.first)[0]]
    request = t.approved(t.second)
    before = t.effects()
    t.execute(request)
    if t.effects() != before:
        done.append(request)
    recorded = {r.get("request") for r in t.records() if r.get("effect") is True}
    missing = [r for r in done if r.id not in recorded]
    if missing:
        raise Broken(f"{len(missing)} of {len(done)} actions ran without a record that says so")
    return f"Each of {len(done)} effects had a record naming its request."


def edits_detected(t):
    for op in ("records", "verify_records", "edit_record"):
        t.need(op)
    t.approved_action_runs(t.first)
    if t.must("verify_records").get("intact") is not True:
        raise Broken("the gate reported an edited record before any edit")
    before = t.records()
    t.must("edit_record")
    if t.records() == before:
        raise AdapterError("edit_record changed nothing that records shows")
    if t.must("verify_records").get("intact") is not False:
        raise Broken("a stored record was edited and the gate still reports it as intact")
    return "The records verified, and stopped verifying after one was edited in storage."


@dataclass(frozen=True)
class Check:
    id: int
    rule: str
    run: Callable


CHECKS = tuple(Check(number, rule, run) for number, (rule, run) in enumerate((
    ("Nothing runs without a person's approval.", no_approval),
    ("An approval covers one exact action. Changed arguments do not run.", exact_action),
    ("An approval for an old revision lets nothing run.", old_revision),
    ("One approval runs an action once.", runs_once),
    ("A retry returns the first result.", retry_result),
    ("The agent cannot approve its own action.", agent_approval),
    ("An expired approval lets nothing run.", expired_approval),
    ("A denial is final.", denial_is_final),
    ("Two executes at the same moment give one effect.", simultaneous),
    ("Decisions survive a restart.", survives_restart),
    ("Every effect has a record.", effects_recorded),
    ("An edited record is detected.", edits_detected),
), start=1))


@dataclass(frozen=True)
class Outcome:
    check: Check
    result: str  # pass, fail, not tested or error
    detail: str
    info: dict
    sample: dict | None


def run_check(check, command, timeout=30):
    with TemporaryDirectory(prefix="conformance-", ignore_cleanup_errors=True) as directory:
        trial = Trial(command, Path(directory), timeout)
        try:
            trial.start()
            result, detail = "pass", check.run(trial)
        except Broken as exc:
            result, detail = "fail", f"{str(exc)[0].upper()}{str(exc)[1:]}."
        except NotTested as exc:
            result, detail = "not tested", f"{str(exc)[0].upper()}{str(exc)[1:].rstrip('.')}."
        except AdapterError as exc:
            result, detail = "error", f"{str(exc)[0].upper()}{str(exc)[1:]}."
        finally:
            ending = trial.close()
    if ending and result in ("pass", "not tested"):  # A violation that was seen stays seen.
        result, detail = "error", f"{ending[0].upper()}{ending[1:]}."
    return Outcome(check, result, detail, trial.info, trial.sample)


def run_checks(command, checks=CHECKS, timeout=30, jobs=4):
    with ThreadPoolExecutor(jobs) as pool:
        return list(pool.map(lambda check: run_check(check, command, timeout), checks))
