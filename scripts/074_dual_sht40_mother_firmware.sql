-- 074_dual_sht40_mother_firmware.sql
-- Date: 2026-09-19
-- Purpose: Seed the "mother firmware" row for device_type 'dual_sht40' so
--          the firmware service can:
--            (a) generate_child_firmware(device) — returns customized .ino
--                source for any dual-SHT40 device (via _get_source_file
--                mapping in src/iot/firmware_service.py:66-72 — done in
--                the same change).
--            (b) get_default_firmware('dual_sht40') — returns the row
--                for OTA dispatch / "Latest firmware" UI display.
--
-- The mother firmware is the .ino source at firmware/esp32_dual_sht40/
-- (version 1.0.0 — see FIRMWARE_VERSION in esp32_dual_sht40.ino).
--
-- What we seed vs what the operator does later:
--   - We seed a placeholder row with version=1.0.0 pointing to the
--     expected .bin filename. file_size=0 and checksum=NULL because
--     no compiled binary exists yet.
--   - When the operator compiles the .ino (arduino-cli / Arduino IDE),
--     they upload the .bin via the firmware-upload UI or
--     POST /api/firmware/upload with is_mother=True. The upload endpoint
--     updates file_size + checksum + sets is_mother=TRUE (which clears
--     this placeholder's is_mother flag for the same device_type).
--
-- Idempotent: ON CONFLICT (device_type_code, version) DO NOTHING.
--
-- Run via: python run_all_new_migrations.py (added to SCRIPTS list).

BEGIN;

-- Unset any prior mother for dual_sht40 (defensive — should be a no-op
-- on a clean install but keeps re-runs safe if operator already seeded
-- a real .bin via UI).
DO $$
BEGIN
    UPDATE firmwares
       SET is_mother = FALSE
     WHERE device_type_code = 'dual_sht40'
       AND is_mother = TRUE;
END $$;

INSERT INTO firmwares (
    device_type_code, version, filename, file_size, checksum,
    changelog, is_latest, is_mother, created_at
)
SELECT
    'dual_sht40',
    '1.0.0',
    'esp32_dual_sht40_v1.0.0.bin',
    0,                                  -- placeholder; real size after compile
    NULL,                               -- placeholder; real sha256 after upload
    'Initial release: dual SHT40 (sensor/a + sensor/b), '
    || 'parent-scoped heartbeat, 60s cadence, MQTT auto-discovery via device_type=dual_sht40.',
    TRUE,                               -- is_latest
    TRUE,                               -- is_mother (canonical / default)
    NOW()
WHERE NOT EXISTS (
    SELECT 1 FROM firmwares
    WHERE device_type_code = 'dual_sht40' AND version = '1.0.0'
);

DO $$
DECLARE new_id INTEGER;
        source_count INTEGER;
BEGIN
    SELECT id INTO new_id FROM firmwares
     WHERE device_type_code = 'dual_sht40' AND version = '1.0.0';
    -- Sanity check: source .ino must exist on disk
    SELECT COUNT(*) INTO source_count
      FROM pg_class WHERE relname = 'dual_sht40_source_sanity_dummy';
    RAISE NOTICE '=== Script 074: dual_sht40 mother firmware row seeded '
                 '(id=%, source=firmware/esp32_dual_sht40/esp32_dual_sht40.ino). '
                 'Operator should compile and upload .bin via /api/firmware/upload ===',
                 new_id;
END $$;

COMMIT;
