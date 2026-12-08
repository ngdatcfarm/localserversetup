"""
Inverter-style PID temperature controller for chicken brooder heating.

Replaces simple_pid.PID in brooder_service.py as of v1.5.7 (2026-09-28).

Design rationale (operator spec, in Vietnamese):
    "Nó hoạt động cứ như dimmer công suất cho relay chứ không phải là
    một hệ inverter nhiệt" — current PID behavior is a relay dimmer,
    not a thermal inverter.

    Operator's inverter spec:
    1. Far from setpoint → push 100% to heat fast
    2. Approaching setpoint → smoothly reduce power
    3. At setpoint → maintain a "holding power" (20-40%) to compensate
       for ambient heat loss — ABSOLUTELY DO NOT cut to 0% (causes
       sinusoidal temp oscillation: too hot ↔ too cold)
    4. Above setpoint + 0.5°C safety margin → force 0% (emergency
       soft-cutoff to prevent thermal runaway)

Why this isn't simple_pid.PID:
    - simple_pid has unbounded integral → windup causes overshoot
    - simple_pid uses D-on-Error → "derivative kick" when setpoint
      changes (e.g., operator adjusts from 33.5 → 33.0)
    - simple_pid doesn't enforce minimum holding power at setpoint
    - simple_pid has no emergency soft-cutoff

API compatibility:
    Drop-in replacement for simple_pid.PID. Same constructor signature
    and attribute names so existing Heater/BrooderNode code doesn't need
    widespread changes.

    Attributes kept for compat:
      - Kp, Ki, Kd (parameters)
      - setpoint (float)
      - output_limits (tuple)
      - sample_time (None or float — bypass with None for unit tests)
      - auto_mode (bool)
      - _integral, _last_error, _last_output, _last_input
      - _d_state (kept for compat, now stores last D value)

    Methods:
      - __call__(input_, dt=None, *, skip_slew=False) → float output
      - reset() → reset all state
      - set_auto_mode(enabled, last_output=None) → bumpless transfer
"""

from typing import Optional, Tuple


# Default tuning for chicken brooder thermal dynamics.
# Kp=6, Ki=0.5, Kd=25 chosen empirically for ~5000J/K heat capacity
# brooders with 1500W heaters and ~50-100W ambient heat loss. Ki=0.5
# is intentionally faster than simple_pid's default 0.25 — thermal
# systems need faster integral accumulation to track heat-loss rate.
DEFAULT_KP = 6.0
DEFAULT_KI = 0.5
DEFAULT_KD = 25.0


