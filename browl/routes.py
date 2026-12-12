"""The app's routes that code outside it uses, such as the `browl` command (`browl.cli`), in one place.

Standard library only, so the command can import it without the app's dependencies. The app's route decorators take
their paths from `ROUTES` (`router_path`), and `tests/test_routes.py` checks that the app serves each one.

A route's full path has three parts, e.g. `/_browl` + `/admin` + `/upload`: the reserved prefix (`RESERVED_PREFIX`),
under which the app mounts its routers; the router's own prefix (an `APIRouter`'s `prefix`); and the path its decorator
takes. `ROUTES` holds the last two, as clients need them; `path` adds the reserved prefix, and `router_path` takes off
the router's.
"""

DEFAULT_RESERVED_PREFIX = "_browl"
"""`RESERVED_PREFIX`'s default (DESIGN.md §2.12, O-3), the first path segment of the service's own pages."""

ROUTES = {
    "upload": "admin/upload",
    "status": "admin/status",
    "ontology": "api/v1/ontology",
}
"""Paths under the reserved prefix, each with its router's prefix (DESIGN.md §2.13): the upload form and its POST, the
load job's status, and the API's home page metadata."""


def router_path(name: str, router_prefix: str) -> str:
    """Return the path a router's decorator takes for `ROUTES[name]`: the route without the router's own prefix.

    `router_prefix` is the router's `prefix` (e.g. `/admin`), not the reserved prefix, which `ROUTES` leaves out. A
    route given to the wrong router fails here, at import, as it isn't under that router's prefix.

    Examples:
        >>> router_path("upload", "/admin")
        '/upload'

    Raises:
        ValueError: The route isn't under `router_prefix`.
    """
    full = f"/{ROUTES[name]}"
    if not full.startswith(f"{router_prefix}/"):
        raise ValueError(f"route {name!r}, {full}, isn't under {router_prefix}")
    return full.removeprefix(router_prefix)


def path(name: str, reserved_prefix: str = DEFAULT_RESERVED_PREFIX) -> str:
    """Return the root-relative path of `ROUTES[name]`, under `reserved_prefix`.

    Examples:
        >>> path("status")
        '/_browl/admin/status'
    """
    return f"/{reserved_prefix}/{ROUTES[name]}"
