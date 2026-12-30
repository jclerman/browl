"""Add classes with hostile prose to HPO, for `stack.sh load` (research/P-89/README.md).

Usage: python research/P-89/hostile.py HPO.owl OUT.owl   # names are read from the stack "hpo"

- `HOSTILE_names_0` to `_7`: 100 definitions of 2,000 characters each, of different names, so 100,000 shown.
- `SHARER_0` to `_299`: each has 667 of 2,000 made-up names, each name on 100 of them, a different 100 for each.
- `HOSTILE_shared_N`: one text of N of those names, so N choices among 100 entities: 10 to 2,000 of them.
"""

import random
import sys
from pathlib import Path
from xml.sax.saxutils import escape

from common import SEED, database
from offline import OBO, VALUE, hostile_texts

DEFINITION = "IAO_0000115"
SYNONYM = "http://www.geneontology.org/formats/oboInOwl#"


def hostile_class(name: str, prose: list[str] = (), synonyms: list[str] = ()) -> str:
    values = [f'<d:{DEFINITION} xmlns:d="{OBO}">{escape(text)}</d:{DEFINITION}>' for text in prose]
    values += [f'<s:hasExactSynonym xmlns:s="{SYNONYM}">{escape(text)}</s:hasExactSynonym>' for text in synonyms]
    label = f'<r:label xmlns:r="http://www.w3.org/2000/01/rdf-schema#">{name.replace("_", " ")}</r:label>'
    about = 'xmlns:o="http://www.w3.org/2002/07/owl#" xmlns:f="http://www.w3.org/1999/02/22-rdf-syntax-ns#"'
    return f'<o:Class {about} f:about="{OBO}{name}">{label}{"".join(values)}</o:Class>\n'


def main(source: Path, out: Path) -> None:
    chosen = random.Random(SEED)
    names = hostile_texts(database("hpo"))["different names"]
    classes = []
    for page in range(8):
        chosen.shuffle(names)
        text = " ".join(names)
        classes.append(hostile_class(f"HOSTILE_names_{page}", [text[n * VALUE : (n + 1) * VALUE] for n in range(100)]))
    shared = [f"zq{number:04}" for number in range(2_000)]
    sharers = [[] for _ in range(300)]
    for name in shared:
        for sharer in chosen.sample(sharers, 100):
            sharer.append(name)
    classes += [hostile_class(f"SHARER_{n}", synonyms=synonyms) for n, synonyms in enumerate(sharers)]
    for count in (10, 50, 100, 500, 2_000):
        # Values that show in whole: 1,000 characters, 142 names.
        prose = [" ".join(shared[n : min(n + 142, count)]) for n in range(0, count, 142)]
        classes.append(hostile_class(f"HOSTILE_shared_{count}", prose))
    head, end, tail = source.read_text().rpartition("</rdf:RDF>")
    out.write_text(head + "".join(classes) + end + tail)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
