"""Outdoor EV-Sensor service — ambient temperature/humidity, no barn.

This is a *reference* measurement, not a barn sensor: one node mounted
outside, shared by every barn. Its readings live in `ev_sensor_data` /
`ev_sensor_latest`, never in `sensor_data` (which is barn-scoped and
would be corrupted by barn_id = NULL rows).

Not wired into the MANIFEST control law. The anchor's feedforward bias
reads it through `get_current_ambient`, but the gain ships at 0.0, so the
bias is identically zero and the number changes nothing yet — it is being
collected to decide the gain, not to act on it.
"""

import logging
from datetime import datetime, timedelta, timezone

from src.services.database.db import db
from src.utils.timezone import now_hcm

logger = logging.getLogger(__name__)

# A reading older than this is flagged stale. Outdoor air is quiescent —
# a flat 30.1 °C for an hour is normal — so "no change" is not evidence
# of trouble. But "no reading at all" is: the node may be dead, the
# broker may be dropping its messages, or the device may have been
# re-flashed. Freshness, not variance, is the health signal.
STALE_AFTER = timedelta(minutes=10)

# Outdoor air in this climate tops out around 33 °C. The SHT40's own
# condensation heater is the known source of bogus high readings (see
# firmware/esp32_ev_sensor and the v1.0.0 incident, where 58% of stored
# rows were a 54.7–56.6 °C post-pulse die temperature): the library's
# `setHeater()` only *stores* a mode, the command fires on the next
# `getEvent()`, and `readTemp()` never clears it — so one armed pulse
# poisons every later read. History shows a clean gap, clean max
# 33.41 °C vs corrupt min 54.66 °C, so the threshold has margin in both
# directions and catches no real reading.
#
# The guard lives here, at the provider, rather than in each consumer:
# `get_current_ambient` feeds the MANIFEST bias, `get_latest` feeds the
# UI, `get_ambient_reference` produces the T_ref the feedforward gain
# would be fitted against. A check in `compute_bias` would protect only
# the first of those, and only once the gain is non-zero — while
# `brooder_service._ambient_bias_pct` returns 0.0 before ever looking at
# the temperature, making a downstream guard dead code today.
AMBIENT_PLAUSIBLE_MAX_C = 35.0

# device_id -> last implausible temperature seen, so the warning fires on
# a change rather than on every poll of the same bad row.
_IMPLAUSIBLE_SEEN: dict[int, float] = {}

_EV_DEVICE_TYPE = "ev_sensor"


def _serialize(row) -> dict | None:
    """Shape an ev_sensor_latest row (joined to its device) for the API.

    An implausible temperature is stripped here rather than in the
    callers, so no consumer downstream can act on it. The device is
    still reported (it is online, and "here is a node we cannot read" is
    more diagnosable than a node that silently vanished), but the
    temperature and humidity are withheld and `implausible` is set.
    """
    if row is None:
        return None
    time = row["time"]
    if isinstance(time, datetime):
        if time.tzinfo is None:
            time = time.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - time
        stale = age > STALE_AFTER
        age_seconds = int(age.total_seconds())
    else:
        stale = False
        age_seconds = None

    temp = row["temperature_c"]
    implausible = temp is not None and float(temp) > AMBIENT_PLAUSIBLE_MAX_C
    if implausible:
        # The same bad row is re-read by the 120 s ambient poll and by
        # every API call, so log only on a change of the offending value
        # to keep the warning meaningful as a hardware trace.
        prev = _IMPLAUSIBLE_SEEN.get(row["device_id"])
        if prev != temp:
            _IMPLAUSIBLE_SEEN[row["device_id"]] = temp
            logger.warning(
                "EV-Sensor implausible reading from %s: %.2f C "
                "(limit %.1f C) at %s HCM - withheld from all consumers. "
                "Suspect the SHT40 condensation heater pulse: setHeater() "
                "stores a mode, fires on the next getEvent(), and is never "
                "cleared by readTemp().",
                row["device_code"], float(temp), AMBIENT_PLAUSIBLE_MAX_C,
                now_hcm().strftime("%Y-%m-%d %H:%M:%S"),
            )
        return {
            "device_id": row["device_id"],
            "device_code": row["device_code"],
            "device_name": row["device_name"],
            "is_online": row["is_online"],
            "time": time.isoformat() if isinstance(time, datetime) else None,
            "temperature_c": None,
            "humidity_c": None,
            "rssi": row["rssi"],
            "stale": stale,
            "age_seconds": age_seconds,
            "implausible": True,
        }

    return {
        "device_id": row["device_id"],
        "device_code": row["device_code"],
        "device_name": row["device_name"],
        "is_online": row["is_online"],
        "time": time.isoformat() if isinstance(time, datetime) else None,
        "temperature_c": temp,
        "humidity_c": row["humidity_c"],
        "rssi": row["rssi"],
        "stale": stale,
        "age_seconds": age_seconds,
        "implausible": False,
    }


