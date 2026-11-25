"""Dimmer REST API — scaffold (Phase 1: zones only).

Light dimmer subsystem for circadian/growth lighting on chickens.
Separate from brooder heat — same barn, different actuator (PWM/Triac LED).

Endpoints (all auth-required via require_auth):

    GET    /api/dimmer/barns                — every barn + its lighting state
    GET    /api/dimmer/zones                — list active dimmer zones
    POST   /api/dimmer/zones                — create zone
    GET    /api/dimmer/zones/{id}           — full zone state
    PUT    /api/dimmer/zones/{id}           — update zone
    DELETE /api/dimmer/zones/{id}           — soft-delete (is_active=FALSE)
    GET    /api/dimmer/zones/{id}/schedule  — the day's brightness blocks
    PUT    /api/dimmer/zones/{id}/schedule  — replace all blocks atomically
    GET    /api/dimmer/presets               — reusable schedule shapes
    POST   /api/dimmer/presets               — snapshot a zone's blocks
    GET    /api/dimmer/presets/{id}          — one preset, blocks included
    PUT    /api/dimmer/presets/{id}          — rename / re-describe
    DELETE /api/dimmer/presets/{id}          — remove a preset
    POST   /api/dimmer/presets/{id}/apply    — copy it onto a zone

Future endpoints (NOT yet built — per Phase 2/3/4 migrations):
    GET    /api/dimmer/zones/{id}/members        — list ESP32s
    POST   /api/dimmer/zones/{id}/members        — attach ESP32
    GET    /api/dimmer/zones/{id}/lights         — list lights
    POST   /api/dimmer/zones/{id}/lights         — add light
    PUT    /api/dimmer/zones/{id}/setpoint       — set/clear brightness %
    GET    /api/dimmer/zones/{id}/telemetry      — 24h dim telemetry
    PUT    /api/dimmer/zones/{id}/lux            — attach/clear lux device

Note on brightness: nothing here reports a *measured* output, because no
dimmer device type exists yet. What the schedule returns is what the
operator PLANNED; the UI must label it as such and never present it as a
reading off the hardware.
"""
import json
import logging
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from src.iot import dimmer_schedule
from src.server.auth import require_auth
from src.services.database.db import db
from src.utils.timezone import now_hcm

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/dimmer",
    tags=["dimmer"],
    dependencies=[Depends(require_auth)],
)


# ── Pydantic schemas ─────────────────────────────────────────

class DimmerZoneCreate(BaseModel):
    barn_id: str = Field(..., min_length=1, max_length=50)
    name: str = Field(..., min_length=1, max_length=100)
    color_temp_k: int = Field(3500, ge=1000, le=10000)
    enabled: bool = True
    notes: Optional[str] = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name must not be empty after strip")
        return v


class DimmerZoneUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    color_temp_k: Optional[int] = Field(None, ge=1000, le=10000)
    enabled: Optional[bool] = None
    notes: Optional[str] = None


class LuxAssign(BaseModel):
    device_code: Optional[str] = Field(None, max_length=100)


class BrainAssign(BaseModel):
    device_code: Optional[str] = Field(None, max_length=100)


# ── helpers ──────────────────────────────────────────────────

