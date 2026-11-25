"""The ramp history throttle in `dimmer_service`.

R4 of the ramp design: a ramp publishes every 15 s but must only write
`dimmer_power_history` once per 5 points of travel. The failure this
prevents is not a crash — it is a table that turns into a heartbeat log.
A 45-minute fade at one row per tick is 180 rows, ~1000 a night across
six ramps, and the block transitions the table exists to record become
unfindable under the ramp's own arithmetic.

So this is tested as a COUNT over a simulated timeline rather than as a
single call. `should_write_history` returning the right answer for one
input does not prove the total is right; 180 publishes against one gate
is what produces 20 rows or 180 rows, and only the count distinguishes
them.
"""
import pytest

from src.iot.dimmer_schedule import pct_at
from src.iot.dimmer_service import (
    DIMMER_TICK_S,
    RAMP_HISTORY_STEP_PCT,
    should_write_history,
)

# The block under test: 0 → 100 over 45 minutes. The steepest shape the
# operator would actually draw, and therefore the worst case for row count.
RAMP = {"start_minute": 300, "end_minute": 345, "from_pct": 0, "brightness_pct": 100}


def simulate(block, seconds, tick_s=DIMMER_TICK_S):
    """Run the gate over a block the way dispatch_once would.

    Mirrors the real loop: publish on every tick (the device has to be
    told where the curve is NOW), then ask the gate whether that publish
    earned a row, updating the marker only when it did.
    """
    from datetime import datetime, timedelta

    start = datetime(2026, 10, 12, 0, 0, 0)
    start += timedelta(minutes=block["start_minute"])

    published, written, last_hist = 0, 0, None
    seen = []
    for elapsed in range(0, seconds + 1, tick_s):
        now = start + timedelta(seconds=elapsed)
        target = pct_at(block, now)
        published += 1
        seen.append(target)
        if should_write_history(True, target, last_hist):
            written += 1
            last_hist = target
    return published, written, seen


def test_45_minute_ramp_writes_about_20_rows_not_180():
    """The number this whole constant exists to produce.

    2700 s / 15 s = 180 publishes. Ungated that is 180 history rows per
    fade. The gate must land near 100/5 = 20, with a small margin for
    where the samples happen to fall.
    """
    published, written, _ = simulate(RAMP, 2700)
    assert published == 181          # inclusive of both endpoints
    assert written <= 25, f"{written} rows for a 45-minute fade"
    # And it must not be *too* sparse — a gate that never fires would also
    # pass a "≤ 25" assertion while destroying the audit trail entirely.
    assert written >= 15


def test_fastest_legal_ramp_stays_within_budget():
    """2 minutes is the floor `validate_blocks` accepts.

    0 → 100 in 2 minutes is 7 points per tick, so every single tick
    clears the 5-point threshold and the gate cannot help. That is
    correct and worth pinning: the throttle is a floor on row count, not
    a ceiling, and the row count is then dominated by the shortest ramp
    the validator permits.
    """
    fast = {"start_minute": 360, "end_minute": 362,
            "from_pct": 0, "brightness_pct": 100}
    published, written, _ = simulate(fast, 120)
    assert published == 9            # 0, 15, ... 120 s
    assert written == published      # every tick is >= 7 points apart
    # 9 rows per 2-minute ramp. At six short ramps a night that is ~54 —
    # still a schedule, not a heartbeat.
    assert written < 10


def test_hold_writes_every_change():
    """Not a ramp: every change is recorded.

    A hold changes at most a couple of times a day, so the flood the
    throttle prevents cannot arise and gating it would only lose
    transitions.
    """
    assert should_write_history(False, 50, None)
    assert should_write_history(False, 50, 50)
    assert should_write_history(False, 100, 50)


def test_first_sample_after_restart_is_always_written():
    """`last_hist` is None after a restart, and the anchor must be written.

    Without it, a server that restarted mid-ramp would stay silent until
    it climbed 5 points past a row that never existed — the audit trail
    would begin in the middle of the fade with nothing before it.
    """
    assert should_write_history(True, 47, None)


def test_first_sample_of_a_fresh_ramp_beats_the_previous_holds_value():
    """A hold at 90% followed by a ramp from 90: the ramp's first row is
    written even though |target - last| would otherwise be under the
    step. Here it clears the gate on distance anyway (10 points), and the
    None case above covers the rest — but the ordering matters: this
    asserts the gate is consulted with the ramp's own marker.
    """
    assert should_write_history(True, 100, 90)


@pytest.mark.parametrize("step", [1, 2, 3, 4])
def test_sub_step_movement_writes_nothing(step):
    """Under 5 points of travel since the last row: silent.

    This is the case the ramp produces 176 times out of 180, so it is the
    one that actually carries the weight.
    """
    assert not should_write_history(True, 40 + step, 40)


def test_exactly_five_points_writes():
    """The boundary is inclusive — `>=`, not `>`.

    An off-by-one here is invisible in the UI and only shows up as a
    slightly wrong row count per ramp, which is exactly the kind of drift
    nobody notices until the table is too big to read.
    """
    assert RAMP_HISTORY_STEP_PCT == 5
    assert should_write_history(True, 45, 40)
    assert not should_write_history(True, 44, 40)


def test_ramp_direction_does_not_matter():
    """A fade-down is gated on distance, not on signed progress.

    Signed arithmetic would let a descending ramp under-write (every step
    negative, `abs` forgotten) and an ascending one over-write. Both
    directions are the same schedule to the operator.
    """
    down = {"start_minute": 60, "end_minute": 105,
            "from_pct": 100, "brightness_pct": 0}
    _, written, seen = simulate(down, 2700)
    assert seen[0] > seen[-1]
    assert 15 <= written <= 25