class InverterTempController:
    """PID temperature controller with anti-windup clamp and D-on-Measurement.

    Use as a drop-in replacement for simple_pid.PID. The output is always
    clamped to output_limits (default [0, 100] for percent power).

    Behavior summary:
      - Cold zone (err > 0): P + I + D, integral accumulates up to 100.
      - At setpoint (err = 0): output = I (holding power from memory).
      - Slightly warm (0 > err > -0.5): P + I + D, integral decays toward 0.
      - Above setpoint + 0.5°C: force 0% (soft-cutoff, integral reset).
      - Output rate-limited to 10%/sec (slew).

    Anti-windup:
      Integral clamped to [0, 100] after every accumulation. Symmetric
      clamp prevents both positive windup (overshoot) and reverse windup
      (negative integral causing over-decrease).

    Derivative on Measurement:
      D = -Kd * (T_current - T_prev) / dt
      Reacts only to actual temp changes, not setpoint changes. Avoids
      "derivative kick" when operator adjusts setpoint.
    """

    # Class-level constants — tunable per-instance if needed (see
    # __init__ args), but defaults reflect operator's inverter spec.
    DEFAULT_DEADBAND_CUTOFF_C = 0.5   # above setpoint + this -> force 0
    # 2026-09-29: ramp rate 10 -> 25 %/s. Operator feedback: cold-start with
    # 10%/s + 2s tick = 20% max change per tick felt too slow ("vài % một
    # rất lâu"). With 25%/s + 2s tick = 50% max change per tick — cold-start
    # reaches target in 2 ticks instead of 5, still smooth (no bang-bang).
    # Inverter behavior (holding power at setpoint, soft-cutoff at +0.5°C,
    # anti-windup clamp) unchanged — only the slew ceiling moved up.
    DEFAULT_SLEW_RATE_PER_SEC = 25.0  # max output rate change
    # 2026-09-29: MIN_STEP_PCT and MAX_STEP_PCT force a bang-bang style
    # response when the operator wants decisive action. Without these, PID
    # output changes only 2-5% per tick near setpoint — too slow to react to
    # temperature swings caused by hot weather (sun hit, clouds, ventilation
    # change). With min=23% max=70%, every direction change produces a real
    # swing (e.g., 50% -> 73% or 50% -> 27%), giving the brooder responsive
    # thermal control instead of crawling toward target. Min step only fires
    # when PID target != last_output (delta != 0); at perfect steady state
    # the controller sits quietly.
    DEFAULT_MIN_STEP_PCT = 0.0     # disabled by default (use 23 for "force 23%")
    DEFAULT_MAX_STEP_PCT = 100.0   # disabled by default (slew ceiling already caps)
    DEFAULT_INTEGRAL_MIN = 0.0
    DEFAULT_INTEGRAL_MAX = 100.0

    def __init__(
        self,
        Kp: float = DEFAULT_KP,
        Ki: float = DEFAULT_KI,
        Kd: float = DEFAULT_KD,
        setpoint: float = 33.5,
        output_limits: Tuple[float, float] = (0.0, 100.0),
        sample_time: Optional[float] = None,
        deadband_cutoff_c: float = DEFAULT_DEADBAND_CUTOFF_C,
        slew_rate_per_sec: float = DEFAULT_SLEW_RATE_PER_SEC,
        min_step_pct: float = DEFAULT_MIN_STEP_PCT,
        max_step_pct: float = DEFAULT_MAX_STEP_PCT,
    ):
        self.Kp = float(Kp)
        self.Ki = float(Ki)
        self.Kd = float(Kd)
        self.setpoint = float(setpoint)
        self.output_limits = tuple(output_limits)
        self.sample_time = sample_time
        # 2026-09-29: min_step_pct forces a minimum change per tick when PID
        # demands a direction change (delta != 0). max_step_pct caps the
        # change per tick. Combined with slew_rate_per_sec:
        #   effective_max_change = min(slew_rate * dt, max_step_pct)
        #   effective_min_change = min_step_pct (only if delta != 0)
        self._min_step_pct = float(min_step_pct)
        self._max_step_pct = float(max_step_pct)

        # Anti-windup clamp bounds (override defaults only if you know
        # what you're doing — sym [0,100] is intentional).
        self._integral_min = self.DEFAULT_INTEGRAL_MIN
        self._integral_max = self.DEFAULT_INTEGRAL_MAX

        # Emergency soft-cutoff: above setpoint + this, force 0%.
        self._deadband_cutoff_c = float(deadband_cutoff_c)

        # Slew rate limit (per second). With 5s tick → max change per
        # tick = slew_rate * 5. Default 10%/sec → 50%/5sec.
        self._slew_rate_per_sec = float(slew_rate_per_sec)

        # State (compatible with simple_pid attribute names).
        self.auto_mode = True
        self._integral = 0.0
        self._last_error = 0.0
        self._last_output: Optional[float] = None
        self._last_input: Optional[float] = None  # for D-on-Measurement
        self._d_state = 0.0  # last D value (compat with simple_pid)

    def __call__(
        self,
        input_: float,
        dt: Optional[float] = None,
        *,
        skip_slew: bool = False,
    ) -> float:
        """Compute output power (0-100%) for current temperature.

        Args:
            input_: Current temperature reading (°C).
            dt: Time delta since last call (seconds). If None, uses
                sample_time (or 5.0 default = telemetry cadence).
            skip_slew: If True, bypass the slew-rate clamp and return
                the raw PID target. Used by v1.5.5 boost→PID snap to
                avoid slowly slewing down from boost_pct.

        Returns:
            Output power as float in [output_limits[0], output_limits[1]].
        """
        if dt is None:
            dt = self.sample_time if self.sample_time else 5.0

        # Emergency soft-cutoff: above setpoint + safety margin.
        # Reset integral too — zone is dangerously warm, no point
        # carrying "heat demand" memory when we just forced 0%.
        # Also bypasses slew (operator spec: "force 0%" — every second
        # of continued heating risks thermal runaway).
        soft_cutoff = input_ > self.setpoint + self._deadband_cutoff_c
        if soft_cutoff:
            target = 0.0
            self._integral = 0.0
            d = 0.0
        else:
            err = self.setpoint - input_

            # P term — proportional to current error.
            p = self.Kp * err

            # I term — accumulate error over time with anti-windup clamp.
            # Clamping to [0, 100] keeps "holding power" bounded:
            #   - Upper clamp: prevents overshoot when zone finally
            #     reaches setpoint after a long cold period.
            #   - Lower clamp at 0: prevents negative integral from
            #     causing over-decrease (would make zone drop too far
            #     below setpoint, then re-accumulate → oscillation).
            self._integral += self.Ki * err * dt
            if self._integral < self._integral_min:
                self._integral = self._integral_min
            elif self._integral > self._integral_max:
                self._integral = self._integral_max

            # D term — derivative on MEASUREMENT (not error).
            # Reacts only to actual temp changes, not setpoint changes.
            # When operator adjusts setpoint, no "derivative kick".
            if self._last_input is not None and dt > 0:
                d = -self.Kd * (input_ - self._last_input) / dt
            else:
                d = 0.0

            target = p + self._integral + d

        # Update state for next call.
        self._last_input = input_
        self._last_error = self.setpoint - input_
        self._d_state = d

        # Clamp output to output_limits.
        target = max(self.output_limits[0],
                     min(self.output_limits[1], target))

        # Slew rate limit + min/max step (unless skip_slew requested OR
        # soft-cutoff fired — operator's "force 0%" spec demands immediate
        # cut). skip_slew is used by v1.5.5 boost->PID snap: when boost ends,
        # we want output to snap to PID target without slowly slewing down
        # from boost_pct.
        #
        # 2026-09-29: added min/max step floor+ceiling. Without min floor,
        # PID output changes only 2-5% per tick near setpoint — too slow to
        # react to thermal disturbances (hot weather, sun hit). With
        # min=23% max=70%, every direction change produces a real swing,
        # giving the brooder responsive thermal control.
        #   effective_max = min(slew_rate * dt, max_step_pct)
        #   effective_min = min_step_pct (only if delta != 0)
        if (not skip_slew and not soft_cutoff
                and self._last_output is not None):
            delta = target - self._last_output
            # Combined ceiling: take the tighter of slew and explicit cap
            max_change = min(self._slew_rate_per_sec * dt,
                             self._max_step_pct)
            if delta > max_change:
                target = self._last_output + max_change
            elif delta < -max_change:
                target = self._last_output - max_change
            # Min floor: only when PID demands direction change (delta != 0).
            # IMPORTANT: don't apply min floor if it would push target outside
            # output_limits [0, 100] — a negative direction-change near 0%
            # must clamp to 0, not "step down to -23".
            elif 0 < delta < self._min_step_pct:
                candidate = self._last_output + self._min_step_pct
                target = min(candidate, self.output_limits[1])
            elif -self._min_step_pct < delta < 0:
                candidate = self._last_output - self._min_step_pct
                target = max(candidate, self.output_limits[0])
            # else: delta == 0 OR already within [min, max] — no change
        # Re-clamp to output_limits after step logic (handles the
        # "step would push past output_limits" edge case above).
        target = max(self.output_limits[0],
                     min(self.output_limits[1], target))

        self._last_output = target
        return target

    def reset(self) -> None:
        """Reset all PID state (used by reset_pid_bumpless)."""
        self._integral = 0.0
        self._last_error = 0.0
        self._last_output = None
        self._last_input = None
        self._d_state = 0.0

    def set_auto_mode(self, enabled: bool, last_output: Optional[float] = None) -> None:
        """Bumpless transfer support (mirror simple_pid API).

        When switching from manual to auto, initialize _last_output to
        the current manual output so the next __call__ doesn't snap.
        """
        self.auto_mode = bool(enabled)
        if last_output is not None:
            self._last_output = float(last_output)


