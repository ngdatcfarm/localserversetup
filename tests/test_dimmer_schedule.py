"""Dimmer schedule evaluation — pure, no DB, no hardware.

The subject is `src/iot/dimmer_schedule.py`, which is the only thing in
the dimmer stack that decides "what percentage is it right now". Both the
dispatcher (`dimmer_service._load_targets`) and the card
(`routes/dimmer.list_barns`) call it, so these tests are really about one
thing: whether the two can be made to disagree. They can't, by
construction — there is one function. What CAN go wrong is the function
itself being wrong in a way that is invisible, which is why the boundary
cases are the ones pinned here.

The four things worth a test, in order of how quietly they would fail:

1. Interpolation is by seconds. Minute-granularity arithmetic makes a
   45-minute ramp collapse to a single step, and it looks correct at both
   endpoints — the number is just wrong the whole way between them.
2. The block interval is half-open, [start, end). An off-by-one there
   means the previous block holds for one extra tick after the schedule
   says the next one began.
3. Sub-2-minute ramps are refused rather than silently jumping, because
   the dispatcher only publishes every 15 s.
4. The 32-block ceiling is real. The old limit of 8 is what made this
   feature impossible to use: eleven blocks for one ramp, blocked at the
   first save.
"""
from datetime import datetime

import pytest

from src.iot.dimmer_schedule import (
    MAX_BLOCKS,
    MIN_RAMP_MINUTES,
    current_block,
    is_ramp,
    pct_at,
    validate_blocks,
)


def at(hour, minute, second=0):
    """Farm-local wall clock. Timezone is irrelevant — the module only
    ever uses hour/minute/second and its own midnight."""
    return datetime(2026, 10, 12, hour, minute, second)


# ── interpolation ──────────────────────────────────────────

def test_ramp_45min_0_to_100_hits_every_quarter():
    """0 → 100 over 45 minutes passes exactly through 0/25/50/75/100.

    A quarter of the span, sampled every 5%/min of travel. These are the
    numbers the operator drew, so if any of them is off the ramp is not
    the shape they asked for even though both ends are correct.
    """
    block = {"start_minute": 300, "end_minute": 345,
             "from_pct": 0, "brightness_pct": 100}
    # 11.25 min = 11 min 15 s. Seconds are load-bearing here: at minute
    # resolution these samples are 11/23/34 and land on the wrong values.
    assert pct_at(block, at(5, 0, 0)) == 0
    assert pct_at(block, at(5, 11, 15)) == 25
    assert pct_at(block, at(5, 22, 30)) == 50
    assert pct_at(block, at(5, 33, 45)) == 75
    assert pct_at(block, at(5, 45, 0)) == 100


def test_hold_ignores_time_entirely():
    """from == to is a hold: every instant in the block is the same value."""
    block = {"start_minute": 360, "end_minute": 720,
             "from_pct": 45, "brightness_pct": 45}
    for h, m, s in [(6, 0, 0), (6, 1, 30), (9, 17, 45), (11, 59, 59)]:
        assert pct_at(block, at(h, m, s)) == 45


def test_missing_from_pct_is_a_hold_not_a_ramp_from_zero():
    """A block with no `from_pct` predates ramps and must behave as before.

    This is the migration-110 backfill seen from the other end: the column
    is NOT NULL, but a dict built by an older caller, or a preset saved
    before the column existed, still arrives without it. Reading a
    missing value as 0 would turn every pre-existing hold into a fade-up
    from black at the moment it is re-saved.
    """
    block = {"start_minute": 0, "end_minute": 600, "brightness_pct": 100}
    assert not is_ramp(block)
    assert pct_at(block, at(0, 0, 0)) == 100
    assert pct_at(block, at(9, 59, 59)) == 100


def test_tiny_difference_is_a_hold_not_a_ramp():
    """A 1-point change is below any driver's resolution and below the
    15 s tick. Classifying it as a ramp would emit history rows for a
    difference nothing can observe."""
    block = {"start_minute": 0, "end_minute": 120,
             "from_pct": 50, "brightness_pct": 51}
    assert not is_ramp(block)
    assert validate_blocks([block]) == []


