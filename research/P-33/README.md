# P-33: the JSON API — checks on real ontologies

Checks behind P-33 ([#76](https://github.com/jclerman/browl/issues/76)) that DESIGN.md states as rules. The rules
are in [DESIGN.md §2.8](../../docs/DESIGN.md#28-entity-pages) (the Usage tab's pages) and
[§2.13](../../docs/DESIGN.md#213-url-space-for-the-services-own-pages) (JSON API); this records what was checked.
The usage table's subjects step is measured in [`research/P-27c`](../P-27c/README.md#the-subjects-step-p-33).

## No axiom is about no page subject

A Usage page's fragment holds only axioms from a usage's own triple, a blank node's closure that one of its subject's
triples leads to, or a reified axiom whose `owl:annotatedSource` is the subject, so each is about a page subject
(§2.8). An axiom about none would be logged and left out of the page. None was:

- on every API page (100 subjects) of Uberon and HPO: 18,483 and 18,773 pages;
- on 3,023 of NCBITaxon's pages;
- on every page of the tests' ontology.

The tests also check that every usage of every entity of `tests/data/axioms.ofn` is on exactly one page, as the axiom
it is alone, under its subject, with pages of 1, 3 and 50; and on the pages P-27b and P-27c timed, every subject had
one axiom per usage.
