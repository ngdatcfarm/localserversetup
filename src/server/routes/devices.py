"""Device management API routes."""

import asyncio
import logging
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import Optional

from src.iot.device_service import device_service
from src.iot.mqtt_listener import mqtt_listener
from src.services.database.db import db
from src.sync.sync_service import sync_service
from src.server.auth import require_auth

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/devices", tags=["devices"], dependencies=[Depends(require_auth)])

# device_types.code của phao sưởi — must exist in brooder_nodes so the
# /brooder zone wizard (step 2) and HeaterController see it at all.
_BROODER_TYPE_CODE = "brooder"


async def _ensure_brooder_node(device_code: str, device_type_id: Optional[int]):
    """Auto-register devices of type 'Brooder Heating Controller' into
    brooder_nodes (defaults: no zone, enabled, delta 0).

    ON CONFLICT DO NOTHING — never clobbers zone/cycle config of a node
    that already exists (e.g. retyping an old device to brooder).
    """
    if not device_code or not device_type_id:
        return
    try:
        row = await db.fetchrow(
            "SELECT code FROM device_types WHERE id = $1", device_type_id,
        )
        if not row or row["code"] != _BROODER_TYPE_CODE:
            return
        result = await db.execute(
            """
            INSERT INTO brooder_nodes
                (device_code, enabled, is_active, fallback_delta_c, updated_at)
            VALUES ($1, TRUE, TRUE, 0.0, NOW())
            ON CONFLICT (device_code) DO NOTHING
            """,
            device_code,
        )
        if result.split()[-1] == "1":  # INSERT executed (vs DO NOTHING no-op)
            from src.iot.brooder_service import brooder_controller
            await brooder_controller._load_nodes()
            logger.info(f"Auto-registered brooder node: {device_code}")
    except Exception as e:
        # Non-fatal: device row is created; operator can still register
        # manually via POST /api/brooder/nodes.
        logger.error(f"brooder auto-register failed for {device_code}: {e}")


# ── Request Models ──────────────────────────────────

class DeviceCreateRequest(BaseModel):
    device_code: Optional[str] = None  # Auto-generate if not provided
    name: str
    device_type_id: Optional[int] = None
    barn_id: Optional[str] = None
    mqtt_topic: Optional[str] = None  # Auto-generate from device_code if not provided


class DeviceUpdateRequest(BaseModel):
    name: Optional[str] = None
    device_type_id: Optional[int] = None
    barn_id: Optional[str] = None
    mqtt_topic: Optional[str] = None
    alert_offline: Optional[bool] = None


class DeviceTypeCreateRequest(BaseModel):
    code: str
    name: str
    channel_count: int = 0
    description: Optional[str] = None


class DeviceTypeUpdateRequest(BaseModel):
    code: Optional[str] = None
    name: Optional[str] = None
    channel_count: Optional[int] = None
    description: Optional[str] = None


class ChannelConfig(BaseModel):
    channel_number: int
    function: Optional[str] = None
    name: Optional[str] = None
    gpio_pin: Optional[int] = None


# ── Device CRUD ─────────────────────────────────────

@router.get("")
async def list_devices(barn_id: str = None):
    """List all devices, optionally filter by barn."""
    return await device_service.list_all(barn_id)


@router.get("/types")
async def list_device_types():
    """List available device types."""
    return await device_service.list_types()


@router.get("/types/{type_id}")
async def get_device_type(type_id: int):
    """Get a single device type."""
    dt = await device_service.get_type(type_id)
    if not dt:
        raise HTTPException(status_code=404, detail="Device type not found")
    return dt


@router.post("/types")
async def create_device_type(req: DeviceTypeCreateRequest):
    """Create a new device type."""
    return await device_service.create_type(req.model_dump())


@router.put("/types/{type_id}")
async def update_device_type(type_id: int, req: DeviceTypeUpdateRequest):
    """Update a device type."""
    dt = await device_service.get_type(type_id)
    if not dt:
        raise HTTPException(status_code=404, detail="Device type not found")
    await device_service.update_type(type_id, req.model_dump(exclude_none=True))
    return await device_service.get_type(type_id)


@router.delete("/types/{type_id}")
async def delete_device_type(type_id: int):
    """Delete a device type (fails if devices still use it)."""
    deleted = await device_service.delete_type(type_id)
    if not deleted:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete: device type is in use or not found"
        )
    return {"ok": True}


