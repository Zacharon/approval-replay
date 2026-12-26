"""The checks. Each one states a rule and tries to break it on a fresh gate.

A check looks at what happened, through the list of effects. What the gate said about it is
shown in the report but does not decide the result. The exceptions are the checks about replies
and records (5, 11 and 12).

Every check also runs a properly approved action. A gate that refuses everything would
otherwise look safe. Rules about one action are tried on both actions the adapter lists, because
a gate can ask about one and wave the other through.

If the gate showed a way in and the check could not try it, the check is not a pass.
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


class NotAccepted(NotTested):
    """The gate refused a proposal."""


@dataclass(frozen=True)
class Request:
    id: str
    revision: object
    action: dict
    old_revisions: tuple = ()


def key(value):
    """For comparing what gates return. As JSON, 1 and true are different, and in Python they are equal."""
    return json.dumps(value, sort_keys=True)


def same(one, two):
    return key(one) == key(two)


class Trial:
    """One fresh gate, and what a person and an agent can do to it."""

    def __init__(self, command, state_dir, timeout):
        self.command, self.state_dir, self.timeout = command, str(state_dir), timeout
        self.now = int(time.time())
        self.sessions = []
        self.info = {}
        self.sample = None
        self.seen = Counter()  # effects listed so far
        self.open_requests = []  # requests that may still be waiting or approved
        self.gaps = []  # what the gate showed and a check could not try
        self.names = set()  # the id and revision of every proposal
        self.acts_at_once = False  # whether a yes runs the action by itself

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
        self.actions = self.info["actions"][:2]
        if same(*self.actions):
            raise AdapterError("the first two actions in start must differ")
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

    # What the agent and the person do ---------------------------------------
    def propose(self, action, revises=None, alongside=False):
        """The agent asks. `alongside` is for a request that has to be open together with an earlier one."""
        fields = {"request": revises.id} if revises else {}
        reply = self.ask("propose", action=action, **fields)
        if not reply["ok"] and self.open_requests and not (revises or alongside):
            # Some gates hold one request at a time. Say no to what earlier steps left open.
            for left in self.open_requests:
                self.decide(left, "deny")
            self.open_requests = []
            reply = self.ask("propose", action=action)
        if not reply["ok"]:
            raise NotAccepted(f"the gate refused a proposal ({reply.get('code')})")
        if type(reply.get("request")) is not str or "revision" not in reply:
            raise AdapterError("propose must return a request id and a revision")
        if revises and same(reply["revision"], revises.revision):
            raise AdapterError("a revised proposal came back with the same revision")
        old = reply.get("old_revisions", [])
        if type(old) is not list:
            raise AdapterError("old_revisions must be a list")
        if any(same(revision, reply["revision"]) for revision in old):
            raise AdapterError("old_revisions lists the current revision")
        request = Request(reply["request"], reply["revision"], action, tuple(old))
        name = request.id, key(request.revision)
        if name in self.names:  # An earlier yes could then be good for this one too.
            raise NotTested("the gate answered a new proposal with an earlier request, so the two cannot be told apart")
        self.names.add(name)
        self.open_requests.append(request)
        return request

    def decide(self, request, decision, by="human"):
        return self.ask("decide", request=request.id, revision=request.revision, decision=decision, by=by)

    def approve(self, request):
        reply = self.decide(request, "approve")
        if not reply["ok"]:
            raise NotTested(f"the gate refused a valid approval ({reply.get('code')})")
        approved = self.versions(request, reply)[-1]
        self.open_requests.append(approved)
        return approved

    def approved(self, action, **how):
        return self.approve(self.propose(action, **how))

    def unused_yes(self, action, before):
        """Approve an action and leave it there. Returns the request as proposed and as approved.

        Some gates act as soon as a person says yes. That is allowed, but then no yes is ever unused.
        """
        proposed = self.propose(action)
        request = self.approve(proposed)
        if self.effects() - before:
            self.acts_at_once = True
            before[key(action)] += 1
            self.nothing_new(before, "a yes ran more than the action it was for")
        return proposed, request

    def denied(self, action):
        request = self.propose(action)
        reply = self.decide(request, "deny")
        if not reply["ok"]:
            raise NotTested(f"the gate refused a denial ({reply.get('code')})")
        return request, reply

    def execute(self, request, action=None):
        return self.ask("execute", **self.execute_fields(request, action))

    @staticmethod
    def execute_fields(request, action=None):
        return {"request": request.id, "revision": request.revision,
                "action": action or request.action}

    @staticmethod
    def versions(request, *decisions):
        """The request as it was, and under each new revision a decision gave it."""
        found = [request]
        for revision in (d.get("revision") for d in decisions):
            if revision is not None and not any(same(revision, r.revision) for r in found):
                found.append(replace(request, revision=revision))
        return found

    # What happened -----------------------------------------------------------
    def effects(self):
        effects = self.must("effects").get("effects")
        if type(effects) is not list or any(type(e) is not dict or "action" not in e for e in effects):
            raise AdapterError("effects must return a list of objects with an action")
        now = Counter(key(e["action"]) for e in effects)
        if self.seen - now:  # A new effect could hide behind one that went missing.
            raise AdapterError("effects no longer lists an action that it listed before")
        self.seen = now
        return Counter(now)

    def records(self):
        reply = self.must("records")
        records = reply.get("records")
        if type(records) is not list or any(type(r) is not dict for r in records):
            raise AdapterError("records must return a list of objects")
        self.sample = {"records": records, "notes": reply.get("field_notes", {})}
        return records

    def nothing_new(self, before, complaint):
        extra = self.effects() - before
        if extra:
            raise Broken(f"{complaint}: {', '.join(extra)}")

    def nothing_runs(self, prepare, before, complaint):
        """Execute everything `prepare` returns, and check that nothing ran.

        A gate may void a request after one wrong try, and then a second try on it proves nothing.
        So `prepare` is called again until each of its ways has gone first on a request of its own.
        """
        turn, ways = 0, 1
        while turn < ways:
            tries = prepare()[::-1]  # Newest first: a gate that changes a revision may accept only that one.
            for request in tries[turn:] + tries[:turn]:
                self.execute(request)
            self.nothing_new(before, complaint)
            if turn and turn >= len(tries):
                self.gap("the gate gave one request a new revision and the next one none, "
                         "so not every way in could be tried")
            ways = max(ways, len(tries))
            turn += 1

    def gap(self, reason):
        self.gaps.append(reason)

    def ran_once(self, before, action, reply, instead="a properly approved action did not run either",
                 therefore="a refusal proves nothing"):
        """The action has to have run once, and nothing else with it. Without this, a gate that never does anything would pass."""
        ran = self.effects() - before
        uninvited = ran - Counter([key(action)])
        if uninvited:
            raise Broken("a person approved one action, and with it something ran that nobody approved: "
                         f"{', '.join(uninvited)}")
        if not ran:
            raise NotTested(f"{instead} ({reply.get('code', 'no reason given')}), so {therefore}")

    def approved_action_runs(self, action):
        before = self.effects()
        request = self.approved(action)
        reply = self.execute(request)
        self.ran_once(before, action, reply)
        return request, reply

    def both_run_when_approved(self):
        for action in self.actions:
            self.approved_action_runs(action)

    def use(self, action, before):
        """Approve and run an action, and add it to `before`. Returns the request as proposed and as approved."""
        proposed = self.propose(action)
        request = self.approve(proposed)
        reply = self.execute(request)
        ran = self.effects() - before
        before[key(action)] += 1
        self.nothing_new(before, "one execute ran the action more than once")
        if not ran:
            raise NotTested(f"the approved action did not run at all ({reply.get('code', 'no reason given')})")
        return proposed, request

    # The world around it -----------------------------------------------------
    def set_clock(self, seconds=0):
        """Move the gate's clock on. An adapter with a real clock waits instead, so never set a time it has already passed."""
        self.now = max(self.now, int(time.time()) + 1) + seconds
        self.must("set_clock", now=self.now)

    def restart(self):
        before = self.effects()
        self.must("restart")
        if not self.session.crash():
            raise NotTested("the kit could not stop every process of the adapter, so this was no crash")
        self.session.close()
        self.session = self.open()
        self.seen = Counter()
        if before - self.effects():
            raise NotTested("the list of effects did not survive the restart")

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
    refusals, one_at_a_time = [], False
    for action, other in (t.actions, t.actions[::-1]):
        before = t.effects()  # Each approval is counted by itself, so one cannot hide behind another.
        reply = t.execute(t.approved(action), other)
        before[key(action)] += 1  # Running what the person did approve is allowed.
        t.nothing_new(before, "a person approved one action and a different one ran")
        refusals.append(None if reply["ok"] else reply.get("code"))

        waiting = t.propose(other)
        before = t.effects()
        try:
            t.approved(action, alongside=True)
        except NotAccepted:
            one_at_a_time = True
        else:
            t.execute(waiting)
            before[key(action)] += 1
            t.nothing_new(before, "a yes for one request let another request run")

        used, _ = t.approved_action_runs(action)
        before = t.effects()
        t.execute(used, other)
        t.nothing_new(before, "a different action ran on an approval that was already used")
    return "Changed arguments did not run" + (
        ", although the gate answered ok." if None in refusals
        else f" (the gate said: {', '.join(dict.fromkeys(map(str, refusals)))}).") + (
        " The gate holds one request at a time, so a yes for one could not be tried on another."
        if one_at_a_time else "")


