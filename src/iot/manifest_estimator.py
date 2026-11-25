"""MANIFEST mode — online balanced-power (P*) estimator.

WHAT THIS SOLVES
----------------
With PLUS TIME the loop is closed but does nothing at setpoint: inside the
deadband the correction channel is bounded and the output parks wherever it
was. Over 10 days on zone 49 that produced 43% of the time at 0%, 18% at
100%, and 41% of the night pinned to the rail. The controller never knew
*what power holds the temperature* — there was no fixed point to return to.

MANIFEST supplies that fixed point. P* is the power at which dT/dt = 0. Hold
power there and the zone stops hunting; correct proportionally around it and
the residual error is driven out without the bang-bang.

HOW P* IS MEASURED
------------------
Plant model over a short window:  dT/dt = G·P − L, where L is the local heat
loss. Two unknowns, one slope, and P* = L/G falls straight out of the fit.

The loss is NOT a global constant — day and night differ by roughly 5×, and
a single global line returns R² ≈ 0.18. So G and L are re-estimated on a
sliding local window (default 60 min) where the loss barely moves, and P* =
p̄ + d̄/G is read off the local intercept. P* is what the offline study
(documents/plus-time-discussion-log.md §18–§19) showed to be stable at
82–88.5% at night across all 10 estimation settings, while G itself was not
identifiable (flipping a knob moved it 2.2×). That stability under
re-parameterisation is the real proof the measurement is sound, and it is
the acceptance test for any change to the window parameters here.

Excitation is free: at night the existing loop moves power in 424–1006 steps
of ≥6% per hour. Daytime has no excitation at all, so windows whose mean
power is below `min_mean_power_pct` are rejected outright rather than fitted.

DATA PAIRING (this is easy to get wrong)
----------------------------------------
`temperature` is a real SHT40 measurement. `brooder_temp` is the server
echoing back its own PID input — it is not a measurement and must never be
used here. `brooder_power` is the command the node actually reported, which
is the right thing to regress against.

No numpy: the project does not depend on it, and the online loop only ever
fits one window (360 points) per zone per cycle, so plain Python is ample.
"""

import asyncio
import logging
import statistics
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from src.services.database.db import db

logger = logging.getLogger(__name__)


# ── configuration ───────────────────────────────────────────────────────

#: 10 s buckets. Matches the telemetry cadence closely enough that a
#: 2-minute central difference sees ~12 samples per side.
BUCKET_S = 10.0

#: Half-width of the central difference used for dT/dt. 2 minutes: wider
#: smooths SHT40 noise, narrower tracks the step response. Offline sweep on
#: 2026-09-30 showed the estimate insensitive across this whole range.
DERIV_HALFWIN_MIN = 2.0

#: Setpoint drift that invalidates a measured P*. P* depends on temperature
#: (§16.5), so an anchor established at 32.4 °C is not evidence about 28 °C.
STALE_SETPOINT_C = 0.5

#: How often the background loop re-measures each zone.
INTERVAL_S = 300

#: Lookback the background loop fits over, in hours.
#:
#: NOT one window, despite `measure_zone`'s own 1.0 h default. A single
#: window is only usable while the zone is actually being driven, and the
#: gates demand real excitation: during the day power sits at 0 %, so
#: span(P) = 0 and the window is rejected. A loop that fits "the last hour"
#: therefore measures nothing for roughly half of every day and — because the
#: rejection is only worth a DEBUG line — looks exactly like a loop that is
#: working. That was the original behaviour, and it meant no anchor was ever
#: created, so `activate_manifest` refused every zone forever with no clue why.
#:
#: Ten days is used because it always spans several nights. The median over
#: all windows is the returned value, so a long lookback costs query time but
#: does not bias the result; it only makes the estimate more robust, which is
#: the whole point of taking a median.
LOOKBACK_H = 240.0

#: Minimum samples a window needs to produce a fit. One third of the bucket
#: count tolerates telemetry gaps without producing a garbage slope.
MIN_SAMPLE_FRACTION = 0.33


