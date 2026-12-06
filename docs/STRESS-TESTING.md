# Stress testing

Timing races, and tests that depend on their order or on another test's leftovers, can pass thousands of normal runs
and fail now and then in CI. `make stress` runs tests many times under harsher conditions, to find such flakes on
purpose. Each condition is a switch, off unless set, so `make test` is unchanged. [`CODING-STANDARDS.md`](CODING-STANDARDS.md)
(Tests) says when a change needs a stress run.

## Switches and what they expose

| Switch | What it does | What it exposes |
| --- | --- | --- |
| Repetition (`COUNT`) | Runs each test `COUNT` times (pytest-repeat), the copies in a row in one worker. | Rare timing flakes, given enough runs; tests that fail on their second run in a process, from state a module- or session-scoped fixture keeps. |
| `LATENCY` | The live server holds each response, pages and htmx fragments alike, for a random time in the range, after the app has answered. A test fails if a navigation of its `page` is aborted by another started while it was under way (`net::ERR_ABORTED`). | Tests and scripts that expect a response within a time, or one that still tells of the state when it arrives. Browser-side races like #203's too, with the HTTP cache on, as in a real browser; hence the check. |
| `NAV_DELAY` | The live server holds each response to a browser's navigation (a request with `Sec-Fetch-Mode: navigate`) for a random time in the range, after the app has answered, while the old page's scripts run on. Other requests, such as htmx's, aren't held, so polls go on meanwhile. With `LATENCY` too, a navigation gets both delays. The `page` fixture's HTTP cache is off (see below). A test fails if a navigation of its `page` is aborted by another started while it was under way (`net::ERR_ABORTED`). | Browser-side races between a page and the next one, like #203: a script that navigates again while a navigation is under way. A test that follows the navigations can pass regardless, hence the check. |
| `CPU_THROTTLE` | Slows the `page` fixture's Chromium down that many times (`Emulation.setCPUThrottlingRate`). | Tests that assume scripts run quickly: a wait or a short `expect` timeout that a busy runner's browser exceeds. |
| `TIME_SCALE` | Multiplies the tests' poll intervals, those given through `scaled` (`tests/stress.py`), e.g. by `0.5`. | Tests that pass only because an interval is generous, such as a fixed wait of one interval for something to happen. |
| `SHUFFLE` | Shuffles the tests' order with a seed, each module's tests together. | Tests that depend on another test having run first, or not, e.g. on a Fuseki dataset it leaves behind. |
| `TEST_WORKERS`, `TEST_DIST` | xdist's processes and `--dist`. | With `SHUFFLE`, other groupings of tests in a process; with more workers than cores, a starved machine. |

## Usage

```sh
make stress TESTS="tests/test_browser.py -k status" COUNT=30 NAV_DELAY=0-1000ms
```

