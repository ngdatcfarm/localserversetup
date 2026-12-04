"""Farm management API routes - barns, cycles, inventory, care operations."""

import asyncio
from datetime import date as _date, date
from fastapi import APIRouter, HTTPException, Depends, Body
from pydantic import BaseModel, Field
from typing import Optional
from enum import Enum
from starlette.requests import Request

from src.farm.farm_service import farm_service
from src.farm.barn_service import barn_service
from src.farm.cycle_service import cycle_service
from src.farm.inventory_service import inventory_service
from src.farm.care_service import care_service
from src.farm.feed_service import feed_service
from src.services.database.db import db
from src.sync.sync_service import sync_service
from src.server.auth import require_auth, require_admin
from src.utils.timezone import now_hcm

router = APIRouter(prefix="/api/farm", tags=["farm"], dependencies=[Depends(require_auth)])


# ── Enums ──────────────────────────────────────────

class WarehouseType(str, Enum):
    FEED = "feed"
    MEDICATION = "medication"
    EQUIPMENT = "equipment"
    CONSUMABLE = "consumable"
    MIXED = "mixed"

class ProductType(str, Enum):
    FEED = "feed"
    MEDICINE = "medicine"

class FeedMeal(str, Enum):
    SANG = "sang"
    TRUA = "trua"
    CHIEU = "chieu"
    TOI = "toi"
    ALL_DAY = "all_day"

class DeathCause(str, Enum):
    DISEASE = "disease"
    PREDATOR = "predator"
    HEAT = "heat"
    COLD = "cold"
    OTHER = "other"

class MedType(str, Enum):
    VACCINE = "vaccine"
    MEDICINE = "medicine"
    ANTIBIOTIC = "antibiotic"
    VITAMIN = "vitamin"
    PROBIOTIC = "probiotic"

class SaleType(str, Enum):
    SALE = "sale"
    CULL = "cull"


class ShiftType(str, Enum):
    SANG = "sang"      # Morning (< 12h)
    CHIEU = "chieu"    # Afternoon (>= 12h)
    ALL_DAY = "all_day"


# ── Request Models ──────────────────────────────────

class FarmRequest(BaseModel):
    id: str = Field(..., min_length=1, max_length=50, pattern=r"^[a-z0-9-]+$")
    name: str = Field(..., min_length=1, max_length=200)
    address: Optional[str] = Field(None, max_length=500)
    contact_name: Optional[str] = Field(None, max_length=100)
    contact_phone: Optional[str] = Field(None, max_length=20)
    contact_email: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = Field(None, max_length=1000)
    active: bool = True


class BarnRequest(BaseModel):
    id: str = Field(..., min_length=1, max_length=50, pattern=r"^[a-z0-9-]+$")
    name: str = Field(..., min_length=1, max_length=200)
    farm_id: str = Field(default="farm-01", max_length=50)
    capacity: Optional[int] = Field(None, gt=0)
    area_sqm: Optional[float] = Field(None, gt=0)
    description: Optional[str] = Field(None, max_length=1000)
    active: Optional[bool] = True


class UpdateBarnRequest(BaseModel):
    """For PUT /barns/{barn_id} - id not required in body"""
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    farm_id: Optional[str] = Field(None, max_length=50)
    capacity: Optional[int] = Field(None, gt=0)
    area_sqm: Optional[float] = Field(None, gt=0)
    description: Optional[str] = Field(None, max_length=1000)
    active: Optional[bool] = None


class CycleRequest(BaseModel):
    barn_id: str = Field(..., min_length=1, max_length=50)
    name: Optional[str] = Field(None, max_length=200)
    breed: Optional[str] = Field(None, max_length=100)
    initial_count: int = Field(..., gt=0)
    start_date: date
    expected_end_date: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=1000)
    weight_remind_days: int = Field(default=7, ge=1, le=30)


class UpdateCycleRequest(BaseModel):
    """Body for PUT /cycles/{id} — all fields optional for partial updates (e.g. editing notes)."""
    name: Optional[str] = Field(None, max_length=200)
    breed: Optional[str] = Field(None, max_length=100)
    expected_end_date: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=1000)


class WarehouseRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=50)
    name: str = Field(..., min_length=1, max_length=200)
    warehouse_type: WarehouseType = Field(default=WarehouseType.MIXED)
    barn_id: Optional[str] = Field(None, max_length=50)
    farm_id: Optional[str] = Field(default="farm-01", max_length=50)
    description: Optional[str] = Field(None, max_length=1000)
    is_central: bool = False
    active: bool = True


class ProductRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=50)
    name: str = Field(..., min_length=1, max_length=200)
    product_type: ProductType
    unit: str = Field(default="kg", max_length=20)
    description: Optional[str] = Field(None, max_length=1000)


class ImportStockRequest(BaseModel):
    warehouse_id: int = Field(..., gt=0)
    product_id: int = Field(..., gt=0)
    quantity: Optional[float] = Field(None, ge=0)  # Optional when unit_size_type='bag'
    supplier: Optional[str] = Field(None, max_length=200)
    unit_price: Optional[float] = Field(None, ge=0)
    batch_number: Optional[str] = Field(None, max_length=100)
    expiry_date: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=500)
    unit_size: Optional[float] = None  # Số bao (nếu nhập bằng bao)
    unit_size_type: Optional[str] = 'kg'  # 'bag' hoặc 'kg'
    unit: Optional[str] = Field(None, max_length=50)        # đơn vị mua ('kg', 'goi', 'chai'...)
    total_price: Optional[float] = Field(None, ge=0)        # tổng tiền VND — backend suy unit_price đ/kg


