"""Pausing a list of jobs while its owner is away: the interval jobs stop, the
time away does not count, and fixed dates and one-offs carry on."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from pim_tools import store as store_module
from pim_tools.app import app, get_store
from pim_tools.repeat import WAITING, Job, Pause, in_order, one_off, settle
from pim_tools.store import CalDAVStore, MemoryStore

T0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
DAY = timedelta(days=1)
BACK = T0 + 14 * DAY


def job(uid, rank=5, days=7, due=T0, **more):
    return Job(uid=uid, title=uid, rank=rank, every=days * DAY, due=due, **more)


# ------------------------------------------------------------------ the rule


def test_time_away_does_not_count():
    sponge = job("sponge", due=T0 + 3 * DAY)
    pause = Pause(T0, BACK)
    assert settle([sponge], T0, pause) == {"sponge"}
    assert not sponge.is_due(T0 + 5 * DAY) and in_order([sponge], T0 + 5 * DAY) == []
    settle([sponge], BACK, pause)
    assert sponge.held is None and sponge.due == BACK + 3 * DAY


def test_a_job_that_was_late_is_exactly_as_late():
    bins = job("bins", due=T0 - 2 * DAY)
    pause = Pause(T0, BACK)
    settle([bins], T0, pause)
    assert not bins.is_due(T0 + DAY)
    settle([bins], BACK, pause)
    assert bins.due == BACK - 2 * DAY and bins.is_due(BACK)


def test_fixed_dates_and_one_offs_carry_on():
    birthday = job("mum", days=7, due=T0 + DAY, on="FREQ=YEARLY;BYMONTH=12;BYMONTHDAY=28")
    passport = one_off("passport", "Renew passport", T0 - DAY)
    sponge = job("sponge")
    assert settle([birthday, passport, sponge], T0, Pause(T0, BACK)) == {"sponge", "passport"}
    assert birthday.held is None and passport.held is None
    assert [j.uid for j in in_order([birthday, passport, sponge], T0 + 2 * DAY)] == [
        "mum",
        "passport",
    ]


def test_a_pause_with_no_end_lasts_until_it_is_ended():
    sponge = job("sponge", due=T0 + DAY)
    pause = Pause(T0)
    settle([sponge], T0, pause)
    assert sponge.hide == WAITING
    assert settle([sponge], T0 + 300 * DAY, pause) == set()
    pause.ended = T0 + 30 * DAY
    settle([sponge], T0 + 30 * DAY + timedelta(minutes=5), pause)
    assert sponge.due == T0 + 31 * DAY


def test_ending_early_beats_the_booked_end():
    sponge = job("sponge", due=T0 + DAY)
    pause = Pause(T0, BACK)
    settle([sponge], T0, pause)
    pause.ended = T0 + 4 * DAY
    settle([sponge], T0 + 4 * DAY, pause)
    assert sponge.due == T0 + 5 * DAY


def test_a_booked_pause_does_nothing_before_it_starts():
    sponge = job("sponge", due=T0 - DAY)
    pause = Pause(T0 + 2 * DAY, BACK)
    settle([sponge], T0, pause)
    assert sponge.held is None and sponge.is_due(T0)
    settle([sponge], T0 + 2 * DAY, pause)
    assert sponge.held == T0 + 2 * DAY and sponge.hide == BACK


def test_a_second_pass_during_a_pause_rewrites_nothing():
    jobs = [job("a", rank=1), job("b", rank=2, due=T0 + DAY)]
    pause = Pause(T0, BACK)
    assert settle(jobs, T0, pause) == {"a", "b"}
    assert settle(jobs, T0 + DAY, pause) == set()


def test_moving_the_end_moves_the_hide_date():
    sponge = job("sponge")
    settle([sponge], T0, Pause(T0, BACK))
    assert settle([sponge], T0 + DAY, Pause(T0, BACK + 7 * DAY)) == {"sponge"}
    assert sponge.hide == BACK + 7 * DAY and sponge.held == T0


def test_a_job_ticked_while_held_starts_a_whole_interval_at_the_end():
    # ticked on a phone that still showed it, a day into the pause
    sponge = job("sponge", due=T0 - DAY)
    pause = Pause(T0, BACK)
    settle([sponge], T0, pause)
    sponge.done_at = T0 + DAY
    settle([sponge], T0 + DAY, pause)
    assert sponge.held == T0 + DAY
    settle([sponge], BACK, pause)
    assert sponge.due == BACK + 7 * DAY


def test_a_job_done_just_before_the_first_held_pass_is_not_given_extra_time():
    # pause starts, the job is ticked an hour later, and only then does a pass run
    sponge = job("sponge", due=T0 - DAY)
    sponge.done_at = T0 + timedelta(hours=1)
    pause = Pause(T0, BACK)
    settle([sponge], T0 + timedelta(hours=2), pause)
    assert sponge.held == T0 + timedelta(hours=1)
    settle([sponge], BACK, pause)
    assert sponge.due == BACK + 7 * DAY


def test_a_chained_job_that_is_waiting_still_waits():
    wash = job("wash", due=T0 + DAY)
    hang = job("hang", days=1, due=WAITING, after="wash")
    pause = Pause(T0, BACK)
    settle([wash, hang], T0, pause)
    settle([wash, hang], BACK, pause)
    assert hang.due == WAITING and hang.held is None and wash.due == BACK + DAY


def test_a_held_job_whose_pause_has_gone_is_let_go_now():
    sponge = job("sponge", due=T0 + DAY, held=T0)
    assert settle([sponge], T0 + 3 * DAY) == {"sponge"}
    assert sponge.held is None and sponge.due == T0 + 4 * DAY


# ------------------------------------------------------------------ through the API


@pytest.fixture
def world():
    clock = {"now": T0}
    store = MemoryStore(tasks={"chores": [], "shopping": []}, clock=lambda: clock["now"])
    app.dependency_overrides[get_store] = lambda: store
    yield TestClient(app), store, clock
    app.dependency_overrides.clear()


def listing(client, name="chores"):
    body = client.get(f"/tasks/{name}").json()
    return [t["title"] for t in body["tasks"]], body["pause"]


def test_pause_until_a_day_then_back_by_itself(world):
    client, store, clock = world
    store.add_job("chores", "Bins", 7 * DAY, rank=2)
    store.add_job("chores", "Sponge", 7 * DAY, rank=3, due=T0 + 3 * DAY)
    store.add_task("chores", "Renew passport", None)
    assert listing(client) == (["Bins", "Renew passport"], None)

    r = client.post("/tasks/pause", json={"list": "chores", "until": "2027-01-03"})
    assert r.status_code == 200
    assert r.json()["paused"] is True and r.json()["until"].startswith("2027-01-03T00:00:00")
    titles, pause = listing(client)
    assert titles == ["Renew passport"] and pause["paused"] is True

    clock["now"] = datetime(2027, 1, 3, 9, 0, tzinfo=UTC)
    assert listing(client) == (["Bins", "Renew passport"], None)
    clock["now"] += 3 * DAY  # the sponge had three days left when the pause began
    assert listing(client)[0] == ["Bins", "Sponge", "Renew passport"]


def test_pause_with_no_day_lasts_until_resume(world):
    client, store, clock = world
    store.add_job("chores", "Bins", 7 * DAY, rank=2)
    r = client.post("/tasks/pause", json={"list": "chores"})
    assert r.json()["paused"] is True and r.json()["until"] is None
    clock["now"] = T0 + 60 * DAY
    assert listing(client)[0] == []
    assert client.post("/tasks/resume", json={"list": "chores"}).json()["paused"] is False
    assert listing(client) == (["Bins"], None)
    # resuming again is harmless
    assert client.post("/tasks/resume", json={"list": "chores"}).status_code == 200


def test_a_pause_booked_ahead_is_reported_and_can_be_cancelled(world):
    client, store, clock = world
    store.add_job("chores", "Bins", 7 * DAY, rank=2)
    r = client.post(
        "/tasks/pause", json={"list": "chores", "start": "2026-12-22", "until": "2027-01-03"}
    )
    assert r.json()["paused"] is False and r.json()["start"].startswith("2026-12-22T00:00:00")
    titles, pause = listing(client)
    assert titles == ["Bins"] and pause["paused"] is False
    client.post("/tasks/resume", json={"list": "chores"})
    clock["now"] = T0 + 5 * DAY
    assert listing(client) == (["Bins"], None)


def test_pausing_again_moves_the_return_day_and_keeps_the_start(world):
    client, store, clock = world
    store.add_job("chores", "Sponge", 7 * DAY, rank=3, due=T0 + 3 * DAY)
    client.post("/tasks/pause", json={"list": "chores", "until": "2027-01-03"})
    clock["now"] = T0 + 5 * DAY
    r = client.post("/tasks/pause", json={"list": "chores", "until": "2027-01-10"})
    assert r.json()["start"].startswith("2026-12-20T10:00:00")
    clock["now"] = datetime(2027, 1, 10, 0, 0, tzinfo=UTC) + 2 * DAY
    assert listing(client)[0] == []
    clock["now"] += 2 * DAY
    assert listing(client)[0] == ["Sponge"]


def test_what_is_refused(world):
    client, store, _ = world
    store.add_job("chores", "Bins", 7 * DAY, rank=2)
    store.add_task("shopping", "Milk", None)
    past = client.post("/tasks/pause", json={"list": "chores", "until": "2026-12-01"})
    assert past.status_code == 422 and "after" in past.json()["detail"]
    plain = client.post("/tasks/pause", json={"list": "shopping"})
    assert plain.status_code == 422 and "no repeating jobs" in plain.json()["detail"]
    assert client.post("/tasks/pause", json={"list": "nope"}).status_code == 404
    assert client.post("/tasks/resume", json={"list": "nope"}).status_code == 404


# ------------------------------------------------------------------ as stored


class FakeCalendar:
    """Enough of a CalDAV calendar to hold VTODOs."""

    def __init__(self):
        self.items = []

    def todos(self, include_completed=False):
        return list(self.items)

    def put(self, **props):
        from icalendar import Todo

        cal, vt = self, Todo()
        for k, v in props.items():
            vt.add(k.replace("_", "-"), v)

        class Fake:
            icalendar_component = vt

            def save(self):
                pass

            def delete(self):
                cal.items.remove(self)

        fake = Fake()
        self.items.append(fake)
        return fake

    def save_todo(self, **props):
        return self.put(**props)


@pytest.fixture
def caldav(monkeypatch):
    clock = {"now": T0}
    monkeypatch.setattr(store_module, "_now", lambda: clock["now"])
    cal = FakeCalendar()
    s = CalDAVStore.__new__(CalDAVStore)
    s._one_off_rank, s._one_off_notice, s._markers = 8.5, 7 * DAY, {}
    s._calendar = lambda name: cal
    return s, cal, clock


def stamp(t):
    return t.strftime("%Y%m%dT%H%M%SZ")


def test_a_pause_is_a_task_on_the_list_and_held_jobs_hide_until_it_ends(caldav):
    s, cal, clock = caldav
    sponge = cal.put(
        uid="sponge",
        summary="Sponge",
        x_chore_every="P7D",
        x_chore_rank="3",
        x_chore_due=stamp(T0 + 3 * DAY),
    )
    cal.put(uid="p", summary="Renew passport", dtstamp=T0 - DAY)

    s.pause_jobs("chores", None, BACK)
    mark = next(t for t in cal.items if "x-chore-pause" in t.icalendar_component)
    vt = mark.icalendar_component
    assert str(vt["summary"]) == "Jobs paused until 3 January (tick to resume now)"
    assert str(vt["x-chore-pause"]) == stamp(T0) and str(vt["x-chore-resume"]) == stamp(BACK)
    assert "dtstart" not in vt and str(vt["x-apple-sort-order"]) == "0"
    held = sponge.icalendar_component
    assert str(held["x-chore-held"]) == stamp(T0) and held["dtstart"].dt == BACK
    assert str(held["x-chore-due"]) == stamp(T0 + 3 * DAY)
    # the pause is not a one-off and not a task: only the passport is listed
    assert [t.title for t in s.list_tasks("chores")] == ["Renew passport"]
    assert s.pause_of("chores").until == BACK


def test_ticking_the_pause_on_a_phone_ends_it_and_the_task_goes(caldav):
    s, cal, clock = caldav
    sponge = cal.put(
        uid="sponge",
        summary="Sponge",
        x_chore_every="P7D",
        x_chore_rank="3",
        x_chore_due=stamp(T0 + 3 * DAY),
    )
    s.pause_jobs("chores", None, None)
    assert sponge.icalendar_component["dtstart"].dt == WAITING
    mark = next(t for t in cal.items if "x-chore-pause" in t.icalendar_component)
    home = T0 + 10 * DAY
    mark.icalendar_component["status"] = "COMPLETED"
    mark.icalendar_component.add("completed", home)

    clock["now"] = home + timedelta(minutes=5)
    assert s.sweep("chores") == 1
    vt = sponge.icalendar_component
    assert "x-chore-held" not in vt and str(vt["x-chore-due"]) == stamp(home + 3 * DAY)
    assert vt["dtstart"].dt == home + 3 * DAY
    assert mark in cal.items  # kept one pass, in case a write lost to a phone edit
    s.sweep("chores")
    assert mark not in cal.items and s.pause_of("chores") is None


def test_resume_ends_a_pause_and_cancels_a_booked_one(caldav):
    s, cal, clock = caldav
    sponge = cal.put(
        uid="sponge", summary="Sponge", x_chore_every="P7D", x_chore_due=stamp(T0 - DAY)
    )
    s.pause_jobs("chores", T0 + 2 * DAY, BACK)
    assert "x-chore-held" not in sponge.icalendar_component
    mark = next(t for t in cal.items if "x-chore-pause" in t.icalendar_component)
    assert mark.icalendar_component["dtstart"].dt == T0 + 2 * DAY  # hidden until it starts
    assert s.resume_jobs("chores").ended == T0 and mark not in cal.items

    s.pause_jobs("chores", None, BACK)
    clock["now"] = T0 + 4 * DAY
    assert s.resume_jobs("chores") is not None
    assert str(sponge.icalendar_component["x-chore-due"]) == stamp(T0 + 3 * DAY)
    assert s.resume_jobs("chores") is None