class EvSensorService:
    """Read-only access to outdoor EV-Sensor data."""

    async def get_devices(self) -> list[dict]:
        """All registered EV-Sensor devices (online state included)."""
        if not db.pool:
            return []
        rows = await db.fetch(
            """SELECT d.id, d.device_code, d.name, d.is_online,
                      d.last_heartbeat_at, d.mqtt_topic
                 FROM devices d
                 JOIN device_types dt ON dt.id = d.device_type_id
                WHERE dt.code = $1
                ORDER BY d.id""",
            _EV_DEVICE_TYPE,
        )
        return [dict(r) for r in rows]

    async def get_latest(self) -> list[dict]:
        """Latest reading per EV device, each carrying its own `stale` flag.

        Returns a list even though a farm realistically has one — the
        operator may add a second for cross-check, and silently picking
        one would hide that.
        """
        if not db.pool:
            return []
        rows = await db.fetch(
            """SELECT l.device_id, l.time, l.temperature_c, l.humidity_c, l.rssi,
                      d.device_code, d.name AS device_name, d.is_online
                 FROM ev_sensor_latest l
                 JOIN devices d ON d.id = l.device_id
                ORDER BY l.time DESC"""
        )
        return [s for s in (_serialize(r) for r in rows) if s is not None]

    async def get_current_ambient(self, max_age_s: int = 600) -> dict | None:
        """The single outdoor reading the MANIFEST feedforward would use.

        `get_latest()` returns a list because a farm may genuinely have
        more than one EV node and hiding that behind a silent `rows[0]`
        would be dishonest. The feedforward is a different question: it
        needs *the* ambient temperature, and it needs a defensible answer
        to "which one". So this picks deliberately — an online node first,
        then the freshest — and says which it picked.

        `max_age_s` is a second, independent guard on top of the `stale`
        flag. `stale` is a *label* computed at read time for the UI; a
        caller deciding whether to trust a number for control wants a
        cutoff it can refuse at, not a boolean it has to re-interpret. A
        reading past `max_age_s` returns None so the caller falls back to
        no bias at all, which is the safe direction while `k = 0`.
        Implausible readings are skipped for the same reason.
        """
        if not db.pool:
            return None
        rows = await db.fetch(
            """SELECT l.device_id, l.time, l.temperature_c, l.humidity_c, l.rssi,
                      d.device_code, d.name AS device_name, d.is_online
                 FROM ev_sensor_latest l
                 JOIN devices d ON d.id = l.device_id
                ORDER BY l.time DESC"""
        )
        best = None
        for r in rows:
            s = _serialize(r)
            if s is None or s["age_seconds"] is None:
                continue
            if s["age_seconds"] > max_age_s:
                continue
            if s["implausible"]:
                # Fall through to the next node rather than handing the
                # control path a reading we have just declared untrustworthy.
                continue
            # Online beats offline, freshness breaks the tie — the rows
            # arrive newest-first, so the first online one is the freshest
            # online one.
            if s["is_online"]:
                best = s
                break
            if best is None:
                best = s
        if best is None:
            return None
        return {
            "device_id":    best["device_id"],
            "temperature_c": best["temperature_c"],
            "age_seconds":  best["age_seconds"],
            "stale":        best["stale"],
            "updated_at":   best["time"],
        }

    async def get_ambient_reference(self, days: int = 7) -> float | None:
        """Mean outdoor temperature over the last `days` — the T_ref the
        feedforward is measured against.

        A week is the shortest window that averages over both the night
        trough and the afternoon peak, so that "colder than usual" means
        the weather rather than the hour. A one-day reference would make
        every afternoon look cold and every dawn look warm, which is
        exactly the confound that ruined the old 11.7 %/°C fit.

        Returns None when there is no history, which makes the bias 0 —
        the safe direction. Callers should skip calling this entirely
        while the gain is 0.

        The plausibility bound is repeated in SQL because this is an
        aggregate over raw history, not a `ev_sensor_latest` row, so
        `_serialize` never sees it. A handful of 55 °C rows lifts a 7-day
        mean by several degrees, and T_ref is precisely the number the
        feedforward gain would be fitted against — one poisoned average
        here is the same class of error as the rejected 11.7 %/°C fit.
        """
        if not db.pool:
            return None
        since = datetime.now(timezone.utc) - timedelta(days=days)
        val = await db.fetchval(
            """SELECT avg(temperature_c) FROM ev_sensor_data
                WHERE time >= $1
                  AND temperature_c IS NOT NULL
                  AND temperature_c <= $2""",
            since, AMBIENT_PLAUSIBLE_MAX_C,
        )
        return float(val) if val is not None else None

    async def get_history(self, hours: int = 24, device_id: int | None = None) -> list[dict]:
        """Raw EV readings over the last `hours`, oldest first."""
        if not db.pool:
            return []
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        if device_id is not None:
            rows = await db.fetch(
                """SELECT time, device_id, temperature_c, humidity_c, rssi
                     FROM ev_sensor_data
                    WHERE time >= $1 AND device_id = $2
                    ORDER BY time DESC""",
                since, device_id,
            )
        else:
            rows = await db.fetch(
                """SELECT time, device_id, temperature_c, humidity_c, rssi
                     FROM ev_sensor_data
                    WHERE time >= $1
                    ORDER BY time DESC""",
                since,
            )
        out = []
        for r in rows:
            item = dict(r)
            item["time"] = r["time"].isoformat() if isinstance(r["time"], datetime) else r["time"]
            out.append(item)
        return out


ev_sensor_service = EvSensorService()
