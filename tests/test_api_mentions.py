"""Tests for the JSON API's route that finds the entities a text mentions (P-90, `browl.api_mentions`)."""

import json
import sqlite3
import threading
from collections.abc import Collection, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx2
import pytest

import browl.api_mentions
from browl.accounts import AccountStore
from browl.api import MAX_ESCAPED_CHAR_BYTES, MENTIONS_OPTIONS_BYTES
from browl.api_mentions import MAX_VALUE_CHARS
from browl.api_models import MAX_BAD_PARAMETERS
from browl.api_tokens import TokenStore
from browl.enums import EntityType, JobStage, TokenType
from browl.jobs import STATE_DB
from browl.links import EntityLink
from browl.mentions import MAX_ENTITIES
from browl.precache.values import OBO_IN_OWL
from browl.prose import UNQUEUED_CHARS
from browl.rdf import IRI, RDFS
from tests.helpers import AUTH_ON, TestClient, derived_stage, make_app, until_sync

pytestmark = pytest.mark.usefixtures("data_dir")

URL = "/_browl/api/v1/mentions"
SEED = "seed@example.org"
NS = "http://example.org/"
LABEL = f"{RDFS}label"
EXACT = f"{OBO_IN_OWL}hasExactSynonym"
RELATED = f"{OBO_IN_OWL}hasRelatedSynonym"
ACRONYM = f"{NS}acronym"
"""A sub-property of the exact synonyms."""
CLASS = EntityType.CLASS
BOLD = "\U0001d400\U0001d401\U0001d402"
"""Three letters outside the Basic Multilingual Plane."""

EMPTY: Mapping[str, object] = {
    "mentions": [],
    "matches": [],
    "entities": {},
    "units": "code-points",
    "next_offset": None,
}
"""The response for a text with no mentions."""
JSON = {"Content-Type": "application/json"}

type Value = tuple[str, str, str, str | None]  # entity's IRI, property, value, language

VALUES: Sequence[Value] = [
    (f"{NS}Heart_1", LABEL, "heart", "en"),
    (f"{NS}Lung", LABEL, "Lung", "en"),
    (f"{NS}LeftLung", LABEL, "left lung", "en"),
    (f"{NS}TCell", LABEL, "T cell", "en"),
    (f"{NS}TLymphocyte", EXACT, "T-cell", None),
    (f"{NS}Cafe", LABEL, "café", None),
    (f"{NS}Bold", LABEL, BOLD, None),
    (f"{NS}Pun", LABEL, "punned", None),
    (f"{NS}Old", LABEL, "old thing", None),
    (f"{NS}Main", LABEL, "main", "fr"),
    (f"{NS}Failure", RELATED, "broken heart", None),
    (f"{NS}Failure", ACRONYM, "HFX", None),
    (f"{NS}With", LABEL, "with", None),
    (f"{NS}contains", LABEL, "contains", None),
]
ONTOLOGY = f"{NS}onto"
ENTITIES = [
    *((iri, CLASS) for iri in dict.fromkeys(iri for iri, *_ in VALUES) if iri != f"{NS}contains"),
    (f"{NS}Pun", EntityType.NAMED_INDIVIDUAL),
    (f"{NS}contains", EntityType.OBJECT_PROPERTY),
    (ACRONYM, EntityType.ANNOTATION_PROPERTY),
]


def load(client: TestClient, values: Sequence[Value] = VALUES) -> None:
    """Load an ontology with the values, and `ENTITIES`."""
    start_load(client, values)
    client.call(client.app.state.jobs.wait)


def start_load(client: TestClient, values: Sequence[Value]) -> None:
    """Start to load an ontology with the values, and `ENTITIES`."""
    known = {ONTOLOGY, *(iri for iri, _ in ENTITIES)}
    listed = [*ENTITIES, *((iri, CLASS) for iri in dict.fromkeys(iri for iri, *_ in values) if iri not in known)]
    names = {iri: (value, f"ex:{iri.removeprefix(NS)}") for iri, property_, value, _ in values if property_ == LABEL}
    stage = derived_stage(
        listed,
        ONTOLOGY,
        "The Onto",
        names=names,
        annotation_values=values,
        sub_properties=[(ACRONYM, EXACT)],
        deprecated=[f"{NS}Old"],
    )
    jobs = client.app.state.jobs
    jobs.register(JobStage.PRE_CACHING, stage)
    client.call(jobs.start)


