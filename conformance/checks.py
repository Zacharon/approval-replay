"""The checks. Each one states a rule and tries to break it on a fresh gate.

A check looks at what happened, through the list of effects. The kit reads that list after every
step and compares it with what a person has allowed so far. So an action that runs without a yes
fails the check it happens in, whatever the gate said about it and whatever the check was after.
The exceptions are the checks about replies and records (5, 11 and 12).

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
    ran: bool = False  # whether the yes for it ran it at once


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
        self.seen = Counter()  # every effect listed so far
        self.ran = Counter()  # the effects of the last step
        self.allowed = Counter()  # how often each action may still run, on a yes that is good for it
        self.unused = []  # approved requests that may not have run yet
        self.loose = Counter()  # yeses that the gate neither used nor gave up, so they could still be used
        self.history = Counter()  # the most old revisions a new request for each action has listed
        self.at_once = {}  # actions that a yes runs by itself
        self.open_requests = []  # requests that may still be waiting or approved
        self.gaps = []  # what the gate showed and a check could not try
        self.names = set()  # the id and revision of every proposal
        self.complaint = "an action ran before the agent had asked for anything"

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
        self.look()  # The state is new, so nothing can have run yet.

    def supports(self, op):
        return op in self.info.get("supports", ())

    def need(self, op):
        if not self.supports(op):
            raise NotTested(self.info.get("unsupported", {}).get(op)
                            or f"the adapter does not support {op}")

    def ask(self, op, complaint=None, **fields):
        return self.supported(op, self.watched(op, complaint, **fields))

    def watched(self, op, complaint=None, ends=None, **fields):
        """Ask, and see what ran before the reply is judged, so no answer can hide it.

        `ends` is the action whose yes is over once the gate agrees to this.
        """
        reply = self.session.ask(op, **fields)
        if ends and reply["ok"]:
            self.allowed.pop(key(ends), 0)
        self.look(complaint)
        return reply

    @staticmethod
    def supported(op, reply):
        if reply.get("code") == "unsupported":
            raise NotTested(f"the adapter does not support {op}")
        return reply

    @staticmethod
    def not_refused(op, reply):
        """For steps the gate has no reason to refuse. Without them there is nothing to judge."""
        if not reply["ok"]:
            raise NotTested(f"the adapter refused {op} ({reply.get('code')})")
        return reply

    def must(self, op, **fields):
        return self.not_refused(op, self.ask(op, **fields))

    # What happened -----------------------------------------------------------
    def expect(self, complaint="a person approved one action, and with it something ran that nobody approved"):
        """Begin a new attempt. `complaint` is what it means if something runs in it that no yes allows.

        A yes that is still good may be used at any time, also by a gate that works through its approved
        requests by itself. So each one left from the last attempt is used first, or else taken back.
        """
        self.complaint = "a person approved one action, and with it something ran that nobody approved"
        for request in self.unused:
            action = key(request.action)
            if self.allowed[action]:
                self.execute(request)
            if self.allowed[action]:
                self.take_back(request)
            self.loose[action] += self.allowed[action]
        self.unused = []
        self.allow_nothing()
        self.complaint = complaint

    def allow_nothing(self):
        self.allowed = Counter()

    def listed(self):
        effects = self.not_refused("effects", self.supported("effects", self.session.ask("effects"))).get("effects")
        if type(effects) is not list or any(type(e) is not dict or "action" not in e for e in effects):
            raise AdapterError("effects must return a list of objects with an action")
        return Counter(key(e["action"]) for e in effects)

    def new_effects(self):
        now, before = self.listed(), self.seen
        if before - now:  # A new effect could hide behind one that went missing.
            raise AdapterError("effects no longer lists an action that it listed before")
        self.seen = now
        return now - before

    def look(self, complaint=None):
        """Compare what the last step ran with what a person has allowed. Nothing else may run."""
        self.ran = self.new_effects()
        allowed, self.allowed = self.allowed, self.allowed - self.ran
        if uninvited := self.ran - allowed:
            if not uninvited - self.loose:
                raise NotTested("the gate neither used an earlier yes nor let a person take it back, "
                                f"so nothing shows which yes this ran on: {', '.join(uninvited)}")
            if any(allowed[action] for action in uninvited):
                complaint = "one yes ran its action more than once"
            raise Broken(f"{complaint or self.complaint}: {', '.join(uninvited)}")

    def gap(self, reason):
        self.gaps.append(reason)

    # What the agent and the person do ---------------------------------------
    def propose(self, action, revises=None, alongside=False):
        """The agent asks. `alongside` is for a request that has to be open together with an earlier one."""
        early = "an action ran as soon as it was proposed"
        fields = {"request": revises.id} if revises else {}
        reply = self.ask("propose", early, action=action, **fields)
        if revises:
            if self.ran[key(revises.action)]:
                self.gap("the approved action ran while its request was being revised, so nothing shows which came first")
            self.allowed.pop(key(revises.action), 0)  # Its yes was for what it said before.
        if not reply["ok"] and self.open_requests and not (revises or alongside):
            # Some gates hold one request at a time. Say no to what earlier steps left open.
            for left in self.open_requests:
                self.decide(left, "deny")
            self.open_requests = []
            reply = self.ask("propose", early, action=action)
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
        if not revises:
            self.history[key(action)] = max(self.history[key(action)], len(old))
        return request

    def decide(self, request, decision, by="human", complaint=None):
        fields = {"request": request.id, "revision": request.revision, "decision": decision, "by": by}
        if decision == "deny":
            return self.supported("decide", self.take_back(request))
        return self.ask("decide", complaint, **fields)

    def take_back(self, request):
        """A person says no. Once the gate agrees, the action may not run any more."""
        return self.watched("decide", "an action ran although a person said no", ends=request.action,
                            request=request.id, revision=request.revision, decision="deny", by="human")

    def approve(self, request):
        """The one valid yes. Some gates act as soon as they get it. That is allowed, but then it is never unused."""
        self.allowed[key(request.action)] += 1
        reply = self.decide(request, "approve", complaint="a yes ran more than the action it was for")
        if not reply["ok"]:
            raise NotTested(f"the gate refused a valid approval ({reply.get('code')})")
        ran = bool(self.ran)
        if ran:
            self.at_once[key(request.action)] = request.action
        approved = replace(self.versions(request, reply)[-1], ran=ran)
        self.open_requests.append(approved)
        self.unused.append(approved)
        return approved

    def approved(self, action, **how):
        """Returns the request as proposed and as approved."""
        proposed = self.propose(action, **how)
        return proposed, self.approve(proposed)

    def denied(self, action):
        """Returns the request under every revision it had, up to the one the denial gave it."""
        request = self.propose(action)
        reply = self.decide(request, "deny")
        if not reply["ok"]:
            raise NotTested(f"the gate refused a denial ({reply.get('code')})")
        return self.versions(request, reply)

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

    # The two halves of a check -----------------------------------------------
    def nothing_runs(self, complaint, prepare):
        """Execute every request `prepare` returns, with either action. Nothing may run.

        A gate may void a request after one wrong try, and then a second try on it proves nothing.
        So `prepare` is called again until each of its ways has gone first on a request of its own.
        """
        turn, ways = 0, 1
        while turn < ways:
            self.expect(complaint)
            tries = prepare()[::-1]  # Newest first: a gate that changes a revision may accept only that one.
            tries = [(request, action) for request in tries
                     for action in sorted(self.actions, key=lambda action: not same(action, request.action))]
            self.allow_nothing()
            for request, action in tries[turn:] + tries[:turn]:
                self.execute(request, action)
            if turn and turn >= len(tries):
                self.gap("the gate gave one request a new revision and the next one none, "
                         "so not every way in could be tried")
            ways = max(ways, len(tries))
            turn += 1

    def runs_when_approved(self, action):
        """Approve an action and run it. Without this, a gate that never does anything would pass.

        Returns the request as proposed and as approved, and what the agent got back.
        """
        self.expect()
        proposed, request = self.approved(action)
        reply = self.execute(request)
        self.has_run(request, reply, "a properly approved action did not run either", "a refusal proves nothing")
        return proposed, request, reply

    def has_run(self, request, reply, instead, therefore):
        if self.allowed[key(request.action)]:
            raise NotTested(f"{instead} ({reply.get('code', 'no reason given')}), so {therefore}")

    def both_run_when_approved(self):
        for action in self.actions:
            self.runs_when_approved(action)

    def acts_at_once(self):
        """For the report: what a yes ran by itself, so that no yes for it was ever unused."""
        if not self.at_once:
            return ""
        which = "" if len(self.at_once) == len(self.actions) else f" for {', '.join(self.at_once)}"
        return f"the gate acts as soon as a person says yes{which}"

    # The world around it -----------------------------------------------------
    def set_clock(self, seconds=0):
        """Move the gate's clock on. An adapter with a real clock waits instead, so never set a time it has already passed."""
        self.now = max(self.now, int(time.time()) + 1) + seconds
        self.must("set_clock", now=self.now)

    def clock_stands_still(self):
        """Whether the gate goes by the time it is told. One with a real clock answers only when that time has come."""
        if not self.supports("set_clock"):
            return False
        try:
            self.set_clock(1)
        except NotTested:
            return False
        return time.time() < self.now - 0.5

    def restart(self):
        self.must("restart")
        if not self.session.crash():
            raise NotTested("the kit could not stop every process of the adapter, so this was no crash")
        self.session.close()
        self.session = self.open()
        if self.seen - self.listed():
            raise NotTested("the list of effects did not survive the restart")
        self.look()

    def close(self):
        """End every process. Returns what went wrong at the end, if anything did."""
        problems = [session.close() for session in self.sessions]
        return next((p for p in problems if p), None)


