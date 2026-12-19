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
                       create heat the hardware does not have (since
                       17/12 this freeze is CONDITIONAL: it engages
                       only while the composed demand actually sits at
                       u_max, because an early freeze stranded the
                       baseline+I at 96.6 % below the ceiling the
                       zone genuinely needed),
      - overheat latch ported verbatim from ManifestController
                       (:782–808): trigger sp+0.5, release sp+0.2→0.3 —
                       cutting is instant, resuming is decisive. Its
                       RISING EDGE additionally retreats a provisional
                       p_ff one step (A, 2026-12-17): a latch is
                       zone-local proof the baseline sits above the hold
                       level, and no env freeze may hide that evidence —
                       the asymmetry is what turned 234 into a relay.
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
        # Phase 1 (2026-12-16): adaptive-FF integral migration. While the
        # FF is PROVISIONAL (self-anchored, no fitted model), a rail-pinned
        # integral means the anchor is wrong — shift authority from I to
        # p_ff so the baseline keeps climbing past the ±i_max rail instead
        # of plateauing (zone 233 died at 47% = 0 + 27.5 + 20).
        ff_migrate_pct_per_min=3.0,
        migrate_min_rail_ticks=3,
        # A+B (2026-12-17): the retreat half. Migration alone is one-way
        # under sun (env_hot freezes I, so pinned_low never arms) — a cold
        # morning legitimately ratchets p_ff to the CEILING, which is a
        # heat-UP demand, never the hold level. The zone then degenerates
        # into a latch-only relay (234: 100%→0% sawtooth every ~10 min).
        # ff_retreat_on_latch_pct: each overheat-latch RISING EDGE is
        # local, sensor-proven evidence the baseline is too high — back
        # p_ff off one step (immune to the env_hot freeze, only while
        # provisional). ff_headroom_pct: a provisional baseline parked at
        # u_max starves P+I of authority, so keep it this far below the
        # ceiling; the headroom is what kp·e and I spend on transients.
        ff_retreat_on_latch_pct=10.0,
        ff_headroom_pct=20.0,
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
        self.ff_migrate_pct_per_min = float(p["ff_migrate_pct_per_min"])
        self.migrate_min_rail_ticks = float(p["migrate_min_rail_ticks"])
        self.ff_retreat_on_latch_pct = float(p["ff_retreat_on_latch_pct"])
        self.ff_headroom_pct = float(p["ff_headroom_pct"])

        self._integral = 0.0
        # Adaptive-FF state (Phase 1). _provisional: p_ff currently holds a
        # self-anchored value, NOT a model-provided one — migration only
        # ever runs in that mode. _rail_ticks: consecutive ticks the
        # integral has sat pinned against a rail. _ff_migrated: set once any
        # shift happened — the service uses (provisional && migrated) as
        # the persist trigger.
        self._provisional = False
        self._rail_ticks = 0
        self._ff_migrated = False
        self._latch_retreats = 0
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

    @property
    def provisional(self) -> bool:
        """True while p_ff is a self-anchored (non-model) value."""
        return self._provisional

    @property
    def ff_migrated(self) -> bool:
        """True once integral migration has ever shifted p_ff — persist
        trigger for the service (the adaptive baseline is worth saving).
        Latch-driven retreats set it too: retreated experience is exactly
        what must survive a restart."""
        return self._ff_migrated

    @property
    def latch_retreats(self) -> int:
        """How many overheat-latch edges have backed the provisional
        baseline down — the equilibrium-search counter."""
        return self._latch_retreats

    def decomposition(self) -> dict:
        """Current term split — stored in actuator_log `note` (S3 plan)."""
        return {
            "p_ff": self.p_ff,
            "p_trim": round(self._last_p_term, 2),
            "i": round(self._integral, 2),
            "env_frozen": self._latched_reason,
            "provisional": self._provisional,
            "latch_retreats": self._latch_retreats,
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
            # A model-supplied FF always wins and DISARMS migration —
            # nightly 'fit' replaces the provisional baseline seamlessly.
            self.p_ff = float(p_ff)
            self._provisional = False
        now = now or datetime.now(timezone.utc)

        # ── Over-temperature latch — ported verbatim from
        #    ManifestController.__call__ (:783–808). Trigger sp+t_over;
        #    release only t_over_release BELOW the trigger; hold u_min
        #    while latched, and keep _current_output assigned so the
        #    first released tick slews from the REAL dispatched level.
        trigger_c = self.setpoint + self.t_over_c
        if temp_c >= trigger_c:
            # A (2026-12-17): a latch RISING EDGE while provisional is
            # sensor-proven, zone-local evidence the FF baseline is too
            # high for now — back it off one step. Deliberately NOT
            # gated on frozen_by: the env_hot freeze protects the
            # baseline from WEATHER windup (going UP); heat the zone
            # itself produced cannot be faked by the sun, so retreat
            # keeps full authority in every env class. No I compensation:
            # this tick already dispatches u_min via the latch, and the
            # lower post-release level IS the designed derate.
            if (not self._overheat_latched and self._provisional
                    and self.p_ff is not None):
                self.p_ff = _clamp(self.p_ff - self.ff_retreat_on_latch_pct,
                                   self.u_min, self.u_max)
                self._ff_migrated = True
                self._latch_retreats += 1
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
        if env_class == "env_hot":
            # The deficit belongs to the weather, not to the loop.
            # Integrating a sun-shaped hole winds I toward the whole
            # evening's fake deficit — the 2-month pathology. env_hot
            # keeps the unconditional freeze: the sun can push temp
            # over setpoint with ZERO power, so no I movement under
            # sun is trustworthy in EITHER direction.
            frozen_by = "env_hot"
        elif env_class == "capacity_gap":
            # Direction 2 (2026-12-17): freeze ONLY while the ceiling
            # is actually pinned. "Extra integral cannot create heat
            # the hardware does not have" is true at u_max — and only
            # there. With composed demand below the ceiling the
            # integral still has real work to do; freezing it early
            # was half of the 96.6 % trap (I stranded at +12.1 of 20).
            pinned_now = (self.p_ff is None
                          or self.p_ff + p_term + self._integral
                          >= self.u_max - 0.5)
            if pinned_now:
                frozen_by = "capacity_gap"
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
            self._provisional = True
            self._latched_reason = (frozen_by or "") + " provisional-ff"
            self._latched_reason = self._latched_reason.strip() or "provisional-ff"

        dt_s = 0.0
        if self._last_ts is not None:
            dt_s = (now - self._last_ts).total_seconds()
        dt_s = _clamp(dt_s, 0.0, self.max_dt_s)

        if frozen_by is None:
            self._integral = _clamp(
                self._integral + self.ki * err * (dt_s / 60.0),
                self.i_min, self.i_max,
            )
        self._latched_reason = frozen_by

        # ── Adaptive-FF integral migration (Phase 1, 2026-12-16) ────
        # Only while the FF is provisional: a rail-pinned integral with a
        # still-present error means the anchored baseline sits below (or
        # above) the level that actually holds setpoint. Move the effort
        # from I into p_ff so the compose can exceed ±i_max reach. The
        # SUM p_ff + I is preserved on the shift tick (bumpless); the
        # climb comes from I re-winding toward the rail on later cold
        # ticks — still bounded by two-tier slew and u_max. env_hot /
        # capacity_gap freeze migration exactly like the integral: never
        # blame the weather or the hardware for the baseline.
        if (self._provisional and frozen_by is None
                and self.p_ff is not None):
            eps = 1e-6
            pinned_high = (self._integral >= self.i_max - eps
                           and err > self.deadband_c)
            pinned_low = (self._integral <= self.i_min + eps
                          and err < -self.deadband_c)
            if pinned_high or pinned_low:
                self._rail_ticks += 1
            else:
                self._rail_ticks = 0
            if self._rail_ticks >= self.migrate_min_rail_ticks:
                shift = min(self.ff_migrate_pct_per_min * dt_s / 60.0,
                            2 * self.fast_step_pct)
                if pinned_high:
                    self.p_ff = _clamp(self.p_ff + shift,
                                       self.u_min, self.u_max)
                    self._integral = _clamp(self._integral - shift,
                                            self.i_min, self.i_max)
                elif pinned_low:
                    self.p_ff = _clamp(self.p_ff - shift,
                                       self.u_min, self.u_max)
                    self._integral = _clamp(self._integral - shift,
                                            self.i_min, self.i_max)
                self._ff_migrated = True
                self._rail_ticks = 0

        # ── B (2026-12-17): provisional headroom cap ───────────────
        # A baseline parked AT the ceiling leaves P+I nothing to push
        # with and makes every cold transient a latch event. Cap it
        # ff_headroom_pct below u_max — u_max itself stays reachable via
        # trim+I. Applied AFTER anchoring and migration and to any
        # service-restored seed (p_ff set pre-tick), so all three entry
        # paths converge on the same ceiling. Model FF (non-provisional)
        # is never capped — the fitted curve owns that authority.
        # GATED on frozen_by is None (live-data lesson, 234 evening):
        # under a freeze the integral cannot refill the headroom, so
        # capping there would strand a genuinely capacity-short zone
        # BELOW the ceiling it actually needs (100 → 84.5 while already
        # 1 °C under setpoint). The cap is a settle-regime device;
        # while the environment owns the error, full-power-on-baseline
        # is the CORRECT state, and retreat (A, never gated) is what
        # walks it back when proven too high. capacity_gap is excluded
        # by name because direction 2 lets it run UNfrozen while
        # headroom exists — letting the cap bite there would instantly
        # undo the authority the gap rule is rebuilding.
        if (self._provisional and self.p_ff is not None
                and frozen_by is None and env_class != "capacity_gap"):
            ff_cap = max(self.u_min, self.u_max - self.ff_headroom_pct)
            if self.p_ff > ff_cap:
                self.p_ff = ff_cap

        # ── Direction 1 (2026-12-17): capacity-gap full-power authority ──
        # capacity_gap is the classifier SAYING "hardware is the limit
        # and the zone is still cold" — for a provisional baseline the
        # proven-correct hold level in that regime IS u_max (a fitted
        # model would already return ~100 there; the cap must not make
        # the scaffolding dumber than the physics). Walk the baseline
        # back up at the migration rate — same 3 %/min ramp, still
        # slew-limited downstream, still bracketed by retreat (A): if
        # the sun returns and temp latches at sp+0.5, every edge takes
        # 10 % back off. Full authority UP only under proven deficit;
        # never faster than the ladder that climbed there this morning.
        if (env_class == "capacity_gap" and self._provisional
                and self.p_ff is not None and self.p_ff < self.u_max
                and err > self.deadband_c):
            climb = min(self.ff_migrate_pct_per_min * dt_s / 60.0,
                        2 * self.fast_step_pct)
            self.p_ff = min(self.p_ff + climb, self.u_max)
            self._ff_migrated = True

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
        self._rail_ticks = 0
        self._latch_retreats = 0