@pytest.fixture
def settings() -> Mapping[str, object]:
    """Return the app's settings, which a test can parametrize."""
    return {}


@pytest.fixture
def client(settings: Mapping[str, object]) -> Iterator[TestClient]:
    """Yield a client of an app with `VALUES` loaded."""
    with TestClient(make_app(settings=settings)) as test_client:
        load(test_client)
        yield test_client


def find(client: TestClient, text: str, **options: Any) -> Any:
    """Return the route's response for a text."""
    response = client.post(URL, json={"text": text, **options})
    assert response.status_code == 200, response.text
    assert response.headers["Content-Type"] == "application/json"
    return response.json()


def found(client: TestClient, text: str, **options: Any) -> list[tuple[str, list[str]]]:
    """Return each mention's text, and its entities' IRIs, `NS` left out."""
    body = find(client, text, **options)
    return [
        (
            text[each["offset"] : each["offset"] + each["length"]],
            [iri.removeprefix(NS) for iri in body["matches"][each["match"]]["entities"]],
        )
        for each in body["mentions"]
    ]


def refused(client: TestClient, status: int, **body: Any) -> Any:
    """Return the detail of a refused request, checking its status."""
    response = client.post(URL, json=body)
    assert response.status_code == status, response.text
    return response.json()["detail"]


def test_response(client: TestClient) -> None:
    """Check a whole response: a repeated mention's match is given once, with its entity and name."""
    assert find(client, "A Heart, ex:Heart_1 or heart.") == {
        "mentions": [
            {"offset": 2, "length": 5, "match": 0},
            {"offset": 9, "length": 10, "match": 1},
            {"offset": 23, "length": 5, "match": 0},
        ],
        "matches": [
            {
                "matched_by": "name",
                "entities": [f"{NS}Heart_1"],
                "more_entities": False,
                "names": [
                    {
                        "entity": f"{NS}Heart_1",
                        "value": "heart",
                        "value_truncated": False,
                        "property": LABEL,
                        "language": "en",
                        "confidence": "exact",
                        "stop_word": False,
                    }
                ],
            },
            {"matched_by": "curie", "entities": [f"{NS}Heart_1"], "more_entities": False, "names": []},
        ],
        "entities": {
            f"{NS}Heart_1": {
                "name": "heart",
                "href": "/Heart_1",
                "deprecated": False,
                "curie": "ex:Heart_1",
                "types": ["class"],
            }
        },
        "units": "code-points",
        "next_offset": None,
    }
    assert find(client, "", units="utf-16") == {**EMPTY, "units": "utf-16"}


def test_same_ids(client: TestClient) -> None:
    """Check how each spelling of an ID matches, and that those that match alike share one match."""
    body = find(client, f"ex:Heart_1 Heart_1 {NS}Heart_1 EX:HEART_1 ex:heart_1")
    assert [each["match"] for each in body["mentions"]] == [0, 1, 2, 1, 1]
    assert [each["matched_by"] for each in body["matches"]] == ["curie", "id", "iri"]


def test_several_entities(client: TestClient) -> None:
    """Check that an ambiguous mention gives each entity, with its own name, and a punned IRI once, with its types."""
    body = find(client, "T cell punned")
    several, pun = body["matches"]
    assert several["entities"] == [f"{NS}TCell", f"{NS}TLymphocyte"]
    assert [(name["entity"], name["value"], name["property"]) for name in several["names"]] == [
        (f"{NS}TCell", "T cell", LABEL),
        (f"{NS}TLymphocyte", "T-cell", EXACT),
    ]
    assert (pun["entities"], len(pun["names"])) == ([f"{NS}Pun"], 1)
    assert sorted(body["entities"][f"{NS}Pun"]["types"]) == ["class", "named-individual"]
    of_class = find(client, "punned", type=["class"])
    assert [match["entities"] for match in of_class["matches"]] == [[f"{NS}Pun"]]
    assert of_class["entities"][f"{NS}Pun"]["types"] == body["entities"][f"{NS}Pun"]["types"]  # not only that asked for


