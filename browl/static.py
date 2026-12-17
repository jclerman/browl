"""Static files, linked by URLs versioned by their content and cached to match (DESIGN.md §2.9)."""

import hashlib
import os
from os import PathLike
from pathlib import Path

import jinja2
from starlette.datastructures import Headers, QueryParams
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles
from starlette.types import Scope

from browl import caches

STATIC_DIR = Path(__file__).parent / "static"

VERSION_PARAM = "v"
"""The query parameter that names a static file's version (`static_url`)."""

VERSION_CHARS = 12
"""How many hex digits of a file's SHA-256 its version keeps: 48 bits, so two contents practically never share one."""

IMMUTABLE = "public, max-age=31536000, immutable"
"""The `Cache-Control` of a static file asked for by its current version: a year, and never revalidated."""

REVALIDATE = "no-cache"
"""The `Cache-Control` of a static file asked for without its current version: kept, but checked by its `ETag`."""


def file_version(file: Path) -> str:
    """Return a file's version: the start of its content's SHA-256, in hex (DESIGN.md §2.9)."""
    stat = file.stat()
    return _digest(file, stat.st_mtime_ns, stat.st_size)


@caches.lru_cache(maxsize=256)  # far more than the static files, so edits while the app runs don't evict them
def _digest(file: Path, mtime_ns: int, size: int) -> str:
    """Return a file's version, hashed once for each modification time and size, the cache's keys."""
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()[:VERSION_CHARS]


@jinja2.pass_context
def static_url(context: jinja2.runtime.Context, path: str) -> str:
    """Return a static file's root-relative URL, versioned by its content, for templates to link (DESIGN.md §2.9).

    Runs on the event loop: `VersionedStaticFiles` hashes every file at startup, which leaves a `stat` of microseconds.
    Raises `ValueError` for a path outside the static files, and `FileNotFoundError` for a missing file.
    """
    directory = STATIC_DIR.resolve()
    file = (directory / path).resolve()
    if not file.is_relative_to(directory):
        raise ValueError(f"not a static file: {path!r}")
    if not file.is_file():
        raise FileNotFoundError(f"no static file {path!r} in {directory}")
    request: Request = context["request"]
    return f"{request.url_for('static', path=path).path}?{VERSION_PARAM}={file_version(file)}"


class VersionedStaticFiles(StaticFiles):
    """The static files (`STATIC_DIR`), kept for good when asked for by their current version, else revalidated.

    Each file's `ETag` is its version, so revalidation compares content (DESIGN.md §2.9).
    """

    def __init__(self) -> None:
        """Serve `STATIC_DIR`, hashing every file now, so neither pages nor responses hash on the event loop."""
        directory = STATIC_DIR.resolve()
        super().__init__(directory=directory)
        for file in directory.rglob("*"):
            if file.is_file():
                file_version(file)

    def file_response(
        self, full_path: PathLike[str] | str, stat_result: os.stat_result, scope: Scope, status_code: int = 200
    ) -> Response:
        """Return the file, or 304 Not Modified, with its version as `ETag` and its `Cache-Control`."""
        version = _digest(Path(full_path), stat_result.st_mtime_ns, stat_result.st_size)
        response = FileResponse(full_path, status_code=status_code, stat_result=stat_result)
        response.headers["ETag"] = f'"{version}"'
        current = QueryParams(scope["query_string"]).get(VERSION_PARAM) == version
        response.headers["Cache-Control"] = IMMUTABLE if current else REVALIDATE
        if self.is_not_modified(response.headers, Headers(scope=scope)):
            return NotModifiedResponse(response.headers)
        return response
