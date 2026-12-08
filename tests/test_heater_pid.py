"""
Tests for per-heater PID behavior (Phase C — heater-first refactor 2026-09-21).

Why this file replaces test_zone_pid.py:
    Pre-refactor, the PID lived on Zone and distributed one output to N heaters
    via max-power weighting. Post-refactor, each Heater owns its own PID; Zone
    is just a logical UI grouping. So `Zone.distribute_power()` is GONE and
    the new control unit is `Heater.compute_power(current_temp)`.

What we cover:
    1. Heater.current_setpoint() cascade:
       manual_setpoint → profile_cache → day-age (member cycle) → DEFAULT
    2. Heater.compute_power() behavior:
       - Cold zone → output rises (PID positive direction)
       - Hot zone → output drops
       - Within deadband (±0.1°C) → output holds last value (no chatter)
       - Output is clamped to [0, 100]
       - update_pid_setpoint() follows current_setpoint() cascade
    3. Heater.to_dict() exposes per-heater fields (manual_setpoint,
       effective_setpoint, fallback_delta_c, profile_code).

These tests run WITHOUT a database — they construct dataclasses directly.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Stub cv2 to avoid pulling OpenCV (matches the pattern in test_zone_pid.py
# and test_zone_api.py).
import types
fake_cv2 = types.SimpleNamespace(
    CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
    CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
    cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
)
sys.modules.setdefault("cv2", fake_cv2)

from datetime import date  # noqa: E402

from src.iot.brooder_service import (  # noqa: E402
    Heater,
    DEFAULT_SETPOINT_C,
    MAX_SAFE_TEMPERATURE,
    SLEW_PCT_PER_TICK,
)


# ─── helpers ──────────────────────────────────────────────────────
def _make_heater(
    manual_setpoint=None,
    fallback_delta_c=0.0,
    profile_cache=None,
    profile_cache_cycle_date=None,
    profile_cache_night_flag=None,
    zone_member_nodes=None,
):
    """Construct a bare-bones Heater with the given overrides.

    We pass minimum valid fields (id/zone_id/device_code/channel/max_power_w/enabled)
    and let Heater.__post_init__ wire up the PID with PID_KP/KI/KD.
    """
    h = Heater(
        id=1, zone_id=10, device_code="esp1", channel=1,
        label=None, max_power_w=1500.0, enabled=True,
        manual_setpoint=manual_setpoint,
        fallback_delta_c=fallback_delta_c,
        profile_cache=profile_cache,
        profile_cache_cycle_date=profile_cache_cycle_date,
        profile_cache_night_flag=profile_cache_night_flag,
    )
    # _zone_member_nodes is init=False — set it post-construction.
    if zone_member_nodes is not None:
        h._zone_member_nodes = list(zone_member_nodes)
    return h


# ─── current_setpoint cascade ─────────────────────────────────────
def test_current_setpoint_default_when_no_overrides():
    """No manual, no profile, no member cycle → DEFAULT_SETPOINT_C (33.5)."""
    h = _make_heater()
    assert h.current_setpoint() == DEFAULT_SETPOINT_C


def test_current_setpoint_manual_overrides_everything():
    """manual_setpoint wins over profile_cache and day-age fallback.

    F1 (2026-12-05): the manual value passes through
    clamp_manual_setpoint — an out-of-band 35.5 reads back as the 35.0
    ceiling, never as the raw number (this test used to assert 35.5 and
    silently documented the manual-bypasses-everything-including-the-ceiling
    bug that migration 122 closed).
    """
    fake_profile = types.SimpleNamespace(
        setpoint_target=30.0, night_boost=0.0,
    )
    h = _make_heater(
        manual_setpoint=34.5,
        profile_cache=fake_profile,
        profile_cache_cycle_date=date(2026, 9, 1),
    )
    assert h.current_setpoint() == 34.5
    h2 = _make_heater(
        manual_setpoint=35.5,
        profile_cache=fake_profile,
        profile_cache_cycle_date=date(2026, 9, 1),
    )
    assert h2.current_setpoint() == 35.0


def test_current_setpoint_profile_used_when_no_manual():
    """profile_cache supplies setpoint when manual is None."""
    fake_profile = types.SimpleNamespace(
        setpoint_target=32.0, night_boost=1.0,
    )
    h = _make_heater(
        profile_cache=fake_profile,
        profile_cache_night_flag=True,
    )
    # 32.0 + 1.0 (night) = 33.0
    assert h.current_setpoint() == 33.0


def test_current_setpoint_clamped_to_max_safe():
    """profile_cache + night_boost must be capped at MAX_SAFE_TEMPERATURE
    so firmware doesn't latch its emergency thermostat."""
    fake_profile = types.SimpleNamespace(
        setpoint_target=34.6, night_boost=2.0,  # 36.6 raw → clamped to 34.6
    )
    h = _make_heater(
        profile_cache=fake_profile,
        profile_cache_night_flag=True,
    )
    assert h.current_setpoint() == MAX_SAFE_TEMPERATURE


