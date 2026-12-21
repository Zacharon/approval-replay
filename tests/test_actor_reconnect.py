import sqlite3
from concurrent.futures import ThreadPoolExecutor
from service_policy import App, digest
from test_career_agent_platform import code, decide, propose


def test_credential_rotation_preserves_ack_and_original_authority(env):
    app, actors, clock = env
    ack = propose(app, actors["agent"])
    app.revoke(actors["agent"])
    replacement = app.issue("agent", "tenant-a", "router", "ops", "agent", 5000)
    reopened = App(app.path, now=lambda: clock[0])
    assert propose(reopened, replacement) == ack
    code("key_conflict", propose, reopened, replacement, "one", "routine")
    code("unauthorized", propose, reopened, actors["agent"])
    assert reopened.tick(actors["worker"])["state"] == "escalated"


def test_replay_namespace_isolates_every_dimension(env):
    app, actors, _ = env
    ack = propose(app, actors["agent"])
    for identity in [
        ("other","tenant-a","router","ops","agent"),
        ("agent","other","router","ops","agent"),
        ("agent","tenant-a","other","ops","agent"),
        ("agent","tenant-a","router","other","agent"),
        ("agent","tenant-a","router","ops","human"),
    ]:
        token = app.issue(*identity, 5000)
        assert propose(app, token)["job"] != ack["job"]


def test_concurrent_rotated_credentials_and_human_decision(env):
    app, a, _ = env
    other = app.issue("agent", "tenant-a", "router", "ops", "agent", 5000)
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(lambda token: propose(app, token), (other,a["agent"]))
    assert first == second
    held = app.tick(a["worker"])
    job = held["job"]
    approved = decide(app, a["human"], "approve", job, held["revision"], "ok")
    app.tick(a["worker"])
    app.revoke(a["human"])
    new_human = app.issue("human", "tenant-a", "router", "ops", "human", 5000)
    assert decide(app, new_human, "approve", job, held["revision"], "ok") == approved


def test_legacy_ambiguous_receipts_block_replay(env):
    app, a, _ = env
    ack = propose(app, a["agent"])
    second = app.issue("agent", "tenant-a", "router", "ops", "agent", 5000)
    other = propose(app, second, "different")
    # The initial release allowed both credentials to persist distinct jobs for the same key.
    with sqlite3.connect(app.path) as db:
        db.execute("UPDATE requests SET key='one', payload=(SELECT payload FROM requests WHERE principal=? AND key='one') WHERE principal=? AND key='different'",
                   (digest(a["agent"]),digest(second)))
    assert other["job"] != ack["job"]
    code("ambiguous_replay", propose, app, second)
    with sqlite3.connect(app.path) as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2
