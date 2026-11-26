"""Admin console API — giai đoạn 1 (kiểm soát dữ liệu, không phân quyền thêm).

Endpoints (all auth-required via require_auth, router-level):

    GET  /api/admin/warehouse-overview?days=7 — tồn kho × burn-rate × flags bất thường
    POST /api/admin/query                     — workbench SELECT-only {sql} → columns/rows
    POST /api/admin/query/csv                 — cùng SQL, trả text/csv (UTF-8 BOM, mở Excel)
    GET  /api/admin/saved-views               — danh sách truy vấn lưu
    POST /api/admin/saved-views               — tạo {name, description?, sql}
    PUT  /api/admin/saved-views/{id}          — sửa
    DELETE /api/admin/saved-views/{id}        — xóa

An toàn workbench: chỉ SELECT/WITH, một câu, chạy trong READ ONLY transaction
với statement_timeout — kể cả SQL lồng thủ thuật cũng không ghi được.
"""
import csv
import io
import json
import logging
import re
import time
from datetime import timedelta
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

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
    days = max(1, min(days, 90))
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
                  SUM(ABS(quantity)) FILTER (WHERE transaction_type='export') AS export_qty,
                  SUM(quantity) FILTER (WHERE transaction_type='import') AS import_qty,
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

        flags = []
        if qty < 0:
            flags.append("negative")
        if feed_qty > 0 and export_qty == 0:
            flags.append("no_stock_movement")   # ghi cho ăn mà kho không nhúc nhích
        if burn > 0 and export_qty > 1.5 * feed_qty + 10:
            flags.append("unexpected_drop")     # kho tụt nhanh hơn lượng ghi ăn
        if qty > 0 and days_left is not None and days_left < LOW_SUPPLY_DAYS:
            flags.append("running_low")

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
        "barn_flows": barn_flows,
        "orphan_barns": orphan_barns,
        "rows": rows,
        "unmapped_feed": {"quantity": round(unmapped_qty, 1),
                          "records": int(unmapped_feed["n"] or 0)},
        "feed_product_coverage_pct": coverage,
        "low_supply_days": LOW_SUPPLY_DAYS,
    }
