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

from src.server.routes.admin import build_med_report, canonical_drug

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
