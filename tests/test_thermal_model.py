"""
Tests for the S2 knowledge layer (2026-12-06) — src/iot/thermal_model.py.

Pure module: no DB, no MQTT, clock injected via now_vn. The classify_env
table test encodes the operator's ONE-DIRECTIONAL spec: a hot afternoon is
never an alarm; only night-window modulating-power misses are control
errors.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.iot.thermal_model import (  # noqa: E402
    ZoneModelFit,
    fit_zone_model,
    is_steady,
    classify_env,
    model_staleness,
    MODEL_STALE_MAX_AGE_D,
    FIT_MIN_N,
)


def _vn(hour, day=6):
    """A datetime carrying the VN timezone (UTC+7) at the given hour."""
    tz = timezone(timedelta(hours=7))
    return datetime(2026, 12, day, hour, 30, tzinfo=tz)


# ─── ZoneModelFit.p_star ───────────────────────────────────────
def test_p_star_linear():
    m = ZoneModelFit(a_pct=26.4, b_pct_per_c=8.9, r2=0.8, n=500)
    # ΔT = 33.5 − 24 = 9.5 → 26.4 + 8.9·9.5 = 110.95 → clamped to 100
    assert m.p_star(33.5, 24.0) == 100.0
    assert m.p_star(30.0, 28.0) == round(26.4 + 8.9 * 2.0, 6)
    # Negative demand → floor at 0
    assert m.p_star(24.0, 30.0) == 0.0


def test_p_star_seed_models_match_plan():
    """Regression on the operator-approved seeds z49/z50 (06/12)."""
    z49 = ZoneModelFit(a_pct=26.4, b_pct_per_c=8.9, r2=0.5, n=1)
    z50 = ZoneModelFit(a_pct=34.8, b_pct_per_c=6.1, r2=0.5, n=1)
    # Typical evening demand ΔT≈6: z49 ~80%, z50 ~71%
    assert 75 <= z49.p_star(32.0, 26.0) <= 85
    assert z50.p_star(32.0, 26.0) < z49.p_star(32.0, 26.0) + 20


# ─── steady filter ─────────────────────────────────────────────
def _series(n, start=None, dt_s=300, pfn=lambda i: 50.0):
    t0 = start or datetime(2026, 12, 1, tzinfo=timezone.utc)
    return [
        {"ts": t0 + timedelta(seconds=i * dt_s), "power_pct": pfn(i)}
        for i in range(n)
    ]


def test_is_steady_flat_power():
    s = _series(5)
    assert is_steady(s, 3) is True
    assert is_steady(s, 0) is False  # no history


def test_is_steady_ramp_rejected():
    # +5%/5min → within the 10′ window spread reaches 10% > 1%
    s = _series(5, pfn=lambda i: 40.0 + 5.0 * i)
    assert is_steady(s, 3) is False


def test_is_steady_window_bounded():
    # Old spike outside the 10′ window must not poison steadiness
    s = _series(6, pfn=lambda i: 90.0 if i == 0 else 50.0)
    assert is_steady(s, 5) is True


# ─── fit_zone_model gates ──────────────────────────────────────
def _fit_samples(n, a=26.4, b=8.9, noise=0.0, seed=7):
    """Ambient drifts 0.05 °C per 5-min sample → power moves ~0.45%/step,
    inside the 1%/10′ steady filter. Sawtooth period 96 keeps ΔT > 0."""
    import random
    rng = random.Random(seed)
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    out = []
    for i in range(n):
        amb = 24.0 + (i % 96) * 0.05      # sweeping ambient, always < sp
        sp = 32.0
        p = max(0.0, min(100.0, a + b * (sp - amb)
                         + (rng.uniform(-noise, noise) if noise else 0.0)))
        out.append({"ts": t0 + timedelta(seconds=i * 300),
                    "power_pct": p, "sp_c": sp, "t_amb_c": amb, "env": "ok"})
    return out


def test_fit_perfect_line_recovers_coefficients():
    fit = fit_zone_model(_fit_samples(FIT_MIN_N + 20), min_n=10, min_r2=0.3)
    assert fit is not None
    assert abs(fit.a_pct - 26.4) < 0.5
    assert abs(fit.b_pct_per_c - 8.9) < 0.5
    assert fit.r2 > 0.99


def test_fit_gate_rejects_too_few_steady_samples():
    # Alternating power every other row → not steady → filtered to < min_n
    s = _fit_samples(40)
    for i in range(1, len(s), 2):
        s[i]["power_pct"] = abs(s[i]["power_pct"] - 40.0)
    assert fit_zone_model(s, min_n=10) is None


def test_fit_gate_rejects_low_r2():
    fit = fit_zone_model(_fit_samples(300, noise=25.0), min_n=50, min_r2=0.9)
    assert fit is None


def test_fit_skips_env_hot_and_no_demand():
    s = _fit_samples(60)
    for i in range(0, 20):
        s[i]["env"] = "env_hot"
    for i in range(20, 30):
        s[i]["sp_c"] = s[i]["t_amb_c"] - 1.0   # ΔT < 0 → no heating demand
    fit = fit_zone_model(s[30:30 + 25], min_n=20, min_r2=0.3)  # control: rest fits
    assert fit is not None
    full = fit_zone_model(s, min_n=45, min_r2=0.3)  # 30 of 60 excluded
    assert full is None


def test_fit_skips_capacity_gap_censored_points():
    """17/12: capacity_gap samples are CENSORED, not steady-physics. The
    zone sits pinned at 100% while still cold → (large ΔT, 100%) looks
    perfectly steady to the filter but lies about the curve, dragging b
    down exactly at the high-demand end. They must be excluded so the fit
    recovers the true (a, b) from the honest points."""
    a, b = 26.4, 8.9
    s = _fit_samples(FIT_MIN_N + 60, a=a, b=b)
    # Corrupt the coldest-ΔT block: pin power at 100 flat for 10′ (passes
    # is_steady), cold deficit → the classifier labels it capacity_gap.
    for i in range(len(s) // 2, len(s) // 2 + 40):
        s[i]["t_amb_c"] = 20.0          # ΔT = 12 → true demand > 100
        s[i]["power_pct"] = 100.0
        s[i]["env"] = "capacity_gap"
    fit = fit_zone_model(s, min_n=FIT_MIN_N, min_r2=0.3)
    assert fit is not None
    assert abs(fit.a_pct - a) < 0.5
    assert abs(fit.b_pct_per_c - b) < 0.5
    assert fit.n <= len(s) - 40         # gap rows did not enter the regression


def test_fit_genuine_100pct_hold_still_counts():
    """A night where 100% truly HOLDS setpoint (err ≈ 0) is not a gap —
    the classifier labels it ok — and that point is the physics answer to
    'is 100% a legal hold level'. It must stay in the fit even though the
    actuator is saturated."""
    s = _fit_samples(FIT_MIN_N + 20)
    # A block pinned at 100% but ON target: ambient raised so ΔT matches
    # the true curve at P=100, env stays "ok" (no deficit → no gap).
    for i in range(len(s) // 2, len(s) // 2 + 30):
        s[i]["t_amb_c"] = 32.0 - (100.0 - 26.4) / 8.9   # ΔT where curve says 100
        s[i]["power_pct"] = 100.0
        s[i]["env"] = "ok"
    fit = fit_zone_model(s, min_n=FIT_MIN_N, min_r2=0.3)
    assert fit is not None
    assert fit.n >= FIT_MIN_N


def test_fit_rejects_negative_slope():
    # "More demand → LESS power" is not a heating curve, even when n and
    # R² are perfect: ΔT = 2 + 0.1i grows while power falls → slope < 0.
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    s = [{"ts": t0 + timedelta(seconds=i * 300),
          "power_pct": 90.0 - 0.35 * i,
          "sp_c": 32.0, "t_amb_c": 30.0 - 0.1 * i, "env": "ok"}
         for i in range(200)]
    fit = fit_zone_model(s, min_n=100, min_r2=0.3)
    assert fit is None


# ─── classify_env — operator one-directional spec ──────────────
def test_sun_window_excused_only_when_not_actually_cold():
    """Guard 16/12: sun-window env_hot only excuses a zone that is
    genuinely hot/near target (err ≤ TOL_C). A large COLD deficit during
    sun hours is a real winter heating gap, not weather — so it falls
    through to the deficit classes (here capacity_gap, since p_avg pins).
    Freezing I on the old blanket rule was the zone-234 "biết lạnh mà
    không sưởi" bug."""
    # 11:30 VN: pinned power + huge COLD deficit → no longer env_hot,
    # now the honest capacity_gap (I stays frozen but for HW reasons, not
    # the weather excuse).
    assert classify_env(_vn(11), err_c=4.0, t_amb_c=20.0, sp_c=32.0,
                        p_avg=100.0) == "capacity_gap"
    assert classify_env(_vn(20), err_c=4.0, p_avg=100.0) == "capacity_gap"
    # Boundary: window end is exclusive per [start, end).
    assert classify_env(_vn(14), err_c=4.0, p_avg=100.0) == "capacity_gap"
    # Small deficit (within TOL_C) during sun hours → still env_hot.
    assert classify_env(_vn(9), err_c=0.4, p_avg=100.0) == "env_hot"
    # Genuinely HOT (negative err) during sun hours → env_hot, unchanged.
    assert classify_env(_vn(11), err_c=-2.0, p_avg=100.0) == "env_hot"