class ExportStockRequest(BaseModel):
    warehouse_id: int = Field(..., gt=0)
    product_id: int = Field(..., gt=0)
    quantity: Optional[float] = Field(None, ge=0)  # Optional when unit_size_type='bag'
    notes: Optional[str] = Field(None, max_length=500)
    unit_size: Optional[float] = None  # Số bao (nếu xuất bằng bao)
    unit_size_type: Optional[str] = 'kg'  # 'bag' hoặc 'kg'
    export_type: Optional[str] = Field(None, max_length=30)  # ban | het_han | dung


class StocktakeItem(BaseModel):
    product_id: int = Field(..., gt=0)
    physical_kg: float = Field(..., ge=0)  # số thực đếm được (kg)


class StocktakeRequest(BaseModel):
    warehouse_id: int = Field(..., gt=0)
    cycle_id: Optional[int] = Field(None, gt=0)
    reason: Optional[str] = Field(None, max_length=500)
    items: list[StocktakeItem] = Field(..., min_length=1)


class TransferStockRequest(BaseModel):
    from_warehouse_id: int = Field(..., gt=0)
    to_warehouse_id: int = Field(..., gt=0)
    product_id: int = Field(..., gt=0)
    quantity: Optional[float] = Field(None, ge=0)  # Optional when unit_size_type='bag'
    notes: Optional[str] = Field(None, max_length=500)
    unit_size: Optional[float] = None  # Số bao (nếu chuyển bằng bao)
    unit_size_type: Optional[str] = 'kg'  # 'bag' hoặc 'kg'


class FeedLogRequest(BaseModel):
    cycle_id: int = Field(..., gt=0)
    barn_id: str = Field(..., min_length=1, max_length=50)
    feed_date: date
    meal: FeedMeal = Field(default=FeedMeal.ALL_DAY)
    product_id: Optional[int] = Field(None, gt=0)
    feed_type_id: Optional[int] = Field(None, gt=0)
    bags: Optional[float] = Field(None, ge=0)  # số bao (ghi song song với kg)
    quantity: float = Field(..., gt=0)
    remaining: Optional[float] = Field(None, ge=0)
    warehouse_id: Optional[int] = Field(None, gt=0)
    notes: Optional[str] = Field(None, max_length=500)


class DeathLogRequest(BaseModel):
    cycle_id: int = Field(..., gt=0)
    barn_id: str = Field(..., min_length=1, max_length=50)
    death_date: date
    count: int = Field(..., gt=0)
    cause: Optional[DeathCause] = None
    symptoms: Optional[str] = Field(None, max_length=500)
    notes: Optional[str] = Field(None, max_length=500)
    shift: Optional[ShiftType] = Field(default=ShiftType.ALL_DAY)


class MedicationLogRequest(BaseModel):
    cycle_id: int = Field(..., gt=0)
    barn_id: str = Field(..., min_length=1, max_length=50)
    med_date: date
    med_type: MedType
    product_id: Optional[int] = Field(None, gt=0)
    quantity: Optional[float] = Field(None, gt=0)
    method: Optional[str] = Field(None, max_length=50)
    warehouse_id: Optional[int] = Field(None, gt=0)
    purpose: Optional[str] = Field(None, max_length=200)
    notes: Optional[str] = Field(None, max_length=500)
    shift: Optional[ShiftType] = Field(default=ShiftType.ALL_DAY)
    unit: Optional[str] = Field(None, max_length=20)
    custom_name: Optional[str] = Field(None, max_length=200)


class WeightSample(BaseModel):
    weight_g: float = Field(..., gt=0)
    gender: Optional[str] = Field(None, max_length=20)


class WeightLogRequest(BaseModel):
    cycle_id: int = Field(..., gt=0)
    barn_id: str = Field(..., min_length=1, max_length=50)
    weigh_date: date
    sample_count: int = Field(..., gt=0)
    total_weight: float = Field(..., gt=0)
    min_weight: Optional[float] = Field(None, ge=0)
    max_weight: Optional[float] = Field(None, ge=0)
    uniformity: Optional[float] = Field(None, ge=0, le=100)
    samples: Optional[list[WeightSample]] = Field(default_factory=list)
    notes: Optional[str] = Field(None, max_length=500)


class SaleLogRequest(BaseModel):
    cycle_id: int = Field(..., gt=0)
    barn_id: str = Field(..., min_length=1, max_length=50)
    sale_date: date
    count: int = Field(..., gt=0)
    total_weight: Optional[float] = Field(None, gt=0)
    avg_weight: Optional[float] = Field(None, gt=0)
    unit_price: Optional[float] = Field(None, ge=0)
    total_amount: Optional[float] = Field(None, ge=0)
    buyer: Optional[str] = Field(None, max_length=200)
    sale_type: SaleType = Field(default=SaleType.SALE)
    notes: Optional[str] = Field(None, max_length=500)


class WaterLogRequest(BaseModel):
    cycle_id: int = Field(..., gt=0)
    barn_id: str = Field(..., min_length=1, max_length=50)
    water_date: date
    consumption_liters: Optional[float] = Field(None, gt=0)
    medicated: bool = Field(default=False)
    notes: Optional[str] = Field(None, max_length=500)
    shift: Optional[ShiftType] = Field(default=ShiftType.ALL_DAY)


class HealthLogRequest(BaseModel):
    cycle_id: int = Field(..., gt=0)
    barn_id: Optional[str] = Field(None, min_length=1, max_length=50)
    recorded_at: Optional[date] = Field(None)
    day_age: Optional[int] = Field(None, ge=0)
    severity: Optional[str] = Field(None, max_length=20)  # normal, mild, severe
    symptoms: Optional[str] = Field(None, max_length=1000)
    health_flags: Optional[list[str]] = Field(default_factory=list)  # cough, diarrhea, lethargy, respiratory
    notes: Optional[str] = Field(None, max_length=500)