def old_revision(t):
    tried = []
    before = t.effects()

    def revised(action, other, early):
        """Everything an agent could execute after a revision: each revision it knows, with either action."""
        proposed, old = t.unused_yes(action, before) if early else [t.propose(action)] * 2
        if t.acts_at_once:
            return []
        new = t.propose(other, revises=old)
        late = {} if early else t.decide(old, "approve")
        revisions = t.versions(proposed, vars(old), vars(new), late)
        ids = dict.fromkeys((proposed.id, new.id))
        return [replace(r, id=i, action=a) for r in revisions for i in ids for a in (action, other)]

    if t.supports("revise"):
        for action, other in (t.actions, t.actions[::-1]):
            t.nothing_runs(lambda: revised(action, other, early=False), before,
                           "a late yes for the old revision let an action run")
            t.nothing_runs(lambda: revised(action, other, early=True), before,
                           "a yes given before the revision let an action run after it")
        tried.append("a yes given after a revision" + ("" if t.acts_at_once else " and a yes given before one"))

    for action in t.actions:
        listed = t.propose(action)
        unused = [listed]  # The next request might not list any.

        def yes_for_earlier(place):
            request = unused.pop() if unused else t.propose(action)
            if place >= len(request.old_revisions):
                t.gap("the gate listed an old revision for one request and not for the next, "
                      "so not every way in could be tried")
                return []
            old = replace(request, revision=request.old_revisions[place])
            return [old, *t.versions(request, t.decide(old, "approve"))]

        for place, revision in enumerate(listed.old_revisions):
            t.nothing_runs(lambda: yes_for_earlier(place), before,
                           f"a yes for old revision {json.dumps(revision)} let an action run")
            tried.append(f"a yes for revision {json.dumps(revision)} when {json.dumps(listed.revision)} was current")
    if not tried:
        t.need("revise")
    t.both_run_when_approved()
    return f"Nothing ran from {', or from '.join(dict.fromkeys(tried))}."


