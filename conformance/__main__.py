"""Command line for the kit.

    python -m conformance run [options] -- ADAPTER COMMAND
    python -m conformance self-test [options]
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
from pathlib import Path
import sys

from conformance.checks import CHECKS, run_check, run_checks
from conformance.report import count_line, markdown, summarize, table

EXIT_CODES = "exit codes: 0 every check passed; otherwise the first that applies: 1 a check failed, 2 an adapter error, 3 something was not tested"


def save(prefix, report, page):
    if prefix:
        prefix.parent.mkdir(parents=True, exist_ok=True)
        for suffix, text in ((".json", json.dumps(report, indent=2) + "\n"), (".md", page)):
            path = prefix.with_name(prefix.name + suffix)
            path.write_text(text, encoding="utf-8", newline="\n")
            print(f"wrote {path}")


def exit_code(summary):
    return 1 if summary["fail"] else 2 if summary["error"] else 3 if summary["not tested"] else 0


def run(args, command):
    chosen = [c for c in CHECKS if not args.only or c.id in args.only]
    report = summarize(run_checks(command, chosen, args.timeout, args.jobs), args.gate_version)
    print(f"{report['gate']}\n")
    for check in report["checks"]:
        print(f"{check['id']:>3}  {check['result'].upper():<11} {check['rule']}\n{'':17}{check['detail']}")
    print(f"\n{count_line(report['summary'])}")
    save(args.out, report, markdown(report))
    return exit_code(report["summary"])


def self_test(args):
    """The checks must pass the reference gate and catch every broken one."""
    from conformance.broken_gates import BROKEN
    good = summarize(run_checks([sys.executable, "-m", "conformance.reference_gate"], jobs=args.jobs,
                                timeout=args.timeout))
    print(f"reference gate: {count_line(good['summary'])}")

    def attempt(item):
        name, broken = item
        command = [sys.executable, "-m", "conformance.broken_gates", name]
        outcome = run_check(CHECKS[broken.check - 1], command, args.timeout)
        return {"gate": name, "flaw": broken.flaw, "check": broken.check, "result": outcome.result,
                "detail": outcome.detail,
                "caught": outcome.result == "fail" and broken.finding in outcome.detail}

    with ThreadPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(attempt, BROKEN.items()))
    for row in rows:
        print(f"{'caught' if row['caught'] else 'MISSED':<7} by check {row['check']:>2}  {row['gate']}: {row['detail']}")
    caught = sum(row["caught"] for row in rows)
    unproven = [c.id for c in CHECKS if not any(r["caught"] for r in rows if r["check"] == c.id)]
    ok = caught == len(rows) and not unproven and good["summary"]["pass"] == len(CHECKS)
    line = (f"{caught} of {len(rows)} broken gates caught. "
            f"The reference gate passed {good['summary']['pass']} of {len(CHECKS)} checks.")
    print(f"\n{line}")
    page = "\n".join([
        "# Do the checks work?", "", f"**{line}** Run on {date.today().isoformat()} with {good['ran_on']}.", "",
        "Each gate below is the reference gate or the bundled service with one protection removed. It "
        "counts as caught only when the check beside it fails, for the expected reason.", "",
        *table(("Check", "Broken gate", "What is wrong with it", "Caught", "What the check said"),
               [(r["check"], f"`{r['gate']}`", r["flaw"], "yes" if r["caught"] else "**NO**", r["detail"])
                for r in rows])])
    save(args.out, {"ok": ok, "date": date.today().isoformat(), "ran_on": good["ran_on"],
                    "reference_gate": good["checks"], "broken_gates": rows}, page)
    return 0 if ok else 1


def main(argv):
    split = argv.index("--") if "--" in argv else len(argv)
    own, command = argv[:split], argv[split + 1:]
    options = argparse.ArgumentParser(add_help=False)
    options.add_argument("--out", type=Path, metavar="PREFIX", help="write PREFIX.json and PREFIX.md")
    options.add_argument("--jobs", type=int, default=4, help="checks to run at once (default 4)")
    options.add_argument("--timeout", type=float, default=30, help="seconds to wait for each reply (default 30)")
    parser = argparse.ArgumentParser(prog="python -m conformance", description=__doc__, epilog=EXIT_CODES,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("run", parents=[options], help="test one gate", epilog=EXIT_CODES)
    one.add_argument("--only", type=lambda text: {int(n) for n in text.split(",")}, metavar="1,2",
                     help="run only these checks")
    one.add_argument("--gate-version", default="", metavar="TEXT", help="shown on the result page")
    commands.add_parser("self-test", parents=[options], help="prove the checks catch broken gates")
    args = parser.parse_args(own)
    if args.command == "self-test":
        return self_test(args)
    if not command:
        parser.error("put your adapter command after --")
    if args.only and not args.only <= {c.id for c in CHECKS}:
        parser.error(f"checks are numbered 1 to {len(CHECKS)}")
    return run(args, command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