| `make stress` variable | Default | `python -m tests.stress` option | Environment variable |
| --- | --- | --- | --- |
| `TESTS` | every test | the arguments left over, passed to pytest | |
| `COUNT` | `10` | `--count` | (pytest-repeat's `--count`) |
| `LATENCY` | off | `--latency` | `BROWL_TEST_LATENCY` |
| `NAV_DELAY` | off | `--nav-delay` | `BROWL_TEST_NAV_DELAY` |
| `CPU_THROTTLE` | off (`1`) | `--cpu-throttle` | `BROWL_TEST_CPU_THROTTLE` |
| `TIME_SCALE` | off (`1`) | `--time-scale` | `BROWL_TEST_TIME_SCALE` |
| `SHUFFLE` | off | `--shuffle` | `BROWL_TEST_SHUFFLE` |
| `TEST_WORKERS` | `4` | `--workers` | (xdist's `--numprocesses`) |
| `TEST_DIST` | `worksteal` | `--dist` | (xdist's `--dist`) |

`TESTS` takes pytest's arguments, e.g. `TESTS="-m 'browser or fuseki'"`.

- **With `make stress` or `python -m tests.stress`**, use the make variables or the options. Passing them as arguments
  (`make stress LATENCY=0-500ms`) is the intended form; setting them in the environment (`LATENCY=0-500ms make stress`)
  works too, as make reads the environment, but an exported one carries over into later runs.
- **The `BROWL_TEST_*` variables** are only for running pytest directly, e.g.
  `BROWL_TEST_NAV_DELAY=0-1000ms poetry run pytest tests/test_browser.py --count 5`; pytest's header shows those set.
  `make stress` ignores them, as it sets them from its own variables, and warns, at the start and after the summary, of
  each set to another value. An exported one also affects a plain `make test`.

- **Ranges** (`LATENCY`, `NAV_DELAY`): a time or a range of times, in `ms` or `s`: `0-500ms`, `0.1-1.5s`. A single
  time, e.g. `200ms`, is a fixed delay. Each request draws its own delay from the range.
- **`SHUFFLE`**: a seed, an integer, or `random` for a new one, which the run prints. The same seed gives the same
  order, in every worker.

## Output

The run ends with each test that failed at least once: failures over runs (skips not counted), the rate, and the
first failure's message, the highest rate first; then the switches set, the seed among them, and any warnings of
`BROWL_TEST_*` variables ignored. Each run's JUnit report
and the Playwright traces of its failed tests (`--tracing retain-on-failure`) are kept in
`stress-results/stress-<date>-<time>/`, which git ignores; open a trace with `poetry run playwright show-trace`.

## Workflow

1. Run a baseline: the tests repeated, no switches. A test that fails here fails on repetition alone.
2. Set one switch at a time, so a failure points at its cause. Browser and Fuseki tests (`-m 'browser or fuseki'`)
   are where timing flakes are; repeat only them to fit more runs in.
3. Combine the switches. A test that fails only when they're combined may just exceed a timeout, the browser and
   server both being slow, rather than have a race.
4. Reproduce a shuffled order with its seed: `SHUFFLE=<seed>`, with the same `TESTS`, `TEST_WORKERS` and `TEST_DIST`.
   Then narrow it to the two tests involved, run in that order with `TEST_WORKERS=0`.
5. Starve the machine: run more workers than it has cores (e.g. `TEST_WORKERS=32` on 12), or load it alongside with
   `stress-ng --cpu 0` (Homebrew's or the distribution's `stress-ng`). Setup timeouts, such as the live server's
   `WAIT_S` to start, show up first.

## Why `NAV_DELAY` turns off the HTTP cache

With #203's fix reverted, `NAV_DELAY` with the cache on failed `test_status_polls_while_running` in 0 of 30 runs, and
with it off in 24 of 30. So under `NAV_DELAY` the `page` fixture turns the cache off, through a CDP session
(`Network.setCacheDisabled`). This widens the race CI hit, a poll's redirect while the fresh page is under way, rather
than reproducing CI's exact timing.

Why the cache hides the race under `NAV_DELAY` isn't settled. Chromium's HTTP cache lock makes a request for a URL wait
while another request for it is under way, until that one's response headers arrive, and #203's polls are of the very
URL being navigated to; logs under `NAV_DELAY` showed such a poll held until the navigation's response. But it's no
guarantee: under `LATENCY`, with the cache on and the fix reverted, a poll sent after the navigation started got its
redirect first and aborted the navigation in 17 of 20 runs (#205).

## Limits

- `LATENCY` and `NAV_DELAY` delay only the live server's responses (`LiveServer`), to every page of the browser, those
  a test opens with `context.new_page()` included. Navigations a test answers itself, with `page.route`, aren't
  delayed, nor are pages from other servers, such as the `site` fixture's.
- The abort check, `NAV_DELAY`'s turning off the cache, and `CPU_THROTTLE` apply to the `page` fixture's page only:
  pages a test opens itself, with `context.new_page()`, get the server's delay, but keep their cache, and aren't checked
  or throttled.
- Under `NAV_DELAY`, the `page` fixture's page has no HTTP cache, so it fetches every script and stylesheet anew.
- Only `LATENCY` and `NAV_DELAY` fail a test whose navigation another aborts; without them such a race goes unnoticed
  if the test passes anyway, as `test_status_polls_while_running` does without #203's fix.
- In the runs for #206, a script's second navigation to the URL already being loaded aborted the first only once the
  page had had user activation, which Playwright's `page.evaluate` and clicks give it; without, Chromium ignored it.
  A test that only waits on a polling page may not show the race.
- The abort check fails a test whose navigation is aborted by another for any reason, such as a test that
  navigates again before a page has arrived on purpose; a test's own `route.abort()` isn't counted.
- `TIME_SCALE` scales only the intervals given through `scaled`.

## Recording findings

Record a flake on #205, the tests' audit, while it's open, or in a new issue (type Bug): the test, the switches and
seed, its failure rate in each configuration, and its failure message.
