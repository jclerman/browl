"""Operator settings (DESIGN.md §2.12): defaults in code, overridden by environment variables."""

import logging
import os
import re
import sys
from pathlib import Path

from pydantic import AliasGenerator, Field, HttpUrl, SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from browl.emails import canonical_email, parse_email
from browl.enums import EntityType
from browl.language_tags import is_language_tag, is_registered
from browl.rdf import IRI, IRI_SCHEME, CurieOrIRI, PrefixName
from browl.routes import DEFAULT_RESERVED_PREFIX

logger = logging.getLogger(__name__)

UNTAGGED = "none"
"""Reserved `LANGUAGE_RANKING` entry for values without a language tag."""

MENTIONED_TYPES = tuple(type_ for type_ in EntityType if type_ != EntityType.ONTOLOGY)
"""The types of entity that a text's mentions are of by default, on pages and in the JSON API (DESIGN.md §3, Entity
mentions in prose). Not the ontology, because its short annotations, such as credits and OBO tools' settings, would
count as its names."""

MIN_RSS_OVER_HEAP = 192 * 2**20
"""How far `RENDER_WORKER_MAX_RSS` must be above `RENDER_WORKER_HEAP`: a render worker's resident memory besides its
heap, about 150–170 MB once settled (210–230 MB with a 64 MB heap; research/P-35), and some room, so a worker isn't
replaced after every render."""

_RESERVED_PREFIX = re.compile(r"_[A-Za-z0-9._~-]+")  # one path segment of URL-safe characters
_SIZE = re.compile(r"[1-9][0-9]*[kKmMgG]")  # -Xmx syntax, with a unit: a bare number would be bytes
_SIZE_UNITS = {"k": 2**10, "m": 2**20, "g": 2**30}


def size_bytes(size: str) -> int:
    """Return a size in `-Xmx` syntax with a unit, as settings give it, in bytes.

    Examples:
        >>> size_bytes("300m")
        314572800
    """
    return int(size[:-1]) * _SIZE_UNITS[size[-1].lower()]


def usable_cpus() -> int:
    """Return how many CPUs this process may run on: on Linux, those of its affinity, as a container's cpuset sets it.

    A container's CPU quota (`docker run --cpus`, Kubernetes' CPU limit) isn't counted.
    """
    if sys.platform == "linux":
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


MAX_DEFAULT_SEARCH_WORKERS = 3
"""The most search workers by default, however many CPUs: each takes memory, and the stack's other services use CPUs."""


def default_search_workers() -> int:
    """Return `SEARCH_WORKERS`' default: one fewer than the CPUs, which leaves one for the rest, from 1 to 3."""
    return min(max(1, usable_cpus() - 1), MAX_DEFAULT_SEARCH_WORKERS)


def confirm_unique(values: list[str]) -> list[str]:
    """Confirm that all values in a list are unique.

    Args:
        values: List of values to check.

    Returns:
        List of unique values, if they are all unique.

    Raises:
        ValueError: If any values are not unique; reports the unique set of values that were not unique,
            in the order in which their second occurrence appeared.
    """
    val_set = set(values)
    if len(val_set) == len(values):
        return values
    duplicates: dict[str, None] = {}  # a dict, not a set: each duplicate once, in order
    for v in values:
        if v in val_set:
            val_set.remove(v)
        else:
            duplicates[v] = None
    raise ValueError(f"duplicate entries: {', '.join(duplicates)}")