def test_current_setpoint_day_age_fallback():
    """When no manual and no profile, look up first zone member's
    brooding_start_date and call calc_setpoint_for_day_age()."""
    fake_node = types.SimpleNamespace(brooding_start_date=date.today())
    h = _make_heater(zone_member_nodes=[fake_node])
    # Day 1 of brooding → typically ~33-34°C; just assert it returns
    # a float that's > 0 and <= MAX_SAFE_TEMPERATURE.
    sp = h.current_setpoint()
    assert isinstance(sp, float)
    assert 0.0 < sp <= MAX_SAFE_TEMPERATURE


# ─── compute_power (per-heater PID) ───────────────────────────────
def test_compute_power_cold_zone_ramps_up():
    """Current temp well below setpoint → output ramps up from 0 via slew.

    2026-09-28: rewrote for approach-band logic. With last_power_pct=0
    and err=+5°C, full PID outside approach band gives raw=P+I+D (≈30
    + small I). Slew from 0 toward raw → +SLEW_PCT_PER_TICK per tick.
    First tick: out = 0 + 5 = 5. Multiple ticks ramp up further.
    """
    h = _make_heater(manual_setpoint=33.0)
    h.pid.sample_time = None  # ensure PID recomputes in unit test
    h.last_power_pct = 0  # start from cold
    out = h.compute_power(28.0)  # err=+5, well outside approach band
    assert 0 <= out <= 100
    assert out >= SLEW_PCT_PER_TICK  # ramped up at least one slew step


def test_compute_power_hot_zone_drops_output():
    """Current temp ABOVE setpoint → output falls (toward 0).

    Updated 2026-09-28 for approach band: err=-2 is OUTSIDE approach band
    (0.2), so full PID + slew. P=-12 + small I → raw negative, clamped to
    0 by output_limits. Slew from 80 toward 0 → -5/tick → out=75.
    """
    h = _make_heater(manual_setpoint=33.0)
    h.pid.sample_time = None
    h.last_power_pct = 80
    # 35 - 33 = +2 °C above setpoint (well outside deadband/approach band).
    out = h.compute_power(35.0)
    assert 0 <= out <= 100
    assert out < 80  # dropped from 80% baseline


def test_compute_power_within_approach_band_proportional_response():
    """±APPROACH_BAND_C of setpoint → proportional-only response (NEW 2026-09-28).

    Old behavior (deadband freeze at last_power_pct) was removed because it
    caused integral windup to hold output at 100% even when zone temp
    crossed above setpoint. New behavior: inside ±0.2°C of setpoint,
    P-only target = max(0, Kp * err), slew-clamped.
    """
    h = _make_heater(manual_setpoint=33.0)
    h.pid.sample_time = None
    h.last_power_pct = 0
    # err=+0.1 → P=6*0.1=0.6 → max(0, 0.6)=0.6 → slew from 0 → 0.6 → out=1
    out = h.compute_power(32.9)
    # err=-0.05 (above setpoint) → P=6*-0.05=-0.3 → max(0, -0.3)=0
    # But last is still 0 from prev call (compute_power doesn't update it)
    # so out=0
    out_above = h.compute_power(33.05)
    assert 0 <= out <= 2, f"err=0.1 should give small positive output, got {out}"
    assert out_above == 0, f"err<0 should give 0%, got {out_above}"


def test_compute_power_output_never_negative():
    """Very hot zone → output must be clamped at 0 (no negative PWM)."""
    h = _make_heater(manual_setpoint=33.0)
    h.last_power_pct = 50
    out = h.compute_power(45.0)  # 12 °C above setpoint
    assert out >= 0


