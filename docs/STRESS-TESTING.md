# Stress testing

Timing races, and tests that depend on their order or on another test's leftovers, can pass thousands of normal runs
and fail now and then in CI. `make stress` runs tests many times under harsher conditions, to find such flakes on
purpose. Each condition is a switch, off unless set, so `make test` is unchanged.
[`CODING-STANDARDS.md`](CODING-STANDARDS.md) (Tests) says when a change needs a stress run.

## Switches and what they expose

| Switch | What it does | What it exposes |
| --- | --- | --- |
| Repetition (`COUNT`) | Runs each test `COUNT` times (pytest-repeat), the copies next to each other in collection; xdist may spread them over workers, and `SHUFFLE` mixes them into the module's other tests. | Rare timing flakes, given enough runs; tests that fail on a later run in a process, from state a module- or session-scoped fixture keeps. |
| `LATENCY` | The live server holds each response, pages and htmx fragments alike, for a random time in the range, after the app has answered. Turns on the abort check. | Tests and scripts that expect a response within a time, or one that still tells of the state when it arrives. Races between navigations like #203's, with the HTTP cache on, as in a real browser. |
| `NAV_DELAY` | The live server holds only responses to a browser's navigations (`Sec-Fetch-Mode: navigate`) for a random time in the range, while the old page's scripts and htmx polls run on. With `LATENCY` too, a navigation gets both delays. Turns the `page` fixture's HTTP cache off, and turns on the abort check. | Races between a page and the next one, like #203: a script that navigates again while a navigation is under way. |
| `CPU_THROTTLE` | Slows the `page` fixture's Chromium down that many times (`Emulation.setCPUThrottlingRate`). | Tests that assume scripts run quickly: a wait or a short `expect` timeout that a busy runner's browser exceeds. |
| `TIME_SCALE` | Multiplies the tests' poll intervals, those given through `scaled` (`tests/stress.py`), e.g. by `0.5`. | Tests that pass only because an interval is generous, such as a fixed wait of one interval for something to happen. |
| `SHUFFLE` | Shuffles the tests' order with a seed, each module's tests together. | Tests that depend on another test having run first, or not, e.g. on a Fuseki dataset it leaves behind. |

**The abort check:** under `LATENCY` or `NAV_DELAY`, the `page` fixture fails a test that otherwise passed if any
navigation of its page ended in `net::ERR_ABORTED`. That's usually one aborted by another started while it was under
way, which a test that follows the navigations, as with `expect_navigation`, can pass regardless:
`test_status_polls_while_running` does without #203's fix. Downloads, 204 responses and a test's own
`route.abort("aborted")` end so too; a plain `route.abort()` doesn't (`net::ERR_FAILED`).

**Chromium only:** `LATENCY`, `NAV_DELAY` and `CPU_THROTTLE` need Chromium (CDP sessions, `net::ERR_ABORTED`); under
another `--browser` (WebKit or Firefox), the `page` fixture fails every test that uses it.

