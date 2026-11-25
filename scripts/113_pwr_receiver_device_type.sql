-- 113_pwr_receiver_device_type.sql
-- Date: 2026-11-21
-- Purpose: Add device type 'pwr_receiver' — ESP32 WiFi bộ NHẬN báo động
--          mất điện (cặp với pwr_watchdog TX, migration 111/112).
--          Hiện trong danh mục "Danh mục phân loại ESP-Nodes" trên /devices.
--
-- Why a new type (not reuse 'sensor' / 'mixed'):
--   - KHÔNG thuộc MQTT/local server điều khiển — pure inventory.
--     Receiver chạy stand-alone LAN/UDP: server chết / Internet chết vẫn
--     kêu còi. Không publish heartbeat về broker.
--   - Hardware riêng: ESP32 WiFi (KHÔNG W5500), còi 12VDC active qua
--     MOSFET/NPN (GPIO25 → 220Ω → gate, flyback 1N4007, chung GND),
--     nút nhấn GPIO33 (INPUT_PULLUP), LED GPIO2.
--   - IP tĩnh 192.168.1.188 + DHCP reservation; UDP 8123 nhận từ TX .189.
--   - Hợp đồng 4 điều khoản: dead-man im lặng >30s = monitor DEAD (lớp
--     bảo vệ chính), còi LATCH tới khi người bấm nút, phân biệt CH_LOST
--     (bíp 400/400ms) vs DEAD (kêu liên tục), dedup (DEV,SEQ) + SEQ reset
--     = reboot resync. WiFi.setSleep(false) bắt buộc (modem sleep rớt UDP).
--
-- Idempotent: INSERT with ON CONFLICT.

BEGIN;

INSERT INTO device_types (code, name, channel_count, description)
VALUES (
    'pwr_receiver',
    'Power Receiver (bộ nhận báo động mất điện)',
    4,
    'ESP32 38P WiFi (không W5500). Nhận UDP 8123 từ các TX pwr_watchdog (token PWRWATCH2026), IP tĩnh 192.168.1.188 + DHCP reservation, tối đa 8 monitor. Còi 12VDC ACTIVE qua MOSFET/NPN GPIO25 (220Ω gate, 1N4007 flyback, chung GND); nút nhấn GPIO33 INPUT_PULLUP (nhả = tắt còi, giữ 3s = test); LED GPIO2. Dead-man im lặng >30s = monitor DEAD, còi LATCH tới khi bấm nút, CH_LOST bíp 400/400ms vs DEAD liên tục, dedup (DEV,SEQ), SEQ reset = reboot resync, HB mask là nguồn sự thật. WiFi mất >30s tự báo động local. Stand-alone — KHÔNG MQTT, hoạt động khi server/Internet chết. Chỉ inventory.'
)
ON CONFLICT (code) DO NOTHING;

DO $$
DECLARE new_id INTEGER;
BEGIN
    SELECT id INTO new_id FROM device_types WHERE code = 'pwr_receiver';
    RAISE NOTICE '=== Script 113: device_types.pwr_receiver ready (id=%) ===', new_id;
END $$;

COMMIT;
