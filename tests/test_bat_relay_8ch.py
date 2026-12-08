"""
Tests for the bat_relay_8ch device type (Bat-8 Relay, 2026-12-08).

Grep-anchor style (mirrors test_dual_sht40_api.py): these guard the
invariants of the local-only relay fork — no cloud broker references,
safe MQTT patterns from new_device_checklist, and the server ingest
plumbing (cmd_ack handler, folder mapping, ACL, frontend, migration).
"""

import hashlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]

FW_INO = ROOT / "firmware" / "esp32_bat_relay_8ch" / "esp32_bat_relay_8ch.ino"
BIN = ROOT / "data" / "firmwares" / "bat_relay_8ch_1.0.0_esp32_bat_relay_8ch.ino.bin"
MIG = ROOT / "scripts" / "132_bat_relay_8ch.sql"
LISTENER = ROOT / "src" / "iot" / "mqtt_listener.py"
FWSVC = ROOT / "src" / "iot" / "firmware_service.py"
ACL = ROOT / "docker" / "mosquitto" / "config" / "acl"
BATS = ROOT / "static" / "js" / "pages" / "bats-detail.js"
RELAYS = ROOT / "static" / "js" / "pages" / "relays.js"
SEED1 = ROOT / "docker" / "db" / "init" / "001_create_tables.sql"
SEED2 = ROOT / "scripts" / "init_db.sql"


def _read(p: Path) -> str:
    assert p.exists(), f"Missing file: {p}"
    return p.read_text(encoding="utf-8")


# ─────────────────────────────────────────────────────────
# 1. Firmware source invariants
# ─────────────────────────────────────────────────────────

def test_firmware_exists_and_identity():
    src = _read(FW_INO)
    assert 'const char* DEVICE_TYPE = "bat_relay_8ch"' in src
    assert 'const char* FIRMWARE_VERSION = "1.0.0"' in src
    # generate_child_firmware regexes on this exact shape
    assert re.search(r'const char\*\s+DEVICE_CODE\s*=\s*"[^"]*"', src)


def test_firmware_has_no_cloud_broker():
    """The archived cloud broker caused the hybrid's 5s reconnect churn —
    a future edit must not reintroduce it (name collision with
    esp32_brooder's local-only CLOUD constants is why we grep strictly)."""
    src = _read(FW_INO)
    assert "103.166.183.215" not in src
    assert "CLOUD_MQTT" not in src
    assert "cfarm.vn/" not in src


def test_firmware_no_nvs_persistence():
    """Operator decision: reboot → all relays OFF, no Preferences/NVS."""
    src = _read(FW_INO)
    assert "Preferences" not in src
    assert "nvs_flash" not in src


def test_firmware_boot_all_off():
    src = _read(FW_INO)
    init = src[src.index("void initRelays()"):]
    init = init[:init.index("\n}")]
    assert "digitalWrite(RELAY_PINS[i], HIGH)" in init  # active-LOW = OFF
    assert "relayStates[i] = false" in init


def test_firmware_mqtt_hardening_anchors():
    src = _read(FW_INO)
    assert "esp_task_wdt_reconfigure" in src   # Core 3.x init is a no-op
    assert "setBufferSize(1024)" in src
    assert "setKeepAlive(90)" in src
    assert "esp_task_wdt_reset()" in src       # loop + OTA download loop


def test_firmware_topics_and_ota_push():
    src = _read(FW_INO)
    assert '"cfarm/%s/cmd_ack",   DEVICE_CODE' in src or \
           'snprintf(TOPIC_ACK' in src and 'cmd_ack' in src
    assert "cfarm/%s/status" in src
    assert "cfarm/%s/cmd" in src
    assert "cfarm/%s/heartbeat" in src
    assert "cfarm/%s/lwt" in src
    # Push-only OTA: SERVER_URL prefix for relative URLs, no periodic poll
    assert 'SERVER_URL' in src
    assert '"%s%s", SERVER_URL, url' in src
    assert "checkForOta" not in src
    assert "OTA_CHECK_INTERVAL" not in src


