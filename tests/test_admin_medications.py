"""build_med_report — tests thuần (không cần DB).

Bất biến từ nghiên cứu cơ cấu ghi thuốc (26/11):
- canonical = medication_name > custom_name > product_name > (ẩn danh)
- unit tự do ⇒ tổng chỉ nhân thuận trong cùng (thuốc × unit)
- antibiotic_active = có dòng antibiotic trong 3 ngày cuối cửa sổ
"""
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.server.routes.admin import (
    build_med_report, canonical_drug, build_med_price_index, merge_med_catalog,
)

TODAY = date(2026, 11, 26)
SINCE = TODAY - timedelta(days=13)


def _cycle():
    return {"id": 20, "name": "C20", "code": "C20", "barn_id": "barn-05",
            "start_date": date(2026, 9, 28), "initial_count": 2550}


def _row(d, name=None, custom=None, product=None, qty=100, unit="g",
         mtype="medicine", method="water", shift="sang"):
    return {"med_date": d, "med_type": mtype, "quantity": qty, "unit": unit,
            "method": method, "shift": shift,
            "medication_name": name, "custom_name": custom, "product_name": product}


def test_canonical_priority():
    assert canonical_drug({"medication_name": "Doxy", "custom_name": "do x",
                           "product_name": "X"}) == "Doxy"
    assert canonical_drug({"medication_name": "", "custom_name": "Men",
                           "product_name": "X"}) == "Men"
    assert canonical_drug({"medication_name": None, "custom_name": None,
                           "product_name": "Sunpha"}) == "Sunpha"
    assert canonical_drug({}) == "(ẩn danh)"


def test_grouping_by_drug_and_unit():
    rows = [
        _row(SINCE, custom="Timi", qty=320, unit="ml"),
        _row(SINCE + timedelta(days=1), custom="Timi", qty=200, unit="ml"),
        _row(SINCE + timedelta(days=1), custom="Timi", qty=5, unit="liều"),  # khác unit → nhóm khác
        _row(SINCE, custom="Doxy", qty=160, unit="g"),
    ]
    r = build_med_report(_cycle(), rows, SINCE, TODAY)
    assert r["entries"] == 4
    assert r["days_used"] == 2
    by = {(d["drug"], d["unit"]): d for d in r["drugs"]}
    assert by[("Timi", "ml")]["total"] == 520.0
    assert by[("Timi", "ml")]["days"] == 2
    assert by[("Timi", "liều")]["total"] == 5.0   # KHÔNG gộp chung với ml
    assert by[("Doxy", "g")]["total"] == 160.0


def test_antibiotic_window():
    rows = [
        _row(TODAY - timedelta(days=1), custom="Doxy", mtype="antibiotic"),
        _row(SINCE, custom="Timi", mtype="antibiotic"),           # cũ, ngoài 3 ngày
    ]
    r = build_med_report(_cycle(), rows, SINCE, TODAY)
    assert r["antibiotic_days"] == 2
    assert r["antibiotic_active"] is True
    assert r["antibiotic_dates"][0] == SINCE.isoformat()


def test_antibiotic_not_active_when_old():
    rows = [_row(SINCE + timedelta(days=1), custom="Doxy", mtype="antibiotic")]
    r = build_med_report(_cycle(), rows, SINCE, TODAY)
    assert r["antibiotic_active"] is False   # ngày 15, cách TODAY 12 ngày


def test_no_rows_empty_report():
    r = build_med_report(_cycle(), [], SINCE, TODAY)
    assert r["entries"] == 0
    assert r["drugs"] == []
    assert r["daily"] == []
    assert r["last_med_date"] is None
    assert r["antibiotic_active"] is False


def test_daily_sorted_desc_and_named():
    rows = [
        _row(SINCE, name="Men", custom="men"),          # canonical = medication_name
        _row(TODAY, product="Phoratic", qty=360, unit="g"),
    ]
    r = build_med_report(_cycle(), rows, SINCE, TODAY)
    assert [d["date"] for d in r["daily"]] == [TODAY.isoformat(), SINCE.isoformat()]
    assert r["daily"][0]["entries"][0]["drug"] == "Phoratic"
    assert r["daily"][1]["entries"][0]["drug"] == "Men"


def test_null_unit_bucket():
    rows = [_row(SINCE, custom="Khong unit", unit=None)]
    r = build_med_report(_cycle(), rows, SINCE, TODAY)
    assert r["drugs"][0]["unit"] == "-"


# ── build_med_price_index (11/12: giá theo LOẠI thuốc) ─────────────

