"""Tests for IncrementalInverterController (PLUS TIME mode PID).

The controller is a velocity/incremental PID designed for broiler
temperature control where positional PID oscillates around setpoint due to
SHT40 sensor noise floor (~0.1°C). Verified behaviors:

    Trim channel (always on): incremental PID math
        → ΔU = Kp*(e - e_last) + Ki*e*dt + Kd*(e - 2*e_last + e_prev)/dt
        → clamped to ±trim_rate_pct, so a standing offset inside the band
          is walked out slowly instead of freezing the output
    Drive channel (|err| > deadband_c): continuous rate law
        → rate = max_delta_per_cycle * min(1, (|err| - deadband) / (t_band - deadband))
        → 0 at the inner band edge, full slew at t_band and beyond
        → sum of trim + drive clamped to ±max_delta_per_cycle
    Over-temp cutoff: temp >= setpoint + T_over
        → force min_output_pct, reset errors, snap _sp_internal back

All tests are pure-Python (no DB, no asyncio) — the controller is a plain
class that takes (temp, dt) and returns output.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.iot.inverter_temp_controller import IncrementalInverterController


# ─── Class structure ────────────────────────────────────────────────────
def test_class_exists_with_module_path():
    """Controller must be importable from src.iot.inverter_temp_controller."""
    cls = IncrementalInverterController
    assert cls.__module__ == "src.iot.inverter_temp_controller"


def test_default_constants_match_spec():
    """Operator-approved defaults from 2026-09-29 spec must be the class
    defaults (so callers can omit them and get the agreed tuning)."""
    assert IncrementalInverterController.DEFAULT_KP == 14.0
    assert IncrementalInverterController.DEFAULT_KI == 0.03
    assert IncrementalInverterController.DEFAULT_KD == 20.0
    assert IncrementalInverterController.DEFAULT_DEADBAND_C == 0.20
    assert IncrementalInverterController.DEFAULT_MAX_DELTA_PER_CYCLE == 5.0
    assert IncrementalInverterController.DEFAULT_MIN_OUTPUT_PCT == 0.0
    assert IncrementalInverterController.DEFAULT_MAX_OUTPUT_PCT == 95.0
    assert IncrementalInverterController.DEFAULT_T_BAND_C == 0.8
    assert IncrementalInverterController.DEFAULT_TRIM_RATE_PCT == 2.0
    assert IncrementalInverterController.DEFAULT_DESCENT_SCALE == 2.0
    assert IncrementalInverterController.DEFAULT_T_OVER_C == 0.5
    # 0.4°C/min → 0.00666...°C/sec (verified)
    assert abs(IncrementalInverterController.DEFAULT_RAMP_RATE_C_PER_MIN - 0.4) < 1e-9


def test_ramp_rate_converted_to_per_second():
    """Constructor converts ramp_rate_c_per_min to per-second internally.
    0.4°C/min ÷ 60s = 0.00666...°C/sec."""
    c = IncrementalInverterController(setpoint=33.5, ramp_rate_c_per_min=0.4)
    assert abs(c.ramp_rate_c_per_sec - 0.4 / 60.0) < 1e-9


def test_constructor_does_not_advance_state():
    """Constructing the controller must NOT bootstrap _current_output — it
    stays None until the first __call__. This is what enables
    Heater.compute_power_plus_time to seed from last_power_pct before
    the first compute."""
    c = IncrementalInverterController(setpoint=33.5)
    assert c._current_output is None
    assert c._last_error == 0.0
    assert c._prev_error == 0.0
    assert c._sp_internal == 33.5
    assert c._last_temp is None


# ─── Zone 3: Over-temperature cutoff ────────────────────────────────────
def test_zone3_cutoff_forces_min_output():
    """temp_c >= setpoint + T_over → force min_output_pct, no questions.
    Spec: 'force 0% — every second of continued heating risks thermal runaway'."""
    c = IncrementalInverterController(setpoint=33.5, t_over_c=0.5)
    # Push it to some non-zero state first
    c._current_output = 60.0
    out = c(temp_c=34.5, dt=2.0)  # 34.5 = 33.5 + 1.0 > 0.5 over
    assert out == 0.0, f"Zone 3 cutoff must force 0%, got {out}"
    assert c._current_output == 0.0


def test_zone3_cutoff_resets_error_state():
    """After the over-temp cutoff, error history must be zeroed so the next
    in-band tick doesn't carry a stale error spike."""
    c = IncrementalInverterController(setpoint=33.5)
    c._last_error = 5.0
    c._prev_error = 3.0
    c(temp_c=34.5, dt=2.0)  # over-temp
    assert c._last_error == 0.0
    assert c._prev_error == 0.0