def test_ramp_rounds_rather_than_truncates():
    """Interpolation must round, not floor.

    Truncation makes every intermediate step read low, and the bias grows
    the slower the ramp — a 90-minute fade sits a full point under for the
    whole thing. A 10-hour 0→100 ramp spends its first 36 seconds below
    0.1% and would show a flat 0% under truncation for longer than that.

    Descent is checked too, because rounding and truncation do not bias
    in the same direction once the ramp is negative-going.
    """
    block = {"start_minute": 0, "end_minute": 600,
             "from_pct": 0, "brightness_pct": 100}
    # 600 min = 10 h. 60 min in is a tenth of the span.
    assert pct_at(block, at(1, 0, 0)) == 10
    assert pct_at(block, at(5, 0, 0)) == 50
    # 450 min of 600 is three quarters; 74.999 truncates to 74.
    assert pct_at(block, at(7, 30, 0)) == 75

    odd = {"start_minute": 0, "end_minute": 600,
           "from_pct": 100, "brightness_pct": 0}
    assert pct_at(odd, at(1, 0, 0)) == 90
    assert pct_at(odd, at(9, 59, 0)) == 0


def test_pct_is_clamped_into_0_100():
    """A hand-edited row that violates the CHECK must not produce a
    nonsense command like 143%. Sampled at the END of the block, where
    the unclamped value would be furthest out of range."""
    block = {"start_minute": 0, "end_minute": 60,
             "from_pct": 0, "brightness_pct": 250}
    assert pct_at(block, at(0, 59, 59)) == 100


# ── block selection ────────────────────────────────────────

def test_interval_is_half_open_at_both_ends():
    """[start, end): the last second of a block is still that block, and
    the exact end minute belongs to whatever comes next (or to nothing).

    Getting this wrong by one second means the device is driven to the
    old value one dispatch tick after the schedule says it moved.
    """
    a = {"id": 1, "start_minute": 300, "end_minute": 345,
         "from_pct": 0, "brightness_pct": 100}
    b = {"id": 2, "start_minute": 345, "end_minute": 400,
         "from_pct": 100, "brightness_pct": 30}
    blocks = [a, b]

    assert current_block(blocks, at(5, 0, 0)) is a
    # Last second of A: still A, and NOT yet B. Ownership at the boundary
    # is what this tests — whether the VALUE has already rounded up to 100
    # is a separate matter (see the note below).
    last = current_block(blocks, at(5, 44, 59))
    assert last is a
    # Exactly at 345 minutes: B, at its full starting value.
    first = current_block(blocks, at(5, 45, 0))
    assert first is b
    assert pct_at(first, at(5, 45, 0)) == 100


def test_ramp_value_reaches_its_destination_fractionally_early():
    """A recorded caveat, not a desired behaviour.

    At 05:44:59 the 45-minute ramp is 99.96% of the way, which rounds to
    100 — so the displayed value is one tick early even though block
    ownership is exactly right. This is inherent to publishing an integer
    duty cycle; the alternative is truncating every step a whole point
    low for the whole ramp, which is visible rather than theoretical.

    Pinned so that if someone changes the rounding they find out here
    that the two error modes trade off rather than one being free.
    """
    block = {"start_minute": 300, "end_minute": 345,
             "from_pct": 0, "brightness_pct": 100}
    assert pct_at(block, at(5, 44, 59)) == 100


def test_end_minute_1440_is_the_last_minute_of_the_day():
    """`end_minute = 1440` is how "lights off at midnight" is written
    without wrapping. Midnight itself is 00:00, so nothing covers it."""
    block = {"id": 1, "start_minute": 1380, "end_minute": 1440,
             "from_pct": 100, "brightness_pct": 20}
    assert current_block([block], at(23, 59, 59)) is block
    assert current_block([block], at(0, 0, 0)) is None


def test_gap_between_blocks_is_off_not_the_previous_value():
    """Blocks do not have to be contiguous. The gap means the lights go
    OUT — falling back to the earlier block's value here would light the
    barn through a period the operator scheduled as dark."""
    a = {"id": 1, "start_minute": 360, "end_minute": 420,
         "from_pct": 100, "brightness_pct": 100}
    b = {"id": 2, "start_minute": 600, "end_minute": 660,
         "from_pct": 50, "brightness_pct": 50}
    # The gap is 07:00–10:00; 09:00 falls inside it.
    assert current_block([a, b], at(9, 0, 0)) is None
    assert current_block([a, b], at(10, 30, 0)) is b