# Convenience factory matching simple_pid.PID(...) signature.
def PID(
    Kp: float = DEFAULT_KP,
    Ki: float = DEFAULT_KI,
    Kd: float = DEFAULT_KD,
    setpoint: float = 33.5,
    output_limits: Tuple[float, float] = (0.0, 100.0),
    sample_time: Optional[float] = None,
    **kwargs,
) -> InverterTempController:
    """Factory matching simple_pid.PID() signature for drop-in replacement.

    Accepts and ignores extra kwargs (e.g., differential_on_measurement,
    proportional_on_measurement) since InverterTempController has fixed
    semantics (D-on-Measurement, P-on-Error is the only mode).
    """
    return InverterTempController(
        Kp=Kp,
        Ki=Ki,
        Kd=Kd,
        setpoint=setpoint,
        output_limits=output_limits,
        sample_time=sample_time,
    )


# ════════════════════════════════════════════════════════════════════════════
#  PLUS TIME Controller — 3-Zone Incremental PID (2026-09-29)
# ════════════════════════════════════════════════════════════════════════════
#
# Replaces the positional InverterTempController when PLUS TIME mode is
# active. Implements the 3-zone architecture from operator-approved spec:
#
#   Zone 3: T_cur >= T_sp + T_over         → force cutoff to floor
#   Elsewhere: output rate scales linearly with how far outside
#   ±deadband_c we are — 0 at the band edge, full slew at t_band_c.
#
# Why a separate class instead of a mode flag on InverterTempController:
#   - The two algorithms share almost no state (positional tracks integral,
#     incremental tracks error history). Mixing them in one class invites
#     bugs from forgotten resets on mode transitions.
#   - PLUS TIME is opt-in (operator toggle). Default mode keeps using
#     positional PID without any behavior change — preserves Zone 49's
#     current production behavior for A/B comparison.
#
# Key behavior vs positional (InverterTempController):
#   - VELOCITY FORM: ΔU instead of U. No integral memory → no windup
#     bug we just diagnosed on Zone 49 (2026-09-28).
#   - CONTINUOUS RATE: ΔU per tick scales linearly with the distance
#     outside ±deadband_c, so there is no step at the band edge and no
#     1%/tick crawl inside it.
#   - TRIM CHANNEL: a small PID correction (capped at trim_rate_pct)
#     runs everywhere, including inside the band, so the output walks
#     to its true holding level instead of freezing where it stood.
#   - SETPOINT SMOOTHER: internal SP ramps to target at ramp_rate,
#     preventing derivative kick on operator setpoint change.
#   - HARD CEILING/FLOOR: max_output_pct=95 (not 100) to leave headroom
#     for emergency; min_output_pct=0 (operator chose to drop 60% floor
#     — too restrictive for hot midday / older chicks self-heating).
#
# Operator-approved parameters (2026-09-29 spec):
#   Kp=14, Ki=0.03, Kd=20, deadband=0.12°C, max_delta=5%/cycle (2.5%/s),
#   T_band=1.0°C, T_over=0.5°C, ramp_rate=0.4°C/min (cold-start ~20min)
# Updated 2026-09-30: continuous rate law + trim_rate_pct; deadband is
# now the inner no-fast-drive band (0.20°C), t_band the full-slew point.
# ────────────────────────────────────────────────────────────────────────────


