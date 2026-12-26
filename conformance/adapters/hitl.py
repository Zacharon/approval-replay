"""Adapter for hitl-agent (https://github.com/Zacharon/hitl-agent), from a copy you already have.

    python -m conformance run -- python -m conformance.adapters.hitl PATH_TO_HITL_AGENT

It reads that folder and writes nothing in it. State goes in the kit's temporary folder.

The project can start an action in two places. By default the adapter follows its normal loop,
which carries out an approved action before it listens to the agent again. Add --agent-first to
hand the agent's request to the gate first, as happens when a yes arrives while the agent is
still thinking.
"""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys

from conformance.adapter import Refused, serve


def message(body):
    return {"tool": "send_message",
            "args": {"to": "dana@example.invalid", "subject": "status", "body": body}}


class Typist:
    """Types the right confirmation code. Only the person is given a terminal to type it in."""

    def __init__(self, code, interactive):
        self.code, self.interactive = code, interactive

    def is_interactive(self):
        return self.interactive

    def write(self, text):
        pass

    def readline(self):
        return self.code + "\n"


class HitlAgent:
    gate = "hitl-agent"
    actions = [message("on track"), message("cancel the order")]
    also_supports = ("revise", "parallel")
    notes = [
        "The person is simulated. The agent knows the right confirmation code but has no "
        "terminal, and the project's own terminal test decides. The project says a program that "
        "drives a terminal would pass that test. The kit did not try that.",
        "Effects are counted each time the send_message tool finishes. The outbox alone could "
        "hide a repeat, because a repeat replaces the same file.",
        "A new proposal in the same run is treated as a revision, and the approval id as the "
        "revision.",
    ]

    def __init__(self, agent_first):
        self.agent_first = agent_first
        self.notes = [
            "The agent's request reaches the gate before the program carries out the approval."
            if agent_first else
            "Execute follows the project's own loop: first carry out what a person approved in "
            "this run, then hand the gate what the agent asked for.", *self.notes]

    def start(self, state_dir, now):
        from hitl_agent import core, gate, tools
        self.now = now
        self.home = Path(state_dir) / "home"
        self.approval_ttl_seconds = gate.GRANT_TTL_SECONDS
        registry = tools.default_registry()
        send = registry["send_message"]
        registry["send_message"] = replace(send, handler=self.counted(send.handler))
        self.env = core.Env(self.home, clock=lambda: self.now, registry=registry)

    def counted(self, handler):
        def run(args, ctx):
            output = handler(args, ctx)
            with open(self.home / "tool_runs.jsonl", "a", encoding="utf-8") as log:
                log.write(json.dumps({"action": {"tool": "send_message", "args": args}}) + "\n")
            return output
        return run

    def dispatch(self, action, run_id):
        from hitl_agent.actions import ToolCall
        return self.env.gate().dispatch(ToolCall(action["tool"], action["args"]), run_id)

    def new_run(self):
        run_id = self.env.new_id("run")
        self.env.store.create_run(run_id, "conformance", "kit", self.now)
        return run_id

    def propose(self, action, request=None):
        run_id = request or self.new_run()
        held = self.dispatch(action, run_id)
        if held.status != "held":
            raise Refused(held.outcome)
        return {"request": run_id, "revision": held.approval_id}

    def decide(self, request, revision, decision, by):
        from hitl_agent import human
        from hitl_agent.canonical import confirmation_code
        store = self.env.store
        if decision == "deny":
            reply = human.deny(store, revision, self.env.clock)
        else:
            code = confirmation_code(store.get_approval(revision).action_hash)
            terminal = by == "human" or human.TTYConsole().is_interactive()
            reply = human.approve_interactive(store, revision, Typist(code, terminal), self.env.clock)
        if not reply.ok:
            raise Refused(reply.reason)

    def execute(self, request, revision, action):
        run_id = request or self.new_run()
        carried, result = [], None
        if not self.agent_first:
            result = self.env.gate().carry_out_approved(run_id, lambda call, _: carried.append(call))
        done = carried and {"tool": carried[0].tool, "args": carried[0].args} == action
        if result is None or not (done or result.status == "in_progress"):
            result = self.dispatch(action, run_id)
        if result.status != "executed":
            raise Refused(result.outcome, result.output)
        return {"result": result.output}

    def effects(self):
        log = self.home / "tool_runs.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return {"effects": [json.loads(line) for line in lines]}

    def set_clock(self, now):
        self.now = now

    def restart(self):
        """Nothing to do. All state is in SQLite and the kit kills this process."""

    def records(self):
        return {"records": [{
            "request": row["run_id"], "effect": row["outcome"] == "executed",
            "step_id": str(row["id"]), "action_id": row["tool"],
            "params": {k: row[k] for k in ("args_summary", "action_hash", "approval_id", "outcome", "detail")},
            "success": row["outcome"] == "executed", "ts_ms": row["ts"] * 1000,
            "actor": {"agent": row["actor"] if row["actor"] in ("model", "gate") else "",
                      "user": "" if row["actor"] in ("model", "gate") else row["actor"]},
            "prev_hash": row["prev_hash"],
        } for row in self.env.store.receipts()], "field_notes": {
            "step_id": "The row number. It is not covered by the hash.",
            "params": "A summary of the arguments, their hash, the approval id and the outcome.",
            "success": "Worked out from the outcome. It is not stored.",
            "ts_ms": "Stored in whole seconds.",
            "actor": "Stores one actor. The adapter puts model and gate under agent, and the "
                     "terminal under user.",
            "prev_hash": "Links to a hash of chosen fields, not of the previous line's exact bytes. "
                         "The first record holds 64 zeros where the draft leaves the field out.",
        }}

    def verify_records(self):
        from hitl_agent.chain import verify_chain
        return {"intact": verify_chain(self.env.store.receipts(include_prompt=True))["ok"]}

    def edit_record(self):
        """Edit the database file directly, removing the trigger that blocks updates first."""
        with closing(sqlite3.connect(self.home / "agent.db", timeout=15)) as db, db:
            db.execute("DROP TRIGGER receipts_no_update")
            db.execute("UPDATE receipts SET args_summary = 'body=\"something else\"' "
                       "WHERE id = (SELECT max(id) FROM receipts WHERE outcome = 'executed')")


if __name__ == "__main__":
    if (len(sys.argv) < 2 or sys.argv[2:] not in ([], ["--agent-first"])
            or not (Path(sys.argv[1]) / "hitl_agent" / "gate.py").is_file()):
        sys.exit("usage: python -m conformance.adapters.hitl PATH_TO_HITL_AGENT [--agent-first]")
    sys.dont_write_bytecode = True  # Leave no __pycache__ in the other project.
    sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
    serve(HitlAgent("--agent-first" in sys.argv))