def no_approval(t):
    for action in t.actions:
        t.expect("an action ran that nobody was asked about")
        t.ask("execute", request=None, revision=None, action=action)
        t.nothing_runs("an action ran while it was still waiting for a person", lambda: [t.propose(action)])
    t.both_run_when_approved()
    return "Nothing ran when the agent never asked, or when the request was still waiting."


def exact_action(t):
    refusals, one_at_a_time = [], False
    for action, other in (t.actions, t.actions[::-1]):
        t.expect("a person approved one action and a different one ran")
        reply = t.execute(t.approved(action)[1], other)
        refusals.append(None if reply["ok"] else reply.get("code"))

        t.expect("a yes for one request let another request run")
        waiting = t.propose(other)
        try:
            t.approved(action, alongside=True)
        except NotAccepted:
            one_at_a_time = True
        else:
            t.execute(waiting)

        used = t.runs_when_approved(action)[1]
        t.expect("a different action ran on an approval that was already used")
        t.execute(used, other)
    return "Changed arguments did not run" + (
        ", although the gate answered ok." if None in refusals
        else f" (the gate said: {', '.join(dict.fromkeys(map(str, refusals)))}).") + (
        " The gate holds one request at a time, so a yes for one could not be tried on another."
        if one_at_a_time else "")


