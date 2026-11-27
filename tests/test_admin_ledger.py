# -*- coding: utf-8 -*-
"""Tests thuần cho sổ cái admin — resolve_prices / build_ledger_rows / build_data_gaps.
Không chạm DB: mọi hàm nhận dict/list dựng sẵn."""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.server.routes.admin import (  # noqa: E402
    build_data_gaps,
    build_ledger_rows,
    resolve_prices,
)


def _pid(prices, pid):
    return prices[pid]


# ── resolve_prices: thứ tự manual → txn → catalog → default ──────

def test_manual_beats_txn_and_catalog():
    products = [{"id": 1, "product_type": "feed", "unit": "kg", "price_per_unit": 12500}]
    txn = {1: {"unit_price": 310000, "unit": "goi", "unit_size": 100}}
    catalog = {1: {"price_per_kg": 12600, "bag_kg": 25}}
    prices = resolve_prices(products, txn, catalog, 12200, None)
    assert _pid(prices, 1)["price_source"] == "manual"
    assert _pid(prices, 1)["price_per_kg"] == 12500


def test_txn_price_with_unit_size_grams():
    # BMD: 310.000đ/gói 100 g → 3.100.000đ/kg (unit sp None → coi như kg)
    products = [{"id": 9, "product_type": "medicine", "unit": None, "price_per_unit": 0}]
    txn = {9: {"unit_price": 310000, "unit": "goi", "unit_size": 100}}
    prices = resolve_prices(products, txn, {}, None, None)
    e = _pid(prices, 9)
    assert e["price_source"] == "txn"
    assert e["price_per_unit"] == 310000 and e["price_unit"] == "goi"
    assert e["price_per_kg"] == 3100000


def test_txn_bag_row_legacy_divides_by_kg_per_bag():
    # Dòng cũ: 310.000đ/bao (unit 'bao', unit_size_type 'bag') + brand 25 kg/bao
    # → 12.400đ/kg
    products = [{"id": 6, "product_type": "feed", "unit": "kg", "price_per_unit": 0}]
    txn = {6: {"unit_price": 310000, "unit": "bao", "unit_size": "20",
               "unit_size_type": "bag"}}
    catalog = {6: {"price_per_kg": 12400, "bag_kg": 25}}
    prices = resolve_prices(products, txn, catalog, 12200, None)
    e = _pid(prices, 6)
    assert e["price_source"] == "txn"
    assert e["price_per_kg"] == 12400


def test_txn_bag_row_new_unit_kg_taken_directly():
    # Dòng mới chuẩn hóa: unit 'kg' dù unit_size_type 'bag' — unit_price đã đ/kg
    products = [{"id": 6, "product_type": "feed", "unit": "kg", "price_per_unit": 0}]
    txn = {6: {"unit_price": 12400, "unit": "kg", "unit_size": "20",
               "unit_size_type": "bag"}}
    prices = resolve_prices(products, txn, {}, None, None)
    e = _pid(prices, 6)
    assert e["price_source"] == "txn" and e["price_per_kg"] == 12400


def test_txn_bag_row_without_kg_per_bag_falls_to_default():
    # Không suy được kg/bao → BỎ nguồn txn, rơi default (đừng chia bừa)
    products = [{"id": 6, "product_type": "feed", "unit": "kg", "price_per_unit": 0}]
    txn = {6: {"unit_price": 310000, "unit": "bao", "unit_size": "20",
               "unit_size_type": "bag"}}
    prices = resolve_prices(products, txn, {}, 12200, None)
    e = _pid(prices, 6)
    assert e["price_source"] == "default" and e["price_per_kg"] == 12200


def test_catalog_feed_kg_per_bag():
    # 315.000/bag 25 kg = 12.600/kg; sản phẩm unit 'bao' → 315.000/bao
    products = [{"id": 5, "product_type": "feed", "unit": "bao", "price_per_unit": 0}]
    catalog = {5: {"price_per_kg": 12600, "bag_kg": 25}}
    prices = resolve_prices(products, {}, catalog, 12200, None)
    e = _pid(prices, 5)
    assert e["price_source"] == "catalog"
    assert e["price_per_kg"] == 12600 and e["price_per_unit"] == 315000


def test_default_only_feed_or_medicine():
    products = [
        {"id": 1, "product_type": "feed", "unit": "kg", "price_per_unit": 0},
        {"id": 2, "product_type": "medicine", "unit": "g", "price_per_unit": 0},
        {"id": 3, "product_type": "equipment", "unit": "cái", "price_per_unit": 0},
    ]
    prices = resolve_prices(products, {}, {}, 12200, 5000)
    assert prices[1]["price_source"] == "default" and prices[1]["price_per_kg"] == 12200
    # med default là đ/kg → unit 'g' dịch được: 5000đ/kg = 5đ/g
    assert prices[2]["price_per_unit"] == 5 and prices[2]["price_source"] == "default"
    assert 3 not in prices  # thiết bị: không có nguồn giá nào áp được


def test_no_price_at_all_absent():
    products = [{"id": 9, "product_type": "medicine", "unit": "chai", "price_per_unit": 0}]
    prices = resolve_prices(products, {}, {}, None, None)
    assert prices == {}


def test_gram_unit_manual_keeps_per_kg_derivable():
    # Vitamin C unit 'g', manual 20đ/g → 20.000đ/kg
    products = [{"id": 2, "product_type": "medicine", "unit": "g", "price_per_unit": 20}]
    prices = resolve_prices(products, {}, {}, None, None)
    assert prices[2]["price_per_kg"] == 20000 and prices[2]["price_per_unit"] == 20


