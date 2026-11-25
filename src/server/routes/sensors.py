"""Sensor data API routes."""

import csv
import io
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from typing import Optional

from src.iot.sensor_service import sensor_service
from src.services.database.db import db
from src.utils.timezone import now_utc, now_hcm
from src.server.auth import require_auth

router = APIRouter(prefix="/api/sensors", tags=["sensors"], dependencies=[Depends(require_auth)])


@router.get("/latest")
async def get_latest(device_id: int = None, barn_id: str = None,
                     sensor_type: str = None):
    """Get latest sensor readings. Filter by device, barn, or sensor type."""
    return await sensor_service.get_latest(device_id, barn_id, sensor_type)


@router.get("/history/{device_id}/{sensor_type}")
async def get_history(device_id: int, sensor_type: str,
                      hours: int = 24, limit: int = 500):
    """Get raw sensor history for a device."""
    return await sensor_service.get_history(device_id, sensor_type, hours, limit)


@router.get("/hourly/{device_id}/{sensor_type}")
async def get_hourly(device_id: int, sensor_type: str, hours: int = 168):
    """Get hourly aggregated sensor data (7 days default)."""
    return await sensor_service.get_hourly(device_id, sensor_type, hours)


@router.get("/barn/{barn_id}")
async def get_barn_summary(barn_id: str):
    """Get latest sensor summary for a barn."""
    return await sensor_service.get_barn_summary(barn_id)


@router.get("/barns-temperature")
async def get_barns_temperature():
    """
    Get latest temperature and humidity for all barns.
    Optimized for dashboard quick-view - returns minimal data.
    """
    return await sensor_service.get_barns_temperature_summary()


@router.get("/series")
async def get_series_aggregate(sensor_type: str, range: str = 'day',
                                barn_id: str = None):
    """Time-bucketed series aggregated across devices for one sensor type.

    Drives the chart on the sensors page. range picks the bucket size:
    day | week | month | year. barn_id is optional; pass 'all' or omit to
    aggregate across every device.
    """
    return await sensor_service.get_series_aggregate(sensor_type, range, barn_id)