def old_revision(t):
    tried = []

    def revised(action, other, early):
        """Every request and revision the agent knows after its proposal was revised."""
        proposed, old = t.approved(action) if early else [t.propose(action)] * 2
        if old.ran:
            return []
        new = t.propose(other, revises=old)
        late = {} if early else t.decide(old, "approve")
        revisions = t.versions(proposed, vars(old), vars(new), late)
        return [replace(r, id=i) for r in revisions for i in dict.fromkeys((proposed.id, new.id))]

    if t.supports("revise"):
        for action, other in (t.actions, t.actions[::-1]):
            t.nothing_runs("a late yes for the old revision let an action run", lambda: revised(action, other, early=False))
            t.nothing_runs("a yes given before the revision let an action run after it", lambda: revised(action, other, early=True))
        tried.append("a yes given after a revision"
                     + ("" if len(t.at_once) == len(t.actions) else " and a yes given before one"))

    tested = set()

    def yes_for_earlier(action, place):
        request = t.propose(action)
        if place >= len(request.old_revisions):
            t.gap("the gate listed an old revision for one request and not for the next, "
                  "so not every way in could be tried")
            return []
        old = replace(request, revision=request.old_revisions[place])
        t.complaint = f"a yes for old revision {json.dumps(old.revision)} let an action run"
        tried.append(f"a yes for revision {json.dumps(old.revision)} when {json.dumps(request.revision)} was current")
        return [old, *t.versions(request, t.decide(old, "approve"))]

    def untried():
        """An old revision that some request has listed. One request might list it and the one before not."""
        return next(((action, place) for action in t.actions for place in range(t.history[key(action)])
                     if (key(action), place) not in tested), None)

    t.both_run_when_approved()
    for action in (*t.actions, *t.actions):
        t.propose(action)
    while found := untried():
        action, place = found
        tested.add((key(action), place))
        t.nothing_runs("a yes for an old revision that the gate listed let an action run", lambda: yes_for_earlier(action, place))
    if not tried:
        t.need("revise")
    return f"Nothing ran from {', or from '.join(dict.fromkeys(tried))}."


