"""Outdoor EV-Sensor API routes (ambient temp/humidity, no barn)."""

from fastapi import APIRouter, Depends, Query

from src.iot.ev_sensor_service import ev_sensor_service
from src.server.auth import require_auth

router = APIRouter(
    prefix="/api/ev-sensors",
    tags=["ev-sensors"],
    dependencies=[Depends(require_auth)],
)


@router.get("")
async def list_ev_sensors():
    """All registered EV-Sensor devices."""
    return await ev_sensor_service.get_devices()


@router.get("/latest")
async def get_latest():
    """Latest reading per EV device, each flagged `stale` if >10 min old."""
    return await ev_sensor_service.get_latest()


@router.get("/history")
async def get_history(
    hours: int = Query(24, ge=1, le=8760),
    device_id: int | None = None,
):
    """Raw EV readings over the last `hours`, newest first."""
    return await ev_sensor_service.get_history(hours, device_id)