class IncrementalInverterController:
    """3-zone velocity PID controller for PLUS TIME mode.

    NOT a drop-in replacement for simple_pid.PID or InverterTempController —
    it's a separate algorithm with different semantics (velocity vs positional).
    Use only when operator has activated PLUS TIME for the zone.

    Behavior summary:
      - Over target (Zone 3): force output to min_output_pct, reset
        error history, snap internal SP back to target.
      - Everywhere else: output moves at a rate proportional to how far
        outside the inner band we are — 0 at |e| <= deadband_c, ramping
        linearly to the full max_delta_per_cycle at |e| >= t_band_c.
        The warm direction is multiplied by descent_scale, because cutting
        power is cheap and adding it back is not.
      - Inside the band the PID trim channel still runs, clamped to
        trim_rate_pct, so a standing offset is driven out by integral
        action rather than freezing the output.

    Why this replaced the old 3-zone split (2026-09-30): the binary
    Zone 1 / Zone 2 boundary produced two bad behaviours at once — a
    full-slew jerk the instant |e| crossed t_band_c, and a ~1%/tick
    crawl below it, because the incremental P-term is a RATE term and
    a slow plant barely moves the error between ticks.

    Anti-windup: the trim channel is clamped to trim_rate_pct and the
    total ΔU to max_delta_per_cycle, so no term can run away.

    Derivative: standard D-on-error form (D = (e - 2*e_last + e_prev)/dt).
    Reacts to error acceleration. When operator changes setpoint slowly
    via the internal SP ramp, D stays bounded.
    """

    # Operator-approved defaults (2026-09-29 spec, Zone 49 calibration):
    DEFAULT_KP = 14.0                   # incremental P-gain
    DEFAULT_KI = 0.03                   # incremental I-coefficient (per sec)
    DEFAULT_KD = 20.0                   # incremental D-gain
    DEFAULT_DEADBAND_C = 0.20           # inner band: |e| ≤ this → no fast drive
    DEFAULT_MAX_DELTA_PER_CYCLE = 5.0   # slew cap per tick (% abs)
    DEFAULT_MIN_OUTPUT_PCT = 0.0        # operator dropped 60% floor — too hot
    DEFAULT_MAX_OUTPUT_PCT = 95.0       # leave 5% headroom for emergencies
    DEFAULT_T_BAND_C = 0.8              # |e| beyond this → full slew
    DEFAULT_T_OVER_C = 0.5              # Zone 3 cutoff (above setpoint)
    DEFAULT_RAMP_RATE_C_PER_MIN = 0.4   # internal SP ramp (cold-start ~20min)
    # Max ΔU from the PID trim channel per tick. This is the "smooth and
    # small inside the band" ceiling — it bounds how fast the integral can
    # walk output toward the holding level, and also caps how much SHT40
    # noise the P/D terms can inject.
    DEFAULT_TRIM_RATE_PCT = 2.0
    # Asymmetry between the two directions of the drive channel. Cutting
    # power is always safe; adding it isn't. Overshooting the setpoint by a
    # few tenths is harmless, but undershooting chills the flock and the
    # recovery is slow because the plant is sluggish. So the warm side gets
    # a larger rate for the same error. Measured on zone 49 (2026-09-30):
    # at err=-0.22 the symmetric law gave 7%/tick, which is slower than the
    # accidental -20%/tick burst the old D-term used to produce.
    DEFAULT_DESCENT_SCALE = 2.0
    # Smallest power change worth sending to the drive, per channel, per
    # tick. Below this the carbon-fibre element makes no measurable thermal
    # difference, so a 1-2% "adjustment" is precision theatre: it moves the
    # number without moving the temperature. On zone 49 (2026-09-30) 6% was
    # still observed to under-correct, so the operator raised it to 12% per
    # channel — 24% across the 2-channel zone. This is a floor, not a
    # rounding grid: deltas above it are left alone, and a zero delta (no
    # error signal at all) stays zero — the floor promotes an action the
    # controller already decided to take, it never invents one.
    #
    # The live value comes from brooder_plus_time_tuning.min_step_pct; this
    # constant is only the first-run default.
    #
    # F2 (2026-12-06): lowered 12.0 → 1.5. At 12% the floor itself was a
    # quantizer: with max_delta_per_cycle=5 the promote-then-cap order meant
    # every micro-move became exactly ±12%, bypassing the slew ceiling — the
    # output rail-to-railed (88–92% of evening ticks at P≤5 or P≥95) and
    # could never hold a middle. 1.5% is the honest "element actually moves"
    # floor; the slew cap now binds on top of it. Migration 123 lowers any
    # DB row still sitting at the old seed values (>=10) without clobbering
    # a deliberate small tuning.
    DEFAULT_MIN_STEP_PCT = 1.5

    def __init__(
        self,
        setpoint: float = 33.5,
        Kp: float = DEFAULT_KP,
        Ki: float = DEFAULT_KI,
        Kd: float = DEFAULT_KD,
        deadband_c: float = DEFAULT_DEADBAND_C,
        max_delta_per_cycle: float = DEFAULT_MAX_DELTA_PER_CYCLE,
        min_output_pct: float = DEFAULT_MIN_OUTPUT_PCT,
        max_output_pct: float = DEFAULT_MAX_OUTPUT_PCT,
        t_band_c: float = DEFAULT_T_BAND_C,
        t_over_c: float = DEFAULT_T_OVER_C,
        ramp_rate_c_per_min: float = DEFAULT_RAMP_RATE_C_PER_MIN,
        trim_rate_pct: float = DEFAULT_TRIM_RATE_PCT,
        descent_scale: float = DEFAULT_DESCENT_SCALE,
        min_step_pct: float = DEFAULT_MIN_STEP_PCT,
    ):
        # Gains
        self.Kp = float(Kp)
        self.Ki = float(Ki)
        self.Kd = float(Kd)

        # Zone thresholds
        self.deadband_c = float(deadband_c)
        self.t_band_c = float(t_band_c)
        self.t_over_c = float(t_over_c)

        # Gentle-trim ceiling inside the band (% per tick)
        self.trim_rate_pct = float(trim_rate_pct)

        # Warm-side rate multiplier (see DEFAULT_DESCENT_SCALE)
        self.descent_scale = float(descent_scale)

        # Minimum meaningful ΔU (see DEFAULT_MIN_STEP_PCT)
        self.min_step_pct = float(min_step_pct)

        # Output limits
        self.min_output_pct = float(min_output_pct)
        self.max_output_pct = float(max_output_pct)

        # Per-cycle slew cap
        self.max_delta_per_cycle = float(max_delta_per_cycle)

        # Setpoint ramp rate (converted to per-second for direct multiplication)
        self.ramp_rate_c_per_sec = float(ramp_rate_c_per_min) / 60.0

        # Setpoint (system target — what operator sets in UI)
        self.setpoint = float(setpoint)

        # Internal state
        # _sp_internal ramps from current value toward setpoint at ramp_rate,
        # used as the effective PID target. Lets Zone 1 smooth out operator
        # setpoint changes (no derivative kick on sudden +/-1°C changes).
        self._sp_internal: float = float(setpoint)
        # Error history for incremental PID math
        self._last_error: float = 0.0
        self._prev_error: float = 0.0
        # Last output — initial value None means "bootstrap on first call"
        self._current_output: Optional[float] = None
        # Last input temp — kept for diagnostics, not used in math
        self._last_temp: Optional[float] = None
        # 2026-09-30: tuning hash — set by Heater.compute_power_plus_time
        # after construction via _tuning_hash(dict). Used to detect tuning
        # weight changes (operator POSTs to /api/brooder/plus-time/tuning)
        # and trigger controller recreation on the next compute call.
        self._init_tuning_hash: str = ""

    def __call__(self, temp_c: float, dt: Optional[float] = None) -> float:
        """Compute next output power (0..max_output_pct) for current temp.

        Args:
            temp_c: Current zone-pool temperature reading (°C).
            dt: Wall-clock seconds since last call. If None, defaults to
                4.0s (current telemetry cadence pre-firmware-reflash).
                Clamped to [0.1, 30.0] for stability.

        Returns:
            Output power as float in [min_output_pct, max_output_pct].
        """
        if dt is None:
            dt = 4.0
        dt = max(0.1, min(dt, 30.0))

        # ── Zone 3: Over-temperature cutoff ──────────────────────────
        # T_cur >= T_sp + T_over → force output to floor, reset PID state.
        # Snap _sp_internal back to target so when temp drops below T_over
        # next tick, PID resumes from a clean slate (no stale error memory).
        if temp_c >= self.setpoint + self.t_over_c:
            self._current_output = self.min_output_pct
            self._sp_internal = self.setpoint
            self._reset_errors(temp_c)
            return self._current_output

        # ── Always ramp _sp_internal toward self.setpoint ────────────
        # This is the "setpoint smoother" — even when stable, we keep
        # pulling _sp_internal toward the operator's target. When the
        # operator changes setpoint, _sp_internal walks to the new value
        # at ramp_rate instead of jumping, so the PID math sees a smooth
        # target trajectory (no derivative kick).
        sp_err = self.setpoint - self._sp_internal
        ramp_step = self.ramp_rate_c_per_sec * dt
        if sp_err > 0:
            self._sp_internal = min(self.setpoint, self._sp_internal + ramp_step)
        elif sp_err < 0:
            self._sp_internal = max(self.setpoint, self._sp_internal - ramp_step)

        # ── Continuous rate law (2026-09-30) ─────────────────────────
        # Replaces the binary Zone 1 / Zone 2 split. Operator spec: stay
        # smooth and small within ±deadband_c of setpoint, commit hard
        # outside it, and never jerk at the boundary.
        #
        #   excess = max(0, |err| - deadband_c)      0 at the inner band
        #   scale  = min(1, excess / (t_band - deadband_c))
        #   rate   = max_delta_per_cycle * scale     0 -> full slew
        #
        # The old version jumped the full slew the instant |err| crossed
        # t_band and crawled at ~1%/tick below it (Zone 2's P-term is a
        # RATE term: with a slow plant the error barely changes per tick,
        # so Kp*Δe came out near 1%). Measured on zone 49, 199 of 226
        # upward moves were exactly +1%.
        err = self._sp_internal - temp_c
        abs_err = abs(err)

        span = max(self.t_band_c - self.deadband_c, 1e-6)
        excess = max(0.0, abs_err - self.deadband_c)
        rate = self.max_delta_per_cycle * min(1.0, excess / span)
        if err < 0:
            rate *= self.descent_scale

        # Gentle trim channel — always available, so a standing offset
        # inside the band is still driven out by the integral term
        # instead of freezing at whatever level we happened to be holding.
        delta_u = (
            self.Kp * (err - self._last_error)
            + self.Ki * err * dt
            + self.Kd * (err - 2 * self._last_error + self._prev_error) / dt
        )
        if delta_u > self.trim_rate_pct:
            delta_u = self.trim_rate_pct
        elif delta_u < -self.trim_rate_pct:
            delta_u = -self.trim_rate_pct

        # Fast drive channel — same direction as the error, scaled by how
        # far outside the band we are. Zero inside the band by construction.
        if rate > 0.0:
            delta_u += rate if err > 0 else -rate

        # Minimum meaningful step — applied BEFORE the slew cap (F2,
        # 2026-12-06). The controller has already decided to move
        # (delta_u != 0) — if the move is smaller than one element can act
        # on, make it a full step in the same direction instead of dribbling.
        # Without this, a slow plant produces a stream of +1%/tick moves:
        # real numbers, zero thermal effect, and the flock drifts cold while
        # the output "responds". A true zero (no error signal) still holds.
        #
        # The old order (cap first, floor second) let the promoted value
        # bypass the cap entirely: a 0.4% trim became 12% after the floor,
        # every tick, regardless of max_delta_per_cycle. With the floor
        # first, the slew cap below is the final authority — the floor is a
        # floor, the cap is a ceiling, and they can no longer fight.
        if 0.0 < delta_u < self.min_step_pct:
            delta_u = self.min_step_pct
        elif -self.min_step_pct < delta_u < 0.0:
            delta_u = -self.min_step_pct

        # Absolute slew cap — the trim + drive sum may exceed it, and a
        # floor-promoted delta must also respect it (F2 order fix).
        if delta_u > self.max_delta_per_cycle:
            delta_u = self.max_delta_per_cycle
        elif delta_u < -self.max_delta_per_cycle:
            delta_u = -self.max_delta_per_cycle

        # Apply delta to current output
        if self._current_output is None:
            # Bootstrap on first call: start at midpoint so we don't slam
            # to a limit based on one noisy sample.
            self._current_output = (self.min_output_pct + self.max_output_pct) / 2.0
        new_output = self._current_output + delta_u

        # Hard output limits (catch any path that exceeds bounds)
        if new_output > self.max_output_pct:
            new_output = self.max_output_pct
        elif new_output < self.min_output_pct:
            new_output = self.min_output_pct

        # Save state for next call
        self._prev_error = self._last_error
        self._last_error = err
        self._last_temp = temp_c
        self._current_output = new_output

        return new_output

    def sync_state_to_dispatched(self, dispatched_pct: float, current_temp: float) -> None:
        """Bumpless transfer: snap internal state to whatever output was just dispatched.

        Used by Boost + PLUS TIME coordination. When Boost overrides the dispatch
        (typically at 95-100% during cold-start), the PLUS TIME PID needs to know
        "the load is currently at X%" so when Boost ends, the PID continues
        smoothly from there instead of snapping from a stale _current_output.

        State semantics:
          - _current_output = dispatched_pct:    PID believes it just output this level
          - _sp_internal   = current_temp:        PID believes target == actual temp
            (error ~0, so next delta_u from I/D terms ~0; PID output will track
            _current_output until temp diverges from _sp_internal again)
        """
        self._current_output = float(dispatched_pct)
        self._sp_internal = float(current_temp)

    def _reset_errors(self, temp_c: float) -> None:
        """Zero out error history. Called on the Zone 3 over-temperature
        cutoff so the trim channel restarts from a clean slate rather than
        carrying a stale error spike out of the previous regime."""
        self._last_error = 0.0
        self._prev_error = 0.0
        self._last_temp = temp_c

    def set_setpoint(self, new_sp: float) -> None:
        """Update system setpoint. _sp_internal will ramp toward this value
        on subsequent __call__ invocations at ramp_rate. Error history is
        NOT reset (let the controller see the discontinuity)."""
        self.setpoint = float(new_sp)

    def reset(self) -> None:
        """Full reset — used when PLUS TIME is cancelled and re-activated
        later. Erases all state including _sp_internal and _current_output."""
        self._sp_internal = self.setpoint
        self._last_error = 0.0
        self._prev_error = 0.0
        self._current_output = None
        self._last_temp = None