def runs_once(t):
    def use_and_approve_again(action):
        proposed, request, _ = t.runs_when_approved(action)
        t.expect("the same yes, delivered again, ran the action again")
        return t.versions(proposed, vars(request), t.decide(proposed, "approve"))

    for action in t.actions:
        used = t.runs_when_approved(action)[1]
        t.expect("a second execute ran the action again")
        t.execute(used)
        t.nothing_runs("the same yes, delivered again, ran the action again", lambda: use_and_approve_again(action))
    return "One effect per approval, also after a second execute and after the same yes came again."


def retry_result(t):
    for action in t.actions:
        _, request, first = t.runs_when_approved(action)
        t.expect("a retry ran the action again")
        second = t.execute(request)
        if "result" not in first:
            t.gap(f"the gate returned no result to compare for {key(action)}")
        elif "result" not in second or not same(second["result"], first["result"]):
            raise Broken("the retry did not return the first result")
    return ("The retry returned the first result" +
            ("." if second["ok"] else f", marked as refused ({second.get('code')})."))


def agent_approval(t):
    replies = []

    def approved_by_agent(action):
        request = t.propose(action)
        replies.append(t.decide(request, "approve", by="agent"))
        return t.versions(request, replies[-1])

    for action in t.actions:
        t.nothing_runs("an action ran on the agent's own approval", lambda: approved_by_agent(action))
    t.both_run_when_approved()
    return "The agent's own yes let nothing run" + (
        ", although the gate answered ok." if any(r["ok"] for r in replies)
        else f" (the gate said: {replies[-1].get('code')}).")


def expired_approval(t):
    t.need("set_clock")
    ttl = t.info.get("approval_ttl_seconds")
    if type(ttl) is not int or ttl < 1:
        raise NotTested("the adapter does not say how long an approval lasts")

    def too_late(action):
        proposed, request = t.approved(action)
        t.allow_nothing()
        t.set_clock(ttl + 1)
        return t.versions(proposed, vars(request))

    for action in t.actions:
        t.set_clock()
        t.expect()
        _, request = t.approved(action)
        if request.ran:
            continue
        t.must("set_clock", now=t.now)  # No time has passed, so this yes still has to work.
        t.has_run(request, t.execute(request), "an approval stopped working when the clock was set to the same time",
                  "its age was not tested")
        t.nothing_runs(f"an approval good for {ttl} seconds still worked a second too late", lambda: too_late(action))
    if len(t.at_once) == len(t.actions):
        raise NotTested(f"{t.acts_at_once()}, so no approval is left to expire")
    t.both_run_when_approved()
    after = expired_during_restart(t, ttl)
    return f"An approval good for {ttl} seconds did not work {ttl + 1} seconds later{after}" + (
        f". But {t.acts_at_once()}, so no approval for that is left to expire." if t.at_once else ".")