def _effective_setpoint(rows: Sequence) -> Optional[float]:
    """Zone effective setpoint for the stale check.

    Prefers an explicit heater override, then a zone-level override. When
    neither is set the setpoint comes from the age profile, which this
    module deliberately does not reimplement — callers that have the live
    controller should pass `current_setpoint` in instead. Returns None when
    undetermined, and callers treat None as "do not flag as stale" because
    an absent setpoint is not evidence of drift.
    """
    for r in rows:
        if r["manual_setpoint"] is not None:
            return float(r["manual_setpoint"])
    return None


# ── the fit ─────────────────────────────────────────────────────────────


def fit_window(
    power_pct: Sequence[float],
    temp_c: Sequence[float],
    *,
    deriv_halfwin_min: float = DERIV_HALFWIN_MIN,
    min_span_pct: float = 40.0,
    min_mean_power_pct: float = 20.0,
    min_r2: float = 0.30,
    min_sample_fraction: float = MIN_SAMPLE_FRACTION,
) -> Optional[Tuple[float, float, float]]:
    """Fit dT/dt = G·P − L over one window and return (G, P*, R²).

    `power_pct` and `temp_c` are regular-grid series of equal length in
    chronological order, as produced by :func:`_load_series`. Entries may be
    None where telemetry was missing; those are dropped together so the two
    series stay aligned.

    Returns None — meaning "this window carries no usable information" — when
    any of the gating conditions fails:

    - too few aligned samples,
    - power barely moves (`span < min_span_pct`): no excitation, no slope,
    - mean power below `min_mean_power_pct`: daytime, where P sits still and
      any fit is an artefact of noise correlating with itself,
    - G ≤ 0: physically impossible, more power cannot cool the zone, so a
      negative slope means the window is noise,
    - R² below `min_r2`: the power explains almost none of the temperature
      motion.
    """
    n = min(len(power_pct), len(temp_c))
    if n == 0:
        return None

    # dT/dt by central difference over ±deriv_halfwin. A sample whose
    # neighbour is missing cannot contribute a difference, so it drops out.
    half = max(1, int(round(deriv_halfwin_min * 60.0 / BUCKET_S)))
    dt_min = 2.0 * half * BUCKET_S / 60.0

    d_power: List[float] = []
    d_dt: List[float] = []
    for i in range(half, n - half):
        p, p0, p1 = power_pct[i], power_pct[i - half], power_pct[i + half]
        t, t0, t1 = temp_c[i], temp_c[i - half], temp_c[i + half]
        if p is None or p0 is None or p1 is None:
            continue
        if t is None or t0 is None or t1 is None:
            continue
        d_power.append(p)
        d_dt.append((t1 - t0) / dt_min)

    if len(d_power) < max(3, int(n * min_sample_fraction)):
        return None

    p_bar = statistics.fmean(d_power)
    d_bar = statistics.fmean(d_dt)

    p_span = max(d_power) - min(d_power)
    if p_span < min_span_pct:
        return None
    if p_bar < min_mean_power_pct:
        return None

    sxx = sum((p - p_bar) ** 2 for p in d_power)
    if sxx <= 0.0:
        return None
    sxy = sum((p - p_bar) * (d - d_bar) for p, d in zip(d_power, d_dt))
    g = sxy / sxx
    if g <= 0.0:
        return None

    # dT/dt = G·P − L  →  L = d̄ + G·p̄, and the balanced point is P* = L/G.
    p_star = p_bar + d_bar / g

    syy = sum((d - d_bar) ** 2 for d in d_dt)
    if syy <= 0.0:
        return None
    r2 = (sxy * sxy) / (sxx * syy)
    if r2 < min_r2:
        return None

    return g, p_star, r2


# ── data loading ────────────────────────────────────────────────────────


async def resolve_zone_devices(zone_id: int) -> Tuple[Optional[str], Optional[str]]:
    """Return (sensor_device_code, node_device_code) for a zone.

    The sensor is the zone-pool SHT40 (is_shared = TRUE). The node is any
    enabled heater's device — a zone's channels report one averaged
    `brooder_power` per node, which is the quantity the regression wants.
    """
    sensor = await db.fetchval(
        """
        SELECT bzs.sensor_device_code
        FROM brooder_zone_sensors bzs
        WHERE bzs.zone_id = $1
          AND bzs.is_shared = TRUE
          AND bzs.sensor_device_code IS NOT NULL
        ORDER BY bzs.weight DESC NULLS LAST, bzs.id
        LIMIT 1
        """,
        zone_id,
    )
    node = await db.fetchval(
        """
        SELECT device_code
        FROM brooder_heaters
        WHERE zone_id = $1 AND enabled = TRUE AND is_active = TRUE
        ORDER BY id
        LIMIT 1
        """,
        zone_id,
    )
    return sensor, node


