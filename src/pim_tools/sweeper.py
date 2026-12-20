"""The background pass over lists of repeating jobs, and its heartbeat.

A job ticked on a phone goes straight to the CalDAV server and never passes
through this service, so a loop has to notice it. The loop must outlive every
failure: the first version built the store outside any try, so one refused
connection at start-up (the CalDAV server not yet answering after a node
reboot) ended the task for the life of the process, with no log line, while
every chat-driven call kept working.

Two rules follow. No exception leaves a pass. And the loop reports the time
of its last clean pass as a metric, so a loop that is alive but stuck (a
CalDAV call that never returns) is caught by an alert on that time, which
logging alone would never show.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from .store import Store

log = logging.getLogger("pim_tools")


@dataclass
class SweepState:
    enabled: bool = False
    last_success: float = 0.0  # unix time of the last pass with no failure; 0 = none yet
    passes: int = 0
    failures: int = 0

    def metrics(self) -> str:
        """Prometheus text exposition, written by hand: four numbers do not
        earn a client library in the image."""
        return (
            "# HELP pim_tools_sweep_enabled 1 when this instance sweeps lists of repeating jobs.\n"
            "# TYPE pim_tools_sweep_enabled gauge\n"
            f"pim_tools_sweep_enabled {int(self.enabled)}\n"
            "# HELP pim_tools_sweep_last_success_timestamp_seconds Unix time of the last pass "
            "in which every list was swept; 0 until the first.\n"
            "# TYPE pim_tools_sweep_last_success_timestamp_seconds gauge\n"
            f"pim_tools_sweep_last_success_timestamp_seconds {self.last_success:.0f}\n"
            "# HELP pim_tools_sweep_passes_total Passes in which every list was swept.\n"
            "# TYPE pim_tools_sweep_passes_total counter\n"
            f"pim_tools_sweep_passes_total {self.passes}\n"
            "# HELP pim_tools_sweep_failures_total Passes that could not reach the store "
            "or failed on a list.\n"
            "# TYPE pim_tools_sweep_failures_total counter\n"
            f"pim_tools_sweep_failures_total {self.failures}\n"
        )


def sweep_once(store: Store, lists: tuple[str, ...]) -> tuple[int, int]:
    """One pass over the lists: (objects rewritten, lists that failed). A list
    that fails is logged and skipped, so one bad list does not starve the rest."""
    rewritten = failed = 0
    for name in lists:
        try:
            rewritten += store.sweep(name)
        except Exception:
            failed += 1
            log.exception("sweep of %s failed", name)
    return rewritten, failed


def sweep_pass(state: SweepState, get_store: Callable[[], Store], lists: tuple[str, ...]) -> bool:
    """Build or fetch the store, sweep, record the outcome. Never raises:
    building the store opens a connection, and that is the call that fails
    when this service starts before the CalDAV server does."""
    try:
        store = get_store()
    except Exception:
        state.failures += 1
        log.exception("sweep could not reach the store")
        return False
    _, failed = sweep_once(store, lists)
    if failed:
        state.failures += 1
        return False
    state.passes += 1
    state.last_success = time.time()
    return True


async def run(
    state: SweepState,
    get_store: Callable[[], Store],
    lists: tuple[str, ...],
    every: float,
    retry: float,
) -> None:
    """Sweep for ever. After a failed pass, try again after `retry` seconds
    (never longer than `every`), so a slow CalDAV server at boot costs seconds
    and not a full interval."""
    state.enabled = True
    while True:
        try:
            ok = await asyncio.to_thread(sweep_pass, state, get_store, lists)
        except Exception:  # the thread pool itself; nothing else can raise here
            state.failures += 1
            log.exception("sweep pass could not run")
            ok = False
        await asyncio.sleep(every if ok else min(retry, every))
