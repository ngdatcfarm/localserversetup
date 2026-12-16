"""
ThermalController — S3 unified heating law (2026-12-06).

    u = clamp( P_ff + kp·e_eff + I ,  u_min, u_max )

  * ``P_ff = model.p_star(sp, t_amb)`` — the fitted zone curve (S2's
    ``thermal_model.ZoneModelFit``). This replaces BOTH the manifest
    anchor (a blind constant the observer ratcheted) and the ambient
    bias (amb_gain was 0 anyway). Physics does the heavy lifting.
  * ``kp·e_eff`` — proportional trim with a 0.15 °C deadband, same
    sign-preserving shaping as ManifestController (inside the band the
    zone HOLDS P_ff, it does not get a bogus small push).
  * ``I += ki·e·dt`` — the only integrator, clamped to [−20, +20] %,
    and FROZEN when the environment, not the controller, owns the
    error:
      - env_hot        sun hours — fighting the weather winds I up
                       toward the whole evening's deficit (the exact
                       windup the 2-month data showed: rails 88–92%),
      - capacity_gap   pinned at the ceiling — extra integral cannot
                       create heat the hardware does not have,
      - overheat latch ported verbatim from ManifestController
                       (:782–808): trigger sp+0.5, release sp+0.2→0.3 —
                       cutting is instant, resuming is decisive.
  * Two-tier slew (fast 10% / slow 1.5% per tick, split at fast_err
    0.4 °C) — feather near target, climb hard when far.
  * ``sync_state_to_dispatched`` back-solves ``I`` from the level the
    heater is ACTUALLY running (I := u − P_ff − kp·e_eff) so takeover
    after boost/standby/test/estop is bumpless — the legacy bug class
    the failing anti-windup tests pointed at, now impossible by
    construction.

Missing feed-forward inputs (no model yet, no ambient reading) degrade
to a PROVISIONAL anchor: the last dispatched power becomes the working
P_ff and the loop trims around it with P+I (2026-12-16 fix — freezing
instead left an unfitted cold zone stuck at its takeover level). Only a
truly fresh controller with no prior output returns None and defers a
tick to the caller's fallback — never a blind default.

Pure module: no DB, no MQTT. The service layer (HeaterController) owns
model lookup, env-class lookup, and publishing.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def _deadband(err: float, band: float) -> float:
    """Shrink |err| toward zero without ever flipping its sign.
    Same shaping rule as ManifestController (:810–824) — inside the
    band means HOLD, not "a little push the wrong way"."""
    if err > 0:
        return max(0.0, err - band)
    if err < 0:
        return -max(0.0, -err - band)
    return 0.0


class ThermalController:
    # Defaults per the approved plan (06/12). ki is %/°C·MINUTE — dt is
    # measured on the wall clock, so a telemetry stall cannot inflate I
    # (also capped by max_dt_s).
    DEFAULTS = dict(
        kp=2.5,
        ki=0.8,
        deadband_c=0.15,
        i_min=-20.0,
        i_max=20.0,
        fast_err_c=0.4,
        fast_step_pct=10.0,
        slow_step_pct=1.5,
        u_min=0.0,
        u_max=95.0,
        t_over_c=0.5,
        t_over_release_c=0.3,
        max_dt_s=120.0,
    )

    def __init__(self, setpoint: float, p_ff: Optional[float] = None,
                 **overrides):
        p = dict(self.DEFAULTS)
        p.update({k: v for k, v in overrides.items() if v is not None})
        self.setpoint = float(setpoint)
        self.p_ff = None if p_ff is None else float(p_ff)
        self.kp = float(p["kp"])
        self.ki = float(p["ki"])
        self.deadband_c = float(p["deadband_c"])
        self.i_min = float(p["i_min"])
        self.i_max = float(p["i_max"])
        self.fast_err_c = float(p["fast_err_c"])
        self.fast_step_pct = float(p["fast_step_pct"])
        self.slow_step_pct = float(p["slow_step_pct"])
        self.u_min = float(p["u_min"])
        self.u_max = float(p["u_max"])
        self.t_over_c = float(p["t_over_c"])
        self.t_over_release_c = float(p["t_over_release_c"])
        self.max_dt_s = float(p["max_dt_s"])

        self._integral = 0.0
        self._current_output: Optional[float] = None
        self._last_temp: Optional[float] = None
        self._last_ts: Optional[datetime] = None
        self._overheat_latched = False
        # Diagnostics for the actuator_log note decomposition (P_ff/I/env).
        self._last_p_term = 0.0
        self._latched_reason: Optional[str] = None
        # Mirrors Heater.compute_power_manifest's tuning-hash pattern: the
        # service recreates the controller on tuning change, never mutates
        # live state mid-run.
        self._init_tuning_hash: str = ""

    # ─── read-only state ─────────────────────────────────────────
    @property
    def integral_pct(self) -> float:
        return self._integral

    @property
    def overheat_latched(self) -> bool:
        return self._overheat_latched

    @property
    def last_output(self) -> Optional[float]:
        return self._current_output

    def decomposition(self) -> dict:
        """Current term split — stored in actuator_log `note` (S3 plan)."""
        return {
            "p_ff": self.p_ff,
            "p_trim": round(self._last_p_term, 2),
            "i": round(self._integral, 2),
            "env_frozen": self._latched_reason,
        }

    # ─── the control law ─────────────────────────────────────────
    def __call__(self, temp_c: float, *,
                 p_ff: Optional[float] = None,
                 env_class: Optional[str] = None,
                 now: Optional[datetime] = None) -> Optional[float]:
        """One tick. Returns output %, or None when there is nothing
        solid to compute against yet (no FF and no prior output).
        """
        if p_ff is not None:
            self.p_ff = float(p_ff)
        now = now or datetime.now(timezone.utc)

        # ── Over-temperature latch — ported verbatim from
        #    ManifestController.__call__ (:783–808). Trigger sp+t_over;
        #    release only t_over_release BELOW the trigger; hold u_min
        #    while latched, and keep _current_output assigned so the
        #    first released tick slews from the REAL dispatched level.
        trigger_c = self.setpoint + self.t_over_c
        if temp_c >= trigger_c:
            self._overheat_latched = True
        elif temp_c < trigger_c - self.t_over_release_c:
            self._overheat_latched = False
        if self._overheat_latched:
            self._current_output = self.u_min
            self._last_temp = temp_c
            self._latched_reason = "overheat"
            # Do not integrate while cutting; the clock is not reset.
            self._last_ts = now
            return self._current_output

        err = self.setpoint - temp_c           # positive = cold
        e_eff = _deadband(err, self.deadband_c)
        p_term = self.kp * e_eff

        # ── Integral ───────────────────────────────────────────────
        frozen_by = None
        if env_class in ("env_hot", "capacity_gap"):
            # The deficit belongs to the weather / the hardware ceiling,
            # not to the loop. Integrating it would wind I to the rail
            # exactly when it can do nothing — the 2-month pathology.
            frozen_by = env_class
        if frozen_by is None and self._overheat_latched:
            frozen_by = "overheat"       # unreachable, belt-and-braces

        if self.p_ff is None:
            # No fitted model / no ambient reading. Previously this froze
            # the output at the takeover level (2026-12-16 bug: an
            # unfitted zone sitting at 10%/heater while 14 °C below
            # setpoint — "auto" in name only, P term discarded). Now: use
            # the last DISPATCHED level as a PROVISIONAL feed-forward and
            # fall through to normal P+I compose. The controller anchors
            # around wherever the heater actually is and lets kp·e_eff +
            # I drive temp toward setpoint. Bounded by u_min/u_max,
            # two-tier slew, and the [i_min,i_max] clamp — so a wrong
            # anchor cannot run away, and the moment the real p_ff arrives
            # (line 143) it replaces the provisional value seamlessly.
            if self._current_output is None:
                # Truly fresh controller — nothing to anchor on at all.
                # Return None: the service falls back to PLUS TIME for
                # one tick, then syncs the real level in.
                self._latched_reason = frozen_by or "no-model"
                self._last_ts = now
                return None
            self.p_ff = float(self._current_output)
            self._latched_reason = (frozen_by or "") + " provisional-ff"
            self._latched_reason = self._latched_reason.strip() or "provisional-ff"

        if frozen_by is None:
            dt_s = 0.0
            if self._last_ts is not None:
                dt_s = (now - self._last_ts).total_seconds()
            dt_s = _clamp(dt_s, 0.0, self.max_dt_s)
            self._integral = _clamp(
                self._integral + self.ki * err * (dt_s / 60.0),
                self.i_min, self.i_max,
            )
        self._latched_reason = frozen_by

        # ── Compose + clamp ────────────────────────────────────────
        target = _clamp(self.p_ff + p_term + self._integral,
                        self.u_min, self.u_max)

        # ── Two-tier slew (same rationale as ManifestController
        #    :858–882: climb hard when genuinely far, feather near the
        #    target so a 0.2 °C overshoot cannot launch the next swing)
        if self._current_output is not None:
            cap = (self.fast_step_pct if abs(err) >= self.fast_err_c
                   else self.slow_step_pct)
            delta = target - self._current_output
            target = _clamp(target,
                            self._current_output - cap,
                            self._current_output + cap)
            target = _clamp(target, self.u_min, self.u_max)

        self._current_output = target
        self._last_temp = temp_c
        self._last_p_term = p_term
        self._last_ts = now
        return target

    # ─── bumpless transfer ───────────────────────────────────────
    def sync_state_to_dispatched(self, dispatched_pct: float,
                                 current_temp: float,
                                 p_ff: Optional[float] = None) -> None:
        """Take over from an override (boost/standby/test/estop) or from
        another controller without a jump: back-solve the integral that
        WOULD have produced the level actually being dispatched.

            I := dispatched − P_ff − kp·e_eff(temp)

        Clamped to [i_min, i_max]; the slew then continues from the real
        output. This is the anti-windup-by-construction the legacy
        InverterTempController tests have been demanding all along.
        """
        if p_ff is not None:
            self.p_ff = float(p_ff)
        err = self.setpoint - float(current_temp)
        if self.p_ff is None:
            # Cannot decompose without FF — at least stop the slew from
            # a stale level, and zero the integral so the first real
            # tick rebuilds it from the synced output.
            self._integral = 0.0
        else:
            p_term = self.kp * _deadband(err, self.deadband_c)
            self._integral = _clamp(float(dispatched_pct) - self.p_ff
                                    - p_term, self.i_min, self.i_max)
        self._current_output = float(dispatched_pct)
        self._last_temp = float(current_temp)

    def set_setpoint(self, new_sp: float) -> None:
        """Retarget without resetting state — the zone profile walks the
        setpoint down ~0.5 °C/day; integral continuity is the point."""
        self.setpoint = float(new_sp)

    def reset(self) -> None:
        self._integral = 0.0
        self._overheat_latched = False
        self._latched_reason = None
