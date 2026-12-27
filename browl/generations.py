"""What each load keeps on the volumes, and deleting it once the load is no longer needed (DESIGN.md §2.4).

A generation has its upload's directory, its store in Fuseki, its derived database and its usage table. Which are
needed follows from the job state alone (`JobState.kept_generations`), so one function, `Generations.remove_unserved`,
deletes a load that was replaced, one taken down to make room for the next, and what a failed or interrupted one left.
It's always run after the state is recorded, so if it's interrupted, the next run deletes the rest.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial

import httpx2

from browl import derived, usage_tables
from browl.derived import DerivedReader
from browl.fuseki import FusekiAdmin
from browl.jobs import STATE_TTL_S, JobState
from browl.loading import remove_other_stores
from browl.outbox import clear_outbox
from browl.requests_in_progress import RequestsInProgress
from browl.settings import Settings
from browl.upload import remove_other_uploads
from browl.usage_tables import UsageTables

logger = logging.getLogger(__name__)

OTHER_WORKERS_S = 2 * STATE_TTL_S
"""How long to wait for other server workers, whose requests this process can't see: they may use the job state from
before for `STATE_TTL_S`, and get as long again to answer the last request that did."""

REQUESTS_LIMIT_S = 30.0
"""The longest to wait for this process's requests in progress; one still going after that may fail. It's ample for a
page: the slowest measured during a load of NCBITaxon took 9 s (research/P-86). It's no longer, as a client that doesn't
read its response makes the wait last this long, while no upload can start, and the site may serve no ontology."""


@dataclass(frozen=True)
class Generations:
    """The app's generations on the volumes.

    Attributes:
        settings: The app's settings.
        http: The HTTP client for Fuseki.
        reader: The derived databases' reader.
        tables: The usage tables.
        requests: The app's requests in progress.
    """

    settings: Settings
    http: httpx2.AsyncClient
    reader: DerivedReader
    tables: UsageTables
    requests: RequestsInProgress

    async def remove_unserved(self, state: JobState, retired: bool) -> None:
        """Delete every generation's store, files and derived data but those the job state needs (`RemoveUnserved`).

        Each kind is deleted on its own, so a failure, which is logged, doesn't keep the rest.

        Args:
            state: The job state, already recorded; the caller holds the job lock.
            retired: Whether a generation to delete was served until just now, so requests in progress may read it.
        """
        keep = state.kept_generations
        if retired:
            await asyncio.sleep(OTHER_WORKERS_S)
            await self.requests.wait(REQUESTS_LIMIT_S)
        self.reader.drop(keep)
        await self.tables.drop(keep)  # its build reads the store and the derived database
        data_dir = self.settings.data_dir
        removals: dict[str, Callable[[], Awaitable[None]]] = {
            "stores": partial(remove_other_stores, self.settings, FusekiAdmin(self.http), keep),
            "derived databases": partial(asyncio.to_thread, derived.remove_others, data_dir, keep),
            "usage tables": partial(asyncio.to_thread, usage_tables.remove_others, data_dir, keep),
            "uploads": partial(asyncio.to_thread, remove_other_uploads, data_dir, keep),
        }
        if not state.running:
            removals["tools' outputs"] = partial(asyncio.to_thread, clear_outbox, data_dir)
        for what, remove in removals.items():
            try:
                await remove()
            except Exception:
                logger.exception("Couldn't delete all the %s but generations %s's", what, sorted(keep))
