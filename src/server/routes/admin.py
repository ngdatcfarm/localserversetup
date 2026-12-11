"""Admin console API — kiểm soát dữ liệu (không phân quyền thêm).

Endpoints (all auth-required via require_auth, router-level):

    GET  /api/admin/warehouse-overview?days=7 — gương của sổ tay kho (flags = tham
                                                chiếu xám, KHÔNG phải cảnh báo —
                                                đầu vào do sổ tay quản lý, see below)
    GET  /api/admin/consumption?days=14       — dải đo hiệu suất ăn theo đàn:
                                                g/con/ngày, hụt/thụt so với baseline,
                                                ngày đứt ghi, phủ dữ liệu nước
    GET  /api/admin/medications?days=14       — sổ thuốc theo đàn: timeline ngày × thuốc,
                                                tổng theo thuốc × unit, ngày kháng sinh.
                                                (log_medication là pure log — KHÔNG trừ
                                                kho, nên đây là dải đo sử dụng, không phải
                                                kế toán)
    GET  /api/admin/ledger?days=30            — sổ cái sản lượng × kho × sản phẩm
                                                (đầu kỳ/cuối kỳ, nhập/xuất/chuyển,
                                                tiêu thụ app, giá VND = ƯỚC TÍNH có nhãn
                                                price_source; form điền giá qua PUT /prices)
    PUT  /api/admin/prices                    — điền giá: products.price_per_unit và/hoặc
                                                admin_settings.feed_price_per_kg (write đầu
                                                tiên của admin console — có kiểm soát)
    GET  /api/admin/analysis?days=60          — tổng hợp + phân tích đàn: chuỗi ngày × đàn
                                                (cám/nước/chết/nhiệt từ cycle_daily_snapshots),
                                                tăng trọng + FCR (gate WEIGHT_FRESH_DAYS),
                                                kinh tế ước tính, bảng so sánh giữa đàn
    GET  /api/admin/catalog                   — danh mục & ánh xạ (products/brands/types/
                                                meds/specs/warehouses/barns + health)
    PUT  /api/admin/mappings                  — ánh xạ {kind, id, product_id|null}
    POST /api/admin/unit-specs                — thêm quy cách đóng gói thuốc
    PUT  /api/admin/unit-specs/{id}           — sửa
    DELETE /api/admin/unit-specs/{id}         — xóa
    PUT  /api/admin/products/{id}             — sửa đơn vị tính (unit) của sản phẩm
    POST /api/admin/query                     — workbench SELECT-only {sql} → columns/rows
    POST /api/admin/query/csv                 — cùng SQL, trả text/csv (UTF-8 BOM, mở Excel)
    GET  /api/admin/saved-views               — danh sách truy vấn lưu
    POST /api/admin/saved-views               — tạo {name, description?, sql}
    PUT  /api/admin/saved-views/{id}          — sửa
    DELETE /api/admin/saved-views/{id}        — xóa

Kiến trúc hai sổ (operator chốt 26/11): SỔ TAY = kế toán kho vật lý (đầu vào),
APP = dải đo tiêu thụ (đầu ra) để bắt bất thường ăn + hồi quy với nước sau này.
Vì app không ghi đầu vào, tồn kho trong DB mất tư cách "số thật" — mọi đối chiếu
kho-vs-tiêu-thụ chỉ còn giá trị tham khảo, không phải lỗi cần sửa.

An toàn workbench: chỉ SELECT/WITH, một câu, chạy trong READ ONLY transaction
với statement_timeout — kể cả SQL lồng thủ thuật cũng không ghi được.
"""
import csv
import io
import json
import logging
import re
import time
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from src.farm.cycle_service import WEIGHT_FRESH_DAYS
from src.server.auth import require_auth
from src.services.database.db import db
from src.utils.timezone import now_hcm

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/admin",
    tags=["admin"],
    dependencies=[Depends(require_auth)],
)

QUERY_ROW_LIMIT = 5000
QUERY_TIMEOUT_MS = 15000

# Trailing low-stock threshold (ngày dùng được) — ngưỡng nghiệp vụ, đổi qua param.
LOW_SUPPLY_DAYS = 5


# ── SQL guard ────────────────────────────────────────────────

_LINE_COMMENT = re.compile(r"--[^\n]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)


def validate_select_sql(sql: str) -> str:
    """Return cleaned SQL if it is a single read-only SELECT, else raise 400."""
    if not sql or not sql.strip():
        raise HTTPException(400, "Câu rỗng")
    cleaned = _BLOCK_COMMENT.sub(" ", sql)
    cleaned = _LINE_COMMENT.sub(" ", cleaned).strip()
    # đúng một câu: bỏ dấu ; cuối, không cho ; giữa
    cleaned = cleaned.rstrip(";").strip()
    if not cleaned:
        raise HTTPException(400, "Câu rỗng")
    if ";" in cleaned:
        raise HTTPException(400, "Chỉ chạy được MỘT câu SELECT (không có dấu ; ở giữa)")
    first = cleaned.split(None, 1)[0].upper()
    if first not in ("SELECT", "WITH"):
        raise HTTPException(400, "Workbench chỉ chấp nhận SELECT / WITH ... SELECT")
    # SELECT ... INTO tạo bảng — chặn sớm cho rõ thông báo (READ ONLY sẽ chặn lại lần nữa)
    if re.search(r"\bINTO\b", cleaned, re.IGNORECASE):
        raise HTTPException(400, "Không dùng SELECT ... INTO trong workbench")
    return cleaned


async def run_readonly(sql: str) -> tuple[list, list, float]:
    """Execute validated SELECT in a READ ONLY transaction. → (columns, rows, ms)."""
    if db.pool is None:
        raise HTTPException(503, "DB chưa kết nối")
    t0 = time.monotonic()
    async with db.pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            await conn.execute(f"SET LOCAL statement_timeout = {QUERY_TIMEOUT_MS}")
            try:
                rows = await conn.fetch(sql)
            except Exception as e:
                raise HTTPException(400, f"PostgreSQL: {e}")
    ms = round((time.monotonic() - t0) * 1000, 1)
    columns = list(rows[0].keys()) if rows else []
    out = [[_jsonable(v) for v in r.values()] for r in rows[:QUERY_ROW_LIMIT]]
    return columns, out, ms


def _jsonable(v):
    if isinstance(v, (dict, list)):
        try:
            json.dumps(v)
            return v
        except (TypeError, ValueError):
            return str(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (bytes, bytearray)):
        return f"<{len(v)} bytes>"
    return v


# ── Schemas ──────────────────────────────────────────────────

class QueryRequest(BaseModel):
    sql: str


class SavedViewIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: Optional[str] = None
    sql: str = Field(min_length=1)

    def clean(self):
        self.name = self.name.strip()
        self.sql = validate_select_sql(self.sql)
        if not self.name:
            raise HTTPException(400, "Tên view bắt buộc")


# ── Workbench ────────────────────────────────────────────────

@router.post("/query")
async def run_query(req: QueryRequest):
    sql = validate_select_sql(req.sql)
    columns, rows, ms = await run_readonly(sql)
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": len(rows) >= QUERY_ROW_LIMIT,
        "elapsed_ms": ms,
    }


