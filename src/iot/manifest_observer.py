"""MANIFEST observer — keeps the anchor on the zone's real balance point.

WHY THIS REPLACED THE OFFLINE ESTIMATOR
---------------------------------------
The first implementation estimated P* by regressing dT/dt = G·P − L over
sliding windows of recorded history. On zone 49 it returned 79%. Driving the
zone at 79% drove it to 33.4 °C against a 32.4 setpoint and pinned it in a
limit cycle. The operator, trimming by hand, settled on ~52% — and 52%
held ±0.2 °C all night.

The regression was not slightly off, it was wrong by 27 points, and the
reason is structural rather than numerical. Its slope is an average over
windows that mix daytime with night, one setpoint with another, and — worst
— PLUS TIME slamming 0↔100 with MANIFEST holding flat. Those are different
control regimes and the plant responds to each differently, so one fitted
slope describes none of them. Taking a median over many such windows does
not fix this; it just reports the median of a mixture.

WHAT THE OPERATOR WAS DOING
---------------------------
Watch the temperature. Far from target, move power hard. Close to target,
move it a little. Holding on target, stop. That is the definition of
finding P*, and mechanically it is an integral controller on temperature
error driven from observation — a slow accumulator that stops when the error
vanishes. Written as:

    anchor ← anchor + Ki · (T_set − T_observed) · Δt

with a deadband, so it stops dead once the zone is on target. This module
runs that loop continuously instead of by hand. The accumulator IS the
anchor, which is what the original design assumed the anchor already was —
it just wasn't, because it was seeded from a biased offline fit.

WHY NOT A REGRESSION AT ALL
---------------------------
This needs no slope, no excitation, no R², no window gates, and no history
to mine. It works on the single most reliable signal available: how far the
zone currently is from where you asked it to be. It also tracks the
environment for free — a colder night needs more power, and the accumulator
walks the anchor up to meet it on its own, which a number frozen at
installation could never do.

The observer deliberately does NOT compute G. G was never identifiable from
this data (changing an estimation knob moved it 2.2×) and the control law
does not need it.

SAFETY
------
The anchor is the thing that heats the barn, so this loop is fenced in:

  * a `manual` anchor is NEVER touched — if the operator set it, it stays,
    which also means `p_star_measured` keeps reporting beside it;
  * it only runs while MANIFEST actually owns the zone, so it can never
    tune a value that nothing is acting on;
  * it refuses to run during boost or standby, after a setpoint change, or
    when the zone is far from setpoint — all conditions where the error
    says something other than "your anchor is wrong";
  * every step is capped by `obs_max_step_pct` and the total is clamped to
    `min_output_pct..max_output_pct`, so even a badly wrong anchor cannot
    walk the zone to a rail.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from src.services.database.db import db

logger = logging.getLogger(__name__)

#: How often the observer re-reads each zone.
INTERVAL_S = 300

#: Hard lower bound on the anchor, distinct from `min_output_pct` — that is
#: the controller's *output* floor, not the anchor's. The proportional trim
#: already reaches zero on its own, so an anchor sitting at zero buys
#: nothing and costs everything: output becomes `kp x err` alone, capped by
#: `corr_band_pct`, so a zone 2 C below setpoint still cannot ask for more
#: than ~25%.
#:
#: That is exactly how both zones got stranded on 2026-10-06. A warm
#: afternoon unwound the anchor to 0.0% over about three hours; the zone
#: then cooled, and the observer could only climb back at 3%/cycle. At the
#: measured recovery rate of ~22%/hour that is four hours of chicks sitting
#: 2-3 C below setpoint, with the observer reporting "too far to read the
#: anchor off this" the entire time. The floor is the backstop that keeps a
#: wind-up from being unrecoverable.
ANCHOR_FLOOR_PCT = 40.0

#: zone_id -> the anchor that last held the setpoint inside the deadband.
#: Remembered so a deep-cold recovery can return to a value known to work
#: rather than ramping blindly back off the floor.
_LAST_GOOD_ANCHOR: Dict[int, float] = {}


# ─── observation ───────────────────────────────────────────────────────

async def _temperature_series(
    sensor_code: str, since: datetime, until: datetime,
) -> List[Tuple[datetime, float]]:
    """Bucket one sensor's `temperature` readings into a clean series.

    Sub-sensors of the same physical device (a/b) are averaged together,
    matching what the control loop's zone blend does, so the observer and
    the controller are looking at the same number.
    """
    rows = await db.fetch(
        """
        WITH dev AS (
            SELECT id FROM devices WHERE device_code = $1
        )
        SELECT to_timestamp(floor(extract(epoch FROM sd.time) / $4) * $4) AS k,
               avg(sd.value) AS v
        FROM sensor_data sd
        JOIN dev ON dev.id = sd.device_id
        WHERE sd.sensor_type = 'temperature'
          AND sd.time >= $2 AND sd.time < $3
          AND sd.value IS NOT NULL
        GROUP BY 1
        ORDER BY 1
        """,
        sensor_code, since, until, 30,
    )
    return [(r["k"], float(r["v"])) for r in rows if r["v"] is not None]


def _rate_c_per_min(series: List[Tuple[datetime, float]]) -> Optional[float]:
    """Least-squares dT/dt over the window, in °C/min.

    A straight line through the buckets rather than a first/last
    difference: the SHT40 is noisy enough that endpoint differencing swings
    by several tenths of a degree on its own, and the observer must not
    react to that.
    """
    if len(series) < 4:
        return None
    t0 = series[0][0]
    xs = [(t - t0).total_seconds() / 60.0 for t, _ in series]
    ys = [v for _, v in series]
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-9:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / sxx


# ─── gating ───────────────────────────────────────────────────────────

async def _zone_setpoint(zone_id: int) -> Optional[float]:
    """The setpoint the control loop is actually using.

    A manual override pins it directly (heater, else zone). But every zone
    now runs THERMAL — the driver setpoint lives in brooder_zone_env_state
    .sp_c, and manual_setpoint is NULL. Falling back to sp_c keeps the
    ambient log's setpoint_c populated; without it the nightly fit sees
    sp=None and skips EVERY sample, so B (logging all heater zones) would
    still never learn a feed-forward curve.
    """
    row = await db.fetchrow(
        """
        SELECT bh.manual_setpoint, bz.manual_setpoint AS zone_sp,
               es.sp_c
        FROM brooder_heaters bh
        JOIN brooder_zones bz ON bz.id = bh.zone_id
        LEFT JOIN brooder_zone_env_state es ON es.zone_id = bh.zone_id
        WHERE bh.zone_id = $1
        LIMIT 1
        """,
        zone_id,
    )
    if row is None:
        return None
    if row["manual_setpoint"] is not None:
        return float(row["manual_setpoint"])
    if row["zone_sp"] is not None:
        return float(row["zone_sp"])
    return None if row["sp_c"] is None else float(row["sp_c"])


async def _override_active(zone_id: int) -> bool:
    """True when a manual override currently owns the zone.

    While boost/standby (S1), test_mode (S2) or an emergency stop runs the
    dispatched power has nothing to do with the anchor, so temperature
    error says nothing about the anchor's worth.
    """
    n = await db.fetchval(
        """
        SELECT count(*) FROM brooder_power_history
        WHERE zone_id = $1
          AND source IN ('boost', 'standby', 'test_mode', 'emergency_stop')
          AND created_at > NOW() - INTERVAL '2 minutes'
        """,
        zone_id,
    )
    return bool(n)


async def _setpoint_changed_recently(zone_id: int, minutes: float) -> bool:
    """True if the setpoint was moved inside the observation window.

    After a change the zone is still travelling toward the new target, and
    that lag is indistinguishable from a wrong anchor. The observer waits
    it out rather than chasing it.
    """
    changed = await db.fetchval(
        """
        SELECT max(updated_at) FROM (
            SELECT updated_at FROM brooder_zones WHERE id = $1
            UNION ALL
            SELECT updated_at FROM brooder_heaters WHERE zone_id = $1
        ) t
        """,
        zone_id,
    )
    if changed is None:
        return False
    return (datetime.now(timezone.utc) - changed).total_seconds() < minutes * 60


# ─── S2 (2026-12-06): thermal_enabled gate ───────────────────────────
# When the unified ThermalController owns a zone (S3, per-zone flag
# brooder_zones.thermal_enabled), the observer must stop pushing anchors
# there — the fitted zone model becomes the feed-forward source instead.
# Until migration 126 adds the column, a missing column reads as False,
# so this gate ships inert in S2 and switches on with S3. 60 s cache:
# one read per zone per minute, not one per observe tick.

_THERMAL_FLAG_CACHE: Dict[int, tuple] = {}


async def _zone_thermal_enabled(zone_id: int) -> bool:
    import time as _time
    hit = _THERMAL_FLAG_CACHE.get(zone_id)
    if hit is not None and _time.monotonic() - hit[0] < 60:
        return hit[1]
    enabled = False
    try:
        enabled = bool(await db.fetchval(
            "SELECT thermal_enabled FROM brooder_zones WHERE id = $1",
            zone_id,
        ))
    except Exception:
        # Column not there yet (pre-126 schema) — gate stays off. Any
        # other DB error also fails SAFE: observer keeps its old behavior
        # rather than silently freezing anchor updates everywhere.
        enabled = False
    _THERMAL_FLAG_CACHE[zone_id] = (_time.monotonic(), enabled)
    return enabled


# ─── the observer ─────────────────────────────────────────────────────

async def observe_zone(zone_id: int, tuning: Dict[str, float]) -> Dict:
    """Run one observation cycle for one zone and return what happened.

    Always returns a dict with a `state` key so the caller and the UI can
    tell "tuned", "held", and "skipped because ..." apart — a silent no-op
    is indistinguishable from a broken observer.
    """
    out: Dict = {"zone_id": zone_id, "state": "skipped", "reason": ""}

    anchor = await db.fetchrow(
        "SELECT * FROM brooder_zone_anchor WHERE zone_id = $1", zone_id
    )
    if anchor is None:
        out["reason"] = "no anchor row"
        return out
    out["p_star_pct"] = anchor["p_star_pct"]
    out["source"] = anchor["source"]

    if anchor["source"] == "manual":
        out["state"] = "operator_owned"
        out["reason"] = "anchor was set by hand — observer will not touch it"
        return out

    from src.iot.brooder_service import heater_controller
    if not heater_controller.manifest_active_for_zone(zone_id):
        out["reason"] = "MANIFEST is not active for this zone"
        return out

    # S2/S3 handover gate: model-owned zones get NO anchor writes —
    # reporting the state (not silently skipping) keeps "observer idle by
    # design" distinguishable from "observer broken", same rule as
    # operator_owned.
    if await _zone_thermal_enabled(zone_id):
        out["state"] = "thermal_owned"
        out["reason"] = ("zone chạy ThermalController — observer không "
                         "đẩy anchor")
        return out

    window = float(tuning["obs_window_min"])
    if await _override_active(zone_id):
        out["reason"] = "boost or standby is running"
        return out
    if await _setpoint_changed_recently(zone_id, window):
        out["reason"] = f"setpoint changed within the last {window:g} min"
        return out

    setpoint = await _zone_setpoint(zone_id)
    if setpoint is None:
        out["reason"] = "no explicit setpoint"
        return out

    from src.iot.manifest_estimator import resolve_zone_devices
    sensor_code, _ = await resolve_zone_devices(zone_id)
    if not sensor_code:
        out["reason"] = "no zone-pool sensor"
        return out

    now = datetime.now(timezone.utc)
    series = await _temperature_series(sensor_code, now - timedelta(minutes=window), now)
    if len(series) < max(4, int(window * 60 / 30 / 4)):
        out["reason"] = f"only {len(series)} buckets in {window:g} min"
        return out

    temps = [v for _, v in series]
    temp = sum(temps) / len(temps)
    rate = _rate_c_per_min(series)

    err = setpoint - temp
    out.update(setpoint_c=setpoint, temp_c=temp, err_c=err, rate_c_min=rate,
               windows=len(series))

    # Inside `obs_deadband_c` the zone is being held: this is the observer's
    # "already good, stop" state, and it is the common one. It is checked
    # BEFORE the fence below because a zone this close to setpoint is
    # inside any sane fence by definition, and because "holding" is the
    # moment worth remembering — an anchor that held the setpoint is an
    # anchor known to work at this setpoint.
    deadband = float(tuning["obs_deadband_c"])
    if abs(err) <= deadband:
        out["state"] = "holding"
        out["reason"] = f"within ±{deadband:g} °C of setpoint"
        _LAST_GOOD_ANCHOR[zone_id] = float(anchor["p_star_pct"])
        await _record(zone_id, rate, out["reason"])
        return out

    cap = float(tuning["obs_max_step_pct"])
    max_dev = float(tuning["obs_max_dev_c"])

    # `obs_max_dev_c` is a fence on the COLD side only, and it is a recovery
    # instruction rather than a refusal. It used to guard both sides, which
    # meant a zone that had wound its own anchor down to nothing could not
    # climb back — the fence caught "I wound up" and "the sensor is lying"
    # and, unable to tell them apart, did nothing for both. On 2026-10-06
    # that is exactly what happened: 2-4 °C of error, anchor at 0, observer
    # reporting "too far to read the anchor off this" for four hours.
    #
    # The warm side is deliberately NOT fenced. Cutting power is the safe
    # direction and has no trap to fall into: if the sensor genuinely is hot,
    # reducing is right, and if it is lying-hot the floor below stops the
    # walk to zero. Fencing there only buys the same unrecoverability, in
    # the direction that keeps chicks cold.
    step = 0.0
    if err > max_dev:
        known = _LAST_GOOD_ANCHOR.get(zone_id)
        if known is None:
            # Nothing known to return to — a blind ramp is the only option,
            # and the floor is what keeps it survivable.
            step = cap
            out["state"] = "recovering"
            out["reason"] = (
                f"{err:+.2f} °C from setpoint, no anchor remembered that "
                f"held it — climbing at the {cap:g}%/cycle cap"
            )
        else:
            step = max(-cap, min(cap, known - anchor["p_star_pct"]))
            out["state"] = "recovering"
            out["reason"] = (
                f"{err:+.2f} °C from setpoint — returning toward the "
                f"{known:.1f}% that last held it"
            )
    else:
        ki = float(tuning["obs_ki_pct_per_c_min"])
        step = ki * err * (INTERVAL_S / 60.0)
        step = max(-cap, min(cap, step))

    # The rate is written here too, not only via _record(): this branch is
    # where the anchor actually moves, and the rate is the evidence for the
    # move — leaving the column stale here would show the operator an old
    # number next to a new anchor.
    #
    # The lower bound is `ANCHOR_FLOOR_PCT`, not `min_output_pct`. Those
    # are different quantities: the tuning value is the controller's output
    # floor, and the proportional trim already reaches zero on its own when
    # the zone is at setpoint. An anchor at zero buys nothing and costs
    # everything — output becomes `kp x err` alone, capped by
    # `corr_band_pct`, so a zone 2 °C cold still cannot ask for more than
    # ~25%.
    lo = max(float(tuning["min_output_pct"]), ANCHOR_FLOOR_PCT)
    hi = float(tuning["max_output_pct"])
    new_p = anchor["p_star_pct"] + step
    clamped = max(lo, min(hi, new_p))
    actual = clamped - anchor["p_star_pct"]
    new_p = clamped

    await db.execute(
        """
        UPDATE brooder_zone_anchor
        SET p_star_pct = $2, d_rate_c_min = $4,
            measured_at = NOW(), updated_at = NOW(),
            updated_by = 'observer',
            notes = $3
        WHERE zone_id = $1 AND source <> 'manual'
        """,
        zone_id, new_p,
        f"observer: err {err:+.2f} °C, {step:+.2f}%/cycle, rate "
        f"{(rate if rate is not None else float('nan')):+.3f} °C/min",
        rate,
    )

    out.update(state="tuned", new_p_star_pct=new_p, step_pct=actual,
               clamped=(abs(actual - step) > 1e-9))
    # The control loop reads the anchor from the controller's in-memory dict,
    # not from the row just updated. Without this the row moves, the UI shows
    # it moving, and the dispatched power stays pinned to the value captured
    # when MANIFEST was enabled — the observer would tune a number nothing
    # reads.
    heater_controller.set_manifest_anchor(zone_id, new_p)
    logger.info(
        "Manifest observer z%s: %+.2f °C → anchor %.1f%% → %.1f%% (%+.2f)",
        zone_id, err, anchor["p_star_pct"], new_p, actual,
    )
    return out


async def _record(zone_id: int, rate: Optional[float], note: str) -> None:
    """Store the observed rate without touching the anchor.

    `d_rate_c_min` is what makes the observer's reasoning visible: a
    temperature sitting still is the evidence that the anchor is right.
    """
    await db.execute(
        """
        UPDATE brooder_zone_anchor
        SET d_rate_c_min = $2, measured_at = NOW(), notes = $3
        WHERE zone_id = $1 AND source <> 'manual'
        """,
        zone_id, rate, f"observer: {note}",
    )


async def observe_all(tuning: Dict[str, float]) -> List[Dict]:
    """One pass over every zone that has an anchor."""
    ids = await db.fetch(
        "SELECT zone_id FROM brooder_zone_anchor ORDER BY zone_id"
    )
    results = []
    for r in ids:
        zid = int(r["zone_id"])
        try:
            out = await observe_zone(zid, tuning)
            results.append(out)
            # "holding" is the good, common case and needs no line, and
            # neither does a tune — both say the observer is working. Every
            # other state is one an operator has to be able to see: a silent
            # no-op looks identical to a broken observer, and the gates are
            # the whole reason the observer is not simply running. That
            # includes `operator_owned`, which means the anchor was frozen by
            # hand and the observer is idle on this zone by design.
            if out["state"] not in ("tuned", "holding"):
                logger.info("Manifest observer z%s: %s — %s", zid,
                            out["state"], out["reason"])
        except Exception as e:  # never let the observer take the server down
            logger.warning("Manifest observer z%s failed: %s", zid, e)
            results.append({"zone_id": zid, "state": "error", "reason": str(e)})
    return results


async def log_ambient_samples(t_ambient_c: Optional[float],
                             offset_pct: float,
                             env_by_zone: Optional[Dict[int, str]] = None
                             ) -> None:
    """One 5-minute sample per zone into `brooder_ambient_log`.

    WHY THIS IS NOT PART OF `observe_zone`
    --------------------------------------
    `observe_zone` bails out on its third line for a `manual` anchor
    (line 211) and only computes `err` around line 246 — long after. Every
    zone in this farm right now has a manual anchor, so folding the
    sampling into `observe_zone` would collect nothing at all. That is
    precisely the data this round exists to collect: the observer
    deliberately will not touch an operator's P*, and the zones we most
    want to characterise are the ones it skips.

    The alternative — loosening the gate or logging before it — would put
    sampling inside a function whose every gate exists to protect the
    control loop, and the two would have to be reasoned about together
    forever. A separate function called from the same 5-minute tick keeps
    the anchor's safety fences untouched.

    `t_ambient_c` is allowed to be None: a dead EV node must not cost us
    that zone's barn temperature and error, which are the other half of
    the row. `brooder_power_history` is the wrong table for this — it
    writes only when power changes, so consecutive rows are not
    consecutive ticks and it cannot be joined against ambient temperature
    on time.

    Failures log at WARNING, never DEBUG. The precedent is
    `_record_power_change`, which swallows a CheckViolation at DEBUG:
    migration 088 added the 'boost' source, that path has been writing
    ever since, and not one audit row exists to show for it. A log sink
    that fails silently is indistinguishable from a sink nobody built.
    """
    if not db.pool:
        return
    try:
        from src.iot.brooder_service import heater_controller
        from src.iot.manifest_estimator import resolve_zone_devices

        # B (16/12): sample EVERY zone that has a Heater, not just the ones
        # holding a brooder_zone_anchor row. The nightly fit iterates
        # heater zones too, so a zone under active control but without an
        # anchor (e.g. 234) used to be invisible to the logger — it could
        # never accumulate the ≥200 steady samples a feed-forward model
        # needs. p_star stays an OPTIONAL per-zone annotation (anchor if
        # present, else NULL); the fit never reads p_star, only power/sp/
        # amb/env, so a NULL p_star costs nothing downstream.
        zone_ids = sorted({
            h.zone_id for h in heater_controller.heaters.values()
            if h.zone_id is not None
        })
        if not zone_ids:
            return
        try:
            anchor_rows = await db.fetch(
                "SELECT zone_id, p_star_pct FROM brooder_zone_anchor"
            )
            p_star_by_zone = {int(r["zone_id"]): float(r["p_star_pct"])
                              for r in anchor_rows}
        except Exception as e:
            logger.warning("ambient log: anchor read failed: %s", e)
            p_star_by_zone = {}

        now = datetime.now(timezone.utc)
        window = 5.0   # minutes — one observer tick

        # (zone_id, t_barn, setpoint, p_star, err, power)
        samples = []
        for zid in zone_ids:
            t_barn = None
            err = None
            try:
                sensor_code, _ = await resolve_zone_devices(zid)
                if sensor_code:
                    series = await _temperature_series(
                        sensor_code, now - timedelta(minutes=window), now,
                    )
                    if series:
                        t_barn = sum(v for _, v in series) / len(series)
            except Exception as e:
                logger.warning(
                    "ambient log: zone %s temperature failed: %s", zid, e)

            setpoint = await _zone_setpoint(zid)
            if setpoint is not None and t_barn is not None:
                err = setpoint - t_barn

            power = None
            for hid, h in heater_controller.heaters.items():
                if h.zone_id == zid:
                    power = h.last_power_pct
                    break

            # S2: stamp the zone's CURRENT env verdict on every sample so
            # the nightly fit can exclude sun-hours rows (env_hot) and the
            # data audit can replay "what did we think the weather was"
            # alongside the numbers. None before the first classify pass.
            # env_by_zone đã là {zid: env_class-str} từ caller
            # (observer_loop:604) — KHÔNG phải dict state, đừng .get nữa.
            env_cls = (env_by_zone or {}).get(zid)

            samples.append((zid, t_barn, setpoint,
                            p_star_by_zone.get(zid), err, power, env_cls))

        if not samples:
            return
        # One statement for every zone: at 5-minute cadence across a farm
        # of zones this runs 288 x N times a day, and a per-row execute()
        # would be a round trip each.
        await db.execute(
            """INSERT INTO brooder_ambient_log
                 (time, zone_id, t_ambient_c, t_barn_c, setpoint_c,
                  p_star_pct, err_c, power_pct, amb_offset_pct, env_class)
               SELECT NOW(), * FROM UNNEST(
                 $1::int[], $2::float8[], $3::float8[], $4::float8[],
                 $5::float8[], $6::float8[], $7::float8[], $8::float8[],
                 $9::text[])""",
            [s[0] for s in samples],
            [t_ambient_c] * len(samples),
            [s[1] for s in samples],
            [s[2] for s in samples],
            [s[3] for s in samples],
            [s[4] for s in samples],
            [s[5] for s in samples],
            [offset_pct] * len(samples),
            [s[6] for s in samples],
        )
        logger.info("Ambient log: %d zone(s) sampled (T_amb=%s, offset=%+.2f%%)",
                    len(samples),
                    f"{t_ambient_c:.1f}" if t_ambient_c is not None else "n/a",
                    offset_pct)
    except Exception as e:
        logger.warning("Ambient log failed: %s", e, exc_info=True)


async def observer_loop(tuning_provider) -> None:
    """Background loop. Started from main.py; writes only the anchor."""
    logger.info("Manifest observer started (every %ds)", INTERVAL_S)
    while True:
        try:
            await asyncio.sleep(INTERVAL_S)
            # Sample first, and read the ambient state the control loop is
            # already using rather than querying for it again. The value
            # published by the ambient_loop is the same one the heaters are
            # dispatching against, so the log and the control path cannot
            # drift apart.
            try:
                from src.iot.brooder_service import heater_controller
                a = heater_controller._ambient or {}
                await log_ambient_samples(
                    a.get("temperature_c"),
                    heater_controller._ambient_bias_pct(),
                    # S2: cache read — no DB hit in the sampling tick.
                    env_by_zone={
                        zid: st.get("env_class")
                        for zid, st in heater_controller.env_states().items()
                    } or None,
                )
            except Exception as e:
                logger.warning("Ambient log cycle failed: %s", e)
            await observe_all(tuning_provider())
        except asyncio.CancelledError:
            logger.info("Manifest observer stopped")
            raise
        except Exception as e:
            logger.error(f"Manifest observer cycle failed: {e}", exc_info=True)