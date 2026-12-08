-- 131_dual_sht40_104.sql
-- Date: 2026-12-08
-- Purpose: đăng ký dual_sht40 v1.0.4 (bin đã build arduino-cli, esp32 core
--          3.3.8, FQBN esp32:esp32:esp32 — 1.087.456 B, app partition 82%).
--          v1.0.4 = pass "hoàn hảo" họ dual-probe:
--            - SỬA XUNG ĐỘT recoverI2C: điều kiện level `total_fails % 5`
--              trong loop() fire MỖI tick (~1ms) khi counter đóng băng trên
--              bội số 5 (end()/begin() storm phá bus) và KHÔNG fire khi
--              counter đứng ngoài bội số. Nay edge-triggered per-sub
--              (recoverPending) + cooldown 60s, recovery từng bus.
--            - SỬA BAD vĩnh viễn: publishSensor bỏ qua BAD → không đọc →
--              counter băng → hết đường recover. Thêm re-detect 5 phút.
--            - WDT: esp_task_wdt_init là no-op trên Core 3.x → reconfigure.
--            - Buffer: setBufferSize 512→1024, heartbeat doc/buf 512→1024,
--              serializeJson overflow-gated, mọi publish() check return.
--            - OTA: chấp nhận URL tương đối (prefix SERVER_URL).
--
--          Row 1.0.3 (id 14) giữ nguyên — filename là tên sketch, chưa từng
--          có binary → không verify được board nào đang chạy 1.0.3.
--          devices.firmware_id KHÔNG gắn cho 64/25: heartbeat cuối 02/11
--          tự khai "1.0.0" — registry chỉ nhận bản xác định được.
--          esp32-2954: 0 heartbeat bao giờ → không có gì để đối chiếu.
--
--          Trigger trg_firmware_auto_mother: INSERT row đầu tiên của type
--          bị ép mother — ở đây type đã có row nên trigger không xen vào;
--          vẫn demote-trước-promote-sau theo idx_firmwares_mother_type.
--
--          Run: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/131_dual_sht40_104.sql

BEGIN;

INSERT INTO firmwares (device_type_code, version, filename, file_size, checksum,
                       changelog, is_latest)
VALUES ('dual_sht40', '1.0.4', 'dual_sht40_1.0.4_esp32_dual_sht40.ino.bin',
        1087456,
        'ab041aaf3bace70bbb2859640eef85602f72622201bb12766901489258482ce5',
        'Pass hoàn hảo 08/12: sửa xung đột bus-recovery (level %5 → edge-flag '
        || 'recoverPending + cooldown 60s per bus), thêm re-detect BAD 5 phút '
        || '(counter băng = lỗi tạm thành vĩnh viễn), WDT reconfigure (Core 3.x '
        || 'init là no-op), buffer 1024 + serializeJson overflow-gate + publish '
        || 'return checked, OTA chấp nhận URL tương đối (SERVER_URL prefix).',
        TRUE)
ON CONFLICT (device_type_code, version) DO UPDATE SET
    filename = EXCLUDED.filename,
    file_size = EXCLUDED.file_size,
    checksum = EXCLUDED.checksum,
    changelog = EXCLUDED.changelog,
    is_latest = TRUE;

-- Demote bản cũ rồi mới promote (partial unique idx_firmwares_mother_type).
UPDATE firmwares SET is_latest = FALSE
 WHERE device_type_code = 'dual_sht40' AND version <> '1.0.4' AND is_latest;
UPDATE firmwares SET is_mother = FALSE
 WHERE device_type_code = 'dual_sht40' AND version <> '1.0.4' AND is_mother;
UPDATE firmwares SET is_mother = TRUE
 WHERE device_type_code = 'dual_sht40' AND version = '1.0.4';

DO $$ BEGIN
    RAISE NOTICE '=== Script 131: dual_sht40 1.0.4 ===';
    RAISE NOTICE 'mother=% latest=% rows=%',
        (SELECT version FROM firmwares WHERE device_type_code='dual_sht40' AND is_mother),
        (SELECT version FROM firmwares WHERE device_type_code='dual_sht40' AND is_latest),
        (SELECT count(*) FROM firmwares WHERE device_type_code='dual_sht40');
END $$;

COMMIT;
