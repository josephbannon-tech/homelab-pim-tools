"""One-off tasks on a list of repeating jobs: they share one slot in the order,
a deadline makes one climb, and ticking one closes it for good."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from pim_tools.app import app, get_store
from pim_tools.repeat import ONE_OFF_RANK, Job, effective_rank, in_order, one_off, settle
from pim_tools.store import CalDAVStore, MemoryStore

LONDON = ZoneInfo("Europe/London")
T0 = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def job(uid, rank, days=7, due=T0):
    return Job(uid=uid, title=uid, rank=rank, every=days * DAY, due=due)


def test_one_with_no_deadline_holds_the_slot_however_old_it_is():
    task = one_off("ssd", "Replace SSD", T0 - 90 * DAY)
    assert effective_rank(task, T0) == ONE_OFF_RANK
    jobs = [job("toilet", 9), task, job("laundry-away", 8)]
    assert [j.uid for j in in_order(jobs, T0)] == ["laundry-away", "ssd", "toilet"]


def test_one_offs_share_the_slot_oldest_first():
    new = one_off("new", "new", T0)
    old = one_off("old", "old", T0 - 3 * DAY)
    assert [j.uid for j in in_order([new, old], T0)] == ["old", "new"]


def test_a_deadline_far_off_changes_nothing():
    task = one_off("exam", "System test", T0, by=date(2026, 12, 16))
    assert effective_rank(task, T0) == ONE_OFF_RANK


def test_it_climbs_over_the_week_before_and_tops_the_list_on_the_day():
    task = one_off("shop", "Christmas shopping", T0, by=date(2026, 12, 12))
    midnight = datetime(2026, 12, 12, tzinfo=LONDON)
    assert effective_rank(task, midnight - 3.5 * DAY) == ONE_OFF_RANK / 2
    assert effective_rank(task, midnight) == 0
    dishes = job("dishes", 1, days=1, due=midnight - 7 * DAY)
    assert [j.uid for j in in_order([dishes, task], midnight - 6.5 * DAY)] == ["dishes", "shop"]
    dishes.due = midnight - timedelta(hours=1)  # done yesterday, just due again
    assert [j.uid for j in in_order([dishes, task], midnight)] == ["shop", "dishes"]


def test_a_missed_deadline_stays_at_the_top():
    task = one_off("gp", "Call the GP", T0 - 5 * DAY, by=date(2026, 12, 2))
    assert effective_rank(task, T0) == 0 and task.is_due(T0)


def test_ticking_one_closes_it_and_schedules_nothing():
    task = one_off("shop", "Christmas shopping", T0)
    jobs = [job("dishes", 1), task]
    settle(jobs, T0)
    task.done_at = T0 + DAY
    assert settle(jobs, T0 + DAY) == set()
    assert task.done_at == T0 + DAY and not task.is_due(T0 + 400 * DAY)
    assert [j.uid for j in in_order(jobs, T0 + DAY)] == ["dishes"]


def test_it_gets_a_position_between_its_neighbours():
    jobs = [job("laundry-away", 8), job("toilet", 9), one_off("shop", "shop", T0)]
    assert settle(jobs, T0) == {"laundry-away", "toilet", "shop"}
    assert [j.position for j in jobs] == [1, 3, 2]
    assert settle(jobs, T0 + timedelta(hours=1)) == set()


# ------------------------------------------------------------------ as stored


def todo(**props):
    from icalendar import Todo

    vt = Todo()
    for k, v in props.items():
        vt.add(k.replace("_", "-"), v)

    class Fake:
        icalendar_component = vt
        saved = 0

        def save(self):
            Fake.saved += 1

    return Fake()


def store():
    return CalDAVStore.__new__(CalDAVStore)


def bare(rank=ONE_OFF_RANK, notice=7 * DAY):
    s = store()
    s._one_off_rank, s._one_off_notice = rank, notice
    return s


def test_it_is_read_from_a_plain_vtodo():
    t = todo(
        uid="x1",
        summary="Get Christmas shopping done",
        dtstamp=datetime(2026, 12, 2, 13, 59, 49, tzinfo=UTC),
        due=date(2026, 12, 5),
    )
    got = bare()._one_off_from(t, T0)
    assert got.once and got.rank == ONE_OFF_RANK and got.every == 7 * DAY
    assert got.due == datetime(2026, 12, 2, 13, 59, 49, tzinfo=UTC)
    assert got.by == datetime(2026, 12, 5, tzinfo=LONDON)
    assert got.done_at is None and got.position is None


def test_a_ticked_one_is_read_as_done_and_its_own_rank_wins():
    done = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    t = todo(uid="x2", summary="s", status="COMPLETED", completed=done, x_chore_rank="3")
    got = bare()._one_off_from(t, T0)
    assert got.done_at == done and got.rank == 3 and got.by is None


def test_only_its_position_is_written_back():
    t = todo(uid="x3", summary="s", status="NEEDS-ACTION", due=date(2026, 12, 5))
    got = bare()._one_off_from(t, T0)
    got.position = 4
    CalDAVStore._write_position(t, got)
    vt = t.icalendar_component
    assert str(vt["x-apple-sort-order"]) == "4" and type(t).saved == 1
    assert vt["due"].dt == date(2026, 12, 5) and str(vt["status"]) == "NEEDS-ACTION"
    assert "dtstart" not in vt and "x-chore-due" not in vt


# ------------------------------------------------------------------ through the API


@pytest.fixture
def world():
    clock = {"now": T0}
    store = MemoryStore(tasks={"chores": [], "shopping": []}, clock=lambda: clock["now"])
    app.dependency_overrides[get_store] = lambda: store
    yield TestClient(app), store, clock
    app.dependency_overrides.clear()


def titles(client, name="chores", **params):
    return [t["title"] for t in client.get(f"/tasks/{name}", params=params).json()["tasks"]]


def test_a_task_added_to_chores_takes_the_slot_and_closes_when_done(world):
    client, store, clock = world
    dishes = store.add_job("chores", "Dishes", DAY, rank=1)
    store.add_job("chores", "Clean toilet", 7 * DAY, rank=9)
    body = {"list": "chores", "title": "Get Christmas shopping done", "due": "2026-12-12"}
    added = client.post("/tasks", json=body).json()
    assert added["created"] is True
    assert client.post("/tasks", json=body).json()["created"] is False

    listed = client.get("/tasks/chores").json()
    assert [t["title"] for t in listed["tasks"]] == [
        "Dishes",
        "Get Christmas shopping done",
        "Clean toilet",
    ]
    shop = listed["tasks"][1]
    assert shop["due"] == "2026-12-12" and shop["repeats"] is None and listed["open"] == 3

    clock["now"] = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)
    dishes.due = clock["now"] - timedelta(hours=1)  # a job just due keeps its rank
    assert titles(client)[0] == "Get Christmas shopping done"

    done = client.post("/tasks/complete", json={"list": "chores", "uid": shop["uid"]}).json()
    assert done["completed"] is True
    clock["now"] += 30 * DAY
    assert "Get Christmas shopping done" not in titles(client)
    assert "Get Christmas shopping done" in titles(client, include_completed=True)


def test_a_list_with_no_jobs_stays_a_plain_list(world):
    client, store, _ = world
    client.post("/tasks", json={"list": "shopping", "title": "Milk"})
    client.post("/tasks", json={"list": "shopping", "title": "Eggs"})
    assert titles(client, "shopping") == ["Milk", "Eggs"]
    assert store.sweep("shopping") == 0 and store.one_offs == {}