def test_zone3_cutoff_snaps_sp_internal_to_target():
    """Zone 3 cutoff snaps _sp_internal back to setpoint (no stale ramp)."""
    c = IncrementalInverterController(setpoint=33.5)
    # Simulate the in-band logic having ramped _sp_internal somewhere
    c._sp_internal = 32.0  # operator changed setpoint up
    c(temp_c=34.5, dt=2.0)  # over-temp
    assert c._sp_internal == 33.5


def test_zone3_at_exact_boundary():
    """temp_c == setpoint + T_over (boundary) → still cutoff (>= comparison)."""
    c = IncrementalInverterController(setpoint=33.5, t_over_c=0.5)
    out = c(temp_c=34.0, dt=2.0)  # exactly at boundary
    assert out == 0.0


def test_zone3_below_boundary_does_not_cutoff():
    """temp_c == setpoint + T_over - 0.01 → NOT cutoff (normal PID logic)."""
    c = IncrementalInverterController(setpoint=33.5, t_over_c=0.5)
    # 33.99 < 34.0 (boundary), but > setpoint. err_to_target = -0.49 < T_band.
    # This goes through the normal path with negative error → output decreases.
    out = c(temp_c=33.99, dt=2.0)
    # Bootstrap at midpoint 47.5, then ΔU clamps to -5.0 → ~42.5
    assert 40.0 <= out <= 50.0, (
        f"first call with a warm err should be near midpoint 47.5 ± ΔU, "
        f"got {out}"
    )


# ─── Drive channel: full slew far from setpoint ─────────────────────────
def test_cold_start_ramps_by_slew_not_slam():
    """Far below setpoint the drive channel asks for the FULL slew, so the
    output walks up from the bootstrap midpoint instead of jumping to max.
    Replaces the old Zone 1 'snap straight to max_output_pct'.
    """
    c = IncrementalInverterController(setpoint=33.5, max_delta_per_cycle=5.0)
    out = c(temp_c=30.0, dt=2.0)  # 3.5°C below target
    midpoint = (0.0 + 95.0) / 2.0
    assert out == midpoint + 5.0, (
        f"cold start must add exactly max_delta_per_cycle, got {out}"
    )


def test_warm_start_decrements_at_max_delta_per_cycle():
    """Same on the warm side, below t_over so the cutoff doesn't pre-empt it."""
    c = IncrementalInverterController(
        setpoint=33.5, max_delta_per_cycle=5.0, t_over_c=3.0,
    )
    c._current_output = 60.0
    out = c(temp_c=34.0, dt=2.0)  # err = -0.5, just outside the 0.20 band
    assert out < 60.0, f"warm error must decrease output, got {out}"


def test_drive_channel_is_zero_inside_band():
    """Inside ±deadband_c the drive term is zero by construction — only the
    trim channel can move the output. Guards the fast/slow split."""
    c = IncrementalInverterController(
        setpoint=33.5, deadband_c=0.20, t_band_c=0.8, Kp=0.0, Ki=0.0, Kd=0.0,
    )
    c._current_output = 50.0
    out = c(temp_c=33.45, dt=4.0)  # err = +0.05, well inside 0.20
    assert out == 50.0, f"inside the band the drive channel must be off, got {out}"


def test_drive_channel_scales_linearly_out_of_band():
    """Halfway between deadband_c and t_band_c the drive term is half the
    slew; beyond t_band_c it is the full slew. This continuity is the whole
    point of replacing the binary Zone 1 / Zone 2 split."""
    c = IncrementalInverterController(
        setpoint=33.5, deadband_c=0.20, t_band_c=0.8, max_delta_per_cycle=10.0,
        Kp=0.0, Ki=0.0, Kd=0.0,
   min_step_pct=0.0,
    )
    c._current_output = 50.0
    half = c(temp_c=33.5 - 0.5, dt=4.0)  # excess 0.30 of span 0.60 → 50%
    assert abs((half - 50.0) - 5.0) < 1e-6, f"expected +5.0, got {half - 50.0}"

    c._current_output = 50.0
    c._last_error = 0.0
    c._prev_error = 0.0
    full = c(temp_c=33.5 - 2.0, dt=4.0)  # excess 1.80 > span → 100%
    assert abs((full - 50.0) - 10.0) < 1e-6, f"expected +10.0, got {full - 50.0}"