def _med(mid, name, unit="g", price=None, product_id=None, unit_spec=None, packaging=None):
    return {"id": mid, "name": name, "unit": unit, "price_per_unit": price,
            "product_id": product_id, "unit_spec": unit_spec, "packaging": packaging}


def _spec(pid, package_unit="chai", package_size=100, base_unit="ml",
          dose_per_package=10, dose_unit="ml"):
    return {"product_id": pid, "package_unit": package_unit,
            "package_size": package_size, "base_unit": base_unit,
            "dose_per_package": dose_per_package, "dose_unit": dose_unit}


def test_price_direct_is_thuoc_source():
    idx = build_med_price_index([_med(1, "Doxy", price=1500)], {}, {}, None)
    e = idx["med:1"]
    assert e["source"] == "thuoc" and e["per_base"] == 1500
    assert idx["name:doxy"] is e


def test_price_via_product_bridge():
    prices = {7: {"price_per_kg": 100000, "price_source": "txn"}}
    e = build_med_price_index([_med(2, "Men", unit="g", product_id=7)],
                              [], prices, None)["med:2"]
    assert e["per_base"] == 100.0          # 100.000 đ/kg → 100 đ/g
    assert e["source"] == "txn"


def test_med_default_only_for_g_ml_units():
    meds = [_med(3, "Chai thuoc", unit="chai"), _med(4, "Bot g", unit="g")]
    idx = build_med_price_index(meds, [], {}, 120000)
    assert idx["med:3"]["per_base"] is None      # chai không dịch từ kg → không bịa
    assert idx["med:3"]["source"] is None
    assert idx["med:4"]["per_base"] == 120.0     # ÷1000
    assert idx["med:4"]["source"] == "default"


def test_per_package_from_unit_spec_text():
    meds = [_med(5, "Thuoc túi", unit="g", price=200, unit_spec="Túi 100g")]
    e = build_med_price_index(meds, [], {}, None)["med:5"]
    assert e["per_package"] == 20000
    assert e["package_unit"] == "túi"
    # "Hộp 10 chai" — không suy được lượng lẻ → None, không bịa
    meds2 = [_med(6, "Thuoc hop", unit="ml", price=500, unit_spec="Hộp 10 chai")]
    assert build_med_price_index(meds2, [], {}, None)["med:6"]["per_package"] is None


def test_per_dose_requires_dose_unit_match():
    med = _med(7, "Vac-xin", unit="ml", price=50, product_id=9)
    prices = {}
    # dose_unit khớp base_unit → per_dose = per_package ÷ dose_per_package
    specs_ok = [_spec(9, package_size=100, base_unit="ml", dose_per_package=10, dose_unit="ml")]
    e = build_med_price_index([med], specs_ok, prices, None)["med:7"]
    assert e["per_package"] == 5000 and e["per_dose"] == 500
    # lệch (giọt ≠ ml) → None
    specs_bad = [_spec(9, package_size=100, base_unit="ml", dose_per_package=10, dose_unit="giọt")]
    e2 = build_med_price_index([med], specs_bad, prices, None)["med:7"]
    assert e2["per_dose"] is None


def test_garbage_unit_spec_does_not_crash():
    meds = [_med(8, "Lang tung", unit="g", price=100, unit_spec="không ra số @@##")]
    e = build_med_price_index(meds, [], {}, None)["med:8"]
    assert e["per_base"] == 100 and e["per_package"] is None


# ── build_med_report × price_index ─────────────────────────────

def _entry(per_base=None, per_dose=None, base_unit="g", per_package=None,
           package_unit=None, source="thuoc", med_id=1):
    return {"med_id": med_id, "base_unit": base_unit, "per_base": per_base,
            "per_package": per_package, "package_unit": package_unit,
            "per_dose": per_dose, "source": source}


def test_report_costs_g_ml_dose_and_unpriced():
    idx = {
        "med:10": _entry(per_base=200, med_id=10),                      # unit g
        "med:11": _entry(per_base=50, base_unit="ml", per_dose=500, med_id=11),
    }
    rows = [
        {**_row(SINCE, custom="Doxy", qty=100, unit="g"), "medication_id": 10},
        {**_row(SINCE, custom="Men", qty=30, unit="ml"), "medication_id": 11},
        {**_row(SINCE, custom="Men", qty=4, unit="liều"), "medication_id": 11},
        {**_row(SINCE, custom="Lang tung", qty=7, unit="chai"), "medication_id": None},
    ]
    r = build_med_report(_cycle(), rows, SINCE, TODAY, price_index=idx)
    by = {(d["drug"], d["unit"]): d for d in r["drugs"]}
    assert by[("Doxy", "g")]["cost"] == 20000            # 100 × 200
    assert by[("Men", "ml")]["cost"] == 1500             # 30 × 50
    assert by[("Men", "liều")]["cost"] == 2000           # 4 × per_dose 500
    assert by[("Lang tung", "chai")]["cost"] is None     # chai không suy được
    assert r["cost_total"] == 20000 + 1500 + 2000
    assert r["cost_unpriced"] == {"chai": 7.0}


