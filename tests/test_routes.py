"""Tests for `browl.routes`: the app serves each of `ROUTES` where it says, whatever the reserved prefix."""

from pathlib import Path

import pytest
from fastapi.routing import iter_route_contexts

from browl.routes import DEFAULT_RESERVED_PREFIX, ROUTES, route_path, router_path
from browl.settings import Settings
from tests.helpers import make_app

METHODS = {"upload": {"GET", "POST"}, "status": {"GET"}, "ontology": {"GET"}}
"""The methods the `browl` command, or a reader of its output, uses on each of `ROUTES`."""


@pytest.mark.parametrize("reserved_prefix", [DEFAULT_RESERVED_PREFIX, "_other"])
def test_the_app_serves_each_route(data_dir: Path, reserved_prefix: str) -> None:
    """Each of `ROUTES` is a path the app serves, under the reserved prefix, with the methods its clients use."""
    app = make_app(settings={"RESERVED_PREFIX": reserved_prefix})
    served: dict[str | None, set[str]] = {}
    for context in iter_route_contexts(app.routes):
        served.setdefault(context.path_format, set()).update(context.methods or ())
    assert METHODS.keys() == ROUTES.keys()
    for name, methods in METHODS.items():
        assert methods <= served.get(route_path(name, reserved_prefix), set()), name


def test_the_settings_default_is_the_routes() -> None:
    """`RESERVED_PREFIX`'s default is the one the `browl` command assumes."""
    assert Settings.model_fields["reserved_prefix"].default == DEFAULT_RESERVED_PREFIX


def test_router_path_refuses_another_routers_route() -> None:
    """A router can't take a route that isn't under its prefix."""
    with pytest.raises(ValueError, match=r"^route 'ontology', /api/v1/ontology, isn't under /admin$"):
        router_path("ontology", "/admin")
