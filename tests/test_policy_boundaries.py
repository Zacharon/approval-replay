from test_career_agent_platform import code, decide, inspect, propose


def test_unmatched_policy_and_expired_hold(env):
    app, a, clock = env
    job = propose(app,a["agent"],"unmatched","manual")["job"]
    assert app.tick(a["worker"])["state"] == "escalated"
    view = inspect(app,a["human"],job)
    assert view["events"][-1]["reason"] == "no_unique_policy" and view["service_version"] == 0
    code("wrong_state",decide,app,a["human"],"approve",job,2,"overrule")
    held = propose(app,a["agent"],"expiry")["job"]
    app.tick(a["worker"])
    clock[0] += 300
    code("deadline",decide,app,a["human"],"approve",held,2,"late")
    assert app.tick(a["worker"])["state"] == "escalated"
    assert inspect(app,a["agent"],held)["service_version"] == 0


def test_conflicting_approved_changes_preserve_newer_service(env):
    app,a,_ = env
    jobs = []
    for key, category in [("first","urgent"),("second","routine")]:
        jid = propose(app,a["agent"],key,category)["job"]
        assert app.tick(a["worker"])["state"] == "held"
        jobs.append(jid)
    for key,jid in zip(("first","second"),jobs):
        decide(app,a["human"],"approve",jid,2,key)
    assert app.tick(a["worker"])["state"] == "applied"
    assert app.tick(a["worker"])["state"] == "escalated"
    view = inspect(app,a["human"],jobs[-1])
    assert view["events"][-1]["reason"] == "service_conflict"
    assert (view["service_version"],view["service_queue"]) == (1,"rapid")