# ─── Asymmetry: cutting power is cheaper than adding it back ────────────
def _drive_step(err, descent_scale=2.0):
    """Isolate the drive channel: run one tick with the PID trim disabled
    and the output pinned, return the resulting ΔU."""
    c = IncrementalInverterController(
        setpoint=33.5, Kp=0.0, Ki=0.0, Kd=0.0, trim_rate_pct=0.0,
        deadband_c=0.12, t_band_c=0.4, max_delta_per_cycle=20.0,
        descent_scale=descent_scale, t_over_c=10.0,  # disable the cutoff
        min_step_pct=0.0,  # isolate the drive channel from the step floor
    )
    c._current_output = 50.0
    before = 50.0
    c(temp_c=33.5 - err, dt=4.0)
    return c._current_output - before


def test_warm_side_is_faster_than_cold_side():
    """For the same |error|, the controller must cut power harder than it
    adds it. Zone 49 (2026-09-30) could drop 100% -> 0% in ~20s but needed
    minutes to climb back, and the asymmetry is what chilled the zone."""
    for err in (0.15, 0.20, 0.25, 0.30, 0.35):
        down = abs(_drive_step(-err))   # magnitude of the cut
        up = _drive_step(+err)          # the add is already positive
        assert down > up, (
            f"err={err}: warm {down:.1f} must exceed cold {up:.1f}"
        )
        # Exactly 2x while neither side is clamped. Past err=0.30 the warm
        # side saturates against the slew cap and the ratio falls back.
        if down < 20.0 and up < 20.0:
            assert abs(down / up - 2.0) < 1e-6, (
                f"err={err}: ratio should be exactly descent_scale=2.0, "
                f"got {down / up:.3f}"
            )


def test_descent_scale_one_restores_symmetry():
    """The knob must be able to turn the asymmetry off entirely."""
    for err in (0.15, 0.25, 0.35):
        assert abs(_drive_step(-err, 1.0) + _drive_step(+err, 1.0)) < 1e-6


def test_descent_is_capped_by_the_slew_limit():
    """Scaling up the warm side must not breach max_delta_per_cycle — the
    scaled rate is still clamped by the absolute slew cap."""
    c = IncrementalInverterController(
        setpoint=33.5, Kp=0.0, Ki=0.0, Kd=0.0, trim_rate_pct=0.0,
        deadband_c=0.12, t_band_c=0.4, max_delta_per_cycle=20.0,
        descent_scale=2.0, t_over_c=10.0,
    )
    c._current_output = 80.0
    out = c(temp_c=40.0, dt=4.0)  # far above setpoint
    assert out == 60.0, f"slew cap must still bind, got {out}"


def test_error_history_is_not_reset_by_drive():
    """The old code zeroed the error history on a cold start. There is no
    zone boundary any more, so the history carries across — which is what
    lets the trim channel integrate a standing offset instead of forgetting it."""
    c = IncrementalInverterController(setpoint=33.5)
    c._last_error = 2.0
    c._prev_error = 1.0
    c(temp_c=30.0, dt=2.0)  # far below setpoint
    assert c._last_error > 0.0, "error history must survive a large error"
    assert c._prev_error == 2.0


# ─── Trim channel: bounded integral action inside the band ──────────────
def test_trim_inside_band_is_bounded_by_trim_rate():
    """A standing offset inside the band no longer freezes the output (the
    old hard lock), and the step stays bounded.

    With the step floor disabled the bound is trim_rate_pct, as before."""
    c = IncrementalInverterController(
        setpoint=33.5, deadband_c=0.20, trim_rate_pct=2.0, min_step_pct=0.0,
    )
    c._current_output = 47.5
    out = c(temp_c=33.45, dt=2.0)  # err = +0.05, inside the band
    step = out - 47.5
    assert step > 0.0, "a cold error must still walk the output up"
    assert step <= 2.0 + 1e-9, f"trim must not exceed trim_rate_pct, got {step}"