def test_unit_untranslatable_gives_no_per_kg():
    # manual giá/chai — không dịch ra kg được, chỉ có per_unit
    products = [{"id": 3, "product_type": "medicine", "unit": "chai", "price_per_unit": 50000}]
    prices = resolve_prices(products, {}, {}, None, None)
    assert prices[3]["price_per_unit"] == 50000 and prices[3]["price_per_kg"] is None


# ── build_ledger_rows ────────────────────────────────────────────

def _stock(pid=1, qty=100.0, wh=10):
    return [{"warehouse_id": wh, "warehouse_name": "Kho A", "product_id": pid,
             "product_name": "Tongwei 311", "unit": "kg", "quantity": qty}]


def _txn(wh, pid, typ, qty, frm=None, to=None):
    return {"warehouse_id": wh, "product_id": pid, "transaction_type": typ,
            "quantity": qty, "from_warehouse_id": frm, "to_warehouse_id": to}


def test_opening_is_closing_minus_net():
    # closing 100; nhập 60, xuất -25 (đã âm ở DB) → net 35 → đầu kỳ 65
    rows = build_ledger_rows(
        _stock(qty=100.0),
        [_txn(10, 1, "import", 60), _txn(10, 1, "export", -25)],
        {1: 40.0}, {}, {})
    r = rows[0]
    assert r["import_qty"] == 60 and r["export_qty"] == 25
    assert r["opening"] == 65 and r["closing"] == 100


def test_transfer_in_out_per_warehouse():
    # chuyển 30 từ kho 10 → kho 20; kho 20 closing 80 không có giao dịch khác
    stock = [{"warehouse_id": 20, "warehouse_name": "Kho B", "product_id": 1,
              "product_name": "P", "unit": "kg", "quantity": 80.0}]
    rows = build_ledger_rows(stock, [_txn(10, 1, "transfer", 30, frm=10, to=20)], {}, {}, {})
    r = rows[0]
    assert r["transfer_in"] == 30 and r["transfer_out"] == 0
    assert r["opening"] == 50  # 80 - 30


def test_idle_ledger_hides_opening():
    # Sổ nghỉ trước cửa sổ + dòng không nhúc nhích → đầu kỳ "không rõ", không phải closing
    rows = build_ledger_rows(_stock(qty=100.0), [], {}, {}, {}, idle=True)
    assert rows[0]["opening"] is None
    # nhưng dòng CÓ giao dịch trong cửa sổ vẫn suy được đầu kỳ
    rows2 = build_ledger_rows(_stock(qty=100.0), [_txn(10, 1, "import", 20)], {}, {}, {}, idle=True)
    assert rows2[0]["opening"] == 80
    # sổ không nghỉ → đầu kỳ luôn tính
    rows3 = build_ledger_rows(_stock(qty=100.0), [], {}, {}, {}, idle=False)
    assert rows3[0]["opening"] == 100


def test_est_cost_feed_and_med_units():
    prices = {1: {"price_per_unit": 12600, "price_unit": "kg",
                  "price_per_kg": 12600, "price_source": "catalog"},
              2: {"price_per_unit": 5, "price_unit": "g",
                  "price_per_kg": 5000, "price_source": "default"}}
    stock = _stock(1, 50.0) + [{"warehouse_id": 10, "warehouse_name": "Kho A",
                                "product_id": 2, "product_name": "VitC", "unit": "g",
                                "quantity": 1000.0}]
    rows = build_ledger_rows(stock, [], {1: 40.0},
                             {2: {"qty": 300.0, "unit": "g"}}, prices)
    feed_row, med_row = rows
    assert feed_row["est_cost_feed"] == round(40 * 12600)
    assert feed_row["est_cost_med"] is None
    assert med_row["est_cost_feed"] == 0  # có giá nhưng không ăn cám
    assert med_row["est_cost_med"] == 1500  # 300 g × 5đ/g khớp đơn vị


def test_med_cost_blocked_when_unit_mismatch():
    prices = {2: {"price_per_unit": 50000, "price_unit": "chai",
                  "price_per_kg": None, "price_source": "txn"}}
    stock = [{"warehouse_id": 10, "warehouse_name": "K", "product_id": 2,
              "product_name": "BVD", "unit": "chai", "quantity": 5.0}]
    rows = build_ledger_rows(stock, {}, {}, {2: {"qty": 12.0, "unit": "ml"}}, prices)
    assert rows[0]["est_cost_med"] is None  # ghi ml, giá theo chai → không nhân


def test_no_price_leaves_cost_none():
    rows = build_ledger_rows(_stock(qty=10.0), [], {1: 8.0}, {}, {})
    assert rows[0]["est_cost_feed"] is None
    assert rows[0]["price_source"] is None


# ── build_data_gaps ──────────────────────────────────────────────

def test_data_gaps_reports_honesty_items():
    today = date(2026, 11, 27)
    rows = [{"price_source": None}, {"price_source": "catalog"}]
    gaps = build_data_gaps(rows, unmapped_kg=3600.0, unmapped_n=31,
                           last_txn=date(2026, 5, 31), total_revenue=0, today=today)
    keys = {g["key"] for g in gaps}
    assert keys == {"missing_price", "unmapped_feed", "ledger_stale", "no_revenue"}


def test_data_gaps_silent_when_fresh():
    today = date(2026, 11, 27)
    gaps = build_data_gaps([{"price_source": "manual"}], 0, 0,
                           date(2026, 11, 25), 500000, today)
    assert gaps == []
