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


def test_capacity_gap_freezes_only_at_the_real_ceiling():
    """17/12 semantics: the capacity_gap freeze guards against winding I
    when hardware cannot deliver — valid only while the composed demand
    actually sits at u_max. p_ff 90 / u_max 95 / err 0.8 → the freeze
    engages the moment p_ff+trim+I ≥ 94.5 (I ≈ +3.2), NOT at tick 1."""
    c = ThermalController(setpoint=32.0, p_ff=90.0, u_max=95.0)
    for i in range(1, 20):
        c(31.2, env_class="capacity_gap", now=_at(i * 60))
    assert 2.5 <= c.integral_pct <= 3.3          # wound, then frozen at rail


def test_capacity_gap_keeps_learning_below_the_ceiling():
    """Mirror case: p_ff 50, u_max 95 — the loop is NOT at the hardware
    limit, so the integral must keep winding (233's lesson: freezing I
    early is what plateaued the zone). Bounded by i_max, not by env."""
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    for i in range(1, 40):
        c(28.0, env_class="capacity_gap", now=_at(i * 60))
    assert c.integral_pct == pytest.approx(20.0)  # wound to the rail
    assert c.p_ff == pytest.approx(50.0)          # model FF: migration disarmed
    assert c.last_output == pytest.approx(79.6, abs=0.5)  # 50+9.6+20, not 50+0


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


# ─── Phase 1 (2026-12-16): adaptive-FF integral migration ──────
def _anchored_cold_controller(sp=32.0, anchor=27.5, temp=18.0):
    """Zone-233 shape: no model, provisional anchor, deep cold."""
    c = ThermalController(setpoint=sp)
    c.sync_state_to_dispatched(anchor, temp)
    c(temp, now=T0)                       # anchors p_ff = 27.5
    return c


def test_migration_climbs_past_the_plateau_to_u_max():
    """The exact 233 trap: anchor 27.5 + trim 27.5 + I≤20 plateaued the
    zone at 47% while 14 °C cold. Migration must carry p_ff to the ceiling."""
    c = _anchored_cold_controller()
    for i in range(1, 120):
        c(18.0, now=_at(i * 60))          # 1 min/tick, err 14
    assert c.provisional is True          # still no model supplied
    assert c.ff_migrated is True
    assert c.integral_pct == pytest.approx(20.0)   # rail refills after shift
    assert c.last_output == 95.0                    # u_max, not 47


def test_migration_tick_preserves_p_ff_plus_I():
    """Output continuity: on the SHIFT tick the sum p_ff+I is invariant
    (effort moves between terms). The climb comes from I RE-WINDING toward
    the rail on the following ticks — that is the designed thrust."""
    c = ThermalController(setpoint=32.0, p_ff=30.0)
    c._provisional = True                  # simulate anchored baseline
    c(18.0, now=T0)                        # seed clock/output
    c._integral = 20.0                     # pinned at the rail
    c._rail_ticks = 2.0                    # next pinned tick fires migration
    before_sum = c.p_ff + c._integral
    before_out = c.last_output
    c(18.0, now=_at(60))                   # integrate clamps 20 → shift fires
    assert c.p_ff == pytest.approx(33.0)   # +3 %/min × 1 min
    assert c.integral_pct == pytest.approx(17.0)
    assert c.p_ff + c.integral_pct == pytest.approx(before_sum)
    assert abs(c.last_output - before_out) <= c.fast_step_pct + 1e-9


def test_migration_only_while_provisional():
    """A model-supplied p_ff always wins and DISARMS migration."""
    c = ThermalController(setpoint=32.0, p_ff=50.0)
    c(28.0, now=T0)
    for i in range(1, 60):
        c(28.0, p_ff=50.0, now=_at(i * 60))   # model keeps re-asserting
    assert c.p_ff == pytest.approx(50.0)      # never moved
    assert c.ff_migrated is False
    assert c.provisional is False


def test_migration_frozen_in_env_hot():
    """Fighting the weather must not launder itself into the baseline —
    env_hot freezes migration exactly like the integral."""
    c = _anchored_cold_controller()
    for i in range(1, 60):
        c(18.0, env_class="env_hot", now=_at(i * 60))
    assert c.p_ff == pytest.approx(27.5)      # anchor untouched
    assert c.ff_migrated is False


def test_capacity_gap_ladder_climbs_while_headroom_exists():
    """Rewritten rule (17/12): deep cold under a hardware ceiling used to
    freeze everything at 27.5 % mid-climb. 'Hardware is the limit' means
    the RIGHT answer is to BE at the limit — the gap ladder walks p_ff to
    u_max (still 3 %/min, still slew-bounded, latch still on top)."""
    c = _anchored_cold_controller()
    for i in range(1, 60):
        c(18.0, env_class="capacity_gap", now=_at(i * 60))
    assert c.p_ff == pytest.approx(95.0)          # laddered to the ceiling
    assert c.ff_migrated is True
    assert c.last_output == 95.0                  # full hardware authority


