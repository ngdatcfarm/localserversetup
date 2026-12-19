"""
Pure tests for the Cai-nhiệt (weaning) ramp helper (migration 140).

wean_level_pct derives the commanded level from the WALL CLOCK, so a
restart mid-ramp lands on the same rung and a restart after the ramp
keeps holding 0 — the S4 "chết im lặng" rule (never silently revert to
full PID heat on live chicks). No DB, no MQTT, no controller loop.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from src.iot.brooder_service import (  # noqa: E402
    wean_level_pct, WEAN_DEFAULT_RATE_PCT_PER_MIN,
    WEAN_MIN_RATE, WEAN_MAX_RATE,
)


def test_ramp_is_linear_in_elapsed_time():
    # 100% at 5%/min → 90% after 120 s, 50% after 600 s.
    assert wean_level_pct(100.0, 5.0, 0.0) == pytest.approx(100.0)
    assert wean_level_pct(100.0, 5.0, 120.0) == pytest.approx(90.0)
    assert wean_level_pct(100.0, 5.0, 600.0) == pytest.approx(50.0)


def test_floor_clamps_at_zero_and_never_goes_negative():
    assert wean_level_pct(100.0, 5.0, 1200.0) == pytest.approx(0.0)
    assert wean_level_pct(100.0, 5.0, 99999.0) == 0.0     # long after → 0
    assert wean_level_pct(20.0, 5.0, 1200.0) == 0.0       # small start too


def test_restart_position_is_wall_clock_derived():
    """The exact restart property: same elapsed → same rung, regardless
    of when the controller process was (re)started. from_pct comes from
    the persisted power_pct column, so re-deriving is deterministic."""
    a = wean_level_pct(83.0, 5.0, 300.0)
    b = wean_level_pct(83.0, 5.0, 300.0)
    assert a == b == pytest.approx(58.0)


def test_zero_from_holds_zero():
    assert wean_level_pct(0.0, 5.0, 120.0) == 0.0


def test_rate_constants_sane():
    assert WEAN_MIN_RATE <= WEAN_DEFAULT_RATE_PCT_PER_MIN <= WEAN_MAX_RATE
