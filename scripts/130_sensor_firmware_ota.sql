-- 130_sensor_firmware_ota.sql
-- Date: 2026-12-08
-- Purpose: (1) Đăng ký firmware type 'sensor' (= họ esp32_mother_sensor —
--            device_types.mother_firmware_folder đã trỏ sẵn tới folder này,
--            cả 6 board đều publish temperature/humidity/mq135/mq137).
--            Migration 129 cố ý né vì sợ trigger auto-m mother của "mọi
--            sensor"; xác minh 08/12: type 'sensor' KHÔNG chung với ai
--            (ev_sensor/dual_sht40 có type riêng) → đăng ký thẳng là đúng.
--          (2) Gắn binary OTA đã build bằng arduino-cli (esp32 core 3.3.8,
--            FQBN esp32:esp32:esp32) cho sensor 1.0.4 và brooder 2.1.0 —
--            row 129 chỉ có changelog, không có file → download 404.
--
--          Trigger trg_firmware_auto_mother: row ĐẦU của type bị ép
--          is_mother+is_latest → chèn 1.0.3 (lịch sử) trước, demote,
--          rồi mới promote 1.0.4 (idx_firmwares_mother_type partial unique
--          — thứ tự sống còn, pattern 129).
--
--          devices.firmware_id của 5 board 'sensor' KHÔNG gắn: phiên bản
--          thực đang flash chưa xác định được (heartbeat fw chưa được thu
--              từ trước 08/12) — registry chỉ nhận bản xác định được.
--
--          Run: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/130_sensor_firmware_ota.sql

BEGIN;

-- ── sensor: dòng lịch sử 1.0.3 (không có file — bản sketch trước audit) ──
INSERT INTO firmwares (device_type_code, version, filename, changelog, is_latest)
VALUES ('sensor', '1.0.3', 'esp32_mother_sensor.ino',
        'Sketch trước audit 07/12 (không còn trong repo — đã lên 1.0.4). '
        || 'KHÔNG có binary: các board đang chạy là bản flash USB tay, '
        || 'version thực chưa xác minh từng máy. Ghi để history có mốc.',
        FALSE)
ON CONFLICT (device_type_code, version) DO UPDATE SET
    changelog = EXCLUDED.changelog;

-- Trigger ép row đầu (1.0.3) thành mother+latest — demote trước khi promote.
UPDATE firmwares SET is_mother = FALSE, is_latest = FALSE
 WHERE device_type_code = 'sensor' AND version = '1.0.3';

-- ── sensor 1.0.4: audit hardening + binary OTA ───────────────────────────
INSERT INTO firmwares (device_type_code, version, filename, file_size, checksum,
                       changelog, is_latest)
VALUES ('sensor', '1.0.4', 'sensor_1.0.4_esp32_mother_sensor.ino.bin',
        999712,
        '45b3d068f6031a98c4fa1885b518704c1926d0cc950002c6ee308a709144e176',
        'Audit 07/12: setBufferSize(512) (heartbeat ~230-260B tràn im lặng), '
        || 'esp_task_wdt_reconfigure (init là no-op Core 3.x), cờ sensor_ok + '
        || 'sht4_fail_count chống SHT40 đóng băng, publish return checked. '
        || '08/12: OTA handler chấp nhận URL tương đối. Build 08/12, OTA esp-41399.',
        TRUE)
ON CONFLICT (device_type_code, version) DO UPDATE SET
    filename = EXCLUDED.filename,
    file_size = EXCLUDED.file_size,
    checksum = EXCLUDED.checksum,
    changelog = EXCLUDED.changelog,
    is_latest = TRUE;

-- Demote-then-promote (partial unique idx_firmwares_mother_type).
UPDATE firmwares SET is_mother = FALSE
 WHERE device_type_code = 'sensor' AND version = '1.0.3' AND is_mother;
UPDATE firmwares SET is_mother = TRUE
 WHERE device_type_code = 'sensor' AND version = '1.0.4';

-- ── brooder 2.1.0: gắn binary thật vào row đã có từ 129 ─────────────────
UPDATE firmwares
   SET filename = 'brooder_2.1.0_esp32_brooder.ino.bin',
       file_size = 946048,
       checksum = '23e06dc5f33bbc2f86951b40b0b509d8d6630cf2fcd67a47f9b9818b8791a1c1'
 WHERE device_type_code = 'brooder' AND version = '2.1.0';

DO $$ BEGIN
    RAISE NOTICE '=== Script 130: sensor registry + OTA binaries ===';
    RAISE NOTICE 'sensor: rows=% mother=% ; brooder 2.1.0 file=%',
        (SELECT count(*) FROM firmwares WHERE device_type_code='sensor'),
        (SELECT version FROM firmwares WHERE device_type_code='sensor' AND is_mother),
        (SELECT filename FROM firmwares WHERE device_type_code='brooder' AND version='2.1.0');
END $$;

COMMIT;