async def _get_zone_or_404(zone_id: int) -> dict:
    row = await db.fetchrow(
        "SELECT * FROM dimmer_zones WHERE id = $1 AND is_active = TRUE",
        zone_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Dimmer zone {zone_id} not found")
    return dict(row)


def _isoify(d: dict) -> dict:
    """asyncpg returns naive datetimes for TIMESTAMPTZ in UTC. ISO-format them."""
    for ts in ("created_at", "updated_at"):
        v = d.get(ts)
        if v is None:
            continue
        if isinstance(v, datetime) and v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        d[ts] = v.isoformat() if v else None
    return d


# ── routes ──────────────────────────────────────────────────

@router.get("/zones")
async def list_zones(barn_id: Optional[str] = None):
    """List active dimmer zones. Empty for now (scaffold)."""
    if barn_id:
        rows = await db.fetch(
            """SELECT id, barn_id, name, color_temp_k, enabled, is_active,
                      notes, lux_device_code, created_at, updated_at
                 FROM dimmer_zones
                WHERE is_active = TRUE AND barn_id = $1
                ORDER BY id""",
            barn_id,
        )
    else:
        rows = await db.fetch(
            """SELECT id, barn_id, name, color_temp_k, enabled, is_active,
                      notes, lux_device_code, created_at, updated_at
                 FROM dimmer_zones
                WHERE is_active = TRUE
                ORDER BY id"""
        )
    zones = [_isoify(dict(r)) for r in rows]
    return {"zones": zones, "count": len(zones)}


@router.post("/zones", status_code=201)
async def create_zone(payload: DimmerZoneCreate):
    """Create a new dimmer zone. Throws 409 if (barn_id, name) already active."""
    # FK check: barn must exist (soft validation, not enforced by FK)
    barn = await db.fetchrow("SELECT id FROM barns WHERE id = $1", payload.barn_id)
    if not barn:
        raise HTTPException(status_code=400, detail=f"barn_id '{payload.barn_id}' does not exist")
    try:
        row = await db.fetchrow(
            """INSERT INTO dimmer_zones
                   (barn_id, name, color_temp_k, enabled, notes)
                 VALUES ($1, $2, $3, $4, $5)
              RETURNING id, barn_id, name, color_temp_k, enabled, is_active,
                        notes, lux_device_code, created_at, updated_at""",
            payload.barn_id, payload.name, payload.color_temp_k,
            payload.enabled, payload.notes,
        )
    except Exception as e:
        # Two unique indexes can fire: (barn_id, name) from migration 090 and
        # (barn_id) alone from 106, which is the one that actually encodes
        # "one lighting zone per barn". Catching only the first turned a
        # duplicate into a 500 with the raw PostgreSQL DETAIL in the body.
        if "uq_dimmer_zones_barn_active_only" in str(e):
            raise HTTPException(
                status_code=409,
                detail=f"Barn '{payload.barn_id}' đã có hệ thống ánh sáng "
                       f"(mỗi barn một zone)",
            )
        if "uq_dimmer_zones_barn_name_active" in str(e):
            raise HTTPException(
                status_code=409,
                detail=f"Dimmer zone '{payload.name}' already exists in barn '{payload.barn_id}'",
            )
        logger.exception("dimmer zone insert failed")
        raise HTTPException(status_code=500, detail=str(e))
    return _isoify(dict(row))


@router.get("/zones/{zone_id}")
async def get_zone(zone_id: int):
    return _isoify(await _get_zone_or_404(zone_id))


@router.put("/zones/{zone_id}")
async def update_zone(zone_id: int, payload: DimmerZoneUpdate):
    existing = await _get_zone_or_404(zone_id)
    sets, vals = [], []
    if payload.name is not None:
        sets.append(f"name = ${len(vals) + 1}")
        vals.append(payload.name.strip())
    if payload.color_temp_k is not None:
        sets.append(f"color_temp_k = ${len(vals) + 1}")
        vals.append(payload.color_temp_k)
    if payload.enabled is not None:
        sets.append(f"enabled = ${len(vals) + 1}")
        vals.append(payload.enabled)
    if payload.notes is not None:
        sets.append(f"notes = ${len(vals) + 1}")
        vals.append(payload.notes)
    if not sets:
        return _isoify(existing)
    sets.append("updated_at = now()")
    vals.append(zone_id)
    sql = f"UPDATE dimmer_zones SET {', '.join(sets)} WHERE id = ${len(vals)}"
    try:
        row = await db.fetchrow(
            sql + " RETURNING id, barn_id, name, color_temp_k, enabled, "
                  "is_active, notes, lux_device_code, created_at, updated_at",
            *vals,
        )
    except Exception as e:
        if "uq_dimmer_zones_barn_active_only" in str(e):
            raise HTTPException(
                status_code=409,
                detail="Barn này đã có hệ thống ánh sáng (mỗi barn một zone)",
            )
        if "uq_dimmer_zones_barn_name_active" in str(e):
            raise HTTPException(
                status_code=409,
                detail=f"Zone name conflict: another active dimmer zone "
                       f"in this barn already uses that name",
            )
        raise
    return _isoify(dict(row))


@router.delete("/zones/{zone_id}")
async def delete_zone(zone_id: int, hard: bool = False):
    """Soft-delete by default (is_active=FALSE). Hard delete with ?hard=true."""
    existing = await _get_zone_or_404(zone_id)
    if hard:
        await db.execute("DELETE FROM dimmer_zones WHERE id = $1", zone_id)
    else:
        await db.execute(
            "UPDATE dimmer_zones SET is_active = FALSE, updated_at = now() "
            "WHERE id = $1",
            zone_id,
        )
    return {"deleted": True, "id": zone_id, "hard": hard}


@router.put("/zones/{zone_id}/lux")
async def put_lux(zone_id: int, payload: LuxAssign):
    """Attach or clear the zone's lux device.

    The device must exist — otherwise the zone would silently point at
    nothing and the card would keep claiming a sensor is attached. The
    device does NOT have to be a lux device: no lux device type exists
    yet, so refusing on type would make the endpoint unusable until that
    type ships. It is checked on assignment, once, by a human.
    """
    zone = await _get_zone_or_404(zone_id)

    code = (payload.device_code or "").strip() or None
    if code is not None:
        dev = await db.fetchrow(
            "SELECT device_code FROM devices WHERE device_code = $1", code
        )
        if not dev:
            raise HTTPException(
                status_code=400,
                detail=f"Thiết bị '{code}' không tồn tại",
            )

    row = await db.fetchrow(
        """UPDATE dimmer_zones
              SET lux_device_code = $1, updated_at = now()
            WHERE id = $2
        RETURNING id, lux_device_code""",
        code, zone_id,
    )
    return {"ok": True, "zone_id": zone_id,
            "lux_device_code": row["lux_device_code"],
            "barn_id": zone["barn_id"]}


@router.put("/zones/{zone_id}/brain")
async def put_brain(zone_id: int, payload: BrainAssign):
    """Attach or clear the zone's lighting brain.

    Unlike `put_lux`, the device type IS checked here, because a
    `dimmer_brain` type now exists. It has to be: attaching a relay board
    to a lighting zone would let the dispatcher push `{"action":"dim"}` at
    hardware that answers `relay`, and the barn would be driven by whatever
    the board last latched.

    400 for a missing device or wrong type — silent no-ops leave the card
    claiming a brain is attached. 409 when the brain already serves
    another zone, or the zone already has one: both are enforced by
    unique constraints, and surfacing them as 409 beats letting
    PostgreSQL raise a 500 with raw DETAIL in the body.
    """
    zone = await _get_zone_or_404(zone_id)

    code = (payload.device_code or "").strip() or None
    if code is None:
        # Capture the outgoing brain BEFORE deleting the row — after the
        # delete there is nothing left to look up, and the cached dispatch
        # state would outlive the attachment.
        previous = await db.fetchval(
            "SELECT device_code FROM dimmer_zone_devices WHERE zone_id = $1",
            zone_id,
        )
        await db.execute(
            "DELETE FROM dimmer_zone_devices WHERE zone_id = $1", zone_id
        )
        from src.iot.dimmer_service import forget_device
        if previous:
            forget_device(previous)
        return {"ok": True, "zone_id": zone_id, "device_code": None,
                "barn_id": zone["barn_id"]}

    dev = await db.fetchrow(
        """SELECT d.device_code, dt.code AS type_code
             FROM devices d
             LEFT JOIN device_types dt ON dt.id = d.device_type_id
            WHERE d.device_code = $1""",
        code,
    )
    if not dev:
        raise HTTPException(
            status_code=400, detail=f"Thiết bị '{code}' không tồn tại",
        )
    if dev["type_code"] != "dimmer_brain":
        raise HTTPException(
            status_code=400,
            detail=f"Thiết bị '{code}' không phải loại 'dimmer_brain' "
                   f"(hiện là '{dev['type_code']}')",
        )

    try:
        row = await db.fetchrow(
            """INSERT INTO dimmer_zone_devices (zone_id, device_code)
                 VALUES ($1, $2)
            ON CONFLICT (zone_id) DO UPDATE
                SET device_code = EXCLUDED.device_code,
                    updated_at = now()
            RETURNING id, device_code""",
            zone_id, code,
        )
    except Exception as e:
        # uq_dzd_device — this brain already drives a different zone.
        if "uq_dzd_device" in str(e):
            other = await db.fetchval(
                "SELECT zone_id FROM dimmer_zone_devices WHERE device_code = $1",
                code,
            )
            raise HTTPException(
                status_code=409,
                detail=f"Thiết bị '{code}' đang điều khiển zone {other}",
            )
        raise

    # Route the brain's /sensor packets to the dimmer ingest branch from
    # the next packet on — no server restart.
    from src.iot.mqtt_listener import mqtt_listener
    await mqtt_listener.refresh_dimmer_topic_cache()

    # A freshly attached brain must be told where to stand now, even if
    # the target happens to equal the percentage cached for this device
    # from an earlier attachment.
    from src.iot.dimmer_service import forget_device
    forget_device(code)

    return {"ok": True, "zone_id": zone_id,
            "device_code": row["device_code"],
            "barn_id": zone["barn_id"]}


#: An applied_pct older than this is shown as stale. The brain publishes
#: /sensor every 60 s, so 300 s is five missed packets — enough slack for
#: a broker blip, short enough that "bright and wrong" is not the answer
#: for long.
APPLIED_STALE_S = 300

#: A dispatch row still un-acknowledged after this long is reported as a
#: timeout rather than pending. Computed at read time, never stored: a
#: stored status goes stale the moment nobody updates it.
ACK_TIMEOUT_S = 120


def _dispatch_state(row: Optional[dict]) -> str:
    """never | pending | acked | timeout — derived, not stored."""
    if row is None:
        return "never"
    if row["applied_pct"] is not None:
        return "acked"
    age = (datetime.now(timezone.utc) - row["created_at"]).total_seconds()
    return "timeout" if age > ACK_TIMEOUT_S else "pending"


@router.get("/zones/{zone_id}/telemetry")
async def get_telemetry(zone_id: int):
    """What was commanded vs what the brain says it is doing.

    These are two different claims about the world and the response keeps
    them in separate keys. `planned_pct` is what the server decided;
    `applied_pct` is what the device reported. Collapsing them is what
    produced the "28 phút trước" tooltip: a number standing in for both.

    `applied_pct` is null when the brain has never reported — NOT zero.
    "Never answered" and "answered: off" are different facts.
    """
    zone = await _get_zone_or_404(zone_id)

    brain = await db.fetchrow(
        """SELECT dzd.device_code, dzd.mode, dzd.channel_count
             FROM dimmer_zone_devices dzd
            WHERE dzd.zone_id = $1 AND dzd.is_active = TRUE""",
        zone_id,
    )

    now = now_hcm()
    # Same shared resolver as the dispatcher and the card, for the same
    # reason: this was a third hand-written copy of the predicate, at
    # minute resolution, so during a ramp it would report the block's
    # DESTINATION while the device was being driven to it.
    plan_blocks = [
        dict(r) for r in await db.fetch(
            """SELECT start_minute, end_minute, from_pct, brightness_pct
                 FROM dimmer_schedules WHERE zone_id = $1 ORDER BY start_minute""",
            zone_id,
        )
    ]
    plan_block = dimmer_schedule.current_block(plan_blocks, now)
    planned = (
        dimmer_schedule.pct_at(plan_block, now) if plan_block else None
    )
    if not zone["enabled"]:
        planned = 0

    if brain is None:
        return {
            "zone_id": zone_id,
            "barn_id": zone["barn_id"],
            "brain_device_code": None,
            "planned_pct": planned,
            "planned_in_ramp": bool(
                plan_block and dimmer_schedule.is_ramp(plan_block)
            ),
            "applied_pct": None,
            "mode": None,
            "dispatch_state": "never",
            "last_command_seq": None,
            "last_applied_at": None,
            "stale": False,
            "delta_pct": None,
            "history": [],
        }

    code = brain["device_code"]
    last = await db.fetchrow(
        """SELECT planned_pct, applied_pct, mode, source, seq, ack_at, created_at
             FROM dimmer_power_history
            WHERE device_code = $1
            ORDER BY created_at DESC, id DESC
            LIMIT 1""",
        code,
    )
    # The newest row may be a self-report (failsafe) rather than a
    # dispatch. The live applied_pct has to come from a row that actually
    # carries one, else a stale-but-acked dispatch would be reported as
    # the current output.
    last_applied = await db.fetchrow(
        """SELECT applied_pct, ack_at, created_at
             FROM dimmer_power_history
            WHERE device_code = $1 AND applied_pct IS NOT NULL
            ORDER BY created_at DESC, id DESC
            LIMIT 1""",
        code,
    )
    last_cmd = await db.fetchrow(
        """SELECT seq FROM dimmer_power_history
            WHERE device_code = $1 AND source IN ('schedule', 'ramp')
            ORDER BY created_at DESC, id DESC LIMIT 1""",
        code,
    )

    history = await db.fetch(
        """SELECT id, channel, planned_pct, applied_pct, mode, source,
                  seq, ack_at, created_at
             FROM dimmer_power_history
            WHERE device_code = $1
            ORDER BY created_at DESC, id DESC
            LIMIT 50""",
        code,
    )

    applied_pct = last_applied["applied_pct"] if last_applied else None
    applied_at = last_applied["ack_at"] if last_applied else None
    age_s = None
    if applied_at is not None:
        if applied_at.tzinfo is None:
            applied_at = applied_at.replace(tzinfo=timezone.utc)
        age_s = (datetime.now(timezone.utc) - applied_at).total_seconds()

    return {
        "zone_id": zone_id,
        "barn_id": zone["barn_id"],
        "brain_device_code": code,
        "planned_pct": planned,
        "planned_in_ramp": bool(
            plan_block and dimmer_schedule.is_ramp(plan_block)
        ),
        "applied_pct": applied_pct,
        "mode": brain["mode"],
        "dispatch_state": _dispatch_state(dict(last) if last else None),
        "last_command_seq": last_cmd["seq"] if last_cmd else None,
        "last_applied_at": applied_at.isoformat() if applied_at else None,
        "stale": age_s is not None and age_s > APPLIED_STALE_S,
        "delta_pct": (
            None if (applied_pct is None or planned is None)
            else int(applied_pct) - int(planned)
        ),
        "history": [
            {
                **dict(h),
                "created_at": _isoify({"created_at": h["created_at"]})["created_at"],
                "ack_at": _isoify({"created_at": h["ack_at"]})["created_at"],
            }
            for h in history
        ],
    }


# ── barns + schedule ─────────────────────────────────────────

@router.get("/barns")
async def list_barns():
    """Every barn, with whatever lighting it has — including none.

    Driven by `barns`, not `dimmer_zones`, on purpose. Iterating the zones
    would make a barn with no lighting simply not appear, so an operator
    with 3 lit barns out of 11 would see a page listing 3 and conclude the
    system only manages those three. The requirement is that every barn has
    a lighting slot, so every barn must be in the response and the absence
    of a zone has to be a visible state, not a missing row.

    `lux` is null until a lux device type exists. It is reported as null
    rather than 0 on purpose: 0 lx and "no sensor" are different facts, and
    rendering them identically is how a dead sensor reads as a dark barn.
    """
    # Schedule is in farm-local time — a light that switches on at 06:00
    # means 06:00 where the barn is, not 06:00 UTC.
    now = now_hcm()
    now_minute = now.hour * 60 + now.minute
    now_tz = datetime.now(timezone.utc)

    rows = await db.fetch(
        """SELECT b.id AS barn_id, b.name AS barn_name, b.capacity,
                  z.id AS zone_id, z.name AS zone_name, z.color_temp_k,
                  z.enabled, z.lux_device_code, z.updated_at AS zone_updated_at,
                  dzd.device_code AS brain_device_code
             FROM barns b
             LEFT JOIN LATERAL (
                     SELECT id, name, color_temp_k, enabled, lux_device_code,
                            updated_at
                       FROM dimmer_zones
                      WHERE barn_id = b.id AND is_active = TRUE
                      LIMIT 1
             ) z ON TRUE
             LEFT JOIN LATERAL (
                     SELECT device_code
                       FROM dimmer_zone_devices
                      WHERE zone_id = z.id AND is_active = TRUE
                      LIMIT 1
             ) dzd ON TRUE
            WHERE b.active IS NOT FALSE
            ORDER BY b.id"""
    )

    # Lux comes from the brain itself when one is attached: the brain
    # writes sensor_latest(sensor_type='light'), so there is nothing to
    # query for a zone with no hardware. A separately assigned lux device
    # is still honoured — it is the same shared table.
    lux_by_device: dict[str, dict] = {}
    for lr in await db.fetch(
        """SELECT d.device_code, sl.value, sl.time
             FROM sensor_latest sl
             JOIN devices d ON d.id = sl.device_id
            WHERE sl.sensor_type = 'light'"""
    ):
        lux_by_device[lr["device_code"]] = dict(lr)

    # Latest reported brightness per brain. Self-reports (failsafe) are
    # included — that is the whole point of tracking applied_pct.
    applied_by_device: dict[str, dict] = {}
    for ar in await db.fetch(
        """SELECT DISTINCT ON (device_code) device_code, applied_pct, ack_at
             FROM dimmer_power_history
            WHERE applied_pct IS NOT NULL
            ORDER BY device_code, created_at DESC, id DESC"""
    ):
        applied_by_device[ar["device_code"]] = dict(ar)

    # Every block for every active zone in one round trip, grouped in
    # Python. The blocks ARE the schedule; "what is planned right now" is
    # just whichever block covers now, so deriving it here avoids three
    # correlated subqueries that each re-scan the same rows.
    blocks_by_zone: dict[int, list[dict]] = {}
    for bl in await db.fetch(
        """SELECT sc.id, sc.zone_id, sc.start_minute, sc.end_minute,
                  sc.from_pct, sc.brightness_pct
             FROM dimmer_schedules sc
             JOIN dimmer_zones z ON z.id = sc.zone_id
            WHERE z.is_active = TRUE
            ORDER BY sc.zone_id, sc.start_minute"""
    ):
        blocks_by_zone.setdefault(bl["zone_id"], []).append(dict(bl))

    barns = []
    for r in rows:
        zone_id = r["zone_id"]
        if zone_id is None:
            state = "unset"
        elif r["enabled"]:
            state = "on"
        else:
            state = "off"
        blocks = blocks_by_zone.get(zone_id, []) if zone_id else []
        # The SAME function the dispatcher uses. This used to be a second
        # hand-written copy of "start <= now < end", and two copies of one
        # rule is how a card and a lamp end up disagreeing with no way to
        # tell which is the bug. It also interpolates now, so a ramp shows
        # its live value instead of snapping between its two endpoints.
        current = dimmer_schedule.current_block(blocks, now)
        planned_pct = (
            dimmer_schedule.pct_at(current, now) if current else None
        )
        in_ramp = bool(current) and dimmer_schedule.is_ramp(current)
        brain = r["brain_device_code"]
        lux_row = None
        if brain and brain in lux_by_device:
            lux_row = lux_by_device[brain]
        elif r["lux_device_code"] and r["lux_device_code"] in lux_by_device:
            lux_row = lux_by_device[r["lux_device_code"]]

        applied = applied_by_device.get(brain) if brain else None
        applied_at = applied["ack_at"] if applied else None
        applied_age = None
        if applied_at is not None:
            if applied_at.tzinfo is None:
                applied_at = applied_at.replace(tzinfo=timezone.utc)
            applied_age = (now_tz - applied_at).total_seconds()
        barns.append({
            "barn_id": r["barn_id"],
            "barn_name": r["barn_name"],
            "capacity": r["capacity"],
            "zone_id": zone_id,
            "zone_name": r["zone_name"],
            "color_temp_k": r["color_temp_k"],
            "enabled": r["enabled"],
            "state": state,
            "block_count": len(blocks),
            "blocks": blocks,
            # Planned, not measured — there is no dimmer hardware yet, so
            # this is what the operator scheduled, not a reading.
            "planned_pct": planned_pct,
            "planned_from_minute": current["start_minute"] if current else None,
            "planned_to_minute": current["end_minute"] if current else None,
            # True while this zone is mid-ramp, so the card can say the
            # number is travelling instead of implying it is a set point.
            "planned_in_ramp": in_ramp,
            "lux_device_code": r["lux_device_code"],
            "brain_device_code": brain,
            # None means "no reading exists". 0 means "the sensor exists
            # and read zero" — a genuinely dark barn. Rendering both as 0
            # is how a dead sensor looks like a working one.
            "lux": lux_row["value"] if lux_row else None,
            "lux_at": _isoify({"created_at": lux_row["time"]})["created_at"]
            if lux_row else None,
            "lux_state": (
                "assigned" if r["lux_device_code"]
                else ("brain" if brain else "no_device")
            ),
            "applied_pct": applied["applied_pct"] if applied else None,
            "applied_at": _isoify({"created_at": applied_at})["created_at"]
            if applied_at else None,
            "applied_stale": (
                None if applied_age is None
                else applied_age > APPLIED_STALE_S
            ),
            "zone_updated_at": _isoify(
                {"updated_at": r["zone_updated_at"]}
            )["updated_at"],
        })
    return {"barns": barns, "count": len(barns), "now_minute": now_minute}


@router.get("/zones/{zone_id}/schedule")
async def get_schedule(zone_id: int):
    """The zone's brightness blocks, ordered by start."""
    await _get_zone_or_404(zone_id)
    rows = await db.fetch(
        """SELECT id, start_minute, end_minute, from_pct, brightness_pct
             FROM dimmer_schedules WHERE zone_id = $1
            ORDER BY start_minute""",
        zone_id,
    )
    return {"zone_id": zone_id, "blocks": [dict(r) for r in rows]}


class ScheduleBlock(BaseModel):
    start_minute: int = Field(..., ge=0, le=1439)
    #: Lower bound is 0, not 1, on purpose. `end_minute = 0` is a
    #: mistyped midnight rather than nonsense, and `validate_blocks` has a
    #: sentence telling the operator to type 24:00 instead. Rejecting it
    #: here with "Input should be greater than or equal to 1" — in
    #: English, with no hint — hides the one message that would have
    #: helped. Anything genuinely out of range still fails the validator.
    end_minute: int = Field(..., ge=0, le=1440)
    #: Where the block starts. Defaults to the destination, i.e. a hold —
    #: that is what every block authored before ramps existed means, so a
    #: client that has not been updated keeps working and keeps its
    #: behaviour.
    from_pct: int = Field(None, ge=0, le=100)
    #: Where the block ends. Named for what it has always meant, so every
    #: existing query against it keeps its meaning.
    brightness_pct: int = Field(..., ge=0, le=100)


class ScheduleSave(BaseModel):
    blocks: List[ScheduleBlock] = Field(default_factory=list)


async def _write_zone_blocks(conn, zone_id: int, blocks: List[dict]) -> None:
    """Replace a zone's schedule inside an existing transaction.

    Shared by `put_schedule` and `apply_preset` so the two write paths
    cannot drift — a preset applied to a zone must land exactly as the
    same blocks typed into the editor would.
    """
    await conn.execute("DELETE FROM dimmer_schedules WHERE zone_id = $1", zone_id)
    for b in blocks:
        await conn.execute(
            """INSERT INTO dimmer_schedules
                   (zone_id, start_minute, end_minute, from_pct, brightness_pct)
               VALUES ($1, $2, $3, $4, $5)""",
            zone_id, b["start_minute"], b["end_minute"],
            b.get("from_pct", b["brightness_pct"]), b["brightness_pct"],
        )
    await conn.execute(
        "UPDATE dimmer_zones SET updated_at = now() WHERE id = $1", zone_id
    )


def _validate_or_400(blocks: List[dict]) -> None:
    """Run the shared validator, turning its messages into a 400.

    The overlap EXCLUDE constraint in migration 106 would catch an overlap
    anyway — but as a 500 carrying raw PostgreSQL DETAIL, after the DELETE
    has already run. Validating first means the operator gets a sentence
    about which two blocks collided and the zone keeps the schedule it
    already had.
    """
    errors = dimmer_schedule.validate_blocks(blocks)
    if errors:
        raise HTTPException(
            status_code=400,
            detail="; ".join(errors) if len(errors) <= 3
            else f"{len(errors)} lỗi: " + "; ".join(errors[:3]) + " …",
        )


@router.put("/zones/{zone_id}/schedule")
async def put_schedule(zone_id: int, payload: ScheduleSave):
    """Replace the whole schedule for a zone.

    Replace rather than merge: the editor is a full-day ribbon, so a
    drag that shortens one block and drops another must not silently leave
    the dropped block behind.

    All of it in one transaction. A partial write here would leave the barn
    with a schedule that contradicts what the operator just saved on
    screen.

    A block carries two ends, so `from_pct` missing means "hold at
    brightness_pct" — the exact behaviour every block had before ramps.
    """
    await _get_zone_or_404(zone_id)
    blocks = [
        {
            "start_minute": b.start_minute,
            "end_minute": b.end_minute,
            "from_pct": b.brightness_pct if b.from_pct is None else b.from_pct,
            "brightness_pct": b.brightness_pct,
        }
        for b in payload.blocks
    ]
    _validate_or_400(blocks)
    blocks.sort(key=lambda b: b["start_minute"])

    try:
        async with db.transaction() as conn:
            await _write_zone_blocks(conn, zone_id, blocks)
    except Exception as e:
        # The zone kept its previous schedule — the transaction rolled
        # back. Worth saying: this is where a CHECK or NOT NULL added by a
        # migration the code was not written against would surface, and a
        # raw 500 is how a schedule silently stops saving.
        logger.warning(
            "Dimmer schedule write failed for zone %s (%d blocks): %s",
            zone_id, len(blocks), e,
        )
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True, "zone_id": zone_id, "blocks": len(blocks)}


