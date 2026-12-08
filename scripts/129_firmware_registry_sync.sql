-- 129_firmware_registry_sync.sql
-- Date: 2026-12-08
-- Purpose: Đồng bộ bảng `firmwares` với thực tế sketch/hardware (audit 07/12).
--          Registry dừng ở 6 row từ 21/11; từ đó tới nay sketch đã tiến
--          nhiều bản mà không có row nào được thêm — UI/OTA báo version
--          "hư cấu".
--
--          Thêm:
--   brooder 2.0.1      — phiên bản THỰC ĐANG FLASH trên esp32-2588/1168
--                        (firmware/esp32_brooder.ino trước 08/12)
--   brooder 2.1.0      — bản vừa hợp nhất 08/12 (NTP + failsafe 75%/kênh
--                        liên tục + setBufferSize 512); CHƯA flash.
--                        Row đầu của type → trigger trg_firmware_auto_mother
--                        tự set is_mother + is_latest.
--   dual_sht40 1.0.3   — sketch hiện tại (I²C recovery, heartbeat 30s,
--                        WDT 120s); demote 1.0.0 khỏi is_latest.
--   pwr_watchdog 1.0.2 — bản THỰC ĐANG FLASH trên esp32-8962 (memory
--                        22/11); sketch 1.0.3 chưa build/flash → chưa ghi
--                        (registry chỉ nhận bản có xác định được).
--
--          KHÔNG làm ở đây (ghi chú có chủ đích):
--   - mother_sensor 1.0.4 (vá 07/12, chưa flash). Type của nó là 'sensor'
--     CHUNG (MQ135/MQ137 thường) → row firmware 'sensor' đầu tiên sẽ bị
--     trigger biến thành mother của CẢ loại sensor. Đợi khi nào flash
--     + tách device_type riêng hẵng đăng ký.
--   - is_mother của các type đã có mother (dimmer_brain, pwr_watchdog 1.0.1,
--     relay_1CH): không đảo — đổi mother phải demote row cũ TRƯỚC khi insert
--     (idx_firmwares_mother_type là partial unique); chưa có nhu cầu thật.
--
--          Link devices.firmware_id về đúng bản đang chạy thực.
--          Idempotent: ON CONFLICT (device_type_code, version) DO UPDATE.
--          Run: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/129_firmware_registry_sync.sql

BEGIN;

-- ── brooder: chưa từng có row nào ─────────────────────────────────────
INSERT INTO firmwares (device_type_code, version, filename, changelog, is_latest)
VALUES ('brooder', '2.0.1', 'esp32_brooder.ino',
        'Bản đang flash thực tế trên esp32-2588/esp32-1168 (2026-10). '
        || 'Pure actuator: telemetry 2s, cmd_ack, 8-bit DAC, failsafe 60s'
        || ' -> 50%/kênh trong cửa sổ 18:30-07:00 (giờ seed từ server ts). '
        || 'Bimetal 38°C là lớp cơ khí cuối.',
        FALSE)
ON CONFLICT (device_type_code, version) DO UPDATE SET
    filename = EXCLUDED.filename,
    changelog = EXCLUDED.changelog;

INSERT INTO firmwares (device_type_code, version, filename, changelog, is_latest)
VALUES ('brooder', '2.1.0', 'esp32_brooder.ino',
        'Hợp nhất 08/12 từ new_firmware/esp32-brooder.txt (file staged đã xóa). '
        || 'Thay đổi vs 2.0.1: SNTP pool.ntp.org UTC+7 -> cửa sổ failsafe độc '
        || 'lập server (+ seed giờ từ /power.ts, không rõ giờ = coi là đêm); '
        || 'failsafe 50% -> 75%/kênh LIÊN TỤC (2250W/zone, thực nghiệm chuồng '
        || '400m2 day1-3); setBufferSize(512); cảnh báo DEVICE_CODE cứng. '
        || 'CHƯA FLASH — flash khi esp32-2588 thuận tiện (ngoài mùa úm).',
        TRUE)