@pytest.mark.parametrize("units", ["code-points", "utf-16"])
def test_spans(client: TestClient, units: str) -> None:
    """Check that the spans mark up the text as sent, in either unit, whatever its characters, repeats included."""
    text = f"\U0001f600 cafe\u0301, {BOLD} and Café; \U0001f600\U0001f600 {BOLD} caf\u00e9\nleft\n lung \U0001f600"
    body = find(client, text, units=units)
    encoding, width = {"code-points": ("utf-32-le", 4), "utf-16": ("utf-16-le", 2)}[units]
    data, marked, end = text.encode(encoding), "", 0
    for each in body["mentions"]:
        start, stop = each["offset"] * width, (each["offset"] + each["length"]) * width
        marked += f"{data[end:start].decode(encoding)}[{data[start:stop].decode(encoding)}]"
        end = stop
    marked += data[end:].decode(encoding)
    assert marked == (
        f"\U0001f600 [cafe\u0301], [{BOLD}] and [Café]; \U0001f600\U0001f600 [{BOLD}] [caf\u00e9]\n"
        "[left\n lung] \U0001f600"
    )


def test_choices(client: TestClient) -> None:
    """Check which mentions each option finds."""
    text = "The left lung contains a broken heart, ex:Lung and HFX."
    default = [("left lung", ["LeftLung"]), ("contains", ["contains"]), ("heart", ["Heart_1"]), ("ex:Lung", ["Lung"])]
    acronym = ("HFX", ["Failure"])
    assert found(client, text) == [*default, acronym]
    assert found(client, text, names=False) == [("ex:Lung", ["Lung"])]
    assert found(client, text, type=["class"]) == [default[0], *default[2:], acronym]
    assert found(client, text, type=["object-property"]) == [("contains", ["contains"])]
    low = [*default[:2], ("broken heart", ["Failure"]), default[3], acronym]
    assert found(client, text, low_confidence=True) == low
    # A property's sub-properties count too, and one listed counts whatever its confidence.
    assert found(client, text, property=[EXACT]) == [default[3], acronym]
    assert found(client, text, property=[RELATED]) == [("broken heart", ["Failure"]), default[3]]
    assert found(client, text, property=[EXACT, LABEL]) == [*default, acronym]
    # Low-confidence names aren't added to those of the properties listed.
    assert found(client, text, property=[LABEL], low_confidence=True) == default


def test_ontology(client: TestClient) -> None:
    """Check that the ontology itself is found only if asked for, as its annotations are often mistaken for names."""
    load(client, [*VALUES, (ONTOLOGY, EXACT, "GO", None)])
    assert found(client, f"GO {ONTOLOGY} heart") == [("heart", ["Heart_1"])]
    assert found(client, f"GO {ONTOLOGY}", type=["ontology"]) == [("GO", ["onto"]), (ONTOLOGY, ["onto"])]


def test_confidence_and_stop_words(client: TestClient) -> None:
    """Check that each name says its confidence, and whether it's only stop words."""
    body = find(client, "with a broken heart", low_confidence=True)
    names = [name for match in body["matches"] for name in match["names"]]
    assert [(name["value"], name["confidence"], name["stop_word"]) for name in names] == [
        ("with", "exact", True),
        ("broken heart", "low", False),
    ]


def test_language(client: TestClient) -> None:
    """Check that names in another language than the text's aren't found, whatever the case of its tag."""
    assert found(client, "main") == found(client, "main", language="FR-ca") == [("main", ["Main"])]
    assert found(client, "main", language="en") == []


def test_deprecated(client: TestClient) -> None:
    """Check that a deprecated entity is found and marked, or if left out, still hides names within its own."""
    load(client, [*VALUES, (f"{NS}Thing", LABEL, "thing", None)])
    body = find(client, "old thing")
    assert body["entities"].keys() == {f"{NS}Old"}
    assert body["entities"][f"{NS}Old"]["deprecated"] is True
    assert found(client, "old thing, thing", deprecated=False) == [("thing", ["Thing"])]