def test_capacity_gap_freezes_when_really_pinned():
    """u_max genuinely below demand (ceiling 50, trim alone overshoots
    it): composed demand sits at the rail from tick 1 → the classic
    integral freeze still applies — winding I toward heat the hardware
    cannot make remains pointless, and the ladder is capped at u_max."""
    c = ThermalController(setpoint=32.0, p_ff=27.5, u_max=50.0)
    c._provisional = True
    for i in range(1, 20):
        out = c(18.0, env_class="capacity_gap", now=_at(i * 60))
    assert c.integral_pct == pytest.approx(0.0)   # frozen at the true rail
    assert c.p_ff == pytest.approx(50.0)          # ladder to ceiling, stops
    assert out == pytest.approx(50.0)


def test_migration_retreats_when_hot_and_I_pinned_low():
    """Mirror case: provisional anchor too HIGH — I saturates negative
    against a hot error → p_ff must back off (bounded, bumpless sum)."""
    # 30.4 °C vs sp 30 → err −0.4 (under the +0.5 overheat trigger, so no
    # latch) but beyond the deadband → I winds down to the low rail.
    c = ThermalController(setpoint=30.0)
    c.sync_state_to_dispatched(60.0, 30.4)
    c(30.4, now=T0)                            # anchor p_ff = 60
    for i in range(1, 300):
        c(30.4, now=_at(i * 60))
    assert c.integral_pct == pytest.approx(-20.0)
    assert c.ff_migrated is True
    assert c.p_ff < 60.0                       # baseline retreated


def test_migration_rate_limited_per_tick():
    """Shift ≤ ff_migrate_pct_per_min × dt (clamped by max_dt_s) and ≤
    2×fast_step — one tick can never vault the anchor."""
    c = _anchored_cold_controller()
    prev_pff = c.p_ff
    jumped = 0
    for i in range(1, 60):
        c(18.0, now=_at(i * 60))
        jumped = max(jumped, c.p_ff - prev_pff)
        prev_pff = c.p_ff
    # 60 s ticks → 3 %/tick budget; rail fires every 3 ticks.
    assert jumped <= 3.0 + 1e-9


# ─── A+B (2026-12-17): latch retreat + provisional headroom ─────
def test_latch_edge_retreats_provisional_ff():
    """The 234 fix: a latch is proof the baseline exceeds the hold
    level — retreat one step per RISING EDGE, then hold steady while
    latched (no double-counting within one cycle)."""
    c = ThermalController(setpoint=32.0, p_ff=75.0)
    c._provisional = True
    out = c(32.6, now=T0)                        # ≥ sp+0.5 → latch
    assert out == 0.0
    assert c.p_ff == pytest.approx(65.0)         # −10 % retreat
    assert c.latch_retreats == 1
    assert c.ff_migrated is True                 # persist trigger widens
    c(32.7, now=_at(60))                         # still latched
    c(32.6, now=_at(120))
    assert c.latch_retreats == 1                 # edges only, not levels


def test_latch_retreat_only_while_provisional():
    """A fitted model owns the baseline — the controller may not
    launder a transient latch into the learned curve."""
    c = ThermalController(setpoint=32.0, p_ff=75.0)   # model: not provisional
    c(32.6, now=T0)
    assert c.p_ff == pytest.approx(75.0)
    assert c.latch_retreats == 0


def test_latch_retreat_survives_env_hot():
    """The exact 234 deadlock: env_hot froze I so pinned_low never armed
    and the baseline was stranded at 100. Heat the zone ITSELF produced
    cannot be faked by the sun — retreat keeps authority in every env
    class (the freeze only guards the UPWARD direction)."""
    c = ThermalController(setpoint=32.0, p_ff=100.0)
    c._provisional = True
    c(32.6, env_class="env_hot", now=T0)
    assert c.p_ff == pytest.approx(90.0)


def test_latch_retreat_floors_at_u_min():
    c = ThermalController(setpoint=32.0, p_ff=5.0)
    c._provisional = True
    c(32.6, now=T0)                              # 5 − 10 → 0
    assert c.p_ff == pytest.approx(0.0)
    c(31.0, now=_at(60))                         # released
    c(32.6, now=_at(120))                        # latched again
    assert c.p_ff == 0.0                         # never negative


