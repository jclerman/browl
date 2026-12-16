# S-9: the SABRINA reasoner compared with ELK and HermiT — findings

Spike for [#299](https://github.com/jclerman/browl/issues/299). Is
[SABRINA](https://github.com/TheHugoHypothesis/sabrina-reasoner) worth adding to browl: is it at least as correct as
ELK and HermiT, and is it faster, in similar or less memory? SABRINA is a SROIQ(D) (OWL 2 DL) reasoner written in Lean
4, with soundness and completeness proved in Lean. It's a standalone command, not an OWLAPI or ROBOT plugin.

**Version tested: SABRINA [v1.4.9](https://github.com/TheHugoHypothesis/sabrina-reasoner/releases/tag/v1.4.9)**
(commit `6fda5ef`, 2026-12-15). SABRINA is under very active development, with several releases a week, so these
findings may not hold for later versions.

HermiT ran through ROBOT built from the branch
[`option-to-configure-hermit-strategy`](https://github.com/jclerman/robot/tree/option-to-configure-hermit-strategy)
(jclerman/robot@5efe3ef), which adds the `--reasoner` values `hermit-creation-order` (HermiT's default) and
`hermit-individual-reuse`. Every HermiT run logged the strategy it used (`HermiT existential strategy: …`), and it was
always the one asked for. ROBOT's cl-basic runs and its ELK runs on DOID used stock ROBOT v1.9.11 from S-2.

## Conclusion

- **Not worth adding now.** SABRINA is correct and far lighter on small and medium ontologies, but it couldn't
  classify Uberon, and browl's real workloads are Uberon and NCBITaxon.
- **Correctness: as good as HermiT.** Its class hierarchies matched HermiT's exactly on cl-basic and DOID, with both
  HermiT strategies. On DOID it found 19 subclass links ELK misses, because they're outside the EL profile; HermiT
  found the same 19.
- **Resources on DOID: about 4.5× faster than HermiT, 4–7× less memory, about 9× less CPU.** ROBOT's figures include
  JVM startup and writing the output, a large share on inputs this small.
- **Uberon: no answer from SABRINA.** It got through saturation in 53 s, but ran out of the 6 GB container 1.5
  minutes in, while checking classes one at a time. ELK classifies Uberon in about 13 s in 0.65 GB (S-2).
- **Its output can't replace `reasoned.ttl` as is.** It drops all axiom annotations (the sources and xrefs on
  synonyms and definitions, which browl shows) and most of the ontology header. Its inferred axioms can be added to
  the input with `robot merge` instead, which keeps everything ([Combining SABRINA's output with the
  input](#combining-sabrinas-output-with-the-input-doid)).
- **It adds shortcut `subPropertyOf` links, and no option turns that off.** For classes, SABRINA and ROBOT both add
  only non-shortcut links; for properties, SABRINA writes the whole transitive closure. ROBOT can add inferred
  property links without shortcuts ([Shortcut links](#shortcut-links-doid)).
- **Individual reuse doesn't help HermiT on DOID**: the same output, byte for byte, at the same speed or a little
  slower, and about 60% more memory. **On Uberon neither strategy finished**: both ran out of a 5 GB heap, individual
  reuse after 13 minutes and creation order after 1.5. No reasoner here classified Uberon in 6 GB except ELK.
- **Where it might fit later:** in place of HermiT, for small and medium ontologies beyond EL. Revisit if it
  classifies Uberon or gains an OWLAPI binding.

## Setup

One fresh container per run (`bench.sh`): 8 CPUs, 6 GB, no swap, no network, on an Apple M3 Mac (arm64). GNU
`time -v` gives wall time, peak RSS and CPU time (user + system). SABRINA: `sabrina-query --classify --workers 8`,
built from v1.4.9 with Lean 4.36.0 (the binary has no version flag). ROBOT:
`java -Xmx4g -XX:+ExitOnOutOfMemoryError -jar robot.jar -vv reason --axiom-generators "SubClass EquivalentClass
ClassAssertion"`. The axiom generators must be one quoted argument; unquoted, ROBOT fails with `UNKNOWN ARG ERROR`.

Inputs:

| Ontology | Release | Classes | Profile |
| --- | --- | --- | --- |
| cl-basic | 2026-11-13 | 3,976 | EL |
| doid-merged | 2026-11-30 | 19,874 | beyond EL |
| Uberon | 2026-11-05 (from S-1, and P-29a's OFN for SABRINA) | 152,849 concepts (SABRINA's count) | beyond EL |

`compare.py` and `compare_robot.py` compare hierarchies as the transitive closure of named-class subsumptions
(owl:Thing and owl:Nothing dropped), plus unsatisfiable and equivalent classes. `compare_output.py` compares the
reasoned files themselves.

## Results

### DOID

| Reasoner | Wall time | Peak RSS | CPU time |
| --- | --- | --- | --- |
| SABRINA | 1.74–1.76 s | 0.22–0.24 GB | 2.4–2.5 s |
| HermiT, creation order | 7.75–8.18 s | 0.91–0.95 GB | 20.7–22.6 s |
| HermiT, individual reuse | 8.53–11.84 s | 1.43–1.75 GB | 22.4–28.3 s |

Three runs each. ELK, through stock ROBOT, took 8–19 s at 0.7–1.1 GB. SABRINA writing Turtle (`--materialize`) took
2.3 s at 0.24 GB.

Hierarchies: 154,501 subsumption pairs over 19,874 classes for SABRINA and both HermiT strategies, with none only on
one side, and no unsatisfiable or equivalent classes. ELK has 19 fewer pairs.

### cl-basic (ROBOT: stock v1.9.11)

| Reasoner | Wall time | Peak RSS |
| --- | --- | --- |
| SABRINA | 0.23–0.33 s | 0.06 GB |
| ELK | 5.9–10.0 s | 0.36–0.39 GB |
| HermiT | 5.9–11.8 s | 0.59–0.60 GB |

Hierarchies: 41,442 pairs over 3,976 classes for all three, identical.

### Uberon

| Reasoner | Result |
| --- | --- |
| SABRINA | killed by the container out of memory (exit 137) after 1 min 36 s, at 5.98 GB; 222 CPU-s |
| HermiT, individual reuse | out of memory (5 GB heap) after 13 min 11 s, 973 CPU-s, mostly on one core |
| HermiT, creation order | out of memory (5 GB heap) after 1 min 33 s, 218 CPU-s |
| ELK (S-2) | about 13 s, 0.65 GB |
| stock HermiT (S-2) | out of memory at 16 GB after 8 min |
| ReasonReuse (S-2) | time limit after 1 h, 8 GB |

HermiT ran with `-Xmx5g` here, so that the heap, not the container, sets the limit, with a 30-minute timeout. Both
runs logged the strategy asked for, and both failed in ROBOT's unsatisfiable-class check, which classifies the
whole ontology, with `Terminating due to java.lang.OutOfMemoryError: Java heap space` (exit status 3).

SABRINA ran on `uberon.ofn` with `--trace`, which logs each stage with its time. It parsed the 98,183 axioms in 2 s
and took its general ("coupled") classifier, over 152,849 concepts; its modular path for large, mostly-EL ontologies
wasn't used. Saturation took 53 s, but left 50,057 of 56,919 nodes undecided, and SABRINA built none of its shared
models for them. It ran out of memory seconds into checking them class by class, after warming 512 cached models.
Docker here had about 8 GB in all, so it wasn't tried with more; memory was still rising fast when it was killed.
SABRINA's own roadmap lists `uberon-ext` as a timeout.

### Output files (DOID)

SABRINA's `--materialize` Turtle against ROBOT's `reasoned.ttl`, from `compare_output.py`:

| | Input | SABRINA | HermiT (ROBOT) |
| --- | --- | --- | --- |
| Triples | 339,240 | 252,135 | 341,602 |
| Axiom annotations (`owl:Axiom`) | 15,828 | **0** | 15,828 |
| Ontology header triples | 13 | 2 | 13 |
| Named `subClassOf` | 23,538 | 23,549 | 25,900 |
| `subPropertyOf` | 65 | 82 | 65 |

- Both add the same 11 inferred subclass links.
- SABRINA keeps all 188 asserted links that are redundant (implied by others); ROBOT removes them.
- ROBOT adds `subClassOf owl:Thing` to the 2,539 top-level classes.
- SABRINA adds 17 `subPropertyOf` links, all between object properties from RO. Each follows from a chain of 2 or 3
  asserted ones, for example `has symptom` → `has phenotype` → `has phenotype or disease`. Together with the asserted
  links, they make the whole transitive closure of the property hierarchy, except for the trivial links to
  `owl:topObjectProperty`.

### Shortcut links (DOID)

A shortcut is a link already implied by a longer path. Ideally a reasoner adds the inferred links that aren't
shortcuts, and no shortcuts. `count_shortcuts.py` counts them; ROBOT was also run with the `SubObjectProperty` axiom
generator added (`"SubClass EquivalentClass SubObjectProperty"`).

| Output | New `subClassOf` (shortcuts) | New `subPropertyOf` (shortcuts) | Asserted shortcuts |
| --- | --- | --- | --- |
| ROBOT + HermiT, class generators only | 11 (0) | 0 (0) | 188 `subClassOf` removed, 2 `subPropertyOf` kept |
| ROBOT + HermiT, with `SubObjectProperty` | 11 (0) | 0 (0) | the same |
| ROBOT + ELK, with `SubObjectProperty` | 0 (0) | 0 (0) | the same |
| SABRINA `--materialize` | 11 (0) | **17 (17)** | all kept |
| SABRINA `--materialize --inferred-only` | 11 (0) | **17 (17)** | 20 asserted `subPropertyOf` repeated |

- **Classes:** both add only the 11 non-shortcut links (ELK none, since all 11 are outside EL). ROBOT also removes
  shortcuts already asserted; `--remove-redundant-subclass-axioms false` keeps them.
- **Properties:** ROBOT asks the reasoner for direct superproperties only, so it never adds shortcuts. DOID's property
  hierarchy has no non-shortcut links left to infer, so ROBOT adds none, and all 17 of SABRINA's are shortcuts.
- **SABRINA has no option for this.** `--all-inferred` writes the whole `subClassOf` closure instead of direct
  parents; `--inferred-only` and `--types-only` don't change the property hierarchy. Matching ROBOT would need a
  post-processing step that drops new links implied by longer paths. Reported upstream as
  [sabrina-reasoner#1](https://github.com/TheHugoHypothesis/sabrina-reasoner/issues/1).

### Combining SABRINA's output with the input (DOID)

Merging the input with SABRINA's inferred axioms keeps everything the input has:

```sh
sabrina-query --materialize doid-merged.owl --inferred-only --format ttl -o inferred.ttl
robot merge --input doid-merged.owl --input inferred.ttl --output merged.ttl
```

The merge took about 6 s. `merged.ttl` has all of the input's triples, including the 15,828 axiom annotations and the
13 header triples, plus exactly 28 more: the 11 inferred `subClassOf` links and the 17 `subPropertyOf` shortcuts. The
20 asserted `subPropertyOf` links that `--inferred-only` repeats merge into the existing ones, with no duplicates.

What's left is removing shortcuts: SABRINA's 17, and the 188 asserted in DOID, which `robot reason` removes by default.
Removing exactly the links implied by a longer path of named links (the logic in `count_shortcuts.py`) gives the same
`subClassOf` links as ROBOT with HermiT, apart from the `subClassOf owl:Thing` links ROBOT adds to top-level classes.
That step needs a short script; ROBOT has no command for it:

- **`robot reduce` removes too much.** With ELK, it removed the 188 asserted shortcuts, but also `orofacial cleft` →
  `physical disorder` and `Klippel-Feil syndrome` → `physical disorder`, which `robot reason` keeps. Neither is a
  shortcut (no named class lies between), but each is entailed by the classes' logical definitions, and `reduce`
  removes any `subClassOf` axiom that the other axioms entail. Those classes would lose a parent in browl's tree.
- **`reduce` ignores `subPropertyOf`**, so the 17 property shortcuts stay.

## Reproducing

`fetch.sh` downloads cl-basic and DOID, builds the image (`Dockerfile`, with the 3.85 GB Lean toolchain) and builds
SABRINA v1.4.9 (about 4 minutes) and the ROBOT branch, all in Docker. Uberon comes from S-1 and P-29a. Then `run_onto.sh
doid-merged`, `run_onto.sh cl-basic` and `run_uberon.sh`; `table.sh 'rep*-doid-merged'` makes the tables. The scripts
were adapted from the scratch copies the runs used, to paths relative to this directory; they haven't been rerun
from here.