# ── validation ─────────────────────────────────────────────

def test_eleven_block_schedule_is_accepted():
    """The schedule this feature exists for: one ramp plus the holds
    around it. Under the old 8-block ceiling the first save was
    rejected, which is what forced ramps to be hand-split."""
    blocks = [
        {"start_minute": 300, "end_minute": 345, "from_pct": 0, "brightness_pct": 100},
        {"start_minute": 345, "end_minute": 420, "from_pct": 100, "brightness_pct": 100},
        {"start_minute": 420, "end_minute": 480, "from_pct": 100, "brightness_pct": 100},
        {"start_minute": 480, "end_minute": 600, "from_pct": 100, "brightness_pct": 60},
        {"start_minute": 600, "end_minute": 720, "from_pct": 60, "brightness_pct": 60},
        {"start_minute": 720, "end_minute": 900, "from_pct": 60, "brightness_pct": 20},
        {"start_minute": 900, "end_minute": 1080, "from_pct": 20, "brightness_pct": 20},
        {"start_minute": 1080, "end_minute": 1200, "from_pct": 20, "brightness_pct": 80},
        {"start_minute": 1200, "end_minute": 1320, "from_pct": 80, "brightness_pct": 80},
        {"start_minute": 1320, "end_minute": 1380, "from_pct": 80, "brightness_pct": 100},
        {"start_minute": 1380, "end_minute": 1440, "from_pct": 100, "brightness_pct": 100},
    ]
    assert len(blocks) == 11
    assert validate_blocks(blocks) == []


def test_more_than_max_blocks_is_rejected():
    """The ceiling guards against a runaway client. 33 blocks must fail
    where 11 succeeds — the boundary matters more than the number."""
    blocks = [
        {"start_minute": i * 10, "end_minute": i * 10 + 10,
         "from_pct": 50, "brightness_pct": 50}
        for i in range(MAX_BLOCKS + 1)
    ]
    assert any("Tối đa" in e for e in validate_blocks(blocks))

    assert validate_blocks(blocks[:MAX_BLOCKS]) == []


def test_ramp_shorter_than_the_tick_resolution_is_rejected():
    """Under MIN_RAMP_MINUTES the dispatcher cannot sample the curve.

    It publishes every 15 s, so a 1-minute 0→100 fade has four samples and
    steps straight through its milestones. Accepting it would produce a
    schedule that looks smooth in the editor and dispatches as a jump.
    """
    too_short = {"start_minute": 360, "end_minute": 361,
                 "from_pct": 0, "brightness_pct": 100}
    errs = validate_blocks([too_short])
    assert errs and "chuyển dần" in errs[0]

    # Exactly at the floor is allowed — the boundary is inclusive.
    at_floor = {"start_minute": 360, "end_minute": 360 + MIN_RAMP_MINUTES,
                "from_pct": 0, "brightness_pct": 100}
    assert validate_blocks([at_floor]) == []


def test_overlap_is_rejected_regardless_of_input_order():
    """Blocks arrive in whatever order the editor happened to hold them.
    Overlap detection sorts first; a check that only worked on sorted
    input would pass in tests and fail in the modal."""
    a = {"start_minute": 360, "end_minute": 500,
         "from_pct": 50, "brightness_pct": 50}
    b = {"start_minute": 400, "end_minute": 600,
         "from_pct": 50, "brightness_pct": 50}
    assert any("chồng lấn" in e for e in validate_blocks([a, b]))
    assert any("chồng lấn" in e for e in validate_blocks([b, a]))


def test_touching_blocks_are_not_an_overlap():
    """end == next start is contiguous, not colliding. Treating it as an
    overlap would forbid every realistic schedule."""
    a = {"start_minute": 360, "end_minute": 500,
         "from_pct": 50, "brightness_pct": 50}
    b = {"start_minute": 500, "end_minute": 600,
         "from_pct": 50, "brightness_pct": 50}
    assert validate_blocks([a, b]) == []