@router.post("")
async def create_device(req: DeviceCreateRequest):
    """Register a new IoT device."""
    result = await device_service.create(req.model_dump())
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    # A new EV-Sensor must be routable on its very first reading.
    await mqtt_listener.refresh_ev_topic_cache()
    # Same for a lighting brain — its lux and dispatch ack ride a
    # different ingest branch than an ordinary sensor.
    await mqtt_listener.refresh_dimmer_topic_cache()
    # Same for a brooder heating controller — without a brooder_nodes row
    # it is invisible to the zone wizard and HeaterController.
    await _ensure_brooder_node(
        result["device"].get("device_code"), req.device_type_id,
    )
    # Sync to cloud for remote device control
    if sync_service.config.get("cloud_url"):
        asyncio.create_task(sync_service.sync_barns_and_devices())
        asyncio.create_task(sync_service.send_notification_to_cloud(
            alert_type="SYSTEM_DEVICE_CREATED",
            title="🖥️ Thiết bị mới",
            body=f"Thiết bị '{req.name}' đã được thêm vào hệ thống",
            url="/devices"
        ))
    # Send local push notification
    asyncio.create_task(_send_local_notification(
        "info",
        "Thiết bị mới",
        f"Thiết bị '{req.name}' đã được thêm vào hệ thống"
    ))
    # Forward to Cloudflare Worker relay (Telegram etc.) — fire-and-forget
    asyncio.create_task(_send_relay_notification(
        "info",
        "Thiết bị mới",
        f"Thiết bị '{req.name}' đã được thêm vào hệ thống"
    ))
    return result["device"]


async def _send_local_notification(severity: str, title: str, message: str):
    """Send notification to local subscribers."""
    try:
        from src.iot.notification_service import notification_service
        await notification_service.send_alert(severity, f"{title}: {message}")
    except Exception as e:
        logger = __import__('logging').getLogger(__name__)
        logger.debug(f"Local notification skipped: {e}")


async def _send_relay_notification(severity: str, title: str, message: str):
    """Forward to Cloudflare Worker relay (Telegram etc.) — fire-and-forget."""
    try:
        from src.iot.cf_relay import cf_relay
        await cf_relay.relay(
            alert_type="DEVICE",
            title=f"{title}: {message}",
            body=message,
            severity=severity,
            url="/devices",
        )
    except Exception as e:
        logger = __import__('logging').getLogger(__name__)
        logger.debug(f"Device CfRelay skipped: {e}")


@router.get("/{device_id}")
async def get_device(device_id: int):
    """Get device details."""
    device = await device_service.get(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return device


@router.put("/{device_id}")
async def update_device(device_id: int, req: DeviceUpdateRequest):
    """Update device configuration."""
    device = await device_service.get(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    result = await device_service.update(device_id, req.model_dump(exclude_none=True))
    # Type or mqtt_topic may have just changed (e.g. sensor → EV-Sensor,
    # or an ordinary sensor retyped to dimmer_brain). This is the most
    # likely moment for a device to enter one of the special ingest
    # branches, so neither cache may go stale here.
    await mqtt_listener.refresh_ev_topic_cache()
    await mqtt_listener.refresh_dimmer_topic_cache()
    # Retyped to brooder? Ensure the brooder_nodes row exists too.
    await _ensure_brooder_node(
        device.get("device_code"), req.device_type_id,
    )
    # Sync to cloud for remote device control
    if sync_service.config.get("cloud_url"):
        asyncio.create_task(sync_service.sync_barns_and_devices())
    return result


@router.delete("/{device_id}")
async def delete_device(device_id: int):
    """Delete a device."""
    deleted = await device_service.delete(device_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Device not found")
    # Sync to cloud for remote device control
    if sync_service.config.get("cloud_url"):
        asyncio.create_task(sync_service.sync_barns_and_devices())
    return {"ok": True}


# ── Test Command ───────────────────────────────────

@router.post("/{device_id}/test")
async def test_device(device_id: int):
    """Send test/ping command to device via MQTT."""
    result = await device_service.send_test(device_id)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.post("/ping/{device_code}")
async def ping_device(device_code: str):
    """Send ping command to device by device_code."""
    device = await device_service.get_by_code(device_code)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    result = await device_service.send_test(device["id"])
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


# ── Channels ────────────────────────────────────────

@router.get("/{device_id}/channels")
async def get_channels(device_id: int):
    """Get device channel configuration."""
    return await device_service.get_channels(device_id)


@router.put("/{device_id}/channels")
async def set_channels(device_id: int, channels: list[ChannelConfig]):
    """Set device channels (replaces all)."""
    device = await device_service.get(device_id)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return await device_service.set_channels(
        device_id, [ch.model_dump() for ch in channels]
    )


# ── Device States ───────────────────────────────────

@router.get("/{device_id}/states")
async def get_device_states(device_id: int):
    """Get current state of all channels."""
    return await device_service.get_states(device_id)
