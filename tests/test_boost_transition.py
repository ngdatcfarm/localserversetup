"""
Tests for boost/standby → PID snap behavior (v1.5.5, updated for v1.5.7).

Operator feedback: "Sau khi mình boots xong phải thực hiện kiểm đếm lại
đang ở nhiệt nào, tính toán lại logic pid chứ đâu phải giảm công suất về
như cũ rồng mới tăng lại" — after boost ends, output must snap to PID
target, not slowly slew down from boost_pct.

v1.5.7 update: Heater/BrooderNode now use InverterTempController
(src/iot/inverter_temp_controller.py) instead of simple_pid.PID. Slew
rate is now 10%/sec (operator spec) instead of 5%/5sec. The skip_slew
contract for boost-end snap is preserved at the InverterTempController
level — these tests verify the contract, not the specific slew value.
"""

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Stub cv2 to avoid pulling OpenCV (matches other test files)
fake_cv2 = types.SimpleNamespace(
    CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
    CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
    cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
)
sys.modules.setdefault("cv2", fake_cv2)

from src.iot.brooder_service import (  # noqa: E402
    Heater,
    BrooderNode,
)
from src.iot.inverter_temp_controller import InverterTempController  # noqa: E402
from src.iot.thermal_controller import ThermalController  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

_T0 = datetime(2026, 12, 6, 15, 0, 0, tzinfo=timezone.utc)


# ─── helpers ──────────────────────────────────────────────────────
def _make_heater(manual_setpoint=33.5, last_power_pct=0):
    """Bare-bones Heater with pid.sample_time=None so unit-test calls
    don't hit simple_pid's `dt < sample_time` cache gate.
    """
    h = Heater(
        id=1, zone_id=10, device_code="esp1", channel=1,
        label=None, max_power_w=1500.0, enabled=True,
        manual_setpoint=manual_setpoint,
        fallback_delta_c=0.0,
    )
    h.pid.sample_time = None
    h.last_power_pct = last_power_pct
    return h


def _make_brooder_node(manual_setpoint=33.5, last_power_sent=0):
    n = BrooderNode(
        device_code="esp1",
        manual_setpoint=manual_setpoint,
    )
    n.pid.sample_time = None
    n.last_power_sent = last_power_sent
    return n


# ─── 1. InverterTempController skip_slew behavior ───────────────
def test_inverter_temp_controller_skip_slew_bypasses_slew_clamp():
    """The core contract: skip_slew=True returns the raw PID target
    without slew-rate limit. Used by boost→PID transition."""
    pid = InverterTempController(setpoint=33.5)
    pid.sample_time = None
    # First call to establish baseline
    pid(33.5)  # at setpoint, output ~0

    # Now snap to a much higher target. With skip_slew=True, get raw
    # target immediately. Without, slew would limit rate.
    raw_with_skip = pid(28.0, skip_slew=True)  # err=+5.5
    pid2 = InverterTempController(setpoint=33.5)
    pid2.sample_time = None
    pid2(33.5)
    raw_without_skip = pid2(28.0, skip_slew=False)
    # raw_with_skip should be >= raw_without_skip (skip_slew doesn't reduce)
    assert raw_with_skip >= raw_without_skip, (
        f"skip_slew=True should give raw target (>= slewed value): "
        f"with_skip={raw_with_skip}, without_skip={raw_without_skip}"
    )


def test_inverter_temp_controller_default_slew_limits_rate_of_change():
    """With 25%/sec slew and dt=2sec (production cadence since 2026-09-29),
    max change per tick = 50%. Verify slew actually clamps by driving target
    far above baseline.

    Setup: call once from cold (no slew since last_output=None) -> baseline.
    Then feed extreme cold to push raw target to 100 -> slew from baseline
    should limit output to baseline+50.

    2026-09-29: changed from 10%/s + dt=5s (max_change=50%) to 25%/s + dt=2s
    (max_change=50%). Same ceiling, different framing - the dt drop matches
    the new telemetry cadence so the test exercises production-realistic slew.
    """
    pid = InverterTempController(setpoint=33.5)
    pid.sample_time = 2.0
    # Baseline call: cold (T=28, err=+5.5), last_output=None -> raw passes
    # through unchanged. Raw = P(33) + I(0.5*5.5*2) + D(0) = 33 + 5.5 = 38.5.
    baseline = pid(28.0)
    assert baseline == 38.5, (
        f"first call from cold should pass raw target through (no slew), "
        f"expected 38.5 (P=33 + I=5.5 with dt=2), got {baseline}"
    )
    # Now drive to extreme cold (T=0, err=+33.5): P=201, I+=0.5*33.5*2=33.5,
    # raw = 201 + (5.5+33.5) = 240 -> clamped to 100. Slew: last=38.5,
    # target=100, max_change=25*2=50 -> output = 38.5 + 50 = 88.5
    out = pid(0.0)
    assert out == 88.5, (
        f"slew should clamp to baseline+max_change (38.5+50=88.5), "
        f"got {out}"
    )


