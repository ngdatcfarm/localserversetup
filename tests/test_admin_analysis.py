# -*- coding: utf-8 -*-
"""Tests thuần cho tab Phân tích đàn — compute_fcr / build_cycle_analysis /
build_ledger_cycle_costs. Không chạm DB."""
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.server.routes.admin import (  # noqa: E402
    build_cycle_analysis,
    build_ledger_cycle_costs,
    compute_fcr,
)

TODAY = date(2026, 11, 27)
SINCE = TODAY - timedelta(days=59)  # cửa sổ 60 ngày


def _cycle(**kw):
    c = {"id": 20, "name": "C20", "code": None, "barn_id": "barn-05",
         "start_date": date(2026, 9, 28), "actual_end_date": None,
         "status": "active", "initial_count": 2550}
    c.update(kw)
    return c


def _snap(d, feed=100.0, water=150.0, deaths=0, count=2500, temp=None, day_age=None):
    return {"snapshot_date": d,
            "day_age": day_age if day_age is not None else (d - date(2026, 9, 28)).days + 1,
            "current_count": count, "deaths_today": deaths,
            "care_data": {"feed_kg": feed, "water_liters": water},
            "sensor_data": {"temperature": {"avg": temp}} if temp is not None else {}}


# ── compute_fcr: gate WEIGHT_FRESH_DAYS chuẩn cycle_service ──────

def test_fcr_normal():
    # 100 kg cám / (1000 con × 2 kg) = 0.5... thịt = 1000×2000g/1000 = 2000 kg → FCR...
    assert compute_fcr(1000.0, 1000, 2000, 3) == 0.5


def test_fcr_stale_weight_is_none():
    assert compute_fcr(1000.0, 1000, 2000, 8) is None       # > 7 ngày


def test_fcr_no_weight_or_no_alive():
    assert compute_fcr(1000.0, 1000, None, 2) is None
    assert compute_fcr(1000.0, 0, 2000, 2) is None
    assert compute_fcr(0.0, 1000, 2000, 2) is None


# ── build_cycle_analysis ─────────────────────────────────────────

def test_avg_g_divides_full_window_not_recorded_days():
    """Bẫy flock-comparison: ngày không ghi ≠ đàn không ăn → chia CẢ cửa sổ."""
    snaps = [_snap(TODAY - timedelta(days=i)) for i in range(10)]  # chỉ 10/60 ngày có ghi
    a = build_cycle_analysis(_cycle(), snaps, [], {"feed_kg": 1000}, {}, TODAY, SINCE)
    # 10 ngày × 100 kg = 1000 kg cửa sổ, 2500 con, 60 ngày
    assert a["feed_kg"] == 1000.0
    assert a["window_days"] == 60
    assert a["avg_g_per_bird_day"] == round(1000 * 1000 / 60 / 2500, 1)
    assert a["gap_days"] == 50
    assert "feed_gaps" in a["flags"]


def test_zero_feed_day_counts_as_gap_not_breaks():
    # snapshot feed_kg = 0.0: không rõ "không ăn" hay "quên ghi" — tính là gap (cờ riêng)
    snaps = [_snap(TODAY - timedelta(days=i), feed=(0 if i % 2 else 100)) for i in range(30)]
    a = build_cycle_analysis(_cycle(), snaps, [], {"feed_kg": 1500}, {}, TODAY, SINCE)
    assert a["feed_days"] == 15 and a["gap_days"] == 45  # 60 - 15


def test_weights_windowed_for_chart_full_history_for_fcr():
    """Đàn đóng từ 9/9, cân ngày 5/9 — ngoài cửa sổ 60 ngày nhưng FCR vẫn phải tính."""
    end = date(2026, 9, 9)
    c = _cycle(status="closed", actual_end_date=end)
    wrows = [{"weigh_date": date(2026, 8, 20), "avg_weight": 900},
             {"weigh_date": date(2026, 9, 5), "avg_weight": 1800}]  # endpoint sort sẵn
    snaps = [_snap(TODAY - timedelta(days=i)) for i in range(5)]  # đàn đóng: không có snapshot mới
    a = build_cycle_analysis(c, snaps, wrows, {"feed_kg": 9000}, {}, TODAY, SINCE)
    assert a["weight_points"] == []                       # chart cửa sổ: trắng
    assert a["latest_weight_g"] == 1800                   # FCR dùng toàn kỳ
    assert a["fcr"] is not None                           # cân 4 ngày trước NGÀY ĐÓNG
    # age thật (đóng đàn 79 ngày trước) hiển thị cho nhãn, không phải gate
    assert a["weight_age_days"] == (TODAY - date(2026, 9, 5)).days
    assert "stale_flock" not in a["flags"]  # đàn đóng: cân cũ là bình thường


def test_stale_flock_flag_only_for_active():
    snaps = [_snap(TODAY - timedelta(days=i)) for i in range(5)]
    wrows = [{"weigh_date": TODAY - timedelta(days=30), "avg_weight": 1200}]
    a = build_cycle_analysis(_cycle(), snaps, wrows, {"feed_kg": 100}, {}, TODAY, SINCE)
    assert "stale_flock" in a["flags"]
    assert a["fcr"] is None  # cân 30 ngày tuổi > 7


def test_mortality_and_birds_now():
    snaps = [_snap(TODAY - timedelta(days=1), count=2400), _snap(TODAY, count=2395)]
    a = build_cycle_analysis(_cycle(), snaps, [],
                             {"feed_kg": 0, "deaths": 155}, {}, TODAY, SINCE)
    assert a["birds_now"] == 2395
    assert a["mortality_pct"] == round(155 / 2550 * 100, 2)
    assert a["alive"] == 2550 - 155