def test_sun_window_cold_with_headroom_lets_integral_learn():
    """Zone 234 live case (12:54 VN, 27.8°C vs 33.5, ~50% power). Sun
    hours + real cold + power headroom → NOT env_hot, NOT capacity_gap →
    falls to ok/control path where the integral is free to wind up and
    actually close the gap."""
    verdict = classify_env(_vn(12), err_c=5.7, t_amb_c=14.4, sp_c=33.5,
                           p_avg=58.0)
    assert verdict not in ("env_hot",)          # I no longer frozen on sun
    assert verdict != "capacity_gap"            # plenty of power headroom


def test_warm_ambient_low_power_is_env_hot():
    # T_amb ≥ SP−0.5 and P < 15 → trời ấm, không phải lỗi
    assert classify_env(_vn(3), err_c=0.8, t_amb_c=31.6, sp_c=32.0,
                        p_avg=8.0) == "env_hot"
    # ...but low power with cold ambient is NOT env_hot (sensor? idle?)
    assert classify_env(_vn(3), err_c=0.8, t_amb_c=25.0, sp_c=32.0,
                        p_avg=8.0) != "env_hot"


def test_capacity_gap_pinned_and_short():
    assert classify_env(_vn(23), err_c=1.2, t_amb_c=20.0, sp_c=32.0,
                        p_avg=95.0) == "capacity_gap"
    # Pinned but ON target → ok, not a gap
    assert classify_env(_vn(23), err_c=0.2, t_amb_c=20.0, sp_c=32.0,
                        p_avg=95.0) == "ok"