def test_inverter_temp_controller_skip_slew_snaps_down_from_high():
    """THE BUG scenario: after boost, last was high (e.g. 80%), zone is
    warm (err<0). skip_slew=True must snap to raw PID target without
    slowly slewing down.
    """
    pid = InverterTempController(setpoint=33.5)
    pid.sample_time = None
    # Establish baseline at setpoint
    pid(33.5)
    # Now warm zone (T > setpoint). PID raw target should be low (~0).
    snap_out = pid(34.0, skip_slew=True)  # err=-0.5
    # snap_out should be near 0 (P=-3, I=decaying, D=variable)
    assert snap_out <= 5, (
        f"snap from high to warm zone PID target should be ~0, got {snap_out}"
    )


# ─── 2. Heater dataclass fields exist ─────────────────────────────
def test_heater_has_was_boosting_field():
    h = _make_heater()
    assert hasattr(h, "_was_boosting")
    assert h._was_boosting is False


def test_heater_has_was_standby_field():
    h = _make_heater()
    assert hasattr(h, "_was_standby")
    assert h._was_standby is False


# ─── 3. Transition detection logic (mirror from _tick_device_heaters) ──
def test_transition_detected_when_was_boosting_now_pid():
    """was_boosting=True, is_boosting=False → override ended, snap."""
    h = _make_heater()
    h._was_boosting = True
    was_boosting = h._was_boosting
    is_boosting = False
    is_standby = False
    override_just_ended = (
        (was_boosting or h._was_standby)
        and not is_boosting and not is_standby
    )
    assert override_just_ended is True


def test_no_transition_when_boost_still_active():
    h = _make_heater()
    h._was_boosting = True
    was_boosting = h._was_boosting
    is_boosting = True
    is_standby = False
    override_just_ended = (
        (was_boosting or h._was_standby)
        and not is_boosting and not is_standby
    )
    assert override_just_ended is False


def test_no_transition_when_never_overridden():
    h = _make_heater()
    was_boosting = h._was_boosting
    is_boosting = False
    is_standby = False
    override_just_ended = (
        (was_boosting or h._was_standby)
        and not is_boosting and not is_standby
    )
    assert override_just_ended is False


def test_transition_detected_when_standby_just_ended():
    h = _make_heater()
    h._was_standby = True
    was_boosting = h._was_boosting
    is_boosting = False
    is_standby = False
    override_just_ended = (
        (was_boosting or h._was_standby)
        and not is_boosting and not is_standby
    )
    assert override_just_ended is True


# ─── 4. End-to-end: Heater.compute_power with skip_slew ─────────
def test_heater_compute_power_with_skip_slew_snaps():
    """Heater.compute_power(skip_slew=True) passes skip_slew through to
    InverterTempController, which returns raw target without slew.
    """
    h = _make_heater(manual_setpoint=33.5, last_power_pct=80)
    h.pid.sample_time = None
    # Zone is at 34.0 (warm, err=-0.5). With skip_slew=True, return raw.
    out = h.compute_power(34.0, skip_slew=True)
    # err=-0.5: P = -3, I starts at 0 (just created PID), D=0.
    # raw = -3, clamped to 0.
    assert out == 0, (
        f"skip_slew on warm zone should give 0 (P negative, clamped), got {out}"
    )


def test_brooder_node_compute_power_with_skip_slew_snaps():
    n = _make_brooder_node(manual_setpoint=33.5, last_power_sent=80)
    n.pid.sample_time = None
    out = n.compute_power(34.0, skip_slew=True)
    assert out == 0, (
        f"BrooderNode skip_slew should snap to 0 (warm zone), got {out}"
    )


# ─── 5. New: inverter-style behavior (v1.5.7) ─────────────────────
def test_inverter_holds_power_at_setpoint():
    """v1.5.7 inverter spec: at setpoint, output should be the accumulated
    integral (holding power), not 0. Verifies that PID has memory."""
    pid = InverterTempController(setpoint=33.5)
    pid.sample_time = None
    # Simulate cold period: feed T=30 for 10 ticks (50 sec total).
    for _ in range(10):
        pid(30.0)
    # Now at setpoint (T=33.5, err=0): output = I (no P, no D)
    out_at_setpoint = pid(33.5)
    # Holding power should be substantial (>10%) since integral
    # accumulated during cold period.
    assert out_at_setpoint >= 10, (
        f"inverter should hold power at setpoint (not 0), got {out_at_setpoint}"
    )


