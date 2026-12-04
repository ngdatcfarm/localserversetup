# -*- coding: utf-8 -*-
"""Tests thuần cho scripts/operator_alert.py — không DB, không mạng.
Pattern theo test_admin_catalog.py: chèn scripts/ vào sys.path, monkeypatch IO."""
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import operator_alert  # noqa: E402


# ── _is_duplicate ──────────────────────────────────────────────────

def test_dedup_trong_cua_so_24h():
    now = time.time()
    rows = [{"created_at": datetime.fromtimestamp(now - 3600, tz=timezone.utc)}]
    assert operator_alert._is_duplicate(rows, now) is True


def test_dedup_ngoai_cua_so_thi_gui():
    now = time.time()
    rows = [{"created_at": datetime.fromtimestamp(now - 25 * 3600, tz=timezone.utc)}]
    assert operator_alert._is_duplicate(rows, now) is False


def test_dedup_rows_trong_va_none():
    assert operator_alert._is_duplicate([], time.time()) is False
    assert operator_alert._is_duplicate(None, time.time()) is False


def test_dedup_datetime_khong_tz():
    # naive datetime (假 định UTC) vẫn so sánh được
    now = time.time()
    dt = datetime.fromtimestamp(now - 7200, tz=timezone.utc).replace(tzinfo=None)
    assert operator_alert._is_duplicate([{"created_at": dt}], now) is True


def test_dedup_epoch_float():
    now = time.time()
    assert operator_alert._is_duplicate([{"created_at": now - 60}], now) is True


# ── _truncate ──────────────────────────────────────────────────────

def test_truncate_title_qua_100():
    title, body = operator_alert._truncate("x" * 150, "y" * 60)
    assert len(title) == 100
    assert body == "y" * 60


def test_truncate_body_qua_500():
    title, body = operator_alert._truncate("ngan", "z" * 700)
    assert title == "ngan"
    assert len(body) == 500


def test_truncate_none():
    title, body = operator_alert._truncate(None, None)
    assert title == "" and body == ""


# ── _build_payload ─────────────────────────────────────────────────

def test_payload_dinh_dang_giong_notification_service():
    import json
    p = json.loads(operator_alert._build_payload("T", "B", {"k": 1}))
    assert p == {"title": "T", "body": "B", "data": {"k": 1}}


def test_payload_data_mac_dinh_rong():
    import json
    p = json.loads(operator_alert._build_payload("T", "B"))
    assert p["data"] == {}


# ── _classify_push_error ───────────────────────────────────────────

def test_classify_410_404_la_expired():
    assert operator_alert._classify_push_error(410) == "expired"
    assert operator_alert._classify_push_error(404) == "expired"


def test_classify_khac_la_giu_lai():
    assert operator_alert._classify_push_error(500) == "failed"
    assert operator_alert._classify_push_error(None) == "failed"


# ── _local_dedup (fallback khi DB chết) ────────────────────────────

def test_local_dedup_chan_spam():
    operator_alert._local_sent.clear()
    now = time.time()
    assert operator_alert._local_dedup("A|t", now) is True
    assert operator_alert._local_dedup("A|t", now + 60) is False
    assert operator_alert._local_dedup("A|t", now + 25 * 3600) is True


def test_local_dedup_force_bo_chan():
    operator_alert._local_sent.clear()
    now = time.time()
    operator_alert._local_dedup("B|t", now)
    assert operator_alert._local_dedup("B|t", now + 1, force=True) is True


# ── send() không bao giờ raise ─────────────────────────────────────

def test_send_config_loi_van_tra_dict(monkeypatch):
    def boom():
        raise RuntimeError("yaml che")
    monkeypatch.setattr(operator_alert, "_load_config", boom)
    result = operator_alert.send("T", "B", "GUARDIAN_CRASH_LOOP")
    assert result["ok"] is False
    assert "error" in result


