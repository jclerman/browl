"""Tests for the marks `tests/conftest.py` gives the tests that use the `java`, `fuseki_url` or `browser` fixture.

Also for `chromium_only`, which skips a browser test in other browsers.
"""

import faulthandler
import re
from importlib.metadata import entry_points

import jpype
import pytest

from tests.conftest import FIXTURE_MARKS

# The conftest of the inner runs: the hook under test, and stand-ins for the fixtures, which need nothing.
CONFTEST = """
import pytest

from tests.conftest import pytest_collection_modifyitems, pytest_runtest_setup


@pytest.fixture
def java():
    pass


@pytest.fixture
def jvm(java):
    pass


@pytest.fixture
def fuseki_url():
    return "http://fuseki"


@pytest.fixture
def browser():
    pass


@pytest.fixture
def owl(jvm):
    pass
"""

TESTS = """
import pytest


def test_direct(java):
    pass


def test_indirect(owl):
    pass


def test_fuseki(fuseki_url):
    pass


def test_browser(browser):
    pass


def test_plain():
    '''A test, and a doctest, that use no fixture.

    >>> 1
    1
    '''


class TestClass:
    def test_method(self, java, fuseki_url):
        pass


@pytest.mark.parametrize("number", [1, 2])
def test_parametrized(number, browser):
    pass
"""

TEST_COUNT = 8
"""How many tests `TESTS` has, not counting the doctest."""

DISABLED_PLUGINS = {
    # pytest-playwright: its own fixtures would clash with the outer run's.
    "playwright",
    # pytest's own faulthandler plugin: this process's JVM handles SIGSEGV and SIGBUS itself (it turns a null
    # dereference in compiled code into a NullPointerException), and the plugin, on finishing, would put back the
    # handlers from before the JVM started, so the JVM's next routine fault would crash the process (#152).
    "faulthandler",
    # pytest-sugar: it turns on when the outer run's stdout is a terminal and changes the summary line
    # `assert_outcomes` reads (#193).
    "sugar",
}
"""Plugins the inner runs go without."""

HARMLESS_PLUGINS = {"anyio", "platformdirs", "pytest_cov", "repeat", "xdist", "xdist.looponfail"}
"""Installed pytest plugins inner runs keep, as they don't change the output the tests check."""

# The inner runs' options: the marks registered, for `--strict-markers`, and the plugins disabled.
INI = (
    "[pytest]\naddopts = --strict-markers"
    + "".join(f" -p no:{plugin}" for plugin in sorted(DISABLED_PLUGINS))
    + "\nmarkers =\n"
    + "".join(f"    {mark}\n" for mark in [*FIXTURE_MARKS.values(), "chromium_only", "not_in"])
)


@pytest.fixture
def inner(pytester: pytest.Pytester) -> pytest.Pytester:
    """Return a `pytester` with the conftest and markers for the inner runs."""
    pytester.makeconftest(CONFTEST)
    pytester.makeini(INI)
    return pytester


@pytest.fixture
def real(pytester: pytest.Pytester) -> pytest.Pytester:
    """Return a `pytester` whose inner runs use the real `java` and `jvm` fixtures."""
    pytester.makeconftest("from tests.conftest import java, jvm, pytest_collection_modifyitems\n")
    pytester.makeini(INI)
    pytester.makepyfile("def test_x(jvm):\n    pass\n")
    return pytester


def name(nodeid: str) -> str:
    """Return a test's ID without its file's."""
    return nodeid.split("::", 1)[1]


def test_marks_derived(inner: pytest.Pytester) -> None:
    """Check that each test, doctest, method and parametrized test gets the marks of the fixtures it uses."""
    inner.makepyfile(test_inner=TESTS)
    items, _ = inner.inline_genitems("--doctest-modules")
    marks = {name(item.nodeid): sorted(mark.name for mark in item.iter_markers()) for item in items}
    assert marks == {
        "test_direct": ["java"],
        "test_indirect": ["java"],
        "test_fuseki": ["fuseki"],
        "test_browser": ["browser"],
        "test_plain": [],
        "test_inner.test_plain": [],
        "TestClass::test_method": ["fuseki", "java"],
        "test_parametrized[1]": ["browser", "parametrize"],
        "test_parametrized[2]": ["browser", "parametrize"],
    }


