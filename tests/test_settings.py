"""Tests for the settings module."""

import logging
import re
from pathlib import Path

import pytest
from pydantic import HttpUrl, ValidationError

import browl.settings
from browl.enums import EntityType
from browl.settings import UNTAGGED, Settings, confirm_unique, default_search_workers, load_settings

AUTH = {
    "OIDC_CLIENT_ID": "client-id",
    "OIDC_CLIENT_SECRET": "client-secret",
    "SEED_ADMINS": '["Admin@Example.org"]',
}

INVALID_TAG = "language tags browl doesn't support, or whose language isn't registered with IANA"
DUPLICATES = "duplicate entries"
HEAP_SIZE = "must be a size in -Xmx syntax"
PREFIX_RULE = "must start with '_' and be one path segment"
CONTACT_PUBLIC = "must be a URL without a username or password, as everyone can see it$"
CONTACT_RULE = "must be an email address, or a URL that starts with http:// or https://"
NOT_EMAIL = "not email addresses"

DEFAULTS = [
    ("reserved_prefix", "_browl"),
    ("name_properties", ["rdfs:label"]),
    ("id_properties", ["oboInOwl:id"]),
    (
        "low_confidence_name_properties",
        ["oboInOwl:hasBroadSynonym", "oboInOwl:hasNarrowSynonym", "oboInOwl:hasRelatedSynonym"],
    ),
    ("link_names", True),
    ("link_name_properties", []),
    ("blocked_link_name_properties", []),
    ("link_stop_words", True),
    (
        "link_entity_types",
        [
            EntityType.CLASS,
            EntityType.OBJECT_PROPERTY,
            EntityType.DATA_PROPERTY,
            EntityType.ANNOTATION_PROPERTY,
            EntityType.NAMED_INDIVIDUAL,
        ],
    ),
    ("link_deprecated", False),
    ("language_ranking", ["en", UNTAGGED]),
    ("extra_prefixes", {}),
    ("page_cache_size", 2000),
    ("page_cache_max_mb", 64),
    ("reasoner_timeout_s", 3600),
    ("reasoner_max_heap", "8g"),
    ("conversion_timeout_s", 600),
    ("conversion_max_heap", "6g"),
    ("pre_caching_timeout_s", 3600),
    ("materialize_properties", []),
    ("render_workers", 3),
    ("render_wait_s", 1.0),
    ("render_deadline_s", 3.0),
    ("render_max_bytes", 4_000_000),
    ("rdf_max_bytes", 8_000_000),
    ("mentions_max_chars", 100_000),
    ("render_worker_heap", "64m"),
    ("render_worker_max_rss", "300m"),
    ("search_workers", default_search_workers()),
    ("search_wait_s", 5.0),
    ("search_deadline_s", 15.0),
    ("fuseki_url", HttpUrl("http://fuseki:3030")),
    ("robot_jar", Path("/opt/robot/robot.jar")),
    ("jena_home", Path("/opt/jena")),
    ("fuseki_base", Path("/fuseki")),
    ("data_dir", Path("/data")),
    ("max_upload_bytes", 20 * 10**9),
    ("max_download_streams", 32),
    ("sandbox_socket", None),
    ("oidc_client_id", None),
    ("oidc_client_secret", None),
    ("seed_admins", []),
    ("access_contact", None),
    ("auth_disabled", False),
]
"""Every setting with a default (all but BASE_URL), and the default."""


@pytest.mark.parametrize(
    ("values", "duplicates"),
    [
        ([], None),
        (["a"], None),
        (["a", "b", "c"], None),
        (["a", "A"], None),
        (["a", "a"], "a"),
        (["a", "b", "a", "a", "c", "b"], "a, b"),
        (["a", "b", "b", "a"], "b, a"),
    ],
)
def test_confirm_unique(values: list[str], duplicates: str | None) -> None:
    """Check that confirm_unique returns a list without duplicates and otherwise names each duplicate once."""
    if duplicates is None:
        assert confirm_unique(values) is values
    else:
        with pytest.raises(ValueError, match=f"^duplicate entries: {duplicates}$"):
            confirm_unique(values)


