"""
Tests for S4 override persistence (2026-12-06): boost/standby/
emergency-stop survive a restart via brooder_zone_override_state.

No live DB — `src.iot.brooder_service.db` is monkeypatched with a fake
that captures writes and serves canned restore rows, so the persist →
restore round-trip (and the expired-row guard) is fully exercised.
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

import pytest  # noqa: E402

from src.iot import brooder_service as bs  # noqa: E402

NOW = datetime(2026, 12, 6, 4, 0, 0, tzinfo=timezone.utc)


class _FakeDB:
    def __init__(self, rows=None):
        self.pool = object()  # truthy — enables the persist/restore paths
        self.rows = rows or []
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))

    async def fetch(self, sql, *args):
        return list(self.rows)


def _patch(monkeypatch, rows=None):
    fake = _FakeDB(rows)
    monkeypatch.setattr(bs, "db", fake)
    return fake


def _persisted(fake, kind):
    return [c for c in fake.calls
            if "INSERT INTO brooder_zone_override_state" in c[0]
            and c[1][1] == kind]


# ─── writes on activate / cancel ───────────────────────────────
def test_activate_boost_persists_row(monkeypatch):
    fake = _patch(monkeypatch)
    c = bs.HeaterController()
    asyncio.run(c.activate_boost(49, 3600, 90, activated_by="admin"))
    ins = _persisted(fake, "boost")
    assert len(ins) == 1
    args = ins[0][1]
    assert args[0] == 49 and args[2] == 90       # zone, power_pct
    assert args[3] > datetime.now(timezone.utc)  # until_at in the future


def test_continuous_flag_persisted_in_note(monkeypatch):
    fake = _patch(monkeypatch)
    c = bs.HeaterController()
    asyncio.run(c.activate_boost(49, 60, 95, continuous=True))
    ins = _persisted(fake, "boost")
    assert ins[0][1][8] == "continuous"  # note — restore reads this back


def test_cancel_boost_clears_row(monkeypatch):
    fake = _patch(monkeypatch)
    c = bs.HeaterController()
    asyncio.run(c.activate_boost(49, 3600, 90))
    asyncio.run(c.activate_boost(49, 0, 90))
    assert any("DELETE FROM brooder_zone_override_state" in sql
               and args[1] == "boost" for sql, args in fake.calls)
    assert 49 not in c._boost


def test_standby_activation_clears_boost_row(monkeypatch):
    fake = _patch(monkeypatch)
    c = bs.HeaterController()
    asyncio.run(c.activate_boost(49, 3600, 90))
    asyncio.run(c.activate_standby(49, enabled=True, power_pct=10))
    assert any("DELETE" in sql and args[1] == "boost"
               for sql, args in fake.calls)
    assert _persisted(fake, "standby")


# ─── restore ───────────────────────────────────────────────────
def _row(zone_id, kind, power_pct, until_at, started_at, note=None,
         ack_at=None, reminded_at=None):
    return {
        "zone_id": zone_id, "kind": kind, "power_pct": power_pct,
        "until_at": until_at, "started_at": started_at, "ack_at": ack_at,
        "deadman_reminded_at": reminded_at, "activated_by": "admin",
        "note": note,
    }


def test_restore_rearms_live_skips_expired(monkeypatch):
    # Row timestamps are relative to the REAL clock — restore compares
    # until_at against datetime.now(), and freezing the datetime class
    # would break the isinstance checks in the row parser.
    real_now = datetime.now(timezone.utc)
    fake = _FakeDB(rows=[
        _row(49, "boost", 90, real_now + timedelta(hours=3), real_now,
             note="continuous", ack_at=real_now),
        _row(50, "boost", 95, real_now - timedelta(minutes=1), real_now,
             note="timed"),
        _row(51, "standby", 10, None, real_now, note="chờ gà"),
        _row(52, "emergency_stop", 0, None, real_now, note="gà hoảng"),
        _row(53, "test_mode", 60, real_now + timedelta(hours=2), real_now,
             note="cooling k"),
        _row(54, "test_mode", 40, real_now - timedelta(minutes=1), real_now),
    ])
    monkeypatch.setattr(bs, "db", fake)
    c = bs.HeaterController()
    asyncio.run(c.restore_overrides_from_db())

    assert 49 in c._boost and c._boost[49]["continuous"] is True
    assert 50 not in c._boost  # expired → dropped, not resurrected
    assert any("DELETE" in sql and args[0] == 50
               for sql, args in fake.calls)
    assert c._standby[51]["power_pct"] == 10
    assert c._estop[52]["note"] == "gà hoảng"
    # S2: a live test run resumes; an expired one is cleared, not reborn
    assert c._test[53]["power_pct"] == 60
    assert c._test[53]["note"] == "cooling k"
    assert 54 not in c._test
    assert any("DELETE" in sql and args[0] == 54 and args[1] == "test_mode"
               for sql, args in fake.calls)


def test_restore_naive_datetimes_get_utc(monkeypatch):
    fake = _FakeDB(rows=[
        _row(49, "standby", 12, None,
             datetime(2026, 12, 6, 3, 0)),  # asyncpg can hand back naive
    ])
    monkeypatch.setattr(bs, "db", fake)
    c = bs.HeaterController()
    asyncio.run(c.restore_overrides_from_db())
    assert c._standby[49]["since"].tzinfo is not None


def test_restore_without_pool_is_noop(monkeypatch):
    monkeypatch.setattr(bs, "db", types.SimpleNamespace(pool=None))
    c = bs.HeaterController()
    asyncio.run(c.restore_overrides_from_db())  # must not raise
    assert not c._boost and not c._standby and not c._estop


# ─── emergency stop ────────────────────────────────────────────
def test_estop_latches_and_persists(monkeypatch):
    fake = _patch(monkeypatch)
    c = bs.HeaterController()
    state = asyncio.run(c.activate_emergency_stop(49, note="dự phòng",
                                                  activated_by="admin"))
    assert state["emergency_stop"] is True
    assert _persisted(fake, "emergency_stop")
    # release clears both
    asyncio.run(c.release_emergency_stop(49))
    assert 49 not in c._estop
    assert any("DELETE" in sql and args[1] == "emergency_stop"
               for sql, args in fake.calls)


def test_estop_release_without_latch_raises(monkeypatch):
    _patch(monkeypatch)
    c = bs.HeaterController()
    with pytest.raises(ValueError):
        asyncio.run(c.release_emergency_stop(49))


def test_ack_boost_without_boost_raises(monkeypatch):
    _patch(monkeypatch)
    c = bs.HeaterController()
    with pytest.raises(ValueError):
        asyncio.run(c.ack_boost(49))


# ─── keepalive cadence vs firmware failsafe (S4 integration guard) ──
def test_keepalive_cadence_beats_firmware_failsafe():
    """A long (4h/continuous) boost stays visible to the firmware: the
    HeaterController keepalive republishes every KEEPALIVE_INTERVAL_S,
    which must stay well under the firmware's 60 s no-command failsafe
    (FAILSAFE_TIMEOUT_MS=60000) — otherwise a telemetry stall mid-boost
    would drop the heater into failsafe 40% instead of the boost level.
    """
    assert bs.HeaterController.KEEPALIVE_INTERVAL_S < 60


# ─── S2 test mode ──────────────────────────────────────────────
def test_test_mode_activate_persists_and_cancels(monkeypatch):
    fake = _patch(monkeypatch)
    c = bs.HeaterController()
    st = asyncio.run(c.activate_test_mode(49, 60, 3600, note="cooling k",
                                          activated_by="admin"))
    assert st["test_mode_active"] is True
    assert st["test_power_pct"] == 60
    ins = _persisted(fake, "test_mode")
    assert len(ins) == 1 and ins[0][1][3] > datetime.now(timezone.utc)
    # cancel path: duration 0 → pop + DELETE, no ValueError even if idle
    st2 = asyncio.run(c.activate_test_mode(49, 60, 0))
    assert st2["test_mode_active"] is False
    assert any("DELETE" in sql and args[1] == "test_mode"
               for sql, args in fake.calls)


def test_test_mode_rejects_bad_envelope(monkeypatch):
    _patch(monkeypatch)
    c = bs.HeaterController()
    for bad in ((-1, 600), (101, 600)):
        with pytest.raises(ValueError):
            asyncio.run(c.activate_test_mode(49, bad[0], bad[1]))
    for bad_dur in (30, 14401):
        with pytest.raises(ValueError):
            asyncio.run(c.activate_test_mode(49, 50, bad_dur))


def test_test_mode_autoexpires_per_heater():
    c = bs.HeaterController()
    c._test[49] = {"until": datetime.now(timezone.utc) - timedelta(seconds=1),
                   "power_pct": 60, "started_at": NOW, "note": None,
                   "activated_by": None}
    h = types.SimpleNamespace(zone_id=49)
    assert c._test_active_for_heater(h) is None
    assert 49 not in c._test  # the read also swept the entry


def test_boost_resolved_per_heater_during_keepalive():
    """The keepalive reads overrides via _boost_active_for_heater — the
    same helper the 4 s loop uses, so boost/estop resolution is one code
    path, not two."""
    c = bs.HeaterController()
    c._boost[49] = {
        "until": datetime.now(timezone.utc) + timedelta(hours=1),
        "power_pct": 85, "continuous": True,
        "started_at": NOW, "ack_at": NOW, "reminded_at": None,
    }
    h = types.SimpleNamespace(zone_id=49)
    assert c._boost_active_for_heater(h) == 85
    h2 = types.SimpleNamespace(zone_id=50)
    assert c._boost_active_for_heater(h2) is None
    # estop resolution is set-membership, independent of boost
    c._estop[49] = {"since": NOW, "note": None, "activated_by": "admin"}
    assert c._estop_active_for_heater(h) is True
    assert c._estop_active_for_heater(h2) is False


# ─── S7 keepalive gate (2026-12-08): im lặng là nghỉ, đừng gõ cửa ──
def test_keepalive_gate_skips_silent_devices(monkeypatch):
    """A brooder ESP that has been silent longer than KEEPALIVE_IDLE_GRACE_S
    (or was never heard from since boot) gets NO /power keepalive — the
    167k 'sent→timeout' actuator_log rows of 06-08/12 came from hammering
    boards that are OFF BETWEEN FLOCKS BY DESIGN."""
    _patch(monkeypatch)
    c = bs.HeaterController()
    # estop zone so the heater loop resolves without DB/zone reads
    h = types.SimpleNamespace(id=1, zone_id=49, channel=1,
                              last_power_pct=0)
    c.heaters_by_device = {"ghost": [h]}
    c._estop[49] = {"since": NOW, "note": None, "activated_by": "admin"}
    published = []
    monkeypatch.setattr(bs.mqtt_client, "publish",
                        lambda *a, **k: published.append(a[0]))
    monkeypatch.setattr(bs.cmd_ack_tracker, "register_send",
                        lambda **kw: 1)

    # never seen since boot → gated
    asyncio.run(c._publish_keepalive_power())
    assert published == []

    # telemetry inside grace → keepalive flows
    c._device_seen_at["ghost"] = datetime.now(timezone.utc)
    asyncio.run(c._publish_keepalive_power())
    assert published == ["cfarm/brooder-ghost/power"]

    # silent past grace → gated again
    c._device_seen_at["ghost"] = datetime.now(timezone.utc) - timedelta(
        seconds=bs.HeaterController.KEEPALIVE_IDLE_GRACE_S + 1)
    asyncio.run(c._publish_keepalive_power())
    assert len(published) == 1


# ─── S7 (2026-12-08): model lifecycle — stale curve mất feed-forward ──
def _model(fit_at):
    return bs.ZoneModelFit(a_pct=26.4, b_pct_per_c=8.9, r2=0.8, n=500,
                           fit_at=fit_at)


def test_stale_model_drops_feed_forward(monkeypatch):
    _patch(monkeypatch)
    c = bs.HeaterController()
    c._ambient = {"temperature_c": 26.0}
    h = types.SimpleNamespace(zone_id=49, current_setpoint=lambda: 32.0)
    now = datetime.now(timezone.utc)

    # Fresh fit → feed-forward sống
    c._zone_models[49] = _model(now)
    p_ff, _ = c._thermal_inputs_for_heater(h)
    assert p_ff is not None and p_ff > 0

    # Undated (legacy/manual row) → p_ff = None → ThermalController HOLD
    c._zone_models[49] = _model(None)
    assert c._thermal_inputs_for_heater(h)[0] is None

    # New flock started AFTER the fit → same degradation
    c._zone_models[49] = _model(now - timedelta(days=3))
    c._zone_flock_start[49] = now
    assert c.zone_model_staleness(49) is not None
    assert c._thermal_inputs_for_heater(h)[0] is None

    # Fit refreshed after flock start → trustworthy again
    c._zone_models[49] = _model(now)
    assert c._thermal_inputs_for_heater(h)[0] is not None


def test_no_model_zone_reports_no_staleness():
    """Staleness is about a LYING model — 'no model at all' is already the
    None-p_ff path and must not raise or add noise to the dashboard."""
    c = bs.HeaterController()
    assert c.zone_model_staleness(49) is None


def test_lwt_drops_keepalive_gate_immediately(monkeypatch):
    """Broker-declared offline removes the seen-marked device without
    waiting out the 10 min grace."""
    _patch(monkeypatch)
    c = bs.HeaterController()
    c.heaters_by_device = {"ghost": [types.SimpleNamespace(
        id=1, zone_id=49, channel=1, device_code="ghost",
        last_power_pct=0, current_setpoint=lambda: 33.0)]}
    c._device_seen_at["ghost"] = datetime.now(timezone.utc)
    monkeypatch.setattr(bs.mqtt_client, "schedule_coroutine",
                        lambda coro: coro.close())
    c._on_lwt("cfarm/brooder-ghost/lwt", {"status": "offline"})
    assert "ghost" not in c._device_seen_at