def test_stop_words_left_out(client: TestClient) -> None:
    """Check that names of only stop words can be left out, and then hide nothing that overlaps them."""
    load(client, [*VALUES, (f"{NS}WithThe", LABEL, "with the", None), (f"{NS}TheLung", LABEL, "the lung", None)])
    assert found(client, "with the lung") == [("with the", ["WithThe"]), ("lung", ["Lung"])]
    assert found(client, "with the lung", stop_words=False) == [("the lung", ["TheLung"])]


@pytest.mark.parametrize(
    ("settings", "expected", "with_low"),
    [
        ({"LINK_NAME_PROPERTIES": [EXACT]}, ["HFX"], ["HFX", "broken heart"]),
        ({"BLOCKED_LINK_NAME_PROPERTIES": [LABEL, RELATED]}, ["HFX"], ["HFX"]),
        ({"LINK_NAMES": False, "LINK_ENTITY_TYPES": []}, ["HFX", "heart"], ["HFX", "broken heart"]),
    ],
    ids=["listed", "blocked", "pages' other settings"],
)
def test_link_settings(client: TestClient, expected: list[str], with_low: list[str]) -> None:
    """Check that names count by default if pages would link by their property; no other setting for links matters."""
    text = "HFX broken heart"
    assert [mention for mention, _ in found(client, text)] == expected
    assert [mention for mention, _ in found(client, text, low_confidence=True)] == with_low


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({}, ["body", "text"]),
        ({"text": "x", "types": ["class"]}, ["body", "types"]),
        ({"text": "x", "type": ["thing"]}, ["body", "type", 0]),
        ({"text": "x", "type": []}, ["body", "type"]),
        ({"text": "x", "type": [0] * 100_000}, ["body", "type"]),
        ({"text": "x", "property": []}, ["body", "property"]),
        ({"text": "x", "property": ["a b"]}, ["body", "property", 0]),
        ({"text": "x", "language": "en_US"}, ["body", "language"]),
        ({"text": "x", "units": "bytes"}, ["body", "units"]),
        ({"text": "x", "names": False, "low_confidence": True}, ["body"]),
        ({"text": "x", "names": False, "property": [LABEL]}, ["body"]),
        ({"text": "\ud800"}, ["body", "text"]),
    ],
)
def test_bad_parameters(client: TestClient, body: dict[str, object], field: list[object]) -> None:
    """Check that a bad or unknown field gets 400, saying which."""
    response = client.post(URL, content=json.dumps(body), headers=JSON)
    assert response.status_code == 400
    assert [each["loc"] for each in response.json()["detail"]] == [field]
    assert len(response.content) < 1_000


def test_many_bad_parameters(client: TestClient) -> None:
    """Check that only the first of many errors are given, so that a request can't get a far larger response."""
    detail = refused(client, 400, text="x", **{f"field{number}": 0 for number in range(10_000)})
    assert [each["loc"] for each in detail] == [["body", f"field{number}"] for number in range(MAX_BAD_PARAMETERS)]


def test_property_without_names(client: TestClient) -> None:
    """Check that a property with no names to find is refused, by name, rather than finding nothing."""
    detail = refused(client, 400, text="heart", property=[LABEL, f"{NS}nothing"])
    assert f"{NS}nothing" in detail and LABEL not in detail
    long = f"{NS}{'x' * 10_000}"
    detail = refused(client, 400, text="heart", property=[long, f"{NS}nothing"])
    assert f"{NS}xxx" in detail and f"{NS}nothing" in detail and len(detail) < 1_000


@pytest.mark.parametrize("settings", [{"MENTIONS_MAX_CHARS": 20}])
def test_text_limit(client: TestClient) -> None:
    """Check that a text at the limit is accepted, and a longer one gets 413."""
    assert find(client, "\U0001f600" * 20) == EMPTY
    detail = refused(client, 413, text="x" * 21)
    assert "21 characters" in detail and "20" in detail


@pytest.mark.parametrize("settings", [{"MENTIONS_MAX_CHARS": 20_000}])
def test_escaped_text(client: TestClient) -> None:
    """Check that a text at the limit is accepted however its JSON is escaped, and whatever the limit is."""
    escaped = json.dumps({"text": "\U0001f600" * 20_000})
    assert len(escaped) > 20_000 * MAX_ESCAPED_CHAR_BYTES
    assert client.post(URL, content=escaped, headers=JSON).status_code == 200


