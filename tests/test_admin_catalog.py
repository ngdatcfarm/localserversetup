# -*- coding: utf-8 -*-
"""Tests thuần cho tab Danh mục admin — build_catalog_health / _validate_spec_fields.
Không chạm DB: mọi hàm nhận dict/list dựng sẵn (pattern test_admin_ledger.py)."""
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.server.routes.admin import (  # noqa: E402
    _validate_spec_fields,
    build_catalog_health,
)


def _health(feed_types=None, meds=None, specs=None, barns=None, with_wh=None,
            kg=0, n=0):
    return build_catalog_health(
        feed_types or [], meds or [], specs or [], barns or [],
        with_wh or set(), kg, n)


# ── build_catalog_health ──────────────────────────────────────────

def test_feed_types_all_mapped_pct_100():
    h = _health(feed_types=[{"product_id": 5}, {"product_id": 6}])
    assert h["feed_types"] == {"total": 2, "mapped": 2, "pct": 100}


def test_feed_types_partial_maps_round_pct():
    h = _health(feed_types=[{"product_id": 5}, {"product_id": None}, {"product_id": 0}])
    # product_id = 0 (feed_brands seed cũ) cũng tính là CHƯA map
    assert h["feed_types"]["mapped"] == 1 and h["feed_types"]["pct"] == 33


def test_feed_types_empty_pct_none():
    h = _health(feed_types=[])
    assert h["feed_types"] == {"total": 0, "mapped": 0, "pct": None}


def test_medications_bridged_pct():
    meds = [{"product_id": 9}] + [{"product_id": None}] * 23
    h = _health(meds=meds)
    assert h["medications"] == {"total": 24, "bridged": 1, "pct": 4}


def test_specs_count():
    h = _health(specs=[{"id": 1}, {"id": 2}, {"id": 3}])
    assert h["specs"] == 3


def test_orphan_barns_excludes_wh_and_defaults():
    barns = [{"id": "barn-01", "name": "B1", "has_active_cycle": False},
             {"id": "barn-05", "name": "B5", "has_active_cycle": True},
             {"id": "barn-09", "name": "B9", "has_active_cycle": False}]
    h = _health(barns=barns, with_wh={"barn-01", "barn-09"})
    assert [b["id"] for b in h["orphan_barns"]] == ["barn-05"]
    assert h["orphan_barns"][0]["has_active_cycle"] is True


def test_unmapped_feed_rounds_and_handles_none():
    h = _health(kg=123.456, n=7)
    assert h["unmapped_feed"] == {"kg": 123.5, "records": 7, "days": 30}
    h2 = _health(kg=None, n=None)
    assert h2["unmapped_feed"]["kg"] == 0 and h2["unmapped_feed"]["records"] == 0


def test_unmapped_feed_window_override():
    h = build_catalog_health([], [], [], [], set(), 0, 0, window_days=60)
    assert h["unmapped_feed"]["days"] == 60


# ── _validate_spec_fields: allowlist + chuẩn hóa dấu ──────────────

def test_package_units_accent_free_normalized():
    for raw, want in [("lo", "lọ"), ("tui", "túi"), ("vien", "viên"),
                      ("ong", "ống"), ("goi", "gói"), ("chai", "chai"),
                      ("bao", "bao")]:
        assert _validate_spec_fields(raw, "ml")[0] == want


def test_package_unit_case_and_space_insensitive():
    assert _validate_spec_fields("  CHAI ", "ml")[0] == "chai"


def test_package_unit_outside_allowlist_400():
    with pytest.raises(HTTPException) as e:
        _validate_spec_fields("hộp", "ml")
    assert e.value.status_code == 400


def test_base_units_normalized():
    for raw, want in [("gr", "g"), ("gram", "g"), ("lit", "lít"),
                      ("lieu", "liều"), ("kg", "kg"), ("ml", "ml")]:
        assert _validate_spec_fields("chai", raw)[1] == want


def test_base_unit_outside_allowlist_400():
    with pytest.raises(HTTPException) as e:
        _validate_spec_fields("chai", "bao")
    assert e.value.status_code == 400


def test_missing_fields_400():
    with pytest.raises(HTTPException):
        _validate_spec_fields(None, "ml")
    with pytest.raises(HTTPException):
        _validate_spec_fields("chai", "")
