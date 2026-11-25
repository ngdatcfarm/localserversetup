-- 111_pwr_watchdog_device_type.sql
-- Date: 2026-11-16
-- Purpose: Add device type 'pwr_watchdog' — ESP32 + W5500 Ethernet node
--          giám sát mất điện 4 đường 24V qua opto, báo UDP về receiver
--          độc lập (192.168.1.188:8123). Hiện trong danh mục "Danh mục
--          phân loại ESP-Nodes" trên /devices.
--
-- Why a new type (not reuse 'sensor' / 'mixed'):
--   - KHÔNG thuộc MQTT/local server điều khiển — pure inventory.
--     Device này không publish heartbeat về broker; server không bao giờ
--     thấy nó online. Đăng ký type để nắm được đã chế tạo những gì.
--   - Hardware riêng: W5500 SPI (18/19/23, CS=5, INT=4, RST=27),
--     4 opto 3.6-30VDC (GPIO 32/33/25/26, LOW = có điện).
--   - Nguồn backup 1-2h; heartbeat 10s + debounce 50ms phía firmware.
--
-- Idempotent: INSERT with ON CONFLICT.

BEGIN;

INSERT INTO device_types (code, name, channel_count, description)
VALUES (
    'pwr_watchdog',
    'Power Watchdog (giám sát mất điện 24V)',
    4,
    'ESP32 38P + W5500 Ethernet (SPI 18/19/23, CS=5, INT=4, RST=27). 4 kênh opto 3.6-30VDC vào GPIO 32/33/25/26 (LOW=có điện). UDP port 8123 tới receiver 192.168.1.188; transmitter IP tĩnh 192.168.1.189. Heartbeat 10s, debounce 50ms, token PWRWATCH2026. Nguồn backup sống 1-2h khi mất điện. KHÔNG thuộc MQTT/local server điều khiển — chỉ inventory.'
)
ON CONFLICT (code) DO NOTHING;

DO $$
DECLARE new_id INTEGER;
BEGIN
    SELECT id INTO new_id FROM device_types WHERE code = 'pwr_watchdog';
    RAISE NOTICE '=== Script 111: device_types.pwr_watchdog ready (id=%) ===', new_id;
END $$;

COMMIT;