def test_compute_power_output_never_exceeds_100():
    """Very cold zone → output must be clamped at 100 (no >100% PWM)."""
    h = _make_heater(manual_setpoint=33.0)
    h.last_power_pct = 50
    out = h.compute_power(10.0)  # 23 °C below setpoint
    assert out <= 100


def test_compute_power_returns_int():
    """Output is an int (firmware publishes integer percent on MQTT)."""
    h = _make_heater(manual_setpoint=33.0)
    h.last_power_pct = 30
    out = h.compute_power(28.0)
    assert isinstance(out, int)


# ─── update_pid_setpoint follows cascade ──────────────────────────
def test_update_pid_setpoint_changes_when_manual_set():
    """Setting manual_setpoint and calling update_pid_setpoint should
    push that value into the underlying PID's setpoint field."""
    h = _make_heater(manual_setpoint=33.0)
    h.manual_setpoint = 30.0  # change after construction
    h.update_pid_setpoint()
    assert abs(h.pid.setpoint - 30.0) < 0.01


def test_update_pid_setpoint_skips_when_within_tolerance():
    """If the cascade value is within 0.01°C of the current PID setpoint,
    no log spam / no needless assignment."""
    h = _make_heater(manual_setpoint=33.0)
    h.pid.setpoint = 33.005  # nearly 33.0 but > tolerance
    h.update_pid_setpoint()
    # 33.0 and 33.005 differ by 0.005 < 0.01 → no update
    assert h.pid.setpoint == 33.005


# ─── to_dict exposes per-heater fields ────────────────────────────
def test_to_dict_includes_per_heater_fields():
    """Phase C surface — UI needs manual_setpoint, effective_setpoint,
    fallback_delta_c, and profile_code to render the per-heater control."""
    fake_profile = types.SimpleNamespace(
        setpoint_target=32.0, night_boost=0.0,
        profile_code="brooder-standard-v2",
    )
    h = _make_heater(
        manual_setpoint=33.5,
        fallback_delta_c=0.8,
        profile_cache=fake_profile,
    )
    d = h.to_dict()
    assert d["manual_setpoint"] == 33.5
    assert d["effective_setpoint"] == 33.5  # manual wins over profile
    assert d["fallback_delta_c"] == 0.8
    assert d["profile_code"] == "brooder-standard-v2"
    assert d["id"] == 1
    assert d["zone_id"] == 10


def test_to_dict_profile_code_none_when_no_profile():
    h = _make_heater()
    d = h.to_dict()
    assert d["profile_code"] is None
    assert d["manual_setpoint"] is None


# ─── Fix B (2026-09-28) — shared Heater instance ────────────────
#
# These tests require a running server (heater_controller + zone_controller
# have loaded Heater instances from DB). They SKIP if the controllers are
# empty (unit-test mode without DB). Run the server then `pytest -v` to
# exercise.
import asyncio as _asyncio  # noqa: E402
import pytest  # noqa: E402

from src.iot.brooder_service import (  # noqa: E402
    heater_controller, zone_controller,
)


def _first_real_heater():
    """Pick the first Heater present in heater_controller. Skip if empty
    (no DB / no running server)."""
    if not heater_controller.heaters:
        pytest.skip(
            "heater_controller is empty. These tests require a running "
            "server with at least one Heater loaded from DB."
        )
    return next(iter(heater_controller.heaters.values()))


def test_shared_heater_instance_identity():
    """Every Heater in zone_controller.zones[*].heaters MUST be the SAME
    Python object as the corresponding entry in heater_controller.heaters.
    """
    h = _first_real_heater()
    z = zone_controller.zones.get(h.zone_id)
    assert z is not None, (
        f"heater {h.id} belongs to zone {h.zone_id} but zone_controller "
        f"doesn't have that zone loaded. _adopt_heater_refs() was not "
        f"called after heater_controller.start()."
    )
    z_h = z.heaters.get(h.id)
    assert z_h is h, (
        f"DUAL INSTANCE REGRESSION: zone owns id={id(z_h)}, "
        f"heater_controller owns id={id(h)} — they must be the SAME "
        f"object after Fix B (see docs/brooder-shared-heater-instance-spec.md)."
    )


