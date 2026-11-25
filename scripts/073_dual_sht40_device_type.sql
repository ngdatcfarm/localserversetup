-- 073_dual_sht40_device_type.sql
-- Date: 2026-09-19
-- Purpose: Add a new device type 'dual_sht40' for the dedicated dual-SHT40
--          sensor node (no MQ gas sensors, no relays). This type is shown
--          in the device-type dropdown on /devices ("Loại phần cứng").
--
-- Why a new type (not just reuse 'sensor'):
--   - Distinct hardware class — firmware is dedicated (esp32_dual_sht40)
--   - No MQ gas sensors → cannot be MQ-tared (UI hides Tare button)
--   - Multi-sub-sensor reports (sensor/a, sensor/b) → special zone-attach UI
--   - Future firmware variants can reuse the same code (e.g. 3x SHT40 nodes)
--
-- Idempotent: INSERT with ON CONFLICT.

BEGIN;

INSERT INTO device_types (code, name, channel_count, description)
VALUES (
    'dual_sht40',
    'Dual SHT40 (2 cảm biến)',
    0,
    'ESP32 với 2 SHT40 nhiệt/ẩm (sensor/a + sensor/b) — không có MQ gas'
)
ON CONFLICT (code) DO NOTHING;

-- Also update the canonical list in init_db.sql (comment only — comments
-- don't run, this is documentation for the next schema rebuild):
--   ('dual_sht40', 'Dual SHT40 (2 cảm biến)', 0,
--    'ESP32 với 2 SHT40 nhiệt/ẩm — không có MQ gas'),

DO $$
DECLARE new_id INTEGER;
BEGIN
    SELECT id INTO new_id FROM device_types WHERE code = 'dual_sht40';
    RAISE NOTICE '=== Script 073: device_types.dual_sht40 ready (id=%) ===', new_id;
END $$;

COMMIT;