**The cache under `NAV_DELAY`:** with #203's fix reverted, `NAV_DELAY` exposed the race in 0 of 30 runs with the cache
on, and 24 of 30 with it off (`Network.setCacheDisabled`). Why the cache hides it there, but not under `LATENCY`, isn't
known (#205).

## Usage

```sh
make stress TESTS="tests/test_browser.py -k status" COUNT=30 NAV_DELAY=0-1000ms
poetry run -- python -m tests.stress --count 30 --nav-delay 0-1000ms -- tests/test_browser.py -k status
```

| `make stress` variable | Default | `python -m tests.stress` option | Environment variable |
| --- | --- | --- | --- |
| `TESTS` | every test | the arguments after `--`, passed to pytest unchanged | |
| `COUNT` | `10` | `--count` | (pytest-repeat's `--count`) |
| `LATENCY` | off | `--latency` | `BROWL_TEST_LATENCY` |
| `NAV_DELAY` | off | `--nav-delay` | `BROWL_TEST_NAV_DELAY` |
| `CPU_THROTTLE` | off (`1`) | `--cpu-throttle` | `BROWL_TEST_CPU_THROTTLE` |
| `TIME_SCALE` | off (`1`) | `--time-scale` | `BROWL_TEST_TIME_SCALE` |
| `SHUFFLE` | off | `--shuffle` | `BROWL_TEST_SHUFFLE` |
| `TEST_WORKERS` | `4` | `--workers` (default: no xdist) | (xdist's `--numprocesses`) |
| `TEST_DIST` | `worksteal` | `--dist` (default: xdist's) | (xdist's `--dist`) |

- **`TESTS`** takes pytest's arguments, e.g. `TESTS="-m 'browser or fuseki'"`. Run directly, `python -m tests.stress`
  refuses an option of its own it doesn't know, and passes everything after the first `--` to pytest. Poetry needs its
  own `--` first, as above.
- **`TEST_WORKERS` and `TEST_DIST`** are `make test`'s too. They change which tests share a process; `TEST_WORKERS=0`
  runs them all in one.
- **Give the make variables as arguments.** Set in the environment, they work too, but an exported one carries over
  into later runs.
- **The `BROWL_TEST_*` variables** are for running pytest directly, e.g.
  `BROWL_TEST_NAV_DELAY=0-1000ms poetry run pytest tests/test_browser.py --count 5`. `make stress` sets them from its
  own variables, and warns of each it ignores; an exported one affects `make test` too.
- **Ranges** (`LATENCY`, `NAV_DELAY`): a time or a range of times, in `ms` or `s`: `0-500ms`, `0.1-1.5s`. A single
  time, e.g. `200ms`, is a fixed delay. Each request draws its own delay from the range.
- **Factors:** `CPU_THROTTLE` must be at least 1, and `TIME_SCALE` more than 0; a factor of 1 is off.
- **`SHUFFLE`**: a seed, a whole number, or `random` for a new one. The same seed gives the same order, in every worker.
- **Bad values** are refused: by `make stress` before the run, and at import when set through `BROWL_TEST_*`, naming
  the variable.

## Output

A run starts with its conditions, which pytest's header lists too: the switches on, the seed among them, or "none". A
range, even `LATENCY=0ms`, counts as on, as it turns on the abort check; a factor of 1 doesn't. The run ends with each
test that failed at least once: failures over runs (skips not counted), the rate, and the first failure's message, the
highest rate first; then the conditions again, and any warnings of `BROWL_TEST_*` variables ignored.

Each run's JUnit report and the Playwright traces of its failed tests (`--tracing retain-on-failure`) are kept in
`stress-results/stress-<date>-<time>-<microseconds>/`, which git ignores; open a trace with
`poetry run playwright show-trace`.

## Workflow

1. Run a baseline: the tests repeated, no switches. A test that fails here fails on repetition alone.
2. Set one switch at a time, so a failure points at its cause. Browser and Fuseki tests (`-m 'browser or fuseki'`)
   are where most timing flakes are; repeat only them to fit more runs in. Tests of subprocesses, such as
   `test_sandbox.py` and `test_robot.py`, have timing flakes too, but no switch slows a subprocess: for them, go
   straight to step 5.
3. Combine the switches. A test that fails only when they're combined may just exceed a timeout, the browser and
   server both being slow, rather than have a race; or have an order dependency, if `SHUFFLE` was among them.
4. Reproduce a shuffled order with its seed: `SHUFFLE=<seed>`, with the same `TESTS` and `COUNT`, since the copies
   are shuffled too. To see a seed's order, collect with it: `BROWL_TEST_SHUFFLE=<seed> poetry run pytest --co -q`
   with `TESTS` and `--count <COUNT>`. The seed fixes the order, but not which worker runs which test. To see what
   ran before a failure in its process, read the failing worker's sequence from `-v` output (`[gwN]`), or rerun with
   `TEST_WORKERS=0`, which runs the whole order in one process. Then narrow it to the two tests involved.
5. Starve the machine: run more workers than it has cores (e.g. `TEST_WORKERS=32` on 12), or load it alongside with
   `stress-ng --cpu 0` (Homebrew's or the distribution's `stress-ng`). Setup timeouts, such as the live server's
   `WAIT_S` to start, show up first.

## Limits

- `LATENCY` and `NAV_DELAY` delay only the live server's responses (`LiveServer`), to every page of the browser, those
  a test opens with `context.new_page()` included. Navigations a test answers itself, with `page.route`, aren't
  delayed, nor are pages from other servers, such as the `site` fixture's.
- The abort check, `NAV_DELAY`'s turning off the cache, and `CPU_THROTTLE` apply to the `page` fixture's page only.
  Under `NAV_DELAY` that page fetches every script and stylesheet anew.
- A script's second navigation aborted the first only once the page had had user activation. With #203's fix reverted,
  20 runs each, the test's navigation was aborted in none without activation, and in 12 to 16 with it, under either
  delay (#205). Playwright's clicks, `page.evaluate`, locator calls and so `expect` all give activation, so nearly
  every browser test has it; a test that makes none of these calls before a race won't show it.
- Without `LATENCY` or `NAV_DELAY`, a navigation aborted by another goes unnoticed if the test passes anyway.

## Recording findings

Record a flake on #205, the tests' audit, while it's open, or in a new issue (type Bug): the test, the switches and
seed, its failure rate in each configuration, and its failure message.