def test_closed_flock_birds_fallback_to_alive():
    end = date(2026, 9, 9)
    c = _cycle(status="closed", actual_end_date=end, start_date=date(2026, 6, 1))
    a = build_cycle_analysis(c, [], [], {"feed_kg": 500, "deaths": 40}, {}, TODAY, SINCE)
    assert a["birds_now"] == 2550 - 40   # không snapshot → alive
    assert "before_window" in a["flags"]  # đóng trước cửa sổ → chuỗi trống, cờ riêng


def test_no_revenue_flag_and_series_shape():
    snaps = [_snap(TODAY - timedelta(days=1), temp=24.5), _snap(TODAY, temp=None)]
    a = build_cycle_analysis(_cycle(), snaps, [], {"feed_kg": 0}, {}, TODAY, SINCE)
    assert "no_revenue" in a["flags"]
    s = a["series"][0]
    assert s["feed_kg"] == 100.0 and s["water_l"] == 150.0 and s["temp"] == 24.5
    assert a["temp_avg"] == 24.5


# ── build_cycle_analysis: feed_day override (care_feeds = nguồn sự thật) ──

def test_feed_day_overrides_stale_snapshots():
    """C20 bug 2026-12-08: snapshot chụp 1 lần luc 0h30 → cám ghi bù sau
    vĩnh viễn thiếu (7.525 vs 12.025). feed_day phải thắng toàn bộ."""
    snaps = [_snap(TODAY - timedelta(days=i), feed=0) for i in range(10)]
    feed_day = {TODAY - timedelta(days=i): 250.0 for i in range(10)}
    a = build_cycle_analysis(_cycle(), snaps, [], {"feed_kg": 2500}, {},
                             TODAY, SINCE, feed_day=feed_day)
    assert a["feed_kg"] == 2500.0            # 10 × 250, không phải 0
    assert a["feed_days"] == 10
    assert all(r["feed_kg"] == 250.0 for r in a["series"])
    assert a["avg_g_per_bird_day"] == round(2500 * 1000 / 60 / 2500, 1)


def test_feed_day_includes_days_without_snapshot_row():
    """Ngày có cám nhưng job chưa kịp chụp snapshot → vẫn vào tổng + series,
    birds_now KHÔNG lấy từ row bổ sung (count=None)."""
    snaps = [_snap(TODAY - timedelta(days=i), feed=0) for i in (0, 1)]
    feed_day = {TODAY: 100.0, TODAY - timedelta(days=1): 100.0,
                TODAY - timedelta(days=2): 100.0}
    a = build_cycle_analysis(_cycle(), snaps, [], {"feed_kg": 300}, {},
                             TODAY, SINCE, feed_day=feed_day)
    assert a["feed_kg"] == 300.0
    assert a["birds_now"] == 2500                     # từ snapshot cuối, không phải None
    extra = [r for r in a["series"] if r["date"] == (TODAY - timedelta(days=2)).isoformat()]
    assert extra and extra[0]["count"] is None and extra[0]["feed_kg"] == 100.0


def test_feed_day_window_and_empty_dict_semantics():
    """Ngoài cửa sổ → loại; feed_day={} (đàn chưa ghi cám) → 0 kể cả khi
    snapshot còn giá trị cũ từ đàn trước."""
    snaps = [_snap(TODAY - timedelta(days=2)), _snap(TODAY - timedelta(days=1))]
    feed_day = {TODAY - timedelta(days=90): 5000.0}   # xa hơn SINCE
    a = build_cycle_analysis(_cycle(), snaps, [], {"feed_kg": 5000}, {},
                             TODAY, SINCE, feed_day=feed_day)
    assert a["feed_kg"] == 0.0
    assert a["series"][0]["feed_kg"] == 0.0           # snapshot 100 cũ bị override


# ── build_ledger_cycle_costs ─────────────────────────────────────

def test_unmapped_feed_uses_default_price():
    prices = {}
    costs = build_ledger_cycle_costs(
        {20: [(None, 3600.0)]}, {}, prices, 12200)
    assert costs[20]["feed_cost"] == round(3600 * 12200)
    assert costs[20]["feed_priced"] is True  # default vẫn tính được — có nhãn 'mixed'


def test_mapped_product_price_beats_default():
    prices = {5: {"price_per_unit": 12600, "price_unit": "kg",
                  "price_per_kg": 12600, "price_source": "catalog"}}
    costs = build_ledger_cycle_costs({20: [(5, 100.0), (None, 50.0)]}, {}, prices, 12200)
    assert costs[20]["feed_cost"] == round(100 * 12600 + 50 * 12200)


def test_no_default_and_no_price_marks_unpriced():
    costs = build_ledger_cycle_costs({20: [(None, 100.0)]}, {}, {}, None)
    assert costs[20]["feed_cost"] is None
    assert costs[20]["feed_priced"] is False


def test_med_partial_when_unit_mismatch():
    prices = {9: {"price_per_unit": 310000, "price_unit": "goi",
                  "price_per_kg": 3100000, "price_source": "txn"}}
    costs = build_ledger_cycle_costs(
        {}, {20: [(9, 2.0, "goi"), (None, 500.0, "ml")]}, prices, 12200)
    assert costs[20]["med_cost"] == 620000  # chỉ dòng khớp 'goi'
    assert costs[20]["med_partial"] is True