@pytest.mark.parametrize("settings", [{"MENTIONS_MAX_CHARS": 20}])
def test_body_limit(client: TestClient) -> None:
    """Check that a body over the limit gets 413, though its text isn't too long."""
    limit = 20 * MAX_ESCAPED_CHAR_BYTES + MENTIONS_OPTIONS_BYTES
    body = b'{"text": "x"}'
    assert client.post(URL, content=body.ljust(limit), headers=JSON).status_code == 200
    assert client.post(URL, content=body.ljust(limit + 1), headers=JSON).status_code == 413


def test_long_name(client: TestClient) -> None:
    """Check that a name of the most characters given is given whole, and one longer is cut."""
    # Combining marks aren't in a name's key, so it can be this long.
    marked = [word.ljust(MAX_VALUE_CHARS + more, "\u0301") for word, more in (("whole", 0), ("longer", 1))]
    load(client, [*VALUES, *((f"{NS}Named{number}", LABEL, name, None) for number, name in enumerate(marked))])
    names = [match["names"][0] for match in find(client, "whole longer")["matches"]]
    assert [(name["value"], name["value_truncated"]) for name in names] == [
        (marked[0], False),
        (f"{marked[1][: MAX_VALUE_CHARS - 1]}…", True),
    ]


def test_response_limit(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a text of the most and longest names gets a response within the limit, and the rest when resent.

    The names are of many entities each, and longer than what's given of one.
    """
    long = "\u00e9" + "\u0301" * MAX_VALUE_CHARS  # combining marks aren't in the name's key, so it can be longer
    names = [f"name{number} {long}" for number in range(6)]
    owners = [f"{NS}Owner{number}" for number in range(MAX_ENTITIES + 1)]
    load(client, [*VALUES, *((iri, LABEL, name, None) for name in names for iri in owners)])
    text = "\U0001f600 " + " ".join(f"name{number} e" for number in range(6)) + " heart"
    whole = find(client, text, units="utf-16")
    assert [len(match["entities"]) for match in whole["matches"]] == [MAX_ENTITIES] * 6 + [1]
    assert all(match["more_entities"] for match in whole["matches"][:6])
    value = whole["matches"][0]["names"][0]
    assert (len(value["value"]), value["value"][-1], value["value_truncated"]) == (MAX_VALUE_CHARS, "…", True)

    limit = len(client.post(URL, json={"text": text}).content) // 3
    monkeypatch.setattr(browl.api_mentions, "MAX_RESPONSE_BYTES", limit)
    data, offset, given, requests = text.encode("utf-16-le"), 0, [], 0
    while True:
        response = client.post(URL, json={"text": data[offset * 2 :].decode("utf-16-le"), "units": "utf-16"})
        assert len(response.content) <= limit
        body = response.json()
        requests += 1
        given += [
            (offset + each["offset"], each["length"], body["matches"][each["match"]]) for each in body["mentions"]
        ]
        assert {iri for match in body["matches"] for iri in match["entities"]} == body["entities"].keys()
        if body["next_offset"] is None:
            break
        assert body["next_offset"] > 0
        offset += body["next_offset"]
    assert requests > 2
    assert given == [(each["offset"], each["length"], whole["matches"][each["match"]]) for each in whole["mentions"]]


def test_too_large_alone(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a mention too large to give alone is left out, and said to be where the text starts."""
    monkeypatch.setattr(browl.api_mentions, "MAX_RESPONSE_BYTES", 300)
    assert find(client, "heart") == {**EMPTY, "next_offset": 0}


@pytest.mark.parametrize("units", ["code-points", "utf-16"])
def test_repeats_limit(client: TestClient, monkeypatch: pytest.MonkeyPatch, units: str) -> None:
    """Check that the mentions themselves count toward the response's limit, which it fills and never exceeds."""
    text = "heart " * 200
    for limit in range(1_000, 1_100):  # so that one just over the limit is tried
        monkeypatch.setattr(browl.api_mentions, "MAX_RESPONSE_BYTES", limit)
        response = client.post(URL, json={"text": text, "units": units})
        body = response.json()
        assert limit - 100 < len(response.content) <= limit
        assert body["next_offset"] == 6 * len(body["mentions"]) > 0


def test_entities_read_ahead(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that entities are read several at a time, each once, and few more than fit in the response."""
    names = [f"{word} thing" for word in ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine")]
    load(client, [*VALUES, *((f"{NS}{name.title().replace(' ', '')}", LABEL, name, None) for name in names)])
    text = "; ".join([*names, *names])
    expected = find(client, text)
    assert len(expected["entities"]) == 9
    reads: list[int] = []
    real = browl.api_mentions.read_entity_links

    def noted(connection: sqlite3.Connection, iris: Collection[IRI], prefix: str, root: str) -> dict[IRI, EntityLink]:
        reads.append(len(iris))
        return real(connection, iris, prefix, root)

    monkeypatch.setattr(browl.api_mentions, "read_entity_links", noted)
    monkeypatch.setattr(browl.api_mentions, "READ_AHEAD", 4)
    assert find(client, text) == expected
    assert reads == [4, 4, 1]
    reads.clear()
    monkeypatch.setattr(browl.api_mentions, "MAX_RESPONSE_BYTES", 1_000)
    assert 0 < len(find(client, text)["entities"]) < 4
    assert reads == [4]


LONG = "heart ".ljust(UNQUEUED_CHARS + 1, ".")
"""A text that waits for its turn."""


@contextmanager
def held(client: TestClient) -> Iterator[anyio.CapacityLimiter]:
    """Hold every turn to look up a long text for the duration, and yield what gives them."""
    limiter: anyio.CapacityLimiter = client.app.state.api_mention_lookups
    holders = [object() for _ in range(int(limiter.total_tokens))]

    async def hold() -> None:
        for holder in holders:
            await limiter.acquire_on_behalf_of(holder)

    async def let_go() -> None:
        for holder in holders:
            limiter.release_on_behalf_of(holder)

    client.call(hold)
    try:
        yield limiter
    finally:
        client.call(let_go)


def start(client: TestClient, text: str) -> Future[httpx2.Response]:
    """Send a text while the test goes on, and return the future response."""

    async def post() -> httpx2.Response:
        transport = httpx2.ASGITransport(app=client.app)
        async with httpx2.AsyncClient(transport=transport, base_url=str(client.base_url)) as other:
            return await other.post(URL, json={"text": text})

    return client.start_task_soon(post)


def test_busy(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that a long text that waits too long for its turn gets 503, while a short one doesn't wait."""
    monkeypatch.setattr(browl.api_mentions, "LOOKUP_WAIT_S", 0)
    with held(client) as limiter:
        response = client.post(URL, json={"text": LONG})
        assert (response.status_code, response.headers["Retry-After"]) == (503, "0")
        assert "busy" in response.json()["detail"]
        assert found(client, LONG[:-1]) == [("heart", ["Heart_1"])]
    monkeypatch.undo()
    assert found(client, LONG) == [("heart", ["Heart_1"])]
    refused(client, 400, text=LONG, property=[f"{NS}nothing"])
    assert limiter.statistics().borrowed_tokens == 0  # given back after an error too


def test_too_many_waiting(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that when enough long texts wait already, another gets 503 without waiting, and the others are served."""
    monkeypatch.setattr(browl.api_mentions, "MAX_WAITING", 2)
    with held(client) as limiter:
        waiting = [start(client, LONG) for _ in range(2)]
        until_sync(lambda: limiter.statistics().tasks_waiting == 2, "two texts to wait")
        refused_ = start(client, LONG)
        until_sync(lambda: refused_.done() or limiter.statistics().tasks_waiting > 2, "the third to be answered")
        assert limiter.statistics().tasks_waiting == 2
        response = refused_.result()
        assert (response.status_code, response.headers["Retry-After"]) == (503, str(browl.api_mentions.LOOKUP_WAIT_S))
    assert [each.result().status_code for each in waiting] == [200, 200]


def test_waited(client: TestClient) -> None:
    """Check that a long text that waited is looked up in the ontology that's served by then."""
    with held(client) as limiter:
        waiting = start(client, LONG)
        until_sync(lambda: limiter.statistics().tasks_waiting == 1, "the text to wait")
        # Not until the load ends, as it waits for the requests in progress.
        start_load(client, [(f"{NS}NewHeart", LABEL, "heart", None)])
        until_sync(lambda: found(client, "heart") == [("heart", ["NewHeart"])], "the new ontology to be served")
    response = waiting.result()
    assert response.status_code == 200
    assert response.json()["entities"].keys() == {f"{NS}NewHeart"}
    client.call(client.app.state.jobs.wait)


def test_others_served(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that other requests are served while a long text is looked up, but a second long one waits."""
    started, finish = threading.Event(), threading.Event()
    real = browl.api_mentions.find

    def slow(*args: Any) -> bytes:
        started.set()
        assert finish.wait(30)
        return real(*args)

    monkeypatch.setattr(browl.api_mentions, "find", slow)
    limiter: anyio.CapacityLimiter = client.app.state.api_mention_lookups
    long = [start(client, LONG) for _ in range(2)]
    try:
        until_sync(started.is_set, "the lookup to start")
        until_sync(lambda: limiter.statistics().tasks_waiting == 1, "the second text to wait")
        assert client.get("/_browl/api/v1/entity", params={"iri": f"{NS}Lung"}).status_code == 200
    finally:
        finish.set()
    assert [each.result().status_code for each in long] == [200, 200]


@pytest.mark.parametrize("settings", [AUTH_ON])
def test_access(client: TestClient, data_dir: Path) -> None:
    """Check that it needs a token, and that a read-only one will do, though it's a POST."""
    assert client.post(URL, json={"text": "heart"}).status_code == 401
    store = TokenStore(AccountStore(data_dir / STATE_DB, [SEED]))
    token, _ = store.create(SEED, "laptop", TokenType.READ_ONLY, datetime.now(UTC))
    response = client.post(URL, json={"text": "heart"}, headers={"Authorization": f"Bearer {token}"})
    assert (response.status_code, len(response.json()["mentions"])) == (200, 1)


@pytest.mark.parametrize("settings", [AUTH_ON])
def test_cors(client: TestClient) -> None:
    """Check that another site's page may POST a text, in JSON, with a token, but still not POST to an admin route."""
    preflight = {
        "Origin": "https://elsewhere.example",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization, content-type",
    }
    response = client.options(URL, headers=preflight)
    assert (response.status_code, response.headers["Access-Control-Allow-Origin"]) == (200, "*")
    assert response.headers["Access-Control-Allow-Methods"] == "POST"
    assert client.options("/_browl/api/v1/users", headers=preflight).status_code == 400
    for method in ("PUT", "DELETE"):
        refused = client.options(URL, headers=preflight | {"Access-Control-Request-Method": method})
        assert refused.status_code == 400
    response = client.post(URL, json={"text": "x"}, headers={"Origin": "https://elsewhere.example"})
    assert (response.status_code, response.headers["Access-Control-Allow-Origin"]) == (401, "*")
    assert response.headers["Access-Control-Expose-Headers"] == "Retry-After"


@pytest.mark.parametrize("settings", [AUTH_ON])
def test_root_path(client: TestClient, data_dir: Path) -> None:
    """Check that under a root path, another site's page may still POST, and links have the root."""
    token, _ = TokenStore(AccountStore(data_dir / STATE_DB, [SEED])).create(
        SEED, "laptop", TokenType.READ_ONLY, datetime.now(UTC)
    )
    with TestClient(client.app, root_path="/site") as rooted:
        preflight = {"Origin": "https://elsewhere.example", "Access-Control-Request-Method": "POST"}
        assert rooted.options(f"/site{URL}", headers=preflight).status_code == 200
        response = rooted.post(f"/site{URL}", json={"text": "heart"}, headers={"Authorization": f"Bearer {token}"})
        assert response.json()["entities"][f"{NS}Heart_1"]["href"] == "/site/Heart_1"


def test_not_available() -> None:
    """Check that with no ontology loaded, it gets the API's 503."""
    with TestClient(make_app()) as client:
        assert refused(client, 503, text="heart") == "No ontology is available."
