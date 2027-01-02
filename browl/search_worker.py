"""A search worker: a process that answers one search in any order at a time (P-94, DESIGN.md §2.6, Any order).

The web process (`browl.search_pool`) starts each as `python -m browl.search_worker DATA_DIR KEYS`, `KEYS` being the
derived database's build keys as JSON, and sends it requests, each a `Request` as JSON, which it answers with a `Reply`
as JSON (`browl.worker`).

It opens the database for each search, and closes it after, so that it never keeps the file of a generation that's been
deleted. It imports little (`tests/test_worker_imports.py`), and builds no `Settings`.
"""

import sys
from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from browl import worker
from browl.derived import NotCurrentError, PerGeneration, connect
from browl.search import Fixed, SearchQuery, SearchResults, search

KEYS: TypeAdapter[dict[str, str]] = TypeAdapter(dict[str, str])
"""The derived database's build keys, by component (`browl.derived.connect`)."""


class Request(BaseModel):
    """A search of a generation."""

    model_config = ConfigDict(frozen=True)

    generation: int
    query: SearchQuery


class FoundReply(BaseModel):
    """A search's results."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["found"] = "found"
    results: SearchResults


class NotCurrentReply(BaseModel):
    """The generation's derived database isn't current (`browl.derived.NotCurrentError`): why."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["not-current"] = "not-current"
    message: str


type Reply = Annotated[FoundReply | NotCurrentReply, Field(discriminator="kind")]

REPLY: TypeAdapter[Reply] = TypeAdapter(Reply)


def prepare(data_dir: Path, keys: Mapping[str, str]) -> Callable[[bytes], bytes]:
    """Return what answers a request's JSON. What every search reads alike is kept for the newest generation."""
    fixed = PerGeneration(Fixed.read)

    def handle(request: Request) -> Reply:
        try:
            with closing(connect(data_dir, request.generation, keys)) as connection:
                alike = fixed.get(request.generation, connection)
                return FoundReply(results=search(connection, request.query, alike))
        except NotCurrentError as error:
            return NotCurrentReply(message=str(error))

    return lambda request: REPLY.dump_json(handle(Request.model_validate_json(request)))


if __name__ == "__main__":
    worker.run(lambda: prepare(Path(sys.argv[1]), KEYS.validate_json(sys.argv[2])))