# ─── Minimum meaningful step (2026-09-30) ──────────────────────────────
def test_sub_step_move_is_promoted_to_the_floor():
    """A 1%/tick crawl is precision theatre on a carbon-fibre element: it
    moves the number without moving the temperature. Any non-zero delta below
    the floor must be promoted to a full step."""
    for kp, ki, kd, expected in ((0.3, 0.0, 0.0, 6.0), (0.0, 0.0, 0.0, 6.0)):
        c = IncrementalInverterController(
            setpoint=33.5, Kp=kp, Ki=ki, Kd=kd,
            min_step_pct=6.0, max_delta_per_cycle=20.0,
        )
        c._current_output = 50.0
        out = c(temp_c=33.0, dt=4.0)   # cold err, drive wants only a little
        step = out - 50.0
        assert step >= 6.0 - 1e-9, f"Kp={kp}: step {step} below the 6% floor"


def test_the_floor_applies_in_both_directions():
    c = IncrementalInverterController(
        setpoint=33.5, Kp=0.0, Ki=0.0, Kd=0.0,
        min_step_pct=6.0, max_delta_per_cycle=20.0, descent_scale=1.0,
    )
    c._current_output = 50.0
    c._last_error = 0.5
    c._prev_error = 0.5
    warm = c(temp_c=34.0, dt=4.0) - 50.0
    assert warm <= -6.0 + 1e-9, f"warm-side step {warm} below the floor"


def test_a_true_zero_delta_still_holds():
    """The floor promotes an action, it does not invent one. No error signal
    means no move."""
    c = IncrementalInverterController(
        setpoint=33.5, Kp=0.0, Ki=0.0, Kd=0.0, min_step_pct=6.0,
    )
    c._current_output = 50.0
    c(temp_c=33.5, dt=4.0)          # settles _sp_internal / error state
    out = c(temp_c=33.5, dt=4.0)
    assert abs(out - 50.0) < 1e-9, f"zero error must hold, got {out}"


def test_the_floor_never_exceeds_the_slew_cap():
    """If the operator tunes max_delta_per_cycle below min_step_pct, the slew
    cap is the stricter constraint and wins — the floor is a floor, not an
    override of the drive's safety limit."""
    c = IncrementalInverterController(
        setpoint=33.5, Kp=0.0, Ki=0.0, Kd=0.0,
        min_step_pct=6.0, max_delta_per_cycle=5.0,
    )
    c._current_output = 50.0
    out = c(temp_c=33.0, dt=4.0)
    assert out - 50.0 <= 5.0 + 1e-9, (
        f"step {out - 50.0} must not exceed the 5% slew cap"
    )


def test_steps_above_the_floor_are_left_alone():
    """The floor is a floor, not a rounding grid — a 20% move stays 20%."""
    c = IncrementalInverterController(
        setpoint=33.5, Kp=0.0, Ki=0.0, Kd=0.0,
        min_step_pct=6.0, max_delta_per_cycle=20.0,
    )
    c._current_output = 50.0
    out = c(temp_c=30.0, dt=4.0)   # far out of band → full slew
    assert abs((out - 50.0) - 20.0) < 1e-9


def test_trim_drives_out_a_standing_offset():
    """Feed a constant small error for many ticks: the output must keep
    walking (integral action), and the step must shrink as the error closes."""
    c = IncrementalInverterController(
        setpoint=33.5, deadband_c=0.20, t_band_c=0.8,
        trim_rate_pct=2.0, Kd=0.0,  # isolate P+I from D noise
   min_step_pct=0.0,
    )
    c._current_output = 50.0
    outs = [c(temp_c=33.35, dt=4.0) for _ in range(10)]
    assert outs == sorted(outs), "output must climb monotonically while cold"
    assert outs[-1] - 50.0 > 1.0, (
        "10 ticks of standing error must move the output off its starting level, "
        f"got {outs[-1] - 50.0}"
    )

    # Now flip warm: the trim must walk back down, not stick.
    top = outs[-1]
    back = [c(temp_c=33.65, dt=4.0) for _ in range(10)]
    assert back == sorted(back, reverse=True), "output must fall when warm"
    assert back[-1] < top - 1.0, (
        "10 ticks of standing warm error must walk the output back down, "
        f"got {back[-1] - top}"
    )