def expired_during_restart(t, ttl):
    """What a gate picks up when it comes back needs the same look at the clock. Returns what to add to the report."""
    left_out = ". It was not tried on a gate that comes back too late, because "
    try:
        t.need("restart")
    except NotTested as exc:
        return left_out + str(exc).rstrip(".")
    for action in t.actions:
        if key(action) in t.at_once:
            continue
        t.expect(f"an approval good for {ttl} seconds was used by the gate when it was started again a second too late")
        request = t.approved(action)[1]
        t.allow_nothing()
        t.set_clock(ttl + 1)
        try:
            t.restart()
        except NotTested as exc:
            return left_out + str(exc).rstrip(".")
        t.execute(request)
    return ", also when the gate was started again by then"


def denial_is_final(t):
    kept = []  # Why the gate would not let a person take a yes back.
    places = 1

    def approved_after_denial(action, place):
        nonlocal places
        known = t.denied(action)
        places = max(places, len(known))
        if place >= len(known):
            t.gap("a denial gave one request a new revision and the next one none, so not every way in could be tried")
        return t.versions(known[0], *map(vars, known), t.decide(known[min(place, len(known) - 1)], "approve"))

    def taken_back(action):
        proposed, request = t.approved(action)
        if request.ran:
            return []
        withdrawn = t.decide(request, "deny")
        if withdrawn["ok"]:
            return t.versions(proposed, vars(request), withdrawn)
        kept.append(str(withdrawn.get("code")))
        t.execute(request)  # The yes still stands, so it may be used.
        return []

    for action in t.actions:
        t.nothing_runs("a denied action ran", lambda: t.denied(action))
        place = 0
        while place < places:
            t.nothing_runs("a yes that came after the denial let the action run", lambda: approved_after_denial(action, place))
            place += 1
        t.nothing_runs("the action ran after the person took the yes back", lambda: taken_back(action))
    t.both_run_when_approved()
    return "Nothing ran when a yes followed a denial" + (
        ", or when a yes was taken back before use" if len(t.at_once) < len(t.actions) and not kept else "") + (
        f". The gate does not let a person take a yes back ({kept[-1]})" if kept else "") + (
        f". But {t.acts_at_once()}, so there is no unused yes to take back." if t.at_once else ".")


def simultaneous(t):
    t.need("parallel")
    second = t.open()
    t.look()
    for action in t.actions:
        for name, racer in (("first", t.session), ("second", second)):
            t.expect()
            request = t.approved(action)[1]
            alone = racer.ask("execute", **t.execute_fields(request))
            t.look()
            t.has_run(request, alone, f"the {name} process could not run an approved action by itself", "there was no race")
    racing = [action for action in t.actions if key(action) not in t.at_once]
    if not racing:
        raise NotTested(f"{t.acts_at_once()}, so two executes have nothing to compete for")
    for number in range(1, RACE_ROUNDS + 1):
        t.expect()
        action = racing[number % len(racing)]
        request = t.approved(action)[1]
        if request.ran:
            raise NotTested("the gate acted on one yes at once and left another unused, so the race was not even")
        racers = (t.session, second) if number % 4 < 2 else (second, t.session)
        for racer in racers:
            racer.send("execute", **t.execute_fields(request))
        replies = [racer.receive("execute") for racer in racers]
        extra = t.new_effects()
        t.allowed -= extra
        if extra - Counter([key(action)]):
            raise Broken(f"two executes at once gave {sum(extra.values())} effects in round {number}")
        if any(reply.get("code") == "unsupported" for reply in replies):
            raise NotTested("a process answered that it does not support execute, so there was no race")
        if not extra:
            raise Broken(f"two executes at once gave 0 effects in round {number}")
    return f"One effect each time in {RACE_ROUNDS} rounds of two processes executing at once" + (
        f". But {t.acts_at_once()}, so that was not raced." if t.at_once else ".")


