"""Check that every `# type: ignore` and `cast` in the given Python files has a comment saying why.

Usage: `poetry run python scripts/check_type_ignore_reasons.py FILE...` (the `type-ignore-reasons` pre-commit hook).
Prints `path:line: message` for each that has none, and exits 1 if there are any (docs/CODING-STANDARDS.md, Typing).

A reason is any comment next to it; its wording isn't checked:

- for an ignore, a comment after it on its line (`# type: ignore[code]  # why`);
- a block of comment-only lines directly above the ignore's or cast's line, or above the first line of the innermost
  statement it's in, a decorated definition starting at its first decorator;
- for a cast, a comment on any of its lines.

Comments are read with `tokenize` and statements with `ast`, so text in a string isn't taken for either. A comment-only
line that's itself an ignore isn't a reason.
"""

import ast
import io
import re
import sys
import tokenize
from collections.abc import Iterator
from pathlib import Path
from typing import TypeGuard

# As mypy reads an ignore: at the start of a comment, with optional error codes; the rest of the comment follows.
IGNORE = re.compile(r"#\s*type:\s*ignore(?:\[[^\]]*\])?(?P<rest>.*)", re.DOTALL)
# Tokens that are neither code nor a comment.
LAYOUT = {
    tokenize.COMMENT,
    tokenize.NL,
    tokenize.NEWLINE,
    tokenize.INDENT,
    tokenize.DEDENT,
    tokenize.ENCODING,
    tokenize.ENDMARKER,
}


class _Source:
    """A file's comments, by line, and the spans of its statements."""

    def __init__(self, source: str) -> None:
        self.tree = ast.parse(source)  # first, so invalid source raises SyntaxError, not tokenize's error
        self.comments: dict[int, str] = {}
        self.code_lines: set[int] = set()
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                self.comments[token.start[0]] = token.string
            elif token.type not in LAYOUT:
                self.code_lines.update(range(token.start[0], token.end[0] + 1))
        self.statements = [_span(node) for node in ast.walk(self.tree) if isinstance(node, ast.stmt)]

    def comment_above(self, line: int) -> bool:
        """Return whether a block of comment-only lines, not ignores, ends just above `line`, with some text in it."""
        texts = []
        line -= 1
        while line in self.comments and line not in self.code_lines and not IGNORE.match(self.comments[line]):
            texts.append(_reason(self.comments[line]))
            line -= 1
        return any(texts)

    def statement_start(self, line: int) -> int:
        """Return the first line of the innermost statement that `line` is in."""
        start, _ = max(((s, -e) for s, e in self.statements if s <= line <= e), default=(line, 0))
        return start

    def reason_near(self, line: int) -> bool:
        """Return whether a comment block is directly above `line` or above its innermost statement's first line."""
        return self.comment_above(line) or self.comment_above(self.statement_start(line))


def _span(statement: ast.stmt) -> tuple[int, int]:
    """Return a statement's first and last lines, a decorated definition starting at its first decorator."""
    start = statement.lineno
    if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        start = min([start, *(decorator.lineno for decorator in statement.decorator_list)])
    return start, statement.end_lineno or start


def _reason(comment: str) -> str:
    """Return a comment's text, or for an ignore, the text of the comment after it ("" if none)."""
    ignore = IGNORE.match(comment)
    if ignore is None:
        return comment.lstrip("#").strip()
    rest = ignore["rest"].strip()
    return rest.lstrip("#").strip() if rest.startswith("#") else ""


def _is_cast(node: ast.AST) -> TypeGuard[ast.Call]:
    """Return whether a node is a call of `cast` or `typing.cast`."""
    match node:
        case ast.Call(func=ast.Name(id="cast") | ast.Attribute(value=ast.Name(id="typing"), attr="cast")):
            return True
    return False


def problems(source: str) -> Iterator[tuple[int, str]]:
    """Yield the line and a message for each ignore or cast in `source` with no reason beside or above it.

    Raises:
        SyntaxError: The source isn't valid Python.
    """
    parsed = _Source(source)
    for line, comment in sorted(parsed.comments.items()):
        if IGNORE.match(comment) and not _reason(comment) and not parsed.reason_near(line):
            yield line, "a `# type: ignore` with no reason: say why in a comment after it or directly above"
    for node in ast.walk(parsed.tree):
        if not _is_cast(node):
            continue
        lines = range(node.lineno, (node.end_lineno or node.lineno) + 1)
        commented = any(_reason(parsed.comments[line]) for line in lines if line in parsed.comments)
        if not commented and not parsed.reason_near(node.lineno):
            yield node.lineno, "a `cast` with no reason: say why in a comment on its lines or directly above"


def main(paths: list[str]) -> int:
    """Check each file, printing each problem; return the exit status: 1 if there were any, else 0."""
    status = 0
    for path in paths:
        try:
            found = sorted(problems(Path(path).read_text(encoding="utf-8")))
        except SyntaxError as error:
            found = [(error.lineno or 1, f"can't parse: {error.msg}")]
        for line, message in found:
            sys.stdout.write(f"{path}:{line}: {message}\n")
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