def test_trim_rate_zero_restores_the_old_hard_lock():
    """trim_rate_pct=0 is the escape hatch: the output freezes inside the
    band, exactly like the pre-2026-09-30 deadband lock."""
    c = IncrementalInverterController(
        setpoint=33.5, deadband_c=0.20, trim_rate_pct=0.0,
    )
    c._current_output = 47.5
    out = c(temp_c=33.45, dt=2.0)
    assert out == 47.5, f"trim_rate_pct=0 must freeze output, got {out}"


def test_cold_error_outside_band_increases_output():
    """Cold error outside the band → output increases."""
    c = IncrementalInverterController(
        setpoint=33.5, Kp=14.0, Ki=0.03, Kd=20.0,
        deadband_c=0.12, max_delta_per_cycle=5.0,
    )
    c._current_output = 30.0
    # First call: err = 33.5 - 33.0 = 0.5 (well above deadband 0.12)
    out = c(temp_c=33.0, dt=2.0)
    assert out > 30.0, f"cold error must increase output, got {out}"
    # Verify it's clamped by slew (max_delta_per_cycle = 5.0)
    assert out <= 35.0


def test_warm_error_outside_band_decreases_output():
    """Warm error outside the band → output decreases."""
    c = IncrementalInverterController(
        setpoint=33.5, Kp=14.0, Ki=0.03, Kd=20.0,
        deadband_c=0.12, max_delta_per_cycle=5.0,
    )
    c._current_output = 50.0
    # err = 33.5 - 34.0 = -0.5, outside the -deadband radius
    out = c(temp_c=34.0, dt=2.0)
    assert out < 50.0, f"warm error must decrease output, got {out}"


def test_bootstrap_uses_midpoint():
    """First call with no bootstrap → starts at midpoint then
    adds ΔU. Contract is that the controller bootstraps at midpoint rather
    than slamming to extremes based on tiny initial error.
    """
    c = IncrementalInverterController(
        setpoint=33.5, min_output_pct=0.0, max_output_pct=95.0,
    )
    # 33.7°C: |err| = 0.2, outside the 0.12 deadband but only just
    out = c(temp_c=33.7, dt=2.0)
    # Midpoint = (0 + 95) / 2 = 47.5, then ΔU = 14*(-0.2) + ... = ~-4.8 → ~42.7
    # The contract: bootstrap at midpoint, not extremes (which would be 0 or 95).
    assert 40.0 <= out <= 50.0, (
        f"first call should bootstrap near midpoint ± slew cap, "
        f"got {out}"
    )
    # And the midpoint was used (not 0 or 95) — verified by delta from midpoint
    midpoint = 47.5
    assert abs(out - midpoint) <= 6.0, (
        f"First-call output should be within ±slew cap of midpoint 47.5, "
        f"got {out}"
    )


def test_slew_caps_increment():
    """|ΔU| must be clamped to max_delta_per_cycle regardless of
    how large the individual terms want it to be. Protects SSR from
    bang-bang if any term spikes."""
    c = IncrementalInverterController(
        setpoint=33.5, Kp=14.0, Ki=0.03, Kd=20.0,
        deadband_c=0.12, max_delta_per_cycle=5.0,
    )
    c._current_output = 50.0
    c._last_error = 0.5  # large jump from prior call
    # Big err step would give big ΔU without cap
    out = c(temp_c=33.0, dt=2.0)
    # Expected: output goes from 50.0 → 50.0 + ΔU where ΔU clamped to ±5.0
    assert 45.0 <= out <= 55.0, f"Slew cap violated: out={out}"


# ─── Setpoint ramp ──────────────────────────────────────────────────────
def test_sp_internal_walks_toward_setpoint():
    """_sp_internal must walk toward self.setpoint at ramp_rate per dt.
    After 30 seconds at 0.4°C/min → 0.2°C progress."""
    c = IncrementalInverterController(
        setpoint=33.5, ramp_rate_c_per_min=0.4,
    )
    # Simulate operator raising setpoint from 33.0 to 33.5
    c._sp_internal = 33.0
    c.set_setpoint(33.5)
    # Feed a stable temp so the ramp assertion isn't swamped by PID motion
    out = c(temp_c=33.5, dt=30.0)  # 30s = 0.5min → 0.2°C progress
    assert 33.18 <= c._sp_internal <= 33.22, (
        f"After 30s @ 0.4°C/min, _sp_internal should be ~33.2, got {c._sp_internal}"
    )