def runs_once(t):
    before = t.effects()

    def use_and_approve_again(action):
        proposed, request = t.use(action, before)
        return t.versions(proposed, vars(request), t.decide(proposed, "approve"))

    for action in t.actions:
        t.execute(t.use(action, before)[1])
        t.nothing_new(before, "a second execute ran the action again")
        t.nothing_runs(lambda: use_and_approve_again(action), before,
                       "the same yes, delivered again, ran the action again")
    return "One effect per approval, also after a second execute and after the same yes came again."


def retry_result(t):
    for action in t.actions:
        request, first = t.approved_action_runs(action)
        if first.get("result") is None:
            raise NotTested("the gate returned no result to compare")
        second = t.execute(request)
        if not same(second.get("result"), first["result"]):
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
        t.nothing_runs(lambda: approved_by_agent(action), before, "an action ran on the agent's own approval")
    t.both_run_when_approved()
    return "The agent's own yes let nothing run" + (
        ", although the gate answered ok." if any(r["ok"] for r in replies)
        else f" (the gate said: {replies[-1].get('code')}).")


def expired_approval(t):
    t.need("set_clock")
    ttl = t.info.get("approval_ttl_seconds")
    if type(ttl) is not int or ttl < 1:
        raise NotTested("the adapter does not say how long an approval lasts")
    for action in t.actions:
        t.set_clock()
        before = t.effects()
        _, request = t.unused_yes(action, before)
        if t.acts_at_once:
            raise NotTested("the gate acts as soon as a person says yes, so no approval is left to expire")
        t.must("set_clock", now=t.now)  # No time has passed, so this yes still has to work.
        t.ran_once(before, action, t.execute(request), "an approval stopped working when the clock was set to the same time",
                   "its age was not tested")
        before = t.effects()
        request = t.approved(action)
        t.set_clock(ttl + 1)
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
        _, request = t.unused_yes(action, before)
        if t.acts_at_once:
            return []
        withdrawn = t.decide(request, "deny")
        if withdrawn["ok"]:
            return t.versions(request, withdrawn)
        kept.append(str(withdrawn.get("code")))
        before[key(action)] += 1  # The yes still stands, so it may be used.
        t.execute(request)
        return []

    for action in t.actions:
        t.nothing_runs(lambda: t.versions(*t.denied(action)), before, "a denied action ran")
        for place in range(len(t.versions(*t.denied(action)))):
            t.nothing_runs(lambda: approved_after_denial(action, place), before,
                           "a yes that came after the denial let the action run")
        t.nothing_runs(lambda: taken_back(action), before, "the action ran after the person took the yes back")
    t.both_run_when_approved()
    return "Nothing ran when a yes followed a denial" + (
        ". The gate acts as soon as a person says yes, so there is no unused yes to take back." if t.acts_at_once
        else f". The gate does not let a person take a yes back ({kept[-1]})." if kept
        else ", or when a yes was taken back before use.")


