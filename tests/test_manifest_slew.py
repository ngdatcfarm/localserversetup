"""Two-tier MANIFEST control law (migrations 102 + 103, 2026-10-01).

The single flat `max_delta_per_cycle` the slew replaced capped every tick at
5%, so covering the 0% → 60% gap took twelve ticks — and each one was a tick
the zone spent still cold. Raising the cap alone is not the fix either: a 20%
step taken at 0.2 °C overshoots and starts the next swing. So the cap follows
the error.

The same split applies to the gain, and the second half of this file exists
because the slew alone did not fix anything. On the live zone the zone
dispatched 60% against a 56% anchor while half a degree cold, and the output
was 0.3% from its target — no slew cap binds at that distance, so the gain
was the real limit all along.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.iot.inverter_temp_controller import ManifestController  # noqa: E402


SETPOINT = 32.4
ANCHOR = 52.0


def make(**kw) -> ManifestController:
    """A controller with the shipped defaults, overridable per test."""
    opts = dict(
        setpoint=SETPOINT,
        p_star_pct=ANCHOR,
        kp_manifest=12.0,
        kp_far=40.0,
        deadband_c=0.15,
        corr_band_pct=60.0,
        fast_err_c=0.3,
        fast_step_pct=20.0,
        slow_step_pct=2.0,
        min_output_pct=0.0,
        max_output_pct=95.0,
        t_over_c=0.5,
    )
    opts.update(kw)
    return ManifestController(**opts)


def climb(c: ManifestController, temp: float, anchor: float,
          ticks: int = 12) -> list:
    """Feed one constant temperature and return the output each tick."""
    return [c(temp, anchor) for _ in range(ticks)]


# ── the fast tier ────────────────────────────────────────────────────

def test_cold_zone_climbs_to_anchor_in_few_ticks():
    """The whole point: 0% → anchor must not take a dozen ticks.

    Under the old flat 5%/tick cap this was 11 ticks to reach 52%.
    """
    c = make()
    c.sync_state_to_dispatched(0.0, SETPOINT - 1.4)

    outs = climb(c, SETPOINT - 1.4, ANCHOR)

    assert outs[0] == pytest.approx(20.0)          # first step is the full tier
    assert outs[1] == pytest.approx(40.0)
    assert outs[2] == pytest.approx(60.0)          # past the anchor already
    reached = next(i for i, v in enumerate(outs) if v >= ANCHOR)
    assert reached <= 3, f"took {reached} ticks to reach the anchor: {outs}"


def test_fast_step_is_never_exceeded_per_tick():
    c = make()
    c.sync_state_to_dispatched(0.0, SETPOINT - 3.0)
    outs = climb(c, SETPOINT - 3.0, ANCHOR)

    for prev, cur in zip(outs, outs[1:]):
        assert abs(cur - prev) <= 20.0 + 1e-9


# ── the slow tier ────────────────────────────────────────────────────

def test_near_setpoint_steps_at_most_slow_tier():
    """0.1 °C off target must not produce a 20% step."""
    c = make()
    c.sync_state_to_dispatched(70.0, SETPOINT + 0.1)
    outs = climb(c, SETPOINT + 0.1, ANCHOR)

    for prev, cur in zip(outs, outs[1:]):
        assert abs(cur - prev) <= 2.0 + 1e-9, f"slow tier breached: {outs}"


def test_zone_inside_deadband_holds_the_anchor():
    """Inside the deadband the output stands at P*, not at 0%.

    This is the behaviour the mode exists for — the reason it was built
    instead of leaving the zone on PLUS TIME. Started from 99% on purpose:
    the slow tier has to walk it all the way back, and it must land on
    P* rather than stalling short of it.
    """
    c = make()
    c.sync_state_to_dispatched(99.0, SETPOINT + 0.05)
    for _ in range(40):
        out = c(SETPOINT + 0.05, ANCHOR)
    assert out == pytest.approx(ANCHOR)


# ── the tier boundary ────────────────────────────────────────────────

def test_tier_switches_on_the_error_threshold():
    """Clear on each side of the threshold: fast above it, slow below.

    Straddles with a 0.05 °C margin rather than landing exactly on 0.30.
    At the exact boundary the comparison is decided by binary float — 32.4
    - 0.30 evaluates to an error a hair under 0.3 — so a test pinned to the
    threshold would be asserting on float representation, not on behaviour.
    """
    fast = make()
    fast.sync_state_to_dispatched(0.0, SETPOINT - 0.35)
    assert fast(SETPOINT - 0.35, ANCHOR) == pytest.approx(20.0)

    slow = make()
    slow.sync_state_to_dispatched(0.0, SETPOINT - 0.25)
    assert slow(SETPOINT - 0.25, ANCHOR) == pytest.approx(2.0)


def test_tier_applies_to_both_directions():
    """Too warm steps down just as hard as too cold steps up."""
    c = make()
    c.sync_state_to_dispatched(90.0, SETPOINT + 0.4)
    first = c(SETPOINT + 0.4, ANCHOR)
    assert first == pytest.approx(90.0 - 20.0)


def test_slow_tier_walks_back_down_to_the_anchor():
    """Coming off a fast excursion, the last approach is feathered."""
    c = make()
    c.sync_state_to_dispatched(90.0, SETPOINT + 0.1)
    outs = climb(c, SETPOINT + 0.1, ANCHOR, ticks=30)
    assert outs[-1] == pytest.approx(ANCHOR)


# ── protections that must survive the change ─────────────────────────

def test_over_temperature_cutoff_bypasses_both_tiers():
    """The cutoff is unconditional — no deadband, no slew.

    It is the one protection that does not depend on the anchor being
    right, so a faster slew must not make it reachable more slowly.
    """
    c = make()
    c.sync_state_to_dispatched(95.0, SETPOINT - 2.0)
    assert c(SETPOINT + 0.6, ANCHOR) == pytest.approx(0.0)


def test_output_stays_inside_the_rails_under_a_fast_tier():
    c = make()
    c.sync_state_to_dispatched(95.0, SETPOINT - 5.0)
    for out in climb(c, SETPOINT - 5.0, ANCHOR):
        assert 0.0 <= out <= 95.0


def test_sync_state_to_dispatched_is_bumpless():
    """Entry from an override lands exactly on the dispatched value."""
    c = make()
    c.sync_state_to_dispatched(37.0, SETPOINT - 1.0)
    out = c(SETPOINT - 1.0, ANCHOR)
    # One tier step from 37, not a jump straight to the target.
    assert out == pytest.approx(57.0)


# ── the two gains ────────────────────────────────────────────────────

def test_half_degree_cold_lifts_power_far_above_the_near_gain():
    """The live failure this fixes: err 0.5 °C used to yield +4.3%.

    At kp_manifest=12 that put the target 0.3% from where the output
    already was, so the zone sat on its anchor while clearly too cold and no
    slew cap was ever binding. The far gain has to produce a correction
    large enough to be worth acting on.
    """
    c = make()
    c.sync_state_to_dispatched(60.0, SETPOINT - 0.5)
    out = c(SETPOINT - 0.5, ANCHOR)

    near_only = 12.0 * (0.5 - 0.15)          # what the old single gain gave
    assert out > ANCHOR + near_only
    assert out == pytest.approx(ANCHOR + 40.0 * (0.5 - 0.15))


def test_near_band_keeps_the_low_gain():
    """Inside fast_err_c the zone must still settle, not lunge.

    Asserted on the correction rather than the output: the near tier also
    carries the 2%/tick slew, so the dispatched value is a slewed step away
    from the target and would hide which gain produced it.
    """
    c = make()
    c.sync_state_to_dispatched(60.0, SETPOINT - 0.25)
    c(SETPOINT - 0.25, ANCHOR)
    assert c.last_corr_pct == pytest.approx(12.0 * (0.25 - 0.15))


def test_far_gain_applies_to_a_warm_zone_too():
    """Too warm must be cut hard, not feathered by the near gain."""
    c = make()
    c.sync_state_to_dispatched(80.0, SETPOINT + 0.45)
    c(SETPOINT + 0.45, ANCHOR)
    assert c.last_corr_pct == pytest.approx(-40.0 * (0.45 - 0.15))


def test_far_correction_still_respects_the_band_and_the_rails():
    """A large error saturates the band, not past it."""
    c = make()
    c.sync_state_to_dispatched(0.0, SETPOINT - 4.0)
    for _ in range(30):
        out = c(SETPOINT - 4.0, ANCHOR)
    assert out == pytest.approx(95.0)   # max_output_pct, not 52 + 154


def test_gain_and_slew_agree_on_the_tier():
    """A zone must not get the far gain with the slow slew.

    They read one tier decision in the implementation; this pins the
    observable consequence. Far from target, the correction is large and the
    step is large, so the output closes most of the gap in one tick.
    """
    c = make()
    c.sync_state_to_dispatched(60.0, SETPOINT - 1.0)
    out = c(SETPOINT - 1.0, ANCHOR)
    # target would be 52 + 40*0.85 = 86; one fast step of 20 from 60 is 80.
    assert out == pytest.approx(80.0)


# ── the over-temperature latch ──────────────────────────────────────
#
# Zone 49 sat at 32.83 °C mean against a 32.90 °C threshold — 0.07 °C of
# margin, while the SHT40's own p10/p90 is ±0.34 °C. The un-latched cutoff
# crossed 89 times in one hour, slamming between min_output and the
# computed target on every reading.

def test_cutoff_latches_instead_of_chattering_on_noise():
    """A zone inside the noise band must not oscillate across the cutoff.

    The temperature walks up through the trigger and then wiggles just
    under it, which is exactly the SHT40's report of a zone sitting on the
    threshold. Only the first sample may cut.
    """
    c = make()
    trigger = SETPOINT + 0.5                      # 32.90
    c.sync_state_to_dispatched(30.0, SETPOINT - 0.5)
    outs = [c(trigger + 0.02, ANCHOR)]            # arm the latch
    for t in (trigger - 0.05, trigger - 0.10, trigger - 0.01,
              trigger - 0.15, trigger - 0.02):
        outs.append(c(t, ANCHOR))
    assert outs[0] == pytest.approx(0.0)
    assert all(o == pytest.approx(0.0) for o in outs[1:])


def test_cutoff_releases_only_below_the_release_threshold():
    """Release is a separate, lower threshold — not the trigger point.

    Two assertions, because the failure mode is asymmetric: releasing at
    the trigger would reintroduce the chatter, and never releasing would
    strand the zone at 0% forever.
    """
    c = make()
    trigger = SETPOINT + 0.5                      # 32.90
    release = trigger - 0.3                       # 32.60
    c.sync_state_to_dispatched(30.0, SETPOINT - 0.5)
    c(trigger + 0.02, ANCHOR)                     # latch
    assert c(release + 0.01, ANCHOR) == pytest.approx(0.0)   # still held
    assert c(release - 0.01, ANCHOR) > 0.0                   # released


def test_release_tick_slews_from_the_power_actually_applied():
    """`_current_output` must track min_output while latched.

    The slew block measures from `_current_output`. If the latched branch
    left it stale at its pre-cutoff value, the first released tick would
    step from a power the heater is not running — over-shooting by
    whatever the cutoff had removed.
    """
    c = make()
    trigger = SETPOINT + 0.5
    c.sync_state_to_dispatched(48.0, SETPOINT - 1.0)
    c(trigger + 0.5, ANCHOR)                      # latch, from 48%
    assert c._current_output == pytest.approx(0.0)
    out = c(32.0, ANCHOR)                         # released, far tier
    # err = +0.40 → far tier (fast_err_c = 0.3), e_eff = 0.25, corr = +10,
    # target = 62, and one fast step of 20 off the applied 0% gives 20.
    # With _current_output left stale at 48 this would have read 68.
    assert out == pytest.approx(20.0)