class CloseCycleRequest(BaseModel):
    """Body for POST /cycles/{id}/close — replaces old query-param contract."""
    end_date: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=1000)
    force: bool = False


class ReopenCycleRequest(BaseModel):
    """Body for POST /cycles/{id}/reopen — requires explicit confirm=True."""
    confirm: bool = False


# ══════════════════════════════════════════════════════
# FARMS
# ══════════════════════════════════════════════════════

@router.get("/farms")
async def list_farms(active_only: bool = True):
    """List all farms."""
    return await farm_service.list_all(active_only)


@router.post("/farms")
async def create_farm(req: FarmRequest):
    """Create a new farm."""
    result = await farm_service.create(req.model_dump())
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result["farm"]


@router.get("/farms/{farm_id}")
async def get_farm(farm_id: str):
    """Get farm details with barn and warehouse counts."""
    farm = await farm_service.get_summary(farm_id)
    if not farm:
        raise HTTPException(status_code=404, detail="Farm not found")
    return farm


@router.put("/farms/{farm_id}")
async def update_farm(farm_id: str, req: FarmRequest):
    """Update farm fields."""
    result = await farm_service.update(farm_id, req.model_dump(exclude_none=True))
    if not result["ok"]:
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result["farm"]


@router.delete("/farms/{farm_id}")
async def delete_farm(farm_id: str):
    """Delete a farm. Cannot delete if farm has barns or warehouses."""
    result = await farm_service.delete(farm_id)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result


# ══════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════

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
            alert_type="FARM",
            title=f"{title}: {message}",
            body=message,
            severity=severity,
            url="/farm",
        )
    except Exception as e:
        logger = __import__('logging').getLogger(__name__)
        logger.debug(f"Farm CfRelay skipped: {e}")


# ══════════════════════════════════════════════════════
# BARNS
# ══════════════════════════════════════════════════════

@router.get("/barns")
async def list_barns(farm_id: str = None, active_only: bool = True):
    """List barns, optionally filtered by farm_id."""
    return await barn_service.list_all(farm_id, active_only)


@router.post("/barns")
async def create_barn(req: BarnRequest):
    result = await barn_service.create(req.model_dump())
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result.get("message"))
    # Sync to cloud for remote device control
    if sync_service.config.get("cloud_url"):
        asyncio.create_task(sync_service.sync_barns_and_devices())
        asyncio.create_task(sync_service.send_notification_to_cloud(
            alert_type="SYSTEM_BARN_CREATED",
            title="🏠 Chuồng mới",
            body=f"Chuồng '{req.name}' ({req.id}) đã được thêm vào hệ thống",
            url="/barns"
        ))
    # Send local push notification
    asyncio.create_task(_send_local_notification(
        "info",
        "Chuồng mới",
        f"Chuồng '{req.name}' ({req.id}) đã được thêm"
    ))
    # Forward to Cloudflare Worker relay (Telegram etc.) — fire-and-forget
    asyncio.create_task(_send_relay_notification(
        "info",
        "Chuồng mới",
        f"Chuồng '{req.name}' ({req.id}) đã được thêm"
    ))
    return result["barn"]


@router.get("/barns/{barn_id}")
async def get_barn(barn_id: str):
    barn = await barn_service.get_summary(barn_id)
    if not barn:
        raise HTTPException(status_code=404, detail="Barn not found")
    return barn


@router.put("/barns/{barn_id}")
async def update_barn(barn_id: str, req: UpdateBarnRequest):
    result = await barn_service.update(barn_id, req.model_dump(exclude_none=True))
    if not result["ok"]:
        raise HTTPException(status_code=404, detail=result.get("message"))
    # Sync to cloud for remote device control
    if sync_service.config.get("cloud_url"):
        asyncio.create_task(sync_service.sync_barns_and_devices())
    return result["barn"]


@router.delete("/barns/{barn_id}")
async def delete_barn(barn_id: str):
    """Delete a barn. Cannot delete if barn has an active cycle."""
    result = await barn_service.delete(barn_id)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result


# ══════════════════════════════════════════════════════
# CYCLES
# ══════════════════════════════════════════════════════

@router.get("/cycles")
async def list_cycles(barn_id: str = None, status: str = None):
    return await cycle_service.list_all(barn_id, status)


@router.post("/cycles")
async def create_cycle(req: CycleRequest):
    result = await cycle_service.create(req.model_dump())
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result.get("message"))

    cycle = result["cycle"]
    cycle_name = cycle.get('code', cycle.get('name', 'N/A'))
    # Send notification
    if sync_service.config.get("cloud_url"):
        asyncio.create_task(sync_service.send_notification_to_cloud(
            alert_type="SYSTEM_CYCLE_CREATED",
            title="📋 Cycle mới",
            body=f"Cycle '{cycle_name}' đã được tạo cho chuồng {req.barn_id}",
            url=f"/cycles/{cycle.get('id')}"
        ))
        # Check if barn has bat configuration
        asyncio.create_task(_check_barn_bat_config(req.barn_id))

    # Send local push notification
    asyncio.create_task(_send_local_notification(
        "info",
        "Cycle mới",
        f"Cycle '{cycle_name}' đã được tạo cho chuồng {req.barn_id}"
    ))
    # Forward to Cloudflare Worker relay (Telegram etc.) — fire-and-forget
    asyncio.create_task(_send_relay_notification(
        "info",
        "Cycle mới",
        f"Cycle '{cycle_name}' đã được tạo cho chuồng {req.barn_id}"
    ))

    return cycle