def test_set_zone_setpoint_propagates_to_heater_controller_pid():
    """set_zone_setpoint(zid, 33.0) MUST update HeaterController's
    Heater.pid.setpoint within the same awaitable (≤5s, not 60s+).
    Verifies Fix B §4.6 — z.heaters[id] IS heater_controller.heaters[id].
    Uses _asyncio.run() so the test runs without pytest-asyncio plugin.
    """
    h = _first_real_heater()
    zid = h.zone_id

    # Pick a setpoint different from current so we can detect propagation
    target = 33.0 if (h.pid.setpoint is None or abs(h.pid.setpoint - 33.0) > 0.5) \
        else 32.0

    _asyncio.run(zone_controller.set_zone_setpoint(zid, target, note="test_fix_b"))

    # No sleep — same-tick propagation is the contract.
    assert abs(h.pid.setpoint - target) < 0.01, (
        f"setpoint not propagated: h.pid.setpoint={h.pid.setpoint} "
        f"!= {target} (DUAL INSTANCE REGRESSION — z.heaters[id] is NOT "
        f"heater_controller.heaters[id])"
    )


def test_periodic_reload_preserves_pid_internal_state():
    """After _load_heaters() reloads with NO DB-side changes, the Heater's
    simple_pid.PID instance MUST be unchanged and its internal state MUST be
    preserved (Fix B §8.4 — in-place mutation, no PID re-init).
    """
    h = _first_real_heater()

    # Snapshot the Heater and PID before reload
    h_before = h
    pid_before = h.pid
    initial_integral   = pid_before._integral
    initial_last_err   = pid_before._last_error
    initial_last_out   = pid_before._last_output
    initial_last_in    = pid_before._last_input
    initial_d_state    = getattr(pid_before, '_d_state', None)
    initial_setpoint   = pid_before.setpoint
    initial_last_power = h.last_power_pct
    initial_inhibited  = h.power_publish_inhibited

    # Trigger a reload (no DB changes expected — operator hasn't edited)
    _asyncio.run(heater_controller._load_heaters())

    # The Heater instance must be the SAME object
    h_after = heater_controller.heaters[h.id]
    assert h_after is h_before, (
        f"DUAL INSTANCE REGRESSION: heater_controller.heaters[{h.id}] "
        f"was replaced (id changed from {id(h_before)} to {id(h_after)})"
    )

    # The PID instance must be the SAME object
    assert h.pid is pid_before, (
        f"PID was re-initialized on reload (INTEGRAL KICK BUG): "
        f"id changed from {id(pid_before)} to {id(h.pid)}"
    )

    # Internal state must be byte-for-byte preserved
    assert pid_before._integral   == initial_integral, \
        f"_integral changed: {initial_integral} -> {pid_before._integral}"
    assert pid_before._last_error == initial_last_err, \
        f"_last_error changed: {initial_last_err} -> {pid_before._last_error}"
    assert pid_before._last_output == initial_last_out, \
        f"_last_output changed: {initial_last_out} -> {pid_before._last_output}"
    assert pid_before._last_input == initial_last_in, \
        f"_last_input changed: {initial_last_in} -> {pid_before._last_input}"
    if initial_d_state is not None:
        assert getattr(pid_before, '_d_state', None) == initial_d_state, \
            f"_d_state changed: {initial_d_state} -> {pid_before._d_state}"
    assert pid_before.setpoint == initial_setpoint, \
        f"pid.setpoint changed: {initial_setpoint} -> {pid_before.setpoint}"

    # Volatile state preserved
    assert h.last_power_pct == initial_last_power, \
        f"last_power_pct changed: {initial_last_power} -> {h.last_power_pct}"
    assert h.power_publish_inhibited == initial_inhibited, \
        f"power_publish_inhibited changed: {initial_inhibited} -> {h.power_publish_inhibited}"

    # ZoneController's reference must still point to the same object
    z = zone_controller.zones.get(h.zone_id)
    assert z is not None
    assert z.heaters.get(h.id) is h_before, (
        f"zone_controller.zones[{h.zone_id}].heaters[{h.id}] was "
        f"rebound to a different object after _load_heaters() "
        f"(_adopt_heater_refs() didn't run?)"
    )