@pytest.mark.parametrize(
    ("expression", "selected"),
    [
        ("java", ["TestClass::test_method", "test_direct", "test_indirect"]),
        ("fuseki", ["TestClass::test_method", "test_fuseki"]),
        ("browser", ["test_browser", "test_parametrized[1]", "test_parametrized[2]"]),
        ("not java", ["test_browser", "test_fuseki", "test_parametrized[1]", "test_parametrized[2]", "test_plain"]),
        ("not java and not fuseki", ["test_browser", "test_parametrized[1]", "test_parametrized[2]", "test_plain"]),
    ],
)
def test_select_by_derived_marks(inner: pytest.Pytester, expression: str, selected: list[str]) -> None:
    """Check that `-m` selects by the derived marks."""
    inner.makepyfile(test_inner=TESTS)
    run = inner.inline_run("-m", expression)
    run.assertoutcome(passed=len(selected))
    assert sorted(name(report.nodeid) for report in run.listoutcomes()[0]) == selected
    assert len(run.getcalls("pytest_deselected")[0].items) == TEST_COUNT - len(selected)


XDIST = pytest.mark.parametrize("options", [[], ["--numprocesses", "2"]], ids=["serial", "xdist"])
"""Inner runs in one process, and under xdist."""


STRAY_TESTS = """
import pytest

pytestmark = pytest.mark.fuseki


@pytest.mark.java
def test_stray():
    pass


@pytest.mark.browser
class TestStray:
    def test_method(self, fuseki_url):
        pass


@pytest.mark.parametrize("number", [pytest.param(1, marks=pytest.mark.java), 2])
def test_parametrized(number, fuseki_url):
    pass


def test_kept(fuseki_url):
    pass
"""


@XDIST
def test_stray_marks_fail(inner: pytest.Pytester, options: list[str]) -> None:
    """Check that each test with a mark written by hand, without its fixture, fails with why, in xdist runs too.

    The marks are on a test, its module, a class and a parameter.
    """
    inner.makepyfile(test_inner=STRAY_TESTS)
    result = inner.runpytest(*options)
    result.assert_outcomes(passed=2, errors=3)
    for test, reason in {
        "test_stray": "`java` without the `java` fixture, `fuseki` without the `fuseki_url` fixture",
        "TestStray.test_method": "`browser` without the `browser` fixture",
        "test_parametrized[1]": "`java` without the `java` fixture",
    }.items():
        # Under xdist, the worker's name comes between the two lines.
        result.stdout.re_match_lines(
            [f".* ERROR at setup of {re.escape(test)} ", f"marked {re.escape(reason)}; use the fixture"]
        )


BROWSER_CONFTEST = """
import pytest

from tests.conftest import pytest_collection_modifyitems, pytest_runtest_setup


@pytest.fixture(params=["chromium", "webkit", "firefox"])
def browser_name(request):
    return request.param


@pytest.fixture
def browser(browser_name):
    pass
"""
"""The inner runs' conftest for `chromium_only` and `not_in`: a `browser` in each browser, as pytest-playwright's
`--browser`."""

CHROMIUM_ONLY_TESTS = """
import pytest


@pytest.mark.chromium_only(reason="by keyword")
def test_keyword(browser):
    pass


@pytest.mark.chromium_only("by position")
def test_positional(browser):
    pass


@pytest.mark.parametrize("number", [pytest.param(1, marks=pytest.mark.chromium_only(reason="a parameter's")), 2])
def test_parametrized(number, browser):
    pass
"""

CHROMIUM_ONLY_MISUSED = """
import pytest


@pytest.mark.chromium_only
def test_no_reason(browser):
    pass


@pytest.mark.chromium_only(reason="no browser")
def test_stray():
    pass


def test_kept(browser):
    pass
"""


