"""Searches in any order in worker processes (P-94, DESIGN.md §2.6, Any order).

They're mostly Python, so in threads they'd compete for the GIL with every other request, and a few could stall the
site. `SearchPool` sends each to a search worker (`browl.search_worker`). `browl.search.SqliteSearch` uses it for
queries of several words in any order, and answers the others itself.

A search waits for a free worker for at most `SEARCH_WAIT_S`, however many others wait, then has at most
`SEARCH_DEADLINE_S`. One that's cancelled, as when its client is gone (`browl.requests_in_progress.while_connected`),
is dropped if it's waiting.
"""

import asyncio
import json
import logging
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any, Self

from browl.derived import NotCurrentError
from browl.search import SearchBusyError, SearchQuery, SearchResults, SearchTooLongError
from browl.search_worker import REPLY, NotCurrentReply, Reply, Request
from browl.settings import Settings
from browl.worker_pool import DeadlineError, NoFreeWorkerError, WorkerPool, logged_text

logger = logging.getLogger(__name__)

FINISH_S = 0.5
"""How long a cancelled search is left to finish, from its start, before it's stopped. Stopping it costs a restart of
its worker, which takes 0.2 to 0.5 s, and most searches take less (research/P-94)."""

MAX_RSS = 300 * 2**20
"""The resident memory, in bytes, past which a worker is replaced after its search. Large searches
leave a worker at about 100 MB (research/P-94)."""

MAX_REPLY_BYTES = 16_000_000
"""The largest reply accepted. A page of 100 hits is usually under 50 KB, but a value may be long."""

REFUSALS_LOGGED_EVERY_S = 60.0
"""The least time between two log lines on searches refused, each of which counts those since the last."""


class SearchPool(WorkerPool[Reply]):
    """Search workers, each answering one search at a time.

    Args:
        data_dir: The data directory, whose derived databases the workers read.
        keys: The build keys a derived database must have (`browl.derived.connect`).
        size: How many workers.
        wait_s: The longest a search waits for a free worker.
        deadline_s: The longest a search may take once it has one.
    """

    def __init__(self, data_dir: Path, keys: Mapping[str, str], size: int, wait_s: float, deadline_s: float) -> None:
        """Make the pool; `start` starts its workers."""
        super().__init__(
            logger,
            "search",
            ("browl.search_worker", str(data_dir), json.dumps(dict(keys))),
            size=size,
            wait_s=wait_s,
            deadline_s=deadline_s,
            max_rss=MAX_RSS,
            max_reply_bytes=MAX_REPLY_BYTES,
        )
        self._searches: set[asyncio.Task[Reply]] = set()
        self._refused = 0  # since the last line logged of it
        self._log_refusals_from = 0.0

    @classmethod
    def from_settings(cls, settings: Settings, keys: Mapping[str, str]) -> Self:
        """Make a pool as the settings say, given the build keys."""
        return cls(settings.data_dir, keys, settings.search_workers, settings.search_wait_s, settings.search_deadline_s)

    async def start(self) -> None:
        """Start the workers, and wait until they're ready.

        Raises:
            WorkerStartError: A worker didn't start.
        """
        await super().start()
        logger.info("Started %d search workers", self.size)

    async def search(self, generation: int, query: SearchQuery) -> SearchResults:
        """Return a page of a query's results in a generation, from a worker (`browl.search.search`).

        If it's cancelled while it runs, it's left to finish unless it has run for `FINISH_S`, when its worker is
        killed and replaced.

        Raises:
            SearchBusyError: No worker was free in time.
            SearchTooLongError: It missed its deadline.
            NotCurrentError: The generation's derived database isn't current.
            WorkerLostError: Its worker was lost otherwise.
        """
        request = Request(generation=generation, query=query).model_dump_json().encode()
        try:
            worker = await self.free_worker()
        except NoFreeWorkerError as error:
            self._log_refusal()
            raise SearchBusyError from error
        loop = asyncio.get_running_loop()
        began = loop.time()
        task = asyncio.create_task(self.exchange(worker, request))
        self._searches.add(task)
        task.add_done_callback(self._done)
        try:
            reply = await asyncio.shield(task)
        except asyncio.CancelledError:
            loop.call_at(began + FINISH_S, task.cancel)
            raise
        except DeadlineError as error:
            logger.warning("Stopped a search at its deadline, %s s: %s", self.deadline_s, logged_text(query.text))
            raise SearchTooLongError from error
        if isinstance(reply, NotCurrentReply):
            raise NotCurrentError(reply.message)
        return reply.results

    def parse(self, payload: bytes) -> Reply:
        """Validate a reply's JSON."""
        return REPLY.validate_json(payload)

    def running(self) -> Collection[asyncio.Task[Any]]:
        """Return the searches running."""
        return list(self._searches)

    def _done(self, task: asyncio.Task[Reply]) -> None:
        self._searches.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved, so a search whose client has gone isn't logged as never retrieved

    def _log_refusal(self) -> None:
        """Log that a search was refused, or count it for the next line, if the last was just now."""
        self._refused += 1
        now = asyncio.get_running_loop().time()
        if now >= self._log_refusals_from:
            logger.warning(
                "Refused %d searches in any order: no search worker was free within %s s", self._refused, self.wait_s
            )
            self._refused = 0
            self._log_refusals_from = now + REFUSALS_LOGGED_EVERY_S