def test_control_error_only_at_night_modulating():
    # 23:30, P 50%, err −2 °C (too HOT with mid power) → control error
    assert classify_env(_vn(23), err_c=-2.0, t_amb_c=28.0, sp_c=32.0,
                        p_avg=50.0) == "control_error"
    # Same numbers at 11:00 → env_hot wins (sun window)
    assert classify_env(_vn(11), err_c=-2.0, t_amb_c=28.0, sp_c=32.0,
                        p_avg=50.0) == "env_hot"
    # Same numbers at 16:00 (outside sun + heating windows) → ok
    assert classify_env(_vn(16), err_c=-2.0, t_amb_c=28.0, sp_c=32.0,
                        p_avg=50.0) == "ok"
    # Night but power pinned → capacity_gap, NOT control_error
    assert classify_env(_vn(1), err_c=2.0, t_amb_c=18.0, sp_c=32.0,
                        p_avg=95.0) == "capacity_gap"
    # Night, modulating, within tolerance → ok
    assert classify_env(_vn(1), err_c=0.3, t_amb_c=28.0, sp_c=32.0,
                        p_avg=50.0) == "ok"


def test_sensor_stale_beats_inference():
    assert classify_env(_vn(2), err_c=1.5, t_amb_c=20.0, sp_c=32.0,
                        p_avg=50.0, age_s=400) == "sensor_stale"
    # Fresh telemetry with the same numbers → control_error
    assert classify_env(_vn(2), err_c=1.5, t_amb_c=20.0, sp_c=32.0,
                        p_avg=50.0, age_s=60) == "control_error"


def test_missing_inputs_degrade_to_ok():
    assert classify_env(_vn(23)) == "ok"
    assert classify_env(_vn(23), err_c=None, p_avg=50.0) == "ok"


def test_heating_window_wraps_midnight():
    # 00:30 is inside 22–08; 21:30 is inside the sun EVENING? no — 19–21
    # ends at 21 → 21:30 must behave by numbers, not env_hot.
    assert classify_env(_vn(0), err_c=-2.0, t_amb_c=28.0, sp_c=32.0,
                        p_avg=50.0) == "control_error"
    assert classify_env(_vn(21), err_c=-2.0, t_amb_c=28.0, sp_c=32.0,
                        p_avg=50.0) == "ok"
    # 7:30 still heating window; 8:30 outside
    assert classify_env(_vn(7), err_c=-2.0, t_amb_c=28.0, sp_c=32.0,
                        p_avg=50.0) == "control_error"
    assert classify_env(_vn(8), err_c=-2.0, t_amb_c=28.0, sp_c=32.0,
                        p_avg=50.0) == "ok"


# ─── model_staleness — S7 lifecycle (2026-12-08) ───────────────
def test_staleness_fresh_model_is_none():
    # Fit 12/6, flock started 9/28, now 12/8 → trustworthy
    fit = datetime(2026, 12, 6, tzinfo=timezone.utc)
    flock = datetime(2026, 9, 28, tzinfo=timezone.utc)
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert model_staleness(fit, flock, now=now) is None


def test_staleness_undated_fit_treated_stale():
    # Legacy/manual rows without fit_at must NOT feed the curve blindly.
    assert model_staleness(None, None) is not None


def test_staleness_new_flock_after_fit():
    # z50 lesson: a curve fitted for the OLD flock describes the wrong load.
    fit = datetime(2026, 9, 1, tzinfo=timezone.utc)
    flock = datetime(2026, 12, 1, tzinfo=timezone.utc)
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    reason = model_staleness(fit, flock, now=now)
    assert reason is not None and "đàn mới" in reason


def test_staleness_old_model_dead_fit_job():
    # No new flock, but the nightly fit job has been dead > window.
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    fresh = now - timedelta(days=MODEL_STALE_MAX_AGE_D - 1)
    stale = now - timedelta(days=MODEL_STALE_MAX_AGE_D)
    assert model_staleness(fresh, None, now=now) is None
    assert model_staleness(stale, None, now=now) is not None


def test_staleness_no_flock_row_only_age_gate():
    # Zone without an active cycle: only the age gate applies.
    fit = datetime(2026, 12, 6, tzinfo=timezone.utc)
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert model_staleness(fit, None, now=now) is None