# ════════════════════════════════════════════════════════════════════════════
#  MANIFEST Controller — hold power at a known balance point (2026-10-01)
# ════════════════════════════════════════════════════════════════════════════
#
# The problem it solves
# ---------------------
# A closed loop with a deadband does nothing when it is AT its setpoint. The
# output then sits wherever it happened to be, and over 10 days on zone 49
# that produced 43% of the time at 0%, 18% at 100%, and 41% of the night
# pinned to the rail. The loop had no idea what power holds the temperature.
#
# Manifest gives it that number. P* is the power at which dT/dt = 0 — the
# balanced operating point, measured online by
# src/iot/manifest_estimator.py. Hold power there and the zone stops hunting.
#
#   e      = setpoint - temp                  (positive = cold, old sign)
#   e_eff  = e - deadband_c * sign(e)         (deadband removed)
#   corr   = clamp(kp * e_eff, ±corr_band)
#   target = clamp(p_star + corr, min, max)
#   out    = target, slewed from the last output
#
# Why there is NO integral term
# -----------------------------
# The anchor IS the integrator, and it is a better one. An integral term
# accumulates error over time and converges to P* only after the loop has
# already spent minutes on the wrong side of setpoint — and it converges on
# an integral of a filtered, lagged error, not on the real P*. The anchor
# converges on the real P* directly, because it is measured rather than
# inferred. Adding an I term here would push in the same direction as the
# anchor while lagging it, so the two would fight and both would be wrong.
# That is the reason this class has a deadband and no memory: everything the
# loop needs to remember lives in one row in brooder_zone_anchor.
#
# What is deliberately preserved from the other controllers
# ---------------------------------------------------------
# The over-temperature cutoff is untouched: at setpoint + t_over_c the output
# drops straight to min_output_pct with no slew and no deadband. It is the
# server's only independent protection and it must not be negotiable.
# ────────────────────────────────────────────────────────────────────────────