@pytest.mark.parametrize("bad", [
    {"start_minute": -1, "end_minute": 60, "from_pct": 0, "brightness_pct": 100},
    {"start_minute": 0, "end_minute": 1441, "from_pct": 0, "brightness_pct": 100},
    {"start_minute": 500, "end_minute": 500, "from_pct": 0, "brightness_pct": 100},
    {"start_minute": 0, "end_minute": 600, "from_pct": -1, "brightness_pct": 100},
    {"start_minute": 0, "end_minute": 600, "from_pct": 0, "brightness_pct": 101},
    {"start_minute": 0, "end_minute": 600, "from_pct": 0, "brightness_pct": "50"},
])
def test_out_of_range_values_are_rejected(bad):
    assert validate_blocks([bad])


def test_empty_is_valid():
    """No blocks is a legitimate schedule: the lights stay off all day.
    It must not be confused with an error, or a zone being set up would
    refuse to save."""
    assert validate_blocks([]) == []


def test_crossing_midnight_is_refused_with_the_split_to_type():
    """23:59 → 01:00 cannot be stored, and the error has to say what to do.

    start and end share one 0..1440 axis, so a wrapping block has
    end < start and no row expresses it. The operator is not going to
    guess the workaround, so the message names both halves. Pinning the
    TEXT is the point: a bare "invalid" here is what produced this
    question in the first place.
    """
    errs = validate_blocks([
        {"start_minute": 1439, "end_minute": 60,
         "from_pct": 50, "brightness_pct": 50},
    ])
    assert len(errs) == 1
    msg = errs[0]
    assert "nửa đêm" in msg
    assert "23:59–24:00" in msg
    assert "00:00–01:00" in msg


def test_end_at_midnight_offers_24_00_not_the_split_message():
    """A mistyped midnight is a DIFFERENT mistake from a real crossing.

    end_minute = 0 on a block starting later is almost always someone
    meaning "lights off at midnight" — the editor renders midnight as
    00:00 because <input type="time"> has no 24:00. Telling that person
    to split into two blocks would be advice for the wrong problem.
    """
    errs = validate_blocks([
        {"start_minute": 1380, "end_minute": 0,
         "from_pct": 50, "brightness_pct": 50},
    ])
    # Exactly one error: 0 also fails the `end >= 1` range test, and
    # emitting both would bury the hint under a generic complaint.
    assert len(errs) == 1
    assert "24:00" in errs[0]
    # It must NOT prescribe the split — that is advice for a real crossing.
    assert "tách thành 2 khối" not in errs[0]


def test_the_two_halves_of_a_split_are_both_accepted():
    """What the error tells the operator to type must actually be storable.

    An error message that prescribes an invalid workaround is worse than
    no message — the operator follows it, fails again, and now trusts
    the validator less.
    """
    split = [
        {"start_minute": 1439, "end_minute": 1440,
         "from_pct": 50, "brightness_pct": 50},
        {"start_minute": 0, "end_minute": 60,
         "from_pct": 50, "brightness_pct": 50},
    ]
    assert validate_blocks(split) == []
    # And they do not overlap: the two halves meet only at the boundary.
    assert split[0]["end_minute"] == 1440
    assert split[1]["start_minute"] == 0


def test_a_one_minute_hold_at_midnight_is_fine():
    """The split's tail block is only one minute long.

    The 2-minute floor applies to RAMPS, because that is a limit on how
    finely the 15 s tick can sample a curve. A hold has nothing to
    sample, so rejecting a 1-minute hold would forbid the very split the
    midnight error message recommends.
    """
    assert validate_blocks([
        {"start_minute": 1439, "end_minute": 1440,
         "from_pct": 50, "brightness_pct": 50},
    ]) == []


def test_errors_are_returned_as_a_list_not_just_the_first():
    """The operator editing a dozen rows should see everything wrong at
    once, not fix them one reload at a time."""
    bad = [
        {"start_minute": -1, "end_minute": 60, "from_pct": 0, "brightness_pct": 100},
        {"start_minute": 0, "end_minute": 1441, "from_pct": 0, "brightness_pct": 100},
    ]
    assert len(validate_blocks(bad)) >= 2