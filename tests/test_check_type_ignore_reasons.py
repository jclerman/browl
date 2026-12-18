"""Tests for scripts/check_type_ignore_reasons.py, the pre-commit hook that every ignore and cast says why."""

import textwrap
from pathlib import Path

import pytest

from scripts.check_type_ignore_reasons import main, problems


def lines(source: str) -> list[int]:
    """Return the lines of the source's ignores and casts that have no reason."""
    return [line for line, _ in problems(textwrap.dedent(source))]


@pytest.mark.parametrize(
    "source",
    [
        'x: int = "a"  # type: ignore[assignment]  # meant to fail\n',
        'x: int = "a"  # type: ignore  # mypy reports the missing code\n',
        """
        # meant to fail
        x: int = "a"  # type: ignore[assignment]
        """,
        """
        # The call is meant to fail.
        f(
            1,
            "a",  # type: ignore[arg-type]
        )
        """,
        """
        f(
            1,
            # meant to fail
            "a",  # type: ignore[arg-type]
        )
        """,
        """
        class A:
            # mypy rejects decorators on a property
            @computed_field  # type: ignore[prop-decorator]
            @property
            def p(self) -> int:
                return 1
        """,
        """
        # untyped decorators
        @first
        @second  # type: ignore[untyped-decorator]
        def f() -> None:
            pass
        """,
        """
        # a stand-in
        y = cast(int, x)
        """,
        "y = cast(int, x)  # a stand-in\n",
        """
        y = f(
            cast(int, x),  # a stand-in
        )
        """,
        """
        # a stand-in
        y = cast(
            int,
            x,
        )
        """,
        'text = "# type: ignore"\n',
        '"""Say `# type: ignore` and cast(int, x) here."""\n',
    ],
    ids=[
        "trailing",
        "trailing-no-code",
        "above",
        "above-statement",
        "above-continuation",
        "above-decorator",
        "above-decorators",
        "cast-above",
        "cast-trailing",
        "cast-argument-trailing",
        "cast-multi-line-above",
        "string",
        "docstring",
    ],
)
def test_reason_given(source: str) -> None:
    """Check that an ignore or cast with a comment beside or directly above it, or in a string, passes."""
    assert lines(source) == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('x: int = "a"  # type: ignore[assignment]\n', [1]),
        ('x: int = "a"  # type: ignore[assignment]  #\n', [1]),
        (
            """
            # meant to fail

            x: int = "a"  # type: ignore[assignment]
            """,
            [4],
        ),
        (
            """
            # about the first statement
            y = 1
            x: int = "a"  # type: ignore[assignment]
            """,
            [4],
        ),
        (
            """
            # about the first statement
            y = 1
            f(
                "a",  # type: ignore[arg-type]
            )
            """,
            [5],
        ),
        (
            """
            x: int = "a"  # type: ignore[assignment]
            y: int = "a"  # type: ignore[assignment]
            """,
            [2, 3],
        ),
        (
            """
            # type: ignore[assignment]
            x: int = "a"  # type: ignore[assignment]
            """,
            [2, 3],
        ),
        ("y = cast(int, x)\n", [1]),
        ("y = typing.cast(int, x)\n", [1]),
        (
            """
            # about the first statement
            z = 1
            y = cast(
                int,
                x,
            )
            """,
            [4],
        ),
    ],
    ids=[
        "none",
        "empty-trailing",
        "blank-line-between",
        "earlier-statement",
        "earlier-statement-multi-line",
        "ignore-above-not-reason",
        "comment-only-ignore",
        "cast",
        "typing-cast",
        "cast-earlier-statement",
    ],
)
def test_reason_missing(source: str, expected: list[int]) -> None:
    """Check that an ignore or cast with no comment beside or directly above it fails, on its line."""
    assert lines(source) == expected


def test_main(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Check that the script prints `path:line: message` for each problem, and exits 1 only if there are any."""
    good, bad, invalid = tmp_path / "good.py", tmp_path / "bad.py", tmp_path / "invalid.py"
    good.write_text("y = cast(int, x)  # a stand-in\n")
    bad.write_text('\nx: int = "a"  # type: ignore[assignment]\ny = cast(int, x)\n')
    invalid.write_text("f(\n")
    assert main([str(good)]) == 0
    assert capsys.readouterr().out == ""
    assert main([str(good), str(bad)]) == 1
    out = capsys.readouterr().out.splitlines()
    assert [line.split(": ")[0] for line in out] == [f"{bad}:2", f"{bad}:3"]
    assert "`# type: ignore`" in out[0] and "`cast`" in out[1]
    assert main([str(invalid)]) == 1
    assert capsys.readouterr().out.startswith(f"{invalid}:1: can't parse: ")