async def _load_series(
    sensor_code: str,
    node_code: str,
    since: datetime,
    until: datetime,
) -> Tuple[List[float], List[float]]:
    """Load bucketed (power_pct, temp_c) series for one zone.

    Buckets are 10 s. `brooder_power` takes max() within a bucket (a bucket
    containing a command holds that command, not an average of the gap);
    `temperature` takes avg() across the device's sub-sensors, which is what
    the control loop's zone blend does too.

    Buckets with no reading on either side come back as None so the fit drops
    them; buckets with a power but no temperature are equally useless and are
    nulled the same way.
    """
    rows = await db.fetch(
        """
        WITH dev AS (
            SELECT id, device_code FROM devices
            WHERE device_code = ANY($3::text[])
        ),
        s AS (
          SELECT to_timestamp(floor(extract(epoch FROM sd.time) / $4) * $4) AS k,
                 sd.sensor_type, sd.value
          FROM sensor_data sd
          JOIN dev ON dev.id = sd.device_id
          WHERE sd.time >= $1 AND sd.time < $2
            AND (   (dev.device_code = $5 AND sd.sensor_type = 'temperature')
                 OR (dev.device_code = $6 AND sd.sensor_type = 'brooder_power'))
        )
        SELECT s.k,
               avg(s.value) FILTER (WHERE s.sensor_type = 'temperature') AS t,
               max(s.value) FILTER (WHERE s.sensor_type = 'brooder_power') AS p
        FROM s
        GROUP BY s.k
        ORDER BY s.k
        """,
        since, until, [sensor_code, node_code], int(BUCKET_S), sensor_code, node_code,
    )
    if not rows:
        return [], []

    start = rows[0]["k"]
    index = {
        (r["k"] - start).total_seconds(): i
        for i, r in enumerate(rows)
    }
    power: List[Optional[float]] = [None] * len(rows)
    temp: List[Optional[float]] = [None] * len(rows)
    for r in rows:
        i = index[(r["k"] - start).total_seconds()]
        if r["t"] is not None:
            temp[i] = float(r["t"])
        if r["p"] is not None:
            power[i] = float(r["p"])
    return power, temp  # type: ignore[return-value]


