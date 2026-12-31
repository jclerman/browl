"""What `browl.cli` reads of the JSON that `docker compose config` and `docker inspect` print, and how it judges it.

The models have only the fields browl uses, and ignore the rest. Compose publishes a schema of the files it reads
(https://github.com/compose-spec/compose-spec), not of the config it resolves from them, which is more regular: e.g.
`depends_on` is always a mapping. Docker's API documents what `docker inspect` prints
(https://docs.docker.com/reference/api/engine/, `ContainerState` and `Health`).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum, StrEnum, auto

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_pascal

SERVICE_LABEL = "com.docker.compose.service"
"""The label Compose gives each container, with its service's name."""


class DependencyCondition(StrEnum):
    """What a service waits for in one it depends on, before it starts.

    Attributes:
        STARTED: It has started.
        HEALTHY: Its health check passes.
        COMPLETED: It has exited with status 0.
    """

    STARTED = "service_started"
    HEALTHY = "service_healthy"
    COMPLETED = "service_completed_successfully"


class ContainerStatus(StrEnum):
    """Docker's name for what a container is doing.

    A `RESTARTING` one has exited and will be started again, an `EXITED` one won't. A `DEAD` one couldn't be removed.
    """

    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"
    RESTARTING = "restarting"
    REMOVING = "removing"
    EXITED = "exited"
    DEAD = "dead"


class HealthStatus(StrEnum):
    """Docker's name for how a container's health check goes.

    `NONE` is no check; `STARTING`, no result that counts yet; `UNHEALTHY`, too many failures in a row, or it exited.
    """

    NONE = "none"
    STARTING = "starting"
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"


class ConfigModel(BaseModel):
    """A part of what `docker compose config` prints."""

    model_config = ConfigDict(frozen=True)


class Dependency(ConfigModel):
    """How a service depends on another.

    Attributes:
        condition: What it waits for.
        required: Whether it can't start without the other.
    """

    condition: DependencyCondition = DependencyCondition.STARTED
    required: bool = True


class Service(ConfigModel):
    """A service.

    Attributes:
        depends_on: The services it depends on, by name.
    """

    depends_on: Mapping[str, Dependency] = {}


class Volume(ConfigModel):
    """A volume.

    Attributes:
        name: Docker's name for it, not the compose file's.
    """

    name: str


class ComposeConfig(ConfigModel):
    """A project's config, as Compose resolves it from its files and settings.

    Attributes:
        name: The project's name.
        services: Its services, by name.
        volumes: Its volumes, by their names in the compose file.
    """

    name: str
    services: Mapping[str, Service]
    volumes: Mapping[str, Volume] = {}

    def one_shot(self) -> set[str]:
        """Return the services that another needs to have completed, such as `jobs-init`: they don't go on running."""
        return {
            name
            for service in self.services.values()
            for name, dependency in service.depends_on.items()
            if dependency.condition is DependencyCondition.COMPLETED
        }


class InspectModel(BaseModel):
    """A part of what `docker inspect` prints of a container, whose keys are in Pascal case."""

    model_config = ConfigDict(frozen=True, alias_generator=to_pascal)


class Labels(InspectModel):
    """The labels Compose gives a container.

    Attributes:
        service: Its service's name.
    """

    service: str = Field(alias=SERVICE_LABEL)


class HealthCheck(InspectModel):
    """A container's health check, from its image or the compose file.

    Attributes:
        test: The command, after how to run it; or `["NONE"]`, or nothing, for no check.
    """

    test: tuple[str, ...] = ()


class ContainerConfig(InspectModel):
    """How a container was created.

    Attributes:
        labels: Its labels.
        healthcheck: Its health check, if any.
    """

    labels: Labels
    healthcheck: HealthCheck | None = None


class Health(InspectModel):
    """How a container's health check goes.

    Attributes:
        status: Its result so far.
    """

    status: HealthStatus


class ContainerState(InspectModel):
    """What a container is doing.

    Attributes:
        status: Docker's name for it.
        exit_code: The status it last exited with; 0 if it hasn't.
        health: How its health check goes, if it has one.
    """

    status: ContainerStatus
    exit_code: int
    health: Health | None = None


class Container(InspectModel):
    """A service's container.

    Attributes:
        config: How it was created.
        state: What it's doing.
    """

    config: ContainerConfig
    state: ContainerState

    def health(self) -> HealthStatus:
        """Return how its health check goes: `NONE` only if it has no check, not if Docker gives no result yet."""
        check = self.config.healthcheck
        if check is None or check.test in ((), ("NONE",)):
            return HealthStatus.NONE
        status = HealthStatus.NONE if self.state.health is None else self.state.health.status
        return HealthStatus.STARTING if status is HealthStatus.NONE else status


class Readiness(IntEnum):
    """Whether a service that was started, or one of its containers, is up; the worse, the higher.

    Attributes:
        READY: It's healthy, or runs without a health check, or has completed, if that's all it should do.
        WAITING: Not yet.
        FAILED: It has exited, or Docker calls it unhealthy.
    """

    READY = auto()
    WAITING = auto()
    FAILED = auto()


@dataclass(frozen=True)
class ServiceState:
    """How a service that was started is doing.

    Attributes:
        service: Its name.
        readiness: Whether it's up.
        description: What it's doing, to follow its name in a message.
    """

    service: str
    readiness: Readiness
    description: str

    @property
    def ready(self) -> bool:
        """Whether it's up."""
        return self.readiness is Readiness.READY

    @property
    def failed(self) -> bool:
        """Whether there's no point in waiting for it."""
        return self.readiness is Readiness.FAILED


def service_state(service: str, containers: Sequence[Container], one_shot: bool) -> ServiceState:
    """Return how `service` is doing, by the worst of its `containers`, as `up --wait` would judge it.

    `one_shot` says whether it should complete, with status 0, rather than go on running.
    """
    states = [_container_state(service, container, one_shot) for container in containers]
    missing = ServiceState(service, Readiness.WAITING, "has no container")
    return max(states, key=lambda state: state.readiness, default=missing)


def _container_state(service: str, container: Container, one_shot: bool) -> ServiceState:
    """Return how `service` is doing, by one `container` of it (`service_state`)."""
    status, health = container.state.status, container.health()
    if status in (ContainerStatus.EXITED, ContainerStatus.DEAD):
        completed = one_shot and container.state.exit_code == 0
        readiness = Readiness.READY if completed else Readiness.FAILED
        return ServiceState(service, readiness, f"exited with status {container.state.exit_code}")
    if health is HealthStatus.UNHEALTHY:
        readiness = Readiness.FAILED
    elif status is ContainerStatus.RUNNING and health is not HealthStatus.STARTING and not one_shot:
        readiness = Readiness.READY
    else:
        readiness = Readiness.WAITING
    return ServiceState(service, readiness, f"is {status}" + ("" if health is HealthStatus.NONE else f" ({health})"))