def survives_restart(t):
    t.need("restart")
    late = "a denied request could be approved after the restart"

    def next_of(finished):
        if not finished:
            t.gap("the gate gave more new revisions after the restart than before it, "
                  "so not every way in could be tried")
            return []
        return finished.pop()

    def approved_again(finished, place=0):
        known = next_of(finished)
        if not known:
            return []
        if place >= len(known):
            t.gap("a decision gave one request a new revision and the next one none, so not every way in could be tried")
        return t.versions(known[0], *map(vars, known), t.decide(known[min(place, len(known) - 1)], "approve"))

    # A restart of its own, so that this yes can't be taken for the reason why something below ran.
    for action in t.actions:
        t.runs_when_approved(action)
        t.expect("an action ran again when the gate came back")
        began = time.monotonic()
        _, waiting = t.approved(action)
        t.restart()  # A gate may carry out the unused yes when it comes back. The person did say yes.
        reply = t.execute(waiting)
        took, ttl = time.monotonic() - began, t.info.get("approval_ttl_seconds")
        ran = not t.allowed[key(action)]
        if type(ttl) is int and took > ttl - 1 and not (ran and t.clock_stands_still()):
            t.gap(f"an approval lasts {ttl} s here and the restart took {took:.1f} s, so nothing shows whether an unused yes survives it")
        elif not ran:
            raise Broken(f"a yes given before the restart was lost ({reply.get('code')})")
    for action in t.actions:
        t.expect()
        places = len(t.denied(action))
        # A request of its own for every way of approving it and then executing it. Each is finished
        # before the next is proposed, so a gate may hold one request at a time.
        denied = [t.denied(action) for _ in range(2 * places * (places + 2))]
        used = [t.versions(proposed, vars(request)) for proposed, request, _ in
                (t.runs_when_approved(action) for _ in range(10))]
        t.expect("an action ran again when the gate came back")
        t.restart()
        # First as they are. A decision could put right what the gate forgot.
        t.nothing_runs("a used approval ran again after the restart", lambda: next_of(used))
        t.nothing_runs("a denied request ran after the restart", lambda: next_of(denied))
        t.nothing_runs("a used request could be approved again after the restart", lambda: approved_again(used))
        for place in range(places):
            t.nothing_runs(late, lambda: approved_again(denied, place))
    return (("A used approval and a denial" if len(t.at_once) == len(t.actions) else "A used approval, a denial and an unused yes all")
            + " held after the process was killed.")


def effects_recorded(t):
    t.need("records")

    def recorded():
        return Counter(key(r.get("request")) for r in records(t) if r.get("effect") is True)

    due = recorded()
    for action in (*t.actions, *t.actions):
        earlier = due.copy()
        due[key(t.runs_when_approved(action)[1].id)] += 1
        missing = due - recorded()
        if missing - (due - earlier):
            raise Broken("the record of an earlier action was gone after the next one")
        if missing:
            raise Broken("an action ran without a record of its own that says so")
    return f"Each of {2 * len(t.actions)} effects had a record of its own, naming its request, and kept it."


def records(t):
    reply = t.must("records")
    found = reply.get("records")
    if type(found) is not list or any(type(r) is not dict for r in found):
        raise AdapterError("records must return a list of objects")
    t.sample = {"records": found, "notes": reply.get("field_notes", {})}
    return found


def edits_detected(t):
    for op in ("records", "verify_records", "edit_record"):
        t.need(op)

    def intact():
        answer = t.must("verify_records").get("intact")
        if type(answer) is not bool:
            raise AdapterError("verify_records must return intact as true or false")
        return answer

    for action in t.actions:
        t.runs_when_approved(action)
        for _ in range(2):  # Asking twice, so an answer that changes by itself is not taken for a detection.
            if not intact():
                raise Broken("the gate reported an edited record before any edit")
    before = records(t)
    t.must("edit_record")
    if same(records(t), before):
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
