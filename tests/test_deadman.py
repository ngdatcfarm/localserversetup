"""
Tests for the S4 boost deadman (2026-12-06).

Operator law: a "continuous" boost gets a 4h hard backstop AND a deadman
watching operator acks — 45′ unacked → push reminder (once), 90′ unacked
→ auto-clear. The evaluation is a pure function with an injected clock,
so these tests need neither DB nor a running server.
"""

import asyncio
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

fake_cv2 = types.SimpleNamespace(
    CAP_FFMPEG=0, CAP_PROP_BUFFERSIZE=0,
    CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4, CAP_PROP_FPS=5,
    cuda=types.SimpleNamespace(getCudaEnabledDeviceCount=lambda: 0),
)
sys.modules.setdefault("cv2", fake_cv2)

from src.iot.brooder_service import (  # noqa: E402
    evaluate_boost_deadman,
    DEADMAN_REMIND_S, DEADMAN_AUTOOFF_S,
    BOOST_CONTINUOUS_BACKSTOP_S,
    HeaterController,
)

NOW = datetime(2026, 12, 6, 4, 0, 0, tzinfo=timezone.utc)


def _cont(age_s, reminded=False):
    """A continuous boost whose last ack was `age_s` seconds before NOW."""
    return {
        "until": NOW + timedelta(hours=4),
        "power_pct": 90,
        "continuous": True,
        "started_at": NOW - timedelta(seconds=age_s),
        "ack_at": NOW - timedelta(seconds=age_s),
        "reminded_at": (NOW if reminded else None),
    }


# ─── evaluate_boost_deadman ─────────────────────────────────────
def test_timed_boost_never_gets_a_deadman():
    info = _cont(age_s=2 * DEADMAN_AUTOOFF_S)
    info["continuous"] = False
    assert evaluate_boost_deadman(info, NOW) is None


def test_under_remind_window_is_quiet():
    info = _cont(age_s=DEADMAN_REMIND_S - 60)
    assert evaluate_boost_deadman(info, NOW) is None


def test_over_remind_window_uniques_out_remind():
    info = _cont(age_s=DEADMAN_REMIND_S + 60)
    assert evaluate_boost_deadman(info, NOW) == "remind"
    # already reminded → quiet until auto-off threshold
    info["reminded_at"] = NOW - timedelta(minutes=1)
    assert evaluate_boost_deadman(info, NOW) is None


def test_over_autooff_window_is_auto_off_even_if_reminded():
    info = _cont(age_s=DEADMAN_AUTOOFF_S + 60, reminded=True)
    assert evaluate_boost_deadman(info, NOW) == "auto_off"


def test_ack_resets_the_clock():
    # started 60 min ago but acked 5 min ago → deadman clock restarts
    info = _cont(age_s=3600)
    info["ack_at"] = NOW - timedelta(minutes=5)
    assert evaluate_boost_deadman(info, NOW) is None


# ─── HeaterController._deadman_scan ─────────────────────────────
def _mk_controllers():
    return HeaterController()


def test_scan_reports_only_offenders():
    c = _mk_controllers()
    c._boost[49] = _cont(age_s=DEADMAN_AUTOOFF_S + 60)   # auto_off
    c._boost[50] = _cont(age_s=60)                        # quiet
    c._boost[51] = {**_cont(age_s=DEADMAN_REMIND_S + 60),
                    "continuous": False}                  # timed → no watch
    actions = dict(c._deadman_scan(NOW))
    assert actions == {49: "auto_off"}


def test_expire_boost_pops_entry():
    c = _mk_controllers()
    c._boost[49] = _cont(age_s=DEADMAN_AUTOOFF_S + 60)
    c._expire_boost(49, reason="test")
    assert 49 not in c._boost


# ─── activate_boost envelope (S4: ≤4h + continuous) ────────────
def test_activate_boost_continuous_gets_4h_backstop():
    c = _mk_controllers()
    state = asyncio.run(c.activate_boost(49, duration_s=60, power_pct=90,
                                         continuous=True))
    assert state["boost_active"] is True
    assert state["continuous"] is True
    until = datetime.fromisoformat(state["boost_until"])
    dur = (until - datetime.now(timezone.utc)).total_seconds()
    assert abs(dur - BOOST_CONTINUOUS_BACKSTOP_S) < 10  # ~4h, not 60s
    assert c._boost[49]["ack_at"] is not None


def test_activate_boost_rejects_over_12h():
    # BOOST_MAX_DURATION_S nới 4h → 12h (2026-12-15) — boundary mới 43200s.
    c = _mk_controllers()
    try:
        asyncio.run(c.activate_boost(49, duration_s=43201, power_pct=90))
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_activate_boost_cancel_path_ignores_power_pct():
    """Regression: cancelBoost() FE gọi boost(0, 0) — service phải trả về
    boost_active=False chứ KHÔNG raise "power_pct must be 1..100".
    Bug cũ: validate power_pct TRƯỚC duration_s==0 branch → cancel 500."""
    c = _mk_controllers()
    # Activate trước để có state cần cancel.
    asyncio.run(c.activate_boost(49, duration_s=60, power_pct=95))
    assert 49 in c._boost
    # Cancel: duration_s=0, power_pct=0 → phải ok.
    state = asyncio.run(c.activate_boost(49, duration_s=0, power_pct=0))
    assert state["boost_active"] is False
    assert state["seconds_remaining"] == 0
    assert 49 not in c._boost


def test_activate_boost_supersedes_standby():
    c = _mk_controllers()
    asyncio.run(c.activate_standby(49, enabled=True, power_pct=10))
    asyncio.run(c.activate_boost(49, duration_s=30, power_pct=95))
    assert 49 in c._boost and 49 not in c._standby


# ─── release_to_thermal (Trao quyền THERMAL, 2026-12-16) ────────
def test_release_to_thermal_clears_all_overrides():
    c = _mk_controllers()
    c._boost[49] = _cont(age_s=60)
    c._standby[49] = {"since": NOW, "power_pct": 10}
    c._test[49] = {"until": NOW, "power_pct": 50, "started_at": NOW,
                   "note": None, "activated_by": None}
    c._manifest[49] = {"enabled": True}
    out = asyncio.run(c.release_to_thermal(49))
    assert all(49 not in d for d in (c._boost, c._standby, c._test, c._manifest))
    assert set(out["cleared"]) == {"boost", "standby", "test_mode", "manifest"}
    assert out["emergency_stop_active"] is False


def test_release_to_thermal_flags_estop_without_clearing():
    """estop là chốt an toàn admin-only — nút này KHÔNG được phép nhả ngầm."""
    c = _mk_controllers()
    c._estop[49] = {"since": NOW, "note": "rò gas", "activated_by": "admin"}
    c._boost[49] = _cont(age_s=60)
    out = asyncio.run(c.release_to_thermal(49))
    assert 49 in c._estop                      # estop vẫn latch
    assert out["emergency_stop_active"] is True
    assert out["cleared"] == ["boost"]         # boost vẫn bị dọn