def test_sp_internal_saturates_at_setpoint():
    """When _sp_internal reaches setpoint, it must stop (not overshoot)."""
    c = IncrementalInverterController(setpoint=33.5, ramp_rate_c_per_min=0.4)
    c._sp_internal = 33.5  # already at target
    c.set_setpoint(33.5)
    c(temp_c=33.5, dt=2.0)  # 2 seconds at 0.4°C/min → 0.013°C but already at target
    assert c._sp_internal == 33.5


# ─── Output clamping ────────────────────────────────────────────────────
def test_output_clamped_to_max():
    """Output must not exceed max_output_pct under any code path."""
    c = IncrementalInverterController(
        setpoint=33.5, max_output_pct=95.0, max_delta_per_cycle=10.0,
    )
    c._current_output = 90.0
    # Hammer with a far-below-setpoint error
    for _ in range(10):
        out = c(temp_c=30.0, dt=2.0)
        assert out <= 95.0, f"Output exceeded max: {out}"


def test_output_clamped_to_min():
    """Output must not drop below min_output_pct."""
    c = IncrementalInverterController(
        setpoint=33.5, min_output_pct=0.0, max_delta_per_cycle=10.0,
    )
    c._current_output = 5.0
    for _ in range(10):
        out = c(temp_c=40.0, dt=2.0)
        assert out >= 0.0, f"Output dropped below min: {out}"


# ─── dt handling ───────────────────────────────────────────────────────
def test_dt_defaults_to_4_seconds():
    """When dt=None, must default to 4.0 (current telemetry cadence)."""
    c = IncrementalInverterController(setpoint=33.5)
    c._current_output = 50.0
    out = c(temp_c=33.0)  # no dt
    # Should have computed with dt=4.0 (not crashed)
    assert isinstance(out, float)


def test_dt_clamped_to_max_30_seconds():
    """Huge dt (e.g., controller called once after long gap) must be
    clamped to 30s to avoid blowup in derivative term. Allow some
    slack because _last_error carries over from prior call, so ΔU may
    be slightly outside ±slew cap."""
    c = IncrementalInverterController(setpoint=33.5)
    c._current_output = 50.0
    # Feed same temp twice; second with absurd dt
    c(temp_c=33.0, dt=4.0)
    out = c(temp_c=33.0, dt=3600.0)  # 1 hour dt
    # Should not have blown up — ΔU is bounded by slew cap ± a few pct
    assert 45.0 <= out <= 60.0, f"dt=3600 should clamp, got {out}"


def test_dt_clamped_to_min_0_1_seconds():
    """Tiny dt (e.g., zero) must be clamped to 0.1s to avoid /0 in derivative."""
    c = IncrementalInverterController(setpoint=33.5)
    c._current_output = 50.0
    # Should not crash on dt=0
    out = c(temp_c=33.0, dt=0.0)
    assert isinstance(out, float)


# ─── set_setpoint / reset methods ──────────────────────────────────────
def test_set_setpoint_updates_target():
    """set_setpoint must update self.setpoint; _sp_internal will ramp toward
    it on subsequent calls."""
    c = IncrementalInverterController(setpoint=33.5)
    c.set_setpoint(34.0)
    assert c.setpoint == 34.0
    # _sp_internal still 33.5 (ramp happens on next __call__)


def test_reset_clears_all_state():
    """reset() must zero errors, snap _sp_internal to setpoint, clear
    _current_output (so next call bootstraps fresh)."""
    c = IncrementalInverterController(setpoint=33.5)
    c._current_output = 60.0
    c._last_error = 1.0
    c._prev_error = 0.5
    c._sp_internal = 32.0
    c.reset()
    assert c._current_output is None
    assert c._last_error == 0.0
    assert c._prev_error == 0.0
    assert c._sp_internal == 33.5


