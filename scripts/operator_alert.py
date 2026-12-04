"""
Operator Alert — push notification độc lập cho guardian/watchdog
================================================================
Chống "chết im lặng": guardian và watchdog KHÔNG đi qua app FastAPI
(vì đúng kịch bản cần cảnh báo thì app đã chết). Module này tự nối
TimescaleDB (asyncpg) + gửi Web Push (pywebpush) trực tiếp, đọc cấu
hình từ config/cameras.yaml — không hardcode credential.

Cơ chế:
  - Dedup 24h qua notification_history (type + title).
  - Lấy push_subscriptions từ DB; thành công → ghi snapshot
    logs/push_subscriptions.snapshot.json. DB chết → dùng snapshot
    (bỏ dedup DB, chống spam best-effort in-process).
  - 410/404 → endpoint chết, xóa khỏi DB (+ snapshot nếu DB sống).
  - KHÔNG BAO GIỜ raise: mọi lỗi → log + trả {"ok": False}.

CLI tự test:
  python scripts/operator_alert.py "Tiêu đề" "Nội dung" [--type X] [--force]
"""

import asyncio
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone

logger = logging.getLogger("operator_alert")

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.environ.get("APP_DIR", os.path.dirname(SCRIPTS_DIR))
CONFIG_PATH = os.path.join(APP_DIR, "config", "cameras.yaml")
SNAPSHOT_PATH = os.path.join(APP_DIR, "logs", "push_subscriptions.snapshot.json")

DEDUP_WINDOW_S = 24 * 3600  # nhắc lại muộn nhất sau 24h (khớp CRASH_LOOP_REMIND_HOURS)
DB_CONNECT_TIMEOUT = 5.0

# Alert types (VARCHAR(50) trong notification_history)
TYPE_CRASH_LOOP = "GUARDIAN_CRASH_LOOP"
TYPE_RECOVERY = "GUARDIAN_RECOVERY"
TYPE_APP_DOWN = "GUARDIAN_APP_DOWN"
TYPE_WATCHDOG_CAP = "WATCHDOG_RESPAWN_CAP"

# Chống spam in-process khi DB chết (best-effort, mất khi restart)
_local_sent: dict = {}  # key "type|title" -> epoch giây
_local_sent_lock = threading.Lock()
_module_lock = threading.Lock()

try:
    from pywebpush import webpush, WebPushException
    HAS_WEBPUSH = True
except ImportError:
    HAS_WEBPUSH = False


# ══════════════════════════════════════════════════════════════════════════
# Pure helpers (unit-testable, không IO)
# ══════════════════════════════════════════════════════════════════════════

def _truncate(title, body):
    """Cắt theo notification_service.py:160-161 (title VARCHAR(100), body VARCHAR(500))."""
    return (title or "")[:100], (body or "")[:500]


