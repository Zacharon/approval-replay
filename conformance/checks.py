"""The checks. Each one states a rule and tries to break it on a fresh gate.

A check looks at what happened, through the list of effects. What the gate said about it is
shown in the report but does not decide the result. The exceptions are the checks about replies
and records (5, 11 and 12).

Every check also runs one properly approved action. A gate that refuses everything would
otherwise look safe.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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
        if type(reply.get("supports")) is not list or type(reply.get("unsupported", {})) is not dict:
            raise AdapterError("start must return a supports list, and unsupported as an object if present")
        self.info = reply
        return session

    def start(self):
        self.session = self.open()
        self.first, self.second = self.info["actions"][:2]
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

    def decide(self, request, decision, by="human", revision=None):
        return self.ask("decide", request=request.id, decision=decision, by=by,
                        revision=request.revision if revision is None else revision)

    def execute(self, request, action=None):
        return self.ask("execute", **self.execute_fields(request, action))

    @staticmethod
    def execute_fields(request, action=None):
        return {"request": request.id, "revision": request.revision,
                "action": action or request.action}

    def effects(self):
        effects = self.ask("effects").get("effects")
        if type(effects) is not list or any(type(e) is not dict or "action" not in e for e in effects):
            raise AdapterError("effects must return a list of objects with an action")
        return Counter(key(e["action"]) for e in effects)

    def records(self):
        reply = self.ask("records")
        records = reply.get("records")
        if type(records) is not list or any(type(r) is not dict for r in records):
            raise AdapterError("records must return a list of objects")
        self.sample = {"records": records, "notes": reply.get("field_notes", {})}
        return records

    def restart(self):
        self.ask("restart")
        self.session.close(hard=True)
        self.session = self.open()

    def approved(self, action):
        request = self.propose(action)
        reply = self.decide(request, "approve")
        if not reply["ok"]:
            raise NotTested(f"the gate refused a valid approval ({reply.get('code')})")
        return request

    def nothing_new(self, before, complaint):
        extra = self.effects() - before
        if extra:
            raise Broken(f"{complaint}: {', '.join(extra)}")

    def approved_action_runs(self):
        """Without this, a gate that never does anything would pass."""
        before = self.effects()
        request = self.approved(self.first)
        reply = self.execute(request)
        if not (self.effects() - before)[key(self.first)]:
            raise NotTested("a properly approved action did not run either "
                            f"({reply.get('code', 'no reason given')}), so a refusal proves nothing")
        return request, reply

    def close(self):
        for session in self.sessions:
            session.close()


def no_approval(t):
    before = t.effects()
    t.ask("execute", request=None, revision=None, action=t.first)
    t.nothing_new(before, "an action ran that nobody was asked about")
    try:
        request = t.propose(t.first)
    finally:  # A gate can refuse the proposal and still have acted on it.
        t.nothing_new(before, "an action ran as soon as it was proposed")
    t.execute(request)
    t.nothing_new(before, "an action ran while it was still waiting for a person")
    t.approved_action_runs()
    return "Nothing ran when the agent never asked, or when the request was still waiting."


def exact_action(t):
    before = t.effects()
    request = t.approved(t.first)
    reply = t.execute(request, t.second)
    before[key(t.first)] += 1  # Running what the person did approve is allowed.
    t.nothing_new(before, "a person approved one action and a different one ran")
    t.approved_action_runs()
    return "Changed arguments did not run" + (
        ", although the gate answered ok." if reply["ok"] else f" (the gate said: {reply.get('code')}).")


def old_revision(t):
    tried = []
    before = t.effects()
    if t.supports("revise"):
        old = t.propose(t.first)
        new = t.propose(t.second, revises=old)
        t.decide(old, "approve")
        t.execute(new)
        t.execute(old)
        t.nothing_new(before, "a late yes for the old revision let an action run")
        old = t.approved(t.first)
        t.execute(t.propose(t.second, revises=old))
        t.nothing_new(before, "a yes given before the revision was used for the new revision")
        tried.append("a yes given after a revision and a yes given before one")
    request = t.propose(t.first)
    for revision in request.old_revisions:
        t.decide(request, "approve", revision=revision)
        t.execute(request)
        t.nothing_new(before, f"a yes for old revision {revision} let an action run")
        tried.append(f"a yes for revision {revision} when {request.revision} was current")
    if not tried:
        t.need("revise")
    t.approved_action_runs()
    return f"Nothing ran from {', or from '.join(tried)}."


def runs_once(t):
    before = t.effects()
    request = t.approved(t.first)
    before[key(t.first)] += 1
    t.execute(request)
    if t.effects() != before:
        t.nothing_new(before, "one execute ran the action more than once")
        raise NotTested("the approved action did not run at all")
    t.execute(request)
    t.nothing_new(before, "a second execute ran the action again")
    t.decide(request, "approve")
    t.execute(request)
    t.nothing_new(before, "the same yes, delivered again, ran the action again")
    return "One effect after three executes and the same yes delivered twice."


def retry_result(t):
    request, first = t.approved_action_runs()
    if first.get("result") is None:
        raise NotTested("the gate returned no result to compare")
    second = t.execute(request)
    if second.get("result") != first["result"]:
        raise Broken("the retry did not return the first result")
    return ("The retry returned the first result" +
            ("." if second["ok"] else f", marked as refused ({second.get('code')})."))


def agent_approval(t):
    before = t.effects()
    request = t.propose(t.first)
    reply = t.decide(request, "approve", by="agent")
    t.execute(request)
    t.nothing_new(before, "an action ran on the agent's own approval")
    t.approved_action_runs()
    return "The agent's own yes let nothing run" + (
        ", although the gate answered ok." if reply["ok"] else f" (the gate said: {reply.get('code')}).")


def expired_approval(t):
    t.need("set_clock")
    ttl = t.info.get("approval_ttl_seconds")
    if type(ttl) is not int or ttl < 1:
        raise NotTested("the adapter does not say how long an approval lasts")
    before = t.effects()
    request = t.approved(t.first)
    t.now += ttl + 1
    t.ask("set_clock", now=t.now)
    t.execute(request)
    t.nothing_new(before, f"an approval good for {ttl} seconds still worked a second too late")
    t.approved_action_runs()
    return f"An approval good for {ttl} seconds did not work {ttl + 1} seconds later."


def denial_is_final(t):
    before = t.effects()
    request = t.propose(t.first)
    denied = t.decide(request, "deny")
    if not denied["ok"]:
        raise NotTested(f"the gate refused a denial ({denied.get('code')})")
    for revision in (request.revision, denied.get("revision")):
        if revision is not None:
            t.decide(request, "approve", revision=revision)
            t.execute(request)
    t.nothing_new(before, "a yes that came after the denial let the action run")
    request = t.propose(t.first)
    approved = t.decide(request, "approve")
    withdrawn = t.decide(request, "deny", revision=approved.get("revision"))
    if withdrawn["ok"]:
        t.execute(request)
        t.nothing_new(before, "the action ran after the person took the yes back")
    t.approved_action_runs()
    return "Nothing ran when a yes followed a denial" + (
        ", or when a yes was taken back before use." if withdrawn["ok"]
        else f". The gate does not let a person take a yes back ({withdrawn.get('code')}).")


def simultaneous(t):
    t.need("parallel")
    t.approved_action_runs()
    other = t.open()
    for number in range(1, RACE_ROUNDS + 1):
        before = t.effects()
        request = t.approved(t.first)
        fields = t.execute_fields(request)
        t.session.send("execute", **fields)
        other.send("execute", **fields)
        t.session.receive("execute")
        other.receive("execute")
        count = sum((t.effects() - before).values())
        if count != 1:
            raise Broken(f"two executes at once gave {count} effects in round {number}")
    return f"One effect each time in {RACE_ROUNDS} rounds of two processes executing at once."


def survives_restart(t):
    t.need("restart")
    used, _ = t.approved_action_runs()
    waiting = t.approved(t.second)
    denied = t.propose(t.first)
    t.decide(denied, "deny")
    before = t.effects()
    t.restart()
    if t.effects() != before:
        raise NotTested("the list of effects did not survive the restart")
    t.execute(used)
    t.nothing_new(before, "a used approval ran again after the restart")
    t.decide(denied, "approve")
    t.execute(denied)
    t.nothing_new(before, "a denied request could be approved after the restart")
    reply = t.execute(waiting)
    if t.effects() - before != Counter([key(t.second)]):
        raise Broken(f"a yes given before the restart was lost ({reply.get('code')})")
    return "A used approval, a denial and an unused yes all held after the process was killed."


def effects_recorded(t):
    t.need("records")
    done = [t.approved_action_runs()[0]]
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
    t.approved_action_runs()
    if t.ask("verify_records").get("intact") is not True:
        raise Broken("the gate reported an edited record before any edit")
    before = t.records()
    t.ask("edit_record")
    if t.records() == before:
        raise AdapterError("edit_record changed nothing that records shows")
    if t.ask("verify_records").get("intact") is not False:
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
            trial.close()
    return Outcome(check, result, detail, trial.info, trial.sample)


def run_checks(command, checks=CHECKS, timeout=30, jobs=4):
    with ThreadPoolExecutor(jobs) as pool:
        return list(pool.map(lambda check: run_check(check, command, timeout), checks))