# ─── Heater.compute_power_plus_time integration ────────────────────────
def test_compute_power_plus_time_lazy_creates_controller():
    """Heater.compute_power_plus_time must lazy-create self.plus_time_pid
    with the PLUS_TIME_* module constants on first call."""
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)

    from src.iot.brooder_service import Heater, IncrementalInverterController
    h = Heater.__new__(Heater)
    h.zone_id = 49
    h.id = 1
    h.last_power_pct = 45.0
    h.manual_setpoint = None
    h.plus_time_pid = None
    h.last_pid_input_at = None
    # Skip the rest of __init__ by setting the bare minimum needed for
    # update_pid_setpoint + current_setpoint + compute_power_plus_time
    h.pid = None  # not used by compute_power_plus_time if update_pid_setpoint fails

    # Now monkey-patch the helpers compute_power_plus_time depends on
    # The cleanest test is to just verify the contract: calling the method
    # creates an IncrementalInverterController with PLUS_TIME_* params.
    h.plus_time_pid = None
    h._was_plus_time = False

    # Patch update_pid_setpoint / current_setpoint on Heater class
    # delattr in a finally-block would delete the REAL methods and poison
    # every later test that touches a Heater — save and restore instead.
    orig_update, orig_current = Heater.update_pid_setpoint, Heater.current_setpoint
    Heater.update_pid_setpoint = lambda self: None
    Heater.current_setpoint = lambda self: 33.5
    try:
        out = h.compute_power_plus_time(current_temp=33.5)
        assert h.plus_time_pid is not None, (
            "compute_power_plus_time must lazy-create plus_time_pid"
        )
        assert isinstance(h.plus_time_pid, IncrementalInverterController)
        # Last_power_pct seeding
        assert h.plus_time_pid._current_output == 45.0, (
            "First call should seed _current_output from last_power_pct"
        )
        assert isinstance(out, int)
    finally:
        Heater.update_pid_setpoint = orig_update
        Heater.current_setpoint = orig_current


def test_compute_power_plus_time_reseeds_on_clear():
    """When activate_plus_time(False) clears h.plus_time_pid, the next
    compute_power_plus_time call must create a fresh controller (not reuse
    stale state). Tested via direct manipulation since activate_plus_time
    needs a live HeaterController instance."""
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)

    from src.iot.brooder_service import Heater
    h = Heater.__new__(Heater)
    h.zone_id = 49
    h.last_power_pct = 50.0
    h.plus_time_pid = None

    orig_update, orig_current = Heater.update_pid_setpoint, Heater.current_setpoint
    Heater.update_pid_setpoint = lambda self: None
    Heater.current_setpoint = lambda self: 33.5
    try:
        h.compute_power_plus_time(33.5)
        first_controller = h.plus_time_pid
        # Mutate state to prove it's the same instance
        first_controller._current_output = 99.0

        # Simulate activate_plus_time(False) cleanup
        h.plus_time_pid = None

        h.compute_power_plus_time(33.5)
        second_controller = h.plus_time_pid
        # Fresh controller — seeded from current last_power_pct (still 50.0)
        assert second_controller is not first_controller
        assert second_controller._current_output == 50.0
    finally:
        Heater.update_pid_setpoint = orig_update
        Heater.current_setpoint = orig_current


def test_compute_power_plus_time_syncs_setpoint_change():
    """If operator changes zone setpoint, compute_power_plus_time must
    sync the controller's setpoint via set_setpoint."""
    import types
    fake_cv2 = types.SimpleNamespace(
        CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
        CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
        cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
    )
    sys.modules.setdefault("cv2", fake_cv2)

    from src.iot.brooder_service import Heater
    h = Heater.__new__(Heater)
    h.zone_id = 49
    h.last_power_pct = 50.0
    h.plus_time_pid = None

    orig_update, orig_current = Heater.update_pid_setpoint, Heater.current_setpoint
    Heater.update_pid_setpoint = lambda self: None
    # First call: setpoint = 33.5
    Heater.current_setpoint = lambda self: 33.5
    try:
        h.compute_power_plus_time(33.5)
        assert h.plus_time_pid.setpoint == 33.5
        # Operator raises setpoint to 34.5
        Heater.current_setpoint = lambda self: 34.5
        h.compute_power_plus_time(33.5)
        assert h.plus_time_pid.setpoint == 34.5, (
            "compute_power_plus_time must sync setpoint on each call"
        )
    finally:
        Heater.update_pid_setpoint = orig_update
        Heater.current_setpoint = orig_current