def test_report_price_lookup_by_name_fallback():
    idx = {"name:timi": _entry(per_base=10, base_unit="ml", med_id=99)}
    rows = [_row(SINCE, custom="Timi", qty=200, unit="ml")]   # không medication_id
    r = build_med_report(_cycle(), rows, SINCE, TODAY, price_index=idx)
    assert r["drugs"][0]["cost"] == 2000
    assert r["drugs"][0]["price"]["med_id"] == 99


def test_report_old_call_signature_still_works():
    rows = [_row(SINCE, custom="Doxy", qty=100, unit="g")]
    r = build_med_report(_cycle(), rows, SINCE, TODAY)     # không price_index
    assert r["cost_total"] is None
    assert r["cost_unpriced"] == {}
    assert r["drugs"][0]["cost"] is None


# ── spec gắn THẲNG theo thuốc (139 — thuốc chưa nối kho vẫn có đ/gói · đ/liều) ──

def test_med_linked_spec_without_product_bridge():
    med = _med(20, "Ambro", unit="g", price=200)          # product_id=None — chưa nối
    specs = [{"medication_id": 20, "product_id": None, "package_unit": "gói",
              "package_size": 100, "base_unit": "g",
              "dose_per_package": 10, "dose_unit": "g"}]
    e = build_med_price_index([med], specs, {}, None)["med:20"]
    assert e["per_package"] == 20000                       # 200 đ/g × 100 g
    assert e["per_dose"] == 2000                           # ÷ 10 liều
    assert e["package_unit"] == "gói"


def test_med_linked_spec_beats_product_spec():
    med = _med(21, "Doxy", unit="g", price=100, product_id=5)
    specs = [
        {"medication_id": None, "product_id": 5, "package_unit": "gói",
         "package_size": 500, "base_unit": "g", "dose_per_package": None, "dose_unit": None},
        {"medication_id": 21, "product_id": None, "package_unit": "gói",
         "package_size": 50, "base_unit": "g", "dose_per_package": None, "dose_unit": None},
    ]
    e = build_med_price_index([med], specs, {}, None)["med:21"]
    assert e["per_package"] == 5000                        # thắng: spec gắn thuốc (50g)


# ── merge_med_catalog (11/12: cả danh mục gán được giá, không chỉ thuốc đã dùng) ──

def test_catalog_merge_adds_unused_with_price():
    idx = {"med:3": _entry(per_base=80, med_id=3),
           "med:4": _entry(per_base=None, source=None, med_id=4)}
    used = [{"drug": "Ambro", "unit": "g", "types": ["antibiotic"], "cycles_n": 2,
             "total": 900.0, "cost": 1350000, "price": None, "med_id": 1}]
    meds = [_med(1, "Ambro", price=1500), _med(3, "Men", unit="g", price=80),
            _med(4, "Dat set", unit="kg", price=None)]
    out = merge_med_catalog(used, meds, idx)
    assert [g["drug"] for g in out] == ["Ambro", "Dat set", "Men"]  # cost giảm dần → chưa dùng alpha
    men = next(g for g in out if g["drug"] == "Men")
    assert men["cycles_n"] == 0 and men["total"] == 0.0 and men["cost"] is None
    assert men["med_id"] == 3 and men["price"]["per_base"] == 80
    ds = next(g for g in out if g["drug"] == "Dat set")
    assert ds["unit"] == "kg" and ds["price"]["source"] is None  # entry vẫn có, chưa giá


def test_catalog_merge_backfills_med_id_on_name_match():
    # Sổ ghi custom_name "Nostress" không medication_id — danh mục CÓ thuốc →
    # merge phải điền med_id (FE mới bật được ✏️, không mù modal)
    idx = {"med:30": _entry(per_base=400, med_id=30)}
    used = [{"drug": "Nostress", "unit": "g", "types": [], "cycles_n": 1,
             "total": 100.0, "cost": None, "price": None, "med_id": None}]
    meds = [_med(30, "nostress", unit="g", price=400)]
    out = merge_med_catalog(used, meds, idx)
    assert len(out) == 1                       # không thêm dòng trùng tên
    assert out[0]["med_id"] == 30
    assert out[0]["price"]["per_base"] == 400  # giá suy theo med_id thật


