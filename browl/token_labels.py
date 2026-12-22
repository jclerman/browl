"""API tokens' labels (DESIGN.md §2.11): what one may be, and numbering the repeated ones from before they were unique.

Standard library only, as the persistent database's migrations use it (`browl.jobs.JobStore`).
"""

import json
from collections import defaultdict

MAX_LABEL_CHARS = 100
"""The longest label a token may have."""


def parse_label(text: str) -> str:
    """Return a token's label as typed, trimmed.

    Raises:
        ValueError: It's empty, longer than `MAX_LABEL_CHARS`, or has control characters, which would reach the logs.
    """
    label = text.strip()
    if not label or len(label) > MAX_LABEL_CHARS or not label.isprintable():
        raise ValueError(text)
    return label


def number_repeated(rows: str) -> str:
    """Return new labels for the tokens whose owner has an older one with the same label: "ci", then "ci (2)".

    A number that would repeat another of the owner's labels, old or new, is skipped, and a long label is cut to make
    room for its number. It takes and returns JSON, to be called from SQL (`browl.jobs.MIGRATIONS`, version 13).

    Args:
        rows: A JSON list of `[id, owner, label]`.

    Returns:
        A JSON object of the labels that change, by token id.

    Examples:
        >>> number_repeated('[[1, "a", "ci"], [2, "a", "ci"], [3, "a", "ci (2)"], [4, "b", "ci"]]')
        '{"2": "ci (3)"}'
    """
    tokens: list[list[object]] = sorted(json.loads(rows))
    taken: defaultdict[object, set[str]] = defaultdict(set)
    for _, owner, label in tokens:
        taken[owner].add(str(label))
    kept: set[tuple[object, str]] = set()
    changed: dict[str, str] = {}
    for token_id, owner, value in tokens:
        label = str(value)
        if (owner, label) not in kept:
            kept.add((owner, label))
            continue
        number, new = 1, label
        while new in taken[owner]:
            number += 1
            suffix = f" ({number})"
            new = label[: MAX_LABEL_CHARS - len(suffix)].rstrip() + suffix
        taken[owner].add(new)
        changed[str(token_id)] = new
    return json.dumps(changed)