@pytest.fixture
def settings_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Provide only the required settings, ignoring any the developer has set."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BASE_URL", "https://example.org/onto")
    for name, value in AUTH.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def settings_with(settings_env: pytest.MonkeyPatch, **values: str) -> Settings:
    """Load the settings after setting the given environment variables."""
    for name, value in values.items():
        settings_env.setenv(name, value)
    return load_settings()


def test_every_default_is_tested() -> None:
    """Check that DEFAULTS lists every setting except the required BASE_URL."""
    assert {name for name, _ in DEFAULTS} == set(Settings.model_fields) - {"base_url"}


@pytest.mark.parametrize(("cpus", "workers"), [(1, 1), (2, 1), (3, 2), (4, 3), (12, 3)])
def test_default_search_workers(settings_env: pytest.MonkeyPatch, cpus: int, workers: int) -> None:
    """Check that there's one search worker fewer than the CPUs the process may use, from 1 to 3."""
    settings_env.setattr(browl.settings.sys, "platform", "linux")
    settings_env.setattr(browl.settings.os, "sched_getaffinity", lambda pid: set(range(cpus)), raising=False)
    assert load_settings().search_workers == workers


@pytest.mark.parametrize(("attribute", "default"), DEFAULTS)
def test_default(settings_env: pytest.MonkeyPatch, attribute: str, default: object) -> None:
    """Check that an unset setting gets its documented default."""
    if attribute.upper() in AUTH:  # the fixture sets these; they're optional only with authentication off
        for name in AUTH:
            settings_env.delenv(name)
        settings_env.setenv("AUTH_DISABLED", "true")
    assert getattr(load_settings(), attribute) == default


def test_base_url_is_required(settings_env: pytest.MonkeyPatch) -> None:
    """Check that BASE_URL is required."""
    settings_env.delenv("BASE_URL")
    with pytest.raises(ValidationError, match="BASE_URL"):
        load_settings()


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("BASE_URL", "https://example.org", HttpUrl("https://example.org/")),
        ("BASE_URL", "HTTPS://Example.ORG:443/onto/", HttpUrl("https://example.org/onto/")),
        ("BASE_URL", "https://bücher.example/onto/Bär", HttpUrl("https://xn--bcher-kva.example/onto/B%C3%A4r")),
        ("RESERVED_PREFIX", "_x", "_x"),
        ("RESERVED_PREFIX", "_a.b~c-d_e", "_a.b~c-d_e"),
        ("LANGUAGE_RANKING", '["en", "fr"]', ["en", "fr", UNTAGGED]),
        ("LANGUAGE_RANKING", '["EN-gb"]', ["en-gb", UNTAGGED]),
        ("LANGUAGE_RANKING", '["zh-Hant-TW", "iw"]', ["zh-hant-tw", "iw", UNTAGGED]),
        ("LANGUAGE_RANKING", '["none", "en"]', [UNTAGGED, "en"]),
        ("LANGUAGE_RANKING", "[]", [UNTAGGED]),
        (
            "NAME_PROPERTIES",
            '["skos:prefLabel", "http://www.w3.org/2000/01/rdf-schema#label"]',
            ["skos:prefLabel", "http://www.w3.org/2000/01/rdf-schema#label"],
        ),
        ("ID_PROPERTIES", '["ex:RadLexID"]', ["ex:RadLexID"]),
        ("ID_PROPERTIES", "[]", []),
        ("LOW_CONFIDENCE_NAME_PROPERTIES", "[]", []),
        ("LINK_ENTITY_TYPES", '["class", "named_individual"]', [EntityType.CLASS, EntityType.NAMED_INDIVIDUAL]),
        ("LINK_ENTITY_TYPES", "[]", []),
        ("LINK_NAMES", "false", False),
        ("EXTRA_PREFIXES", '{"ex": "http://example.org/", "": "urn:x:"}', {"ex": "http://example.org/", "": "urn:x:"}),
        ("SEED_ADMINS", '["Admin@Example.org"]', ["admin@example.org"]),
        ("SEED_ADMINS", '[" J.Doe@Gmail.com", "j.doe@example.org"]', ["j.doe@gmail.com", "j.doe@example.org"]),
        ("ACCESS_CONTACT", "", None),
        ("ACCESS_CONTACT", " ", None),
        ("ACCESS_CONTACT", " API-Help@Example.org ", "api-help@example.org"),
        ("ACCESS_CONTACT", "https://example.org/ask?to=a@b.org", HttpUrl("https://example.org/ask?to=a@b.org")),
        ("ACCESS_CONTACT", "HTTP://example.org/ask", HttpUrl("http://example.org/ask")),
        (
            "MATERIALIZE_PROPERTIES",
            '["http://purl.obolibrary.org/obo/BFO_0000050", "obo:BFO_0000051"]',
            ["http://purl.obolibrary.org/obo/BFO_0000050", "obo:BFO_0000051"],
        ),
    ],
)
def test_valid_setting_is_stored(settings_env: pytest.MonkeyPatch, name: str, value: str, expected: object) -> None:
    """Check that a valid value is accepted and stored as `expected`: normalized, lowercased or parsed from JSON."""
    assert getattr(settings_with(settings_env, **{name: value}), name.lower()) == expected