def test_firmware_two_arg_publish_only():
    """new_device_checklist trap: publish(topic, charBuf, len) binds to
    the `retained` overload → silent 256-byte truncation. Only the
    explicit 3-arg retained LWT-online publish may pass a third arg,
    and it must be `true`, never a length."""
    src = _read(FW_INO)
    calls = [c for c in re.findall(r"mqtt\.publish\(([^)]*)\)", src) if c.strip()]
    assert calls, "no publishes found — file truncated?"
    for args in calls:
        argc = args.count(",") + 1
        if argc == 3:
            assert args.rstrip().endswith(", true"), \
                f"3-arg publish must be retained=true (LWT), got: {args}"
        else:
            assert argc == 2, f"publish must be 2-arg, got: {args}"


def test_firmware_state_coercion_helper():
    """Hybrid bug: string 'on' bool-coerced to false → relay wrongly OFF."""
    src = _read(FW_INO)
    assert "parseStateVariant" in src
    assert 'strcasecmp(s, "on")' in src


# ─────────────────────────────────────────────────────────
# 2. Migration 132 + binary registry integrity
# ─────────────────────────────────────────────────────────

def test_migration_type_row_and_conflict_mode():
    sql = _read(MIG)
    assert "bat_relay_8ch" in sql
    assert "ON CONFLICT (code) DO NOTHING" in sql
    assert "esp32_bat_relay_8ch" in sql


def test_migration_checksum_matches_built_bin():
    assert BIN.exists(), f"Firmware bin missing: {BIN}"
    data = BIN.read_bytes()
    sql = _read(MIG)
    assert str(len(data)) in sql, "file_size in migration != bin size"
    digest = hashlib.sha256(data).hexdigest()
    assert digest in sql, "sha256 in migration != bin checksum"
    assert "__FIRMWARE_SHA256__" not in sql
    assert "__FIRMWARE_SIZE__" not in sql


def test_seed_files_include_new_type():
    for p in (SEED1, SEED2):
        assert "bat_relay_8ch" in _read(p), f"seed missing type: {p}"


# ─────────────────────────────────────────────────────────
# 3. Server plumbing
# ─────────────────────────────────────────────────────────

def test_firmware_service_folder_mapping():
    src = _read(FWSVC)
    assert '"bat_relay_8ch": "esp32_bat_relay_8ch"' in src


def test_listener_subscribes_cmd_ack():
    src = _read(LISTENER)
    assert 'mqtt_client.subscribe("cfarm/+/cmd_ack", self._handle_cmd_ack)' in src


def test_listener_skips_cmd_id_namespace():
    """cmd_ack_tracker owns payloads WITH cmd_id (it skips ones WITHOUT —
    brooder_service L416-418). Our handler must be the exact complement
    or both handlers fight over the same acks."""
    src = _read(LISTENER)
    handler = src[src.index("def _handle_cmd_ack"):]
    handler = handler[:handler.index("async def")]
    assert 'payload.get("cmd_id") is not None' in handler
    assert 'return' in handler
    assert '"relay"' in handler


def test_listener_uses_acknowledged_convention():
    """'acknowledged' is the existing status convention (_store_status
    seq handling) — never invent 'acked'."""
    src = _read(LISTENER)
    store = src[src.index("async def _store_relay_ack"):]
    store = store[:store.index("async def", 10)]
    assert "status = 'acknowledged'" in store
    assert "'acked'" not in store
    assert "FOR UPDATE SKIP LOCKED" in store
    assert "INTERVAL '60 seconds'" in store


def test_listener_type_mapping_untouched():
    """type_mapping (heartbeat fallback) must NOT hardcode serial ids for
    the new type — the DB lookup-by-code path already resolves it."""
    src = _read(LISTENER)
    mapping = re.search(r"type_mapping = \{.*?\}", src, re.S)
    assert mapping and "bat_relay_8ch" not in mapping.group(0)


def test_acl_allows_cmd_ack_write():
    acl = _read(ACL)
    assert "topic write cfarm/+/cmd_ack" in acl


def test_lwt_online_guard():
    """Retained {"status":"online"} on the LWT topic must NOT flow into
    the offline-flip path (_store_lwt inverts on ANY payload)."""
    src = _read(LISTENER)
    handler = src[src.index("def _handle_lwt"):]
    handler = handler[:handler.index("def _handle_delta")]
    assert 'payload.get("status") == "online"' in handler


# ─────────────────────────────────────────────────────────
# 4. Frontend anchors
# ─────────────────────────────────────────────────────────

def test_bats_detail_filter_includes_type():
    src = _read(BATS)
    assert "d.type_code === 'bat_relay_8ch'" in src


def test_relays_channel_fallback_map():
    src = _read(RELAYS)
    assert "bat_relay_8ch: 8" in src