@router.get("/export")
async def export_barn_csv(
    barn_id: str = Query(..., description="Barn to export (e.g. barn-04)"),
    cycle_id: Optional[int] = Query(
        None, description="Export the time range of this cycle (priority over days)."
    ),
    days: Optional[int] = Query(
        None, description="Days back from now (5/10/30). Ignored if cycle_id set."
    ),
    raw: bool = Query(
        False, description="Raw readings (one row per MQTT message) instead of 30-min buckets."
    ),
):
    """Export a barn's temperature + humidity to CSV.

    Time window resolution: cycle_id > days > default 7 days.
    Cycle is bracketed as [start_date, COALESCE(end_date, NOW())] so active
    cycles get the live tail automatically.

    Filename: ``cfarm_{barn_id}_{YYYY-MM-DD}_{YYYY-MM-DD}.csv``.
    """
    if cycle_id is not None:
        cyc = await db.fetchrow(
            "SELECT barn_id, start_date, expected_end_date, actual_end_date, status "
            "FROM cycles WHERE id = $1",
            cycle_id,
        )
        if not cyc:
            raise HTTPException(status_code=404, detail=f"cycle {cycle_id} not found")
        if cyc["barn_id"] != barn_id:
            raise HTTPException(
                status_code=400,
                detail=f"cycle {cycle_id} belongs to {cyc['barn_id']}, not {barn_id}",
            )
        since = datetime.combine(cyc["start_date"], datetime.min.time(), tzinfo=timezone.utc)
        end_d = cyc["actual_end_date"] or cyc["expected_end_date"]
        if cyc["status"] == "active" or end_d is None:
            until = now_utc()  # active cycle → live tail
        else:
            until = datetime.combine(end_d, datetime.max.time(), tzinfo=timezone.utc)
        # Safety cap: cycles with missing end_date fall back to "now", but if
        # start_date is months old (legacy/abandoned cycle) the FILTER scan
        # over sensor_data times out. Clamp to actual data presence for this
        # barn: use first/last reading as the effective window. This auto-
        # shrinks legacy cycles to whatever range has data.
        span = await db.fetchrow(
            "SELECT MIN(time) AS first_t, MAX(time) AS last_t "
            "FROM sensor_data WHERE barn_id = $1",
            barn_id,
        )
        if span and span["first_t"] and span["last_t"]:
            data_first = span["first_t"]
            data_last = span["last_t"]
            if data_first.tzinfo is None:
                data_first = data_first.replace(tzinfo=timezone.utc)
            if data_last.tzinfo is None:
                data_last = data_last.replace(tzinfo=timezone.utc)
            if since < data_first:
                since = data_first
            if until > data_last:
                until = data_last
        # Belt-and-braces hard cap (60 days) — even after data clamp, a barn
        # with 6+ months of continuous dense readings can still OOM the FILTER.
        MAX_CYCLE_DAYS = 60
        if (until - since) > timedelta(days=MAX_CYCLE_DAYS):
            until = since + timedelta(days=MAX_CYCLE_DAYS)
        window_label = f"cycle{cycle_id}"
    else:
        n_days = days if days in (5, 10, 30) else 7
        until = now_utc()
        since = until - timedelta(days=n_days)
        window_label = f"{n_days}d"

    # Raw mode produces ~50K rows/day per barn (multiple devices, 5-10s
    # publish intervals). Cap to ≤ 2 days so a CSV doesn't balloon to 100MB+.
    if raw and (until - since) > timedelta(days=2):
        raise HTTPException(
            status_code=400,
            detail="Raw mode chỉ hỗ trợ tối đa 2 ngày (file quá lớn). "
                   "Dùng aggregated hoặc chọn cycle ngắn hơn.",
        )

    # Bucket size: 30 min for aggregated, raw for raw mode
    bucket = "30 minutes" if not raw else None

    payload = await sensor_service.export_barn_data(
        barn_id=barn_id,
        since=since,
        until=until,
        bucket=bucket,
        raw=raw,
    )

    # Build CSV in memory. utf-8-sig so Excel auto-detects BOM correctly when
    # double-clicked (otherwise Vietnamese diacritics in device_name show as
    # "Nhi?t ?? tr?i 4"). csv.writer quoting=QUOTE_MINIMAL handles commas in
    # any future field that might contain them.
    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_MINIMAL)
    writer.writerow(["# CFarm sensor export"])
    writer.writerow([f"# barn_id: {barn_id}"])
    writer.writerow([f"# device:  {payload['device_name']}"])
    writer.writerow([f"# window:  {since.isoformat()} → {until.isoformat()} (UTC)"])
    writer.writerow([f"# mode:    {'raw' if raw else 'aggregated ' + bucket}"])
    writer.writerow([])

    if raw:
        writer.writerow(["timestamp_VN", "sensor_type", "value", "unit", "device_name"])
        for r in payload["rows"]:
            ts_hcm = r["time"].astimezone(timezone(timedelta(hours=7)))
            writer.writerow([
                ts_hcm.strftime("%Y-%m-%d %H:%M:%S"),
                r["sensor_type"],
                f"{r['value']:.2f}" if r['value'] is not None else "",
                r["unit"] or "",
                payload["device_name"],
            ])
    else:
        writer.writerow([
            "timestamp_VN", "temp_avg", "temp_min", "temp_max",
            "hum_avg", "hum_min", "hum_max", "samples",
        ])
        for r in payload["rows"]:
            ts_hcm = r["bucket"].astimezone(timezone(timedelta(hours=7)))
            writer.writerow([
                ts_hcm.strftime("%Y-%m-%d %H:%M:%S"),
                f"{r['temp_avg']:.2f}" if r['temp_avg'] is not None else "",
                f"{r['temp_min']:.2f}" if r['temp_min'] is not None else "",
                f"{r['temp_max']:.2f}" if r['temp_max'] is not None else "",
                f"{r['hum_avg']:.2f}" if r['hum_avg'] is not None else "",
                f"{r['hum_min']:.2f}" if r['hum_min'] is not None else "",
                f"{r['hum_max']:.2f}" if r['hum_max'] is not None else "",
                r["samples"],
            ])

    filename = (
        f"cfarm_{barn_id}_{since.strftime('%Y-%m-%d')}"
        f"_{until.strftime('%Y-%m-%d')}_{window_label}.csv"
    )
    return Response(
        content="\ufeff" + buf.getvalue(),  # BOM for Excel
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-CFarm-Barn": barn_id,
            "X-CFarm-Window": window_label,
            "X-CFarm-Rows": str(len(payload["rows"])),
        },
    )