ON CONFLICT (device_type_code, version) DO UPDATE SET
    filename = EXCLUDED.filename,
    changelog = EXCLUDED.changelog,
    is_latest = TRUE;

-- Trigger trg_firmware_auto_mother ép row ĐẦU của type (2.0.1) thành
-- is_mother + is_latest bất kể giá trị INSERT. Mother đúng của brooder là
-- bản nguồn hiện tại (2.1.0) → demote 2.0.1 TRƯỚC rồi mới promote 2.1.0
-- (idx_firmwares_mother_type là partial unique — thứ tự sống còn).
UPDATE firmwares SET is_mother = FALSE, is_latest = FALSE
 WHERE device_type_code = 'brooder' AND version = '2.0.1';
UPDATE firmwares SET is_mother = TRUE
 WHERE device_type_code = 'brooder' AND version = '2.1.0';

-- ── dual_sht40: 1.0.0 → 1.0.3 ─────────────────────────────────────────
UPDATE firmwares SET is_latest = FALSE
 WHERE device_type_code = 'dual_sht40' AND version = '1.0.0' AND is_latest;

INSERT INTO firmwares (device_type_code, version, filename, changelog, is_latest)
VALUES ('dual_sht40', '1.0.3', 'esp32_dual_sht40.ino',
        'Sketch hiện tại (fw/esp32_dual_sht40, FIRMWARE_VERSION 1.0.3). '
        || 'Sensor a/b 10s, delta 20s, heartbeat 30s, meta 5min retained, '
        || 'WDT 120s + I2C recovery, cmd ping/ota, setBufferSize 512.',
        TRUE)
ON CONFLICT (device_type_code, version) DO UPDATE SET
    filename = EXCLUDED.filename,
    changelog = EXCLUDED.changelog,
    is_latest = TRUE;

-- ── pwr_watchdog: bản flash thật là 1.0.2 ─────────────────────────────
UPDATE firmwares SET is_latest = FALSE
 WHERE device_type_code = 'pwr_watchdog' AND version = '1.0.1' AND is_latest;

INSERT INTO firmwares (device_type_code, version, filename, changelog, is_latest)
VALUES ('pwr_watchdog', '1.0.2', 'esp32_pwr_watchdog_v1.0.2.bin',
        'Bản THỰC ĐANG FLASH trên esp32-8962 (bench LAN 22/11: HB 10s ổn '
        || 'định, LOSTx3@200ms, MAC ioctl WDT-fix). Lưu ý: sketch trong repo '
        || 'đã là 1.0.3 nhưng chưa build/flash + cần bench 24V trước '
        || '(memory pwr-watchdog-status) — chưa đăng ký. bản 1.0.0/1.0.1 '
        || 'chưa từng chạy đúng (dây INT lỏng + MAC ioctl phá RX filter).',
        TRUE)
ON CONFLICT (device_type_code, version) DO UPDATE SET
    changelog = EXCLUDED.changelog,
    is_latest = TRUE;

-- ── devices → firmware_id đúng bản đang chạy ──────────────────────────
UPDATE devices d SET firmware_id = f.id
  FROM firmwares f
 WHERE f.device_type_code = 'brooder' AND f.version = '2.0.1'
   AND d.device_code IN ('esp32-2588', 'esp32-1168');

UPDATE devices d SET firmware_id = f.id
  FROM firmwares f
 WHERE f.device_type_code = 'pwr_watchdog' AND f.version = '1.0.2'
   AND d.device_code = 'esp32-8962';

DO $$ BEGIN
    RAISE NOTICE '=== Script 129: firmwares registry sync ===';
    RAISE NOTICE '129: brooder rows=% (latest %), dual_sht40 latest=%, pwr latest=%',
        (SELECT count(*) FROM firmwares WHERE device_type_code='brooder'),
        (SELECT max(version) FROM firmwares WHERE device_type_code='brooder' AND is_latest),
        (SELECT max(version) FROM firmwares WHERE device_type_code='dual_sht40' AND is_latest),
        (SELECT max(version) FROM firmwares WHERE device_type_code='pwr_watchdog' AND is_latest);
END $$;

COMMIT;
