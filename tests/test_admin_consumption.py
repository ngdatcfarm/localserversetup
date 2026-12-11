"""build_cycle_report — tests thuần (không cần DB).

Bất biến quan trọng nhất (operator chốt 26/11): ngày KHÔNG ghi ≠ ngày
không ăn ⇒ missing-day là cờ kỷ lục ghi, KHÔNG được tính thành 0 g/con
trong trung bình, và not-yet-recorded hôm nay không phải gap.
"""
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.server.routes.admin import build_cycle_report, DROP_RATIO, SPIKE_RATIO, feed_cost_est

START = date(2026, 10, 1)
TODAY = START + timedelta(days=13)  # cửa sổ 14 ngày


def _cycle(**kw):
    c = {"id": 1, "name": "C-TEST", "code": "T1", "barn_id": "barn-05",
         "start_date": START, "initial_count": 1000}
    c.update(kw)
    return c


def _daily_feed(total_kg, d0, n):
    per = round(total_kg / n, 3)
    return {d0 + timedelta(days=i): per for i in range(n)}


def test_steady_flock_no_flags():
    feeds = _daily_feed(20.0, START, 14)  # ~2 g/con/ngày đều
    r = build_cycle_report(_cycle(), feeds, {}, {}, {}, START, TODAY)
    assert r["flags"] == [] or r["flags"] == ["no_water_data"]
    assert r["recorded_days"] == 14
    assert r["missing_days"] == 0
    assert r["avg_g_per_bird"] is not None


def test_drop_detected_vs_baseline():
    feeds = _daily_feed(20.0, START, 10)
    feeds[START + timedelta(days=10)] = 0.5  # thụt mạnh (< 0.7× nền)
    feeds[START + timedelta(days=11)] = 2.0
    feeds[START + timedelta(days=12)] = 2.0
    feeds[START + timedelta(days=13)] = 2.0
    r = build_cycle_report(_cycle(), feeds, {}, {}, {}, START, TODAY)
    assert "feed_drop_days" in r["flags"]
    assert r["drop_days"] == 1
    drop_pt = next(s for s in r["series"] if s["flag"] == "drop")
    assert drop_pt["date"] == (START + timedelta(days=10)).isoformat()
    # ngày thụt vẫn PHẢI có g_per_bird (là ngày có ghi, khác missing)
    assert drop_pt["g_per_bird"] is not None


def test_spike_detected():
    feeds = _daily_feed(20.0, START, 13)
    feeds[START + timedelta(days=13)] = 60.0  # > 1.6× nền
    r = build_cycle_report(_cycle(), feeds, {}, {}, {}, START, TODAY)
    spikes = [s for s in r["series"] if s["flag"] == "spike"]
    assert len(spikes) == 1


def test_missing_days_are_gap_not_zero():
    feeds = _daily_feed(20.0, START, 14)
    gap_day = START + timedelta(days=5)
    del feeds[gap_day]
    r = build_cycle_report(_cycle(), feeds, {}, {}, {}, START, TODAY)
    assert "feed_gaps" in r["flags"]
    assert r["missing_days"] == 1
    assert gap_day.isoformat() in r["missing_dates"]
    s = next(x for x in r["series"] if x["date"] == gap_day.isoformat())
    assert s["g_per_bird"] is None and s["feed_kg"] is None  # không thành 0
    assert r["recorded_days"] == 13
    # trung bình chỉ tính ngày có ghi → không bị gap kéo xuống
    steady = build_cycle_report(_cycle(), _daily_feed(20.0 / 13 * 13, START, 13),
                                {}, {}, {}, START, TODAY)
    assert abs(r["avg_g_per_bird"] - steady["avg_g_per_bird"]) < 0.3


def test_today_blank_is_not_a_gap():
    feeds = _daily_feed(20.0, START, 13)  # thiếu riêng hôm nay
    r = build_cycle_report(_cycle(), feeds, {}, {}, {}, START, TODAY)
    assert r["missing_days"] == 0  # chưa tới ca chiều → chưa kết luận
    assert "feed_gaps" not in r["flags"]


def test_no_feed_records_flag():
    r = build_cycle_report(_cycle(), {}, {}, {}, {}, START, TODAY)
    assert "no_feed_records" in r["flags"]
    assert r["avg_g_per_bird"] is None
    assert r["missing_days"] == 0  # chưa từng ghi → không có "gap"


