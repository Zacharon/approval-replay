import pytest
from service_policy import App


@pytest.fixture
def env(tmp_path):
    clock = [1000]
    app = App(tmp_path / "state.db", now=lambda: clock[0])
    app.initialize()
    actors = {}
    for role in ("agent", "human", "worker"):
        actors[role] = app.issue(role, "tenant-a", "router", "ops", role, 5000)
    return app, actors, clock