def _to_epoch(ts):
    """datetime (có/không tz) hoặc float → epoch giây. Không nhận ra → None."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.timestamp()
    return None


def _is_duplicate(rows, now, window_s=DEDUP_WINDOW_S):
    """rows: list dict có 'created_at' (mới nhất trước). True nếu có bản ghi
    trong cửa sổ window_s → bỏ qua lần gửi này."""
    for row in rows or []:
        ts = _to_epoch(row.get("created_at") if hasattr(row, "get") else None)
        if ts is not None and now - ts <= window_s:
            return True
    return False


def _build_payload(title, body, data=None):
    """Đúng định dạng notification_service.send_to_all: json {title, body, data}."""
    return json.dumps({
        "title": title,
        "body": body,
        "data": data or {},
    })


def _classify_push_error(status):
    """410 Gone / 404 Not Found → endpoint chết ('expired'); còn lại → 'failed'."""
    return "expired" if status in (410, 404) else "failed"


def _local_dedup(key, now, window_s=DEDUP_WINDOW_S, force=False):
    """Chống spam in-process khi DB chết. Trả True nếu vừa ghi nhận lượt gửi."""
    with _local_sent_lock:
        last = _local_sent.get(key)
        if not force and last is not None and now - last <= window_s:
            return False
        _local_sent[key] = now
        return True


# ══════════════════════════════════════════════════════════════════════════
# Config / snapshot IO
# ══════════════════════════════════════════════════════════════════════════

def _load_config():
    import yaml
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _write_snapshot(subs):
    try:
        os.makedirs(os.path.dirname(SNAPSHOT_PATH), exist_ok=True)
        tmp = SNAPSHOT_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"saved_at": time.time(), "subscriptions": subs}, f)
        os.replace(tmp, SNAPSHOT_PATH)
    except Exception as e:
        logger.warning(f"Không ghi được snapshot push_subscriptions: {e}")


def _read_snapshot():
    try:
        with open(SNAPSHOT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("subscriptions") or []
    except FileNotFoundError:
        return []
    except Exception as e:
        logger.warning(f"Không đọc được snapshot push_subscriptions: {e}")
        return []


# ══════════════════════════════════════════════════════════════════════════
# DB (asyncpg) — mỗi hàm mở connection ngắn hạn, timeout 5s
# ══════════════════════════════════════════════════════════════════════════

def _db_kwargs(cfg):
    db = cfg.get("database") or {}
    return dict(
        host=db.get("host", "localhost"),
        port=int(db.get("port", 5432)),
        database=db.get("database", "cfarm_local"),
        user=db.get("user", "cfarm"),
        password=db.get("password", ""),
        timeout=DB_CONNECT_TIMEOUT,
    )


async def _db_fetch_last(cfg, alert_type, title):
    import asyncpg
    conn = await asyncpg.connect(**_db_kwargs(cfg))
    try:
        row = await conn.fetchrow(
            """SELECT created_at FROM notification_history
            WHERE type = $1 AND title = $2
            ORDER BY created_at DESC LIMIT 1""",
            alert_type, title,
        )
        return dict(row) if row else None
    finally:
        await conn.close()


async def _db_fetch_subs(cfg):
    import asyncpg
    conn = await asyncpg.connect(**_db_kwargs(cfg))
    try:
        rows = await conn.fetch(
            "SELECT endpoint, p256dh, auth FROM push_subscriptions"
        )
        return [dict(r) for r in rows]
    finally:
        await conn.close()


async def _db_delete_subs(cfg, endpoints):
    import asyncpg
    conn = await asyncpg.connect(**_db_kwargs(cfg))
    try:
        for ep in endpoints:
            await conn.execute(
                "DELETE FROM push_subscriptions WHERE endpoint = $1", ep
            )
    finally:
        await conn.close()


async def _db_insert_history(cfg, alert_type, title, body, sent_count, failed_count):
    import asyncpg
    conn = await asyncpg.connect(**_db_kwargs(cfg))
    try:
        await conn.execute(
            """INSERT INTO notification_history (type, title, body, cycle_id, sent_count, failed_count)
            VALUES ($1, $2, $3, NULL, $4, $5)""",
            alert_type, title, body, sent_count, failed_count,
        )
    finally:
        await conn.close()


# ══════════════════════════════════════════════════════════════════════════
# Public API
# ══════════════════════════════════════════════════════════════════════════

def send(title, body, alert_type="OPERATOR_ALERT", force=False, data=None):
    """Gửi push một lần, đồng bộ. KHÔNG bao giờ raise. Trả dict kết quả."""
    try:
        return _send(title, body, alert_type, force, data)
    except Exception as e:
        logger.error(f"operator_alert.send lỗi (đã nuốt): {e}")
        return {"ok": False, "error": str(e)}


def _send_locked(title, body, alert_type, force, data):
    with _module_lock:  # một alert đang gửi → alert kế xếp hàng, không chồng DB/push
        return send(title, body, alert_type, force, data)


def send_async(title, body, alert_type="OPERATOR_ALERT", force=False, data=None):
    """Phiên bản không block (guardian dùng để không chắn tick 30s)."""
    t = threading.Thread(
        target=_send_locked, args=(title, body, alert_type, force, data),
        daemon=True, name=f"operator-alert-{alert_type}",
    )
    t.start()
    return {"ok": True, "queued": True}


def _send(title, body, alert_type="OPERATOR_ALERT", force=False, data=None):
    if not HAS_WEBPUSH:
        logger.warning("pywebpush chưa cài — bỏ qua push")
        return {"ok": False, "error": "pywebpush not installed"}

    safe_title, safe_body = _truncate(title, body)
    now = time.time()
    cfg = _load_config()
    push_cfg = cfg.get("push_notifications") or {}
    vapid_private_key = push_cfg.get("vapid_private_key")
    claims = {"sub": push_cfg.get("vapid_subject", "mailto:admin@cfarm.local")}
    if not vapid_private_key:
        return {"ok": False, "error": "thiếu vapid_private_key trong cameras.yaml"}

    # ── 1. Dedup qua DB ──
    db_ok = True
    try:
        last = asyncio.run(_db_fetch_last(cfg, alert_type, safe_title))
        if last and not force and _is_duplicate([last], now):
            return {"ok": True, "skipped": "dedup-24h"}
    except Exception as e:
        db_ok = False
        logger.warning(f"DB dedup không được ({e}) — fallback snapshot + dedup in-process")
        if not force and not _local_dedup(f"{alert_type}|{safe_title}", now):
            return {"ok": True, "skipped": "dedup-local"}

    # ── 2. Danh sách subscriptions: DB trước, snapshot làm fallback ──
    if db_ok:
        try:
            subs = asyncio.run(_db_fetch_subs(cfg))
            _write_snapshot(subs)
        except Exception as e:
            db_ok = False
            logger.warning(f"DB fetch subscriptions lỗi ({e}) — dùng snapshot")
            subs = _read_snapshot()
    else:
        subs = _read_snapshot()

    if not subs:
        return {"ok": False, "error": "không có push_subscriptions nào (DB + snapshot đều trống)"}

    # ── 3. Gửi từng sub (chép hình thức notification_service._send_one) ──
    payload = _build_payload(safe_title, safe_body, data)
    sent = failed = 0
    expired_endpoints = []
    for sub in subs:
        subscription_info = {
            "endpoint": sub["endpoint"],
            "keys": {"p256dh": sub.get("p256dh", ""), "auth": sub.get("auth", "")},
        }
        try:
            # webpush() mutate claims in-place → bản copy cho từng lần gọi
            webpush(
                subscription_info=subscription_info,
                data=payload,
                vapid_private_key=vapid_private_key,
                vapid_claims=dict(claims),
            )
            sent += 1
        except WebPushException as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if _classify_push_error(status) == "expired":
                expired_endpoints.append(sub["endpoint"])
                failed += 1
            else:
                logger.error(f"WebPush error: {e}")
                failed += 1
        except Exception as e:
            logger.error(f"Push thất bại: {e}")
            failed += 1

    # ── 4. Dọn endpoint chết ──
    if expired_endpoints:
        if db_ok:
            try:
                asyncio.run(_db_delete_subs(cfg, expired_endpoints))
            except Exception as e:
                logger.warning(f"Xóa subscription hết hạn trên DB lỗi: {e}")
        try:
            alive = [s for s in subs if s["endpoint"] not in expired_endpoints]
            _write_snapshot(alive)
        except Exception as e:
            logger.warning(f"Cập nhật snapshot sau xóa endpoint lỗi: {e}")

    # ── 5. Ghi lịch sử ──
    if db_ok:
        try:
            asyncio.run(_db_insert_history(
                cfg, alert_type, safe_title, safe_body, sent, failed))
        except Exception as e:
            logger.warning(f"INSERT notification_history lỗi: {e}")

    return {"ok": sent > 0 or not expired_endpoints,
            "sent": sent, "failed": failed, "db_ok": db_ok}


# ══════════════════════════════════════════════════════════════════════════
# CLI tự test
# ══════════════════════════════════════════════════════════════════════════

def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Gửi push alert tới operator (bypass app)")
    parser.add_argument("title")
    parser.add_argument("body")
    parser.add_argument("--type", dest="alert_type", default="OPERATOR_ALERT")
    parser.add_argument("--force", action="store_true", help="bỏ qua dedup 24h")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")
    result = send(args.title, args.body, args.alert_type, force=args.force)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
