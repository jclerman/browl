"""Fill COMPARISONS.md's FAIR table with each tool's grade per principle, from the rows it maps to.

A principle is ● if every mapped row is ●, ○ if every one is ○, and ◐ otherwise; a cell that isn't ● names, in
parentheses, the rows that aren't, each grade before its rows: ◐ (◐ D4; ○ E1, E12). Rows a tool doesn't have (n/a)
or hasn't been graded on are skipped. Each matrix row gets an anchor (<a id="e1"></a>), and the FAIR table links to
the rows. Run after regrading or adding a row:

    python3 research/S-5/fair_rollup.py
"""

import re
import textwrap
from collections import Counter
from pathlib import Path

DOC = Path(__file__).resolve().parents[2] / "docs" / "COMPARISONS.md"
TOOLS = ("browl", "OLS4", "BioPortal")
GRADES = ("●", "◐", "○")
HEADER = "| Principle | What the host contributes | Rows | " + " | ".join(TOOLS) + " |"
TALLY = "Principles at each grade"
ROW_ID = re.compile(r'(?:<a id="[a-z]\d+"></a>)?([A-Z]\d+)')
LINK = re.compile(r"\[([A-Z]\d+)\]\(#[a-z]\d+\)")


def link(row: str) -> str:
    return f"[{row}](#{row.lower()})"


def cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def row_grades(lines: list[str]) -> dict[str, dict[str, str]]:
    """Each matrix row's grade per tool, e.g. {"E1": {"browl": "●", ...}}; adds the row's anchor if it's missing."""
    grades = {}
    for n, line in enumerate(lines):
        c = cells(line) if line.startswith("| ") else []
        if len(c) == 4 + len(TOOLS) and (m := ROW_ID.fullmatch(c[0])):
            row = m[1]
            grades[row] = {tool: cell[:1] for tool, cell in zip(TOOLS, c[4:], strict=True)}
            lines[n] = line.replace(f"| {c[0]} |", f'| <a id="{row.lower()}"></a>{row} |', 1)
    return grades


def expand(rows: str) -> list[str]:
    """ "S1–S5, P6" -> ["S1", ..., "S5", "P6"]."""
    out = []
    for part in rows.split(","):
        part = part.strip()
        if m := re.fullmatch(r"([A-Z])(\d+)–\1(\d+)", part):
            out += [f"{m[1]}{n}" for n in range(int(m[2]), int(m[3]) + 1)]
        elif part and part != "—":
            out.append(part)
    return out


def rollup(ids: list[str], tool: str, grades: dict[str, dict[str, str]]) -> str:
    if not ids:
        return "—"
    graded = [(i, grades[i][tool]) for i in ids if grades[i][tool] in GRADES]
    if not graded:
        return ""
    found = {g for _, g in graded}
    overall = found.pop() if len(found) == 1 else "◐"
    short = [
        f"{grade} " + ", ".join(link(i) for i, g in graded if g == grade)
        for grade in ("◐", "○")
        if any(g == grade for _, g in graded)
    ]
    return f"◐ ({'; '.join(short)})" if overall == "◐" and len(graded) > 1 else overall


def main() -> None:
    lines = DOC.read_text().splitlines()
    grades = row_grades(lines)
    start = next(i for i, line in enumerate(lines) if line.startswith("| Principle |"))
    end = next(i for i in range(start, len(lines)) if not lines[i].startswith("|"))
    tally = {tool: Counter() for tool in TOOLS}
    table = [HEADER, "| --- " * (3 + len(TOOLS)) + "|"]
    for line in lines[start + 2 : end]:
        principle, contributes, rows = cells(line)[:3]
        rows = LINK.sub(r"\1", rows)
        ids = expand(rows)
        rows = re.sub(r"\b[A-Z]\d+\b", lambda m: link(m[0]), rows)
        out = [rollup(ids, tool, grades) for tool in TOOLS]
        for tool, cell in zip(TOOLS, out, strict=True):
            if cell[:1] in GRADES:
                tally[tool][cell[:1]] += 1
        table.append("|" + "|".join(f" {c} " if c else " " for c in [principle, contributes, rows, *out]) + "|")
    # Replace the table, and the tally paragraph after it if there is one, up to the next blank line.
    after = end + 1
    if lines[after].startswith(TALLY):
        while lines[after]:
            after += 1
    summary = "; ".join(
        f"{tool} " + ", ".join(f"{tally[tool][g]} {g}" for g in GRADES) for tool in TOOLS if tally[tool]
    )
    lines[start:after] = [*table, "", *textwrap.wrap(f"{TALLY} (A2 and I2 aren't graded): {summary}.", 120)]
    DOC.write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