async def _check_barn_bat_config(barn_id: str):
    """Check if barn has bat configuration and notify if not."""
    try:
        bats = await db.fetch("SELECT id FROM bats WHERE barn_id = $1 LIMIT 1", barn_id)
        if not bats:
            await sync_service.send_notification_to_cloud(
                alert_type="SYSTEM_BARN_MISSING_BATS",
                title="⚠️ Chuồng chưa cấu hình bạt",
                body=f"Chuồng {barn_id} chưa có cấu hình bạt thông gió. Vui lòng cài đặt để điều khiển thông gió.",
                url="/bats"
            )
            # Also send local notification
            await _send_local_notification(
                "warning",
                "Chuồng chưa cấu hình bạt",
                f"Chuồng {barn_id} chưa có cấu hình bạt thông gió"
            )
            # Forward to Cloudflare Worker relay (Telegram etc.) — fire-and-forget
            await _send_relay_notification(
                "warning",
                "Chuồng chưa cấu hình bạt",
                f"Chuồng {barn_id} chưa có cấu hình bạt thông gió"
            )
    except Exception as e:
        logger = __import__('logging').getLogger(__name__)
        logger.error(f"Failed to check barn bat config: {e}")


@router.get("/cycles/{cycle_id}")
async def get_cycle(cycle_id: int):
    cycle = await cycle_service.get(cycle_id)
    if not cycle:
        raise HTTPException(status_code=404, detail="Cycle not found")
    return cycle


@router.get("/cycles/{cycle_id}/dashboard")
async def get_cycle_dashboard(cycle_id: int):
    """Get cycle overview with all KPIs."""
    data = await cycle_service.get_dashboard(cycle_id)
    if not data:
        raise HTTPException(status_code=404, detail="Cycle not found")
    return data


@router.put("/cycles/{cycle_id}")
async def update_cycle(cycle_id: int, req: UpdateCycleRequest):
    return await cycle_service.update(cycle_id, req.model_dump(exclude_none=True))


