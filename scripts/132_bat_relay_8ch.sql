-- 132_bat_relay_8ch.sql
-- Date: 2026-12-08
-- Purpose: đăng ký device type MỚI "Bat-8 Relay" (code bat_relay_8ch) +
--          firmware 1.0.0 (bin build arduino-cli, FQBN esp32:esp32:esp32).
--
--          Bat-8 Relay = fork local-only của esp32_relay_8ch_hybrid v2.0.2:
--            - Bỏ hẳn cloud broker đã archive (103.166.183.215) — nguồn
--              churn reconnect 5s vĩnh viễn trên board cũ.
--            - OTA push-only qua /cmd (URL tương đối + SERVER_URL prefix),
--              bỏ poll 5 phút sai port :8443.
--            - WDT 120s (reconfigure — Core 3.x init là no-op).
--            - Parse cmd an toàn (is<const char*>/is<int>, state
--              bool-or-string coerce — hết cảnh "on" bị hiểu thành OFF).
--            - Mọi publish check return + log; publish 2 tham số
--              (tránh overload retained — new_device_checklist).
--            - Echo sau mỗi lệnh relay: /status (nuôi device_states →
--              lưới relay UI sáng đúng) + /cmd_ack (lật device_commands
--              'sent' → 'acknowledged').
--            - Reboot → relay OFF, không NVS (chốt với operator).
--
--          Board cũ esp-18909 (relay_8ch, lồng bat 13-16) GIỮ NGUYÊN.
--          Trigger trg_firmware_auto_mother ép row ĐẦU TIÊN của type mới
--          làm mother — promote lại bên dưới là no-op an toàn.
--
--          Chạy: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/132_bat_relay_8ch.sql

BEGIN;

-- ── 1. Device type ───────────────────────────────────────
-- DO NOTHING (không DO UPDATE): type đã tồn tại = ai đó đã tự cấu hình,
-- đừng đè. Cột lấy theo row relay_8ch live (device_class trống).
INSERT INTO device_types (code, name, channel_count, total_channels, relay_count,
                          description, mother_firmware_folder, is_active)
VALUES ('bat_relay_8ch', 'Bat-8 Relay', 8, 8, 8,
        'ESP32 8 relay, chỉ nghe server local (fork relay_8ch hybrid v2.0.2 — bỏ cloud churn, thêm ack/status echo, WDT, OTA push)',
        'esp32_bat_relay_8ch', TRUE)
ON CONFLICT (code) DO NOTHING;

-- ── 2. Firmware 1.0.0 ────────────────────────────────────
INSERT INTO firmwares (device_type_code, version, filename, file_size, checksum,
                       changelog, is_latest)
VALUES ('bat_relay_8ch', '1.0.0', 'bat_relay_8ch_1.0.0_esp32_bat_relay_8ch.ino.bin',
        1057712,
        '83082ff30e15353714869e78f7753ec6b7f8742efe8dafdbfeccd2dbbda17170',
        'Fork local-only từ relay_8ch hybrid 2.0.2 (skeleton dual_sht40 1.0.4): '
        || 'bỏ cloud broker archive, WDT 120s reconfigure, parse cmd an toàn '
        || '(state bool/string coerce), publish 2-nút check return, echo '
        || '/status + /cmd_ack sau mỗi lệnh relay, OTA push-only URL tương đối, '
        || 'reboot = all OFF (không NVS).',
        TRUE)
ON CONFLICT (device_type_code, version) DO UPDATE SET
    filename = EXCLUDED.filename,
    file_size = EXCLUDED.file_size,
    checksum = EXCLUDED.checksum,
    changelog = EXCLUDED.changelog,
    is_latest = TRUE;

-- Demote bản cũ rồi mới promote (partial unique idx_firmwares_mother_type).
UPDATE firmwares SET is_latest = FALSE
 WHERE device_type_code = 'bat_relay_8ch' AND version <> '1.0.0' AND is_latest;
UPDATE firmwares SET is_mother = FALSE
 WHERE device_type_code = 'bat_relay_8ch' AND version <> '1.0.0' AND is_mother;
UPDATE firmwares SET is_mother = TRUE
 WHERE device_type_code = 'bat_relay_8ch' AND version = '1.0.0';

DO $$ BEGIN
    RAISE NOTICE '=== Script 132: bat_relay_8ch ===';
    RAISE NOTICE 'type_id=% mother=% latest=% rows=%',
        (SELECT id FROM device_types WHERE code='bat_relay_8ch'),
        (SELECT version FROM firmwares WHERE device_type_code='bat_relay_8ch' AND is_mother),
        (SELECT version FROM firmwares WHERE device_type_code='bat_relay_8ch' AND is_latest),
        (SELECT count(*) FROM firmwares WHERE device_type_code='bat_relay_8ch');
END $$;

COMMIT;