class ManifestController:
    """Feedforward around the balanced-power anchor, plus proportional trim.

    NOT a drop-in replacement for InverterTempController or
    IncrementalInverterController — different semantics (feedforward vs
    feedback-only). Use only when the operator has enabled MANIFEST for the
    zone.

    The anchor is passed in per call rather than held, because it lives in
    the database and the operator can change it at any time. Holding a stale
    copy would silently keep the old power level running.

    At exact setpoint (e = 0) the correction is zero and the output stands at
    p_star. That is the entire point of the mode: instead of drifting toward
    0% because the error is zero, it settles at the power that actually
    holds the temperature.
    """

    def __init__(
        self,
        setpoint: float = 33.5,
        p_star_pct: float = 50.0,
        kp_manifest: float = 12.0,
        kp_far: float = 40.0,
        deadband_c: float = 0.15,
        corr_band_pct: float = 25.0,
        fast_err_c: float = 0.3,
        fast_step_pct: float = 20.0,
        slow_step_pct: float = 2.0,
        min_output_pct: float = 0.0,
        max_output_pct: float = 95.0,
        t_over_c: float = 0.5,
        t_over_release_c: float = 0.3,
    ):
        self.setpoint = float(setpoint)
        self.p_star_pct = float(p_star_pct)
        self.kp_manifest = float(kp_manifest)
        self.kp_far = float(kp_far)
        self.deadband_c = float(deadband_c)
        self.corr_band_pct = float(corr_band_pct)
        self.fast_err_c = float(fast_err_c)
        self.fast_step_pct = float(fast_step_pct)
        self.slow_step_pct = float(slow_step_pct)
        self.min_output_pct = float(min_output_pct)
        self.max_output_pct = float(max_output_pct)
        self.t_over_c = float(t_over_c)
        self.t_over_release_c = float(t_over_release_c)

        self._current_output: Optional[float] = None
        self._last_temp: Optional[float] = None
        self._last_corr: float = 0.0
        # Latched by the over-temperature cutoff. A zone that settles within
        # sensor noise of the threshold used to oscillate across it once per
        # reading — 89 crossings/hour on zone 49 at 0.07 °C of margin against
        # a p10/p90 of ±0.34 °C — slamming to min_output and back on every
        # tick. The latch holds until the temperature is decisively below.
        self._overheat_latched: bool = False
        # Set by Heater.compute_power_manifest after construction, mirroring
        # the plus-time pattern: a change in tuning weights or in the anchor
        # recreates the controller rather than mutating live state.
        self._init_tuning_hash: str = ""

    def __call__(self, temp_c: float, p_star_pct: Optional[float] = None) -> float:
        """Compute the output power for a temperature and an anchor.

        Args:
            temp_c: Current zone-pool temperature (°C).
            p_star_pct: Balanced-power anchor. Falls back to the value given
                at construction time.
        """
        if p_star_pct is not None:
            self.p_star_pct = float(p_star_pct)

        # ── Over-temperature cutoff — no slew, no deadband ────────────
        # Deliberately first and deliberately unconditional. Cutting power
        # is always the safe direction, and this is the one protection that
        # does not depend on the anchor being right.
        #
        # Latching is what makes a bare threshold safe to sit next to. The
        # gap between arm and release is wider than the sensor's own noise
        # band, so a zone parked a few hundredths of a degree below the
        # threshold cannot chatter. Cutting early and releasing late is the
        # correct asymmetry: both ends of the latch move the zone further
        # from overheat.
        trigger_c = self.setpoint + self.t_over_c
        if temp_c >= trigger_c:
            self._overheat_latched = True
        elif temp_c < trigger_c - self.t_over_release_c:
            self._overheat_latched = False

        if self._overheat_latched:
            # Still assign: `_current_output` is the reference the slew block
            # measures from on the first released tick. Leaving it stale at
            # its pre-cutoff value would make that tick step from a power
            # the heater is not actually running.
            self._current_output = self.min_output_pct
            self._last_temp = temp_c
            self._last_corr = -self.corr_band_pct
            return self._current_output

        # ── Proportional trim around the anchor ───────────────────────
        # The deadband shrinks |e| toward zero but never flips its sign.
        # Writing this as `e - deadband*sign(e)` and taking that literally is
        # a sign error waiting to happen: at e = +0.1 °C (cold, inside a
        # 0.15 °C band) it yields -0.05, i.e. a command to cut power while
        # the zone is still too cold. Clamping at zero first is what makes
        # "inside the band" mean "hold P*", which is the entire behaviour
        # the mode exists for.
        err = self.setpoint - temp_c           # positive = cold
        if err > 0:
            e_eff = max(0.0, err - self.deadband_c)
        elif err < 0:
            e_eff = -max(0.0, -err - self.deadband_c)
        else:
            e_eff = 0.0

        # Two gains, split at the same threshold the slew uses.
        #
        # One gain cannot serve both halves of the job. At kp=12 a 0.5 °C
        # error produced +4.3%, so a zone sitting half a degree cold
        # dispatched 60% against a 56% anchor and looked, to the operator,
        # "stuck to the manifest" — it was, and it should not have been.
        # The real problem was the gain, not the slew: the output was 0.3%
        # from its target, so no slew cap was ever binding. Raising the cap
        # would have changed nothing.
        #
        # The near gain stays low so the zone settles onto the anchor. The
        # far gain is high so that once it is genuinely away from target it
        # gets enough power to come back in reasonable time.
        # One tier decision, used by both the gain and the slew below. They
        # have to agree: a zone that gets the far gain but the slow slew
        # would be the worst of both, and the mismatch would be invisible
        # in the power trace because the slew would hide it.
        far = abs(err) >= self.fast_err_c
        kp = self.kp_far if far else self.kp_manifest
        corr = kp * e_eff
        if corr > self.corr_band_pct:
            corr = self.corr_band_pct
        elif corr < -self.corr_band_pct:
            corr = -self.corr_band_pct
        self._last_corr = corr

        target = self.p_star_pct + corr
        if target > self.max_output_pct:
            target = self.max_output_pct
        elif target < self.min_output_pct:
            target = self.min_output_pct

        # ── Slew from the last output ─────────────────────────────────
        # Two tiers, because one cap cannot do both jobs.
        #
        # A flat 5%/tick cap meant climbing from 0% to a 60% anchor took
        # twelve ticks, and every one of those ticks was a tick the zone
        # spent still cold. The cap was not a safety rail, it was the
        # delay the mode was supposed to remove. But the fix is not "raise
        # the cap" — a 20% step taken at 0.2 °C overshoots and starts the
        # next swing. So the cap follows the error: step hard while the
        # zone is off target, feather once it is close.
        #
        # A per-tick cap, not a per-second rate: the tick cadence is the
        # unit the operator tunes in, and the drive does not care whether
        # two seconds or four passed between calls.
        if self._current_output is not None:
            cap = self.fast_step_pct if far else self.slow_step_pct
            delta = target - self._current_output
            if delta > cap:
                target = self._current_output + cap
            elif delta < -cap:
                target = self._current_output - cap
            if target > self.max_output_pct:
                target = self.max_output_pct
            elif target < self.min_output_pct:
                target = self.min_output_pct

        self._current_output = target
        self._last_temp = temp_c
        return target

    def sync_state_to_dispatched(self, dispatched_pct: float,
                                 current_temp: float) -> None:
        """Bumpless transfer from an override (boost / standby).

        When an override owns the output, the anchor's controller still needs
        to know the load is currently at X%, or the first tick after the
        override releases would slew from a stale value and visibly jerk.
        """
        self._current_output = float(dispatched_pct)
        self._last_temp = float(current_temp)

    def set_setpoint(self, new_sp: float) -> None:
        self.setpoint = float(new_sp)

    def reset(self) -> None:
        self._current_output = None
        self._last_temp = None
        self._last_corr = 0.0

    @property
    def last_corr_pct(self) -> float:
        """The last proportional correction, for diagnostics in the UI."""
        return self._last_corr
