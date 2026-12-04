# -*- coding: utf-8 -*-
"""Tests thuần cho kiểm kê cuối đàn — build_stocktake_rows.
Không chạm DB: helper nhận book_map + items dựng sẵn."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.farm.inventory_service import build_stocktake_rows  # noqa: E402


def _by_pid(rows, pid):
    return next(r for r in rows if r["product_id"] == pid)


# ── diff dương → import, diff âm → export ──────────────────────────

def test_positive_diff_is_import():
    book = {1: 10.0}
    rows = build_stocktake_rows(book, [{"product_id": 1, "physical_kg": 14.0}])
    assert len(rows) == 1
    r = _by_pid(rows, 1)
    assert r["transaction_type"] == "import"
    assert r["quantity"] == 4.0  # signed positive


def test_negative_diff_is_export():
    book = {2: 20.0}
    rows = build_stocktake_rows(book, [{"product_id": 2, "physical_kg": 8.0}])
    r = _by_pid(rows, 2)
    assert r["transaction_type"] == "export"
    assert r["quantity"] == -12.0


def test_zero_diff_is_skipped():
    book = {3: 15.0}
    rows = build_stocktake_rows(book, [{"product_id": 3, "physical_kg": 15.0}])
    assert rows == []


# ── validation ─────────────────────────────────────────────────────

def test_missing_product_in_book_raises():
    book = {1: 10.0}
    try:
        build_stocktake_rows(book, [{"product_id": 99, "physical_kg": 5.0}])
        assert False, "phải raise"
    except ValueError as exc:
        assert "99" in str(exc)


def test_negative_physical_raises():
    book = {1: 10.0}
    try:
        build_stocktake_rows(book, [{"product_id": 1, "physical_kg": -3.0}])
        assert False, "phải raise"
    except ValueError as exc:
        assert "âm" in str(exc).lower() or "-3" in str(exc)


# ── notes formatting + reason ──────────────────────────────────────

def test_notes_without_reason():
    book = {4: 10.0}
    rows = build_stocktake_rows(book, [{"product_id": 4, "physical_kg": 7.5}])
    assert rows[0]["notes"] == "Kiểm kê: sổ 10 → thực 7.5"


def test_notes_with_reason():
    book = {4: 10.0}
    rows = build_stocktake_rows(
        book, [{"product_id": 4, "physical_kg": 12.0}], reason="cuối đàn C14")
    assert rows[0]["notes"] == "Kiểm kê: sổ 10 → thực 12 — cuối đàn C14"


# ── sổ âm, thực 0 → diff dương (import bù) ────────────────────────

def test_negative_book_zero_physical_is_import():
    book = {5: -4.0}
    rows = build_stocktake_rows(book, [{"product_id": 5, "physical_kg": 0.0}])
    r = _by_pid(rows, 5)
    assert r["transaction_type"] == "import"
    assert r["quantity"] == 4.0


# ── nhiều dòng, mix import/export/skip ─────────────────────────────

def test_mixed_items():
    book = {1: 10.0, 2: 20.0, 3: 5.0}
    items = [
        {"product_id": 1, "physical_kg": 13.0},   # +3 import
        {"product_id": 2, "physical_kg": 18.0},   # -2 export
        {"product_id": 3, "physical_kg": 5.0},    # 0 skip
    ]
    rows = build_stocktake_rows(book, items)
    assert len(rows) == 2
    assert _by_pid(rows, 1)["transaction_type"] == "import"
    assert _by_pid(rows, 2)["transaction_type"] == "export"
    assert 3 not in [r["product_id"] for r in rows]