@XDIST
def test_chromium_only_skips(pytester: pytest.Pytester, options: list[str]) -> None:
    """Check that a test marked `chromium_only`, by keyword, position or on a parameter, runs in Chromium only.

    Elsewhere it's skipped, with the reason.
    """
    pytester.makeconftest(BROWSER_CONFTEST)
    pytester.makeini(INI)
    pytester.makepyfile(test_inner=CHROMIUM_ONLY_TESTS)
    result = pytester.runpytest("-rA", *options)
    result.assert_outcomes(passed=6, skipped=6)
    passed = ["keyword[chromium]", "positional[chromium]", "parametrized[chromium-1]", "parametrized[chromium-2]"]
    for test in [*passed, "parametrized[webkit-2]", "parametrized[firefox-2]"]:
        result.stdout.fnmatch_lines([f"PASSED test_inner.py::test_{test}"])
    for reason in ["by keyword", "by position", "a parameter's"]:
        result.stdout.fnmatch_lines([f"*: Chromium only: {reason}"])


@XDIST
def test_chromium_only_misused_fails(pytester: pytest.Pytester, options: list[str]) -> None:
    """Check that a test marked `chromium_only` without a reason or the `browser` fixture fails, in Chromium too."""
    pytester.makeconftest(BROWSER_CONFTEST)
    pytester.makeini(INI)
    pytester.makepyfile(test_inner=CHROMIUM_ONLY_MISUSED)
    result = pytester.runpytest(*options)
    result.assert_outcomes(passed=3, errors=4)
    for test, reason in {
        "test_no_reason[chromium]": "marked `chromium_only` without a reason",
        "test_no_reason[webkit]": "marked `chromium_only` without a reason",
        "test_no_reason[firefox]": "marked `chromium_only` without a reason",
        "test_stray": "marked `chromium_only` without the `browser` fixture",
    }.items():
        result.stdout.re_match_lines([f".* ERROR at setup of {re.escape(test)} ", re.escape(reason)])


NOT_IN_TESTS = """
import pytest


@pytest.mark.not_in("webkit", reason="one browser")
def test_one(browser):
    pass


@pytest.mark.not_in("webkit", "firefox", reason="two browsers")
def test_two(browser):
    pass


@pytest.mark.parametrize("number", [pytest.param(1, marks=pytest.mark.not_in("chromium", reason="a parameter's")), 2])
def test_parametrized(number, browser):
    pass
"""

NOT_IN_MISUSED = """
import pytest


@pytest.mark.not_in("webkit")
def test_no_reason(browser):
    pass


@pytest.mark.not_in(reason="no browsers")
def test_no_browsers(browser):
    pass


@pytest.mark.not_in("safari", reason="an unknown browser")
def test_unknown(browser):
    pass


@pytest.mark.not_in("webkit", reason="no browser fixture")
def test_stray():
    pass


def test_kept(browser):
    pass
"""


@XDIST
def test_not_in_skips(pytester: pytest.Pytester, options: list[str]) -> None:
    """Check that a test marked `not_in`, for one or more browsers or on a parameter, is skipped in those only."""
    pytester.makeconftest(BROWSER_CONFTEST)
    pytester.makeini(INI)
    pytester.makepyfile(test_inner=NOT_IN_TESTS)
    result = pytester.runpytest("-rA", *options)
    result.assert_outcomes(passed=8, skipped=4)
    passed = ["one[chromium]", "one[firefox]", "two[chromium]", "parametrized[webkit-1]", "parametrized[firefox-1]"]
    for test in [*passed, *(f"parametrized[{browser}-2]" for browser in ("chromium", "webkit", "firefox"))]:
        result.stdout.fnmatch_lines([f"PASSED test_inner.py::test_{test}"])
    for line in ["Not in webkit: one browser", "Not in webkit: two browsers", "Not in firefox: two browsers"]:
        result.stdout.fnmatch_lines([f"*: {line}"])
    result.stdout.fnmatch_lines(["*: Not in chromium: a parameter's"])


