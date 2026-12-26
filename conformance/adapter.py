"""The Python side of an adapter. In another language, follow PROTOCOL.md instead.

Write a class with one method per operation your gate supports, then call `serve(YourClass())`.
The four core operations are propose, decide, execute and effects. Leave out any other method
your gate cannot do. The kit then reports the checks that need it as "not tested".
"""
import json
import sys
import traceback

from conformance import PROTOCOL

OPERATIONS = ("propose", "decide", "execute", "effects", "set_clock", "restart",
              "records", "verify_records", "edit_record")


class Refused(Exception):
    """The gate said no. Raise this for a refusal. Any other exception means the adapter broke."""

    def __init__(self, code, result=None):
        super().__init__(code)
        self.reply = {"ok": False, "code": str(code)}
        if result is not None:
            self.reply["result"] = result


def describe(adapter):
    supports = [op for op in OPERATIONS if hasattr(adapter, op)]
    return {"protocol": PROTOCOL, "gate": adapter.gate, "actions": adapter.actions,
            "supports": supports + list(getattr(adapter, "also_supports", ())),
            "unsupported": getattr(adapter, "unsupported", {}),
            "approval_ttl_seconds": getattr(adapter, "approval_ttl_seconds", None),
            "notes": list(getattr(adapter, "notes", ()))}


def answer(adapter, line):
    try:
        message = json.loads(line)
        op = message.pop("op")
        if op == "start":
            adapter.start(**message)
            return {"ok": True, **describe(adapter)}
        if op not in OPERATIONS or not hasattr(adapter, op):
            return {"ok": False, "code": "unsupported"}
        return {"ok": True, **(getattr(adapter, op)(**message) or {})}
    except Refused as refusal:
        return refusal.reply
    except Exception as exc:
        traceback.print_exc()
        return {"error": f"{type(exc).__name__}: {exc}"}


def serve(adapter):
    """Answer one JSON line with one JSON line until the kit closes stdin."""
    replies = sys.stdout
    sys.stdout = sys.stderr  # A print inside your gate must not land in the protocol.
    for line in sys.stdin:
        if line.strip():
            replies.write(json.dumps(answer(adapter, line)) + "\n")
            replies.flush()
