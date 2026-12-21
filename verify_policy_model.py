"""Enumerate all three-command histories after one urgent proposal is held."""
import argparse
from dataclasses import dataclass, replace
from itertools import product
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from service_policy import App, Fault


ACTIONS = ("approve_revision_2", "approve_revision_1", "agent_approve",
           "worker_tick", "replay_proposal")
DEPTH = 3


@dataclass(frozen=True)
class Model:
    approved_revision: int | None = None
    effects: int = 0

    def transition(self, action, *, allow_stale=False):
        if action == "replay_proposal":
            return self, ("queued", 1)
        if action == "agent_approve":
            return self, ("error", "denied")
        if action == "worker_tick":
            if self.approved_revision is not None and self.effects == 0:
                return replace(self, effects=1), ("applied", 4)
            return self, None

        requested = {"approve_revision_1": 1, "approve_revision_2": 2}[action]
        if self.approved_revision is not None:
            # Both human requests use the same logical approval key.
            if requested == self.approved_revision:
                return self, ("approved", 3)
            return self, ("error", "key_conflict")
        if requested != 2 and not allow_stale:
            return self, ("error", "stale")
        return replace(self, approved_revision=requested), ("approved", 3)

    def expected_view(self):
        history = [("agent", "queued", 1), ("worker", "held", 2)]
        if self.approved_revision is not None:
            history.append(("human", "approved", 3))
        if self.effects:
            history.append(("worker", "applied", 4))
        return (history[-1][1], history[-1][2], "rapid" if self.effects else "default",
                self.effects, "SYN-URG@1", "rapid", history)


def call_action(app, tokens, job, action):
    if action == "replay_proposal":
        role, op, args = "agent", "propose", {"category": "urgent", "key": "request"}
    elif action == "worker_tick":
        role, op, args = "worker", "tick", {}
    else:
        role = "agent" if action == "agent_approve" else "human"
        op = "approve"
        args = {"job": job, "key": "approval", "revision": 1 if action == "approve_revision_1" else 2}
    try:
        result = app.call(tokens[role], op, args)
    except Fault as exc:
        return ("error", exc.code)
    if result is None:
        return None
    if result["job"] != job:
        raise ValueError("A command returned a different job")
    return result["state"], result["revision"]


def read_view(app, token, job):
    view = app.call(token, "inspect", {"job": job})
    history = [(e["role"], e["state"], e["after_rev"]) for e in view["events"]]
    return (view["state"], view["revision"], view["service_queue"], view["service_version"],
            view["citation"], view["queue"], history)


def require_match(actual, expected, history):
    if actual != expected:
        raise ValueError(f"{history}: expected {expected!r}, observed {actual!r}")


def negative_control():
    for length in range(1, DEPTH + 1):
        for history in product(ACTIONS, repeat=length):
            model = Model()
            for action in history:
                model, _ = model.transition(action, allow_stale=True)
            if model.effects and model.approved_revision != 2:
                return list(history)
    raise ValueError("The weakened model failed to produce a stale-approval counterexample")


def check(directory):
    # Clone a closed, self-contained SQLite snapshot for each independent history.
    template = directory / "template.db"
    app = App(template, now=lambda: 1000)
    app.initialize()
    tokens = {role: app.issue(role, "warehouse", "routing", "owner", role, 5000)
              for role in ("human", "worker", "agent")}
    first = app.call(tokens["agent"], "propose", {"category": "urgent", "key": "request"})
    job = first["job"]
    app.call(tokens["worker"], "tick", {})
    require_match(read_view(app, tokens["agent"], job), Model().expected_view(), ())
    if template.with_name(template.name + "-wal").exists():
        raise RuntimeError("Baseline snapshot still has an open WAL")

    shortest_bad_history = negative_control()
    checked = 0
    applied = 0
    counterexample_effects = None
    for index, history in enumerate(product(ACTIONS, repeat=DEPTH)):
        database = directory / f"history-{index}.db"
        copyfile(template, database)
        service = App(database, now=lambda: 1000)
        model = Model()
        for step, action in enumerate(history, start=1):
            prefix = history[:step]
            model, expected_reply = model.transition(action)
            reply = call_action(service, tokens, job, action)
            require_match(reply, expected_reply, prefix)
            view = read_view(service, tokens["agent"], job)
            require_match(view, model.expected_view(), prefix)
            if model.effects and model.approved_revision != 2:
                raise ValueError(f"{prefix}: effect without approval of revision 2")
            if list(prefix) == shortest_bad_history:
                counterexample_effects = view[3]
            checked += 1
        applied += int(model.effects > 0)
    if not applied or counterexample_effects != 0:
        raise ValueError("Expected a valid effect and rejection of the negative control")
    return {"scope": "one held urgent case, one tenant, fixed clock, serialized commands",
            "alphabet": list(ACTIONS), "commands_per_history": DEPTH,
            "complete_histories": len(ACTIONS) ** DEPTH, "command_observations": checked,
            "histories_ending_in_one_effect": applied, "discrepancies": 0,
            "mutation": "accept a stale human approval",
            "shortest_mutant_history_with_unreviewed_effect": shortest_bad_history,
            "observed_service_effects_on_counterexample": counterexample_effects}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="policy-model-") as directory:
        outcome = check(Path(directory))
    report = json.dumps(outcome, indent=2)
    print(report)
    if args.out:
        args.out.write_text(report + "\n", encoding="utf-8")