@XDIST
def test_not_in_misused_fails(pytester: pytest.Pytester, options: list[str]) -> None:
    """Check that a test marked `not_in` without a reason, a known browser or the `browser` fixture fails everywhere."""
    pytester.makeconftest(BROWSER_CONFTEST)
    pytester.makeini(INI)
    pytester.makepyfile(test_inner=NOT_IN_MISUSED)
    result = pytester.runpytest(*options)
    result.assert_outcomes(passed=3, errors=10)
    for test, reason in {
        "test_no_reason[firefox]": "marked `not_in` without a reason",
        "test_no_browsers[chromium]": "marked `not_in` without browsers of chromium, webkit, firefox: ()",
        "test_unknown[webkit]": "marked `not_in` without browsers of chromium, webkit, firefox: ('safari',)",
        "test_stray": "marked `not_in` without the `browser` fixture",
    }.items():
        result.stdout.re_match_lines([f".* ERROR at setup of {re.escape(test)} ", re.escape(reason)])


def test_jvm_gives_java_mark(real: pytest.Pytester) -> None:
    """Check that the real `jvm` fixture gives the `java` mark, through `java`; collecting doesn't start the JVM."""
    items, _ = real.inline_genitems()
    assert [mark.name for mark in items[0].iter_markers()] == ["java"]


@pytest.mark.parametrize(
    ("ci", "line"),
    [
        (None, "SKIPPED * no robot.jar at /nonexistent/robot.jar*"),
        ("1", "*Failed: CI must run every test: no robot.jar at /nonexistent/robot.jar*"),
    ],
    ids=["local", "ci"],
)
def test_java_missing(real: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, ci: str | None, line: str) -> None:
    """Check that `java` skips a test when `robot.jar` is missing, but fails it in CI."""
    # The inner run shares this process, whose JVM may be running; the patches are undone after the test.
    monkeypatch.setattr(jpype, "isJVMStarted", lambda: False)
    monkeypatch.setenv("ROBOT_JAR", "/nonexistent/robot.jar")
    monkeypatch.setenv("JAVA_HOME", "/nonexistent")
    if ci:
        monkeypatch.setenv("CI", ci)
    else:
        monkeypatch.delenv("CI", raising=False)
    result = real.runpytest("-rs")
    result.assert_outcomes(**({"errors": 1} if ci else {"skipped": 1}))
    result.stdout.fnmatch_lines([line])


def test_faulthandler_untouched(inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check that an inner run leaves the faulthandler, and so the JVM's signal handlers, alone; see `INI`."""
    calls = []
    monkeypatch.setattr(faulthandler, "enable", lambda *args, **kwargs: calls.append("enable"))
    monkeypatch.setattr(faulthandler, "disable", lambda: calls.append("disable"))
    inner.makepyfile("def test_x():\n    pass\n")
    inner.runpytest().assert_outcomes(passed=1)
    assert calls == []


def test_inner_plugins_classified(inner: pytest.Pytester, pytestconfig: pytest.Config) -> None:
    """Check that each installed pytest plugin is either harmless to the inner runs or disabled in them, not both.

    A new plugin fails this until it's added to `HARMLESS_PLUGINS` or `DISABLED_PLUGINS`; a name in either that no
    longer exists fails it too.
    """
    assert not HARMLESS_PLUGINS & DISABLED_PLUGINS
    installed = {plugin.name for plugin in entry_points(group="pytest11")}
    # A disabled plugin is installed or one of pytest's own, which the outer run loads.
    known = installed | {name for name in DISABLED_PLUGINS if pytestconfig.pluginmanager.has_plugin(name)}
    assert installed <= HARMLESS_PLUGINS | DISABLED_PLUGINS
    assert known >= HARMLESS_PLUGINS | DISABLED_PLUGINS
    config = inner.parseconfigure()
    assert not {name for name in DISABLED_PLUGINS if config.pluginmanager.has_plugin(name)}