def test_catalog_merge_dedupes_by_id_and_name():
    used = [{"drug": "timi", "unit": "ml", "types": [], "cycles_n": 1,
             "total": 10.0, "cost": None, "price": None, "med_id": 9}]
    meds = [_med(9, "Timi", unit="ml"), _med(10, "TIMI", unit="ml")]  # trùng id + trùng tên
    out = merge_med_catalog(used, meds, {})
    assert len([g for g in out if g["drug"].lower() == "timi"]) == 1


def test_catalog_merge_dup_names_in_catalog_only_once():
    meds = [_med(7, "Nostress", unit="g"), _med(8, "Nostress", unit="g")]  # catalog trùng tên (id 7,8)
    out = merge_med_catalog([], meds, {})
    assert len(out) == 1 and out[0]["med_id"] == 7


# ── Anchors: migration 138 + FE ────────────────────────────────

def test_migration_138_packaging():
    repo = Path(__file__).resolve().parents[1]
    sql = (repo / "scripts" / "138_med_catalog_price.sql").read_text(encoding="utf-8")
    assert "ALTER TABLE medications ADD COLUMN packaging VARCHAR(100)" in sql
    assert "information_schema.columns" in sql        # idempotent
    # cùng kelas lỗi CJK leak của 134/136 — migration không được lọt chữ Hán
    assert not any('一' <= c <= '鿿' for c in sql)
    # DDL gốc cũng phải có packaging (dựng DB mới không tái phát 500)
    ddl = (repo / "scripts" / "005_align_cloud_schema.sql").read_text(encoding="utf-8")
    assert "packaging VARCHAR(100)" in ddl
    # medication_service ghi cột packaging — chống lệch schema/service tái phát
    svc = (repo / "src" / "farm" / "medication_service.py").read_text(encoding="utf-8")
    assert "packaging" in svc


def test_migration_139_spec_medication_link():
    repo = Path(__file__).resolve().parents[1]
    sql = (repo / "scripts" / "139_spec_medication_link.sql").read_text(encoding="utf-8")
    assert "ADD COLUMN medication_id INTEGER REFERENCES medications(id)" in sql
    assert "information_schema.columns" in sql            # idempotent
    assert "WHERE medication_id IS NOT NULL" in sql       # unique partial (med × pkg)
    assert "ILIKE '%test%'" in sql                        # dọn rác Test Thuoc
    assert not any('一' <= c <= '鿿' for c in sql)         # CJK guard
    py = (repo / "src" / "server" / "routes" / "admin.py").read_text(encoding="utf-8")
    assert "medication_id: Optional[int] = Field(None, gt=0)" in py   # UnitSpecIn nới target
    assert "Cần đúng một target" in py


def test_frontend_spec_modal_anchors():
    repo = Path(__file__).resolve().parents[1]
    js = (repo / "static" / "js" / "pages" / "admin-medications.js").read_text(encoding="utf-8")
    assert "Quy cách đóng gói" in js and "saveSpec" in js
    assert "medication_id: priceMed.value.id" in js       # POST spec thẳng theo thuốc
    assert "API.admin.updateSpec(" in js and "API.admin.createSpec(" in js
    # giá 2 chiều: gõ đ/gói ↔ đ/lẻ tự suy qua cỡ gói (đừng bắt người ghi nhẩm ÷1000)
    assert "syncFromPkg" in js and "syncFromBase" in js
    assert "CẢ GÓI" in js and "1 trong 2 ô" in js
    cat = (repo / "static" / "js" / "pages" / "admin-catalog.js").read_text(encoding="utf-8")
    assert "s.medication_name || s.product_name" in cat   # khối 3 hiển thị thuốc
    assert "specForm.medication_id" in cat


def test_frontend_price_view_anchors():
    repo = Path(__file__).resolve().parents[1]
    js = (repo / "static" / "js" / "pages" / "admin-medications.js").read_text(encoding="utf-8")
    assert "Theo loại thuốc" in js and "Theo đàn" in js
    assert "cfarm_admin_med_view" in js               # persist chế độ xem
    assert "cf-modal-overlay" in js                   # modal giá đúng style guide
    assert "confirm(" not in js and "alert(" not in js
    assert "API.medications.update(" in js            # lưu giá qua catalog PUT
    assert js.count("`") % 2 == 0                     # không lồng backtick bừa