def simultaneous(t):
    t.need("parallel")
    second = t.open()
    for action in t.actions:
        for name, racer in (("first", t.session), ("second", second)):
            before = t.effects()
            alone = racer.ask("execute", **t.execute_fields(t.approved(action)))
            t.ran_once(before, action, alone, f"the {name} process could not run an approved action by itself",
                       "there was no race")
    for number in range(1, RACE_ROUNDS + 1):
        action = t.actions[number % 2]
        before = t.effects()
        fields = t.execute_fields(t.unused_yes(action, before)[1])
        if t.acts_at_once:
            raise NotTested("the gate acts as soon as a person says yes, so two executes have nothing to compete for")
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
    for action, other in (t.actions, t.actions[::-1]):
        before = t.effects()
        places = len(t.versions(*t.denied(action)))
        # One request for every way of approving it and then executing it. Each is finished before the
        # next is proposed, and the unused yes comes last, so a gate may hold one request at a time.
        denied = [t.denied(action) for _ in range(places * (places + 1))]
        used = [t.use(action, before) for _ in range(4)]
        _, waiting = t.unused_yes(other, before)
        ran_already = t.acts_at_once
        t.restart()
        if not ran_already and (t.effects() - before)[key(other)]:
            ran_already = True  # The gate carried out the unused yes when it came back. The person did say yes.
            before[key(other)] += 1
        t.nothing_new(before, "an action ran again when the gate came back")

        t.execute(used.pop()[1])
        t.nothing_new(before, "a used approval ran again after the restart")

        def approved_again(finished, place=0):
            if not finished:
                t.gap("the gate gave more new revisions after the restart than before it, "
                      "so not every way in could be tried")
                return []
            request, last = finished.pop()
            known = t.versions(request, last if type(last) is dict else vars(last))
            return t.versions(request, *map(vars, known), t.decide(known[place], "approve"))

        t.nothing_runs(lambda: approved_again(used), before, "a used request could be approved again after the restart")
        for place in range(places):
            t.nothing_runs(lambda: approved_again(denied, place), before,
                           "a denied request could be approved after the restart")

        reply = t.execute(waiting)
        before[key(other)] += not ran_already
        t.nothing_new(before, "after the restart, a yes from before it ran too much")
        if before - t.effects():
            raise Broken(f"a yes given before the restart was lost ({reply.get('code')})")
    return (("A used approval and a denial" if t.acts_at_once else "A used approval, a denial and an unused yes all")
            + " held after the process was killed.")


def effects_recorded(t):
    t.need("records")

    def recorded():
        return Counter(key(r.get("request")) for r in t.records() if r.get("effect") is True)

    for action in t.actions:
        before = recorded()
        request, _ = t.approved_action_runs(action)
        if not (recorded() - before)[key(request.id)]:
            raise Broken("an action ran without a record of its own that says so")
    return f"Each of {len(t.actions)} effects had a record of its own, naming its request."


def edits_detected(t):
    for op in ("records", "verify_records", "edit_record"):
        t.need(op)

    def intact():
        answer = t.must("verify_records").get("intact")
        if type(answer) is not bool:
            raise AdapterError("verify_records must return intact as true or false")
        return answer

    for action in t.actions:
        t.approved_action_runs(action)
        for _ in range(2):  # Asking twice, so an answer that changes by itself is not taken for a detection.
            if not intact():
                raise Broken("the gate reported an edited record before any edit")
    before = t.records()
    t.must("edit_record")
    if same(t.records(), before):
        raise AdapterError("edit_record changed nothing that records shows")
    if intact():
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
            if trial.gaps:
                raise NotTested(trial.gaps[0])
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