def test_headroom_caps_provisional_anchor_and_seed():
    """B: a takeover at full power must NOT become a full-power
    baseline — anchoring caps at u_max − ff_headroom_pct (and by the
    same lazy cap, so does a DB-restored seed of 100)."""
    c = ThermalController(setpoint=32.0, u_max=100.0)
    c.sync_state_to_dispatched(100.0, 32.0)      # no model → anchors next
    c(32.0, now=T0)
    assert c.p_ff == pytest.approx(80.0)
    assert c.last_output < 100.0                 # slews back down


def test_headroom_still_lets_output_reach_u_max():
    """Headroom moves authority from the baseline to P+I — a deep-cold
    zone must still be able to command the full ceiling (233 lesson).
    """
    c = _anchored_cold_controller()              # u_max 95 → ff cap 75
    for i in range(1, 201):
        c(18.0, now=_at(i * 60))
    assert c.p_ff == pytest.approx(75.0)         # baseline capped
    assert c.last_output == 95.0                 # but output still rails


def test_headroom_cap_skipped_while_env_frozen():
    """The 234 evening case (capacity_gap, genuinely 1 °C short at 100
    under a 14.9 °C barn): I is frozen there, so a capped baseline
    could not be refilled — capping would STRAND a capacity-short zone
    below the ceiling it truly needs. The cap is settle-regime only."""
    c = ThermalController(setpoint=33.2, p_ff=100.0, u_max=100.0)
    c._provisional = True
    for i in range(1, 20):
        out = c(32.2, env_class="capacity_gap", now=_at(i * 60))
    assert out == pytest.approx(100.0)           # full authority kept
    # Same for env_hot with a cold zone: the freeze owns the headroom.
    c2 = ThermalController(setpoint=33.2, p_ff=100.0, u_max=100.0)
    c2._provisional = True
    out2 = c2(32.2, env_class="env_hot", now=_at(60))
    assert out2 == pytest.approx(100.0)


def test_capacity_gap_walks_capped_baseline_back_to_u_max():
    """Direction 1: cap compressed p_ff to 80 while env was ok; the
    evening turns truly capacity-short (classifier: p_avg ≥ 92, err >
    0.5) — the provisional baseline must regain FULL authority at the
    migration ladder's rate, not stay stranded at 80+trim+frozen-I."""
    c = ThermalController(setpoint=33.2, p_ff=80.0, u_max=100.0)
    c._provisional = True
    for i in range(1, 30):                        # 29 min of real deficit
        out = c(32.2, env_class="capacity_gap", now=_at(i * 60))
    assert c.p_ff == pytest.approx(100.0)         # 3 %/min ladder to ceiling
    assert out == pytest.approx(100.0)            # and it actually arrives
    assert c.ff_migrated is True                  # experience gets persisted


def test_latch_retreat_still_brackets_capacity_gap_recovery():
    """Safety pair: the gap-rule only climbs on PROVEN deficit; the
    first hot day back means the sun carries the zone — latch edges
    retreat the recovered baseline again. Continuous learning is the
    climb/descend pair, not a one-way ratchet to 100."""
    c = ThermalController(setpoint=33.2, p_ff=80.0, u_max=100.0)
    c._provisional = True
    for i in range(1, 13):
        c(32.2, env_class="capacity_gap", now=_at(i * 60))
    assert c.p_ff == pytest.approx(100.0)         # gap climbed it back up
    c(32.0, env_class="env_hot", now=_at(800))    # sun returns — still cold,
    # env_hot freezes (no climb logic there)
    c(33.8, now=_at(900))                         # overshoot → latch edge
    assert c.p_ff == pytest.approx(90.0)          # A retreats one step


def test_latch_retreat_finds_equilibrium_234_sim():
    """Flagship: the closed loop on a first-order barn plant — heat-up
    at 0.4 °C/min@100%, loss 0.02 °C/min/°C over a 24 °C ambient (the
    234 night shape, P_hold ≈ 46%). Starting from a cold-morning
    baseline stranded at 100%, the latch/retreat cycle must CONVERGE:
    p_ff lands near the balance point and the temperature settles."""
    c = ThermalController(setpoint=33.2, p_ff=100.0, u_max=100.0,
                          ff_headroom_pct=0.0)   # isolate A
    c._provisional = True
    temp = 30.0
    retreats_at_360 = None
    for t in range(1, 601):                      # 10 h at 1 min/tick
        c(temp, now=_at(t * 60))
        temp += 0.004 * c.last_output - 0.02 * (temp - 24.0)
        if t == 360:
            retreats_at_360 = c.latch_retreats   # 6 h in
    assert c.p_ff < 60.0                         # left the heat-up ceiling
    assert abs(temp - 33.2) <= 0.5               # holding at setpoint
    assert c.latch_retreats == retreats_at_360   # sawtooth dead by hour 6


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
