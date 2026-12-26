import json
import os
from pathlib import Path
import sys

import pytest

from conformance.__main__ import main
from conformance.checks import CHECKS, run_check, run_checks
from conformance.report import markdown, summarize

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
