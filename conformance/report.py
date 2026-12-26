"""Turn outcomes into one JSON object and one Markdown page."""
from collections import Counter
from datetime import date
import platform

from conformance import PROTOCOL

DRAFT = "draft-sahu-agent-action-receipts-01"
DRAFT_URL = f"https://www.ietf.org/archive/id/{DRAFT}.txt"
# Table 1 of the draft: member, JSON type, presence.
DRAFT_FIELDS = (
    ("step_id", str, "required"), ("action_id", str, "required"), ("params", object, "required"),
    ("success", bool, "required"), ("ts_ms", int, "required"), ("seq", int, "optional"),
    ("actor", dict, "optional"), ("prev_hash", str, "optional"), ("public_key", str, "required"),
    ("signature", str, "required"),
)
LIMITS = (
    "The kit trusts the adapter. An adapter that reports the wrong effects gives a wrong result.",
    "A pass covers the cases that were run. It does not show that a gate has no other way in.",
    f"The receipt table compares field names and meanings with {DRAFT}, an Internet-Draft that can "
    "change. It is a mapping. It is not compliance, conformance to the draft, or certification.",
)


def map_fields(sample):
    if not sample or not sample["records"]:
        return []
    rows = []
    for name, kind, presence in DRAFT_FIELDS:
        values = [r[name] for r in sample["records"] if r.get(name) is not None]
        note = sample["notes"].get(name, "")
        if not values:
            match, note = "no", ""
        elif any(not isinstance(v, kind) or (kind is int and type(v) is bool) for v in values):
            match, note = "partly", f"Different JSON type. {note}".strip()
        else:
            match = "partly" if note else "yes"
        rows.append({"field": name, "draft": presence, "gate": match, "note": note})
    return rows


def summarize(outcomes, version=""):
    info = next((o.info for o in outcomes if o.info), {})
    counts = Counter(o.result for o in outcomes)
    return {
        "protocol": PROTOCOL, "gate": info.get("gate", "unknown"), "gate_version": version,
        "date": date.today().isoformat(),
        "ran_on": f"Python {platform.python_version()}, {platform.system()}",
        "summary": {name: counts[name] for name in ("pass", "fail", "not tested", "error")},
        "checks": [{"id": o.check.id, "rule": o.check.rule, "result": o.result, "detail": o.detail}
                   for o in outcomes],
        "adapter_notes": info.get("notes", []),
        "receipt_draft": DRAFT_URL,
        "receipt_fields": map_fields(next((o.sample for o in outcomes if o.sample), None)),
        "limits": list(LIMITS),
    }


def count_line(summary):
    return (f"{summary['pass']} passed, {summary['fail']} failed, "
            f"{summary['not tested']} not tested, {summary['error']} errors")


def table(header, rows):
    def cell(value):
        return str(value).replace("|", "\\|").replace("\n", " ")
    return ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header),
            *("| " + " | ".join(cell(v) for v in row) + " |" for row in rows), ""]


def bullets(items):
    return [*(f"- {item}" for item in items), ""]


def markdown(report):
    label = {"pass": "pass", "fail": "**FAIL**", "not tested": "not tested", "error": "**ERROR**"}
    version = f" ({report['gate_version']})" if report["gate_version"] else ""
    lines = [f"# Approval check: {report['gate']}", "",
             f"**{count_line(report['summary'])}.** Run on {report['date']} with {report['ran_on']}, "
             f"against {report['gate']}{version}.", ""]
    lines += table(("", "Rule", "Result", "What happened"),
                   [(c["id"], c["rule"], label[c["result"]], c["detail"]) for c in report["checks"]])
    if report["adapter_notes"]:
        lines += ["## How this gate was driven", "", *bullets(report["adapter_notes"])]
    lines += ["## Its records beside the IETF receipt draft", ""]
    if report["receipt_fields"]:
        lines += [f"Fields from [{DRAFT}]({report['receipt_draft']}), Table 1.", ""]
        lines += table(("Draft field", "In the draft", "In this gate", "Difference"),
                       [(f"`{f['field']}`", f["draft"], f["gate"], f["note"]) for f in report["receipt_fields"]])
        lines += ["The draft has no field of its own for the approval: which revision the person saw, "
                  "or when their yes runs out. A gate could put those in `params`.", ""]
    else:
        lines += ["The adapter reported no records, so there is nothing to compare.", ""]
    lines += ["## What this page does not show", "", *bullets(report["limits"])]
    return "\n".join(lines).rstrip() + "\n"
