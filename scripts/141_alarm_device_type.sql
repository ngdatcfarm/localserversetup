-- 141_alarm_device_type.sql
-- Date: 2026-12-18
-- Purpose: đăng ký device type MỚI "Cảnh báo" (code: alarm).
--
--          Thiết bị = watchdog dead-man chạy pin/UPS:
--            - ESP32 tự HTTP GET {SERVER_URL}/health mỗi 30s.
--            - Không xác nhận được server healthy liên tục > 5 phút
--              (mất điện / app crash / box reboot / treo) → cấp điện
--              chân relay → relay trung gian đóng → CÒI HÚ.
--            - Server healthy trở lại → ngắt relay → còi tắt.
--            - Nhận lệnh MQTT mute (im lặng N giây, chống hú oan khi bảo
--              trì chủ đích) và test (hú 3s kiểm tra dây/relay/còi).
--            - Heartbeat + LWT theo khuôn bat_relay_8ch → board tự chết /
--              hết pin backup thì server (còn sống) thấy offline.
--
--          KHÔNG tạo firmwares row ở đây (chưa compile bin). Nguồn .ino
--          nằm ở firmware/esp32_alarm/; đăng ký OTA/bin + mother promote
--          làm bước sau khi build bằng arduino-cli (new_device_checklist A7).
--          DO NOTHING: type đã tồn tại = ai đó đã cấu hình, đừng đè.
--
--          Chạy: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/141_alarm_device_type.sql

BEGIN;

INSERT INTO device_types (code, name, channel_count, total_channels, relay_count,
                          description, mother_firmware_folder, is_active)
VALUES ('alarm', 'Cảnh báo', 1, 1, 1,
        'Watchdog dead-man chạy pin: tự check /health của server, >5 phút không healthy thì kích relay hú còi. Nhận lệnh mute/test. Fork skeleton bat_relay_8ch.',
        'esp32_alarm', TRUE)
ON CONFLICT (code) DO NOTHING;

DO $$ BEGIN
    RAISE NOTICE '=== Script 141: alarm (Cảnh báo) ===';
    RAISE NOTICE 'type_id=%', (SELECT id FROM device_types WHERE code='alarm');
END $$;

COMMIT;
