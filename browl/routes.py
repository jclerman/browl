"""The app's routes that code outside it uses, such as the `browl` command (`browl.cli`), in one place.

Standard library only, so the command can import it without the app's dependencies. The app's route decorators take
their paths from `ROUTES` (`route`), and `tests/test_routes.py` checks that the app serves each one.
"""

DEFAULT_RESERVED_PREFIX = "_browl"
"""`RESERVED_PREFIX`'s default (DESIGN.md §2.12, O-3), the first path segment of the service's own pages."""

ROUTES = {
    "upload": "admin/upload",
    "status": "admin/status",
    "ontology": "api/v1/ontology",
}
"""Paths under the reserved prefix (DESIGN.md §2.13): the upload form and its POST, the load job's status, and the
API's home page metadata."""


def route(name: str, prefix: str) -> str:
    """Return `ROUTES[name]` relative to a router's `prefix`, for the router's decorator.

    Examples:
        >>> route("upload", "/admin")
        '/upload'

    Raises:
        ValueError: The route isn't under `prefix`.
    """
    path = f"/{ROUTES[name]}"
    if not path.startswith(f"{prefix}/"):
        raise ValueError(f"route {name!r}, {path}, isn't under {prefix}")
    return path.removeprefix(prefix)


def path(name: str, reserved_prefix: str = DEFAULT_RESERVED_PREFIX) -> str:
    """Return the root-relative path of `ROUTES[name]`, under `reserved_prefix`.

    Examples:
        >>> path("status")
        '/_browl/admin/status'
    """
    return f"/{reserved_prefix}/{ROUTES[name]}"