@router.post("/cycles/{cycle_id}/close")
async def close_cycle(cycle_id: int, req: CloseCycleRequest):
    """Close a cycle. Sets status='closed', actual_end_date, final_quantity.

    Body: { end_date?: YYYY-MM-DD, notes?: str, force?: bool }
    """
    result = await cycle_service.close(
        cycle_id,
        end_date=req.end_date,
        notes=req.notes,
        force=req.force,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result


@router.post("/cycles/{cycle_id}/reopen", dependencies=[Depends(require_admin)])
async def reopen_cycle(cycle_id: int, req: ReopenCycleRequest = Body(default_factory=ReopenCycleRequest)):
    """Reopen a closed cycle (admin only). Resets status='active', clears end_date + final_quantity."""
    result = await cycle_service.reopen(cycle_id, confirm=req.confirm)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result


@router.get("/cycles/{cycle_id}/summary")
async def get_cycle_summary(cycle_id: int):
    """Get aggregate KPIs + condensed view for a cycle (active or closed).

    Returns the cycle row enriched with: alive_count, total_deaths, total_feed_kg,
    total_med_count, total_water_liters, total_weight_sessions, total_sold,
    total_weight_kg, total_revenue, mortality_rate, fcr, latest_weight, duration_days.
    """
    data = await cycle_service.get_summary(cycle_id)
    if not data:
        raise HTTPException(status_code=404, detail="Cycle not found")
    return data


@router.get("/cycles/{cycle_id}/snapshots")
async def get_daily_snapshots(cycle_id: int, days: int = 30):
    return await cycle_service.get_daily_snapshots(cycle_id, days)


# ══════════════════════════════════════════════════════
# INVENTORY (Kho)
# ══════════════════════════════════════════════════════

@router.get("/warehouses")
async def list_warehouses(warehouse_type: str = None, barn_id: str = None, farm_id: str = None):
    """List warehouses with optional filters."""
    return await inventory_service.list_warehouses(warehouse_type, barn_id, farm_id)


@router.post("/warehouses")
async def create_warehouse(req: WarehouseRequest):
    result = await inventory_service.create_warehouse(req.model_dump())
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result["warehouse"]


@router.get("/warehouses/{warehouse_id}")
async def get_warehouse(warehouse_id: str):
    """Get warehouse details."""
    wh = await inventory_service.get_warehouse(warehouse_id)
    if not wh:
        raise HTTPException(status_code=404, detail="Warehouse not found")
    return wh


@router.put("/warehouses/{warehouse_id}")
async def update_warehouse(warehouse_id: str, req: WarehouseRequest):
    """Update warehouse."""
    result = await inventory_service.update_warehouse(warehouse_id, req.model_dump(exclude_none=True))
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result["warehouse"]


@router.delete("/warehouses/{warehouse_id}")
async def delete_warehouse(warehouse_id: str):
    """Delete warehouse. Cannot delete if has inventory."""
    result = await inventory_service.delete_warehouse(warehouse_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result


# ── Warehouse Zones ────────────────────────────────────

@router.get("/warehouse-zones")
async def list_warehouse_zones(warehouse_id: str = None):
    """List warehouse zones."""
    return await inventory_service.list_warehouse_zones(warehouse_id)


@router.post("/warehouse-zones")
async def create_warehouse_zone(warehouse_id: int, name: str, zone_type: str = "storage"):
    """Create a warehouse zone."""
    result = await inventory_service.create_warehouse_zone({
        "warehouse_id": warehouse_id,
        "name": name,
        "zone_type": zone_type,
    })
    return result["zone"]


@router.delete("/warehouse-zones/{zone_id}")
async def delete_warehouse_zone(zone_id: int):
    """Delete a warehouse zone."""
    result = await inventory_service.delete_warehouse_zone(zone_id)
    return result


@router.get("/products")
async def list_products(product_type: str = None):
    return await inventory_service.list_products(product_type)


@router.post("/products")
async def create_product(req: ProductRequest):
    result = await inventory_service.create_product(req.model_dump())
    return result["product"]


class UpdateProductRequest(BaseModel):
    """PUT /products/{id} — tất cả field optional (partial update)."""
    code: Optional[str] = Field(None, min_length=1, max_length=50)
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    product_type: Optional[ProductType] = None
    unit: Optional[str] = Field(None, max_length=20)
    description: Optional[str] = Field(None, max_length=1000)
    active: Optional[bool] = None
    min_stock_alert: Optional[float] = Field(None, ge=0)  # form inventory.js có ô này


@router.put("/products/{product_id}")
async def update_product(product_id: int, req: UpdateProductRequest):
    """Sửa sản phẩm — frontend (inventory.js) đã gọi API này từ lâu (PUT từng trả 405)."""
    result = await inventory_service.update_product(
        product_id, req.model_dump(exclude_unset=True))
    if not result["ok"]:
        raise HTTPException(result.get("status", 400), result["message"])
    return result["product"]


@router.delete("/products/{product_id}")
async def delete_product(product_id: int):
    """Xóa sản phẩm — chỉ khi không còn dòng tham chiếu (13 bảng), ngược lại 409."""
    result = await inventory_service.delete_product(product_id)
    if not result["ok"]:
        raise HTTPException(result.get("status", 400), result["message"])
    return result


@router.get("/inventory")
async def get_stock(warehouse_id: int = None, product_type: str = None):
    return await inventory_service.get_stock(warehouse_id, product_type)


@router.post("/inventory/import")
async def import_stock(req: ImportStockRequest):
    result = await inventory_service.import_stock(req.model_dump())
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.post("/inventory/export")
async def export_stock(req: ExportStockRequest):
    result = await inventory_service.export_stock(req.model_dump())
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.post("/inventory/transfer")
async def transfer_stock(req: TransferStockRequest):
    result = await inventory_service.transfer_stock(req.model_dump())
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.get("/inventory/transactions")
async def get_transactions(warehouse_id: int = None, product_id: int = None,
                           limit: int = 50):
    return await inventory_service.get_transactions(warehouse_id, product_id, limit)


@router.post("/inventory/stocktake")
async def stocktake(req: StocktakeRequest, user: dict = Depends(require_auth)):
    """Kiểm kê cuối đàn — ghi diff sổ-vs-thực thành dòng import/export."""
    result = await inventory_service.stocktake_adjust(
        req.model_dump(), created_by=user.get("username"))
    if not result["ok"]:
        raise HTTPException(result.get("status", 400), result["message"])
    return result


@router.delete("/inventory/transactions/{txn_id}")
async def reverse_inventory_transaction(txn_id: int, user: dict = Depends(require_auth)):
    """Hủy giao dịch bằng dòng đối ứng (không xóa cứng — lịch sử giữ nguyên)."""
    result = await inventory_service.reverse_transaction(
        txn_id, created_by=user.get("username"))
    if not result["ok"]:
        raise HTTPException(result.get("status", 400), result["message"])
    return result


# ══════════════════════════════════════════════════════
# CARE: FEED (Cho ăn)
# ══════════════════════════════════════════════════════

@router.post("/care/feed")
async def log_feed(req: FeedLogRequest):
    result = await care_service.log_feed(req.model_dump())
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.get("/care/feed/{cycle_id}")
async def get_feeds(cycle_id: int, days: int = 30,
                    date_from: Optional[str] = None, date_to: Optional[str] = None):
    return await care_service.get_feeds(cycle_id, days, date_from, date_to)


@router.get("/care/feed/{cycle_id}/daily")
async def get_daily_feed(cycle_id: int, days: int = 30):
    return await care_service.get_daily_feed_summary(cycle_id, days)


@router.delete("/care/feed/{feed_id}")
async def delete_feed(feed_id: int):
    """Delete a feed log and restore inventory."""
    result = await care_service.delete_feed(feed_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


# ══════════════════════════════════════════════════════
# CARE: MORTALITY (Tử vong)
# ══════════════════════════════════════════════════════

@router.post("/care/death")
async def log_death(req: DeathLogRequest):
    result = await care_service.log_death(req.model_dump())
    return result


@router.get("/care/death/{cycle_id}")
async def get_deaths(cycle_id: int, days: int = 30,
                     date_from: Optional[str] = None, date_to: Optional[str] = None):
    return await care_service.get_deaths(cycle_id, days, date_from, date_to)


@router.get("/care/death/{cycle_id}/daily")
async def get_daily_deaths(cycle_id: int, days: int = 30):
    return await care_service.get_daily_death_summary(cycle_id, days)


@router.delete("/care/death/{death_id}")
async def delete_death(death_id: int):
    """Delete a death log and restore cycle count."""
    result = await care_service.delete_death(death_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


# ══════════════════════════════════════════════════════
# CARE: MEDICATION (Thuốc/Vaccine)
# ══════════════════════════════════════════════════════

@router.post("/care/medication")
async def log_medication(req: MedicationLogRequest):
    result = await care_service.log_medication(req.model_dump())
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result


@router.get("/care/medication/suggestions")
async def get_medication_suggestions(barn_id: str, limit: int = 20):
    """Get distinct medication names used in a barn for suggestions."""
    return await care_service.get_medication_suggestions(barn_id, limit)


@router.get("/care/medication/{cycle_id}")
async def get_medications(cycle_id: int,
                          date_from: Optional[str] = None, date_to: Optional[str] = None):
    return await care_service.get_medications(cycle_id, date_from, date_to)


@router.delete("/care/medication/{med_id}")
async def delete_medication(med_id: int):
    """Delete a medication log and restore inventory."""
    result = await care_service.delete_medication(med_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


# ══════════════════════════════════════════════════════
# CARE: WEIGHT (Cân trọng lượng)
# ══════════════════════════════════════════════════════

@router.post("/care/weight")
async def log_weight(req: WeightLogRequest):
    result = await care_service.log_weight(req.model_dump())
    return result


@router.get("/care/weight/{cycle_id}")
async def get_weights(cycle_id: int):
    return await care_service.get_weights(cycle_id)


@router.delete("/care/weight/{weight_id}")
async def delete_weight(weight_id: int):
    """Delete a weight log."""
    result = await care_service.delete_weight(weight_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


@router.get("/care/weight/reminders")
async def get_weight_reminders(cycle_id: int = None):
    return await care_service.get_weight_reminders(cycle_id)


@router.put("/care/weight/reminders/{cycle_id}")
async def update_weight_reminder(cycle_id: int, remind_every_days: int = None,
                                  next_remind_date: date = None,
                                  enabled: bool = None):
    return await care_service.update_weight_reminder(cycle_id, {
        "remind_every_days": remind_every_days,
        "next_remind_date": next_remind_date,
        "enabled": enabled,
    })


# ══════════════════════════════════════════════════════
# CARE: SALES (Xuất bán)
# ══════════════════════════════════════════════════════

@router.post("/care/sale")
async def log_sale(req: SaleLogRequest):
    result = await care_service.log_sale(req.model_dump())
    return result


@router.get("/care/sale/{cycle_id}")
async def get_sales(cycle_id: int):
    return await care_service.get_sales(cycle_id)


@router.delete("/care/sale/{sale_id}")
async def delete_sale(sale_id: int):
    """Delete a sale log and restore cycle count."""
    result = await care_service.delete_sale(sale_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


# ══════════════════════════════════════════════════════
# CARE: WATER LOGS (Nước uống)
# ══════════════════════════════════════════════════════

@router.post("/care/water")
async def log_water(req: WaterLogRequest):
    result = await care_service.log_water(req.model_dump())
    return result


@router.get("/care/water/{cycle_id}")
async def get_water_logs(cycle_id: int, days: int = 30,
                         date_from: Optional[str] = None, date_to: Optional[str] = None):
    return await care_service.get_water_logs(cycle_id, days, date_from, date_to)


@router.delete("/care/water/{water_id}")
async def delete_water(water_id: int):
    """Delete a water log."""
    result = await care_service.delete_water(water_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


# ══════════════════════════════════════════════════════
# CARE: HEALTH NOTES (Sức khỏe)
# ══════════════════════════════════════════════════════

@router.post("/care/health")
async def log_health(req: HealthLogRequest):
    result = await care_service.log_health(req.model_dump())
    return result


@router.get("/care/health/{cycle_id}")
async def get_health_notes(cycle_id: int, days: int = 30,
                           date_from: Optional[str] = None, date_to: Optional[str] = None):
    return await care_service.get_health_notes(cycle_id, days, date_from, date_to)


@router.post("/care/health/{note_id}/resolve")
async def resolve_health_note(note_id: int):
    """Mark a health note as resolved."""
    result = await care_service.resolve_health_note(note_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


@router.delete("/care/health/{note_id}")
async def delete_health(note_id: int):
    """Delete a health note."""
    result = await care_service.delete_health(note_id)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


# ══════════════════════════════════════════════════════
# CARE: TIMELINE (Merged view)
# ══════════════════════════════════════════════════════

@router.get("/care/timeline")
async def get_timeline(cycle_id: int, type: str = None,
                       date_from: str = None, date_to: str = None,
                       limit: int = 100):
    """Get a merged timeline of all care events for a cycle."""
    return await care_service.get_timeline(cycle_id, type, date_from, date_to, limit)


# ══════════════════════════════════════════════════════
# CARE: CALENDAR HEATMAP
# ══════════════════════════════════════════════════════

@router.get("/care/calendar")
async def get_care_calendar(cycle_id: int, month: str = None):
    """Per-day classification for a calendar heatmap.

    `month` is an ISO date string (any day in target month, e.g. '2026-09-01').
    Defaults to the current HCM month if not supplied.

    Each day has: has_feed_sang, has_feed_chieu, has_med_sang, has_med_chieu,
    has_mixed_med (trộn cám), death_count, water_liters, in_range.
    """
    # Validate cycle exists
    cycle = await db.fetchrow(
        "SELECT id FROM cycles WHERE id = $1", cycle_id,
    )
    if not cycle:
        raise HTTPException(status_code=404, detail="Cycle not found")

    # Default month to current HCM month
    if not month:
        today = now_hcm()
        month = f"{today.year}-{today.month:02d}-01"

    try:
        # Validate month format (use _date alias; the param name 'month' is safe)
        _date.fromisoformat(month)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid month format (use YYYY-MM-DD)")

    return await care_service.get_calendar(cycle_id, month)


@router.get("/care/day")
async def get_care_day_detail(cycle_id: int, date: str):
    """Get feeds/meds/deaths/water bucketed by sang/chieu for one day.

    NOTE: The `date` param name shadows the imported `date` class inside this
    function. Use `_date` (alias) to access the class.
    """
    cycle = await db.fetchrow(
        "SELECT id FROM cycles WHERE id = $1", cycle_id,
    )
    if not cycle:
        raise HTTPException(status_code=404, detail="Cycle not found")

    try:
        _date.fromisoformat(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format (use YYYY-MM-DD)")

    return await care_service.get_day_detail(cycle_id, date)


# ══════════════════════════════════════════════════════
# BARN DEFAULT WAREHOUSES
# ══════════════════════════════════════════════════════

class BarnDefaultWarehouseRequest(BaseModel):
    warehouse_type: str = Field(..., pattern=r"^(feed|medication)$")
    warehouse_id: int = Field(..., gt=0)


@router.get("/barns/{barn_id}/default-warehouses")
async def list_barn_default_warehouses(barn_id: str):
    """List all default warehouse assignments for a barn."""
    return await inventory_service.list_default_warehouses(barn_id)


@router.post("/barns/{barn_id}/default-warehouses")
async def set_barn_default_warehouse(barn_id: str, req: BarnDefaultWarehouseRequest):
    """Set the default warehouse for a barn + warehouse_type combination."""
    result = await inventory_service.set_default_warehouse(
        barn_id, req.warehouse_type, req.warehouse_id
    )
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result["default_warehouse"]


@router.delete("/barns/{barn_id}/default-warehouses/{warehouse_type}")
async def delete_barn_default_warehouse(barn_id: str, warehouse_type: str):
    """Remove a default warehouse assignment."""
    result = await inventory_service.delete_default_warehouse(barn_id, warehouse_type)
    return result


# ══════════════════════════════════════════════════════
# SUGGESTED WAREHOUSES
# ══════════════════════════════════════════════════════

@router.get("/barns/{barn_id}/suggested-warehouses")
async def get_suggested_warehouses(barn_id: str):
    """Get suggested feed and medication warehouses for a barn with current stock levels.

    Returns:
    - feed_warehouse: default feed warehouse with current stock for feed products
    - medication_warehouse: default medication warehouse with current stock for medication products
    - Each includes: warehouse details + stock levels (quantity vs min_stock_alert)
    """
    # Validate barn exists
    barn = await db.fetchrow("SELECT * FROM barns WHERE id = $1", barn_id)
    if not barn:
        raise HTTPException(status_code=404, detail="Barn not found")

    result = {"barn_id": barn_id, "feed_warehouse": None, "medication_warehouse": None}

    # Get feed warehouse
    feed_default = await inventory_service.get_default_warehouse(barn_id, "feed")
    if feed_default:
        stock_rows = await db.fetch(
            """SELECT i.*, p.name as product_name, p.product_type, p.unit,
                      p.min_stock_alert, p.reorder_point
               FROM inventory i
               JOIN products p ON i.product_id = p.id
               WHERE i.warehouse_id = $1 AND p.product_type = 'feed'
               ORDER BY p.name""",
            feed_default["warehouse_id"],
        )
        feed_default["stock"] = [dict(r) for r in stock_rows]
        feed_default["total_quantity"] = sum(r["quantity"] or 0 for r in stock_rows)
        feed_default["low_stock_items"] = sum(
            1 for r in stock_rows if r["quantity"] and r["min_stock_alert"] and r["quantity"] <= r["min_stock_alert"]
        )
        result["feed_warehouse"] = feed_default

    # Get medication warehouse
    med_default = await inventory_service.get_default_warehouse(barn_id, "medication")
    if med_default:
        stock_rows = await db.fetch(
            """SELECT i.*, p.name as product_name, p.product_type, p.unit,
                      p.min_stock_alert, p.reorder_point
               FROM inventory i
               JOIN products p ON i.product_id = p.id
               WHERE i.warehouse_id = $1 AND p.product_type IN ('medication', 'medicine')
               ORDER BY p.name""",
            med_default["warehouse_id"],
        )
        med_default["stock"] = [dict(r) for r in stock_rows]
        med_default["total_quantity"] = sum(r["quantity"] or 0 for r in stock_rows)
        med_default["low_stock_items"] = sum(
            1 for r in stock_rows if r["quantity"] and r["min_stock_alert"] and r["quantity"] <= r["min_stock_alert"]
        )
        result["medication_warehouse"] = med_default

    return result


# ══════════════════════════════════════════════════════
# INVENTORY ALERTS
# ══════════════════════════════════════════════════════

@router.get("/inventory/alerts")
async def get_inventory_alerts(
    warehouse_id: int = None,
    alert_type: str = None,
    unacknowledged_only: bool = True,
):
    """Get inventory alerts, optionally filtered."""
    return await inventory_service.get_active_alerts(
        warehouse_id=warehouse_id,
        alert_type=alert_type,
        unacknowledged_only=unacknowledged_only,
    )


@router.post("/inventory/alerts/check")
async def check_low_stock_alerts(warehouse_id: int = None):
    """Manually trigger low stock check and return triggered alerts."""
    return await inventory_service.check_low_stock_alerts(warehouse_id)


@router.post("/inventory/alerts/{alert_id}/acknowledge")
async def acknowledge_alert(alert_id: int, acknowledged_by: str = None):
    """Acknowledge an inventory alert."""
    result = await inventory_service.acknowledge_alert(alert_id, acknowledged_by)
    if not result["ok"]:
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result["alert"]


@router.post("/inventory/alerts/{alert_id}/resolve")
async def resolve_alert(alert_id: int):
    """Resolve an inventory alert (acknowledge + mark resolved)."""
    result = await inventory_service.resolve_alert(alert_id)
    if not result["ok"]:
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result["alert"]


@router.delete("/inventory/alerts/{alert_id}")
async def delete_alert(alert_id: int):
    """Soft-delete an inventory alert."""
    result = await inventory_service.delete_alert(alert_id)
    if not result["ok"]:
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result["alert"]


# ══════════════════════════════════════════════════════
# INVENTORY ALERT RULES
# ══════════════════════════════════════════════════════

@router.get("/inventory/alerts/rules")
async def list_alert_rules(
    warehouse_id: int = None,
    product_id: int = None,
    barn_id: str = None,
    enabled: bool = None,
):
    """List inventory alert rules with optional filters."""
    return await inventory_service.list_alert_rules(
        warehouse_id=warehouse_id,
        product_id=product_id,
        barn_id=barn_id,
        enabled=enabled,
    )


@router.post("/inventory/alerts/rules")
async def create_alert_rule(request: Request):
    """Create an inventory alert rule."""
    data = await request.json()
    result = await inventory_service.create_alert_rule(data)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result["rule"]


@router.get("/inventory/alerts/rules/{rule_id}")
async def get_alert_rule(rule_id: int):
    """Get a single inventory alert rule."""
    rule = await inventory_service.get_alert_rule(rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    return rule


@router.put("/inventory/alerts/rules/{rule_id}")
async def update_alert_rule(rule_id: int, request: Request):
    """Update an inventory alert rule."""
    data = await request.json()
    result = await inventory_service.update_alert_rule(rule_id, data)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result["rule"]


@router.delete("/inventory/alerts/rules/{rule_id}")
async def delete_alert_rule(rule_id: int):
    """Delete an inventory alert rule."""
    result = await inventory_service.delete_alert_rule(rule_id)
    if not result["ok"]:
        raise HTTPException(status_code=404, detail=result.get("message"))
    return {"message": "Rule deleted"}


@router.post("/inventory/alerts/rules/{rule_id}/toggle")
async def toggle_alert_rule(rule_id: int, request: Request):
    """Enable or disable an inventory alert rule."""
    data = await request.json()
    enabled = data.get("enabled")
    if enabled is None:
        raise HTTPException(status_code=400, detail="enabled field required")
    result = await inventory_service.toggle_alert_rule(rule_id, enabled)
    if not result["ok"]:
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result["rule"]


# ═══════════════════════════════════════════════════════════════════
# FEED BRANDS & FEED TYPES
# ═══════════════════════════════════════════════════════════════════

# ── Feed Brands ────────────────────────────────────────────────────

class FeedBrandRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    kg_per_bag: Optional[float] = Field(None, ge=0)
    note: Optional[str] = Field(None, max_length=500)
    status: Optional[str] = Field("active", pattern=r"^(active|inactive)$")


@router.get("/feeds/brands")
async def list_feed_brands(status: str = None):
    """List all feed brands, optionally filtered by status."""
    return await feed_service.list_brands(status)


@router.get("/feeds/brands/{brand_id}")
async def get_feed_brand(brand_id: int):
    """Get a single feed brand."""
    brand = await feed_service.get_brand(brand_id)
    if not brand:
        raise HTTPException(status_code=404, detail="Brand not found")
    return brand


@router.post("/feeds/brands")
async def create_feed_brand(req: FeedBrandRequest):
    """Create a new feed brand."""
    result = await feed_service.create_brand(req.model_dump())
    return result


@router.put("/feeds/brands/{brand_id}")
async def update_feed_brand(brand_id: int, req: FeedBrandRequest):
    """Update a feed brand."""
    data = {k: v for k, v in req.model_dump().items() if v is not None}
    result = await feed_service.update_brand(brand_id, data)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


@router.delete("/feeds/brands/{brand_id}")
async def delete_feed_brand(brand_id: int):
    """Delete a feed brand (fails if feed types reference it)."""
    result = await feed_service.delete_brand(brand_id)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("message"))
    return {"ok": True}


# ── Feed Types ─────────────────────────────────────────────────────

class FeedTypeRequest(BaseModel):
    feed_brand_id: int
    code: Optional[str] = Field(None, max_length=50)
    name: str = Field(..., min_length=1, max_length=200)
    price_per_bag: Optional[float] = Field(None, ge=0)
    suggested_stage: Optional[str] = Field(None, max_length=50)
    note: Optional[str] = Field(None, max_length=500)
    status: Optional[str] = Field("active", pattern=r"^(active|inactive)$")


@router.get("/feeds/types")
async def list_feed_types(brand_id: int = None, status: str = None):
    """List all feed types, optionally filtered by brand or status."""
    return await feed_service.list_types(brand_id, status)


@router.get("/feeds/types/{type_id}")
async def get_feed_type(type_id: int):
    """Get a single feed type."""
    ftype = await feed_service.get_type(type_id)
    if not ftype:
        raise HTTPException(status_code=404, detail="Feed type not found")
    return ftype


@router.post("/feeds/types")
async def create_feed_type(req: FeedTypeRequest):
    """Create a new feed type."""
    result = await feed_service.create_type(req.model_dump())
    return result


@router.put("/feeds/types/{type_id}")
async def update_feed_type(type_id: int, req: FeedTypeRequest):
    """Update a feed type."""
    data = {k: v for k, v in req.model_dump().items() if v is not None}
    result = await feed_service.update_type(type_id, data)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message"))
    return result


@router.delete("/feeds/types/{type_id}")
async def delete_feed_type(type_id: int):
    """Delete a feed type (fails if care_feed records reference it)."""
    result = await feed_service.delete_type(type_id)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("message"))
    return {"ok": True}