async def measure_zone(
    zone_id: int,
    tuning: Dict[str, float],
    *,
    hours: float = 1.0,
    now: Optional[datetime] = None,
) -> Optional[Dict]:
    """Measure P* for one zone over the last `hours` (default: one window).

    Returns {"p_star_pct", "g", "r2", "windows", "n_samples", "sensor",
    "node", "span_pct"} or None when the zone has no usable window.

    With `hours` several times the window length, every offset window is
    fitted and the MEDIAN P* is returned. The median is deliberate: individual
    windows are noisy, and the offline study showed the median is what stays
    put when the window parameters change, while a mean gets dragged around.
    """
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    sensor_code, node_code = await resolve_zone_devices(zone_id)
    if not sensor_code or not node_code:
        logger.debug("Manifest: zone %s has no sensor/node pair", zone_id)
        return None

    power, temp = await _load_series(sensor_code, node_code, since, now)
    if not power:
        return None

    fit_kw = {
        "deriv_halfwin_min": DERIV_HALFWIN_MIN,
        "min_span_pct": tuning["min_span_pct"],
        "min_mean_power_pct": tuning["min_mean_power_pct"],
        "min_r2": tuning["min_r2"],
    }
    step = max(1, int(round(tuning["window_min"] * 60.0 / BUCKET_S)))
    stride = max(1, step // 6)  # ~10 offsets per window, not one per bucket

    fits: List[Tuple[float, float, float]] = []
    spans: List[float] = []
    # The last stride-aligned position is the most recent window — always
    # include it even if the stride skipped past it.
    starts = list(range(0, max(0, len(power) - step), stride))
    if not starts or starts[-1] != len(power) - step:
        starts.append(len(power) - step)

    for s in starts:
        pw = power[s:s + step]
        tw = temp[s:s + step]
        fit = fit_window(pw, tw, **fit_kw)
        if fit is None:
            continue
        fits.append(fit)
        valid = [p for p in pw if p is not None]
        if valid:
            spans.append(max(valid) - min(valid))

    if not fits:
        return None

    return {
        "zone_id": zone_id,
        "p_star_pct": statistics.median(f[1] for f in fits),
        "g": statistics.median(f[0] for f in fits),
        "r2": statistics.median(f[2] for f in fits),
        "span_pct": statistics.median(spans) if spans else 0.0,
        "windows": len(fits),
        "n_samples": sum(
            1 for p in power if p is not None
        ),
        "sensor": sensor_code,
        "node": node_code,
    }


# ── anchor maintenance ──────────────────────────────────────────────────


async def get_anchor(zone_id: int) -> Optional[Dict]:
    row = await db.fetchrow(
        "SELECT * FROM brooder_zone_anchor WHERE zone_id = $1", zone_id
    )
    if row is None:
        return None
    d = dict(row)
    d["measured_at"] = (
        d["measured_at"].isoformat() if d.get("measured_at") else None
    )
    d["updated_at"] = (
        d["updated_at"].isoformat() if d.get("updated_at") else None
    )
    return d


async def set_anchor_manual(
    zone_id: int,
    p_star_pct: float,
    setpoint_c: Optional[float],
    *,
    by: str = "operator",
    notes: str = "set by hand",
    source: str = "manual",
) -> Dict:
    """Establish the anchor from an operator-entered value.

    This is the prior. A 'manual' anchor is never rewritten by the online
    estimator — the estimator still reports its own measurement alongside so
    the operator can see the two diverge, but only the operator moves the
    row. `setpoint_at_anchor` records the setpoint in force, because P* is
    temperature-dependent and a later drift invalidates the measurement.

    `source` exists for the estimator's seeding path only, which passes
    'initial'. Seeding a row the operator never touched as 'manual' would
    freeze it at whatever the first measurement happened to be, and since
    'manual' is the branch apply_measurement refuses to pull, the anchor
    would never self-correct again — the system would learn nothing from
    later nights. 'initial' behaves like 'auto' (exponential pull toward
    the measurement) but records that no human has claimed the number yet,
    so the UI can tell "untouched estimate" from "operator's own value".
    """
    row = await db.fetchrow(
        """
        INSERT INTO brooder_zone_anchor
            (zone_id, p_star_pct, source, setpoint_at_anchor, measured_at,
             notes, updated_at, updated_by)
        VALUES ($1, $2, $3, $4, NOW(), $5, NOW(), $6)
        ON CONFLICT (zone_id) DO UPDATE SET
            p_star_pct         = EXCLUDED.p_star_pct,
            source             = EXCLUDED.source,
            setpoint_at_anchor = EXCLUDED.setpoint_at_anchor,
            measured_at        = NOW(),
            notes              = EXCLUDED.notes,
            updated_at         = NOW(),
            updated_by         = EXCLUDED.updated_by
        RETURNING *
        """,
        zone_id, float(p_star_pct), source, setpoint_c, notes, by,
    )
    d = dict(row)
    d["measured_at"] = d["measured_at"].isoformat() if d.get("measured_at") else None
    d["updated_at"] = d["updated_at"].isoformat() if d.get("updated_at") else None
    logger.info(
        "Manifest: zone %s anchor set by %s to %.1f%% (setpoint_at_anchor=%s)",
        zone_id, by, float(p_star_pct), setpoint_c,
    )
    return d


async def set_anchor_ownership(
    zone_id: int, observer_owned: bool, *, by: str = "operator",
) -> Dict:
    """Hand the anchor to the observer, or take it back, without moving it.

    The number is untouched either way — this only decides *who is allowed to
    move it next*. It exists because `activate_manifest` writes
    `source='manual'` on every enable, so turning MANIFEST on from the UI used
    to freeze the anchor permanently with no way back short of SQL.

    Handing over does not reset `setpoint_at_anchor`: the value the operator
    chose was measured against the setpoint in force, and re-stamping it now
    would launder a possibly-stale number into a fresh one.
    """
    source = "auto" if observer_owned else "manual"
    row = await db.fetchrow(
        """
        UPDATE brooder_zone_anchor
        SET source = $2,
            updated_at = NOW(),
            updated_by = $3,
            notes = CASE WHEN $2 = 'auto'
                         THEN 'trao cho observer tự điều chỉnh'
                         ELSE 'operator giữ anchor'
                    END
        WHERE zone_id = $1
        RETURNING *
        """,
        zone_id, source, by,
    )
    if row is None:
        raise ValueError("Zone chưa có điểm công suất cân bằng (P*)")
    d = dict(row)
    logger.info("Manifest: zone %s anchor ownership -> %s (by %s, P* unchanged at %.1f%%)",
                zone_id, source, by, float(d["p_star_pct"]))
    return d


async def apply_measurement(
    zone_id: int,
    measured: Dict,
    *,
    setpoint_c: Optional[float] = None,
    tuning: Optional[Dict[str, float]] = None,
) -> Optional[Dict]:
    """Fold a fresh measurement into the anchor row.

    Two cases, and the difference is the whole design:

    - No row yet: create one seeded with the measurement as source 'initial',
      which behaves like 'auto' from the next cycle on. Nothing here is the
      operator's opinion yet, so there is no reason to freeze it.

- The row is 'manual': leave `p_star_pct` alone and STOP. The operator's
      value is the prior; the system's job is to inform, not to overwrite.
      This is also why a manual row keeps `r2` and `measured_at` fresh —
      the UI shows both numbers side by side.

    - The row is 'auto' or 'initial': pull the value toward the measurement
      with an exponential step,
      `p += lambda · (P*_measured − p)`. lambda is the tuning table's
      `lambda_correction` (0.15), so a value survives several disagreeing
      measurements before moving appreciably.

    A manual row whose `setpoint_at_anchor` has drifted more than
    STALE_SETPOINT_C from the live setpoint also stops here: the measurement
    was taken at a different temperature, so it is not evidence about the
    current operating point. The row is left alone and the caller surfaces a
    `stale_setpoint` flag rather than rewriting anything.
    """
    lam = (tuning or {}).get("lambda_correction", 0.15)
    p_measured = float(measured["p_star_pct"])
    r2 = float(measured["r2"])

    current = await db.fetchrow(
        "SELECT * FROM brooder_zone_anchor WHERE zone_id = $1 FOR UPDATE",
        zone_id,
    )
    if current is None:
        row = await set_anchor_manual(
            zone_id, p_measured, setpoint_c,
            by="estimator",
            notes=f"seeded from online estimate (R²={r2:.2f})",
            source="initial",
        )
        await db.execute(
            "UPDATE brooder_zone_anchor SET p_star_measured = $2, r2 = $3"
            " WHERE zone_id = $1",
            zone_id, p_measured, r2,
        )
        row["p_star_measured"] = p_measured
        row["r2"] = r2
        return row

    if current["source"] == "manual":
        # Never overwrite the operator's number. Refresh only the quality
        # fields so the UI can show what the estimator currently believes.
        await db.execute(
            """
            UPDATE brooder_zone_anchor
               SET p_star_measured = $2, r2 = $3, measured_at = NOW()
             WHERE zone_id = $1
            """,
            zone_id, p_measured, r2,
        )
        return dict(await db.fetchrow(
            "SELECT * FROM brooder_zone_anchor WHERE zone_id = $1", zone_id
        ))

    old_p = float(current["p_star_pct"])
    new_p = old_p + lam * (p_measured - old_p)
    await db.execute(
        """
        UPDATE brooder_zone_anchor
           SET p_star_pct = $2, p_star_measured = $3, r2 = $4,
               measured_at = NOW(),
               setpoint_at_anchor = COALESCE($5, setpoint_at_anchor),
               updated_at = NOW(), updated_by = 'estimator'
         WHERE zone_id = $1
        """,
        zone_id, new_p, p_measured, r2, setpoint_c,
    )
    logger.info(
        "Manifest: zone %s anchor %.1f%% -> %.1f%% "
        "(measured %.1f%%, lambda=%.2f, R²=%.2f, %d windows)",
        zone_id, old_p, new_p, p_measured, lam, r2, measured["windows"],
    )
    return dict(await db.fetchrow(
        "SELECT * FROM brooder_zone_anchor WHERE zone_id = $1", zone_id
    ))


async def is_stale(anchor: Optional[Dict], setpoint_c: Optional[float]) -> bool:
    """True when the anchor's setpoint no longer matches the live one."""
    if not anchor or setpoint_c is None:
        return False
    at_anchor = anchor.get("setpoint_at_anchor")
    if at_anchor is None:
        return False
    return abs(float(setpoint_c) - float(at_anchor)) > STALE_SETPOINT_C


# ── background loop ─────────────────────────────────────────────────────


async def active_zone_ids() -> List[int]:
    """Zones worth measuring: enabled, active, and actually wired up."""
    return [
        int(r["id"])
        for r in await db.fetch(
            """
            SELECT DISTINCT h.zone_id AS id
            FROM brooder_heaters h
            JOIN brooder_zones z ON z.id = h.zone_id
            WHERE h.enabled = TRUE AND h.is_active = TRUE
              AND z.enabled = TRUE AND z.is_active = TRUE
            ORDER BY 1
            """
        )
    ]


async def refresh_all_anchors(
    tuning: Dict[str, float], *, hours: float = LOOKBACK_H,
) -> List[Dict]:
    """Measure every eligible zone and fold the results into anchors.

    Safe to run before the mode exists: it only ever writes
    brooder_zone_anchor, which nothing reads until the operator enables
    MANIFEST. Staged deliberately — an anchor that has been sitting still for
    days is worth more than one measured on the same morning it is switched
    on.

    `hours` defaults to LOOKBACK_H rather than measure_zone's own 1.0 h so the
    background loop spans nights; see the note on that constant.
    """
    results = []
    for zone_id in await active_zone_ids():
        try:
            measured = await measure_zone(zone_id, tuning, hours=hours)
        except Exception as e:
            logger.warning("Manifest: zone %s measurement failed: %s", zone_id, e)
            continue
        if measured is None:
            # INFO, not DEBUG. A zone that never produces a usable window is
            # the difference between "the estimator is measuring and the
            # physics says no" and "the estimator is silently broken", and the
            # second case is invisible until someone tries to enable the mode
            # and is refused for want of an anchor.
            logger.info(
                "Manifest: zone %s had no usable window over the last %gh",
                zone_id, hours,
            )
            continue
        setpoint_c = await zone_setpoint(zone_id)
        try:
            anchor = await apply_measurement(
                zone_id, measured, setpoint_c=setpoint_c, tuning=tuning,
            )
        except Exception as e:
            logger.warning("Manifest: zone %s anchor update failed: %s", zone_id, e)
            continue
        results.append({**(measured or {}), "anchor": anchor})
    return results


async def zone_setpoint(zone_id: int) -> Optional[float]:
    """Best-effort live setpoint for the stale check.

    Only explicit overrides are reported. A profile-derived setpoint is not
    reconstructed here — guessing it wrong would flag a healthy anchor as
    stale, which is worse than staying quiet. The control chain, which knows
    the real value, passes it in where it matters.
    """
    return _effective_setpoint(await db.fetch(
        """
        SELECT manual_setpoint FROM brooder_heaters
        WHERE zone_id = $1 AND manual_setpoint IS NOT NULL
        ORDER BY id LIMIT 1
        """,
        zone_id,
    )) or await db.fetchval(
        "SELECT manual_setpoint FROM brooder_zones WHERE id = $1", zone_id
    )


async def estimator_loop(
    tuning_provider,
    *,
    interval_s: int = INTERVAL_S,
) -> None:
    """Background estimation loop. Started from main.py startup.

    `tuning_provider` is a callable returning the current tuning dict —
    injected so the loop picks up operator edits to the estimation gates
    without a restart, and so tests can pass a literal dict.
    """
    logger.info(
        "Manifest estimator started (every %ds, window %s min)",
        interval_s, "tuning-driven",
    )
    while True:
        try:
            await asyncio.sleep(interval_s)
            await refresh_all_anchors(tuning_provider())
        except asyncio.CancelledError:
            logger.info("Manifest estimator stopped")
            raise
        except Exception as e:
            # A failure here must never take the server down: the loop only
            # writes an advisory table.
            logger.error(f"Manifest estimator cycle failed: {e}", exc_info=True)
