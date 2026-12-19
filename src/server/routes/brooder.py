"""Brooder REST API.

Endpoints (all auth-required via require_auth):
    LEGACY (still live for backward compat — Phase F will retire):
    GET    /api/brooder/nodes                       — list all known nodes
    GET    /api/brooder/nodes/{code}                — single node live state
    POST   /api/brooder/nodes                       — register new node
    PUT    /api/brooder/nodes/{code}                — update zone / cycle / notes
    DELETE /api/brooder/nodes/{code}                — soft-delete (is_active=FALSE)
    POST   /api/brooder/nodes/{code}/setpoint       — set/clear manual override
    GET    /api/brooder/nodes/{code}/telemetry      — historical (temp + power)

    ZONE (Phase B — preferred):
    GET    /api/brooder/zones                       — list active zones
    POST   /api/brooder/zones                       — create new zone
    GET    /api/brooder/zones/{id}                  — full zone state
    GET    /api/brooder/zones/{id}/dashboard        — S5 aggregate (zone+members+heaters+overrides+thermal)
    PUT    /api/brooder/zones/{id}                  — update zone
    DELETE /api/brooder/zones/{id}                  — soft-delete zone
    GET    /api/brooder/zones/{id}/heaters          — list heaters
    POST   /api/brooder/zones/{id}/heaters          — add heater
    PUT    /api/brooder/heaters/{hid}               — update heater
    POST   /api/brooder/heaters/{hid}/setpoint      — set/clear per-heater setpoint
    POST   /api/brooder/heaters/{hid}/fallback-delta — per-heater Tier-2 delta
    DELETE /api/brooder/heaters/{hid}               — soft-delete heater
    GET    /api/brooder/zones/{id}/heaters/power   — current power per heater
    GET    /api/brooder/zones/{id}/sensors          — list zone sensors
    POST   /api/brooder/zones/{id}/sensors          — attach sensor
    PUT    /api/brooder/zones/{id}/sensors/{code}   — update weight/label
    DELETE /api/brooder/zones/{id}/sensors/{code}   — detach sensor
    GET    /api/brooder/zones/{id}/members          — list member ESP32s
    POST   /api/brooder/zones/{id}/members          — attach ESP32
    DELETE /api/brooder/zones/{id}/members/{code}   — detach ESP32
    POST   /api/brooder/zones/{id}/setpoint         — set/clear zone setpoint
    POST   /api/brooder/zones/{id}/fallback-delta   — update Tier-2 delta
    POST   /api/brooder/zones/{id}/boost             — one-shot preheat boost (sấy trấu)
    GET    /api/brooder/zones/{id}/boost             — current boost state (for countdown)
    POST   /api/brooder/zones/{id}/plus-time         — toggle PLUS TIME mode (scaffolding)
    GET    /api/brooder/zones/{id}/plus-time         — current PLUS TIME state
    GET    /api/brooder/plus-time/tuning             — current 10 tuning weights
    POST   /api/brooder/plus-time/tuning             — hot-reload tuning weights
    GET    /api/brooder/zones/{id}/setpoint-history — audit log
    GET    /api/brooder/zones/{id}/telemetry        — 24h zone telemetry

    ZONE-SENSOR ↔ HEATER (Phase C):
    GET    /api/brooder/zone-sensors/available      — candidate sensors for dropdown
    POST   /api/brooder/zone-sensors/{id}/heater    — assign/detach sensor ↔ heater (heater_id=null → detach)

The actual control loop (PID tick + MQTT publish) lives in
`src.iot.brooder_service.{BrooderController, ZoneController}`.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator, model_validator

from src.iot.brooder_service import (
    brooder_controller,
    zone_controller,
    heater_controller,           # Phase C — live in-memory state for /heaters overlay
    calc_setpoint_for_day_age,
    build_setpoint_payload,
    _max_member_last_seen,
    MANUAL_SP_MIN_C,
    MANUAL_SP_MAX_C,
)
from src.iot.mqtt_client import mqtt_client
from src.services.database.db import db
from src.server.auth import require_admin, require_auth

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/brooder",
    tags=["brooder"],
    dependencies=[Depends(require_auth)],
)


# ============================================================
# Request / response schemas
# ============================================================

class NodeRegister(BaseModel):
    device_code: str = Field(..., min_length=1, max_length=64,
                             description="ESP32 device code, e.g. 'esp-aabbcc'")
    zone_name: Optional[str] = Field(None, max_length=100)
    cycle_id: Optional[int] = None
    manual_setpoint: Optional[float] = Field(
        None, ge=MANUAL_SP_MIN_C, le=MANUAL_SP_MAX_C,
        description=f"°C; None = auto; operator band "
                    f"{MANUAL_SP_MIN_C}–{MANUAL_SP_MAX_C}",
    )
    fallback_delta_c: Optional[float] = Field(
        0.0, ge=-5.0, le=5.0,
        description=(
            "Tier-2 bias SUBTRACTED from local SHT40 when zone sensors go "
            "stale. Positive value means 'heater-zone SHT40 reads hotter than "
            "chick-zone by this much' (typical +1.5 to +3.0 °C). Rare: "
            "negative value means heater-zone is cooler than chick-zone. °C."
        )
    )
    enabled: bool = True
    notes: Optional[str] = None


class NodeUpdate(BaseModel):
    zone_name: Optional[str] = Field(None, max_length=100)
    cycle_id: Optional[int] = None
    enabled: Optional[bool] = None
    is_active: Optional[bool] = None
    fallback_delta_c: Optional[float] = Field(
        None, ge=-5.0, le=5.0,
        description=(
            "Tier-2 bias subtracted from local SHT40 when zone sensors are stale. "
            "Positive = heater-zone reads hotter than chick-zone (typical +1.5 to "
            "+3.0 °C). See NodeRegister.fallback_delta_c for full convention."
        )
    )
    notes: Optional[str] = None


class SetpointSet(BaseModel):
    setpoint: Optional[float] = Field(
        None, ge=MANUAL_SP_MIN_C, le=MANUAL_SP_MAX_C,
        description="°C target; null = clear manual override (back to "
                    f"day-age auto). Operator band {MANUAL_SP_MIN_C}–"
                    f"{MANUAL_SP_MAX_C} °C — colder/warmer regimes belong to "
                    "the automatic profile path, not a manual override.",
    )
    note: Optional[str] = None


class ZoneSensorAdd(BaseModel):
    sensor_device_code: str = Field(..., min_length=1, max_length=64)
    # 2026-09-27: see ZoneSensorAttach rationale — without this field the
    # legacy /nodes/{code}/zone-sensors endpoint can't disambiguate dual
    # SHT40 devices (sub_sensor silently defaulted to 'a').
    sub_sensor: str = Field('a', pattern='^(a|b)$')
    weight: float = Field(1.0, ge=0.0, le=10.0)
    label: Optional[str] = Field(None, max_length=100)
    # 2026-09-27: parallel to ZoneSensorAttach — default is_shared=TRUE
    # for legacy /nodes/{code}/zone-sensors inserts when heater_id is
    # NULL so HeaterController Tier-1 picks them up. Per-heater assign
    # callers can still pass is_shared=False explicitly.
    heater_id: Optional[int] = None
    is_shared: Optional[bool] = None

    @model_validator(mode="after")
    def _default_is_shared(self):
        if self.is_shared is None:
            self.is_shared = self.heater_id is None
        return self


class ZoneSensorUpdate(BaseModel):
    """Pydantic for /nodes/{code}/zone-sensors/{sensor_code} PUT (legacy)."""
    weight: Optional[float] = Field(None, ge=0.0, le=10.0)
    label: Optional[str] = Field(None, max_length=100)
    # 2026-09-28: extended for zone-pool default — see ZoneSensorPatch for
    # the auto-flip rule. Both models must stay in sync because both
    # legacy + zone endpoints update the same `brooder_zone_sensors` table.
    heater_id: Optional[int] = Field(
        None,
        description="Reassign to heater (per-heater) or null (zone-pool).",
    )
    is_shared: Optional[bool] = Field(
        None,
        description="Override is_shared. None=auto-flip from new heater_id.",
    )

    @model_validator(mode="after")
    def _check_pool_invariant(self):
        if self.heater_id is None and self.is_shared is False:
            raise ValueError(
                "Cannot set is_shared=FALSE with heater_id=null — zone-pool "
                "sensors must be is_shared=TRUE so HeaterController Tier-1 "
                "query matches them."
            )
        if self.heater_id is not None and self.is_shared is True:
            raise ValueError(
                "Cannot set is_shared=TRUE with heater_id=" + str(self.heater_id)
                + " — per-heater sensors are per-heater only."
            )
        return self


class FallbackDeltaSet(BaseModel):
    fallback_delta_c: float = Field(
        ..., ge=-5.0, le=5.0,
        description="Tier-2 offset for local SHT40 (°C). Positive raises PID setpoint."
    )


class BoostRequest(BaseModel):
    """Preheat boost request (S4, 2026-12-06 — envelope widened from ≤60s
    to ≤4h; 2026-12-15 widened further to ≤12h cho sấy trấu dài ngày.
    Continuous mode vẫn giữ backstop 4h + deadman).

    duration_s==0 cancels an active boost immediately (power_pct is
    ignored in that case).

    continuous=True ignores duration_s for the expiry: until = now + 4h
    HARD backstop, and the real governor is the operator ack — 45′
    without POST .../boost/ack pushes a reminder, 90′ auto-clears the
    boost (deadman). The boost state persists across server restarts
    (brooder_zone_override_state).

    ESP32 firmware's built-in 60s no-/power failsafe
    (FAILSAFE_POWER_PCT=80) is the worst-case backstop if the server
    crashes mid-boost.
    """
    duration_s: int = Field(
        60, ge=0, le=43200,
        description="Boost duration in seconds (≤12h). 0 = cancel immediately.",
    )
    power_pct: int = Field(
        95, ge=0, le=100,
        description="Override power % applied to every enabled heater in the zone.",
    )
    continuous: bool = Field(
        False,
        description="Hold indefinitely with 4h backstop + 45′/90′ deadman.",
    )


# ============================================================
# List / single node
# ============================================================

@router.get("/nodes")
async def list_nodes(active_only: bool = Query(False)):
    """All known brooder nodes, joined with cycles for context.

    active_only=True filters to is_active=TRUE (hides soft-deleted).
    """
    where_clause = "WHERE n.is_active = TRUE" if active_only else ""
    try:
        rows = await db.fetch(f"""
            SELECT
                n.device_code,
                n.zone_name,
                n.cycle_id,
                n.manual_setpoint,
                n.fallback_delta_c,
                n.enabled,
                n.is_active,
                n.notes,
                n.created_at,
                n.updated_at,
                c.start_date     AS cycle_start_date,
                c.barn_id        AS cycle_barn_id,
                c.status         AS cycle_status
            FROM brooder_nodes n
            LEFT JOIN cycles c ON c.id = n.cycle_id
            {where_clause}
            ORDER BY n.device_code
        """)
    except Exception as e:
        logger.error(f"brooder list_nodes query failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # Merge with live in-memory state (last_temp, online, mode, etc.)
    nodes = []
    for r in rows:
        row = dict(r)
        # ISO-fy timestamps so JSON serializes cleanly
        for ts in ("created_at", "updated_at", "cycle_start_date"):
            if row.get(ts):
                row[ts] = row[ts].isoformat()

        # Live overlay
        live = brooder_controller.get_status(row["device_code"])
        if live:
            row.update({
                "online":            live.get("online"),
                "mode":              live.get("mode"),
                "setpoint":          live.get("setpoint"),
                "day_age":           live.get("day_age"),
                "fallback_delta_c":  live.get("fallback_delta_c", row.get("fallback_delta_c")),
                "last_temp1":        live.get("last_temp1"),
                "last_temp2":        live.get("last_temp2"),
                "last_temp_min":     live.get("last_temp_min"),
                "last_hum_avg":      live.get("last_hum_avg"),
                "last_telemetry_at": live.get("last_telemetry_at"),
                "last_power_sent":   live.get("last_power_sent"),
                "last_setpoint_sent": live.get("last_setpoint_sent"),
                "last_setpoint_sent_at": live.get("last_setpoint_sent_at"),
                "last_zone_temp":       live.get("last_zone_temp"),
                "last_zone_temp_at":    live.get("last_zone_temp_at"),
                "zone_sensors_count":   live.get("zone_sensors_count", 0),
                "pid_source":           live.get("pid_source"),
                "last_error":        live.get("last_error"),
                "last_seen_seconds": live.get("last_seen_seconds"),
            })
        nodes.append(row)
    return {"nodes": nodes, "count": len(nodes)}


@router.get("/nodes/{code}")
async def get_node(code: str):
    live = brooder_controller.get_status(code)
    if not live:
        # Node exists in DB?
        row = await db.fetchrow(
            "SELECT * FROM brooder_nodes WHERE device_code = $1", code,
        )
        if not row:
            raise HTTPException(status_code=404, detail=f"Brooder {code} not found")
        d = dict(row)
        for ts in ("created_at", "updated_at"):
            if d.get(ts):
                d[ts] = d[ts].isoformat()
        return {"device_code": code, "online": False, "mode": "unknown",
                "setpoint": calc_setpoint_for_day_age(1), "db": d}
    return live


# ============================================================
# CRUD
# ============================================================

@router.post("/nodes")
async def register_node(req: NodeRegister):
    """Register a new brooder node (or update existing)."""
    # Validate cycle_id if provided
    if req.cycle_id is not None:
        cyc = await db.fetchrow("SELECT id FROM cycles WHERE id = $1", req.cycle_id)
        if not cyc:
            raise HTTPException(
                status_code=400,
                detail=f"cycle_id {req.cycle_id} does not exist",
            )

    try:
        await db.execute(
            """
            INSERT INTO brooder_nodes
                (device_code, zone_name, cycle_id, manual_setpoint,
                 fallback_delta_c, enabled, is_active, notes, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, TRUE, $7, NOW())
            ON CONFLICT (device_code) DO UPDATE
              SET zone_name       = EXCLUDED.zone_name,
                  cycle_id        = EXCLUDED.cycle_id,
                  manual_setpoint = EXCLUDED.manual_setpoint,
                  fallback_delta_c = EXCLUDED.fallback_delta_c,
                  enabled         = EXCLUDED.enabled,
                  is_active       = TRUE,
                  notes           = EXCLUDED.notes,
                  updated_at      = NOW()
            """,
            req.device_code, req.zone_name, req.cycle_id, req.manual_setpoint,
            req.fallback_delta_c if req.fallback_delta_c is not None else 0.0,
            req.enabled, req.notes,
        )
    except Exception as e:
        logger.error(f"brooder register_node failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # Reload controller state so the new node picks up its cycle start_date
    await brooder_controller._load_nodes()

    state = brooder_controller.get_status(req.device_code)
    if state is None:
        # Not in-memory yet — happens if no telemetry has ever arrived
        state = {"device_code": req.device_code, "online": False, "mode": "unknown"}
    return state


@router.put("/nodes/{code}")
async def update_node(code: str, req: NodeUpdate):
    """Update mutable fields: zone_name, cycle_id, enabled, is_active, notes."""
    row = await db.fetchrow(
        "SELECT device_code FROM brooder_nodes WHERE device_code = $1", code,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Brooder {code} not found")

    sets, vals = [], []
    if req.zone_name is not None:
        sets.append(f"zone_name = ${len(vals)+1}")
        vals.append(req.zone_name)
    if req.cycle_id is not None:
        sets.append(f"cycle_id = ${len(vals)+1}")
        vals.append(req.cycle_id)
    if req.enabled is not None:
        sets.append(f"enabled = ${len(vals)+1}")
        vals.append(req.enabled)
    if req.is_active is not None:
        sets.append(f"is_active = ${len(vals)+1}")
        vals.append(req.is_active)
    if req.fallback_delta_c is not None:
        sets.append(f"fallback_delta_c = ${len(vals)+1}")
        vals.append(req.fallback_delta_c)
    if req.notes is not None:
        sets.append(f"notes = ${len(vals)+1}")
        vals.append(req.notes)
    if not sets:
        raise HTTPException(status_code=400, detail="No fields to update")

    sets.append("updated_at = NOW()")
    vals.append(code)
    sql = f"UPDATE brooder_nodes SET {', '.join(sets)} WHERE device_code = ${len(vals)}"
    try:
        await db.execute(sql, *vals)
    except Exception as e:
        logger.error(f"brooder update_node {code} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    await brooder_controller._load_nodes()
    state = brooder_controller.get_status(code)
    return state or {"device_code": code, "online": False, "mode": "unknown"}


@router.delete("/nodes/{code}")
async def delete_node(code: str, hard: bool = Query(False)):
    """Soft-delete by default (is_active=FALSE). hard=True removes the row."""
    row = await db.fetchrow(
        "SELECT device_code FROM brooder_nodes WHERE device_code = $1", code,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Brooder {code} not found")

    try:
        if hard:
            await db.execute(
                "DELETE FROM brooder_nodes WHERE device_code = $1", code
            )
        else:
            await db.execute(
                """UPDATE brooder_nodes
                   SET is_active = FALSE, enabled = FALSE, updated_at = NOW()
                   WHERE device_code = $1""",
                code,
            )
    except Exception as e:
        logger.error(f"brooder delete_node {code} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # Flip in-memory flags so controller stops publishing for it
    if not hard:
        await brooder_controller.unregister_node(code)

    return {"ok": True, "device_code": code, "hard": hard}


# ============================================================
# Fallback delta — admin-tuned offset for Tier-2 path
#
# When zone sensors go stale, ESP uses local_SHT40 + fallback_delta_c
# as PID input. Default 0 → "no offset" (heater runs conservatively).
# Admin raises to ~+2°C after observing the steady-state heater-zone
# vs chick-zone bias.
# ============================================================

@router.post("/nodes/{code}/fallback-delta")
async def set_fallback_delta(code: str, req: FallbackDeltaSet):
    """Update only the fallback delta; everything else stays the same.

    Re-publishes the setpoint payload so ESP picks up the new delta on
    its retained topic.

    If the node is in a zone, delegate to the zone handler so the delta
    is set at the zone level (and propagated to all member ESPs).
    """
    # Zone delegation guard — Phase B backward compat
    zid_row = await db.fetchval(
        "SELECT zone_id FROM brooder_zone_devices WHERE brooder_device_code = $1",
        code,
    )
    if zid_row is not None:
        try:
            return await zone_controller.set_zone_fallback_delta(
                zid_row, req.fallback_delta_c,
            )
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            logger.error(f"brooder fallback-delta {code}→zone {zid_row}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    row = await db.fetchrow(
        "SELECT device_code FROM brooder_nodes WHERE device_code = $1", code,
    )
    if not row:
        raise HTTPException(
            status_code=404,
            detail=f"Brooder {code} not registered",
        )
    try:
        await db.execute(
            """UPDATE brooder_nodes SET fallback_delta_c = $1,
               updated_at = NOW() WHERE device_code = $2""",
            req.fallback_delta_c, code,
        )
    except Exception as e:
        logger.error(f"brooder set_fallback_delta {code} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # Reload so the in-memory node picks up the new value
    await brooder_controller._load_nodes()
    state = brooder_controller.get_status(code)

    # Republish setpoint (now includes the new fallback_delta_c)
    node = brooder_controller.nodes.get(code)
    if node:
        topic = f"cfarm/brooder-{code}/setpoint"
        mqtt_client.publish(
            topic,
            build_setpoint_payload(
                node.pid.setpoint,
                manual_override=node.manual_setpoint is not None,
                fallback_delta_c=node.fallback_delta_c,
            ),
            qos=1, retain=True,
        )
        node.last_setpoint_sent = node.pid.setpoint
        node.last_setpoint_sent_at = datetime.now(timezone.utc)
        logger.info(f"Brooder {code}: fallback_delta_c → "
                    f"{req.fallback_delta_c:+.2f}°C (republished setpoint)")
    return state or {"device_code": code, "fallback_delta_c": req.fallback_delta_c}


# ============================================================
# Manual override — the headline dashboard control
# ============================================================

@router.post("/nodes/{code}/setpoint")
async def set_manual_setpoint(code: str, req: SetpointSet):
    """Set or clear manual setpoint override.

    setpoint=null  → clear override (PID goes back to day-age auto)
    setpoint=30.5  → lock to 30.5 °C; ESP32 keeps it via NVS even after reboot

    If the node is attached to a zone, delegate to the zone handler so
    the override is set at the zone level (and propagated to all member ESPs).
    """
    # Zone delegation guard — Phase B backward compat
    zid_row = await db.fetchval(
        "SELECT zone_id FROM brooder_zone_devices WHERE brooder_device_code = $1",
        code,
    )
    if zid_row is not None:
        try:
            return await zone_controller.set_zone_setpoint(zid_row, req.setpoint, req.note)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            logger.error(f"brooder setpoint {code}→zone {zid_row} failed: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    try:
        state = await brooder_controller.set_manual_setpoint(code, req.setpoint)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"brooder setpoint {code} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # Audit trail
    try:
        await db.execute(
            """
            INSERT INTO brooder_setpoint_history
                (device_code, manual_setpoint, effective_setpoint, source, note)
            VALUES ($1, $2, $3, 'manual', $4)
            """,
            code, req.setpoint, state.get("setpoint"), req.note,
        )
    except Exception as e:
        logger.debug(f"brooder setpoint audit write failed: {e}")

    return state


# ============================================================
# Telemetry history
# ============================================================

@router.get("/nodes/{code}/telemetry")
async def get_telemetry(code: str, hours: int = Query(24, ge=1, le=720),
                        sensor_type: str = Query("brooder_temp",
                                                 regex="^(brooder_temp|brooder_power)$")):
    """Return time-bucketed samples for charting.

    sensor_type=brooder_temp  → °C curve
    sensor_type=brooder_power → %  curve (correlates with temp)
    """
    until = datetime.now(timezone.utc)
    since = until - timedelta(hours=hours)
    try:
        rows = await db.fetch(
            """
            SELECT
                time,
                value,
                metadata
            FROM sensor_data
            WHERE device_id = (
                    SELECT id FROM devices WHERE device_code = $1 LIMIT 1
                  )
              AND sensor_type = $2
              AND time >= $3 AND time <= $4
            ORDER BY time DESC
            LIMIT 2000
            """,
            code, sensor_type, since, until,
        )
    except Exception as e:
        logger.error(f"brooder telemetry {code} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    samples = []
    for r in rows:
        d = dict(r)
        d["time"] = d["time"].isoformat() if d.get("time") else None
        samples.append(d)
    samples.reverse()  # chronological order for charting
    return {
        "device_code":  code,
        "sensor_type":  sensor_type,
        "since":        since.isoformat(),
        "until":        until.isoformat(),
        "count":        len(samples),
        "samples":      samples,
    }


# ============================================================
# Setpoint audit history
# ============================================================

@router.get("/nodes/{code}/setpoint-history")
async def get_setpoint_history(code: str, limit: int = Query(50, ge=1, le=500)):
    """Recent manual override changes for this node (audit + UI tooltip)."""
    rows = await db.fetch(
        """
        SELECT id, manual_setpoint, effective_setpoint, source, note, created_at
        FROM brooder_setpoint_history
        WHERE device_code = $1
        ORDER BY created_at DESC
        LIMIT $2
        """,
        code, limit,
    )
    out = []
    for r in rows:
        d = dict(r)
        d["created_at"] = d["created_at"].isoformat() if d.get("created_at") else None
        out.append(d)
    return {"device_code": code, "history": out}


# ============================================================
# Zone Sensors (Reference sensors)
#
# Each brooder pulls its zone temperature from N ESP-sensor devices in
# the same barn. Server blends those (weighted avg) and publishes the
# result to cfarm/brooder-{code}/zone_temp every 20s. ESP uses zone_temp
# directly (no 50/50 blend with its own SHT40 — Tier-1 is zone-only) for
# PID input, with a 3-min staleness fallback to filtered local SHT40
# minus an admin-tuned delta.
# ============================================================

@router.get("/nodes/{code}/zone-sensors")
async def list_zone_sensors(code: str):
    """List configured zone sensors for a brooder.

    Each row joins with the latest temperature reading (sensor_latest) and
    the sensor device's barn_id for context. The dashboard uses this for
    the "Reference Sensors" table.

    If the node is in a zone, delegates to /zones/{id}/sensors so all zone
    sensors (regardless of which member they were originally attached via)
    are returned.
    """
    # Zone delegation guard — Phase B backward compat
    zid_row = await db.fetchval(
        "SELECT zone_id FROM brooder_zone_devices WHERE brooder_device_code = $1",
        code,
    )
    if zid_row is not None:
        return await list_zone_sensors(zid_row)
    try:
        rows = await db.fetch(
            """
            SELECT
                bzs.id,
                bzs.brooder_device_code,
                bzs.sensor_device_code,
                bzs.sub_sensor,
                bzs.heater_id,
                bzs.is_shared,
                bzs.weight,
                bzs.label,
                bzs.created_at,
                bzs.updated_at,
                d.name        AS sensor_name,
                d.barn_id     AS sensor_barn_id,
                sl.value      AS last_value,
                sl.unit       AS last_unit,
                sl.time       AS last_time
            FROM brooder_zone_sensors bzs
            LEFT JOIN devices d
                   ON d.device_code = bzs.sensor_device_code
            LEFT JOIN sensor_latest sl
                   ON sl.device_id = d.id
                  AND sl.sensor_type = 'temperature'
                  -- v1.4.2 (server bug 7): IS NOT DISTINCT FROM so a
                  -- bzs row with sub_sensor IS NULL still matches the
                  -- sensor_latest row whose sub_sensor IS NULL. Without
                  -- this we'd miss shared zone-level sensors (no sub tag).
                  AND sl.sub_sensor IS NOT DISTINCT FROM bzs.sub_sensor
            WHERE bzs.brooder_device_code = $1
            ORDER BY bzs.id
            """,
            code,
        )
    except Exception as e:
        logger.error(f"brooder list_zone_sensors {code} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    out = []
    for r in rows:
        d = dict(r)
        for ts in ("created_at", "updated_at", "last_time"):
            if d.get(ts):
                d[ts] = d[ts].isoformat()
        out.append(d)
    return {"device_code": code, "zone_sensors": out, "count": len(out)}


@router.post("/nodes/{code}/zone-sensors")
async def add_zone_sensor(code: str, req: ZoneSensorAdd):
    """Attach a sensor device to this brooder as a reference temperature source.

    Validates:
      - Brooder exists in brooder_nodes
      - Sensor device exists in `devices` and has temperature readings
      - Sensor not already attached (UNIQUE constraint catches duplicates)
    """
    # Validate brooder exists
    brooder = await db.fetchrow(
        "SELECT device_code FROM brooder_nodes WHERE device_code = $1", code,
    )
    if not brooder:
        raise HTTPException(
            status_code=404,
            detail=f"Brooder {code} not registered",
        )

    # Validate sensor device exists
    sensor = await db.fetchrow(
        "SELECT id, name, barn_id FROM devices WHERE device_code = $1",
        req.sensor_device_code,
    )
    if not sensor:
        raise HTTPException(
            status_code=400,
            detail=f"Sensor device {req.sensor_device_code} not found",
        )

    # Optional: enforce same-barn policy by computing the brooder's barn from
    # its cycle. If brooder has a cycle, sensors should match that cycle's barn.
    # We surface a warning but allow cross-barn config (admin override).
    brooder_barn = await db.fetchval(
        """
        SELECT c.barn_id
        FROM brooder_nodes n
        LEFT JOIN cycles c ON c.id = n.cycle_id
        WHERE n.device_code = $1
        """,
        code,
    )
    cross_barn = bool(
        brooder_barn and sensor["barn_id"]
        and brooder_barn != sensor["barn_id"]
    )

    try:
        row = await db.fetchrow(
            """
            INSERT INTO brooder_zone_sensors
                (brooder_device_code, sensor_device_code, sub_sensor,
                 weight, label, heater_id, is_shared)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            -- 2026-09-27: legacy constraint (brooder_device_code,
            -- sensor_device_code) was dropped in script 072. Current
            -- unique constraint is (zone_id, sensor_device_code,
            -- sub_sensor) — NULLs treated distinct, so legacy rows with
            -- zone_id=NULL don't conflict with each other and we just
            -- let the DB raise on the rare hard duplicate.
            RETURNING *
            """,
            code, req.sensor_device_code, req.sub_sensor, req.weight, req.label,
            req.heater_id, req.is_shared,
        )
    except Exception as e:
        logger.error(f"brooder add_zone_sensor {code}/{req.sensor_device_code}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    out = dict(row)
    out["created_at"] = out["created_at"].isoformat() if out.get("created_at") else None
    out["updated_at"] = out["updated_at"].isoformat() if out.get("updated_at") else None
    out["sensor_name"] = sensor["name"]
    out["sensor_barn_id"] = sensor["barn_id"]
    out["cross_barn_warning"] = cross_barn
    return out


@router.put("/nodes/{code}/zone-sensors/{sensor_code}")
async def update_zone_sensor(code: str, sensor_code: str, req: ZoneSensorUpdate):
    """Update weight / label / heater_id / is_shared of an attached sensor.

    2026-09-28: extended with heater_id + is_shared auto-flip rule.
    The Pydantic validator on ZoneSensorUpdate already rejects explicit
    conflicts (heater_id=null + is_shared=FALSE). Here we apply the
    auto-flip when heater_id is set but is_shared was left None:

        heater_id=<int> → is_shared=FALSE  (per-heater)
        heater_id=null  → is_shared=TRUE   (zone-pool)
    """
    sets, vals = [], []
    if req.weight is not None:
        sets.append(f"weight = ${len(vals)+1}")
        vals.append(req.weight)
    if req.label is not None:
        sets.append(f"label = ${len(vals)+1}")
        vals.append(req.label)
    # heater_id: explicit None (operator explicitly detached) is honored.
    # model_fields_set distinguishes "unset" from "null".
    if "heater_id" in req.model_fields_set:
        eff_is_shared = req.is_shared
        if eff_is_shared is None:
            eff_is_shared = (req.heater_id is None)
        sets.append(f"heater_id = ${len(vals)+1}")
        vals.append(req.heater_id)
        sets.append(f"is_shared = ${len(vals)+1}")
        vals.append(eff_is_shared)
    elif req.is_shared is not None:
        # Only is_shared set, no heater_id — apply explicit override.
        sets.append(f"is_shared = ${len(vals)+1}")
        vals.append(req.is_shared)
    if not sets:
        raise HTTPException(status_code=400, detail="No fields to update")

    sets.append("updated_at = NOW()")
    vals.extend([code, sensor_code])
    sql = (
        f"UPDATE brooder_zone_sensors SET {', '.join(sets)} "
        f"WHERE brooder_device_code = ${len(vals)-1} "
        f"  AND sensor_device_code  = ${len(vals)}"
    )
    try:
        await db.execute(sql, *vals)
    except Exception as e:
        logger.error(f"brooder update_zone_sensor {code}/{sensor_code}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    return await db.fetchrow(
        """
        SELECT * FROM brooder_zone_sensors
        WHERE brooder_device_code = $1 AND sensor_device_code = $2
        """,
        code, sensor_code,
    )


@router.delete("/nodes/{code}/zone-sensors/{sensor_code}")
async def remove_zone_sensor(code: str, sensor_code: str,
                             sub_sensor: Optional[str] = Query(
                                 None,
                                 description=(
                                     "Sub-sensor tag ('a' | 'b'). Same fix as "
                                     "/zones/{id}/sensors/{code} — without it, "
                                     "the legacy endpoint also mass-deletes."
                                 ),
                             )):
    """Detach a sensor from this brooder (legacy endpoint).

    2026-09-27: added sub_sensor query param (same fix as the zone endpoint).
    Legacy callers without sub_sensor still work but log a WARN.
    """
    if sub_sensor is None:
        logger.warning(
            f"DELETE /nodes/{code}/zone-sensors/{sensor_code} called WITHOUT "
            f"sub_sensor — will delete ALL subs. Update caller."
        )
    try:
        if sub_sensor is not None:
            result = await db.execute(
                """
                DELETE FROM brooder_zone_sensors
                WHERE brooder_device_code = $1
                  AND sensor_device_code = $2
                  AND sub_sensor IS NOT DISTINCT FROM $3
                """,
                code, sensor_code, sub_sensor,
            )
        else:
            result = await db.execute(
                """
                DELETE FROM brooder_zone_sensors
                WHERE brooder_device_code = $1 AND sensor_device_code = $2
                """,
                code, sensor_code,
            )
    except Exception as e:
        logger.error(f"brooder remove_zone_sensor {code}/{sensor_code}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # asyncpg returns "DELETE <n>"
    deleted = int(result.split()[1]) if result.startswith("DELETE") else 0
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail=f"No zone-sensor link {code} → {sensor_code}",
        )
    return {
        "ok": True,
        "brooder": code,
        "sensor": sensor_code,
        "sub_sensor": sub_sensor,
        "deleted": deleted,
    }


@router.get("/zone-sensors/available")
async def list_available_sensors(barn_id: Optional[str] = None,
                                 q: Optional[str] = None):
    """Candidate sensor devices for the dropdown.

    Two sources, merged:
      1. Devices that already have temperature readings in sensor_latest
         (excludes brooder devices — avoids self-reference).
      2. 2026-12-05: 'dual_sht40' devices that have NEVER published
         (no_data=True) — operators pre-attach sensors during installation
         and power the probe later. Regular 'sensor' types are NOT
         included here because without readings we cannot tell whether
         they even carry a temperature probe.

    Optionally narrowed by barn_id (recommended) and free-text search.

    History: 2026-09-27 the SQL body was accidentally orphaned when
    Phase C code was inserted between the conditions setup and the
    query — function ended up returning None. Restored here.
    """
    conditions = [
        "sl.sensor_type = 'temperature'",
        "dt.code IS DISTINCT FROM 'brooder'",
    ]
    params = []
    if barn_id and barn_id != "all":
        conditions.append(f"d.barn_id = ${len(params)+1}")
        params.append(barn_id)
    if q:
        conditions.append(
            f"(d.device_code ILIKE ${len(params)+1} "
            f" OR d.name ILIKE ${len(params)+1})"
        )
        params.append(f"%{q}%")
    where = " AND ".join(conditions)
    try:
        rows = await db.fetch(
            f"""
            SELECT DISTINCT ON (d.device_code)
                d.device_code,
                d.name,
                d.barn_id,
                sl.value   AS last_temp,
                sl.unit    AS unit,
                sl.time    AS last_time
            FROM sensor_latest sl
            JOIN devices d      ON d.id = sl.device_id
            LEFT JOIN device_types dt ON dt.id = d.device_type_id
            WHERE {where}
            ORDER BY d.device_code, sl.time DESC
            """,
            *params,
        )
    except Exception as e:
        logger.error(f"brooder list_available_sensors failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    out = []
    for r in rows:
        d = dict(r)
        if d.get("last_time"):
            d["last_time"] = d["last_time"].isoformat()
        d["no_data"] = False
        out.append(d)

    # ── Unpublished dual_sht40 probes (pre-installation pairing) ──
    conds2 = [
        "dt.code = 'dual_sht40'",
        """NOT EXISTS (SELECT 1 FROM sensor_latest sl
                        WHERE sl.device_id = d.id
                          AND sl.sensor_type = 'temperature')""",
    ]
    params2 = []
    if barn_id and barn_id != "all":
        conds2.append(f"d.barn_id = ${len(params2)+1}")
        params2.append(barn_id)
    if q:
        conds2.append(
            f"(d.device_code ILIKE ${len(params2)+1} "
            f" OR d.name ILIKE ${len(params2)+1})"
        )
        params2.append(f"%{q}%")
    try:
        rows2 = await db.fetch(
            f"""
            SELECT d.device_code, d.name, d.barn_id,
                   NULL AS last_temp, NULL AS unit, NULL AS last_time
            FROM devices d
            JOIN device_types dt ON dt.id = d.device_type_id
            WHERE {" AND ".join(conds2)}
            ORDER BY d.device_code
            """,
            *params2,
        )
    except Exception as e:
        # Non-fatal — the readings-based list is still useful
        logger.error(f"brooder list_available_sensors (no-data) failed: {e}")
        rows2 = []
    for r in rows2:
        d = dict(r)
        d["no_data"] = True
        out.append(d)

    out.sort(key=lambda x: x["device_code"])
    return {"sensors": out, "count": len(out)}


class ZoneSensorHeaterAssign(BaseModel):
    """Pydantic for POST /zone-sensors/{id}/heater (Phase C).

    Frontend (api.js:assignSensorToHeater → brooder-detail.js:1311) sends
    `heater_id` as either an int (assign) or null/"" (detach → zone-only).

    Validation:
      - Optional[int] = None accepts both JSON `null` and missing key.
      - Frontend `""` (empty string from "— zone only —" dropdown) is
        converted to None in a pre-validator so Pydantic doesn't 422.
    """
    heater_id: Optional[int] = Field(
        None,
        description="Target heater id. null/empty detaches (sensor → zone-only).",
    )
    # 2026-09-28: optional is_shared override. Default None → server
    # auto-flips based on heater_id (NULL→TRUE, non-NULL→FALSE). Callers
    # who know what they're doing can pass an explicit bool; conflict with
    # heater_id invariant is rejected with HTTP 400.
    is_shared: Optional[bool] = Field(
        None,
        description=(
            "Override is_shared. None=auto-flip from heater_id. Setting "
            "is_shared=FALSE with heater_id=NULL is rejected — controller "
            "would exclude this sensor from Tier-1 UNION (PID stuck bug)."
        ),
    )

    @field_validator("heater_id", mode="before")
    @classmethod
    def _empty_str_to_none(cls, v):
        # Frontend's `<option value="">— zone only —</option>` posts "".
        # Pydantic would reject "" against int — coerce to None.
        if v == "" or v is None:
            return None
        return v

    @model_validator(mode="after")
    def _check_pool_invariant(self):
        # Enforce the (heater_id IS NULL ↔ is_shared=TRUE) invariant
        # declared by HeaterController Tier-1 query. Setting heater_id=NULL
        # + is_shared=FALSE creates a row that no controller matches → PID
        # has no input → "stuck" bug 2026-09-27. Conversely is_shared=TRUE
        # + heater_id=X is semantically invalid (a heater-bound sensor can
        # only feed that heater).
        if self.heater_id is None and self.is_shared is False:
            raise ValueError(
                "Cannot set is_shared=FALSE with heater_id=null — zone-pool "
                "sensors must be is_shared=TRUE so HeaterController Tier-1 "
                "query matches them. Omit is_shared or set TRUE."
            )
        if self.heater_id is not None and self.is_shared is True:
            raise ValueError(
                "Cannot set is_shared=TRUE with heater_id=" + str(self.heater_id)
                + " — per-heater sensors are per-heater only (is_shared=FALSE)."
            )
        return self


@router.post("/zone-sensors/{sensor_id}/heater")
async def assign_sensor_to_heater(sensor_id: int, req: ZoneSensorHeaterAssign):
    """Phase C: bind/unbind a zone-sensor to a specific heater.

    Used by brooder-detail.js sensor dropdown — bind to a heater for
    per-heater PID weighting, or detach (heater_id=null) for zone-pool
    only (legacy behaviour).

    2026-09-28: auto-flips is_shared to follow the zone-pool invariant:
      heater_id=NULL  → is_shared=TRUE   (zone-pool)
      heater_id=<int> → is_shared=FALSE  (per-heater)
    The model_validator on ZoneSensorHeaterAssign already rejects
    explicit conflicts (e.g. heater_id=null + is_shared=FALSE), so by
    the time we reach here is_shared is either None (auto-flip) or
    consistent with the heater_id value.

    No in-memory cache invalidation needed:
      - HeaterController._compute_pid_input (brooder_service.py:3653)
        queries brooder_zone_sensors directly each PID tick (5s).
      - ZoneController._publish_zone_temps (brooder_service.py:2634)
        queries directly each 20s cycle.
    Both pick up the new binding on the next tick.

    Path: POST /api/brooder/zone-sensors/{sensor_id}/heater
    Body: {"heater_id": <int|null>, "is_shared"?: <bool>}
    """
    # 1. Sensor must exist
    sensor = await db.fetchrow(
        "SELECT id, zone_id, sensor_device_code FROM brooder_zone_sensors WHERE id = $1",
        sensor_id,
    )
    if not sensor:
        raise HTTPException(
            status_code=404,
            detail=f"Zone-sensor id={sensor_id} not found",
        )

    # 2. If heater_id given, must exist + same zone
    if req.heater_id is not None:
        heater = await db.fetchrow(
            "SELECT id, zone_id, device_code, channel FROM brooder_heaters "
            "WHERE id = $1 AND is_active = TRUE",
            req.heater_id,
        )
        if not heater:
            raise HTTPException(
                status_code=404,
                detail=f"Heater {req.heater_id} not found",
            )
        if heater["zone_id"] != sensor["zone_id"]:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Heater {req.heater_id} (zone={heater['zone_id']}) and "
                    f"sensor {sensor_id} (zone={sensor['zone_id']}) "
                    f"are in different zones — must match"
                ),
            )

    # 3. Compute effective is_shared (auto-flip rule)
    #    - If user explicitly sent is_shared (truthy OR False) → use it
    #      (already invariant-checked by Pydantic)
    #    - Else → derive from new heater_id (NULL → TRUE, non-NULL → FALSE)
    eff_is_shared = req.is_shared
    if eff_is_shared is None:
        eff_is_shared = (req.heater_id is None)

    # 4. Apply UPDATE
    try:
        await db.execute(
            "UPDATE brooder_zone_sensors "
            "SET heater_id = $1, is_shared = $2, updated_at = NOW() "
            "WHERE id = $3",
            req.heater_id, eff_is_shared, sensor_id,
        )
    except Exception as e:
        logger.error(
            f"assign_sensor_to_heater sensor={sensor_id} heater={req.heater_id}: {e}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=str(e))

    action = "assign" if req.heater_id is not None else "detach"
    logger.info(
        f"Zone-sensor {sensor_id} ({sensor['sensor_device_code']}) "
        f"→ heater {req.heater_id} ({action}, is_shared={eff_is_shared})"
    )
    return {
        "ok": True,
        "sensor_id": sensor_id,
        "zone_id": sensor["zone_id"],
        "heater_id": req.heater_id,
        "is_shared": eff_is_shared,
        "action": action,
    }


@router.get("/sensors/{device_code}/sub-sensors")
async def list_device_sub_sensors(device_code: str):
    """List sub-sensor rows for a device (dual-SHT40 picker).

    Returns one row per (sensor_type, sub_sensor) tuple that has at least
    one recent reading in sensor_latest. Used by brooder-detail.js to render
    the A/B sub-sensor picker in the "+ Thêm sensor" form when the operator
    picks a multi-probe device (e.g. esp32_dual_sht40).

    The picker hides when the device has ≤1 temperature sub-sensor — most
    devices only publish a single temperature reading (sub_sensor IS NULL
    in sensor_latest), so they show just the device dropdown without probe
    choice.

    Path: GET /api/brooder/sensors/{device_code}/sub-sensors
    Returns:
      {
        "device_code": str,
        "sub_sensors": [
          {"sensor_type": "temperature", "sub_sensor": "a",
           "value": 26.5, "unit": "C", "time": "2026-09-27T..."},
          {"sensor_type": "temperature", "sub_sensor": "b", ...},
          ...
        ],
        "count": int
      }

    Errors:
      - 404 if device_code not in `devices` table.
    """
    # 1. Verify device exists (avoids leaking arbitrary device_code strings
    #    through SQL — also gives a clean 404 vs empty list).
    device = await db.fetchrow(
        "SELECT id, name FROM devices WHERE device_code = $1",
        device_code,
    )
    if not device:
        raise HTTPException(
            status_code=404,
            detail=f"Device {device_code} not found",
        )

    # 2. Pull all sensor_latest rows for this device, ordered so the UI
    #    picker renders temperature probes first, then A/B order.
    try:
        rows = await db.fetch(
            """
            SELECT sensor_type, sub_sensor, value, unit, time
            FROM sensor_latest
            WHERE device_id = $1
            ORDER BY
                CASE sensor_type WHEN 'temperature' THEN 0 ELSE 1 END,
                COALESCE(sub_sensor, 'a'),
                sensor_type
            """,
            device["id"],
        )
    except Exception as e:
        logger.error(
            f"brooder list_device_sub_sensors {device_code}: {e}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=str(e))

    # 3. Serialize timestamps to ISO 8601 (asyncpg returns aware datetime).
    out = []
    for r in rows:
        d = dict(r)
        if d.get("time"):
            d["time"] = d["time"].isoformat()
        out.append(d)

    return {
        "device_code": device_code,
        "sub_sensors": out,
        "count": len(out),
    }


# ============================================================
# ZONE ENDPOINTS (Phase B — Brooder Zone Refactor)
#
# These endpoints expose the zone model created by migration scripts
# 065-067. Zone is the new unit of thermal control: 1 PID + N heaters
# (across N ESP32 nodes) + M reference sensors.
#
# Legacy `/api/brooder/nodes/{code}/...` endpoints above remain live
# for backward compatibility — when a node is in a zone, the legacy
# endpoints delegate to the zone handler.
# ============================================================


# ── Pydantic models for zone requests ────────────────────────

class ZoneCreate(BaseModel):
    barn_id: Optional[str] = Field(None, max_length=50)
    name: str = Field(..., min_length=1, max_length=100)
    # None = no override at creation. Value must sit in the operator band.
    manual_setpoint: Optional[float] = Field(
        None, ge=MANUAL_SP_MIN_C, le=MANUAL_SP_MAX_C)
    fallback_delta_c: float = Field(0.0, ge=-5.0, le=5.0)
    max_total_w: Optional[float] = Field(None, gt=0)
    enabled: bool = True
    notes: Optional[str] = None


class ZoneUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    # None here means "field omitted" (update skips it), NOT "clear
    # override" — clearing goes through POST /zones/{id}/setpoint.
    manual_setpoint: Optional[float] = Field(
        None, ge=MANUAL_SP_MIN_C, le=MANUAL_SP_MAX_C)
    fallback_delta_c: Optional[float] = Field(None, ge=-5.0, le=5.0)
    max_total_w: Optional[float] = None
    enabled: Optional[bool] = None
    is_active: Optional[bool] = None
    notes: Optional[str] = None


class HeaterCreate(BaseModel):
    device_code: str = Field(..., min_length=1, max_length=64)
    channel: int = Field(..., ge=1, le=2)
    label: Optional[str] = Field(None, max_length=100)
    max_power_w: float = Field(1500.0, gt=0, le=10000.0)
    enabled: bool = True


class HeaterUpdate(BaseModel):
    label: Optional[str] = Field(None, max_length=100)
    max_power_w: Optional[float] = Field(None, gt=0, le=10000.0)
    enabled: Optional[bool] = None


class ZoneSensorAttach(BaseModel):
    """Pydantic for /zones/{id}/sensors POST."""
    sensor_device_code: str = Field(..., min_length=1, max_length=64)
    # 2026-09-27: sub_sensor defaults to 'a' (legacy single-sub devices).
    # Dual-SHT40 devices expose subs 'a' and 'b'; without this field the
    # INSERT would silently fall through to the DEFAULT 'a' and admin
    # couldn't track the 2nd channel separately.
    sub_sensor: str = Field('a', pattern='^(a|b)$')
    weight: float = Field(1.0, ge=0.0, le=10.0)
    label: Optional[str] = Field(None, max_length=100)
    # 2026-09-27: heater_id lets the wizard bind a sensor to one specific
    # heater; omit it (or set None) for zone-pool sensors. is_shared is the
    # flag HeaterController Tier-1 checks; defaulting it server-side from
    # heater_id avoids the "sensor attached but PID has no input" trap that
    # bit zone 49 on 2026-09-27 (heater_id=NULL,is_shared=FALSE → match
    # branch `(is_shared=TRUE AND heater_id IS NULL)` excluded sensor and
    # zone_pid stayed at zero input). Callers may override is_shared
    # explicitly when they know what they're doing.
    heater_id: Optional[int] = None
    is_shared: Optional[bool] = None

    @model_validator(mode="after")
    def _default_is_shared(self):
        # Mirror HeaterController Tier-1 semantics: heater_id=NULL + is_shared
        # unset → zone-pool (TRUE); heater_id set → per-heater (FALSE). This
        # keeps new inserts consistent with the 083 backfill contract so
        # zone_pool sensors always reach the Tier-1 UNION.
        if self.is_shared is None:
            self.is_shared = self.heater_id is None
        return self


class ZoneSensorPatch(BaseModel):
    """Pydantic for /zones/{id}/sensors/{code} PUT.

    2026-09-28: extended to accept heater_id + is_shared with the same
    invariant as ZoneSensorHeaterAssign — the endpoint handler does the
    auto-flip (heater_id=NULL → is_shared=TRUE) since only the handler
    can read the current DB row to evaluate explicit-vs-implicit edits.

    Note: most callers (frontend) go through POST /zone-sensors/{id}/heater
    which is the dedicated Phase C endpoint. ZoneSensorPatch is the
    catch-all admin/legacy endpoint.
    """
    weight: Optional[float] = Field(None, ge=0.0, le=10.0)
    label: Optional[str] = Field(None, max_length=100)
    heater_id: Optional[int] = Field(
        None,
        description=(
            "Reassign sensor to a heater (per-heater). None detaches to "
            "zone-pool. Frontend's `null` is preserved as NULL; do NOT "
            "default to 0 — that would silently bind sensor to a phantom "
            "heater 0 row."
        ),
    )
    is_shared: Optional[bool] = Field(
        None,
        description=(
            "Override is_shared. None=auto-flip from new heater_id; True/"
            "False forces explicit value (handler validates invariant)."
        ),
    )

    @model_validator(mode="after")
    def _check_pool_invariant(self):
        # Same invariant as ZoneSensorHeaterAssign._check_pool_invariant.
        # Catches explicit `(heater_id=null, is_shared=FALSE)` / `(heater_id=X,
        # is_shared=TRUE)` payloads before they hit the DB and re-trigger the
        # 2026-09-27 PID-stuck bug.
        if self.heater_id is None and self.is_shared is False:
            raise ValueError(
                "Cannot set is_shared=FALSE with heater_id=null — zone-pool "
                "sensors must be is_shared=TRUE so HeaterController Tier-1 "
                "query matches them. Omit is_shared or set TRUE."
            )
        if self.heater_id is not None and self.is_shared is True:
            raise ValueError(
                "Cannot set is_shared=TRUE with heater_id=" + str(self.heater_id)
                + " — per-heater sensors are per-heater only (is_shared=FALSE)."
            )
        return self


class MemberAttach(BaseModel):
    """Pydantic for /zones/{id}/members POST."""
    device_code: str = Field(..., min_length=1, max_length=64)
    role: str = Field("member", pattern="^(member|lead)$")


# ── Helper: ensure zone exists + is active ──────────────────

async def _get_zone_or_404(zone_id: int) -> dict:
    row = await db.fetchrow(
        "SELECT * FROM brooder_zones WHERE id = $1 AND is_active = TRUE",
        zone_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
    return dict(row)


# ── ZONES: list / create / get / update / delete ────────────

@router.get("/zones")
async def list_zones():
    """List all active zones with live overlay (PID state + member count)."""
    rows = await db.fetch("""
        SELECT z.id, z.barn_id, b.name AS barn_name, z.name, z.manual_setpoint,
               z.fallback_delta_c, z.enabled, z.is_active, z.max_total_w,
               z.thermal_enabled, z.created_at, z.updated_at, z.notes
        FROM brooder_zones z
        LEFT JOIN barns b ON b.id = z.barn_id
        WHERE z.is_active = TRUE
        ORDER BY z.id
    """)
    out = []
    for r in rows:
        d = dict(r)
        # ISO-fy timestamps
        for ts in ("created_at", "updated_at"):
            if d.get(ts):
                d[ts] = d[ts].isoformat()
        # Live overlay from ZoneController
        z = zone_controller.zones.get(d["id"])
        if z is not None:
            d.update({
                "online":             z.is_online(),
                "mode":               z.mode,
                "effective_setpoint": z.current_setpoint(),
                "last_zone_temp":     z.last_zone_temp,
                "last_zone_temp_at":  (z.last_zone_temp_at.isoformat()
                                       if z.last_zone_temp_at else None),
                "zone_sensors_count": z.zone_sensors_count,
                # Zone.pid_source was removed in heater-first refactor (Sept 21)
                # — Zone is no longer a control unit, so the field is now per-
                # heater (see BrooderNode.pid_source / Members table column).
                # Use getattr so HEAD still tolerates zones loaded from older
                # processes that may have the legacy attribute.
                "pid_source":         getattr(z, 'pid_source', None),
                # Zone.last_power_total_pct also removed in heater-first
                # refactor — per-heater power lives on the Heater objects.
                # Sum them on demand as a fallback when Zone hasn't been
                # updated yet. Read from heater_controller first (live),
                # fall back to zone.heaters (stale DB snapshot).
                "last_power_total_pct": (getattr(z, 'last_power_total_pct', None)
                                          or sum(
                                              (heater_controller.heaters.get(hid).last_power_pct
                                               if heater_controller.heaters.get(hid) else h.last_power_pct)
                                              or 0
                                              for hid, h in z.heaters.items())),
                "member_count":       len(z.member_device_codes),
                "heater_count":       len([h for h in z.heaters.values() if h.enabled]),
                "last_seen_seconds":  _max_member_last_seen(z),
            })
        out.append(d)
    return {"zones": out, "count": len(out)}


def _zone_overlay(row: dict) -> None:
    """Apply the live ZoneController overlay onto a zone dict, in place.

    Shared by GET /zones/{id} and GET /zones/{id}/dashboard so the two
    can never drift. No-op when the zone isn't loaded in memory.
    """
    z = zone_controller.zones.get(row["id"])
    if z is None:
        return
    row["effective_setpoint"] = z.current_setpoint()
    row["mode"]               = z.mode
    row["online"]             = z.is_online()
    row["last_zone_temp"]     = z.last_zone_temp
    row["last_zone_temp_at"]  = (z.last_zone_temp_at.isoformat()
                                   if z.last_zone_temp_at else None)
    row["zone_sensors_count"] = z.zone_sensors_count
    # See list_zones() — Zone.pid_source removed in heater-first refactor;
    # Zone is no longer a control unit, pid_source lives per-heater now.
    row["pid_source"]         = getattr(z, 'pid_source', None)
    # Sum per-heater power when Zone hasn't tracked aggregate itself.
    # Read from heater_controller first (live), fall back to zone.heaters
    # (only populated from DB at zone load time — stale after that).
    row["last_power_total_pct"] = (getattr(z, 'last_power_total_pct', None)
                                   or sum(
                                       (heater_controller.heaters.get(hid).last_power_pct
                                        if heater_controller.heaters.get(hid) else h.last_power_pct)
                                       or 0
                                       for hid, h in z.heaters.items()))


@router.get("/zones/{zone_id}")
async def get_zone(zone_id: int):
    """Full zone state: members + heaters + sensors + setpoint + zone_temp."""
    row = await _get_zone_or_404(zone_id)
    for ts in ("created_at", "updated_at"):
        if row.get(ts):
            row[ts] = row[ts].isoformat()
    _zone_overlay(row)
    # Barn name for display
    if row.get("barn_id"):
        barn = await db.fetchrow(
            "SELECT name FROM barns WHERE id = $1", row["barn_id"]
        )
        row["barn_name"] = barn["name"] if barn else None
    return row


def _controller_owner(zone: dict, boost: dict, standby: dict,
                      estop: dict, test: dict, manifest: dict,
                      wean: Optional[dict] = None) -> str:
    """Who actually dispatches power for this zone RIGHT NOW.

    Mirrors the server-side priority chain (S4/S2/S3/140):
    emergency_stop > boost > standby > test_mode > WEAN > THERMAL >
    MANIFEST > PLUS TIME (default). PLUS TIME is the residual label — the
    legacy PID branch always runs unless something above it owns the zone.

    Pure function of the state payloads; the FE renders exactly one badge
    from its return value instead of re-implementing the chain.
    """
    if estop and estop.get("emergency_stop"):
        return "ESTOP"
    if boost and boost.get("boost_active"):
        return "BOOST"
    if standby and standby.get("standby_active"):
        return "STANDBY"
    if test and test.get("test_mode_active"):
        return "TEST"
    if wean and wean.get("wean_active"):
        return "WEAN"
    if zone and zone.get("thermal_enabled"):
        return "THERMAL"
    if manifest and manifest.get("manifest_active"):
        return "MANIFEST"
    return "PLUS_TIME"


@router.get("/zones/{zone_id}/dashboard")
async def zone_dashboard(zone_id: int):
    """S5 aggregate payload — one request replaces the 10-call poll storm.

    Composes ONLY in-memory getters + the two light DB reads the split
    endpoints already did (heaters LATERAL join, manifest anchor row) —
    no new SQL. Deliberately EXCLUDED: plus_time status (always true —
    theater), members/available (wizard-only), sensors/history/telemetry
    (low-frequency, polled on their own cadence).
    """
    row = await _get_zone_or_404(zone_id)
    for ts in ("created_at", "updated_at"):
        if row.get(ts):
            row[ts] = row[ts].isoformat()
    _zone_overlay(row)
    if row.get("barn_id"):
        barn = await db.fetchrow(
            "SELECT name FROM barns WHERE id = $1", row["barn_id"]
        )
        row["barn_name"] = barn["name"] if barn else None

    # Members: same in-memory source as GET /members (node.to_dict already
    # carries mode/online/pid_source — no DB hit).
    members = []
    z = zone_controller.zones.get(zone_id)
    if z:
        for code, node in z.member_nodes.items():
            d = node.to_dict()
            d["role"] = "member"  # role lookup would need extra query
            members.append(d)

    heaters = await _zone_heaters_payload(zone_id)

    boost = heater_controller.get_boost_state(zone_id)
    standby = heater_controller.get_standby_state(zone_id)
    estop = heater_controller.get_emergency_stop_state(zone_id)
    test_mode = heater_controller.get_test_mode_state(zone_id)
    wean = heater_controller.get_wean_state(zone_id)
    manifest = await heater_controller.get_manifest_state(zone_id)
    thermal = _thermal_state(zone_id)

    return {
        "zone": row,
        "members": members,
        "heaters": heaters["heaters"],
        "boost": boost,
        "standby": standby,
        "emergency_stop": estop,
        "test_mode": test_mode,
        "wean": wean,
        "manifest": manifest,
        "thermal": thermal,
        "controller_owner": _controller_owner(
            row, boost, standby, estop, test_mode, manifest, wean),
    }


@router.post("/zones")
async def create_zone(req: ZoneCreate):
    """Create a new zone (no members yet — add via /members endpoint)."""
    # Validate barn
    if req.barn_id is not None:
        barn = await db.fetchrow("SELECT id FROM barns WHERE id = $1", req.barn_id)
        if not barn:
            raise HTTPException(
                status_code=400, detail=f"barn_id {req.barn_id} does not exist"
            )
    try:
        row = await db.fetchrow(
            """
            INSERT INTO brooder_zones
                (barn_id, name, manual_setpoint, fallback_delta_c,
                 max_total_w, enabled, is_active, notes)
            VALUES ($1, $2, $3, $4, $5, $6, TRUE, $7)
            RETURNING id
            """,
            req.barn_id, req.name, req.manual_setpoint, req.fallback_delta_c,
            req.max_total_w, req.enabled, req.notes,
        )
    except Exception as e:
        # Likely (barn_id, name) collision on active zones
        if "uq_brooder_zones_barn_name" in str(e):
            raise HTTPException(
                status_code=409,
                detail=f"Zone '{req.name}' already exists in this barn",
            )
        logger.error(f"brooder create_zone failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    new_id = row["id"]
    await zone_controller._load_zones()
    return await get_zone(new_id)


@router.put("/zones/{zone_id}")
async def update_zone(zone_id: int, req: ZoneUpdate):
    await _get_zone_or_404(zone_id)
    sets, vals = [], []
    if req.name is not None:
        sets.append(f"name = ${len(vals)+1}")
        vals.append(req.name)
    if req.manual_setpoint is not None:
        sets.append(f"manual_setpoint = ${len(vals)+1}")
        vals.append(req.manual_setpoint)
    if req.fallback_delta_c is not None:
        sets.append(f"fallback_delta_c = ${len(vals)+1}")
        vals.append(req.fallback_delta_c)
    if req.max_total_w is not None:
        sets.append(f"max_total_w = ${len(vals)+1}")
        vals.append(req.max_total_w)
    if req.enabled is not None:
        sets.append(f"enabled = ${len(vals)+1}")
        vals.append(req.enabled)
    if req.notes is not None:
        sets.append(f"notes = ${len(vals)+1}")
        vals.append(req.notes)
    if not sets:
        raise HTTPException(status_code=400, detail="No fields to update")
    sets.append("updated_at = NOW()")
    vals.append(zone_id)
    sql = f"UPDATE brooder_zones SET {', '.join(sets)} WHERE id = ${len(vals)}"
    try:
        await db.execute(sql, *vals)
    except Exception as e:
        logger.error(f"brooder update_zone {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    await zone_controller._load_zones()
    return await get_zone(zone_id)


@router.delete("/zones/{zone_id}")
async def delete_zone(zone_id: int, hard: bool = Query(False)):
    """Soft-delete by default. hard=True removes all rows (cascade)."""
    await _get_zone_or_404(zone_id)
    try:
        if hard:
            await db.execute("DELETE FROM brooder_zones WHERE id = $1", zone_id)
        else:
            await db.execute(
                """UPDATE brooder_zones
                   SET is_active = FALSE, enabled = FALSE, updated_at = NOW()
                   WHERE id = $1""",
                zone_id,
            )
    except Exception as e:
        logger.error(f"brooder delete_zone {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    await zone_controller._load_zones()
    return {"ok": True, "zone_id": zone_id, "hard": hard}


# ── HEATERS: list / create / update / delete ───────────────

async def _zone_heaters_payload(zone_id: int) -> dict:
    """Heaters of a zone with latest-reason + live power overlay.

    Shared by GET /zones/{id}/heaters and GET /zones/{id}/dashboard.
    Does NOT check zone existence (callers already did).
    """
    try:
        rows = await db.fetch(
            """
            SELECT id, h.zone_id, h.device_code, h.channel, h.label, h.max_power_w,
                   h.enabled, h.is_active, h.created_at, h.updated_at,
                   -- "Server's reason" — latest audit row per heater. NULL
                   -- when no history yet (brand-new heater). LEFT JOIN LATERAL
                   -- uses idx_bph_heater_time(heater_id, created_at DESC).
                   hist.source      AS last_reason_source,
                   hist.note        AS last_reason_note,
                   hist.setpoint_c  AS last_reason_setpoint_c,
                   hist.pid_input_c AS last_reason_pid_input_c,
                   hist.created_at  AS last_reason_at
            FROM brooder_heaters h
            LEFT JOIN LATERAL (
                SELECT source, note, setpoint_c, pid_input_c, created_at
                FROM brooder_power_history
                WHERE heater_id = h.id
                ORDER BY created_at DESC
                LIMIT 1
            ) hist ON TRUE
            WHERE h.zone_id = $1 AND h.is_active = TRUE
            ORDER BY h.device_code, h.channel
            """,
            zone_id,
        )
    except Exception as e:
        logger.error(f"brooder list_heaters {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    # Live overlay (last published power). After the heater-first refactor
    # (2026-09-21) the PID writes last_power_pct / last_published_at onto
    # the Heater objects owned by `heater_controller.heaters`. The legacy
    # copy in `zone_controller.zones[zone_id].heaters` is stale (only
    # populated from DB at zone load time). Read from heater_controller
    # first; fall back to zone.heaters for any rows the heater controller
    # hasn't picked up yet (e.g. a brand-new row before the next 60s
    # _load_heaters tick).
    hctl_live = heater_controller.heaters
    z = zone_controller.zones.get(zone_id)
    zone_live = z.heaters if z else {}
    out = []
    for r in rows:
        d = dict(r)
        for ts in ("created_at", "updated_at", "last_reason_at"):
            if d.get(ts):
                d[ts] = d[ts].isoformat()
        h = hctl_live.get(d["id"]) or zone_live.get(d["id"])
        if h:
            d["last_power_pct"]    = h.last_power_pct
            d["last_published_at"] = (h.last_published_at.isoformat()
                                       if h.last_published_at else None)
        out.append(d)
    return {"zone_id": zone_id, "heaters": out, "count": len(out)}


@router.get("/zones/{zone_id}/heaters")
async def list_zone_heaters(zone_id: int):
    await _get_zone_or_404(zone_id)
    return await _zone_heaters_payload(zone_id)


@router.get("/zones/{zone_id}/heaters/power")
async def zone_heaters_latest_power(zone_id: int):
    """Current latest_power for every heater in the zone.

    Joins brooder_heater_latest_power so the dashboard can poll current
    % without hitting the hypertable.
    """
    await _get_zone_or_404(zone_id)
    try:
        rows = await db.fetch(
            """
            SELECT h.id, h.device_code, h.channel, h.label,
                   h.enabled,
                   COALESCE(lp.last_power_pct, 0)      AS last_power_pct,
                   lp.last_setpoint                    AS last_setpoint,
                   lp.last_published_at                AS last_published_at,
                   lp.source                           AS source
            FROM brooder_heaters h
            LEFT JOIN brooder_heater_latest_power lp ON lp.heater_id = h.id
            WHERE h.zone_id = $1 AND h.is_active = TRUE
            ORDER BY h.device_code, h.channel
            """,
            zone_id,
        )
    except Exception as e:
        logger.error(f"brooder zone_heaters_power {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    out = []
    for r in rows:
        d = dict(r)
        if d.get("last_published_at"):
            d["last_published_at"] = d["last_published_at"].isoformat()
        out.append(d)
    return {"zone_id": zone_id, "heaters": out}


@router.post("/zones/{zone_id}/heaters")
async def add_zone_heater(zone_id: int, req: HeaterCreate):
    await _get_zone_or_404(zone_id)
    # Validate device exists
    dev = await db.fetchrow(
        "SELECT device_code FROM brooder_nodes WHERE device_code = $1 "
        "AND is_active = TRUE",
        req.device_code,
    )
    if not dev:
        raise HTTPException(
            status_code=400,
            detail=f"Brooder device {req.device_code} not registered",
        )
    try:
        row = await db.fetchrow(
            """
            INSERT INTO brooder_heaters
                (zone_id, device_code, channel, label, max_power_w,
                 enabled, is_active)
            VALUES ($1, $2, $3, $4, $5, $6, TRUE)
            RETURNING *
            """,
            zone_id, req.device_code, req.channel, req.label,
            req.max_power_w, req.enabled,
        )
    except Exception as e:
        if "uq_heater_active_channel" in str(e):
            raise HTTPException(
                status_code=409,
                detail=f"Heater for {req.device_code} ch{req.channel} "
                       "is already assigned to another zone",
            )
        logger.error(f"brooder add_heater {zone_id}/{req.device_code} "
                     f"ch{req.channel}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    d = dict(row)
    for ts in ("created_at", "updated_at"):
        if d.get(ts):
            d[ts] = d[ts].isoformat()
    await zone_controller._load_zones()
    return d


@router.put("/heaters/{heater_id}")
async def update_heater(heater_id: int, req: HeaterUpdate):
    row = await db.fetchrow(
        "SELECT id FROM brooder_heaters WHERE id = $1 AND is_active = TRUE",
        heater_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Heater {heater_id} not found")
    sets, vals = [], []
    if req.label is not None:
        sets.append(f"label = ${len(vals)+1}")
        vals.append(req.label)
    if req.max_power_w is not None:
        sets.append(f"max_power_w = ${len(vals)+1}")
        vals.append(req.max_power_w)
    if req.enabled is not None:
        sets.append(f"enabled = ${len(vals)+1}")
        vals.append(req.enabled)
    if not sets:
        raise HTTPException(status_code=400, detail="No fields to update")
    sets.append("updated_at = NOW()")
    vals.append(heater_id)
    sql = f"UPDATE brooder_heaters SET {', '.join(sets)} WHERE id = ${len(vals)}"
    try:
        await db.execute(sql, *vals)
    except Exception as e:
        logger.error(f"brooder update_heater {heater_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    await zone_controller._load_zones()
    return {"ok": True, "heater_id": heater_id}


@router.post("/heaters/{heater_id}/setpoint")
async def set_heater_setpoint(heater_id: int, req: SetpointSet):
    """Set or clear manual setpoint override for a single heater.

    Thin wrapper over heater_controller.set_heater_setpoint (which handles
    validation, audit log, and retained /setpoint republish).
    setpoint=null clears the override (back to day-age auto).
    """
    row = await db.fetchrow(
        "SELECT id FROM brooder_heaters WHERE id = $1 AND is_active = TRUE",
        heater_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Heater {heater_id} not found")
    try:
        state = await heater_controller.set_heater_setpoint(
            heater_id, req.setpoint, req.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"brooder set_heater_setpoint {heater_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return state


@router.post("/heaters/{heater_id}/fallback-delta")
async def set_heater_fallback_delta(heater_id: int, req: FallbackDeltaSet):
    """Update Tier-2 fallback delta for a single heater."""
    row = await db.fetchrow(
        "SELECT id FROM brooder_heaters WHERE id = $1 AND is_active = TRUE",
        heater_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Heater {heater_id} not found")
    try:
        state = await heater_controller.set_heater_fallback_delta(
            heater_id, req.fallback_delta_c,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"brooder set_heater_fallback_delta {heater_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return state


@router.delete("/heaters/{heater_id}")
async def delete_heater(heater_id: int, hard: bool = Query(False)):
    row = await db.fetchrow(
        "SELECT id FROM brooder_heaters WHERE id = $1", heater_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Heater {heater_id} not found")
    try:
        if hard:
            await db.execute("DELETE FROM brooder_heaters WHERE id = $1", heater_id)
        else:
            await db.execute(
                """UPDATE brooder_heaters
                   SET is_active = FALSE, enabled = FALSE, updated_at = NOW()
                   WHERE id = $1""",
                heater_id,
            )
    except Exception as e:
        logger.error(f"brooder delete_heater {heater_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    await zone_controller._load_zones()
    return {"ok": True, "heater_id": heater_id, "hard": hard}


# ── ZONE SENSORS (refactored from /nodes/{code}/zone-sensors) ──

@router.get("/zones/{zone_id}/sensors")
async def list_zone_sensors(zone_id: int):
    await _get_zone_or_404(zone_id)
    try:
        rows = await db.fetch(
            """
            SELECT
                bzs.id,
                bzs.zone_id,
                bzs.sensor_device_code,
                bzs.sub_sensor,
                bzs.heater_id,
                bzs.is_shared,
                bzs.weight,
                bzs.label,
                bzs.created_at,
                bzs.updated_at,
                d.name        AS sensor_name,
                d.barn_id     AS sensor_barn_id,
                sl.value      AS last_value,
                sl.unit       AS last_unit,
                sl.time       AS last_time
            FROM brooder_zone_sensors bzs
            LEFT JOIN devices d
                   ON d.device_code = bzs.sensor_device_code
            LEFT JOIN sensor_latest sl
                   ON sl.device_id = d.id
                  AND sl.sensor_type = 'temperature'
                  -- v1.4.2 (server bug 7): IS NOT DISTINCT FROM so a
                  -- bzs row with sub_sensor IS NULL still matches the
                  -- sensor_latest row whose sub_sensor IS NULL. Without
                  -- this we'd miss shared zone-level sensors (no sub tag).
                  AND sl.sub_sensor IS NOT DISTINCT FROM bzs.sub_sensor
            WHERE bzs.zone_id = $1
            ORDER BY bzs.id
            """,
            zone_id,
        )
    except Exception as e:
        logger.error(f"brooder list_zone_sensors {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    out = []
    for r in rows:
        d = dict(r)
        for ts in ("created_at", "updated_at", "last_time"):
            if d.get(ts):
                d[ts] = d[ts].isoformat()
        out.append(d)
    return {"zone_id": zone_id, "zone_sensors": out, "count": len(out)}


@router.post("/zones/{zone_id}/sensors")
async def add_zone_sensor(zone_id: int, req: ZoneSensorAttach):
    """Attach a reference sensor to this zone (replaces per-node attach)."""
    await _get_zone_or_404(zone_id)
    sensor = await db.fetchrow(
        "SELECT id, name, barn_id FROM devices WHERE device_code = $1",
        req.sensor_device_code,
    )
    if not sensor:
        raise HTTPException(
            status_code=400,
            detail=f"Sensor device {req.sensor_device_code} not found",
        )
    try:
        row = await db.fetchrow(
            """
            INSERT INTO brooder_zone_sensors
                (zone_id, sensor_device_code, sub_sensor, weight, label,
                 brooder_device_code, heater_id, is_shared)
            VALUES ($1, $2, $3, $4, $5, NULL, $6, $7)
            RETURNING *
            """,
            zone_id, req.sensor_device_code, req.sub_sensor,
            req.weight, req.label,
            req.heater_id, req.is_shared,
        )
    except Exception as e:
        # UNIQUE (zone_id, sensor_device_code) — could conflict if legacy
        # row already exists with same sensor (different zone_id). Treat
        # conflict as "already attached to this zone".
        if "uq_brooder_sensor" in str(e) or "unique" in str(e).lower():
            raise HTTPException(
                status_code=409,
                detail=f"Sensor {req.sensor_device_code} already linked "
                       "to a zone or node",
            )
        logger.error(f"brooder add_zone_sensor {zone_id}/{req.sensor_device_code}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    out = dict(row)
    for ts in ("created_at", "updated_at"):
        if out.get(ts):
            out[ts] = out[ts].isoformat()
    out["sensor_name"] = sensor["name"]
    out["sensor_barn_id"] = sensor["barn_id"]
    return out


@router.put("/zones/{zone_id}/sensors/{sensor_code}")
async def update_zone_sensor(zone_id: int, sensor_code: str, req: ZoneSensorPatch):
    """Update weight / label / heater_id / is_shared of a zone sensor.

    2026-09-28: extended with heater_id + is_shared auto-flip rule.
    The Pydantic validator on ZoneSensorPatch already rejects explicit
    conflicts (heater_id=null + is_shared=FALSE). Here we apply the
    auto-flip when heater_id is set but is_shared was left None:

        heater_id=<int> → is_shared=FALSE  (per-heater)
        heater_id=null  → is_shared=TRUE   (zone-pool)
    """
    await _get_zone_or_404(zone_id)
    sets, vals = [], []
    if req.weight is not None:
        sets.append(f"weight = ${len(vals)+1}")
        vals.append(req.weight)
    if req.label is not None:
        sets.append(f"label = ${len(vals)+1}")
        vals.append(req.label)
    if "heater_id" in req.model_fields_set:
        eff_is_shared = req.is_shared
        if eff_is_shared is None:
            eff_is_shared = (req.heater_id is None)
        sets.append(f"heater_id = ${len(vals)+1}")
        vals.append(req.heater_id)
        sets.append(f"is_shared = ${len(vals)+1}")
        vals.append(eff_is_shared)
    elif req.is_shared is not None:
        sets.append(f"is_shared = ${len(vals)+1}")
        vals.append(req.is_shared)
    if not sets:
        raise HTTPException(status_code=400, detail="No fields to update")
    sets.append("updated_at = NOW()")
    vals.extend([zone_id, sensor_code])
    sql = (
        f"UPDATE brooder_zone_sensors SET {', '.join(sets)} "
        f"WHERE zone_id = ${len(vals)-1} "
        f"  AND sensor_device_code = ${len(vals)}"
    )
    try:
        await db.execute(sql, *vals)
    except Exception as e:
        logger.error(f"brooder update_zone_sensor {zone_id}/{sensor_code}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True, "zone_id": zone_id, "sensor": sensor_code}


@router.delete("/zones/{zone_id}/sensors/{sensor_code}")
async def remove_zone_sensor(zone_id: int, sensor_code: str,
                             sub_sensor: Optional[str] = Query(
                                 None,
                                 description=(
                                     "Sub-sensor tag ('a' | 'b'). If omitted, "
                                     "ALL rows for (zone_id, sensor_code) are "
                                     "deleted — preserved for backward compat "
                                     "but logs a WARN. New callers MUST pass this."
                                 ),
                             )):
    """Detach a (sensor, sub-sensor) from a zone.

    2026-09-27: added `sub_sensor` query param to fix mass-delete bug.
    Without it, a DELETE for a dual-SHT40 device wiped both sub='a' and
    sub='b' rows at once. New callers MUST pass sub_sensor; if missing,
    we delete all (legacy behaviour) but emit a WARN so operators can
    spot misbehaving clients.
    """
    await _get_zone_or_404(zone_id)
    if sub_sensor is None:
        logger.warning(
            f"DELETE /zones/{zone_id}/sensors/{sensor_code} called WITHOUT "
            f"sub_sensor — will delete ALL subs. Update the caller to pass "
            f"?sub_sensor=a (or b) for safe single-row delete."
        )
    # IS NOT DISTINCT FROM so a None sub_sensor param matches rows where
    # sub_sensor IS NULL (legacy single-probe devices pre-migration 072).
    try:
        if sub_sensor is not None:
            result = await db.execute(
                """
                DELETE FROM brooder_zone_sensors
                WHERE zone_id = $1
                  AND sensor_device_code = $2
                  AND sub_sensor IS NOT DISTINCT FROM $3
                """,
                zone_id, sensor_code, sub_sensor,
            )
        else:
            result = await db.execute(
                """
                DELETE FROM brooder_zone_sensors
                WHERE zone_id = $1 AND sensor_device_code = $2
                """,
                zone_id, sensor_code,
            )
    except Exception as e:
        logger.error(f"brooder remove_zone_sensor {zone_id}/{sensor_code}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    deleted = int(result.split()[1]) if result.startswith("DELETE") else 0
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No zone-sensor link zone {zone_id} → "
                f"{sensor_code}"
                + (f" sub={sub_sensor}" if sub_sensor else "")
            ),
        )
    return {
        "ok": True,
        "zone_id": zone_id,
        "sensor": sensor_code,
        "sub_sensor": sub_sensor,
        "deleted": deleted,
    }


# ── MEMBERS: attach / detach ESP32s from a zone ────────────

@router.get("/zones/{zone_id}/members")
async def list_zone_members(zone_id: int):
    """List ESP32 brooder nodes attached to this zone + live overlay."""
    await _get_zone_or_404(zone_id)
    z = zone_controller.zones.get(zone_id)
    members = []
    if z:
        for code, node in z.member_nodes.items():
            d = node.to_dict()
            d["role"] = "member"  # role lookup would need extra query
            members.append(d)
    return {"zone_id": zone_id, "members": members, "count": len(members)}


@router.post("/zones/{zone_id}/members")
async def add_zone_member(zone_id: int, req: MemberAttach):
    await _get_zone_or_404(zone_id)
    dev = await db.fetchrow(
        "SELECT device_code FROM brooder_nodes WHERE device_code = $1 "
        "AND is_active = TRUE",
        req.device_code,
    )
    if not dev:
        raise HTTPException(
            status_code=400,
            detail=f"Brooder device {req.device_code} not registered",
        )
    try:
        await db.execute(
            """
            INSERT INTO brooder_zone_devices
                (zone_id, brooder_device_code, role)
            VALUES ($1, $2, $3)
            """,
            zone_id, req.device_code, req.role,
        )
    except Exception as e:
        if "uq_bzd" in str(e) or "unique" in str(e).lower():
            raise HTTPException(
                status_code=409,
                detail=f"Device {req.device_code} already in this zone",
            )
        logger.error(f"brooder add_member {zone_id}/{req.device_code}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    await zone_controller._load_zones()
    return {"ok": True, "zone_id": zone_id, "device_code": req.device_code}


@router.delete("/zones/{zone_id}/members/{device_code}")
async def remove_zone_member(zone_id: int, device_code: str):
    await _get_zone_or_404(zone_id)
    try:
        result = await db.execute(
            """DELETE FROM brooder_zone_devices
               WHERE zone_id = $1 AND brooder_device_code = $2""",
            zone_id, device_code,
        )
    except Exception as e:
        logger.error(f"brooder remove_member {zone_id}/{device_code}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    deleted = int(result.split()[1]) if result.startswith("DELETE") else 0
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail=f"Device {device_code} not in zone {zone_id}",
        )
    await zone_controller._load_zones()
    return {"ok": True, "zone_id": zone_id, "device_code": device_code}


@router.get("/zones/{zone_id}/members/available")
async def list_available_zone_members(
    zone_id: int,
    barn_id: Optional[str] = Query(None, max_length=50),
    q: Optional[str] = Query(None, max_length=64),
):
    """Candidate ESP32 brooder nodes to attach to this zone.

    Excludes nodes already in this zone (any role) and filters to active
    brooder_nodes only. Optionally narrows by the zone's barn_id
    (recommended) and free-text search on device_code/name.
    """
    await _get_zone_or_404(zone_id)
    conditions = [
        "bn.is_active = TRUE",
        "bn.device_code NOT IN ("
        "  SELECT brooder_device_code FROM brooder_zone_devices "
        "  WHERE zone_id = $1"
        ")",
    ]
    params: list = [zone_id]
    if barn_id and barn_id != "all":
        conditions.append(f"d.barn_id = ${len(params)+1}")
        params.append(barn_id)
    if q:
        conditions.append(
            f"(d.device_code ILIKE ${len(params)+1} "
            f" OR d.name ILIKE ${len(params)+1})"
        )
        params.append(f"%{q}%")
    where = " AND ".join(conditions)
    try:
        rows = await db.fetch(
            f"""
            SELECT
                d.device_code,
                d.name,
                d.barn_id,
                d.is_online,
                bn.zone_name,
                bn.cycle_id,
                bn.enabled
            FROM brooder_nodes bn
            JOIN devices d ON d.device_code = bn.device_code
            WHERE {where}
            ORDER BY d.device_code
            LIMIT 100
            """,
            *params,
        )
    except Exception as e:
        logger.error(f"brooder list_available_members {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    out = [dict(r) for r in rows]
    return {"zone_id": zone_id, "members": out, "count": len(out)}


# ── ZONE OVERRIDES + AUDIT ──────────────────────────────────

@router.post("/zones/{zone_id}/setpoint")
async def set_zone_setpoint(zone_id: int, req: SetpointSet):
    """Set or clear manual setpoint override for the entire zone."""
    try:
        state = await zone_controller.set_zone_setpoint(
            zone_id, req.setpoint, req.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"brooder set_zone_setpoint {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return state


@router.post("/zones/{zone_id}/fallback-delta")
async def set_zone_fallback_delta(zone_id: int, req: FallbackDeltaSet):
    """Update the zone-wide Tier-2 fallback delta."""
    try:
        state = await zone_controller.set_zone_fallback_delta(
            zone_id, req.fallback_delta_c,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"brooder set_zone_fallback_delta {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return state


@router.post("/zones/{zone_id}/boost")
async def zone_boost(zone_id: int, req: BoostRequest,
                     user: dict = Depends(require_auth)):
    """Manual preheat boost (sấy trấu / pre-chick preheat).

    Forces every enabled heater in the zone to `power_pct` for
    `duration_s` seconds (≤4h since S4), then automatically returns
    control to PID. Bypasses the slew clamp + PID integral (PID keeps
    ticking internally so the transition back is smooth, but its
    published output is the boost value).

    continuous=True → 4h hard backstop + deadman: the frontend must show
    a "Xác nhận" button; POST .../boost/ack resets the deadman clock,
    45′ unacked pushes a reminder, 90′ unacked auto-clears.

    duration_s == 0 cancels an in-flight boost immediately (the next
    telemetry-driven PID tick resumes control within ~5s; the keepalive
    loop snaps to whatever the PID last computed).

    Boost survives a server restart (brooder_zone_override_state).
    Returns the new boost state incl. continuous/ack/deadman fields.
    """
    await _get_zone_or_404(zone_id)
    try:
        state = await heater_controller.activate_boost(
            zone_id=zone_id,
            duration_s=req.duration_s,
            power_pct=req.power_pct,
            continuous=req.continuous,
            activated_by=user.get("username"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"brooder zone_boost {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    # Push the boost to ESP32 immediately so the operator sees power
    # ramp within ~100ms instead of waiting for next telemetry (≤5s).
    # No-op if no enabled heaters in the zone.
    if state.get("boost_active"):
        try:
            await heater_controller._force_boost_publish(zone_id)
        except Exception as e:
            logger.warning(f"brooder zone_boost {zone_id} immediate publish failed: {e}")
    return state


@router.get("/zones/{zone_id}/boost")
async def zone_boost_status(zone_id: int):
    """Read current boost state — used by the frontend countdown timer
    (poll every 1s while boost is active). Includes deadman fields
    (continuous, boost_ack_at, deadman_reminded_at)."""
    return heater_controller.get_boost_state(zone_id)


@router.post("/zones/{zone_id}/boost/ack")
async def zone_boost_ack(zone_id: int, user: dict = Depends(require_auth)):
    """Ack the boost deadman (S4) — resets the 45′/90′ unacked clock.
    Only meaningful while a continuous boost runs; 400 if no boost."""
    try:
        return await heater_controller.ack_boost(
            zone_id, activated_by=user.get("username"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"brooder zone_boost_ack {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class EmergencyStopRequest(BaseModel):
    """Body for POST /zones/{id}/emergency-stop — operator note only."""
    note: Optional[str] = Field(None, max_length=500)


@router.post("/zones/{zone_id}/emergency-stop")
async def zone_emergency_stop(zone_id: int, req: EmergencyStopRequest,
                              user: dict = Depends(require_auth)):
    """🛑 DỪNG NÓNG NGAY — latch every heater in the zone to 0% (S4).

    Above boost/standby/controllers in the dispatch chain; persists
    across restarts; stays latched until /release (which requires admin,
    so a casual click cannot resume full power).

    Firmware caveat shown on the UI: if the SERVER dies while latched,
    the ESP32 60s no-command failsafe drives heaters to 40% — a
    server-side stop cannot outlive the firmware's own failsafe design.
    """
    await _get_zone_or_404(zone_id)
    return await heater_controller.activate_emergency_stop(
        zone_id, note=req.note, activated_by=user.get("username"),
    )


@router.get("/zones/{zone_id}/emergency-stop")
async def zone_emergency_stop_status(zone_id: int):
    return heater_controller.get_emergency_stop_state(zone_id)


@router.post("/zones/{zone_id}/emergency-stop/release")
async def zone_emergency_stop_release(zone_id: int,
                                      user: dict = Depends(require_admin)):
    """Release the emergency-stop latch — ADMIN ONLY.

    Control resumes on the next tick: boost/standby if still valid,
    otherwise the owning controller ramping up from 0% (it was state-
    synced to the dispatched 0 throughout the stop, so no snap)."""
    try:
        return await heater_controller.release_emergency_stop(zone_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"brooder zone_estop_release {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class StandbyRequest(BaseModel):
    """Persistent low-power standby ("chờ gà") request.

    enabled=True activates — overrides all enabled heaters in the zone to
    power_pct until cancelled or boost takes over. Default power_pct=10
    keeps the heater-zone warm enough to prevent equipment freeze /
    condensation but well below the brooding setpoint.

    enabled=False cancels immediately; PID resumes on the next tick.

    Mutual exclusion with boost: activating one cancels the other (boost
    wins on activation). The standby feature is designed for the "before
    chicks arrive" window when the operator wants to hold low heat
    indefinitely.
    """
    enabled: bool = Field(
        True,
        description="True to activate standby, False to cancel.",
    )
    power_pct: int = Field(
        10, ge=1, le=100,
        description="Override power % applied to every enabled heater in the zone.",
    )


@router.post("/zones/{zone_id}/standby")
async def zone_standby(zone_id: int, req: StandbyRequest,
                       user: dict = Depends(require_auth)):
    """Persistent low-power standby mode (chờ gà — opposite of boost).

    Forces every enabled heater in the zone to `power_pct` until cancelled
    (enabled=false) or a boost is activated (which supersedes standby).
    No duration — standby is persistent by design: the operator's intent
    is "hold low heat indefinitely until I tell you otherwise".

    Activating implicitly cancels any active boost; cancelling (enabled=
    false) returns control to PID on the next tick (≤5s) or the 4s
    keepalive loop (whichever fires first).

    Returns the new standby state (zone_id, standby_active, since,
    standby_power_pct). Frontend polls /standby GET every 5s so the
    "ĐANG GIỮ Ở 10%" badge stays in sync if the operator navigates
    away and back, or after a server-driven standby change.
    """
    await _get_zone_or_404(zone_id)
    try:
        state = await heater_controller.activate_standby(
            zone_id=zone_id,
            enabled=req.enabled,
            power_pct=req.power_pct,
            activated_by=user.get("username"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"brooder zone_standby {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    # Push the standby power to ESP32 immediately so the operator sees
    # power drop within ~100ms instead of waiting for next telemetry
    # tick (≤5s) or the 4s keepalive. No-op if no enabled heaters.
    if state.get("standby_active"):
        try:
            await heater_controller._force_standby_publish(zone_id)
        except Exception as e:
            logger.warning(f"brooder zone_standby {zone_id} immediate publish failed: {e}")
    return state


@router.get("/zones/{zone_id}/standby")
async def zone_standby_status(zone_id: int):
    """Read current standby state — used by the frontend badge to stay in
    sync with server-driven changes (e.g., another operator's tab)."""
    return heater_controller.get_standby_state(zone_id)


class TestModeRequest(BaseModel):
    """S2 open-loop test run (2026-12-06) — experiment tool.

    Pins every enabled heater in the zone to power_pct for duration_s
    seconds, BELOW boost/standby but ABOVE manifest/plus-time in the chain.
    Used to measure the zone's thermal response (hold → cooling constant
    k; step 40→90% → gain G and time constant τ) for the feed-forward
    model. The run persists across restarts — a mid-experiment kill
    resumes it rather than corrupting the curve.
    """
    power_pct: int = Field(
        ..., ge=0, le=100,
        description="Fixed power %% applied to every enabled heater.",
    )
    duration_s: int = Field(
        ..., ge=0, le=14400,
        description="60–14400 s to run; 0 cancels the current test.",
    )
    note: Optional[str] = Field(None, max_length=200)


@router.post("/zones/{zone_id}/test-mode")
async def zone_test_mode(zone_id: int, req: TestModeRequest,
                         user: dict = Depends(require_auth)):
    """Start or cancel an open-loop test run (duration_s=0 cancels).

    The point is honest data for the thermal model — audit rows land in
    brooder_actuator_log with source='test_mode'. Requires auth like any
    override; boost/standby still outrank it while active.
    """
    await _get_zone_or_404(zone_id)
    try:
        state = await heater_controller.activate_test_mode(
            zone_id=zone_id,
            power_pct=req.power_pct,
            duration_s=req.duration_s,
            activated_by=user.get("username"),
            note=req.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"brooder zone_test_mode {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    if state.get("test_mode_active"):
        try:
            await heater_controller._force_test_publish(zone_id)
        except Exception as e:
            logger.warning(f"brooder zone_test_mode {zone_id} immediate "
                           f"publish failed: {e}")
    return state


@router.get("/zones/{zone_id}/test-mode")
async def zone_test_mode_status(zone_id: int):
    """Read current test-mode state (badge + countdown for the FE)."""
    return heater_controller.get_test_mode_state(zone_id)


class WeanRequest(BaseModel):
    """🐥 Cai nhiệt (140, 2026-12-16): ramp mọi heater của zone từ mức
    hiện tại xuống 0% theo %/phút rồi GIỮ 0 cho tới khi operator dừng —
    controller vẫn sync theo mức thật nên resume bumpless, kinh nghiệm
    adaptive-FF không mất."""
    action: str = Field(..., pattern="^(start|stop)$")
    rate_pct_per_min: float = Field(
        5.0, ge=0.5, le=30.0,
        description="Tốc độ giảm, %%/phút. 5%/phút ≈ 20 phút từ 100%%→0.",
    )
    note: Optional[str] = Field(None, max_length=200)


@router.post("/zones/{zone_id}/wean")
async def zone_wean(zone_id: int, req: WeanRequest,
                    user: dict = Depends(require_auth)):
    """Bắt đầu / dừng cai nhiệt cho cả zone."""
    await _get_zone_or_404(zone_id)
    try:
        state = await heater_controller.activate_wean(
            zone_id,
            start=(req.action == "start"),
            rate_pct_per_min=req.rate_pct_per_min,
            activated_by=user.get("username"),
            note=req.note,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"brooder zone_wean {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return state


@router.get("/zones/{zone_id}/wean")
async def zone_wean_status(zone_id: int):
    """Trạng thái cai nhiệt (badge + mức hiện tại cho FE)."""
    return heater_controller.get_wean_state(zone_id)


@router.post("/zones/{zone_id}/release-to-thermal")
async def zone_release_to_thermal(zone_id: int,
                                  user: dict = Depends(require_auth)):
    """🌡 Hủy mọi lệnh chủ động, trao quyền lại cho THERMAL (2026-12-16).

    Dọn cùng lúc: boost (sấy trấu) / standby (chờ gà) / test mode /
    manifest — rồi BẬT thermal_enabled. Tick kế tiếp (~5s) THERMAL chiếm
    lại, slew mượt.

    KHÔNG nhả Dừng nóng (emergency_stop) — đó là chốt an toàn phải do admin
    release riêng (require_admin); nếu zone đang estop, response báo để
    operator nhả thủ công. Không đụng manual_setpoint (mục tiêu nhiệt,
    THERMAL vẫn cần)."""
    await _get_zone_or_404(zone_id)
    try:
        return await heater_controller.release_to_thermal(
            zone_id, activated_by=user.get("username"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"brooder release_to_thermal {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/zones/{zone_id}/env")
async def zone_env_status(zone_id: int):
    """Environment verdict for the zone (S2) — cache first, DB row as
    fallback before the first classify pass lands. The chip text is
    deliberately non-alarming for env_hot: hot afternoons are weather,
    not faults."""
    await _get_zone_or_404(zone_id)
    state = heater_controller.env_state(zone_id)
    if state is None and db.pool:
        row = await db.fetchrow(
            "SELECT zone_id, env_class, classified_at, err_c, t_amb_c, "
            "       sp_c, p_avg, note, fit_note "
            "FROM brooder_zone_env_state WHERE zone_id = $1", zone_id)
        if row:
            state = dict(row)
    if state is None:
        return {"zone_id": zone_id, "env_class": None,
                "note": "Chưa có đánh giá môi trường"}
    out = dict(state)
    if db.pool:
        try:
            out["fit_note"] = await db.fetchval(
                "SELECT fit_note FROM brooder_zone_env_state "
                "WHERE zone_id = $1", zone_id)
        except Exception:
            out["fit_note"] = None
    return out


# ── S3 (2026-12-06): unified ThermalController per zone ────────────────
class ThermalToggleRequest(BaseModel):
    """Flip a zone onto/off the unified heating law.

    enabled=True routes the zone's tick through ThermalController
    (u = P_ff + kp·e + I, feed-forward from the fitted zone model) and
    stops the observer pushing manifest anchors for it. enabled=False is
    the ROLLBACK: the next tick falls back to MANIFEST/PLUS TIME
    bumplessly — no restart, nothing else to undo.
    """
    enabled: bool = Field(..., description="True = THERMAL owns the zone.")


def _thermal_state(zone_id: int) -> dict:
    from src.iot.brooder_service import zone_controller, _thermal_tuning
    from src.iot.thermal_model import ENV_LABELS_VN
    z = zone_controller.zones.get(zone_id)
    model = heater_controller.zone_model(zone_id)
    env = heater_controller.env_state(zone_id)
    return {
        "zone_id": zone_id,
        "thermal_enabled": bool(z is not None and z.thermal_enabled),
        # S7: stale = model đang có nhưng KHÔNG được tin (đàn mới / fit chết)
        # → p_ff đã bị hạ về None, THERMAL chạy P+I. FE in cảnh báo.
        "model": ({**model.to_dict(),
                   "stale": heater_controller.zone_model_staleness(zone_id)}
                  if model is not None else None),
        "env": {"env_class": (env or {}).get("env_class"),
                "label": ENV_LABELS_VN.get((env or {}).get("env_class")),
                "note": (env or {}).get("note")} if env else None,
        "tuning": _thermal_tuning(),
    }


@router.post("/zones/{zone_id}/thermal")
async def zone_thermal(zone_id: int, req: ThermalToggleRequest,
                       user: dict = Depends(require_auth)):
    """Enable/disable THERMAL for one zone (rollback = flip back)."""
    await _get_zone_or_404(zone_id)
    try:
        await heater_controller.set_thermal_enabled(
            zone_id, req.enabled, updated_by=user.get("username"))
    except Exception as e:
        logger.error(f"brooder zone_thermal {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return _thermal_state(zone_id)


@router.get("/zones/{zone_id}/thermal")
async def zone_thermal_status(zone_id: int):
    """THERMAL state: flag + current model card + env verdict + tuning."""
    await _get_zone_or_404(zone_id)
    return _thermal_state(zone_id)


class ThermalTuningRequest(BaseModel):
    """Partial update — bounds mirror THERMAL_TUNING_BOUNDS in
    src/iot/brooder_service.py (and the DB defaults in migration 126)."""
    kp: Optional[float] = Field(None, ge=0.0, le=50.0)
    ki: Optional[float] = Field(None, ge=0.0, le=10.0)
    deadband_c: Optional[float] = Field(None, ge=0.0, le=2.0)
    i_min: Optional[float] = Field(None, ge=-50.0, le=0.0)
    i_max: Optional[float] = Field(None, ge=0.0, le=50.0)
    fast_err_c: Optional[float] = Field(None, ge=0.0, le=5.0)
    fast_step_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    slow_step_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    u_min: Optional[float] = Field(None, ge=0.0, le=100.0)
    u_max: Optional[float] = Field(None, ge=0.0, le=100.0)
    t_over_c: Optional[float] = Field(None, ge=0.0, le=5.0)
    t_over_release_c: Optional[float] = Field(None, ge=0.0, le=2.0)
    max_dt_s: Optional[float] = Field(None, ge=10.0, le=600.0)


@router.get("/thermal/tuning")
async def get_thermal_tuning_route():
    """Current THERMAL tuning weights (from cache; lazy DB load)."""
    from src.iot.brooder_service import (
        _thermal_tuning, _thermal_tuning_cache,
        load_thermal_tuning_from_db,
    )
    if not _thermal_tuning_cache:
        try:
            await load_thermal_tuning_from_db()
        except Exception as e:
            logger.warning("thermal/tuning GET: cache reload failed: %s", e)
    return _thermal_tuning()


@router.post("/thermal/tuning")
async def post_thermal_tuning_route(req: ThermalTuningRequest,
                                    request: Request):
    """Update THERMAL tuning — live controllers recreate on the next tick
    via the tuning-hash check (same hot-reload contract as manifest)."""
    from src.iot.brooder_service import update_thermal_tuning
    updates = req.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "no fields provided")
    updated_by = getattr(request.state, "user", "anonymous") or "anonymous"
    try:
        return await update_thermal_tuning(updates, updated_by=updated_by)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


class PlusTimeRequest(BaseModel):
    """PLUS TIME mode request (scaffolding 2026-09-29).

    enabled=True activates PLUS TIME for the zone — same PID math as default,
    but audit rows are labeled source='plus_time' so the operator can verify
    in brooder-detail UI that the mode was engaged. No power_pct field: PID
    still owns the output. Future iterations will swap the PID compute branch
    when PLUS TIME is active (intended for "super smooth PID" tuning).

    enabled=False cancels PLUS TIME; PID resumes with source='pid'.

    Mutual exclusion (priority: boost > standby > PLUS TIME > default PID):
    activating PLUS TIME does NOT cancel boost/standby — those still win on
    the next tick. Activating boost/standby while PLUS TIME is active does
    NOT cancel PLUS TIME — it just shadows it until boost/standby ends, then
    PLUS TIME takes over again on the tick after.
    """
    enabled: bool = Field(
        True,
        description="True to activate PLUS TIME, False to cancel.",
    )


@router.post("/zones/{zone_id}/plus-time")
async def zone_plus_time(zone_id: int, req: PlusTimeRequest):
    """Toggle PLUS TIME mode for the zone (persistent, manual exit only).

    Scaffolding added 2026-09-29: when active, the controller runs the same
    PID logic as default mode and just relabels audit rows with
    source='plus_time'. Future iterations will swap in a "super smooth PID"
    when this mode is active.

    Returns the new state (zone_id, plus_time_active, since). Frontend polls
    /plus-time GET every 5s to keep the badge in sync.
    """
    await _get_zone_or_404(zone_id)
    try:
        state = await heater_controller.activate_plus_time(
            zone_id=zone_id,
            enabled=req.enabled,
        )
    except Exception as e:
        logger.error(f"brooder zone_plus_time {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return state


@router.get("/zones/{zone_id}/plus-time")
async def zone_plus_time_status(zone_id: int):
    """Read current PLUS TIME state — used by the frontend badge to stay in
    sync with server-driven changes (e.g., another operator's tab)."""
    return heater_controller.get_plus_time_state(zone_id)


# ── MANIFEST mode (2026-10-01) ──────────────────────────────────────────


class ManifestRequest(BaseModel):
    """Enable/disable MANIFEST for a zone.

    `p_star_pct` is the balanced-power anchor — the power at which the zone
    holds its temperature. Supply it on enable to set the anchor by hand in
    the same call; omit it to use whatever is already stored.

    The two are interchangeable on enable (an existing row can be edited by
    re-POSTing with a new value) but neither is allowed to be absent while
    the mode is on: without a known balance point the mode would be doing
    the exact thing it was built to stop.
    """
    enabled: bool = Field(
        ..., description="True to activate MANIFEST, False to cancel.",
    )
    p_star_pct: Optional[float] = Field(
        None, ge=0.0, le=100.0,
        description="Balanced-power anchor P* (%). Omit to reuse the stored one.",
    )


@router.post("/zones/{zone_id}/manifest")
async def zone_manifest(zone_id: int, req: ManifestRequest,
                        request: Request):
    """Toggle MANIFEST mode for the zone.

    Priority chain is boost > standby > MANIFEST > PLUS TIME, so turning
    MANIFEST on removes PLUS TIME from the loop for this zone until it is
    turned off. Boost and standby keep working over the top and MANIFEST
    resumes when they release.

    Enabling without a usable anchor is rejected with 400 and a reason in
    Vietnamese, not a generic failure — "no P*" is the one condition the
    operator has to act on, and the fix is to type a number.
    """
    await _get_zone_or_404(zone_id)
    updated_by = getattr(request.state, "user", "anonymous") or "anonymous"
    try:
        return await heater_controller.activate_manifest(
            zone_id=zone_id,
            enabled=req.enabled,
            p_star_pct=req.p_star_pct,
            updated_by=updated_by,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"brooder zone_manifest {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/zones/{zone_id}/manifest")
async def zone_manifest_status(zone_id: int):
    """Read MANIFEST state: the anchor, what the estimator measures, and
    whether the anchor is stale for the current setpoint.

    Polled by the detail page alongside the boost/standby badges so a
    server-driven change (or another operator's tab) shows up without a
    page reload.
    """
    await _get_zone_or_404(zone_id)
    return await heater_controller.get_manifest_state(zone_id)


class ManifestObserverRequest(BaseModel):
    """Who owns the anchor from here on.

    `enabled: true` hands the anchor to the online observer, which then walks
    it on temperature error every obs_window_min. `false` freezes it again
    under operator control. Neither moves the number itself.
    """
    enabled: bool = Field(
        ...,
        description="True = observer may adjust the anchor, False = operator owns it.",
    )


@router.post("/zones/{zone_id}/manifest/observer")
async def zone_manifest_observer(zone_id: int, req: ManifestObserverRequest,
                                 request: Request):
    """Hand the anchor to the online observer, or take it back.

    Enabling MANIFEST writes `source='manual'` every time, which is correct —
    the number being enabled is the operator's — but it used to be terminal:
    the observer's first gate is `source <> 'manual'`, so from that moment on
    the anchor could never move again except by hand-editing the row. The
    zone then drifted with the night and nobody was steering it.

    This is the way back, and the only one. It is deliberately separate from
    the enable toggle: giving up manual control of the balance point is a
    bigger decision than turning a mode on, and it should not be something
    you can do by accident while changing P*.
    """
    await _get_zone_or_404(zone_id)
    updated_by = getattr(request.state, "user", "anonymous") or "anonymous"
    from src.iot import manifest_estimator as me
    try:
        await me.set_anchor_ownership(
            zone_id, req.enabled, by=updated_by,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"brooder zone_manifest_observer {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return await heater_controller.get_manifest_state(zone_id)


class ManifestTuningRequest(BaseModel):
    """Partial update — any subset of fields. Bounds mirror
    MANIFEST_TUNING_BOUNDS in src/iot/brooder_service.py.

    Includes the estimation gates as well as the control weights: the two
    are a matched pair, and the operator should be able to retune them
    together from one screen.
    """
    kp_manifest: Optional[float] = Field(None, ge=0.0, le=100.0)
    kp_far: Optional[float] = Field(None, ge=0.0, le=200.0)
    deadband_c: Optional[float] = Field(None, ge=0.0, le=5.0)
    corr_band_pct: Optional[float] = Field(None, ge=0.0, le=60.0)
    fast_err_c: Optional[float] = Field(None, ge=0.0, le=5.0)
    fast_step_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    slow_step_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    min_output_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    max_output_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    t_over_c: Optional[float] = Field(None, ge=0.0, le=5.0)
    # F6: over-temp latch release hysteresis (°C below trigger). Bounds
    # mirror MANIFEST_TUNING_BOUNDS in src/iot/brooder_service.py.
    t_over_release_c: Optional[float] = Field(None, ge=0.0, le=2.0)
    lambda_correction: Optional[float] = Field(None, ge=0.0, le=1.0)
    min_mean_power_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    min_r2: Optional[float] = Field(None, ge=0.0, le=0.95)
    min_span_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    window_min: Optional[float] = Field(None, ge=5.0, le=240.0)
    obs_ki_pct_per_c_min: Optional[float] = Field(None, ge=0.0, le=20.0)
    obs_max_step_pct: Optional[float] = Field(None, ge=0.0, le=50.0)
    obs_deadband_c: Optional[float] = Field(None, ge=0.0, le=2.0)
    obs_window_min: Optional[float] = Field(None, ge=5.0, le=240.0)
    obs_max_dev_c: Optional[float] = Field(None, ge=0.0, le=10.0)
    # Ambient feedforward gain, % of power per °C below the 7-day outdoor
    # reference. 0.0 is the shipped default and means OFF: the bias is
    # then exactly 0.0% and dispatched power is unchanged. Bounds mirror
    # MANIFEST_TUNING_BOUNDS. The rejected 11.7 %/°C sits well outside
    # this range on purpose.
    amb_gain_pct_per_c: Optional[float] = Field(None, ge=0.0, le=4.0)


@router.get("/manifest/tuning")
async def get_manifest_tuning_route():
    """Current MANIFEST tuning weights (control + estimation gates)."""
    from src.iot.brooder_service import (
        _manifest_tuning, _manifest_tuning_cache,
        load_manifest_tuning_from_db,
    )
    if not _manifest_tuning_cache:
        try:
            await load_manifest_tuning_from_db()
        except Exception as e:
            logger.warning("manifest/tuning GET: cache reload failed: %s", e)
    return _manifest_tuning()


@router.post("/manifest/tuning")
async def post_manifest_tuning_route(req: ManifestTuningRequest,
                                     request: Request):
    """Update MANIFEST tuning. Live ManifestController instances pick the new
    weights up on their next tick (compute_power_manifest compares hashes and
    recreates). No restart and no zone toggle needed."""
    from src.iot.brooder_service import update_manifest_tuning
    updates = req.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "no fields provided")
    updated_by = getattr(request.state, "user", "anonymous") or "anonymous"
    try:
        return await update_manifest_tuning(updates, updated_by=updated_by)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/manifest/measure/{zone_id}")
async def measure_manifest_now(zone_id: int,
                               hours: int = Query(6, ge=1, le=168)):
    """Measure P* for a zone on demand, over a chosen slice of history.

    The background loop fits LOOKBACK_H (10 days) so it always spans several
    nights. This endpoint asks about a specific window instead — useful when
    the operator wants to see what the recent record says, or when a
    long-window number looks wrong.

    A short window can legitimately produce nothing: the gates need real
    excitation, so a daytime-only window has span(P) = 0 and is rejected.
    That surfaces as a 404 with a Vietnamese explanation below, not as a
    silent zero.

    Read-only: nothing is written to the anchor row.
    """
    await _get_zone_or_404(zone_id)
    from src.iot import manifest_estimator as me
    from src.iot.brooder_service import _manifest_tuning
    measured = await me.measure_zone(zone_id, _manifest_tuning(), hours=hours)
    if measured is None:
        raise HTTPException(
            404,
            "Không tìm được cửa sổ ước lượng hợp lệ trong khoảng thời gian "
            "này — công suất phải dao động đủ mạnh (span ≥ 40%, R² ≥ 0.30) "
            "thì mới xác định được P*.",
        )
    measured.pop("anchor", None)
    return measured


# ── PLUS TIME tuning (hot-reloadable, 2026-09-30) ──────────────────────
class PlusTimeTuningRequest(BaseModel):
    """Partial update — any subset of fields can be sent.

    Bounds mirror PLUS_TIME_TUNING_BOUNDS in src/iot/brooder_service.py.
    Pydantic range checks reject out-of-range values before DB write.
    """
    kp: Optional[float] = Field(None, ge=0.0, le=100.0)
    ki: Optional[float] = Field(None, ge=0.0, le=5.0)
    kd: Optional[float] = Field(None, ge=0.0, le=100.0)
    deadband_c: Optional[float] = Field(None, ge=0.0, le=5.0)
    max_delta_per_cycle: Optional[float] = Field(None, ge=0.0, le=50.0)
    min_output_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    max_output_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    t_band_c: Optional[float] = Field(None, ge=0.0, le=10.0)
    t_over_c: Optional[float] = Field(None, ge=0.0, le=5.0)
    ramp_rate_c_per_min: Optional[float] = Field(None, ge=0.0, le=5.0)
    trim_rate_pct: Optional[float] = Field(None, ge=0.0, le=20.0)
    descent_scale: Optional[float] = Field(None, ge=1.0, le=5.0)
    # F2: bound narrowed 50 → 5. A 12% floor promoted every micro-move to
    # a full ±12% slam (quantization), so the controller could never hold
    # a middle power. Mirrors PLUS_TIME_TUNING_BOUNDS.
    min_step_pct: Optional[float] = Field(None, ge=0.0, le=5.0)


@router.get("/plus-time/tuning")
async def get_plus_time_tuning_route():
    """Return the current PLUS TIME tuning weights (10 floats) from cache.

    Read-mostly endpoint — UI loads on brooder-detail page mount and after
    every Save. No auth gate beyond default (same as /plus-time toggle)."""
    from src.iot.brooder_service import (
        _plus_time_tuning,
        load_plus_time_tuning_from_db,
        _plus_time_tuning_cache,
    )
    # Lazy-load from DB if cache hasn't been populated yet (e.g. test isolation
    # or first request before startup finished the tuning fetch).
    if not _plus_time_tuning_cache:
        try:
            await load_plus_time_tuning_from_db()
        except Exception as e:
            logger.warning("plus-time/tuning GET: cache reload failed: %s", e)
    return _plus_time_tuning()


@router.post("/plus-time/tuning")
async def post_plus_time_tuning_route(req: PlusTimeTuningRequest,
                                       request: Request):
    """Update PLUS TIME tuning weights. Pydantic range-checks first, then
    server-side bounds-check, then persist + refresh cache.

    Existing IncrementalInverterController instances pick up the new weights
    on their next compute call (compute_power_plus_time compares hash and
    recreates). No restart, no zone toggle required.
    """
    from src.iot.brooder_service import update_plus_time_tuning
    updates = req.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "no fields provided")
    updated_by = getattr(request.state, "user", "anonymous") or "anonymous"
    try:
        return await update_plus_time_tuning(updates, updated_by=updated_by)
    except ValueError as e:
        # Out-of-range or unknown key — surface as 422 to match Pydantic shape.
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/zones/{zone_id}/setpoint-history")
async def get_zone_setpoint_history(zone_id: int,
                                    limit: int = Query(50, ge=1, le=500)):
    """Recent manual override changes for this zone (audit log)."""
    await _get_zone_or_404(zone_id)
    rows = await db.fetch(
        """
        SELECT id, manual_setpoint, effective_setpoint, source, note, created_at
        FROM zone_setpoint_history
        WHERE zone_id = $1
        ORDER BY created_at DESC
        LIMIT $2
        """,
        zone_id, limit,
    )
    out = []
    for r in rows:
        d = dict(r)
        d["created_at"] = d["created_at"].isoformat() if d.get("created_at") else None
        out.append(d)
    return {"zone_id": zone_id, "history": out}


# ── ZONE TELEMETRY (24h chart data) ────────────────────────

@router.get("/zones/{zone_id}/telemetry")
async def get_zone_telemetry(zone_id: int,
                             hours: int = Query(24, ge=1, le=720)):
    """24h chart: zone temperature (weighted avg), setpoint, total power,
    and per-heater thin lines.

    Reconstructs zone temperature per sample by:
      1. Pulling sensor_data rows for every member device (brooder_temp).
      2. Joining with brooder_zone_sensors to get weight.
      3. Computing the same weighted avg the server would.
    """
    await _get_zone_or_404(zone_id)
    until = datetime.now(timezone.utc)
    since = until - timedelta(hours=hours)

    # Zone temperature series (weighted avg per minute bucket)
    # Use raw rows + client-side bucketing. Server returns up to 2000 rows
    # per device; aggregate client-side to keep API simple.
    try:
        temp_rows = await db.fetch(
            """
            SELECT
                time_bucket('1 minute', sd.time) AS bucket,
                AVG(sd.value)                    AS temp
            FROM sensor_data sd
            JOIN devices d ON d.id = sd.device_id
            WHERE d.device_code IN (
                    SELECT brooder_device_code
                    FROM brooder_zone_devices
                    WHERE zone_id = $1
                  )
                AND sd.sensor_type = 'brooder_temp'
                AND sd.time >= $2 AND sd.time <= $3
            GROUP BY bucket
            ORDER BY bucket
            """,
            zone_id, since, until,
        )
    except Exception as e:
        logger.error(f"brooder zone_telemetry {zone_id} (temp) failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # Power series (avg per minute across member ESPs)
    try:
        power_rows = await db.fetch(
            """
            SELECT
                time_bucket('1 minute', sd.time) AS bucket,
                AVG(sd.value)                    AS power
            FROM sensor_data sd
            JOIN devices d ON d.id = sd.device_id
            WHERE d.device_code IN (
                    SELECT brooder_device_code
                    FROM brooder_zone_devices
                    WHERE zone_id = $1
                  )
                AND sd.sensor_type = 'brooder_power'
                AND sd.time >= $2 AND sd.time <= $3
            GROUP BY bucket
            ORDER BY bucket
            """,
            zone_id, since, until,
        )
    except Exception as e:
        logger.error(f"brooder zone_telemetry {zone_id} (power) failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    def _bucket_iso(rows, key):
        return [{"time": r["bucket"].isoformat(), "value": float(r[key] or 0)}
                for r in rows]

    return {
        "zone_id":     zone_id,
        "hours":       hours,
        "since":       since.isoformat(),
        "until":       until.isoformat(),
        "zone_temp":   _bucket_iso(temp_rows, "temp"),
        "total_power": _bucket_iso(power_rows, "power"),
        "count_temp":  len(temp_rows),
        "count_power": len(power_rows),
    }


# ── Power-history feed (Server Activities panel) ──────────
#
# Returns the raw rows the PID just wrote — every heater in the zone,
# most recent first. The SPA polls this every 10s to show "Server just
# commanded X% to <heater> because Y" without going through the in-memory
# Heater objects (which the Phase C heater-first refactor split into
# heater_controller). Cached for 5s server-side so a 10s client poll
# translates to ~1 hypertable hit / 20s / zone.
_POWER_HISTORY_CACHE: dict = {}  # key=(zone_id, limit) → (ts, payload)
_POWER_HISTORY_TTL_S = 5.0


@router.get("/zones/{zone_id}/power-history")
async def zone_power_history(zone_id: int,
                              limit: int = Query(20, ge=1, le=200)):
    """Recent PID/setpoint/manual events the server wrote for this zone's heaters.

    Joined with brooder_heaters so we can filter by zone_id without a
    denormalized column on power_history. Each row tells the operator
    WHY the server last sent a power command to that heater.
    """
    await _get_zone_or_404(zone_id)
    limit = min(limit, 200)
    cache_key = (zone_id, limit)
    now_ts = datetime.now(timezone.utc).timestamp()
    cached = _POWER_HISTORY_CACHE.get(cache_key)
    if cached and (now_ts - cached[0]) < _POWER_HISTORY_TTL_S:
        return cached[1]
    try:
        rows = await db.fetch(
            """
            SELECT ph.id,
                   ph.created_at,
                   h.id            AS heater_id,
                   h.device_code,
                   h.channel,
                   ph.power_pct,
                   ph.setpoint_c,
                   ph.pid_input_c,
                   ph.source,
                   ph.note
            FROM brooder_power_history ph
            JOIN brooder_heaters h ON h.id = ph.heater_id
            WHERE h.zone_id = $1 AND h.is_active = TRUE
            ORDER BY ph.created_at DESC
            LIMIT $2
            """,
            zone_id, limit,
        )
    except Exception as e:
        logger.error(f"brooder zone_power_history {zone_id} failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    out = {
        "zone_id": zone_id,
        "limit":   limit,
        "rows": [
            {
                "id":           r["id"],
                "created_at":   r["created_at"].isoformat(),
                "heater_id":    r["heater_id"],
                "device_code":  r["device_code"],
                "channel":      r["channel"],
                "power_pct":    r["power_pct"],
                "setpoint_c":   r["setpoint_c"],
                "pid_input_c":  r["pid_input_c"],
                "source":       r["source"],
                "note":         r["note"],
            }
            for r in rows
        ],
        "count": len(rows),
    }
    _POWER_HISTORY_CACHE[cache_key] = (now_ts, out)
    return out


# ============================================================
# LEGACY COMPAT SHIMS — make /nodes/{code}/... delegate to /zones
# ============================================================
#
# When a brooder_node is attached to a zone (via brooder_zone_devices),
# its setpoint / fallback-delta / zone-sensors endpoints should resolve
# the zone and delegate to the zone handler. This keeps the legacy
# `/api/brooder/nodes/{code}/...` URLs working through Phase F.
#
# Implementation note: rather than rewriting the existing handlers,
# we override ONLY the endpoints that take a `code` and delegate to
# the zone. The legacy handler bodies are preserved in this file
# (above); the new wrappers below come LAST so route registration
# picks up the originals first via FastAPI's first-match wins.
#
# FastAPI matches routes by registration order, and our overrides
# live in the same `router` — so the delegating versions must come
# AFTER the originals to actually take effect. In FastAPI, however,
# the first matching path wins REGARDLESS of declaration order when
# both routes have the same path. So we re-declare only the paths
# where we want zone-aware behavior — the originals above won't
# trigger because the new ones below have IDENTICAL paths and are
# declared LATER. (FastAPI behavior: last-declared wins for same path.)
# ============================================================
#
# IMPORTANT: FastAPI matches by path + method. To override the legacy
# `/nodes/{code}/setpoint` endpoint, we register another @router.post
# with the SAME path and method BELOW the legacy one. FastAPI will
# match the LATER one.
# ============================================================
#
# Wait — actually FastAPI matches the FIRST registered route with
# matching path+method (Starlette routing). To override, we have two
# options: (a) edit the legacy handler body, or (b) rename the legacy
# ones (e.g. /nodes-legacy/...). Going with (a) below — the legacy
# `/nodes/{code}/setpoint` handler is replaced by a zone-aware one.
#
# NOTE: We can't easily "override" a route with same path+method in
# FastAPI without breaking the first registration. The cleanest fix
# is to add a guard at the START of the legacy handler that delegates
# to the zone controller. Since the legacy handlers are ALREADY
# REGISTERED, we add the delegation guard directly in them.
#
# This block is therefore COMMENT-ONLY documentation. The actual
# delegation is implemented in the legacy handlers themselves (above).
# ============================================================