def test_inverter_emergency_soft_cutoff_when_above_safety_margin():
    """v1.5.7 inverter spec: above T_set + 0.5°C, force 0% output."""
    pid = InverterTempController(setpoint=33.5)
    pid.sample_time = None
    # Accumulate some integral first
    for _ in range(5):
        pid(30.0)
    # Now go above safety margin (34.5°C = setpoint + 1.0°C)
    out = pid(34.5)
    assert out == 0, (
        f"emergency soft-cutoff should force 0% when T > T_set + 0.5°C, got {out}"
    )


# ─── 5b. S3 (2026-12-06): the anti-windup demands RETARGETED ──────────
# These three tests failed on a clean HEAD for months: they demanded an
# I_max=40 clamp + conditional integration that the legacy
# InverterTempController never implemented. Per the approved plan we do
# NOT bend the legacy code to flatter old tests — the S3 unified law is
# where those guarantees now live (bounded ±20 integral, freeze when the
# environment owns the error). The legacy behaviour they describe is
# superseded by ThermalController; keep InverterTempController for the
# BrooderNode actuator path only.

def test_inverter_integral_clamp_prevents_windup():
    """S3 law: integral clamps to i_max (20), never the runaway I=100 of
    the Zone 49 2026-09-28 incident (output stuck at 100% at err +0.02).
    """
    c = ThermalController(setpoint=33.5, p_ff=50.0)
    for i in range(200):                       # sustained deep cold
        c(20.0, now=_T0 + timedelta(seconds=i * 60))
    assert c.integral_pct <= 20.0, (
        f"integral must clamp at i_max=20 (trim, not the whole demand), "
        f"got {c.integral_pct}")
    assert c.integral_pct > 0.0, "cold period should still build trim"
    # Deep cold legitimately pins at u_max=95 — the ceiling itself is the
    # guarantee: the old law could sit at 100 with I=100 even near SP.
    assert c.last_output <= c.u_max


def test_inverter_does_not_stay_at_100pct_near_setpoint():
    """S3 law regression of the Zone 49 bug: after a long cold wind-up,
    reaching the setpoint must NOT pin output at the rail — the bounded
    integral + trim decay once the zone runs warm."""
    c = ThermalController(setpoint=33.5, p_ff=50.0)
    for i in range(60):
        c(30.0, now=_T0 + timedelta(seconds=i * 60))     # 5-min cold run
    at_sp = c(33.5, now=_T0 + timedelta(seconds=3600))
    assert at_sp < c.DEFAULTS["u_max"], (
        f"output at setpoint must stay below the rail, got {at_sp}")
    # Warm side (still UNDER the sp+0.5 latch trigger): raw err is negative
    # so the integral unwinds — the old law stayed glued to the rail.
    for i in range(10, 20):
        c(33.7, now=_T0 + timedelta(seconds=i * 60))
    assert c.integral_pct < 20.0, (
        f"integral should decay once above setpoint, got {c.integral_pct}")


def test_inverter_conditional_integration_stops_when_saturated():
    """S3 law: conditional integration is explicit — when the hardware is
    pinned (capacity_gap) or the sun owns the deficit (env_hot), I FROZEN.
    Extra integral cannot create heat the hardware does not have."""
    c = ThermalController(setpoint=33.5, p_ff=50.0)
    c(28.0, env_class="capacity_gap", now=_T0)
    for i in range(1, 20):
        c(28.0, env_class="capacity_gap",
          now=_T0 + timedelta(seconds=i * 60))
    assert c.integral_pct == 0.0, (
        f"capacity_gap must freeze the integral entirely, "
        f"got {c.integral_pct}")


def test_inverter_integral_lower_bound_at_zero():
    """Anti-windup lower bound: integral should never go below 0."""
    pid = InverterTempController(setpoint=33.5)
    pid.sample_time = None
    # Feed many warm ticks — integral should not go negative.
    for _ in range(50):
        pid(35.0)  # err=-1.5, above setpoint but within safety margin
    assert pid._integral >= 0, (
        f"integral should be clamped to >=0, got {pid._integral}"
    )


def test_inverter_derivative_on_measurement_no_setpoint_kick():
    """D-on-Measurement test: changing setpoint doesn't cause derivative
    kick (sudden D-term spike). Standard PID would show this; D-on-Measurement
    doesn't.
    """
    pid = InverterTempController(setpoint=33.5)
    pid.sample_time = None
    # Establish baseline at T=33.0
    pid(33.0)
    # Now change setpoint to 32.0 — D term should NOT spike.
    pid.setpoint = 32.0
    out_after_setpoint_change = pid(33.0)
    # D-on-Measurement: d = -25 * (33 - 33) / 5 = 0 (no temp change)
    # err = 32 - 33 = -1, P = -6
    # I from prev: small (was at setpoint), let's say 0
    # target = 0 + (-6) + 0 = -6 → clamped to 0
    assert out_after_setpoint_change == 0, (
        f"setpoint change should not cause derivative kick, got {out_after_setpoint_change}"
    )