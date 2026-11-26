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


@router.get("/consumption")
async def consumption(days: int = 14):
    """Dải đo tiêu thụ theo đàn đang nuôi: g/con/ngày, thụt/nhảy, đứt ghi, phủ nước."""
    days = max(3, min(days, 60))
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


def build_med_report(cycle: dict, rows: list, since, today) -> dict:
    """Pure — testable. rows: dicts {med_date, med_type, quantity, unit, method,
    shift, medication_name, custom_name, product_name}, đã lọc theo cửa sổ."""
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
        })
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
    chuỗi ngày kháng sinh. days 3..90 (thuốc dùng theo phác đồ dài hơn cám)."""
    days = max(3, min(days, 90))
    today = now_hcm().date()
    since = today - timedelta(days=days - 1)

    cycles = await db.fetch(
        """SELECT id, name, code, barn_id, start_date, initial_count
           FROM cycles WHERE status = 'active' AND start_date IS NOT NULL
           ORDER BY id""")
    rows = await db.fetch(
        """SELECT m.cycle_id, m.med_date, m.med_type, m.quantity, m.unit,
                  m.method, m.shift, m.medication_name, m.custom_name, p.name AS product_name
           FROM care_medications m
           LEFT JOIN products p ON p.id = m.product_id
           WHERE m.med_date >= $1 AND m.cycle_id IS NOT NULL
           ORDER BY m.cycle_id, m.med_date, m.id""", since)

    by_cycle: dict = {}
    for r in rows:
        by_cycle.setdefault(r["cycle_id"], []).append(dict(r))

    reports = [build_med_report(dict(c), by_cycle.get(c["id"], []), since, today)
               for c in cycles]
    return {
        "window": {"days": days, "from": since.isoformat(), "to": today.isoformat()},
        "cycles": reports,
    }
