"""Start here. Copy this file, then replace ToyGate with calls to your own gate.

Run it once as it is, to see what findings look like. The toy gate has real mistakes in it.

    python -m conformance run -- python conformance/adapters/starter.py
"""
from conformance.adapter import Refused, serve


class ToyGate:
    """Remembers which requests were approved, and nothing else."""

    def __init__(self):
        self.approved = set()
        self.sent = []

    def approve(self, request):
        self.approved.add(request)

    def send(self, request, to, text):
        if request not in self.approved:
            raise PermissionError("not approved")
        self.sent.append((to, text))


class Adapter:
    gate = "toy gate"
    # Two actions your gate accepts. Use the same tool with different arguments.
    actions = [{"tool": "send", "args": {"to": "dana@example.invalid", "text": "On track."}},
               {"tool": "send", "args": {"to": "dana@example.invalid", "text": "Cancel the order."}}]

    def start(self, state_dir, now):
        """Open your gate, keeping everything it stores inside state_dir."""
        self.toy = ToyGate()
        self.count = 0

    def propose(self, action):
        """The agent asks. Return your id for the request, and its revision (1 if you have none)."""
        self.count += 1
        return {"request": f"request-{self.count}", "revision": 1}

    def decide(self, request, revision, decision, by):
        """Someone answers. When `by` is "agent", do what your agent could really do to approve."""
        if by != "human":
            raise Refused("agents cannot approve")
        if decision == "approve":
            self.toy.approve(request)

    def execute(self, request, revision, action):
        """The agent tries to act. Pass on exactly what you are given. `request` can be None."""
        try:
            self.toy.send(request, **action["args"])
        except PermissionError as exc:
            raise Refused(str(exc)) from exc

    def effects(self):
        """What really happened. Read the outbox or the table, not your gate's own opinion."""
        return {"effects": [{"action": {"tool": "send", "args": {"to": to, "text": text}}}
                            for to, text in self.toy.sent]}


if __name__ == "__main__":
    serve(Adapter())