@pytest.mark.parametrize("missing", list(AUTH))
def test_auth_settings_required(settings_env: pytest.MonkeyPatch, missing: str) -> None:
    """Check that each OIDC setting and SEED_ADMINS is required while authentication is on (O-6)."""
    settings_env.delenv(missing)
    with pytest.raises(ValidationError, match=f"{missing}.* required unless AUTH_DISABLED"):
        load_settings()


def test_errors_never_show_the_client_secret(settings_env: pytest.MonkeyPatch) -> None:
    """Check that the OIDC client secret doesn't appear in a validation error."""
    settings_env.delenv("OIDC_CLIENT_ID")
    with pytest.raises(ValidationError) as error:
        load_settings()
    assert "client-secret" not in str(error.value)


def test_load_settings_warns_when_auth_disabled(
    settings_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Check that AUTH_DISABLED makes the auth settings optional and logs a warning (O-7)."""
    for name in AUTH:
        settings_env.delenv(name)
    with caplog.at_level(logging.WARNING):
        s = settings_with(settings_env, AUTH_DISABLED="true")
    assert s.auth_disabled is True
    assert "authentication is OFF" in caplog.text
    assert "ACCESS_CONTACT" not in caplog.text  # no one needs access


def test_load_settings_no_warning_with_auth(settings_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Check that nothing is logged when authentication is on, with a sandbox and a contact."""
    with caplog.at_level(logging.WARNING):
        s = settings_with(settings_env, SANDBOX_SOCKET="/run/sandbox/socket", ACCESS_CONTACT="help@example.org")
    assert s.sandbox_socket == Path("/run/sandbox/socket")
    assert caplog.text == ""


@pytest.mark.parametrize("contact", [None, ""])
def test_load_settings_warns_without_contact(
    settings_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, contact: str | None
) -> None:
    """Check that a warning is logged when ACCESS_CONTACT is unset or empty, as visitors have no one to ask (P-75)."""
    if contact is not None:
        settings_env.setenv("ACCESS_CONTACT", contact)
    with caplog.at_level(logging.WARNING):
        assert load_settings().access_contact is None
    assert "ACCESS_CONTACT is unset: the API access page doesn't tell visitors how to contact an admin" in caplog.text


@pytest.mark.parametrize("socket", [None, ""])
def test_load_settings_warns_without_sandbox(
    settings_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, socket: str | None
) -> None:
    """Check that a warning is logged when there's no tool sandbox, SANDBOX_SOCKET unset or empty (P-30)."""
    if socket is not None:
        settings_env.setenv("SANDBOX_SOCKET", socket)
    with caplog.at_level(logging.WARNING):
        assert load_settings().sandbox_socket is None
    assert "SANDBOX_SOCKET is unset: ROBOT and the OFN lister run without a sandbox." in caplog.text


@pytest.mark.parametrize(
    ("variables", "expected"),
    [
        ({"page_cache_size": "7"}, 2000),
        ({"Page_Cache_Size": "7"}, 2000),
        ({"page_cache_size": "7", "PAGE_CACHE_SIZE": "8"}, 8),
    ],
)
def test_only_uppercase_env_names_are_read(
    settings_env: pytest.MonkeyPatch, variables: dict[str, str], expected: int
) -> None:
    """Check that only the all-uppercase variable is read; other casings are ignored."""
    assert settings_with(settings_env, **variables).page_cache_size == expected


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("BASE_URL", "example.org", "relative URL without a base"),
        ("BASE_URL", "ftp://example.org", "scheme should be 'http' or 'https'"),
        ("BASE_URL", "https://", "empty host"),
        ("BASE_URL", "https://ex ample.org", "invalid international domain name"),
        ("BASE_URL", "https://x.org/?a=1", "must not have a query string or fragment"),
        ("BASE_URL", "https://x.org/#a", "must not have a query string or fragment"),
        ("FUSEKI_URL", "fuseki:3030", "scheme should be 'http' or 'https'"),
        ("RESERVED_PREFIX", "browl", PREFIX_RULE),
        ("RESERVED_PREFIX", "_", PREFIX_RULE),
        ("RESERVED_PREFIX", "_a/b", PREFIX_RULE),
        ("RESERVED_PREFIX", "/_browl", PREFIX_RULE),
        ("RESERVED_PREFIX", "_a b", PREFIX_RULE),
        ("RESERVED_PREFIX", "_a%20", PREFIX_RULE),
        ("LANGUAGE_RANKING", '["en", "EN"]', f"{DUPLICATES}: en$"),
        ("LANGUAGE_RANKING", '["en_US"]', f"{INVALID_TAG}: en_us$"),
        ("LANGUAGE_RANKING", '["toolonglanguage"]', f"{INVALID_TAG}: toolonglanguage$"),
        ("LANGUAGE_RANKING", '["xx"]', f"{INVALID_TAG}: xx$"),
        ("LANGUAGE_RANKING", '["en-yue"]', f"{INVALID_TAG}: en-yue$"),
        ("LANGUAGE_RANKING", '["de-1996"]', f"{INVALID_TAG}: de-1996$"),
        ("LANGUAGE_RANKING", '["en-gb-foo"]', f"{INVALID_TAG}: en-gb-foo$"),
        ("LANGUAGE_RANKING", '"en"', "should be a valid list"),
        ("NAME_PROPERTIES", "[]", "at least 1 item"),
        ("NAME_PROPERTIES", '["rdfs:label", "rdfs:label"]', f"{DUPLICATES}: rdfs:label$"),
        ("NAME_PROPERTIES.0", '["ex:a b"]', "not an IRI or a CURIE: 'ex:a b'$"),
        ("NAME_PROPERTIES.0", '["label"]', "not an IRI or a CURIE: 'label'$"),
        ("NAME_PROPERTIES.0", '["http://e.org/x#b#c"]', "not an IRI or a CURIE: 'http://e.org/x#b#c'$"),
        ("ID_PROPERTIES", '["ex:id", "ex:id"]', f"{DUPLICATES}: ex:id$"),
        ("ID_PROPERTIES.0", '["label"]', "not an IRI or a CURIE: 'label'$"),
        ("LOW_CONFIDENCE_NAME_PROPERTIES", '["ex:a", "ex:a"]', f"{DUPLICATES}: ex:a$"),
        ("LINK_NAME_PROPERTIES", '["ex:a", "ex:a"]', f"{DUPLICATES}: ex:a$"),
        ("BLOCKED_LINK_NAME_PROPERTIES", '["ex:a", "ex:a"]', f"{DUPLICATES}: ex:a$"),
        ("LINK_ENTITY_TYPES", '["class", "class"]', f"{DUPLICATES}: class$"),
        ("LINK_ENTITY_TYPES.0", '["property"]', "should be 'ontology', 'class'"),
        ("EXTRA_PREFIXES.1x.[key]", '{"1x": "http://example.org/"}', "not a prefix name: '1x'$"),
        ("EXTRA_PREFIXES.ex", '{"ex": "example.org/"}', "not a valid IRI: 'example.org/'$"),
        ("EXTRA_PREFIXES.ex", '{"ex": "http://example.org/a b"}', "not a valid IRI: 'http://example.org/a b'$"),
        ("EXTRA_PREFIXES.ex", '{"ex": "http://example.org/a|"}', "not a valid IRI: 'http://example.org/a|'$"),
        ("MATERIALIZE_PROPERTIES.0", '["BFO_0000050", "urn:x:p"]', "not an IRI or a CURIE: 'BFO_0000050'$"),
        ("MATERIALIZE_PROPERTIES.0", '["obo:BFO 0000050"]', "not an IRI or a CURIE: 'obo:BFO 0000050'$"),
        ("MATERIALIZE_PROPERTIES.0", '["http://e.org/%zz"]', "not an IRI or a CURIE: 'http://e.org/%zz'$"),
        (
            "MATERIALIZE_PROPERTIES",
            '["_p:x", "urn:x:p"]',
            "not absolute IRIs, or CURIEs with a prefix ROBOT could know: _p:x$",
        ),
        ("MATERIALIZE_PROPERTIES", '["urn:x:p", "urn:x:p"]', f"{DUPLICATES}: urn:x:p$"),
        ("PAGE_CACHE_SIZE", "-1", "greater than or equal to 0"),
        ("PAGE_CACHE_MAX_MB", "-1", "greater than or equal to 0"),
        ("MAX_UPLOAD_BYTES", "0", "greater than 0"),
        ("MAX_DOWNLOAD_STREAMS", "0", "greater than 0"),
        ("REASONER_TIMEOUT_S", "0", "greater than 0"),
        ("RENDER_WORKER_HEAP", "1 g", HEAP_SIZE),
        ("RENDER_WORKER_HEAP", "1024", HEAP_SIZE),
        ("RENDER_WORKER_MAX_RSS", "300", HEAP_SIZE),
        ("RENDER_WORKER_MAX_RSS", "255m", r"at least RENDER_WORKER_HEAP \(64m\) plus 192m"),
        ("RENDER_WORKERS", "0", "greater than 0"),
        ("RENDER_WAIT_S", "0", "greater than 0"),
        ("RENDER_WAIT_S", "inf", "finite number"),
        ("RENDER_DEADLINE_S", "0", "greater than 0"),
        ("RENDER_DEADLINE_S", "inf", "finite number"),
        ("RENDER_MAX_BYTES", "0", "greater than 0"),
        ("SEARCH_WORKERS", "0", "greater than 0"),
        ("SEARCH_WAIT_S", "0", "greater than 0"),
        ("SEARCH_WAIT_S", "inf", "finite number"),
        ("SEARCH_DEADLINE_S", "0", "greater than 0"),
        ("SEARCH_DEADLINE_S", "inf", "finite number"),
        ("RDF_MAX_BYTES", "0", "greater than 0"),
        ("MENTIONS_MAX_CHARS", "0", "greater than 0"),
        ("REASONER_MAX_HEAP", "0g", HEAP_SIZE),
        ("CONVERSION_TIMEOUT_S", "0", "greater than 0"),
        ("CONVERSION_MAX_HEAP", "4 g", HEAP_SIZE),
        ("PRE_CACHING_TIMEOUT_S", "0", "greater than 0"),
        ("SEED_ADMINS", '["admin"]', f"{NOT_EMAIL}: admin$"),
        ("SEED_ADMINS", '["a@b@c"]', f"{NOT_EMAIL}: a@b@c$"),
        ("SEED_ADMINS", '["a@b.org", "A@b.org"]', f"{DUPLICATES}: a@b.org$"),
        ("SEED_ADMINS", '["jdoe@gmail.com", "j.doe@gmail.com"]', f"{DUPLICATES}: jdoe@gmail.com$"),
        ("SEED_ADMINS", '["a@localhost"]', f"{NOT_EMAIL}: a@localhost$"),
        ("ACCESS_CONTACT", "the admins", f"{CONTACT_RULE}$"),
        ("ACCESS_CONTACT", "example.org/ask", CONTACT_RULE),
        ("ACCESS_CONTACT", "a@b.org, c@d.org", CONTACT_RULE),
        ("ACCESS_CONTACT", "mailto:a@b.org", CONTACT_RULE),
        ("ACCESS_CONTACT", "ftp://a@b.org", CONTACT_RULE),
        ("ACCESS_CONTACT", "javascript:alert('a@b.org')", CONTACT_RULE),
        ("ACCESS_CONTACT", "https://", CONTACT_RULE),
        ("ACCESS_CONTACT", "https://me@example.org/ask", CONTACT_PUBLIC),
    ],
)
def test_invalid_setting_is_rejected(settings_env: pytest.MonkeyPatch, name: str, value: str, message: str) -> None:
    """Check that an invalid value raises one ValidationError, naming the variable, whose message matches `message`.

    `name` is the error's location, dotted: a list's item or a map's key or value is named after the variable, as in
    `EXTRA_PREFIXES.ex`.
    """
    with pytest.raises(ValidationError) as error:
        settings_with(settings_env, **{name.split(".")[0]: value})
    [reported] = error.value.errors()
    assert ".".join(map(str, reported["loc"])) == name
    assert re.search(message, reported["msg"]), reported["msg"]


