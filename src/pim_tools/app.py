"""HTTP surface. Flat paths and explicit operationIds: Open WebUI turns each
operation into a tool named after its operationId, and the description is what
the model reads, so they are written for the model, not for a human."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse
from fastapi_mcp import FastApiMCP

from . import __version__, sweeper
from .auth import BearerAuth
from .models import (
    AddEventRequest,
    AddEventResult,
    AddTaskRequest,
    AddTaskResult,
    AppendNoteRequest,
    AppendNoteResult,
    CalendarList,
    CancelEventResult,
    ChangeEventRequest,
    ChangeEventResult,
    CompleteTaskRequest,
    CookingGuide,
    Event,
    EventList,
    EventRef,
    JobPause,
    MealPlanRequest,
    MoveEventRequest,
    MoveEventResult,
    Note,
    NoteList,
    PauseJobsRequest,
    Recipe,
    RecipeChangeRequest,
    RecipeEditResult,
    RecipeList,
    RecipeNoteRequest,
    RecipeTagRequest,
    ResumeJobsRequest,
    ShoppingRequest,
    ShoppingResult,
    Task,
    TaskList,
)
from .notes import BadName, NoNotes, NoSuchNote, NoteFile, Notes
from .recipes import Doc, Exists, NoRecipes, NoSuchRecipe, Recipes, Refused
from .repeat import Pause
from .store import NotFound, Store, Unsupported
from .sweeper import SweepState
from .telemetry import configure as configure_telemetry

log = logging.getLogger("pim_tools")

# Lists holding repeating jobs, swept in the background. A job ticked on a
# phone goes straight to the CalDAV server and never passes through this
# service, so something has to notice it and schedule its next turn.
SWEEP_LISTS = tuple(
    s.strip() for s in os.environ.get("PIM_SWEEP_LISTS", "").split(",") if s.strip()
)
SWEEP_SECONDS = float(os.environ.get("PIM_SWEEP_SECONDS", "300"))
# After a failed pass (the CalDAV server not answering yet), try again sooner.
SWEEP_RETRY_SECONDS = float(os.environ.get("PIM_SWEEP_RETRY_SECONDS", "30"))

# Which groups of tools this instance serves. One image runs as two services:
# the cluster one serves the calendar, task lists and notes; one beside the
# recipe files serves recipes. Each route carries its group as its tag.
DEFAULT_TOOLSETS = "calendar,tasks,notes"
TOOLSETS = frozenset(
    s.strip() for s in os.environ.get("PIM_TOOLSETS", DEFAULT_TOOLSETS).split(",") if s.strip()
)
RECIPES_SHOPPING_LIST = os.environ.get("RECIPES_SHOPPING_LIST", "shopping")


SWEEP = SweepState()


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    # Globals are read here, when the app starts, so a test can set them.
    task = (
        asyncio.create_task(
            sweeper.run(SWEEP, get_store, SWEEP_LISTS, SWEEP_SECONDS, SWEEP_RETRY_SECONDS)
        )
        if SWEEP_LISTS
        else None
    )
    try:
        yield
    finally:
        if task:
            task.cancel()


app = FastAPI(
    title="pim-tools",
    version=__version__,
    lifespan=lifespan,
    description=(
        "Ground-truth tools over a personal calendar and task lists. "
        "Every write returns the stored object; only report what it says."
    ),
)


@lru_cache(maxsize=1)
def _default_store() -> Store:
    from .store import CalDAVStore

    url = os.environ["RADICALE_URL"]
    return CalDAVStore(
        url=url,
        username=os.environ["RADICALE_USER"],
        password=os.environ["RADICALE_PASSWORD"],
        calendar=os.environ.get("RADICALE_CALENDAR", "personal"),
        extra_calendars=tuple(
            c.strip()
            for c in os.environ.get("RADICALE_EXTRA_CALENDARS", "").split(",")
            if c.strip()
        ),
        background=tuple(
            c.strip()
            for c in os.environ.get("RADICALE_ROUTINE_CALENDARS", "routine").split(",")
            if c.strip()
        ),
        one_off_rank=float(os.environ.get("PIM_ONE_OFF_RANK", "8.5")),
        one_off_notice=timedelta(days=float(os.environ.get("PIM_ONE_OFF_NOTICE_DAYS", "7"))),
    )


def get_store() -> Store:
    return _default_store()


@lru_cache(maxsize=1)
def _default_notes() -> Notes | None:
    root = os.environ.get("NOTES_DIR", "").strip()
    if not root:
        return None
    exclude = tuple(s.strip() for s in os.environ.get("NOTES_EXCLUDE", "").split(",") if s.strip())
    return Notes(root, exclude)


def get_notes() -> Notes:
    notes = _default_notes()
    if notes is None:
        raise NoNotes()
    return notes


def _no_such_list(name: NotFound, store: Store) -> HTTPException:
    """A 404 the model can recover from: it names the lists that do exist, so
    the next call can pick one or the reply can offer them."""
    lists = ", ".join(store.task_lists()) or "none"
    return HTTPException(
        404,
        f"no task list named {name}. The lists are: {lists}. "
        "Do not add to a different list without asking.",
    )


@app.get("/health", include_in_schema=False)
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.get("/metrics", include_in_schema=False)
def metrics() -> PlainTextResponse:
    """The sweep heartbeat for Prometheus. Open like /health: it holds four
    numbers and no data from the store."""
    return PlainTextResponse(SWEEP.metrics(), media_type="text/plain; version=0.0.4")


@app.get(
    "/tasks/{list_name}",
    tags=["tasks"],
    operation_id="list_tasks",
    summary="List the open tasks on a task list",
    description=(
        "Returns the open items on a task list, by name (for example 'shopping'). "
        "An unknown name returns the names that exist. "
        "A list of repeating jobs (for example 'chores') returns only the jobs due now, "
        "in the order to do them: the first one is the next job. A one-off task on that "
        "list (one with no 'repeats') has its place in the same order and closes for good "
        "when completed. With include_completed, jobs that are done for now follow as "
        "completed. 'pause' is set when the repeating jobs are paused or a pause is booked."
    ),
    response_model=TaskList,
)
def list_tasks(
    list_name: str,
    include_completed: bool = Query(False, description="Also return completed tasks."),
    store: Store = Depends(get_store),
) -> TaskList:
    try:
        tasks = store.list_tasks(list_name, include_completed=include_completed)
    except NotFound as e:
        raise _no_such_list(e, store) from e
    return TaskList(
        list=list_name,
        open=sum(not t.completed for t in tasks),
        tasks=tasks,
        pause=_pause(list_name, store.pause_of(list_name), store.now()),
    )


# The pause tools take days; a day starts at midnight where the user lives.
HOME_ZONE = ZoneInfo(os.environ.get("PIM_HOME_ZONE", "Europe/London"))


def _midnight(day: date | None) -> datetime | None:
    return datetime.combine(day, time.min, tzinfo=HOME_ZONE) if day else None


def _pause(list_name: str, pause: Pause | None, now: datetime) -> JobPause | None:
    if pause is None:
        return None
    return JobPause(
        list=list_name,
        paused=pause.active(now),
        start=pause.start.astimezone(HOME_ZONE),
        until=pause.until.astimezone(HOME_ZONE) if pause.until else None,
    )


@app.post(
    "/tasks/pause",
    tags=["tasks"],
    operation_id="pause_jobs",
    summary="Pause a list's repeating jobs while the user is away",
    description=(
        "Puts the repeating jobs on a list (for example 'chores') on hold, for when the "
        "user is away and the jobs are not building up. While paused none of them is due, "
        "and when the pause ends each job carries on from where it stopped: the time away "
        "does not count. Jobs fixed to a date (birthdays) and one-off tasks are not paused. "
        "Give 'start' for a pause that begins on a later day and 'until' for the day the "
        "user is back; with no 'until' it lasts until resume_jobs. Call it again to change "
        "the return day: a pause already in force keeps its start."
    ),
    response_model=JobPause,
)
def pause_jobs(req: PauseJobsRequest, store: Store = Depends(get_store)) -> JobPause:
    try:
        pause = store.pause_jobs(req.list, _midnight(req.start), _midnight(req.until))
    except NotFound as e:
        raise _no_such_list(e, store) from e
    except Unsupported as e:
        raise HTTPException(422, str(e)) from e
    return _pause(req.list, pause, store.now())


@app.post(
    "/tasks/resume",
    tags=["tasks"],
    operation_id="resume_jobs",
    summary="End a pause on a list's repeating jobs",
    description=(
        "Ends the pause on a list of repeating jobs now, or cancels one that has not "
        "started. Each job carries on from where it stopped. Does nothing when the list "
        "is not paused."
    ),
    response_model=JobPause,
)
def resume_jobs(req: ResumeJobsRequest, store: Store = Depends(get_store)) -> JobPause:
    try:
        store.resume_jobs(req.list)
    except NotFound as e:
        raise _no_such_list(e, store) from e
    return JobPause(list=req.list, paused=False)


@app.post(
    "/tasks",
    tags=["tasks"],
    operation_id="add_task",
    summary="Add a task to a task list",
    description=(
        "Adds an item to a task list, by name (for example 'shopping' for groceries). "
        "Idempotent: if the same open item already exists, returns it with created=false."
    ),
    response_model=AddTaskResult,
)
def add_task(req: AddTaskRequest, store: Store = Depends(get_store)) -> AddTaskResult:
    try:
        task, created = store.add_task(req.list, req.title, req.due)
    except NotFound as e:
        raise _no_such_list(e, store) from e
    return AddTaskResult(task=task, created=created)


@app.post(
    "/tasks/complete",
    tags=["tasks"],
    operation_id="complete_task",
    summary="Mark a task as done",
    description=(
        "Completes a task by uid (get the uid from list_tasks first). "
        "A repeating job is not closed: it comes back when it is next due."
    ),
    response_model=Task,
)
def complete_task(req: CompleteTaskRequest, store: Store = Depends(get_store)) -> Task:
    try:
        return store.complete_task(req.list, req.uid)
    except NotFound as e:
        raise HTTPException(404, f"no open task {e} on list {req.list}") from e


@app.get(
    "/events",
    tags=["calendar"],
    operation_id="list_events",
    summary="List calendar events in a time range",
    description=(
        "Returns appointments between two ISO 8601 timestamps, from every appointment "
        "calendar. Defaults to the next 7 days. Recurring daily routine blocks (work, meals, "
        "exercise) are on a separate calendar: pass calendar='routine' to read those, "
        "or calendar='all' for everything, which is what to use when checking if a time is "
        "free. A calendar name reads just that calendar. Each event carries the uid, start "
        "and calendar that change_event, cancel_event and move_event need."
    ),
    response_model=EventList,
    response_model_by_alias=True,
)
def list_events(
    start: datetime | None = Query(None, alias="from"),
    end: datetime | None = Query(None, alias="to"),
    calendar: str | None = Query(
        None,
        description="Omit for every appointment calendar; 'routine', 'all' or one "
        "calendar's name otherwise.",
    ),
    store: Store = Depends(get_store),
) -> EventList:
    start = start or datetime.now(UTC)
    end = end or start + timedelta(days=7)
    if end <= start:
        raise HTTPException(422, "'to' must be after 'from'")
    try:
        events = store.list_events(start, end, calendar)
    except NotFound as e:
        raise _no_such_calendar(e, store) from e
    return EventList(calendar=calendar or "appointments", **{"from": start}, to=end, events=events)


@app.post(
    "/events",
    tags=["calendar"],
    operation_id="add_event",
    summary="Add a calendar event",
    description=(
        "Creates an event. Give start as ISO 8601 with a timezone; end defaults to one hour "
        "later. Calendars other than the default are named for kinds of event, each with "
        "its own colour (list_calendars): when the event plainly is one of those kinds (a "
        "birthday is social, a dentist is health), put it on that calendar; otherwise omit "
        "calendar for the default. When the user says where it is, give location (the phone "
        "links it to the maps app). Idempotent on (title, start)."
    ),
    response_model=AddEventResult,
)
def add_event(req: AddEventRequest, store: Store = Depends(get_store)) -> AddEventResult:
    if req.end and req.end <= req.start:
        raise HTTPException(422, "end must be after start")
    try:
        event, created = store.add_event(
            req.title, req.start, req.end, req.notes, req.calendar, req.location
        )
    except NotFound as e:
        raise _no_such_calendar(e, store) from e
    except Unsupported as e:
        raise HTTPException(422, str(e)) from e
    return AddEventResult(event=event, created=created)


def _no_such_calendar(e: NotFound, store: Store) -> HTTPException:
    names = ", ".join(f"'{c.name}'" for c in store.calendars_info())
    return HTTPException(404, f"no calendar named {e}; calendars: {names}, or 'all'")


@app.get(
    "/calendars",
    tags=["calendar"],
    operation_id="list_calendars",
    summary="List the calendars and their colours",
    description=(
        "Returns each calendar with the colour the phone shows it in. An event's colour is "
        "its calendar's: to colour an event, put it on (add_event) or move it to "
        "(move_event) the calendar of that colour."
    ),
    response_model=CalendarList,
)
def list_calendars(store: Store = Depends(get_store)) -> CalendarList:
    return CalendarList(calendars=store.calendars_info())


_SERIES = (
    "A whole repeating series cannot be changed or cancelled here, only single days: "
    "if the user wants every occurrence changed, say so and point them to their calendar app."
)


def _scope(event: Event) -> str:
    if event.recurring:
        return f"only {event.start:%A %d %B}; the rest of the repeating series is unchanged"
    return "this single event"


def _no_such_event(ref: EventRef, e: NotFound) -> HTTPException:
    return HTTPException(
        404,
        f"no event {ref.uid} starting {ref.start.isoformat()} on calendar {ref.calendar} ({e}). "
        "Call list_events with calendar='all' for that day and use the uid, start and "
        "calendar it returns.",
    )


@app.post(
    "/events/change",
    tags=["calendar"],
    operation_id="change_event",
    summary="Change the time, title, notes or location of one event",
    description=(
        "Changes one event. Identify it by the uid, start and calendar that list_events "
        "returned. For a repeating event (recurring=true) this changes that one day only. "
        "Give new_start to move it (the length is kept), new_end to change its length, "
        "new_title or notes to reword it, location to change where it is. " + _SERIES
    ),
    response_model=ChangeEventResult,
)
def change_event(req: ChangeEventRequest, store: Store = Depends(get_store)) -> ChangeEventResult:
    if (
        req.new_start is None
        and req.new_end is None
        and req.new_title is None
        and req.notes is None
        and req.location is None
    ):
        raise HTTPException(
            422, "nothing to change: give new_start, new_end, new_title, notes or location"
        )
    try:
        event, changed = store.change_event(
            req.calendar,
            req.uid,
            req.start,
            req.new_start,
            req.new_end,
            req.new_title,
            req.notes,
            req.location,
        )
    except NotFound as e:
        raise _no_such_event(req, e) from e
    except Unsupported as e:
        raise HTTPException(422, str(e)) from e
    return ChangeEventResult(event=event, changed=changed, scope=_scope(event))


@app.post(
    "/events/cancel",
    tags=["calendar"],
    operation_id="cancel_event",
    summary="Cancel one event",
    description=(
        "Removes one event. Identify it by the uid, start and calendar that list_events "
        "returned. For a repeating event (recurring=true) this skips that one day only. "
        "Only cancel what the user named. " + _SERIES
    ),
    response_model=CancelEventResult,
)
def cancel_event(req: EventRef, store: Store = Depends(get_store)) -> CancelEventResult:
    try:
        gone = store.cancel_event(req.calendar, req.uid, req.start)
    except NotFound as e:
        raise _no_such_event(req, e) from e
    except Unsupported as e:
        raise HTTPException(422, str(e)) from e
    return CancelEventResult(cancelled=gone, scope=_scope(gone))


@app.post(
    "/events/move",
    tags=["calendar"],
    operation_id="move_event",
    summary="Move an event to another calendar (changes its colour)",
    description=(
        "Moves an event to another calendar, which changes the colour it shows in. Identify "
        "it by the uid, start and calendar that list_events returned. A single event moves "
        "whole. For a repeating event, whole_series=true moves every day and false (the "
        "default) only that day. A whole routine series cannot move; one day of it can."
    ),
    response_model=MoveEventResult,
)
def move_event(req: MoveEventRequest, store: Store = Depends(get_store)) -> MoveEventResult:
    try:
        event, scope = store.move_event(
            req.calendar, req.uid, req.start, req.to_calendar, req.whole_series
        )
    except NotFound as e:
        if str(e) == req.to_calendar:
            raise _no_such_calendar(e, store) from e
        raise _no_such_event(req, e) from e
    except Unsupported as e:
        raise HTTPException(422, str(e)) from e
    return MoveEventResult(event=event, from_calendar=req.calendar, scope=scope)


def _note(n: NoteFile) -> Note:
    return Note(name=n.name, modified=n.modified, size=n.size, text=n.text, truncated=n.truncated)


def _no_such_note(e: NoSuchNote) -> HTTPException:
    shown = ", ".join(f"'{k}'" for k in e.known[:40]) or "none"
    return HTTPException(
        404,
        f"no note named '{e.name}'. The notes are: {shown}. "
        "Do not add to a different note, or create one, without asking.",
    )


@app.exception_handler(NoNotes)
async def _notes_off(_, __):
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": "notes are not set up on this server"}, status_code=503)


@app.get(
    "/notes",
    tags=["notes"],
    operation_id="list_notes",
    summary="List the user's notes, or find the ones that mention something",
    description=(
        "Returns the names of the user's notes (markdown files, such as a packing list or "
        "reference notes). Give query to return only notes whose name or text contains it. "
        "Notes are free text; things to tick off live on task lists instead."
    ),
    response_model=NoteList,
)
def list_notes(
    query: str | None = Query(None, description="Words to look for in names and text."),
    notes: Notes = Depends(get_notes),
) -> NoteList:
    return NoteList(notes=[_note(n) for n in notes.list(query)])


@app.get(
    "/notes/read",
    tags=["notes"],
    operation_id="read_note",
    summary="Read one note",
    description="Returns a note's text, by name. An unknown name returns the names that exist.",
    response_model=Note,
)
def read_note(
    name: str = Query(description="The note's name, from list_notes."),
    notes: Notes = Depends(get_notes),
) -> Note:
    try:
        return _note(notes.read(name))
    except NoSuchNote as e:
        raise _no_such_note(e) from e


@app.post(
    "/notes/append",
    tags=["notes"],
    operation_id="append_note",
    summary="Add text to the end of a note",
    description=(
        "Appends text to an existing note. It cannot change or remove what is already "
        "there; tell the user to edit the note themselves for that. Use the note's own "
        "style: a checklist note takes a line like '- [ ] Item'."
    ),
    response_model=AppendNoteResult,
)
def append_note(req: AppendNoteRequest, notes: Notes = Depends(get_notes)) -> AppendNoteResult:
    try:
        note, created = notes.append(req.name, req.text, req.create)
    except NoSuchNote as e:
        raise _no_such_note(e) from e
    except BadName as e:
        raise HTTPException(422, f"'{e}' cannot be used as a note name") from e
    return AppendNoteResult(note=_note(note), created=created)


@lru_cache(maxsize=1)
def _default_recipes() -> Recipes | None:
    root = os.environ.get("RECIPES_DIR", "").strip()
    if not root:
        return None
    guides = tuple(
        g.strip() for g in os.environ.get("RECIPES_GUIDES", "profile.md").split(",") if g.strip()
    )
    return Recipes(
        root,
        plans=os.environ.get("RECIPES_PLANS_DIR", "tmp"),
        lists=os.environ.get("RECIPES_LISTS_DIR", "shopping-lists"),
        guides=guides,
    )


def get_recipes() -> Recipes:
    recipes = _default_recipes()
    if recipes is None:
        raise NoRecipes()
    return recipes


def _recipe(d: Doc) -> Recipe:
    t = d.tags
    return Recipe(
        name=d.name,
        kind=d.kind,
        file=d.path.stem,
        protein=t.get("protein"),
        cuisine=t.get("cuisine"),
        effort=t.get("effort"),
        kcal_per_serving=t.get("kcal_per_serving"),
        serves=t.get("serves"),
        retired=d.retired,
        modified=d.modified,
        text=d.text,
        truncated=d.truncated,
    )


def _no_such_recipe(e: NoSuchRecipe) -> HTTPException:
    close = ", ".join(f"'{k}'" for k in e.close) or "none close"
    return HTTPException(
        404,
        f"nothing named '{e.name}'. Closest: {close}. Call list_recipes to search. "
        "Do not change a different recipe without asking which one was meant.",
    )


@app.exception_handler(NoRecipes)
async def _recipes_off(_, __):
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": "recipes are not set up on this server"}, status_code=503)


@app.get(
    "/recipes",
    tags=["recipes"],
    operation_id="list_recipes",
    summary="List or search the user's recipes, meal plans and weekly shopping lists",
    description=(
        "Returns names and tags (protein, cuisine, effort, kcal) of the user's recipes, plus "
        "their one-off meal plans and weekly shopping lists (named by the Monday's date). "
        "Give query to keep only those whose name, tags or text contain every word."
    ),
    response_model=RecipeList,
)
def list_recipes(
    query: str | None = Query(
        None, description="Words to look for, e.g. 'cod' or 'quick chicken'."
    ),
    recipes: Recipes = Depends(get_recipes),
) -> RecipeList:
    return RecipeList(recipes=[_recipe(d) for d in recipes.list(query)])


@app.get(
    "/recipes/read",
    tags=["recipes"],
    operation_id="read_recipe",
    summary="Read one recipe, meal plan or weekly shopping list",
    description=(
        "Returns the full text by name: ingredients, method and notes for a recipe. "
        "An unknown name returns the closest names."
    ),
    response_model=Recipe,
)
def read_recipe(
    name: str = Query(description="The name from list_recipes."),
    recipes: Recipes = Depends(get_recipes),
) -> Recipe:
    try:
        return _recipe(recipes.read(name))
    except NoSuchRecipe as e:
        raise _no_such_recipe(e) from e


@app.get(
    "/recipes/guide",
    tags=["recipes"],
    operation_id="read_cooking_guide",
    summary="Read the household's eating profile",
    description=(
        "Returns what the household likes, dislikes and won't eat, and how they cook. "
        "Read it before planning a meal."
    ),
    response_model=CookingGuide,
)
def read_cooking_guide(recipes: Recipes = Depends(get_recipes)) -> CookingGuide:
    return CookingGuide(text=recipes.guide())


def _refused(e: Refused) -> HTTPException:
    return HTTPException(422, str(e))


@app.post(
    "/recipes/note",
    tags=["recipes"],
    operation_id="add_recipe_note",
    summary="Add a note to a recipe, e.g. feedback after cooking it",
    description=(
        "Adds a line to the end of the recipe's Notes section. Use it for what to do "
        "differently next time. To change a quantity, time or step in the recipe itself, "
        "use change_recipe_text instead."
    ),
    response_model=RecipeEditResult,
)
def add_recipe_note(
    req: RecipeNoteRequest, recipes: Recipes = Depends(get_recipes)
) -> RecipeEditResult:
    try:
        return RecipeEditResult(recipe=_recipe(recipes.add_note(req.name, req.text)))
    except NoSuchRecipe as e:
        raise _no_such_recipe(e) from e
    except Refused as e:
        raise _refused(e) from e


@app.post(
    "/recipes/change",
    tags=["recipes"],
    operation_id="change_recipe_text",
    summary="Change one passage of a recipe: a quantity, a time or a step",
    description=(
        "Replaces one exact passage of the recipe. Call read_recipe first and copy old_text "
        "word for word, long enough to occur once. Keep the recipe's style. Recipes cannot be "
        "deleted, renamed or rewritten whole here; tell the user to do that at their desk."
    ),
    response_model=RecipeEditResult,
)
def change_recipe_text(
    req: RecipeChangeRequest, recipes: Recipes = Depends(get_recipes)
) -> RecipeEditResult:
    try:
        return RecipeEditResult(
            recipe=_recipe(recipes.change_text(req.name, req.old_text, req.new_text))
        )
    except NoSuchRecipe as e:
        raise _no_such_recipe(e) from e
    except Refused as e:
        raise _refused(e) from e


@app.post(
    "/recipes/tag",
    tags=["recipes"],
    operation_id="set_recipe_tag",
    summary="Set one tag on a recipe: effort, calories, servings, or whether it scales or freezes",
    description=(
        "Sets effort (quick under 30 min, standard 45 to 60, weekend longer), "
        "kcal_per_serving, serves, scales_well or freezes_well. The recipe index follows."
    ),
    response_model=RecipeEditResult,
)
def set_recipe_tag(
    req: RecipeTagRequest, recipes: Recipes = Depends(get_recipes)
) -> RecipeEditResult:
    try:
        doc, indexed = recipes.set_tag(req.name, req.tag, req.value)
    except NoSuchRecipe as e:
        raise _no_such_recipe(e) from e
    except Refused as e:
        raise _refused(e) from e
    return RecipeEditResult(recipe=_recipe(doc), index_updated=indexed)


@app.post(
    "/plans",
    tags=["recipes"],
    operation_id="save_meal_plan",
    summary="Save a new one-off meal plan",
    description=(
        "Saves a plan for one specific meal (a dinner for guests, a special occasion) as a new "
        "file. Read read_cooking_guide first, and reuse the user's recipes where they fit. "
        "Never overwrites: a title already used is refused. To put its shopping on the list, "
        "call add_to_shopping with the plan's name."
    ),
    response_model=Recipe,
)
def save_meal_plan(req: MealPlanRequest, recipes: Recipes = Depends(get_recipes)) -> Recipe:
    try:
        return _recipe(recipes.save_plan(req.title, req.text))
    except Refused as e:
        raise _refused(e) from e
    except Exists as e:
        raise HTTPException(
            409, f"a plan called '{e}' already exists; choose another title or read that one"
        ) from e


@app.post(
    "/shopping/from",
    tags=["recipes"],
    operation_id="add_to_shopping",
    summary="Put a meal plan's or a weekly list's shopping on the shopping list",
    description=(
        "Reads the shopping section of a meal plan, or every aisle of a weekly shopping list, "
        "and adds each item to the shopping task list. Store-cupboard items go on as "
        "'Check: <item>'. Items already on the list and items marked (have) are not added. "
        "Report the counts it returns."
    ),
    response_model=ShoppingResult,
)
def add_to_shopping(
    req: ShoppingRequest,
    recipes: Recipes = Depends(get_recipes),
    store: Store = Depends(get_store),
) -> ShoppingResult:
    try:
        doc, found = recipes.shopping(req.name)
    except NoSuchRecipe as e:
        raise _no_such_recipe(e) from e
    added, already = [], []
    for title in found.items:
        try:
            _, created = store.add_task(RECIPES_SHOPPING_LIST, title, None)
        except NotFound as e:
            raise _no_such_list(e, store) from e
        (added if created else already).append(title)
    return ShoppingResult(
        task_list=RECIPES_SHOPPING_LIST,
        source=doc.name,
        added=added,
        already_there=already,
        have=found.have,
    )


def selected_routes(routes, toolsets) -> list:
    """Routes without a tag (health, the schema) always stay; a tagged route
    stays only when its group is switched on."""
    return [r for r in routes if not getattr(r, "tags", None) or set(r.tags) & set(toolsets)]


app.router.routes[:] = selected_routes(app.router.routes, TOOLSETS)

_ = Event  # re-exported for type checkers

# Second door: the same operations as MCP tools (Streamable HTTP at /mcp),
# generated from the routes above so there is one definition of each tool.
# Mounted after the routes, which fastapi-mcp reads at construction time.
FastApiMCP(app, name="pim-tools").mount_http()
# One gate for both doors; a no-op until PIM_TOOLS_TOKEN is set.
app.add_middleware(BearerAuth)

TRACING = configure_telemetry(app)