def test_bird_count_reconstructed_from_deaths_and_sales():
    deaths = {START + timedelta(days=2): 40, START + timedelta(days=6): 60}
    sales = {START + timedelta(days=8): 100}
    feeds = _daily_feed(20.0, START, 14)
    r = build_cycle_report(_cycle(), feeds, {}, deaths, sales, START, TODAY)
    by_date = {s["date"]: s for s in r["series"]}
    assert by_date[START.isoformat()]["birds"] == 1000
    d3 = by_date[(START + timedelta(days=3)).isoformat()]["birds"]
    assert d3 == 960          # trừ 40 chết (cái chết NGÀY 2 trừ từ NGÀY 3)
    assert by_date[(START + timedelta(days=9)).isoformat()]["birds"] == 800


def test_window_starts_after_cycle_start():
    # đàn nuôi 60 ngày, cửa sổ 14 → series bắt đầu từ `since`, day_age tiếp tục đếm
    since = TODAY - timedelta(days=6)
    feeds = _daily_feed(20.0, since, 7)
    r = build_cycle_report(_cycle(), feeds, {}, {}, {}, since, TODAY)
    assert len(r["series"]) == 7
    assert r["series"][0]["day_age"] == (since - START).days + 1
    assert r["day_age"] == (TODAY - START).days + 1


def test_water_days_counted():
    waters = {START: 50.0, START + timedelta(days=1): 55.0}
    feeds = _daily_feed(20.0, START, 14)
    r = build_cycle_report(_cycle(), feeds, waters, {}, {}, START, TODAY)
    assert r["water_days"] == 2
    assert "no_water_data" not in r["flags"]


def test_day_window_cap_120():
    """11/12: đàn nuôi quá 90 ngày → trần cửa sổ /consumption (60),
    /warehouse-overview (90), /medications (90) nâng lên 120, nút FE tương ứng."""
    repo = Path(__file__).resolve().parents[1]
    src = (repo / "src" / "server" / "routes" / "admin.py").read_text(encoding="utf-8")
    assert src.count("days = max(3, min(days, 120))") == 2  # consumption + medications
    assert "days = max(1, min(days, 120))" in src           # warehouse-overview
    assert "days = max(3, min(days, 60))" not in src        # hết trần cũ 60
    assert "days = max(3, min(days, 90))" not in src        # hết trần cũ 90
    fe = (repo / "static" / "js" / "pages" / "admin-consumption.js").read_text(encoding="utf-8")
    assert "[7, 14, 30, 60, 120]" in fe
    led = (repo / "static" / "js" / "pages" / "admin-ledger.js").read_text(encoding="utf-8")
    assert "[14, 30, 60, 90, 120]" in led
    med = (repo / "static" / "js" / "pages" / "admin-medications.js").read_text(encoding="utf-8")
    assert "[7, 14, 30, 60, 120]" in med


# ── feed_cost_est (11/12: tiền cám ước tính theo đàn) ──────────────

def _frow(cid, pid=None, ftid=None, kg=10.0):
    return {"cycle_id": cid, "product_id": pid, "feed_type_id": ftid, "kg": kg}


def test_feed_cost_product_priority():
    rows = [_frow(1, pid=5, ftid=2, kg=10)]
    prices = {5: {"price_per_kg": 12000, "price_source": "manual"}}
    ft = {2: 15000.0}   # giá catalog PHẢI thua manual
    out = feed_cost_est(rows, prices, ft, 11000)
    assert out[1]["cost"] == 120000
    assert out[1]["sources"] == ["manual"]
    assert out[1]["unpriced_kg"] == 0


def test_feed_cost_catalog_then_default_fallback():
    rows = [_frow(1, pid=99, ftid=2, kg=4),    # pid 99 không giá → catalog
            _frow(1, pid=None, ftid=None, kg=6)]  # không gì cả → default
    out = feed_cost_est(rows, {}, {2: 13000.0}, 11000)
    assert out[1]["cost"] == round(4 * 13000 + 6 * 11000)
    assert out[1]["sources"] == ["catalog", "default"]


def test_feed_cost_unpriced_bucket():
    rows = [_frow(1, pid=None, ftid=None, kg=8), _frow(2, pid=7, kg=2)]
    out = feed_cost_est(rows, {}, {}, None)
    assert out[1]["cost"] == 0
    assert out[1]["unpriced_kg"] == 8
    assert out[2]["unpriced_kg"] == 2


def test_feed_cost_skips_null_cycle_and_zero():
    # cycle NULL và kg<=0 không tạo dòng — đừng chia ước tính cho khoảng trống
    assert feed_cost_est([_frow(None, kg=5), _frow(1, kg=0)], {}, {}, 100) == {}


def test_frontend_feed_cost_anchor():
    repo = Path(__file__).resolve().parents[1]
    js = (repo / "static" / "js" / "pages" / "admin-consumption.js").read_text(encoding="utf-8")
    assert "Tiền cám ước tính" in js and "feedCostTitle" in js
    assert "feed_cost" in js