def test_every_invalid_setting_is_reported(settings_env: pytest.MonkeyPatch) -> None:
    """Check that load_settings reports all invalid settings at once, not just the first."""
    with pytest.raises(ValidationError) as error:
        settings_with(settings_env, PAGE_CACHE_SIZE="-1", RESERVED_PREFIX="browl")
    assert {e["loc"][0] for e in error.value.errors()} == {"PAGE_CACHE_SIZE", "RESERVED_PREFIX"}


def test_secret_is_not_shown(settings_env: pytest.MonkeyPatch) -> None:
    """Check that the OIDC client secret doesn't appear in the settings' repr."""
    assert "client-secret" not in repr(load_settings())


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ACCESS_CONTACT", "https://me:hunter2@example.org/ask"),
        ("ACCESS_CONTACT", "https://:hunter2@example.org/ask"),
        ("ACCESS_CONTACT", "ftp://me:hunter2@example.org"),
        ("BASE_URL", "hunter2"),
    ],
)
def test_invalid_value_is_not_shown(settings_env: pytest.MonkeyPatch, name: str, value: str) -> None:
    """Check that an invalid setting's error, which startup prints, doesn't repeat its value, which may be secret."""
    with pytest.raises(ValidationError) as error:
        settings_with(settings_env, **{name: value})
    assert name in str(error.value) and "hunter2" not in str(error.value)


def test_settings_are_immutable(settings_env: pytest.MonkeyPatch) -> None:
    """Check that settings can't be changed after loading."""
    s = load_settings()
    with pytest.raises(ValidationError):
        s.page_cache_size = 5  # type: ignore[misc]  # settings are frozen: the assignment is meant to fail


def test_max_rss_above_heap(settings_env: pytest.MonkeyPatch) -> None:
    """Check that a render worker's RSS limit must leave room above its heap, lest it be replaced after every render."""
    settings = settings_with(settings_env, RENDER_WORKER_HEAP="1g", RENDER_WORKER_MAX_RSS="1216m")
    assert settings.render_worker_max_rss == "1216m"
    with pytest.raises(ValidationError, match=r"at least RENDER_WORKER_HEAP \(1g\) plus 192m"):
        settings_with(settings_env, RENDER_WORKER_HEAP="1g", RENDER_WORKER_MAX_RSS="1215m")
    with pytest.raises(ValidationError) as error:  # a heap that isn't valid reports only itself
        settings_with(settings_env, RENDER_WORKER_HEAP="1 g", RENDER_WORKER_MAX_RSS="1m")
    assert [each["loc"] for each in error.value.errors()] == [("RENDER_WORKER_HEAP",)]
