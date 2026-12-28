"""Tests for the benchmark report's CPU figures (`scripts/benchmark_tools/report.py`)."""

import pytest

from scripts.benchmark_tools.report import cpu_use, phases


def sample(t: float, usage_s: float, periods: int, throttled: int) -> dict[str, object]:
    """Return a sample of one container, `app`."""
    return {"t": t, "app": {"usage_usec": int(usage_s * 1e6), "nr_periods": periods, "nr_throttled": throttled}}


def test_cpu_use_covers_only_the_phase() -> None:
    """Check that the cores and throttling come from the samples around the phase, not from those before or after."""
    samples = [sample(0, 0, 0, 0), sample(10, 1, 100, 0), sample(20, 16, 200, 25), sample(30, 36, 300, 125)]
    assert cpu_use(samples, "app", 10, 20) == pytest.approx((1.5, 0.25))


def test_cpu_use_without_a_limit() -> None:
    """Check that a container with no CPU limit, which has no periods, has no throttling."""
    assert cpu_use([sample(0, 0, 0, 0), sample(2, 1, 0, 0)], "app", 0, 2) == pytest.approx((0.5, 0.0))


def test_phases_follow_one_another() -> None:
    """Check that the load's stages are laid end to end from its start, then the Usage table and the queries."""
    result = {
        "started_at": 100.0,
        "finished_at": 110.0,
        "usage_table_at": 115.0,
        "stage_seconds": {"uploading": 1.0, "imports": 2.0, "reasoning": 0.0, "loading": 3.0, "pre-caching": 4.0},
        "queries": {"first views": {"autocomplete": {"start": 120.0, "end": 121.0}}},
    }
    assert [(start, end) for _, start, end in phases(result)] == [
        (100, 101), (101, 103), (103, 103), (103, 106), (106, 110), (110, 115), (120, 121)
    ]  # fmt: skip