# ── schedule presets ────────────────────────────────────────

class PresetCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    zone_id: int
    description: Optional[str] = Field(None, max_length=300)


class PresetUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=80)
    description: Optional[str] = Field(None, max_length=300)


class PresetApply(BaseModel):
    zone_id: int


def _preset_row(r) -> dict:
    return _isoify(dict(r))


@router.get("/presets")
async def list_presets():
    """Preset names only — the block lists are not part of a picker."""
    rows = await db.fetch(
        """SELECT id, name, description,
                  jsonb_array_length(blocks) AS block_count,
                  updated_at
             FROM dimmer_schedule_presets
            WHERE is_active = TRUE
            ORDER BY name"""
    )
    presets = [_preset_row(r) for r in rows]
    return {"presets": presets, "count": len(presets)}


@router.get("/presets/{preset_id}")
async def get_preset(preset_id: int):
    row = await db.fetchrow(
        """SELECT id, name, description, blocks, created_at, updated_at
             FROM dimmer_schedule_presets
            WHERE id = $1 AND is_active = TRUE""",
        preset_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Preset {preset_id} not found")
    d = _preset_row(row)
    # jsonb comes back from asyncpg as a str, not a list.
    d["blocks"] = json.loads(d["blocks"]) if isinstance(d["blocks"], str) else d["blocks"]
    return d


@router.post("/presets", status_code=201)
async def create_preset(payload: PresetCreate):
    """Snapshot a zone's current blocks under a reusable name.

    Snapshots rather than references: a preset is meant to be applied to
    OTHER zones, so it has to be a value, not a pointer at this one's rows.
    """
    await _get_zone_or_404(payload.zone_id)
    name = payload.name.strip()

    rows = await db.fetch(
        """SELECT start_minute, end_minute, from_pct, brightness_pct
             FROM dimmer_schedules WHERE zone_id = $1 ORDER BY start_minute""",
        payload.zone_id,
    )
    blocks = [dict(r) for r in rows]
    if not blocks:
        # Saving an empty schedule as a preset would produce something that
        # looks reusable and silently blanks every zone it is applied to.
        raise HTTPException(
            status_code=400,
            detail="Zone chưa có khối lịch nào để lưu thành mô hình",
        )

    try:
        row = await db.fetchrow(
            """INSERT INTO dimmer_schedule_presets (name, description, blocks)
                 VALUES ($1, $2, $3::jsonb)
            RETURNING id, name, description, blocks, created_at, updated_at""",
            name, payload.description, json.dumps(blocks),
        )
    except Exception as e:
        if "uq_" in str(e) or "dimmer_schedule_presets_name_key" in str(e):
            raise HTTPException(status_code=409, detail=f"Mô hình '{name}' đã tồn tại")
        logger.warning("Dimmer preset insert failed for '%s': %s", name, e)
        raise HTTPException(status_code=500, detail=str(e))

    d = _preset_row(row)
    d["blocks"] = json.loads(d["blocks"]) if isinstance(d["blocks"], str) else d["blocks"]
    return d


@router.put("/presets/{preset_id}")
async def update_preset(preset_id: int, payload: PresetUpdate):
    """Rename or re-describe a preset.

    Deliberately does NOT accept new blocks. A preset whose blocks can be
    edited in place would have to be re-validated and could be applied to
    zones that already took the old version; saving over it instead keeps
    "what a zone is running now" and "what this shape is" separable.
    """
    existing = await db.fetchrow(
        "SELECT id, name FROM dimmer_schedule_presets "
        "WHERE id = $1 AND is_active = TRUE",
        preset_id,
    )
    if not existing:
        raise HTTPException(status_code=404, detail=f"Preset {preset_id} not found")

    sets, vals = [], []
    if payload.name is not None:
        sets.append(f"name = ${len(vals) + 1}")
        vals.append(payload.name.strip())
    if payload.description is not None:
        sets.append(f"description = ${len(vals) + 1}")
        vals.append(payload.description)
    if not sets:
        return await get_preset(preset_id)
    sets.append("updated_at = now()")
    vals.append(preset_id)

    try:
        await db.fetchrow(
            f"UPDATE dimmer_schedule_presets SET {', '.join(sets)} WHERE id = ${len(vals)}",
            *vals,
        )
    except Exception as e:
        if "dimmer_schedule_presets_name_key" in str(e):
            raise HTTPException(status_code=409, detail="Mô hình này đã tồn tại")
        logger.warning("Dimmer preset update failed for %s: %s", preset_id, e)
        raise HTTPException(status_code=500, detail=str(e))
    return await get_preset(preset_id)


@router.delete("/presets/{preset_id}")
async def delete_preset(preset_id: int):
    """Soft-delete a preset.

    A zone that already took this shape keeps its blocks — deleting the
    template must not reach back and blank a live barn.
    """
    row = await db.fetchrow(
        """UPDATE dimmer_schedule_presets
              SET is_active = FALSE, updated_at = now()
            WHERE id = $1 AND is_active = TRUE
        RETURNING id, name""",
        preset_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Preset {preset_id} not found")
    return {"deleted": True, "id": preset_id, "name": row["name"]}


@router.post("/presets/{preset_id}/apply")
async def apply_preset(preset_id: int, payload: PresetApply):
    """Copy a preset's blocks onto a zone, replacing what is there.

    Same shape as the schedule editor's save — validate, then DELETE and
    INSERT in one transaction — so applying a preset and typing the blocks
    by hand produce identical rows. A preset that would not survive the
    schedule endpoint is refused here too, rather than blowing up on a
    live barn.
    """
    await _get_zone_or_404(payload.zone_id)

    row = await db.fetchrow(
        "SELECT blocks FROM dimmer_schedule_presets "
        "WHERE id = $1 AND is_active = TRUE",
        preset_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Preset {preset_id} not found")

    raw = row["blocks"]
    blocks = json.loads(raw) if isinstance(raw, str) else raw
    # Normalise so a preset saved before this column existed still applies.
    for b in blocks:
        if b.get("from_pct") is None:
            b["from_pct"] = b["brightness_pct"]
    blocks = sorted(blocks, key=lambda b: b["start_minute"])
    _validate_or_400(blocks)

    try:
        async with db.transaction() as conn:
            await _write_zone_blocks(conn, payload.zone_id, blocks)
    except Exception as e:
        logger.warning(
            "Dimmer preset %s apply failed for zone %s: %s",
            preset_id, payload.zone_id, e,
        )
        raise HTTPException(status_code=500, detail=str(e))

    return {
        "ok": True, "zone_id": payload.zone_id,
        "preset_id": preset_id, "blocks": len(blocks),
    }