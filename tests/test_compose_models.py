"""Tests for what `browl.cli` reads of Compose's and Docker's JSON (`browl/compose_models.py`), and how that's judged.

`tests/test_backup.py` tests both on real containers.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from browl.cli import COMPOSE_FILE, unreadable
from browl.compose_models import SERVICE_LABEL, ComposeConfig, Container, DependencyCondition, Readiness, service_state
from tests.test_compose import config


def test_the_packaged_files_config(compose: None, tmp_path: Path) -> None:
    """Compose's own output has what the model needs, and the dependencies are the file's."""
    read = ComposeConfig.model_validate(config(tmp_path, COMPOSE_FILE))
    assert read.volumes["data"].name == f"{read.name}_data"
    assert read.services["app"].depends_on["fuseki"].condition is DependencyCondition.HEALTHY
    assert read.one_shot() == {"jobs-init"}


def inspected(status: str, health: str | None, exit_code: int = 0, test: list[str] | None = None) -> dict[str, Any]:
    """Return what `docker inspect` prints of the app's container, with the health check `test`, if given."""
    return {
        "Id": "0",
        "Config": {"Labels": {SERVICE_LABEL: "app", "other": "x"}, "Healthcheck": test and {"Test": test}},
        "State": {"Status": status, "ExitCode": exit_code, "Health": health and {"Status": health, "Log": []}},
    }


CHECK = ["CMD", "true"]


@pytest.mark.parametrize(
    ("container", "one_shot", "readiness", "description"),
    [
        (inspected("running", None), False, Readiness.READY, "is running"),
        (inspected("running", None, test=["NONE"]), False, Readiness.READY, "is running"),
        # A health check without a command, e.g. only an interval, which Docker takes as no check.
        (
            inspected("running", None) | {"Config": {"Labels": {SERVICE_LABEL: "app"}, "Healthcheck": {"Interval": 1}}},
            False,
            Readiness.READY,
            "is running",
        ),
        (inspected("created", None), False, Readiness.WAITING, "is created"),
        (inspected("running", "healthy", test=CHECK), False, Readiness.READY, "is running (healthy)"),
        (inspected("running", "starting", test=CHECK), False, Readiness.WAITING, "is running (starting)"),
        # Just started, so there's a check, but no result yet: not healthy.
        (inspected("running", None, test=CHECK), False, Readiness.WAITING, "is running (starting)"),
        (inspected("running", "none", test=CHECK), False, Readiness.WAITING, "is running (starting)"),
        (inspected("running", "unhealthy", test=CHECK), False, Readiness.FAILED, "is running (unhealthy)"),
        (inspected("restarting", "unhealthy", 3, CHECK), False, Readiness.FAILED, "is restarting (unhealthy)"),
        (inspected("restarting", None, 3), False, Readiness.WAITING, "is restarting"),
        (inspected("paused", "healthy", test=CHECK), False, Readiness.WAITING, "is paused (healthy)"),
        (inspected("exited", None), False, Readiness.FAILED, "exited with status 0"),
        (inspected("dead", None, 137), False, Readiness.FAILED, "exited with status 137"),
        (inspected("exited", None), True, Readiness.READY, "exited with status 0"),
        (inspected("exited", None, 3), True, Readiness.FAILED, "exited with status 3"),
        (inspected("running", None), True, Readiness.WAITING, "is running"),
    ],
)
def test_a_services_state(container: dict[str, Any], one_shot: bool, readiness: Readiness, description: str) -> None:
    """As `up --wait` judges it, whether it should go on running or complete."""
    read = Container.model_validate_json(json.dumps(container))
    assert read.config.labels.service == "app"
    state = service_state("app", [read], one_shot)
    assert (state.readiness, state.description) == (readiness, description)


def test_a_service_without_a_container() -> None:
    """It isn't up, as when its container was removed meanwhile."""
    assert service_state("app", [], one_shot=False).readiness is Readiness.WAITING


@pytest.mark.parametrize(
    ("others", "readiness", "description"),
    [
        ([inspected("running", None)], Readiness.READY, "is running"),
        ([inspected("created", None)], Readiness.WAITING, "is created"),
        ([inspected("created", None), inspected("exited", None, 3)], Readiness.FAILED, "exited with status 3"),
    ],
)
def test_a_scaled_services_state(others: list[dict[str, Any]], readiness: Readiness, description: str) -> None:
    """The worst of its containers', whatever their order."""
    containers = [Container.model_validate(container) for container in (inspected("running", None), *others)]
    for ordered in (containers, containers[::-1]):
        state = service_state("app", ordered, one_shot=False)
        assert (state.readiness, state.description) == (readiness, description)


def test_a_dependency_is_required_unless_it_says_not() -> None:
    """As the compose file's default is."""
    services = {"app": {"depends_on": {"fuseki": {}, "sandbox": {"required": False}}}}
    read = ComposeConfig.model_validate({"name": "browl", "services": services})
    assert {name: item.required for name, item in read.services["app"].depends_on.items()} == {
        "fuseki": True,
        "sandbox": False,
    }


@pytest.mark.parametrize(
    ("printed", "where"),
    [
        (json.dumps(inspected("hibernating", None)), "State.Status: "),
        (json.dumps({"Config": {"Labels": {}}, "State": {}}), f"Config.Labels.{SERVICE_LABEL}: Field required"),
        ("not JSON", "Invalid JSON"),
    ],
)
def test_output_browl_doesnt_expect(printed: str, where: str) -> None:
    """An error in a line, not a traceback, that says where."""
    with pytest.raises(ValidationError) as error:
        Container.model_validate_json(printed)
    message = unreadable("docker inspect", error.value).message
    assert message.startswith(f"browl can't read what `docker inspect` printed: {where}")
    assert "\n" not in message
    assert "hibernating" not in message