@router.post("/query/csv")
async def run_query_csv(req: QueryRequest):
    sql = validate_select_sql(req.sql)
    columns, rows, _ms = await run_readonly(sql)

    def gen():
        buf = io.StringIO()
        w = csv.writer(buf)
        buf.write("\ufeff")  # BOM để Excel đọc đúng UTF-8
        w.writerow(columns)
        for r in rows:
            w.writerow(r)
            if buf.tell() > 64 * 1024:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate(0)
        yield buf.getvalue()

    return StreamingResponse(gen(), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="query.csv"'})


@router.get("/saved-views")
async def list_saved_views():
    rows = await db.fetch(
        "SELECT id, name, description, sql, created_at, updated_at "
        "FROM admin_saved_views ORDER BY name")
    return [dict(r) for r in rows]  # FastAPI serializes datetime sẵn


@router.post("/saved-views")
async def create_saved_view(req: SavedViewIn):
    req.clean()
    try:
        row = await db.fetchrow(
            "INSERT INTO admin_saved_views (name, description, sql) VALUES ($1, $2, $3) RETURNING id",
            req.name, req.description, req.sql)
    except Exception as e:
        if "unique" in str(e).lower():
            raise HTTPException(409, f"Tên '{req.name}' đã tồn tại")
        raise
    return {"ok": True, "id": row["id"]}


@router.put("/saved-views/{view_id}")
async def update_saved_view(view_id: int, req: SavedViewIn):
    req.clean()
    try:
        n = await db.execute(
            "UPDATE admin_saved_views SET name=$1, description=$2, sql=$3, updated_at=NOW() "
            "WHERE id=$4", req.name, req.description, req.sql, view_id)
    except Exception as e:
        if "unique" in str(e).lower():
            raise HTTPException(409, f"Tên '{req.name}' đã tồn tại")
        raise
    if int(n.split()[-1]) == 0:
        raise HTTPException(404, "Không tìm thấy view")
    return {"ok": True}


@router.delete("/saved-views/{view_id}")
async def delete_saved_view(view_id: int):
    n = await db.execute("DELETE FROM admin_saved_views WHERE id=$1", view_id)
    if int(n.split()[-1]) == 0:
        raise HTTPException(404, "Không tìm thấy view")
    return {"ok": True}


# ── Warehouse overview ───────────────────────────────────────

@router.get("/warehouse-overview")
async def warehouse_overview(days: int = 7):
    """Tồn kho × lượng ghi cho ăn × xuất kho, kèm flags bất thường.

    Hai lớp đối chiếu (theo [accounting-inventory-research.md]):
    - Lớp product: chỉ chạy được khi care_feeds.product_id có — phần lớn NULL
      (ánh xạ feed_type→product chưa làm) → thống kê riêng, không bịa.
    - Lớp barn: care_feeds.barn_id (luôn có) ↔ warehouses.barn_id — phát hiện
      "ghi cho ăn mà kho không nhúc nhích" ở cấp kho, không cần product map.
    """
    days = max(1, min(days, 120))  # 11/12: đàn nuôi quá 90 ngày → trần 120 (khớp /analysis)
    today = now_hcm().date()
    since = today - timedelta(days=days - 1)

    stock = await db.fetch(
        """SELECT w.id AS warehouse_id, w.name AS warehouse_name, w.code AS warehouse_code,
                  w.warehouse_type, p.id AS product_id, p.name AS product_name,
                  p.unit, i.quantity, i.updated_at AS stock_updated_at
           FROM inventory i
           JOIN warehouses w ON w.id = i.warehouse_id
           JOIN products p ON p.id = i.product_id
           WHERE w.active
           ORDER BY w.id, p.name""")

    feed = await db.fetch(
        """SELECT product_id, warehouse_id,
                  SUM(quantity) AS feed_qty,
                  COUNT(DISTINCT feed_date) AS feed_days,
                  MAX(feed_date) AS last_feed_date
           FROM care_feeds
           WHERE feed_date >= $1 AND feed_date <= $2 AND product_id IS NOT NULL
           GROUP BY product_id, warehouse_id""", since, today)

    unmapped_feed = await db.fetchrow(
        """SELECT COALESCE(SUM(quantity),0) AS qty, COUNT(*) AS n
           FROM care_feeds
           WHERE feed_date >= $1 AND feed_date <= $2 AND product_id IS NULL""",
        since, today)

    # Lớp barn: burn đối chiếu kho theo warehouses.barn_id
    barn_feeds = await db.fetch(
        """SELECT barn_id, SUM(quantity) AS feed_qty,
                  COUNT(DISTINCT feed_date) AS feed_days, MAX(feed_date) AS last_feed_date
           FROM care_feeds
           WHERE feed_date >= $1 AND feed_date <= $2 AND barn_id IS NOT NULL
           GROUP BY barn_id""", since, today)

    barn_wh_stock = await db.fetch(
        """SELECT w.barn_id, w.id AS warehouse_id, w.name AS warehouse_name,
                  SUM(i.quantity) FILTER (WHERE p.product_type = 'feed') AS feed_stock,
                  SUM(i.quantity) AS total_stock
           FROM warehouses w
           JOIN inventory i ON i.warehouse_id = w.id
           JOIN products p ON p.id = i.product_id
           WHERE w.active AND w.barn_id IS NOT NULL
           GROUP BY w.barn_id, w.id, w.name""")

    barn_exports = await db.fetch(
        """SELECT w.barn_id, SUM(ABS(t.quantity)) AS export_qty
           FROM inventory_transactions t
           JOIN warehouses w ON w.id = t.warehouse_id
           WHERE t.transaction_type = 'export' AND t.created_at >= $1 AND w.barn_id IS NOT NULL
           GROUP BY w.barn_id""", today - timedelta(days=days))

    txns = await db.fetch(
        """SELECT warehouse_id, product_id,
                  SUM(ABS(quantity)) FILTER (WHERE transaction_type='export'
                      AND reference_type IS DISTINCT FROM 'stocktake') AS export_qty,
                  SUM(quantity) FILTER (WHERE transaction_type='import'
                      AND reference_type IS DISTINCT FROM 'stocktake') AS import_qty,
                  MAX(created_at) AS last_txn_at
           FROM inventory_transactions
           WHERE created_at >= $1
           GROUP BY warehouse_id, product_id""",
        today - timedelta(days=days))

    # burn theo product (cả kho, vì care_feeds.warehouse_id phần lớn NULL)
    burn_by_product: dict[int, float] = {}
    feed_by_product: dict[int, dict] = {}
    for r in feed:
        d = feed_by_product.setdefault(r["product_id"], {
            "feed_qty": 0.0, "feed_days": 0, "last_feed_date": None})
        d["feed_qty"] += float(r["feed_qty"] or 0)
        d["feed_days"] = max(d["feed_days"], int(r["feed_days"] or 0))
        lf = r["last_feed_date"]
        if lf and (d["last_feed_date"] is None or lf > d["last_feed_date"]):
            d["last_feed_date"] = lf
    for pid, d in feed_by_product.items():
        burn_by_product[pid] = d["feed_qty"] / days

    txn_key = {(r["warehouse_id"], r["product_id"]): r for r in txns}

    rows = []
    for s in stock:
        qty = float(s["quantity"] or 0)
        pid = s["product_id"]
        d = feed_by_product.get(pid)
        feed_qty = d["feed_qty"] if d else 0.0
        burn = burn_by_product.get(pid, 0.0)
        tx = txn_key.get((s["warehouse_id"], pid))
        export_qty = float(tx["export_qty"] or 0) if tx else 0.0
        import_qty = float(tx["import_qty"] or 0) if tx else 0.0
        days_left = round(qty / burn, 1) if burn > 0 else None

        # Flags THAM CHIẾU (xám), không phải cảnh báo: đầu vào do sổ tay quản lý
        # nên app cố ý không có import — mọi lệch ở đây đều là hệ quả thiết kế.
        notes = []
        if qty < 0:
            notes.append("negative")
        if feed_qty > 0 and export_qty == 0:
            notes.append("no_stock_movement")
        if burn > 0 and export_qty > 1.5 * feed_qty + 10:
            notes.append("unexpected_drop")
        if qty > 0 and days_left is not None and days_left < LOW_SUPPLY_DAYS:
            notes.append("running_low")
        flags = notes  # giữ key cho FE cũ; semantic = ghi chú đối chiếu sổ tay

        rows.append({
            "warehouse_id": s["warehouse_id"],
            "warehouse_name": s["warehouse_name"],
            "warehouse_code": s["warehouse_code"],
            "warehouse_type": s["warehouse_type"],
            "product_id": pid,
            "product_name": s["product_name"],
            "unit": s["unit"],
            "quantity": qty,
            "feed_logged": round(feed_qty, 1),
            "export_logged": round(export_qty, 1),
            "import_logged": round(import_qty, 1),
            "burn_per_day": round(burn, 1),
            "days_left": days_left,
            "last_feed_date": d["last_feed_date"].isoformat() if d and d["last_feed_date"] else None,
            "stock_updated_at": s["stock_updated_at"].isoformat() if s["stock_updated_at"] else None,
            "flags": flags,
        })

    unmapped_qty = float(unmapped_feed["qty"] or 0)
    mapped_qty = sum(v["feed_qty"] for v in feed_by_product.values())
    total_qty = unmapped_qty + mapped_qty
    coverage = round(mapped_qty / total_qty * 100, 1) if total_qty > 0 else None

    # Ghép lớp barn
    barn_wh: dict[str, list] = {}
    barn_stock_all: dict[str, float] = {}
    for r in barn_wh_stock:
        barn_wh.setdefault(r["barn_id"], []).append(r)
        barn_stock_all[r["barn_id"]] = barn_stock_all.get(r["barn_id"], 0.0) + float(r["feed_stock"] or 0)
    export_by_barn = {r["barn_id"]: float(r["export_qty"] or 0) for r in barn_exports}

    barn_flows, orphan_barns = [], []
    for r in barn_feeds:
        barn = r["barn_id"]
        feed_qty = float(r["feed_qty"] or 0)
        exports = export_by_barn.get(barn, 0.0)
        stock = barn_stock_all.get(barn)
        if stock is None:
            orphan_barns.append({"barn_id": barn, "feed_logged": round(feed_qty, 1),
                                 "reason": "không có kho nào gắn barn_id này"})
            continue
        flags = []
        if feed_qty > 0 and exports == 0:
            flags.append("no_stock_movement")
        if stock < feed_qty:
            flags.append("stock_lt_window_consumption")  # tồn < lượng ăn cả cửa sổ → sắp cạn/nghi lệch
        if stock < 0:
            flags.append("negative_stock")
        barn_flows.append({
            "barn_id": barn,
            "warehouses": [w["warehouse_name"] for w in barn_wh[barn]],
            "feed_logged": round(feed_qty, 1),
            "feed_days": int(r["feed_days"] or 0),
            "burn_per_day": round(feed_qty / days, 1),
            "export_logged": round(exports, 1),
            "feed_stock": round(stock, 1),
            "days_left": round(stock / (feed_qty / days), 1) if feed_qty > 0 else None,
            "last_feed_date": r["last_feed_date"].isoformat() if r["last_feed_date"] else None,
            "flags": flags,
        })
    barn_flows.sort(key=lambda x: x["barn_id"])

    return {
        "window": {"days": days, "from": since.isoformat(), "to": today.isoformat()},
        "ledger_policy": "mirror",  # kho thật = sổ tay; flags chỉ tham chiếu, không alarm
        "barn_flows": barn_flows,
        "orphan_barns": orphan_barns,
        "rows": rows,
        "unmapped_feed": {"quantity": round(unmapped_qty, 1),
                          "records": int(unmapped_feed["n"] or 0)},
        "feed_product_coverage_pct": coverage,
        "low_supply_days": LOW_SUPPLY_DAYS,
    }


# ── Consumption panel (dải đo hiệu suất ăn) ──────────────────
#
# Đầu RA là dải đo thật của app (đầu vào thuộc sổ tay) — nên bất thường ở
# ĐÂY mới đáng màu: thụt ăn là tín hiệu bệnh/sốt nhiệt sớm hơn quan sát mắt.
# Bẫy đã kết luận 24/10 (flock-comparison memory): ngày KHÔNG ghi ≠ ngày
# không ăn — chim ăn đồ tồn. Nên đứt ghi là cờ RIÊNG, không được tính là
# "0 g/con" và không được loại khỏi trung bình cửa sổ.

DROP_RATIO = 0.7    # < 70% baseline → thụt
SPIKE_RATIO = 1.6   # > 160% baseline → nhảy (nghỉ: ghi trùng / đổi cám)
BASELINE_N = 7      # số ngày CÓ GHI liền trước dùng làm trung động


def build_cycle_report(cycle: dict, feed_map: dict, water_map: dict,
                       death_map: dict, sale_map: dict,
                       since, today) -> dict:
    """Pure — testable. feed_map/water_map/death_map/sale_map: {date: số lượng}.
    death/sale phải là TOÀN BỘ lịch sử (đàn đếm suy từ ngày nuôi)."""
    start = cycle["start_date"]
    initial = cycle["initial_count"] or 0
    d0 = max(start, since)
    g_series = []          # [(date, g_per_bird)] ngày có ghi
    missing_days = []
    series = []
    for i in range((today - d0).days + 1):
        d = d0 + timedelta(days=i)
        birds = initial - sum(v for k, v in death_map.items() if k < d) \
                        - sum(v for k, v in sale_map.items() if k < d)
        birds = max(birds, 0)
        has_feed = d in feed_map
        kg = float(feed_map.get(d) or 0)
        g = round(kg * 1000 / birds, 1) if has_feed and birds > 0 else None
        flag = None
        if g is not None:
            base_vals = [v for _, v in g_series[-BASELINE_N:]]
            if base_vals:
                base = sum(base_vals) / len(base_vals)
                if base > 0:
                    if g < base * DROP_RATIO:
                        flag = "drop"
                    elif g > base * SPIKE_RATIO:
                        flag = "spike"
            g_series.append((d, g))
        elif g_series and d < today:
            # có ghi trước đó mà hôm nay trống → đứt ghi (ngày hôm nay chưa ghi
            # thì chưa vội kết luận — có thể chưa tới ca chiều)
            missing_days.append(d.isoformat())
        series.append({
            "date": d.isoformat(),
            "day_age": (d - start).days + 1,
            "feed_kg": kg if has_feed else None,
            "g_per_bird": g,
            "birds": birds,
            "water_l": float(water_map[d]) if d in water_map else None,
            "flag": flag,
        })

    water_days = sum(1 for s in series if s["water_l"] is not None)
    flags = []
    if not g_series:
        flags.append("no_feed_records")
    if missing_days:
        flags.append("feed_gaps")
    if water_days == 0:
        flags.append("no_water_data")   # chặn hồi quy nước×cám sau này
    drops = sum(1 for s in series if s["flag"] == "drop")
    if drops:
        flags.append("feed_drop_days")

    return {
        "cycle_id": cycle["id"],
        "name": cycle.get("name") or cycle.get("code") or f"#{cycle['id']}",
        "barn_id": cycle["barn_id"],
        "start_date": start.isoformat(),
        "day_age": (today - start).days + 1,
        "birds": series[-1]["birds"] if series else 0,
        "avg_g_per_bird": round(sum(v for _, v in g_series) / len(g_series), 1) if g_series else None,
        "recorded_days": len(g_series),
        "missing_days": len(missing_days),
        "missing_dates": missing_days[-14:],   # đủ nhìn pattern, không tràn payload
        "water_days": water_days,
        "drop_days": drops,
        "flags": flags,
        "series": series,
    }


def feed_cost_est(rows, product_prices, feedtype_price_kg, feed_default):
    """Pure — testable. Tiền cám ƯỚC TÍNH (đ) theo đàn, giá suy lúc hiển thị.

    rows:              [{cycle_id, product_id, feed_type_id, kg}] (care_feeds, cửa sổ)
    product_prices:    resolve_prices output {pid: {price_per_kg, price_source}}
    feedtype_price_kg: {feed_type_id: đ/kg} (feed_types.price_per_bag ÷ kg_per_bag)
    feed_default:      float | None (admin_settings.feed_price_per_kg)
    Ưu tiên: product_id → catalog feed_type → default; không ra số → unpriced_kg.
    → {cycle_id: {'cost', 'sources': [labels], 'unpriced_kg'}}"""
    agg: dict = {}
    for r in rows or []:
        cid = r.get("cycle_id")
        kg = float(r.get("kg") or 0)
        if cid is None or kg <= 0:
            continue
        o = agg.setdefault(cid, {"cost": 0.0, "sources": set(), "unpriced_kg": 0.0})
        pk = src = None
        pid = r.get("product_id")
        if pid is not None:
            pr = (product_prices or {}).get(pid) or {}
            pk, src = pr.get("price_per_kg"), pr.get("price_source")
        if pk is None and r.get("feed_type_id") is not None:
            pk = (feedtype_price_kg or {}).get(r["feed_type_id"])
            src = "catalog" if pk else None
        if pk is None and feed_default:
            pk, src = float(feed_default), "default"
        if pk:
            o["cost"] += kg * float(pk)
            o["sources"].add(src)
        else:
            o["unpriced_kg"] += kg
    return {cid: {"cost": round(o["cost"]), "sources": sorted(o["sources"]),
                  "unpriced_kg": round(o["unpriced_kg"], 1)}
            for cid, o in agg.items()}


@router.get("/consumption")
async def consumption(days: int = 14):
    """Dải đo tiêu thụ theo đàn đang nuôi: g/con/ngày, thụt/nhảy, đứt ghi,
    phủ nước + tiền cám ước tính (feed_cost — ước lúc hiển thị, có nhãn nguồn)."""
    days = max(3, min(days, 120))  # 11/12: đàn nuôi quá 90 ngày → trần 120
    today = now_hcm().date()
    since = today - timedelta(days=days - 1)

    cycles = await db.fetch(
        """SELECT id, name, code, barn_id, start_date, initial_count
           FROM cycles WHERE status = 'active' AND start_date IS NOT NULL
           ORDER BY id""")
    feeds = await db.fetch(
        """SELECT cycle_id, feed_date, SUM(quantity) AS kg FROM care_feeds
           WHERE feed_date >= $1 GROUP BY 1, 2""", since)
    waters = await db.fetch(
        """SELECT cycle_id, water_date, SUM(consumption_liters) AS l
           FROM care_water_logs WHERE water_date >= $1 GROUP BY 1, 2""", since)
    deaths = await db.fetch(
        "SELECT cycle_id, death_date, SUM(count) AS n FROM care_deaths GROUP BY 1, 2")
    sales = await db.fetch(
        "SELECT cycle_id, sale_date, SUM(count) AS n FROM care_sales GROUP BY 1, 2")

    def by_cycle(rows, val, dcol):
        out: dict[int, dict] = {}
        for r in rows:
            out.setdefault(r["cycle_id"], {})[r[dcol]] = out.get(
                r["cycle_id"], {}).get(r[dcol], 0) + (r[val] or 0)
        return out

    fm = by_cycle(feeds, "kg", "feed_date")
    wm = by_cycle(waters, "l", "water_date")
    dm = by_cycle(deaths, "n", "death_date")
    sm = by_cycle(sales, "n", "sale_date")

    reports = [
        build_cycle_report(dict(c), fm.get(c["id"], {}), wm.get(c["id"], {}),
                           dm.get(c["id"], {}), sm.get(c["id"], {}), since, today)
        for c in cycles
    ]

    # tiền cám ước tính — sản phẩm bắc → catalog feed_type → giá mặc định
    feed_rows = await db.fetch(
        """SELECT cycle_id, product_id, feed_type_id, SUM(quantity) AS kg
           FROM care_feeds WHERE feed_date >= $1 AND cycle_id IS NOT NULL
           GROUP BY 1, 2, 3""", since)
    ft_rows = await db.fetch(
        """SELECT ft.id, ft.price_per_bag / fb.kg_per_bag AS per_kg
           FROM feed_types ft
           JOIN feed_brands fb ON fb.id = ft.feed_brand_id
           WHERE ft.price_per_bag > 0 AND fb.kg_per_bag > 0""")
    product_prices, feed_default, _ = await _load_price_context()
    fc = feed_cost_est(
        [dict(r) for r in feed_rows], product_prices,
        {r["id"]: float(r["per_kg"]) for r in ft_rows}, feed_default)
    for rep in reports:
        rep["feed_cost"] = fc.get(rep["cycle_id"],
                                  {"cost": None, "sources": [], "unpriced_kg": 0.0})

    return {
        "window": {"days": days, "from": since.isoformat(), "to": today.isoformat()},
        "thresholds": {"drop_ratio": DROP_RATIO, "spike_ratio": SPIKE_RATIO,
                       "baseline_days": BASELINE_N},
        "cycles": reports,
    }


# ── Medication panel (sổ thuốc theo đàn) ─────────────────────
#
# log_medication là PURE LOG — không trừ kho (care_service.py:163), nên đây là
# dải đo MỨC DÙNG thuốc (khi nào, thuốc gì, bao nhiêu), không phải kế toán.
# Ba danh tính của một dòng (product_id | medication_id-alias | custom_name) —
# canonical ưu tiên: medication_name (đã qua alias) > custom_name > product.name.
# Unit tự do (g/ml/liều) ⇒ TỔNG CHỈ CÓ NGHĨA trong cùng (thuốc × unit).

def canonical_drug(row: dict) -> str:
    return (row.get("medication_name") or row.get("custom_name")
            or row.get("product_name") or "(ẩn danh)").strip()


# ── Định giá theo LOẠI thuốc (medications catalog) ─────────────
#
# Semantics chốt 11/12: medications.price_per_unit = đ/đơn vị LẺ (theo
# medications.unit — g/ml/liều…), KHÔNG phải đ/gói. Tiền thuốc là ước tính
# lúc hiển thị — sửa giá hôm nay tính lại toàn cửa sổ (đúng nguyên tắc
# "VND chỉ là ước tính gắn nhãn price_source" của ledger).

_MED_AMOUNT_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(kg|g|gr|ml|l|lít|lit)(?![a-zà-ỹ])", re.IGNORECASE)
_MED_PKG_WORD_RE = re.compile(
    r"(túi|tui|gói|goi|chai|lọ|lo|hộp|hop|viên|vien|ống|ong|bao|lọ)", re.IGNORECASE)


def _norm_med_unit(unit) -> str:
    """đvt thuốc → chuẩn: g|gr→g, ml|l|lít→ml; còn lại giữ nguyên lowercase."""
    u = (unit or "").strip().lower()
    if u in ("g", "gr"):
        return "g"
    if u in ("ml", "l", "lít", "lit"):
        return "ml"
    return u


def _per_kg_from(base_unit: str, per_kg: float):
    """đ/kg → đ/đvt lẻ. Chỉ dịch được g|ml (÷1000) và kg (giữ); chai/liều → None."""
    if base_unit in ("g", "ml"):
        return per_kg / 1000.0
    if base_unit == "kg":
        return per_kg
    return None


def _parse_med_amount(text):
    """"Túi 100g" → (100.0, 'g', 'túi'); "1L" → (1000.0, 'ml', None).
    "Hộp 10 chai" (không có lượng g/ml) → None — KHÔNG bịa số."""
    if not text:
        return None
    m = _MED_AMOUNT_RE.search(str(text))
    if not m:
        return None
    qty = float(m.group(1).replace(",", "."))
    u = m.group(2).lower()
    w = _MED_PKG_WORD_RE.search(str(text))
    word = w.group(1).lower() if w else None
    if u == "kg":
        return qty * 1000.0, "g", word
    if u in ("l", "lít", "lit"):
        return qty * 1000.0, "ml", word
    if u == "gr":
        u = "g"
    return qty, u, word


def build_med_price_index(meds, specs, product_prices, med_default):
    """Pure — testable. Định giá từng LOẠI thuốc → suy đ/lẻ · đ/gói · đ/liều.

    meds:            [{id, name, unit, unit_spec, packaging, price_per_unit, product_id}]
    specs:           medication_unit_specs rows — gắn thẳng theo medication_id
                     (ưu tiên) hoặc bắc qua product_id (139: thuốc chưa nối kho
                     vẫn khai được quy cách)
    product_prices:  resolve_prices output {pid: {price_per_kg, price_source, …}}
    med_default:     float | None (đ/kg, admin_settings.med_price_default)
    → {'med:<id>': entry, 'name:<lower>': entry};
      entry = {med_id, name, base_unit, per_base, per_package, package_unit,
               per_dose, source}  (giá thiếu → None, FE hiện "chưa giá")
    Nguồn per_base, ưu tiên: medications.price_per_unit ('thuoc') →
    product bắc qua price_per_kg (nhãn resolver) → med_default (chỉ g/ml/kg)."""
    by_product: dict = {}
    by_med: dict = {}
    for s in specs or []:
        if s.get("medication_id") is not None:
            by_med.setdefault(s["medication_id"], []).append(s)
        elif s.get("product_id") is not None:
            by_product.setdefault(s["product_id"], []).append(s)

    out: dict = {}
    for m in meds or []:
        mid = m.get("id")
        if mid is None:
            continue
        base_unit = _norm_med_unit(m.get("unit"))
        per_base, source = None, None
        ppu = m.get("price_per_unit")
        if ppu is not None and _to_float(ppu):
            raw = (m.get("unit") or "").strip().lower()
            per_base = float(ppu) / 1000.0 if raw in ("l", "lít", "lit") else float(ppu)
            source = "thuoc"
        pid = m.get("product_id")
        pr = (product_prices or {}).get(pid) if pid is not None else None
        if per_base is None and pr and pr.get("price_per_kg"):
            per_base = _per_kg_from(base_unit, float(pr["price_per_kg"]))
            if per_base is not None:
                source = pr.get("price_source")
        if per_base is None and med_default:
            per_base = _per_kg_from(base_unit, float(med_default))
            if per_base is not None:
                source = "default"

        # spec gắn thẳng thuốc thắng spec qua product (139)
        spec = None
        for s in by_med.get(mid, []) + by_product.get(pid, []):
            if _norm_med_unit(s.get("base_unit")) == base_unit:
                spec = s
                break

        # đ/gói: lượng cơ sở — spec.package_size trước, rồi parse text
        amount, package_unit = None, None
        if spec and spec.get("package_size") and _to_float(spec["package_size"]):
            if _norm_med_unit(spec.get("base_unit")) == base_unit:
                amount = float(spec["package_size"])
                package_unit = spec.get("package_unit")
        if amount is None:
            for text in (m.get("unit_spec"), m.get("packaging")):
                parsed = _parse_med_amount(text)
                if parsed and parsed[1] == base_unit:
                    amount = parsed[0]
                    package_unit = parsed[2] or package_unit
                    break
        per_package = round(per_base * amount, 4) if (per_base and amount) else None

        # đ/liều: chỉ khi spec tự khớp (dose_unit == base_unit của chính nó)
        per_dose = None
        if per_package and spec and spec.get("dose_per_package") \
                and _to_float(spec["dose_per_package"]) \
                and _norm_med_unit(spec.get("dose_unit")) == _norm_med_unit(spec.get("base_unit")):
            per_dose = round(per_package / float(spec["dose_per_package"]), 4)

        entry = {"med_id": mid, "name": m.get("name"), "base_unit": base_unit,
                 "per_base": per_base, "per_package": per_package,
                 "package_unit": package_unit, "per_dose": per_dose, "source": source}
        out[f"med:{mid}"] = entry
        name_key = "name:" + (m.get("name") or "").strip().lower()
        if name_key != "name:":
            out.setdefault(name_key, entry)
    return out


def merge_med_catalog(by_drug_list, meds, price_index):
    """Pure — gộp CATALOG vào bảng 'Theo loại thuốc': thuốc CHƯA dùng trong
    cửa sổ vẫn hiện (total=0) để gán giá trước — form "Điền giá" của ledger
    chỉ với tới sản phẩm kho, còn medications (24 loại, phần lớn chưa bắc
    product) cần nguồn giá riêng theo đơn vị lẻ. Chống trùng theo med_id rồi
    tên thường (by_drug có thể đến từ name-fallback)."""
    seen_med, seen_name = set(), set()
    for g in by_drug_list:
        if g.get("med_id") is not None:
            seen_med.add(g["med_id"])
        seen_name.add((g.get("drug") or "").strip().lower())
    out = list(by_drug_list)
    def _price_subset(e):
        return ({k: e[k] for k in ("med_id", "base_unit", "per_base",
                                   "per_package", "package_unit",
                                   "per_dose", "source")} if e else None)

    for m in meds or []:
        name = (m.get("name") or "").strip()
        low = name.lower()
        mid = m.get("id")
        if mid in seen_med:
            continue
        e = (price_index or {}).get(f"med:{mid}")
        if low and low in seen_name:
            # Sổ ghi tay custom_name (không medication_id) nhưng danh mục CÓ
            # thuốc này → điền ngược med_id (+ giá suy được) để ✏️ mở modal.
            for g in out:
                if g.get("med_id") is None and \
                        (g.get("drug") or "").strip().lower() == low:
                    g["med_id"] = mid
                    if not g.get("price"):
                        g["price"] = _price_subset(e)
            continue
        out.append({
            "drug": name, "unit": (m.get("unit") or "").strip() or "-",
            "types": [], "cycles_n": 0, "total": 0.0, "cost": None,
            "price": _price_subset(e), "med_id": mid,
        })
        seen_med.add(mid)
        seen_name.add(low)
    return sorted(out, key=lambda x: (-(x["cost"] or 0), -x["cycles_n"], x["drug"]))


def _med_price_lookup(price_index, med_id, name):
    """Tra med_id trước (chắc danh tính), rồi tên thường — alias đã normalize."""
    if not price_index:
        return None
    if med_id is not None:
        e = price_index.get(f"med:{med_id}")
        if e:
            return e
    return price_index.get("name:" + (name or "").strip().lower())


def build_med_report(cycle: dict, rows: list, since, today, price_index=None) -> dict:
    """Pure — testable. rows: dicts {med_date, med_type, quantity, unit, method,
    shift, medication_name, custom_name, product_name, medication_id}, đã lọc theo
    cửa sổ. price_index (build_med_price_index) → mỗi drug += price/cost,
    report += cost_total + cost_unpriced (ước tính lúc hiển thị)."""
    drugs: dict = {}          # (drug, unit) -> aggregated
    days_map: dict = {}       # iso date -> list of entry dicts
    for r in rows:
        d = r["med_date"]
        name = canonical_drug(r)
        unit = (r.get("unit") or "").strip() or "-"
        key = (name, unit)
        agg = drugs.setdefault(key, {
            "drug": name, "unit": unit, "med_types": set(),
            "total": 0.0, "days": set(), "methods": set(), "last_date": None,
            "medication_id": None, "norm_unit": _norm_med_unit(unit),
        })
        if agg["medication_id"] is None:
            agg["medication_id"] = r.get("medication_id")
        agg["total"] += float(r["quantity"] or 0)
        agg["med_types"].add(r["med_type"])
        agg["days"].add(d)
        if r.get("method"):
            agg["methods"].add(r["method"])
        agg["last_date"] = max(agg["last_date"] or d, d)
        days_map.setdefault(d.isoformat(), []).append({
            "drug": name,
            "qty": float(r["quantity"] or 0),
            "unit": unit,
            "type": r["med_type"],
            "method": r.get("method"),
            "shift": r.get("shift"),
        })

    antibiotic_dates = sorted({
        ds for ds, es in days_map.items() if any(e["type"] == "antibiotic" for e in es)
    })
    cost_total, cost_priced = 0.0, False
    cost_unpriced: dict = {}
    for v in drugs.values():
        v["price"] = None
        v["cost"] = None
        if price_index is None:
            continue
        entry = _med_price_lookup(price_index, v["medication_id"], v["drug"])
        if entry:
            v["price"] = {k: entry[k] for k in
                          ("med_id", "base_unit", "per_base", "per_package",
                           "package_unit", "per_dose", "source")}
            if v["norm_unit"] in ("g", "ml", "kg") and entry["base_unit"] == v["norm_unit"] \
                    and entry["per_base"]:
                v["cost"] = round(v["total"] * entry["per_base"])
            elif v["norm_unit"] == "liều" and entry["per_dose"]:
                v["cost"] = round(v["total"] * entry["per_dose"])
        if v["cost"] is None and v["total"]:
            cost_unpriced[v["unit"]] = round(cost_unpriced.get(v["unit"], 0.0) + v["total"], 1)
        else:
            cost_total += v["cost"] or 0.0
            cost_priced = cost_priced or bool(v["cost"])

    drug_list = sorted(
        ({**v, "med_types": sorted(v["med_types"]), "days": len(v["days"]),
          "days_used": sorted(x.isoformat() for x in v["days"]),
          "methods": sorted(v["methods"]), "total": round(v["total"], 1),
          "last_date": v["last_date"].isoformat()}
         for v in drugs.values()),
        key=lambda x: (-x["total"], x["drug"]))

    return {
        "cycle_id": cycle["id"],
        "name": cycle.get("name") or cycle.get("code") or f"#{cycle['id']}",
        "barn_id": cycle["barn_id"],
        "entries": len(rows),
        "days_used": len(days_map),
        "cost_total": round(cost_total) if (price_index is not None and cost_priced) else None,
        "cost_unpriced": cost_unpriced,
        "antibiotic_days": len(antibiotic_dates),
        "antibiotic_dates": antibiotic_dates,
        # đang KS = có dòng antibiotic trong 3 ngày gần nhất của cửa sổ
        "antibiotic_active": any(
            (today - date.fromisoformat(ds)).days <= 2 for ds in antibiotic_dates),
        "last_med_date": max(days_map) if days_map else None,
        "drugs": drug_list,
        "daily": [
            {"date": ds, "entries": es} for ds, es in sorted(days_map.items(), reverse=True)
        ],
    }


@router.get("/medications")
async def medications(days: int = 14):
    """Sổ thuốc theo đàn đang nuôi: ngày × thuốc (canonical), tổng theo thuốc×unit,
    chuỗi ngày kháng sinh + tiền thuốc ƯỚC TÍNH (giá theo loại, suy từ catalog
    medications / product bắc / med_price_default — sửa hôm nay tính lại cửa sổ).
    days 3..120 (11/12: đàn nuôi quá 90 ngày)."""
    days = max(3, min(days, 120))
    today = now_hcm().date()
    since = today - timedelta(days=days - 1)

    cycles = await db.fetch(
        """SELECT id, name, code, barn_id, start_date, initial_count
           FROM cycles WHERE status = 'active' AND start_date IS NOT NULL
           ORDER BY id""")
    rows = await db.fetch(
        """SELECT m.cycle_id, m.med_date, m.med_type, m.quantity, m.unit,
                  m.method, m.shift, m.medication_name, m.custom_name,
                  m.medication_id, p.name AS product_name
           FROM care_medications m
           LEFT JOIN products p ON p.id = m.product_id
           WHERE m.med_date >= $1 AND m.cycle_id IS NOT NULL
           ORDER BY m.cycle_id, m.med_date, m.id""", since)
    med_rows = await db.fetch(
        """SELECT id, name, unit, unit_spec, packaging, price_per_unit, product_id
           FROM medications WHERE status = 'active'""")
    spec_rows = await db.fetch(
        """SELECT id, medication_id, product_id, package_unit, package_size,
                  base_unit, dose_per_package, dose_unit
           FROM medication_unit_specs WHERE COALESCE(active, TRUE)""")
    prices, _, med_default = await _load_price_context()
    price_index = build_med_price_index(
        [dict(r) for r in med_rows], [dict(r) for r in spec_rows], prices, med_default)

    by_cyc: dict = {}
    for r in rows:
        by_cyc.setdefault(r["cycle_id"], []).append(dict(r))

    reports = [build_med_report(dict(c), by_cyc.get(c["id"], []), since, today,
                                price_index=price_index)
               for c in cycles]

    # gom cross-đàn theo (thuốc × unit) — bảng "Theo loại thuốc"
    by_drug: dict = {}
    for rep in reports:
        for d in rep["drugs"]:
            g = by_drug.setdefault((d["drug"], d["unit"]), {
                "drug": d["drug"], "unit": d["unit"], "types": set(),
                "cycle_ids": set(), "total": 0.0, "cost": None,
                "price": d.get("price"), "med_id": None,
            })
            g["types"].update(d["med_types"])
            g["cycle_ids"].add(rep["cycle_id"])
            g["total"] += d["total"]
            if d.get("cost"):
                g["cost"] = round((g["cost"] or 0) + d["cost"])
            if g["price"] is None and d.get("price"):
                g["price"] = d["price"]
            if g["med_id"] is None:
                g["med_id"] = d.get("medication_id")
    by_drug_list = merge_med_catalog(
        [{"drug": g["drug"], "unit": g["unit"], "types": sorted(g["types"]),
          "cycles_n": len(g["cycle_ids"]), "total": round(g["total"], 1),
          "cost": g["cost"], "price": g["price"], "med_id": g["med_id"]}
         for g in by_drug.values()],
        [dict(r) for r in med_rows], price_index)

    return {
        "window": {"days": days, "from": since.isoformat(), "to": today.isoformat()},
        "cycles": reports,
        "by_drug": by_drug_list,
        "medications": [dict(r) for r in med_rows],
        "unit_specs": [dict(r) for r in spec_rows],
        "price_note": "Tiền thuốc là ước tính lúc hiển thị — sửa giá hôm nay, mọi đàn "
                      "trong cửa sổ tính lại. Đơn giá gắn theo LOẠI thuốc (đ/đơn vị lẻ "
                      "g·ml·chai…); quy cách/liều lấy từ unit_spec + tab Danh mục, "
                      "thiếu thì hiện — (không bịa số).",
    }


# ── Ledger (sổ cái sản lượng × kho × sản phẩm) ───────────────
#
# Sản lượng (kg/con) là thước CHÍNH — VND chỉ là ƯỚC TÍNH gắn nhãn price_source
# (operator chốt 27/11: giá VND gần trống, sửa được trong trang qua PUT /prices).
# Bốn nguồn giá, ưu tiên giảm dần:
#   manual   — products.price_per_unit điền qua form (đ/đơn vị sản phẩm)
#   txn      — unit_price của dòng import gần nhất (đ/đơn vị mua, vd 'goi')
#   catalog  — feed_types.price_per_bag ÷ feed_brands.kg_per_bag → quy về đơn vị sp
#   default  — admin_settings.feed_price_per_kg / med_price_default (chỉ quy đổi
#              được khi unit dịch được từ kg — bao/túi bỏ trống, không giả số)

_KG_LIKE_UNITS = ("kg", "l", "lít", "lit", "")          # 1 L ≈ 1 kg — ước tính, có nhãn
_G_UNITS = ("g", "gr", "ml")
_BAG_UNITS = ("bao", "bag", "túi", "tui")


def _kg_to_per_unit(per_kg: float, unit, bag_kg=None):
    """Quy đổi đ/kg → đ/đơn vị sản phẩm. None nếu unit không dịch được."""
    u = (unit or "").strip().lower()
    if u in _KG_LIKE_UNITS:
        return per_kg
    if u in _G_UNITS:
        return per_kg / 1000.0
    if u in ("tấn", "tan"):
        return per_kg * 1000.0
    if u in _BAG_UNITS and bag_kg:
        return per_kg * float(bag_kg)
    return None


def _per_unit_to_kg(per_unit: float, unit):
    """Chiều ngược lại: đ/đơn vị → đ/kg (None nếu không dịch được)."""
    u = (unit or "").strip().lower()
    if u in _KG_LIKE_UNITS:
        return per_unit
    if u in _G_UNITS:
        return per_unit * 1000.0
    if u in ("tấn", "tan"):
        return per_unit / 1000.0
    return None


def resolve_prices(products, txn_prices, catalog, feed_default, med_default):
    """Pure — testable. → {product_id: entry}.
    products:     [{id, product_type, unit, price_per_unit}]
    txn_prices:   {pid: {'unit_price', 'unit', 'unit_size'}}  (import gần nhất có giá)
    catalog:      {pid: {'price_per_kg', 'bag_kg'}}           (feed_types × brands)
    feed_default / med_default: float | None (đ/kg)
    entry: {'price_per_unit', 'price_unit', 'price_per_kg', 'price_source'}
    """
    out: dict = {}
    for p in products:
        pid = p["id"]
        unit = p.get("unit")
        ptype = (p.get("product_type") or "").strip().lower()
        manual = p.get("price_per_unit")
        if manual and float(manual) > 0:
            pu, u = float(manual), (unit or "").strip().lower()
            out[pid] = {"price_per_unit": pu, "price_unit": unit or "kg",
                        "price_per_kg": _per_unit_to_kg(pu, u), "price_source": "manual"}
            continue
        t = txn_prices.get(pid)
        if t and t.get("unit_price"):
            up = float(t["unit_price"])
            tu = (t.get("unit") or unit or "").strip()
            tl = tu.lower()
            size = t.get("unit_size")
            ust = (t.get("unit_size_type") or "").strip().lower()
            per_kg = None
            use_txn = True
            if ust == "bag" and (tl in _BAG_UNITS or tl == ""):
                # Dòng bao CŨ: unit_price là đ/bao → chia kg_per_bag (brand của
                # type map tới product). Không suy được kg/bao → bỏ nguồn txn,
                # rơi catalog/default (đừng nhân chia số bừa).
                bk = (catalog.get(pid) or {}).get("bag_kg")
                if bk:
                    per_kg = up / float(bk)
                else:
                    use_txn = False
            elif size and float(size) > 0 and tl not in _KG_LIKE_UNITS:
                per_kg = up / (float(size) / 1000.0)   # unit_size = gam trên mỗi đơn vị mua
            elif tl in _KG_LIKE_UNITS:
                per_kg = up   # dòng mới chuẩn hóa (unit 'kg', bag-flag vẫn đ/kg)
            if use_txn:
                out[pid] = {"price_per_unit": up, "price_unit": tu or unit or "kg",
                            "price_per_kg": per_kg, "price_source": "txn"}
                continue
        cat = catalog.get(pid)
        if cat:
            pk = float(cat["price_per_kg"])
            out[pid] = {"price_per_unit": _kg_to_per_unit(pk, unit, cat.get("bag_kg")),
                        "price_unit": unit or "kg", "price_per_kg": pk,
                        "price_source": "catalog"}
            continue
        default = feed_default if ptype == "feed" else (med_default if ptype == "medicine" else None)
        if default:
            pk = float(default)
            out[pid] = {"price_per_unit": _kg_to_per_unit(pk, unit),
                        "price_unit": unit or "kg", "price_per_kg": pk,
                        "price_source": "default"}
    return out


def build_ledger_rows(stock, txn_rows, consumed_feed, consumed_med, prices, idle=False):
    """Pure — testable. Một dòng per (warehouse, product).
    stock:          [{warehouse_id, warehouse_name, product_id, product_name, unit, quantity}]
    txn_rows:       [{warehouse_id, product_id, transaction_type, quantity,
                      from_warehouse_id, to_warehouse_id}]  (trong cửa sổ)
    consumed_feed:  {pid: kg}        (care_feeds, cửa sổ — quantity luôn hiểu là kg)
    consumed_med:   {pid: {'qty', 'unit'}}
    prices:         resolve_prices output
    idle:           sổ kho nghỉ ghi trước cửa sổ → dòng không có giao dịch nào
                    KHÔNG suy được đầu kỳ (không rõ "đứng" hay "quên ghi") → null
    Đầu kỳ = cuối kỳ − (nhập − xuất + chuyển_vào − chuyển_ra). Xuất đã âm ở DB → abs."""
    agg: dict = {}

    def slot(wh, pid):
        return agg.setdefault((wh, pid), {"import": 0.0, "export": 0.0,
                                          "transfer_in": 0.0, "transfer_out": 0.0})

    for t in txn_rows:
        pid = t["product_id"]
        if pid is None:
            continue
        q = float(t["quantity"] or 0)
        typ = t["transaction_type"]
        if typ == "import":
            slot(t["warehouse_id"], pid)["import"] += q
        elif typ == "export":
            slot(t["warehouse_id"], pid)["export"] += abs(q)
        elif typ == "transfer":
            if t.get("to_warehouse_id"):
                slot(t["to_warehouse_id"], pid)["transfer_in"] += abs(q)
            if t.get("from_warehouse_id"):
                slot(t["from_warehouse_id"], pid)["transfer_out"] += abs(q)

    rows = []
    for s in stock:
        pid = s["product_id"]
        a = agg.get((s["warehouse_id"], pid),
                    {"import": 0.0, "export": 0.0, "transfer_in": 0.0, "transfer_out": 0.0})
        closing = float(s["quantity"] or 0)
        net = a["import"] - a["export"] + a["transfer_in"] - a["transfer_out"]
        no_movement = not (a["import"] or a["export"] or a["transfer_in"] or a["transfer_out"])
        opening = None if (idle and no_movement) else round(closing - net, 2)
        pr = prices.get(pid) or {}
        pk = pr.get("price_per_kg")
        feed_kg = float(consumed_feed.get(pid, 0.0))
        med = consumed_med.get(pid) or {}
        med_qty = float(med.get("qty") or 0)
        med_unit = med.get("unit")
        # thuốc: chỉ nhân được giá khi đơn vị ghi sổ khớp đơn vị giá (g ≠ chai)
        med_cost = None
        if med_qty and pr.get("price_per_unit") and med_unit and \
                (med_unit or "").strip().lower() == (pr.get("price_unit") or "").strip().lower():
            med_cost = round(med_qty * pr["price_per_unit"])
        rows.append({
            "warehouse_id": s["warehouse_id"],
            "warehouse_name": s["warehouse_name"],
            "product_id": pid,
            "product_name": s["product_name"],
            "unit": s["unit"],
            "opening": opening,
            "closing": round(closing, 2),
            "import_qty": round(a["import"], 2),
            "export_qty": round(a["export"], 2),
            "transfer_in": round(a["transfer_in"], 2),
            "transfer_out": round(a["transfer_out"], 2),
            "consumed_feed_kg": round(feed_kg, 2),
            "consumed_med_qty": round(med_qty, 2),
            "consumed_med_unit": med_unit,
            "price_per_unit": pr.get("price_per_unit"),
            "price_unit": pr.get("price_unit"),
            "price_per_kg": pk,
            "price_source": pr.get("price_source"),
            "est_cost_feed": round(feed_kg * pk) if (pk and feed_kg) else (0 if pk else None),
            "est_cost_med": med_cost,
        })
    return rows


def build_data_gaps(rows, unmapped_kg, unmapped_n, last_txn, total_revenue, today):
    """Pure — khối 'trung thực' của ledger: những gì SỐ KHÔNG nói lên."""
    gaps = []
    n_no_price = sum(1 for r in rows if not r.get("price_source"))
    if n_no_price:
        gaps.append({"key": "missing_price",
                     "label": f"{n_no_price}/{len(rows)} dòng chưa có giá — VND là ước tính",
                     "value": n_no_price})
    if unmapped_n:
        gaps.append({"key": "unmapped_feed",
                     "label": f"{round(unmapped_kg, 1)} kg cám chưa ánh xạ sản phẩm "
                              f"({unmapped_n} dòng) — chỉ ước được theo giá mặc định",
                     "value": round(unmapped_kg, 1)})
    if last_txn:
        last = last_txn if isinstance(last_txn, date) else date.fromisoformat(str(last_txn)[:10])
        idle = (today - last).days
        if idle > 7:
            gaps.append({"key": "ledger_stale",
                         "label": f"Sổ kho nghỉ từ {last.isoformat()} ({idle} ngày) — "
                                  "đầu kỳ/cuối kỳ chỉ phản ánh chênh lệch app ghi",
                         "value": idle})
    if not total_revenue:
        gaps.append({"key": "no_revenue",
                     "label": "Doanh thu = 0 toàn hệ thống — phiếu xuất bán chưa được nhập",
                     "value": 0})
    return gaps


def _to_float(v):
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


async def _load_price_context():
    """Nạp 4 nguồn giá + settings → (prices map, feed_default, med_default).
    Dùng chung cho ledger + analysis — một resolver duy nhất, hai tab khớp số."""
    products = await db.fetch(
        "SELECT id, product_type, unit, price_per_unit FROM products")
    txn_price_rows = await db.fetch(
        """SELECT DISTINCT ON (product_id) product_id, unit_price, unit, unit_size,
                  unit_size_type
           FROM inventory_transactions
           WHERE transaction_type = 'import' AND unit_price > 0 AND product_id IS NOT NULL
           ORDER BY product_id, created_at DESC""")
    catalog_rows = await db.fetch(
        """SELECT ft.product_id, ft.price_per_bag / fb.kg_per_bag AS price_per_kg,
                  fb.kg_per_bag AS bag_kg
           FROM feed_types ft
           JOIN feed_brands fb ON fb.id = ft.feed_brand_id
           WHERE ft.product_id IS NOT NULL AND ft.price_per_bag > 0 AND fb.kg_per_bag > 0""")
    settings = {r["key"]: r["value"]
                for r in await db.fetch("SELECT key, value FROM admin_settings")}
    feed_default = _to_float(settings.get("feed_price_per_kg"))
    med_default = _to_float(settings.get("med_price_default"))
    prices = resolve_prices(
        [dict(p) for p in products],
        {r["product_id"]: dict(r) for r in txn_price_rows},
        {r["product_id"]: {"price_per_kg": float(r["price_per_kg"]),
                           "bag_kg": float(r["bag_kg"]) if r["bag_kg"] else None}
         for r in catalog_rows},
        feed_default, med_default)
    return prices, feed_default, med_default


@router.get("/ledger")
async def ledger(days: int = 30):
    """Sổ cái sản lượng × kho × sản phẩm, giá VND = ước tính có nhãn."""
    days = max(7, min(days, 120))
    today = now_hcm().date()
    since = today - timedelta(days=days - 1)

    stock = await db.fetch(
        """SELECT w.id AS warehouse_id, w.name AS warehouse_name,
                  p.id AS product_id, p.name AS product_name, p.unit, i.quantity
           FROM inventory i
           JOIN warehouses w ON w.id = i.warehouse_id
           JOIN products p ON p.id = i.product_id
           WHERE w.active
           ORDER BY w.id, p.name""")

    txn_rows = await db.fetch(
        """SELECT warehouse_id, product_id, transaction_type, quantity,
                  from_warehouse_id, to_warehouse_id
           FROM inventory_transactions
           WHERE created_at >= $1::date AND created_at < ($2::date + 1)""", since, today)

    feed_rows = await db.fetch(
        """SELECT product_id, SUM(quantity) AS kg FROM care_feeds
           WHERE feed_date >= $1::date AND feed_date <= $2::date AND product_id IS NOT NULL
           GROUP BY product_id""", since, today)
    med_rows = await db.fetch(
        """SELECT product_id, SUM(quantity) AS qty, MAX(unit) AS unit FROM care_medications
           WHERE med_date >= $1::date AND med_date <= $2::date AND product_id IS NOT NULL
           GROUP BY product_id""", since, today)

    prices, feed_default, med_default = await _load_price_context()
    last_txn = await db.fetchval("SELECT MAX(created_at)::date FROM inventory_transactions")

    rows = build_ledger_rows(
        [dict(s) for s in stock], [dict(t) for t in txn_rows],
        {r["product_id"]: float(r["kg"] or 0) for r in feed_rows},
        {r["product_id"]: {"qty": float(r["qty"] or 0), "unit": r["unit"]} for r in med_rows},
        prices, idle=(last_txn is None or last_txn < since))

    unmapped = await db.fetch(
        """SELECT COALESCE(c.barn_id, '(chưa gắn chuồng)') AS barn_id,
                  SUM(c.quantity) AS kg, COUNT(*) AS n
           FROM care_feeds c
           WHERE c.feed_date >= $1::date AND c.feed_date <= $2::date AND c.product_id IS NULL
           GROUP BY 1 ORDER BY 1""", since, today)
    unmapped_by_barn = [{"barn_id": r["barn_id"], "kg": round(float(r["kg"] or 0), 1),
                         "records": int(r["n"]),
                         "est_cost": round(float(r["kg"] or 0) * feed_default) if feed_default else None}
                        for r in unmapped]
    unmapped_kg = sum(b["kg"] for b in unmapped_by_barn)
    unmapped_n = sum(b["records"] for b in unmapped_by_barn)

    total_revenue = await db.fetchval(
        "SELECT COALESCE(SUM(total_amount), 0) FROM care_sales")

    return {
        "window": {"days": days, "from": since.isoformat(), "to": today.isoformat()},
        "price_note": "VND = ước tính theo nguồn ghi nhãn; thước chính là sản lượng kg",
        "defaults": {"feed_price_per_kg": feed_default, "med_price_default": med_default},
        "rows": rows,
        "unmapped_feed": {"by_barn": unmapped_by_barn, "kg": round(unmapped_kg, 1),
                          "records": unmapped_n,
                          "est_cost": round(unmapped_kg * feed_default) if feed_default else None},
        "totals": {
            "import": round(sum(r["import_qty"] for r in rows), 1),
            "export": round(sum(r["export_qty"] for r in rows), 1),
            "consumed_feed": round(sum(r["consumed_feed_kg"] for r in rows), 1),
            "est_cost": round(sum(r["est_cost_feed"] or 0 for r in rows)
                              + sum(b["est_cost"] or 0 for b in unmapped_by_barn)),
        },
        "data_gaps": build_data_gaps(rows, unmapped_kg, unmapped_n, last_txn,
                                     float(total_revenue or 0), today),
        "ledger_last_txn": last_txn.isoformat() if last_txn else None,
    }


class PricesIn(BaseModel):
    product_id: Optional[int] = None
    price_per_unit: Optional[float] = Field(default=None, gt=0)
    feed_default_price: Optional[float] = Field(default=None, gt=0)


@router.put("/prices")
async def put_prices(req: PricesIn):
    """Form điền giá — write có kiểm soát ĐẦU TIÊN của admin console.
    price_per_unit: đ/đơn vị sản phẩm (products.price_per_unit, nguồn 'manual').
    feed_default_price: đ/kg (admin_settings.feed_price_per_kg, nguồn 'default')."""
    if req.price_per_unit is None and req.feed_default_price is None:
        raise HTTPException(400, "Cần ít nhất một giá (price_per_unit hoặc feed_default_price)")
    result = {"ok": True}

    if req.price_per_unit is not None:
        if req.product_id is None:
            raise HTTPException(400, "Thiếu product_id cho price_per_unit")
        prod = await db.fetchrow(
            "SELECT id, name, unit FROM products WHERE id = $1", req.product_id)
        if not prod:
            raise HTTPException(404, f"Không tìm thấy sản phẩm #{req.product_id}")
        await db.execute(
            "UPDATE products SET price_per_unit = $1, updated_at = NOW() WHERE id = $2",
            req.price_per_unit, req.product_id)
        has_stock = await db.fetchval(
            "SELECT 1 FROM inventory WHERE product_id = $1 LIMIT 1", req.product_id)
        result["product"] = {"id": prod["id"], "name": prod["name"], "unit": prod["unit"]}
        if not has_stock:
            result["note"] = ("Đã lưu giá — kho chưa có dòng tồn cho sản phẩm này "
                              "nên gương kho/ledger chưa hiển thị (tab Phân tích vẫn dùng được).")

    if req.feed_default_price is not None:
        await db.execute(
            """INSERT INTO admin_settings (key, value, updated_at)
               VALUES ('feed_price_per_kg', $1, NOW())
               ON CONFLICT (key) DO UPDATE
               SET value = EXCLUDED.value, updated_at = NOW()""",
            str(req.feed_default_price))
        result["feed_default_price"] = req.feed_default_price
    return result


# ── Analysis (tổng hợp + phân tích đàn) ──────────────────────
#
# Nguồn chính: cycle_daily_snapshots (care_data đủ 100% trong cửa sổ snapshot).
# Bẫy đã kết luận (flock-comparison memory): ngày không ghi ≠ đàn không ăn —
# trung bình g/con/ngày CHIA CẢ số ngày cửa sổ, đứt ghi là cờ riêng.
# FCR gate theo WEIGHT_FRESH_DAYS (chuẩn src/farm/cycle_service.py:356-373);
# đàn đóng lâu: cân cũ là bình thường, weight_age tính đến ngày kết thúc.

def compute_fcr(total_feed_kg, alive, latest_weight_g, weight_age_days,
                fresh_days=WEIGHT_FRESH_DAYS):
    """Pure — cùng chuẩn cycle_service: FCR = cám(kg) / thịt(kg), None khi cân cũ."""
    if not (latest_weight_g and alive and alive > 0
            and weight_age_days is not None and weight_age_days <= fresh_days):
        return None
    meat_kg = alive * float(latest_weight_g) / 1000.0
    if not total_feed_kg or meat_kg <= 0:
        return None   # FCR = 0 với đàn chưa ghi cám nào là số vô nghĩa
    return round(total_feed_kg / meat_kg, 2)


def _snap_num(care_data, key):
    if not isinstance(care_data, dict):
        return None
    v = care_data.get(key)
    return float(v) if v is not None else None


def build_cycle_analysis(cycle, snaps, wrows, totals, price_feed, today, since,
                         feed_day=None):
    """Pure — testable. Một đàn → chuỗi ngày + KPI cửa sổ + FCR toàn kỳ.
    snaps:  [{snapshot_date, day_age, current_count, deaths_today, care_data, sensor_data}]
    wrows:  [{weigh_date, avg_weight}] TOÀN BỘ lịch sử (window cho chart, full cho FCR)
    totals: {'feed_kg','deaths','sold','revenue'} toàn kỳ
    price_feed: {'price_per_kg','price_source'} | {} (rỗng → chưa có giá)
    feed_day: {date: kg} từ care_feeds theo ngày — NGUỒN SỰ THẬT. Snapshot
        job chạy 0h30 và chỉ chụp feed_date = hôm đó MỘT lần; cám ghi bù sau
        (chiều tối / nhiều ngày) vĩnh viễn không vào snapshot → feed_kg cửa
        sổ previously undercounted (C20: 7.525 vs 12.025 — 08/12/2026).
        Có feed_day → override mọi giá trị cám; None → fallback snapshot."""
    start = cycle["start_date"]
    end_ref = cycle.get("actual_end_date") or today
    w_start, w_end = max(since, start), min(today, end_ref)
    # đàn đóng TRƯỚC cửa sổ → w_end < w_start: cửa sổ rỗng, không phải số âm
    window_days = max((w_end - w_start).days + 1, 0)

    series, weight_points = [], []
    feed_window = 0.0
    water_window = 0.0
    feed_days = 0
    temps = []
    snap_dates = set()
    for s in snaps:
        d = s["snapshot_date"]
        if not (w_start <= d <= w_end):
            continue
        if feed_day is not None:
            fk = float(feed_day.get(d, 0.0) or 0.0)   # care_feeds wins
        else:
            fk = _snap_num(s["care_data"], "feed_kg") or 0.0
        wl = _snap_num(s["care_data"], "water_liters")
        temp = None
        sd = s.get("sensor_data")
        if isinstance(sd, dict) and isinstance(sd.get("temperature"), dict):
            temp = sd["temperature"].get("avg")
        series.append({"date": d.isoformat(), "day_age": s["day_age"],
                       "feed_kg": fk, "water_l": wl,
                       "deaths": int(s["deaths_today"] or 0),
                       "count": s["current_count"], "temp": temp})
        feed_window += fk
        water_window += wl or 0
        if fk > 0:
            feed_days += 1
        if temp is not None:
            temps.append(float(temp))
        snap_dates.add(d)
    # Birds count must come from snapshot rows — feed-only backfill rows
    # below carry count=None (they exist only so window sums are truthful).
    birds_now = series[-1]["count"] if series else None

    if feed_day:
        # care_feeds là nguồn sự thật: tổng cửa sổ tính thẳng từ nó, kể cả
        # ngày chưa có snapshot row (ghi bù sau đêm chụp).
        for d, kg in sorted(feed_day.items()):
            if kg > 0 and w_start <= d <= w_end and d not in snap_dates:
                series.append({"date": d.isoformat(),
                               "day_age": (d - start).days if start else None,
                               "feed_kg": kg, "water_l": None,
                               "deaths": 0, "count": None, "temp": None})
        series.sort(key=lambda r: r["date"])
        feed_window = sum(kg for d, kg in feed_day.items() if w_start <= d <= w_end)
        feed_days = sum(1 for d, kg in feed_day.items()
                        if w_start <= d <= w_end and kg > 0)

    for w in wrows:
        d = w["weigh_date"]
        if d and w_start <= d <= w_end and w.get("avg_weight"):
            weight_points.append({"date": d.isoformat(), "g": float(w["avg_weight"])})

    latest_w = wrows[-1] if wrows else None
    weight_age = (end_ref - latest_w["weigh_date"]).days \
        if latest_w and latest_w.get("weigh_date") else None
    # tuổi cân cho NHÃN FE: đàn đang nuôi so với hôm nay, đàn đóng so với ngày kết thúc
    stale_label_age = (today - latest_w["weigh_date"]).days \
        if latest_w and latest_w.get("weigh_date") else None

    initial = cycle["initial_count"] or 0
    deaths = int(totals.get("deaths") or 0)
    sold = int(totals.get("sold") or 0)
    alive = max(initial - deaths - sold, 0)
    if birds_now is None:
        birds_now = alive if cycle["status"] == "closed" else None
    avg_g = round(feed_window * 1000 / window_days / birds_now, 1) \
        if (birds_now and window_days > 0) else None
    gap_days = max(window_days - feed_days, 0) if window_days > 0 else 0

    pk = (price_feed or {}).get("price_per_kg")
    feed_total = float(totals.get("feed_kg") or 0)
    fcr = compute_fcr(feed_total, alive,
                      float(latest_w["avg_weight"]) if latest_w and latest_w.get("avg_weight") else None,
                      weight_age)

    flags = []
    if window_days == 0:
        flags.append("before_window")   # đàn đóng trước cửa sổ — số là toàn kỳ, chuỗi trống
    elif not series:
        flags.append("no_snapshots")
    if not wrows:
        flags.append("no_weights")
    elif stale_label_age is not None and cycle["status"] == "active" \
            and stale_label_age > WEIGHT_FRESH_DAYS:
        flags.append("stale_flock")
    if window_days > 0 and gap_days > max(2, window_days * 0.2):
        flags.append("feed_gaps")
    if not (totals.get("revenue") or 0):
        flags.append("no_revenue")

    return {
        "cycle_id": cycle["id"],
        "name": cycle.get("name") or cycle.get("code") or f"#{cycle['id']}",
        "barn_id": cycle["barn_id"],
        "status": cycle["status"],
        "start_date": start.isoformat(),
        "end_date": cycle["actual_end_date"].isoformat() if cycle.get("actual_end_date") else None,
        "initial_count": initial,
        "window_days": window_days,
        "birds_now": birds_now,
        "alive": alive,
        "feed_kg": round(feed_window, 1),
        "feed_kg_total": round(feed_total, 1),
        "water_l": round(water_window, 1),
        "deaths": deaths,
        "mortality_pct": round(deaths / initial * 100, 2) if initial else None,
        "avg_g_per_bird_day": avg_g,
        "gap_days": gap_days,
        "feed_days": feed_days,
        "temp_avg": round(sum(temps) / len(temps), 1) if temps else None,
        "weight_points": weight_points,
        "latest_weight_g": float(latest_w["avg_weight"]) if latest_w and latest_w.get("avg_weight") else None,
        "weight_age_days": stale_label_age,
        "fcr": fcr,
        "sold": sold,
        "revenue": round(float(totals.get("revenue") or 0)),
        "est_feed_cost": round(feed_total * pk) if pk else None,
        "price_source": (price_feed or {}).get("price_source"),
        "flags": flags,
        "series": series,
    }


def build_ledger_cycle_costs(feeds, meds, prices, feed_default):
    """Pure — giá vốn ước tính toàn kỳ của MỘT đàn từ dòng cám/thuốc theo sản phẩm.
    cám:  {cycle_id: [(product_id|None, kg)]}     — product NULL → giá mặc định (đ/kg)
    thuốc:{cycle_id: [(product_id|None, qty, unit)]} — chỉ tính khi giá khớp đơn vị
    → {cycle_id: {'feed_cost': v|None, 'med_cost': v|None, 'feed_priced': bool,
                  'med_partial': bool}}"""
    out = {}
    for cid in set(list(feeds.keys()) + list(meds.keys())):
        feed_cost, feed_priced = 0.0, True
        for pid, kg in feeds.get(cid, []):
            pk = (prices.get(pid) or {}).get("price_per_kg") if pid else None
            if pk is None:
                pk = feed_default
            if pk is None:
                feed_priced = False
            else:
                feed_cost += kg * pk
        med_cost, med_partial = 0.0, False
        for pid, qty, unit in meds.get(cid, []):
            pr = prices.get(pid) if pid else None
            if pr and pr.get("price_per_unit") and unit and \
                    str(unit).strip().lower() == str(pr.get("price_unit") or "").strip().lower():
                med_cost += qty * pr["price_per_unit"]
            else:
                med_partial = True
        # tổng một phần (thiếu giá vài dòng) còn giả dối hơn cả không có số → None
        out[cid] = {"feed_cost": round(feed_cost) if (feeds.get(cid) and feed_priced) else None,
                    "med_cost": round(med_cost) if med_cost else None,
                    "feed_priced": feed_priced,
                    "med_partial": med_partial}
    return out


@router.get("/analysis")
async def analysis(days: int = 60, include_closed: int = 1):
    """Tổng hợp + phân tích đàn — thay ~80% script _diag so sánh đàn dạng lặp."""
    days = max(14, min(days, 120))
    today = now_hcm().date()
    since = today - timedelta(days=days - 1)

    # đàn đang nuôi + đàn đóng trong 120 ngày qua (fixed, không phụ thuộc days —
    # so sánh lịch sử cần thấy cả đàn vừa tắt)
    cycles = await db.fetch(
        """SELECT id, name, code, barn_id, start_date, actual_end_date, status, initial_count
           FROM cycles WHERE start_date IS NOT NULL
             AND (status = 'active' OR (status = 'closed' AND actual_end_date >= $1))
           ORDER BY id""", today - timedelta(days=120))
    if not include_closed:
        cycles = [c for c in cycles if c["status"] == "active"]

    snaps = await db.fetch(
        """SELECT cycle_id, snapshot_date, day_age, current_count, deaths_today,
                  care_data, sensor_data
           FROM cycle_daily_snapshots
           WHERE snapshot_date >= $1::date AND snapshot_date <= $2::date
           ORDER BY cycle_id, snapshot_date""", since, today)
    # TOÀN BỘ cân (chart lọc cửa sổ trong hàm pure; FCR/đàn đóng cần lịch sử đầy đủ)
    weights = await db.fetch(
        "SELECT cycle_id, weigh_date, avg_weight FROM care_weights ORDER BY cycle_id, weigh_date")
    feed_tot = await db.fetch(
        """SELECT cycle_id, SUM(quantity) AS kg FROM care_feeds
           WHERE cycle_id IS NOT NULL GROUP BY cycle_id""")
    # cám THEO NGÀY từ nguồn sự thật — snapshot feed_kg stale vì job 0h30 chỉ
    # chụp một lần, ghi bù sau không bao giờ vào snapshot (xem C20: 7.525/12.025)
    feed_daily = await db.fetch(
        """SELECT cycle_id, feed_date, SUM(quantity) AS kg FROM care_feeds
           WHERE cycle_id IS NOT NULL AND feed_date >= $1 AND feed_date <= $2
           GROUP BY cycle_id, feed_date""", since, today)
    death_tot = await db.fetch("SELECT cycle_id, SUM(count) AS n FROM care_deaths GROUP BY cycle_id")
    sale_tot = await db.fetch(
        """SELECT cycle_id, SUM(count) AS n, COALESCE(SUM(total_amount), 0) AS amt
           FROM care_sales GROUP BY cycle_id""")
    # dòng cám/thuốc theo đàn × sản phẩm (giá vốn ước tính toàn kỳ)
    feed_lines = await db.fetch(
        """SELECT cycle_id, product_id, SUM(quantity) AS kg FROM care_feeds
           WHERE cycle_id IS NOT NULL GROUP BY cycle_id, product_id""")
    med_lines = await db.fetch(
        """SELECT cycle_id, product_id, SUM(quantity) AS qty, MAX(unit) AS unit
           FROM care_medications WHERE cycle_id IS NOT NULL GROUP BY cycle_id, product_id""")

    # giá: dùng lại đúng resolver của ledger (manual → txn → catalog → default)
    prices, feed_default, _med_default = await _load_price_context()

    snaps_by: dict = {}
    for s in snaps:
        d = dict(s)
        # asyncpg trả jsonb dạng str nếu pool chưa gắn JSON codec — chuẩn hóa cả hai
        for k in ("care_data", "sensor_data"):
            if isinstance(d.get(k), str):
                try:
                    d[k] = json.loads(d[k])
                except (ValueError, TypeError):
                    d[k] = {}
        snaps_by.setdefault(d["cycle_id"], []).append(d)
    w_by: dict = {}
    for w in weights:
        w_by.setdefault(w["cycle_id"], []).append(dict(w))
    feed_map = {r["cycle_id"]: float(r["kg"] or 0) for r in feed_tot}
    feed_day_by: dict = {}
    for r in feed_daily:
        feed_day_by.setdefault(r["cycle_id"], {})[r["feed_date"]] = float(r["kg"] or 0)
    death_map = {r["cycle_id"]: int(r["n"] or 0) for r in death_tot}
    sale_map = {r["cycle_id"]: (int(r["n"] or 0), float(r["amt"] or 0)) for r in sale_tot}
    feed_lines_by: dict = {}
    for r in feed_lines:
        feed_lines_by.setdefault(r["cycle_id"], []).append(
            (r["product_id"], float(r["kg"] or 0)))
    med_lines_by: dict = {}
    for r in med_lines:
        med_lines_by.setdefault(r["cycle_id"], []).append(
            (r["product_id"], float(r["qty"] or 0), r["unit"]))
    cost_by_cycle = build_ledger_cycle_costs(
        feed_lines_by, med_lines_by, prices, feed_default)

    flocks = []
    for c in cycles:
        c = dict(c)
        cid = c["id"]
        sold, rev = sale_map.get(cid, (0, 0.0))
        totals = {"feed_kg": feed_map.get(cid, 0.0), "deaths": death_map.get(cid, 0),
                  "sold": sold, "revenue": rev}
        flock = build_cycle_analysis(c, snaps_by.get(cid, []), w_by.get(cid, []),
                                     totals, {}, today, since,
                                     feed_day=feed_day_by.get(cid, {}))
        cc = cost_by_cycle.get(cid, {})
        flock["est_feed_cost"] = cc.get("feed_cost")
        flock["est_med_cost"] = cc.get("med_cost")
        flock["feed_priced"] = cc.get("feed_priced", True)
        flock["med_partial"] = cc.get("med_partial", False)
        flock["price_source"] = "mixed" if flock["est_feed_cost"] is not None else None
        flocks.append(flock)

    return {
        "window": {"days": days, "from": since.isoformat(), "to": today.isoformat()},
        "feed_price_per_kg": feed_default,
        "weight_fresh_days": WEIGHT_FRESH_DAYS,
        "flocks": flocks,
        "note": "Kinh tế = ước tính theo giá đã nhãn; ngày đứt ghi KHÔNG tính là đàn không ăn",
    }


# ── Catalog (Danh mục & ánh xạ — giai đoạn 2) ─────────────────
#
# Nền cho kế toán: mọi join key (feed_types.product_id, feed_brands.product_id,
# medications.product_id) đã có sẵn cột — thiếu là CHÍNH SÁCH ánh xạ. Tab Danh mục
# sửa đúng chỗ đó: % type map, % med bridge, specs, chuồng mồ côi, cám chưa kg.

_PACKAGE_UNITS = {"chai": "chai", "lo": "lọ", "lọ": "lọ", "tui": "túi", "túi": "túi",
                  "vien": "viên", "viên": "viên", "ong": "ống", "ống": "ống",
                  "goi": "gói", "gói": "gói", "bao": "bao"}
_BASE_UNITS = {"ml": "ml", "g": "g", "gr": "g", "gram": "g", "kg": "kg",
               "lit": "lít", "lít": "lít", "lieu": "liều", "liều": "liều"}

_MAPPING_TABLES = {  # kind → (bảng, nhóm product_type được chấp nhận)
    "feed_type": ("feed_types", "feed"),
    "feed_brand": ("feed_brands", "feed"),
    "medication": ("medications", "medicine"),
}


class MappingIn(BaseModel):
    kind: str
    id: int
    product_id: Optional[int] = None


class UnitSpecIn(BaseModel):
    # 139: spec gắn THẲNG vào thuốc (medication_id) — 20/24 loại chưa bắc
    # sản phẩm kho vẫn khai quy cách được; đúng MỘT trong hai target
    product_id: Optional[int] = Field(None, gt=0)
    medication_id: Optional[int] = Field(None, gt=0)
    package_unit: str = Field(..., min_length=1, max_length=50)
    package_size: float = Field(..., gt=0)
    base_unit: str = Field(..., min_length=1, max_length=20)
    dose_per_package: Optional[int] = Field(None, ge=0)
    dose_unit: Optional[str] = Field(None, max_length=20)
    notes: Optional[str] = None
    active: bool = True


class UnitSpecPatchIn(BaseModel):
    package_unit: Optional[str] = Field(None, min_length=1, max_length=50)
    package_size: Optional[float] = Field(None, gt=0)
    base_unit: Optional[str] = Field(None, min_length=1, max_length=20)
    dose_per_package: Optional[int] = Field(None, ge=0)
    dose_unit: Optional[str] = Field(None, max_length=20)
    notes: Optional[str] = None
    active: Optional[bool] = None


class ProductUnitIn(BaseModel):
    unit: str = Field(..., min_length=1, max_length=20)


def _validate_spec_fields(package_unit, base_unit):
    """Pure — allowlist đơn vị. Trả (package_unit, base_unit) đã chuẩn hóa."""
    pu = _PACKAGE_UNITS.get((package_unit or "").strip().lower())
    if not pu:
        raise HTTPException(400, "package_unit phải thuộc: "
                                 + ", ".join(sorted(set(_PACKAGE_UNITS.values()))))
    bu = _BASE_UNITS.get((base_unit or "").strip().lower())
    if not bu:
        raise HTTPException(400, "base_unit phải thuộc: "
                                 + ", ".join(sorted(set(_BASE_UNITS.values()))))
    return pu, bu


def build_catalog_health(feed_types, medications, specs, barns,
                         barn_ids_with_wh, unmapped_kg, unmapped_n, window_days=30):
    """Pure — testable. Sức khỏe danh mục cho tab Danh mục.
    feed_types/medications: [{product_id, ...}]   specs: [row]
    barns: [{id, name, has_active_cycle}] đang active
    barn_ids_with_wh: set[str] — chuồng có kho gắn hoặc default
    unmapped_kg/n: cám đã ghi cửa sổ nhưng chưa ánh xạ sản phẩm."""
    ft_total = len(feed_types)
    ft_mapped = sum(1 for t in feed_types if t.get("product_id"))
    med_total = len(medications)
    med_bridged = sum(1 for m in medications if m.get("product_id"))
    return {
        "feed_types": {"total": ft_total, "mapped": ft_mapped,
                       "pct": round(100 * ft_mapped / ft_total) if ft_total else None},
        "medications": {"total": med_total, "bridged": med_bridged,
                        "pct": round(100 * med_bridged / med_total) if med_total else None},
        "specs": len(specs),
        "orphan_barns": [b for b in barns if b["id"] not in barn_ids_with_wh],
        "unmapped_feed": {"kg": round(float(unmapped_kg or 0), 1),
                          "records": int(unmapped_n or 0), "days": window_days},
    }


@router.get("/catalog")
async def get_catalog():
    """Một payload cho tab Danh mục — danh mục + ánh xạ + sức khỏe."""
    today = now_hcm().date()
    since30 = today - timedelta(days=29)
    since90 = today - timedelta(days=89)

    products = await db.fetch(
        """SELECT p.id, p.name, p.code, p.product_type, p.unit, p.price_per_unit,
                  EXISTS(SELECT 1 FROM inventory i WHERE i.product_id = p.id) AS has_stock
           FROM products p ORDER BY p.product_type, p.name""")
    brands = await db.fetch(
        """SELECT b.id, b.name, b.product_id, b.kg_per_bag, b.status,
                  (SELECT COUNT(*) FROM feed_types ft
                    WHERE ft.feed_brand_id = b.id AND ft.status = 'active') AS type_count
           FROM feed_brands b ORDER BY b.name""")
    types = await db.fetch(
        """SELECT t.id, t.name, t.code, t.feed_brand_id, b.name AS brand_name,
                  b.kg_per_bag, t.product_id, t.price_per_bag, t.suggested_stage, t.status
           FROM feed_types t LEFT JOIN feed_brands b ON b.id = t.feed_brand_id
           ORDER BY b.name NULLS LAST, t.name""")
    meds = await db.fetch(
        """SELECT m.id, m.name, m.unit, m.category, m.product_id, m.price_per_unit,
                  (SELECT COUNT(*) FROM care_medications c
                    WHERE c.medication_id = m.id AND c.med_date >= $1::date
                      AND c.med_date <= $2::date) AS usage_90d
           FROM medications m WHERE m.status = 'active' ORDER BY m.name""", since90, today)
    specs = await db.fetch(
        """SELECT s.id, s.product_id, p.name AS product_name,
                  s.medication_id, m.name AS medication_name, s.package_unit,
                  s.package_size, s.base_unit, s.dose_per_package, s.dose_unit,
                  s.notes, s.active
           FROM medication_unit_specs s
           LEFT JOIN products p ON p.id = s.product_id
           LEFT JOIN medications m ON m.id = s.medication_id
           ORDER BY COALESCE(m.name, p.name), s.package_unit""")
    warehouses = await db.fetch(
        """SELECT w.id, w.code, w.name, w.warehouse_type, w.barn_id, w.is_central, w.active
           FROM warehouses w WHERE w.active = TRUE
           ORDER BY w.warehouse_type, w.name""")
    barns = await db.fetch(
        """SELECT b.id, b.name,
                  EXISTS(SELECT 1 FROM cycles c
                          WHERE c.barn_id = b.id AND c.status = 'active') AS has_active_cycle
           FROM barns b WHERE b.active = TRUE ORDER BY b.name""")
    defaults = await db.fetch(
        """SELECT bdw.barn_id, bdw.warehouse_type, bdw.warehouse_id,
                  w.name AS warehouse_name
           FROM barn_default_warehouses bdw JOIN warehouses w ON w.id = bdw.warehouse_id""")
    unmapped = await db.fetchrow(
        """SELECT COALESCE(SUM(quantity), 0) AS kg, COUNT(*) AS n
           FROM care_feeds
           WHERE feed_date >= $1::date AND feed_date <= $2::date AND product_id IS NULL""",
        since30, today)

    barn_ids_with_wh = ({w["barn_id"] for w in warehouses if w["barn_id"]}
                        | {d["barn_id"] for d in defaults})
    health = build_catalog_health(
        [dict(r) for r in types], [dict(r) for r in meds], [dict(r) for r in specs],
        [dict(r) for r in barns], barn_ids_with_wh,
        unmapped["kg"], unmapped["n"], window_days=30)

    return {
        "window": {"unmapped_days": 30, "usage_days": 90,
                   "from": since30.isoformat(), "to": today.isoformat()},
        "products": [dict(r) for r in products],
        "feed_brands": [dict(r) for r in brands],
        "feed_types": [dict(r) for r in types],
        "medications": [dict(r) for r in meds],
        "unit_specs": [dict(r) for r in specs],
        "warehouses": [dict(r) for r in warehouses],
        "barns": [dict(r) for r in barns],
        "default_warehouses": [dict(r) for r in defaults],
        "health": health,
    }


@router.put("/mappings")
async def put_mapping(req: MappingIn):
    """Ánh xạ danh mục ↔ sản phẩm kho. product_id = null để gỡ bỏ."""
    spec = _MAPPING_TABLES.get(req.kind)
    if spec is None:
        raise HTTPException(400, "kind phải là feed_type | feed_brand | medication")
    table, group = spec
    if req.product_id is not None:
        prod = await db.fetchrow(
            "SELECT id, name, product_type FROM products WHERE id = $1", req.product_id)
        if not prod:
            raise HTTPException(404, f"Không tìm thấy sản phẩm #{req.product_id}")
        ptype = (prod["product_type"] or "").strip().lower()
        allowed = {"feed"} if group == "feed" else {"medicine", "medication"}
        if ptype not in allowed:
            raise HTTPException(
                400, f"'{prod['name']}' nhóm '{ptype}' — không khớp '{group}'")
    row = await db.fetchrow(
        f"UPDATE {table} SET product_id = $1 WHERE id = $2 RETURNING id, product_id",
        req.product_id, req.id)
    if not row:
        raise HTTPException(404, f"Không tìm thấy {req.kind} #{req.id}")
    return {"ok": True, "kind": req.kind, "id": row["id"], "product_id": row["product_id"]}


@router.post("/unit-specs")
async def create_unit_spec(req: UnitSpecIn):
    if (req.product_id is None) == (req.medication_id is None):
        raise HTTPException(400, "Cần đúng một target: product_id HOẶC medication_id")
    pu, bu = _validate_spec_fields(req.package_unit, req.base_unit)
    if req.medication_id is not None:
        owner = await db.fetchrow("SELECT id, name FROM medications WHERE id = $1",
                                  req.medication_id)
        if not owner:
            raise HTTPException(404, f"Không tìm thấy thuốc #{req.medication_id}")
    else:
        owner = await db.fetchrow("SELECT id, name FROM products WHERE id = $1",
                                  req.product_id)
        if not owner:
            raise HTTPException(404, f"Không tìm thấy sản phẩm #{req.product_id}")
    try:
        row = await db.fetchrow(
            """INSERT INTO medication_unit_specs
            (product_id, medication_id, package_unit, package_size, base_unit,
             dose_per_package, dose_unit, notes, active)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING *""",
            req.product_id, req.medication_id, pu, req.package_size, bu,
            req.dose_per_package, req.dose_unit, req.notes, req.active)
    except Exception as e:
        if "unique" in str(e).lower():
            raise HTTPException(409, f"'{owner['name']}' đã có quy cách '{pu}'")
        raise
    return {"ok": True, "spec": dict(row)}


@router.put("/unit-specs/{spec_id}")
async def update_unit_spec(spec_id: int, req: UnitSpecPatchIn):
    old = await db.fetchrow(
        "SELECT * FROM medication_unit_specs WHERE id = $1", spec_id)
    if not old:
        raise HTTPException(404, "Không tìm thấy quy cách")
    pu, bu = _validate_spec_fields(
        req.package_unit if req.package_unit is not None else old["package_unit"],
        req.base_unit if req.base_unit is not None else old["base_unit"])
    row = await db.fetchrow(
        """UPDATE medication_unit_specs SET
               package_unit = $2, package_size = $3, base_unit = $4,
               dose_per_package = $5, dose_unit = $6, notes = $7, active = $8
           WHERE id = $1 RETURNING *""",
        spec_id, pu,
        req.package_size if req.package_size is not None else float(old["package_size"]),
        bu,
        req.dose_per_package if req.dose_per_package is not None else old["dose_per_package"],
        req.dose_unit if req.dose_unit is not None else old["dose_unit"],
        req.notes if req.notes is not None else old["notes"],
        req.active if req.active is not None else old["active"])
    return {"ok": True, "spec": dict(row)}


@router.delete("/unit-specs/{spec_id}")
async def delete_unit_spec(spec_id: int):
    n = await db.execute("DELETE FROM medication_unit_specs WHERE id = $1", spec_id)
    if int(n.split()[-1]) == 0:
        raise HTTPException(404, "Không tìm thấy quy cách")
    return {"ok": True}


@router.put("/products/{product_id}")
async def put_product_unit(product_id: int, req: ProductUnitIn):
    """Chỉ sửa đơn vị tính — giá đã có PUT /prices.
    Cần cho sản phẩm thuốc unit NULL (BMD/Vetpro): resolve_prices coi null ≈ kg."""
    unit = req.unit.strip()
    if not unit:
        raise HTTPException(400, "unit rỗng")
    row = await db.fetchrow(
        "UPDATE products SET unit = $1, updated_at = NOW() WHERE id = $2 RETURNING id, name, unit",
        unit, product_id)
    if not row:
        raise HTTPException(404, f"Không tìm thấy sản phẩm #{product_id}")
    return {"ok": True, "product": dict(row)}
