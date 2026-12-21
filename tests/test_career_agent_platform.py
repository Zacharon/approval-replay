import asyncio
from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from service_policy import App, Fault, JsonAdapter, adk_tools


def propose(app, token, key="one", category="urgent"):
    return app.call(token, "propose", {"key": key, "category": category})


def inspect(app, token, job):
    return app.call(token, "inspect", {"job": job})


def decide(app, actor, op, job, rev, key):
    return app.call(actor, op, {"job": job, "revision": rev, "key": key})


def code(expected, fn, *args):
    with pytest.raises(Fault) as error:
        fn(*args)
    assert error.value.code == expected


def test_principal_isolation_and_tool_denial(env):
    app, a, clock = env
    job = propose(app, a["agent"])["job"]
    for scope in [("other", "router", "ops"), ("tenant-a", "other", "ops"), ("tenant-a", "router", "other")]:
        token = app.issue("other-human", *scope, "human", 5000)
        code("missing", inspect, app, token, job)
        code("missing", decide, app, token, "cancel", job, 1, "x")
    for op in ("approve", "cancel", "rollback", "tick", "arbitrary"):
        code("denied", app.call, a["agent"], op, {})
    code("invalid", app.call, a["agent"], "propose", {"category": "urgent", "key": "a", "tenant": "other"})
    clock[0] = 5000
    code("unauthorized", inspect, app, a["human"], job)


def test_held_approval_restart_rollback(env):
    app, a, clock = env
    args = {"category": "urgent", "key": "same"}
    first = JsonAdapter(app, a["agent"]).invoke("propose", args)
    job = first["job"]
    restarted = App(app.path, now=lambda: clock[0])
    assert restarted.call(a["agent"], "propose", args) == first
    code("key_conflict", propose, app, a["agent"], "same", "routine")
    assert restarted.tick(a["worker"])["state"] == "held"
    assert app.tick(a["worker"]) is None
    held = inspect(app, a["human"], job)
    assert (held["queue"], held["citation"], held["service_version"]) == ("rapid", "SYN-URG@1", 0)
    code("stale", decide, app, a["human"], "approve", job, 1, "ok")
    ok = decide(app, a["human"], "approve", job, held["revision"], "ok")
    assert app.tick(a["worker"])["state"] == "applied"
    assert decide(restarted, a["human"], "approve", job, held["revision"], "ok") == ok
    applied = inspect(app, a["agent"], job)
    assert applied["service_version"] == 1
    assert [e["state"] for e in applied["events"]] == ["queued", "held", "approved", "applied"]
    assert decide(app, a["human"], "rollback", job, applied["revision"], "undo")["state"] == "rolled_back"
    assert inspect(app, a["agent"], job)["service_queue"] == "default"


def test_concurrent_retry(env):
    app, a, _ = env
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: propose(app, a["agent"]), range(8)))
    assert len({r["job"] for r in results}) == 1
    assert len(inspect(app, a["agent"], results[0]["job"])["events"]) == 1


def test_deadline_quota_backoff_and_escalation(env):
    app, a, clock = env
    job = propose(app, a["agent"])["job"]
    def unavailable(category):
        raise TimeoutError
    app.retrieve = unavailable
    assert app.tick(a["worker"])["state"] == "queued"
    assert app.tick(a["worker"]) is None
    clock[0] += 5
    app.tick(a["worker"])
    clock[0] += 10
    assert app.tick(a["worker"])["state"] == "escalated"
    assert inspect(app, a["agent"], job)["events"][-1]["reason"] == "retry_limit"
    for i in range(3):
        propose(app, a["agent"], str(i))
    code("rate_limit", propose, app, a["agent"], "over")
    clock[0] += 301
    assert app.tick(a["worker"])["state"] == "escalated"
    assert propose(app, a["agent"], "over")["state"] == "queued"


def test_recheck_authority_atomicity_and_undo_conflict(env):
    app, a, clock = env
    def approved(key):
        job = propose(app, a["agent"], key)["job"]
        held = app.tick(a["worker"])
        decide(app, a["human"], "approve", job, held["revision"], key)
        return job
    first = approved("a")
    with sqlite3.connect(app.path) as db:
        db.execute("CREATE TRIGGER fail BEFORE INSERT ON events WHEN NEW.state='applied' BEGIN SELECT RAISE(ABORT,'injected'); END")
    with pytest.raises(sqlite3.IntegrityError):
        app.tick(a["worker"])
    assert inspect(app, a["agent"], first)["service_version"] == 0
    with sqlite3.connect(app.path) as db:
        db.execute("DROP TRIGGER fail")
    app.tick(a["worker"])
    approved("b")
    app.tick(a["worker"])
    code("service_conflict", decide, app, a["human"], "rollback", first, 4, "undo")
    third = approved("c")
    app.revoke(a["human"])
    assert app.tick(a["worker"])["state"] == "escalated"
    assert inspect(app, a["agent"], third)["events"][-1]["reason"] == "authority_expired"


def test_adk_tool_parity_and_grounding(env):
    app, a, _ = env
    toolset = adk_tools(app, a["agent"])
    assert set(toolset) == {"inspect", "propose"}
    ack = asyncio.run(toolset["propose"].run_async(args={"category": "routine", "key": "adk"}, tool_context=None))
    assert ack == propose(app, a["agent"], "adk", "routine")
    app.tick(a["worker"])
    view = asyncio.run(toolset["inspect"].run_async(args={"job": ack["job"]}, tool_context=None))
    assert view == inspect(app, a["human"], ack["job"])
    assert (view["queue"], view["citation"]) == ("standard", "SYN-STD@1")