def test_send_thieu_vapid_tra_dict(monkeypatch, tmp_path):
    monkeypatch.setattr(operator_alert, "HAS_WEBPUSH", True)
    monkeypatch.setattr(operator_alert, "_load_config", lambda: {})
    result = operator_alert.send("T", "B", "GUARDIAN_CRASH_LOOP")
    assert result["ok"] is False
    assert "vapid" in result["error"]


def test_send_db_loi_dung_snapshot_gui_duoc(monkeypatch):
    """DB chết → đọc snapshot, webpush thành công → ok, và không raise."""
    calls = []

    def fake_webpush(subscription_info=None, data=None, vapid_private_key=None,
                     vapid_claims=None):
        calls.append(subscription_info["endpoint"])

    def boom_db(*a, **k):
        raise OSError("db from choi")

    monkeypatch.setattr(operator_alert, "HAS_WEBPUSH", True)
    monkeypatch.setattr(operator_alert, "webpush", fake_webpush)
    monkeypatch.setattr(operator_alert, "_load_config", lambda: {
        "push_notifications": {"vapid_private_key": "k", "vapid_subject": "mailto:a@b"},
    })
    monkeypatch.setattr(operator_alert, "_db_fetch_last", boom_db)
    monkeypatch.setattr(operator_alert, "_db_fetch_subs", boom_db)
    snap = [{"endpoint": "https://e/1", "p256dh": "p", "auth": "a"}]
    monkeypatch.setattr(operator_alert, "_read_snapshot", lambda: snap)
    monkeypatch.setattr(operator_alert, "_write_snapshot", lambda subs: None)
    operator_alert._local_sent.clear()

    result = operator_alert.send("Tieu de moi", "Noi dung", "GUARDIAN_APP_DOWN")
    assert calls == ["https://e/1"]
    assert result["ok"] is True and result["db_ok"] is False

    # Lan thu 2 (khong force) -> local dedup chan spam
    result2 = operator_alert.send("Tieu de moi", "Noi dung", "GUARDIAN_APP_DOWN")
    assert result2.get("skipped") == "dedup-local"
    assert len(calls) == 1


def test_send_endpoint_chet_bi_xoa_snapshot(monkeypatch):
    """410 → phân loại expired, gửi các sub còn lại, cập nhật snapshot."""
    from pywebpush import WebPushException

    class Resp:
        status_code = 410

    sent = []

    def fake_webpush(subscription_info=None, data=None, vapid_private_key=None,
                     vapid_claims=None):
        if subscription_info["endpoint"].endswith("dead"):
            raise WebPushException("gone", response=Resp())
        sent.append(subscription_info["endpoint"])

    snapshots = []
    monkeypatch.setattr(operator_alert, "HAS_WEBPUSH", True)
    monkeypatch.setattr(operator_alert, "webpush", fake_webpush)
    monkeypatch.setattr(operator_alert, "_load_config", lambda: {
        "push_notifications": {"vapid_private_key": "k", "vapid_subject": "mailto:a@b"},
        "database": {},
    })
    monkeypatch.setattr(operator_alert, "_db_fetch_last", lambda cfg, t, ti: _async_none())
    monkeypatch.setattr(operator_alert, "_db_fetch_subs", lambda cfg: _async_val([
        {"endpoint": "https://e/dead", "p256dh": "p", "auth": "a"},
        {"endpoint": "https://e/live", "p256dh": "p", "auth": "a"},
    ]))
    monkeypatch.setattr(operator_alert, "_db_delete_subs", lambda cfg, eps: _async_none())
    monkeypatch.setattr(operator_alert, "_db_insert_history",
                        lambda cfg, t, ti, b, s, f: _async_none())
    monkeypatch.setattr(operator_alert, "_write_snapshot", lambda subs: snapshots.append(subs))

    result = operator_alert.send("Lock alert", "body", "GUARDIAN_CRASH_LOOP")
    assert sent == ["https://e/live"]
    assert result["failed"] == 1 and result["sent"] == 1
    assert snapshots and [s["endpoint"] for s in snapshots[-1]] == ["https://e/live"]


def _async_val(v):
    async def _c(*a, **k):
        return v
    return _c()


def _async_none():
    return _async_val(None)
