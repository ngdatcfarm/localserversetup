"""
Tests for the S3 unified ThermalController (2026-12-06).

Pure module — clock injected via `now`. These encode the four properties
the 2-month rail data demanded of the old chain:

  * bumpless takeover (sync back-solves I — no snap on enable/override end)
  * integral FROZEN while the weather or the hardware owns the error
    (the env_hot windup that pinned rails at 88–92%)
  * over-temp latch with hysteresis (cut instantly, resume decisively)
  * missing feed-forward degrades to HOLD, never to a blind default
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from src.iot.thermal_controller import ThermalController, _deadband  # noqa: E402

T0 = datetime(2026, 12, 6, 15, 0, 0, tzinfo=timezone.utc)


def _at(seconds):
    return T0 + timedelta(seconds=seconds)


# ─── cold start / missing feed-forward ─────────────────────────
def test_no_model_no_history_returns_none():
    """Nothing solid to compute against → None, never a blind 47.5%."""
    c = ThermalController(setpoint=32.0)          # no p_ff
    assert c(30.0, now=T0) is None


def test_ff_is_sticky_once_acquired():
    """A missing p_ff kwarg on a later tick (ambient hiccup) keeps the
    last known FF — the loop continues trimming, it does not go blind."""
    c = ThermalController(setpoint=32.0, p_ff=60.0)
    first = c(31.0, now=T0)
    second = c(31.0, now=_at(60))          # kwarg None → sticky p_ff
    assert second > first                  # integral still trimming


def test_unfitted_cold_zone_heats_via_provisional_ff():
    """No model yet → use the takeover level as provisional P_ff and let
    P+I drive up (2026-12-16 fix). The old blind-hold froze a cold zone
    at 42% despite err 1.0; now it must climb toward setpoint."""
    c = ThermalController(setpoint=32.0)
    c.sync_state_to_dispatched(42.0, 31.0)  # takeover with no model
    first = c(31.0, now=_at(60))            # err 1 → p_term 2.125 → 44.125
    assert first == pytest.approx(44.125, abs=0.2)   # moved UP, not held
    assert c.p_ff == pytest.approx(42.0)             # anchored on dispatched
    for i in range(1, 30):                  # keep grinding while cold
        c(31.0, now=_at(60 * (i + 1)))
    assert c.last_output > 44.0             # integral + P keep ratcheting up


# ─── composition + slew tiers ──────────────────────────────────
def test_composition_p_ff_plus_trim():
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    # err 2.0 → e_eff 1.85 → trim 4.625; dt 0 on first tick → I = 0
    out = c(30.0, now=T0)
    assert out == pytest.approx(54.625)


def test_slow_tier_near_target():
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    a = c(31.95, now=T0)          # inside deadband → holds P_ff
    assert a == pytest.approx(50.0)
    b = c(31.95, now=_at(300))    # 5 min cold × ki 0.8 × 0.05 → tiny I
    assert b - a <= 1.5 + 1e-9    # slow_step_pct cap


def test_fast_tier_far_from_target():
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    a = c(31.95, now=T0)
    b = c(28.0, now=_at(60))      # err 4 ≥ fast_err 0.4 → 10%/tick cap
    assert b - a == pytest.approx(10.0)


def test_rail_clamps():
    hot = ThermalController(setpoint=32.0, p_ff=90.0)
    assert hot(20.0, now=T0) == 95.0               # u_max
    cold = ThermalController(setpoint=32.0, p_ff=0.0)
    assert cold(32.4, now=T0) == 0.0               # u_min, over but under latch


# ─── integral anti-windup ──────────────────────────────────────
def test_integral_freezes_in_env_hot():
    """The 2-month pathology: sunny-afternoon deficit integrated all
    evening until the rails pinned. env_hot → I must not move at all."""
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    for i in range(20):
        c(28.0, env_class="env_hot", now=_at(i * 60))
    assert c.integral_pct == pytest.approx(0.0)


def test_integral_freezes_in_capacity_gap():
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    for i in range(20):
        c(28.0, env_class="capacity_gap", now=_at(i * 60))
    assert c.integral_pct == pytest.approx(0.0)


def test_integral_accumulates_when_ok_and_clamps():
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    c(28.0, now=T0)                                # dt 0 — seed the clock
    c(28.0, now=_at(60))                           # +0.8×4×1 = 3.2
    assert c.integral_pct == pytest.approx(3.2)
    for i in range(200):                           # grind to the i_max rail
        c(28.0, now=_at(60 + i * 60))
    assert c.integral_pct == pytest.approx(20.0)   # clamped, not runaway


def test_wall_clock_dt_capped_on_telemetry_stall():
    """A 1-hour telemetry stall must not inject an hour of integral."""
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    c(30.0, now=T0)
    c(30.0, now=_at(3600))                         # dt → max_dt_s = 120
    assert c.integral_pct == pytest.approx(0.8 * 2.0 * 2.0)  # 3.2, not 96


# ─── over-temp latch (ported hysteresis) ───────────────────────
def test_latch_trigger_release_and_resume():
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    assert c(32.6, now=T0) == 0.0                  # ≥ sp+0.5 → cut to u_min
    assert c.overheat_latched is True
    assert c(32.3, now=_at(60)) == 0.0             # between release band: HOLD 0
    out = c(32.1, now=_at(120))                    # < sp+0.2 → released
    assert c.overheat_latched is False
    # Resumes from the REAL dispatched 0%, feathered (err 0.1 → slow tier)
    assert 0.0 <= out <= 1.5


# ─── bumpless transfer ─────────────────────────────────────────
def test_sync_back_solves_integral():
    c = ThermalController(setpoint=32.0, p_ff=70.0)
    c.sync_state_to_dispatched(50.0, 31.0)         # err 1 → trim 2.125
    # I = 50 − 70 − 2.125 = −22.125 → clamped to −20
    assert c.integral_pct == pytest.approx(-20.0)
    assert c.last_output == 50.0
    out = c(31.0, now=_at(60))                     # continues from 50, no jump
    assert abs(out - 50.0) <= 10.0


def test_sync_without_model_zeroes_integral_then_trims():
    c = ThermalController(setpoint=32.0)           # no p_ff yet
    c.sync_state_to_dispatched(42.0, 31.0)
    assert c.integral_pct == pytest.approx(0.0)    # cannot decompose → I=0
    assert c.last_output == 42.0
    out = c(31.0, now=_at(30))                     # provisional FF=42 → trims up
    assert out > 42.0                              # cold → climbs, no longer frozen


def test_set_setpoint_keeps_integral():
    """Profile walks SP down ~0.5 °C/day — state continuity is the point."""
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    c(28.0, now=T0)
    c(28.0, now=_at(600))                          # I = 0.8×4×10 = 32 → 20
    before = c.integral_pct
    c.set_setpoint(31.5)
    assert c.integral_pct == pytest.approx(before)
    assert c.setpoint == 31.5


# ─── deadband shaping + decomposition ──────────────────────────
def test_deadband_never_flips_sign():
    assert _deadband(0.1, 0.15) == 0.0
    assert _deadband(-0.1, 0.15) == 0.0            # -0.0 == 0.0
    assert _deadband(1.0, 0.15) == pytest.approx(0.85)
    assert _deadband(-1.0, 0.15) == pytest.approx(-0.85)


def test_decomposition_reports_terms():
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    c(30.0, env_class="env_hot", now=T0)
    d = c.decomposition()
    assert d["p_ff"] == 50.0
    assert d["p_trim"] == pytest.approx(4.62)
    assert d["i"] == pytest.approx(0.0)
    assert d["env_frozen"] == "env_hot"


# ─── tuning override wiring (service passes DB dict as kwargs) ──
def test_overrides_replace_defaults():
    c = ThermalController(setpoint=32.0, p_ff=50.0,
                          kp=4.0, u_max=80.0, deadband_c=0.5)
    assert c.kp == 4.0 and c.u_max == 80.0
    out = c(20.0, now=T0)                          # huge demand → rail 80
    assert out == 80.0


def test_none_overrides_fall_back_to_defaults():
    """load-from-DB may hand back missing keys as None — defaults win."""
    c = ThermalController(setpoint=32.0, p_ff=50.0, kp=None, ki=None)
    assert c.kp == ThermalController.DEFAULTS["kp"]
    assert c.ki == ThermalController.DEFAULTS["ki"]


# ─── migration 128: audit sources must be allowed by the CHECK ──
def test_migration_128_extends_source_check():
    """THERMAL/TEST_MODE wrote source='thermal'/'test_mode' but the live
    brooder_power_history_source_check (through 094+manifest) rejected
    them — every audit row was swallowed by _record_power_change()'s
    try/except at DEBUG. Migration 128 restores the 087-094 convention."""
    p = Path(__file__).resolve().parents[1] / "scripts" / "128_power_history_thermal_source.sql"
    content = p.read_text(encoding="utf-8")
    assert "brooder_power_history_source_check" in content
    for v in ["'thermal'", "'test_mode'", "'emergency_stop'",
              # previously valid values must all survive the drop+recreate
              "'pid'", "'boost'", "'standby'", "'pid_heartbeat'",
              "'plus_time'", "'manifest'", "'cmd_ack'",
              "'setpoint_change'", "'mode_change'", "'manual_override'",
              "'heater_setpoint_change'", "'heater_mode_change'",
              "'cmd_ack_timeout'"]:
        assert v in content, f"missing value {v} in CHECK list"
    assert "DO $$ BEGIN" in content
    assert "EXCEPTION WHEN OTHERS" in content
    assert content.count("BEGIN;") >= 1
    assert content.count("COMMIT;") >= 1


def test_service_writes_only_sources_allowed_by_check():
    """Every source label HeaterController writes must appear in
    migration 128's CHECK list — guards the next mode addition from
    repeating the silent-fail trap."""
    svc = (Path(__file__).resolve().parents[1] / "src" / "iot" /
           "brooder_service.py").read_text(encoding="utf-8")
    mig = (Path(__file__).resolve().parents[1] / "scripts" /
           "128_power_history_thermal_source.sql").read_text(encoding="utf-8")
    import re
    # kwarg/assignment sites only: match must be followed by a comma or EOL,
    # so prose like "(source='manual'). Otherwise" inside docstrings is out.
    labels = set(re.findall(
        r"source\s*=\s*'([a-z_]+)'(?=\s*(?:,|$))", svc, re.MULTILINE))
    for lbl in labels:
        assert f"'{lbl}'" in mig, (
            f"brooder_service writes source='{lbl}' but migration 128 "
            f"CHECK does not allow it — audit rows will silently vanish"
        )