class Settings(BaseSettings):
    """Every operator setting.

    `Settings()` (via pydantic-settings' `BaseSettings`) reads each setting from the environment variable named after
    it in uppercase, e.g. `base_url` from `BASE_URL`; lowercase or mixed-case names are ignored. Unset settings get
    their defaults. Each value arrives as a string and is converted to the field's type: lists and mappings are parsed
    as JSON (e.g. `LANGUAGE_RANKING='["en", "fr", "none"]'`), booleans accept `true`/`false` and `1`/`0`. The
    validators below then run; validation errors name the environment variable. The environment is read on each
    instantiation, not at import.

    Attributes:
        base_url: Where the service is served; IRIs under it get their native paths (O-2). Normalized as a URL, so
            compare IRIs with it in URL form (DESIGN.md §2.3).
        reserved_prefix: First path segment of the service's own pages (O-3).
        name_properties: Annotation properties for display names and search, best first; CURIEs or IRIs (O-4).
        id_properties: Annotation properties, sub-properties included, whose values are an entity's own IDs, by which a
            text can mention it (`browl.mentions`), besides its IRI, CURIE and the end of its IRI; CURIEs or IRIs.
        low_confidence_name_properties: Annotation properties, sub-properties included, whose values often name
            something else than their entity, so by default a text's mentions aren't found by them (`browl.mentions`);
            CURIEs or IRIs.
        link_names: Whether pages link the entities that prose mentions by name (`browl.prose`), not only those it
            mentions by IRI, CURIE or ID.
        link_name_properties: The annotation properties, sub-properties included, by whose values those links by name
            are found; CURIEs or IRIs. If empty, all that a search reads by default (`browl.precache.values.kinds`),
            but for the low-confidence ones.
        blocked_link_name_properties: The annotation properties, sub-properties included, by whose values they aren't
            found; CURIEs or IRIs.
        link_stop_words: Whether those links include names made only of stop words (`browl.mentions.MatchedName`).
        link_entity_types: The types of entity that prose links to. By default, `MENTIONED_TYPES`.
        link_deprecated: Whether prose links to a deprecated entity, if a mention names no current one.
        mentions_max_chars: The longest text, in characters, whose mentions the JSON API and the MCP endpoint find
            (`browl.api_mentions`).
        language_ranking: Language tags, best first, lowercased; `UNTAGGED` is appended when not listed (O-5).
        extra_prefixes: CURIE prefix → namespace, overriding the ontology's own and the built-in ones (O-11).
        page_cache_size: Rendered pages kept in memory; 0 turns the cache off (O-10).
        page_cache_max_mb: The most MiB the pages kept take in all, as bodies and headers; 0 for no byte limit (O-10).
        reasoner_timeout_s: Reasoner time limit in seconds, for the whole ROBOT run (O-8).
        reasoner_max_heap: Reasoner heap limit (O-8).
        conversion_timeout_s: Time limit in seconds for Jena's `riot` to convert a download to another RDF format
            (`browl.download._convert`).
        conversion_max_heap: `riot`'s heap limit for such a conversion (DESIGN.md §2.4, Downloads, Formats).
        pre_caching_timeout_s: Time limit in seconds for pre-caching, a load's or a rebuild's.
        materialize_properties: Object property IRIs, or CURIEs with ROBOT's default prefixes, whose inferred
            `SubClassOf(C, P some D)` axioms reasoning adds.
        render_workers: How many render workers render pages' axioms, each a process with its own JVM (P-35,
            DESIGN.md §2.1).
        render_wait_s: The longest a panel waits for a free render worker, in seconds.
        render_deadline_s: The longest a panel's render may take, in seconds; past it, its worker is killed and
            replaced.
        render_max_bytes: The largest input a render worker is given, in bytes; a larger one gets the "too many
            axioms" note.
        rdf_max_bytes: The most bytes of N-Triples an entity's RDF (U-23) may come to; a larger one gets an error that
            says so (`browl.entity_rdf`). Raise `FUSEKI_HEAP` with it (DESIGN.md §2.8, An entity's RDF).
        render_worker_heap: Each render worker's JVM heap.
        render_worker_max_rss: A render worker whose resident memory is past this, in `-Xmx` syntax, is replaced after
            its render.
        search_workers: How many search workers answer searches of several words in any order, each a process
            (`browl.search_pool`, DESIGN.md §2.6, Any order). By default, one fewer than the CPUs (`usable_cpus`), from
            1 to `MAX_DEFAULT_SEARCH_WORKERS`.
        search_wait_s: The longest such a search waits for a free search worker, in seconds.
        search_deadline_s: The longest such a search may take once it has a worker, in seconds; past it, its worker is
            killed and replaced.
        fuseki_url: Fuseki's address.
        robot_jar: Path to `robot.jar`, where the app image installs it.
        jena_home: Jena's command-line tools, where the app image installs them.
        fuseki_base: Fuseki's base directory as the app mounts it; the loader builds each store under its `databases`.
        data_dir: Mounted volume for data that survives restarts (O-9).
        max_upload_bytes: The largest ontology upload accepted, in bytes (A-2).
        max_download_streams: The most downloads sent at once that are compressed or decompressed as they're sent
            (`browl.download`); more get 503, to retry.
        sandbox_socket: The tool sandbox's socket (`browl.sandbox`), where ROBOT and the OFN lister run (P-30); without
            it, they run in the app's container.
        oidc_client_id: Google OAuth client ID (O-6).
        oidc_client_secret: Google OAuth client secret (O-6).
        seed_admins: Admin email addresses, lowercased; they can't be changed or removed in the UI (O-6).
            `browl.accounts.AccountStore` compares them.
        access_contact: Whom to ask for API access, shown publicly on the API access page: an email address, lowercased,
            or an `http` or `https` URL (O-14). None if it's unset or empty.
        auth_disabled: Turns authentication off, for development only (O-7).
    """

    # Match environment variables by their uppercase names only, so `base_url` can't also be set as `Base_Url`.
    model_config = SettingsConfigDict(
        frozen=True,
        case_sensitive=True,
        alias_generator=AliasGenerator(validation_alias=str.upper),
        hide_input_in_errors=True,  # it may hold a secret, and startup prints the errors
    )

    base_url: HttpUrl
    reserved_prefix: str = DEFAULT_RESERVED_PREFIX
    name_properties: list[CurieOrIRI] = Field(default=["rdfs:label"], min_length=1)
    id_properties: list[CurieOrIRI] = ["oboInOwl:id"]
    low_confidence_name_properties: list[CurieOrIRI] = [
        "oboInOwl:hasBroadSynonym",
        "oboInOwl:hasNarrowSynonym",
        "oboInOwl:hasRelatedSynonym",
    ]
    link_names: bool = True
    link_name_properties: list[CurieOrIRI] = []
    blocked_link_name_properties: list[CurieOrIRI] = []
    link_stop_words: bool = True
    link_entity_types: list[EntityType] = list(MENTIONED_TYPES)
    link_deprecated: bool = False
    mentions_max_chars: int = Field(default=100_000, gt=0)
    language_ranking: list[str] = ["en"]
    extra_prefixes: dict[PrefixName, IRI] = {}
    page_cache_size: int = Field(default=2000, ge=0)
    page_cache_max_mb: int = Field(default=64, ge=0)
    reasoner_timeout_s: int = Field(default=3600, gt=0)
    reasoner_max_heap: str = "8g"
    conversion_timeout_s: int = Field(default=600, gt=0)
    conversion_max_heap: str = "6g"
    pre_caching_timeout_s: int = Field(default=3600, gt=0)
    materialize_properties: list[CurieOrIRI] = []
    render_workers: int = Field(default=3, gt=0)
    render_wait_s: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    render_deadline_s: float = Field(default=3.0, gt=0, allow_inf_nan=False)
    render_max_bytes: int = Field(default=4_000_000, gt=0)
    rdf_max_bytes: int = Field(default=8_000_000, gt=0)
    render_worker_heap: str = "64m"
    render_worker_max_rss: str = "300m"
    search_workers: int = Field(default_factory=default_search_workers, gt=0)
    search_wait_s: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    search_deadline_s: float = Field(default=15.0, gt=0, allow_inf_nan=False)
    fuseki_url: HttpUrl = HttpUrl("http://fuseki:3030")
    robot_jar: Path = Path("/opt/robot/robot.jar")
    jena_home: Path = Path("/opt/jena")
    fuseki_base: Path = Path("/fuseki")
    data_dir: Path = Path("/data")
    max_upload_bytes: int = Field(default=20 * 10**9, gt=0)
    max_download_streams: int = Field(default=32, gt=0)
    sandbox_socket: Path | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: SecretStr | None = None
    seed_admins: list[str] = []
    access_contact: HttpUrl | str | None = None
    auth_disabled: bool = False

    @field_validator("base_url", "fuseki_url")
    @classmethod
    def check_service_url(cls, value: HttpUrl) -> HttpUrl:
        """Reject a URL with a query string or fragment."""
        if value.query or value.fragment:
            raise ValueError("must not have a query string or fragment")
        return value

    @field_validator("sandbox_socket", mode="before")
    @classmethod
    def empty_is_unset(cls, value: object) -> object:
        """Read an empty value, such as `SANDBOX_SOCKET=`, as unset, not as the current directory."""
        return None if value == "" else value

    @field_validator("reasoner_max_heap", "conversion_max_heap", "render_worker_heap", "render_worker_max_rss")
    @classmethod
    def check_size(cls, value: str) -> str:
        """Require a size in `-Xmx` syntax with a unit, such as 512m or 8g."""
        if not _SIZE.fullmatch(value):
            raise ValueError("must be a size in -Xmx syntax, such as 512m or 8g")
        return value

    # After `check_size`, which `render_worker_heap`, declared earlier, has passed if it's in info.data.
    @field_validator("render_worker_max_rss")
    @classmethod
    def check_max_rss(cls, value: str, info: ValidationInfo) -> str:
        """Require `RENDER_WORKER_MAX_RSS` to be at least `MIN_RSS_OVER_HEAP` above `RENDER_WORKER_HEAP`."""
        heap = info.data.get("render_worker_heap")
        if heap is not None and size_bytes(value) < size_bytes(heap) + MIN_RSS_OVER_HEAP:
            raise ValueError(
                f"must be at least RENDER_WORKER_HEAP ({heap}) plus {MIN_RSS_OVER_HEAP >> 20}m, a worker's memory "
                "besides its heap"
            )
        return value

    @field_validator("materialize_properties")
    @classmethod
    def check_materialize_properties(cls, value: list[str]) -> list[str]:
        """Require absolute IRIs, or CURIEs such as `obo:BFO_0000050`, which ROBOT expands with its default prefixes.

        Their syntax is checked as `CurieOrIRI`'s; a prefix must also be one a scheme could be, as all of ROBOT's are.
        """
        relative = [iri for iri in value if not IRI_SCHEME.match(iri)]
        if relative:
            raise ValueError(f"not absolute IRIs, or CURIEs with a prefix ROBOT could know: {', '.join(relative)}")
        return value

    @field_validator("reserved_prefix")
    @classmethod
    def check_reserved_prefix(cls, value: str) -> str:
        """Require one URL-safe path segment that starts with '_' (O-3)."""
        if not _RESERVED_PREFIX.fullmatch(value):
            raise ValueError("must start with '_' and be one path segment of letters, digits and '._~-', e.g. _browl")
        return value

    @field_validator("language_ranking")
    @classmethod
    def check_language_ranking(cls, value: list[str]) -> list[str]:
        """Lowercase and check the language tags, appending `UNTAGGED` when it isn't listed (O-5)."""
        # The tags are lowercased (RDF compares tags case-insensitively) but not standardized: `iw` stays `iw`, not
        # `he`, so it still matches literals tagged `iw`.
        ranking = [tag.lower() for tag in value]
        invalid = [tag for tag in ranking if tag != UNTAGGED and not (is_language_tag(tag) and is_registered(tag))]
        if invalid:
            raise ValueError(
                "language tags browl doesn't support, or whose language isn't registered with IANA:"
                f" {', '.join(invalid)}"
            )
        if UNTAGGED not in ranking:
            ranking.append(UNTAGGED)
        return ranking

    @field_validator("seed_admins")
    @classmethod
    def check_seed_admins(cls, value: list[str]) -> list[str]:
        """Check and lowercase the seed admin email addresses, refusing two with one canonical form."""
        addresses, invalid = [], []
        for text in value:
            try:
                addresses.append(parse_email(text))
            except ValueError:
                invalid.append(text)
        if invalid:
            raise ValueError(f"not email addresses: {', '.join(invalid)}")
        confirm_unique([canonical_email(address) for address in addresses])
        return addresses

    @field_validator("access_contact", mode="before")
    @classmethod
    def check_access_contact(cls, value: object) -> object:
        """Read an `http` or `https` URL as an `HttpUrl`, and an email address as text; an empty value is unset (O-14).

        A text that starts with a scheme is only ever a URL, as `parse_email` is loose: it takes `mailto:a@b.org`.
        """
        if not isinstance(value, str):
            return value
        text = value.strip()
        if not text:
            return None
        # The errors don't repeat the value, as it may hold a password.
        try:
            contact = HttpUrl(text) if IRI_SCHEME.match(text) else parse_email(text)
        except ValueError:  # pydantic's `ValidationError` is one
            raise ValueError("must be an email address, or a URL that starts with http:// or https://") from None
        if isinstance(contact, HttpUrl) and (contact.username or contact.password):
            raise ValueError("must be a URL without a username or password, as everyone can see it")
        return contact

    # After the validators above: pydantic runs a field's validators in the order they're defined, so this sees the
    # normalized values, and e.g. "EN" and "en" count as duplicates.
    @field_validator(
        "name_properties",
        "id_properties",
        "low_confidence_name_properties",
        "link_name_properties",
        "blocked_link_name_properties",
        "link_entity_types",
        "materialize_properties",
        "language_ranking",
        "seed_admins",
    )
    @classmethod
    def check_unique(cls, value: list[str]) -> list[str]:
        """Reject duplicate entries."""
        return confirm_unique(value)

    @field_validator("auth_disabled")
    @classmethod
    def check_auth(cls, value: bool, info: ValidationInfo) -> bool:
        """Require the OIDC settings and seed admins unless authentication is disabled (O-6, O-7)."""
        # A field validator, not a model validator: its error shows only this field's value, never the client secret.
        # The fields it checks are declared earlier, so they're validated first; one that failed is absent from
        # info.data and has its own error already.
        if not value:
            required = ("oidc_client_id", "oidc_client_secret", "seed_admins")
            missing = [field.upper() for field in required if field in info.data and not info.data[field]]
            if missing:
                raise ValueError(f"{', '.join(missing)} required unless AUTH_DISABLED is true")
        return value


def load_settings() -> Settings:
    """Read and validate the settings at startup, warning of those a deployment shouldn't be left with.

    Raises:
        pydantic.ValidationError: A setting is missing or invalid.
    """
    settings = Settings()
    if settings.auth_disabled:
        logger.warning("AUTH_DISABLED is true: authentication is OFF. Never use this setting in production.")
    elif settings.access_contact is None:
        logger.warning(
            "ACCESS_CONTACT is unset: the API access page doesn't tell visitors how to contact an admin for access. "
            "Set it to an email address or a URL, which everyone can see."
        )
    if settings.sandbox_socket is None:
        logger.warning(
            "SANDBOX_SOCKET is unset: ROBOT and the OFN lister run without a sandbox. Don't run like this in "
            "production, where a crafted import could make them read the app's files or reach its network."
        )
    return settings
