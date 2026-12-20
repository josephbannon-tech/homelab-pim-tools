"""The background sweep outlives its failures and reports a heartbeat."""

import time

import pytest
from fastapi.testclient import TestClient

import pim_tools.app as app_module
from pim_tools.store import MemoryStore
from pim_tools.sweeper import SweepState, sweep_once, sweep_pass


class Refuses:
    """A store whose sweep fails on one list."""

    def __init__(self, bad: str) -> None:
        self.bad = bad
        self.swept: list[str] = []

    def sweep(self, name: str) -> int:
        if name == self.bad:
            raise ConnectionError("refused")
        self.swept.append(name)
        return 1


def test_one_bad_list_does_not_starve_the_rest():
    store = Refuses("chores")
    assert sweep_once(store, ("chores", "garden")) == (1, 1)
    assert store.swept == ["garden"]


def test_pass_survives_a_store_that_cannot_be_built():
    """The start-up race: building the store opens the connection."""
    state = SweepState()

    def down():
        raise ConnectionError("CalDAV server not answering yet")

    assert sweep_pass(state, down, ("chores",)) is False
    assert (state.failures, state.passes, state.last_success) == (1, 0, 0.0)

    store = MemoryStore(tasks={"chores": []})
    before = time.time()
    assert sweep_pass(state, lambda: store, ("chores",)) is True
    assert (state.failures, state.passes) == (1, 1)
    assert state.last_success >= before


def test_a_failed_list_is_not_a_heartbeat():
    state = SweepState()
    assert sweep_pass(state, lambda: Refuses("chores"), ("chores",)) is False
    assert state.failures == 1 and state.last_success == 0.0


@pytest.fixture
def fast_sweep(monkeypatch):
    state = SweepState()
    monkeypatch.setattr(app_module, "SWEEP", state)
    monkeypatch.setattr(app_module, "SWEEP_LISTS", ("chores",))
    monkeypatch.setattr(app_module, "SWEEP_SECONDS", 0.01)
    monkeypatch.setattr(app_module, "SWEEP_RETRY_SECONDS", 0.01)
    return state


def test_loop_keeps_going_when_the_store_is_down_at_startup(fast_sweep, monkeypatch):
    """The defect this file exists for: the store raised on the first pass and
    the task died for the life of the process."""
    store = MemoryStore(tasks={"chores": []})
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise ConnectionError("CalDAV server not answering yet")
        return store

    monkeypatch.setattr(app_module, "get_store", flaky)
    with TestClient(app_module.app) as client:
        deadline = time.time() + 5
        while fast_sweep.passes < 2 and time.time() < deadline:
            time.sleep(0.01)
        body = client.get("/metrics").text
    assert fast_sweep.failures == 2 and fast_sweep.passes >= 2
    assert "pim_tools_sweep_enabled 1\n" in body
    assert "pim_tools_sweep_failures_total 2\n" in body


def test_metrics_before_any_pass(monkeypatch):
    monkeypatch.setattr(app_module, "SWEEP", SweepState())
    r = TestClient(app_module.app).get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "pim_tools_sweep_enabled 0\n" in r.text
    assert "pim_tools_sweep_last_success_timestamp_seconds 0\n" in r.text


def test_metrics_need_no_token(monkeypatch):
    monkeypatch.setenv("PIM_TOOLS_TOKEN", "s3cret")
    client = TestClient(app_module.app)
    assert client.get("/metrics").status_code == 200
    assert client.get("/tasks/chores").status_code == 401
