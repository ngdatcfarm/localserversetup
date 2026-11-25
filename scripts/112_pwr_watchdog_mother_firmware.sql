-- 112_pwr_watchdog_mother_firmware.sql
-- Date: 2026-11-16
-- Purpose: Seed the "mother firmware" row for device_type 'pwr_watchdog'
--          (type registered by migration 111) so the firmware service can:
--            (a) generate_child_firmware(device) — returns customized .ino
--                source per unit (DEVICE_CODE → PWR01, PWR02...) via
--                _get_source_file mapping in src/iot/firmware_service.py
--                (added in the same change: pwr_watchdog → esp32_pwr_watchdog).
--            (b) get_default_firmware('pwr_watchdog') — row for the
--                /firmware UI display.
--
-- NOTE: this node is NOT MQTT-managed — no OTA. The .bin upload path
--       still works for version tracking; flashing is manual (USB).
--
-- The mother source is firmware/esp32_pwr_watchdog/esp32_pwr_watchdog.ino
-- (version 1.0.0 — see FIRMWARE_VERSION in the sketch).
--
-- Placeholder row: file_size=0, checksum=NULL until operator compiles
-- and uploads the .bin via POST /api/firmware/upload (is_mother=True).
--
-- Idempotent: defensive mother demote + INSERT WHERE NOT EXISTS.
-- Partial unique index idx_firmwares_mother_type: only ONE mother per
-- type — the demote below keeps re-runs safe if a real .bin was already
-- uploaded via UI.

BEGIN;

DO $$
BEGIN
    UPDATE firmwares
       SET is_mother = FALSE
     WHERE device_type_code = 'pwr_watchdog'
       AND is_mother = TRUE;
END $$;

INSERT INTO firmwares (
    device_type_code, version, filename, file_size, checksum,
    changelog, is_latest, is_mother, created_at
)
SELECT
    'pwr_watchdog',
    '1.0.0',
    'esp32_pwr_watchdog_v1.0.0.bin',
    0,                                  -- placeholder; real size after compile
    NULL,                               -- placeholder; real sha256 after upload
    'Initial release: W5500 LAN/UDP 4-channel 24V power-loss monitor. '
    || 'ETH.begin core 3.x fix (SPI2_HOST + explicit pins), LOST x3 repeat '
    || '(same SEQ), publish return check + log, full-state resend on link-up, '
    || 'MAC set via ioctl, WDT 30s. Standalone — not MQTT-managed.',
    TRUE,                               -- is_latest
    TRUE,                               -- is_mother (canonical / default)
    NOW()
WHERE NOT EXISTS (
    SELECT 1 FROM firmwares
    WHERE device_type_code = 'pwr_watchdog' AND version = '1.0.0'
);

DO $$
DECLARE new_id INTEGER;
BEGIN
    SELECT id INTO new_id FROM firmwares
     WHERE device_type_code = 'pwr_watchdog' AND version = '1.0.0';
    RAISE NOTICE '=== Script 112: pwr_watchdog mother firmware row seeded '
                 '(id=%, source=firmware/esp32_pwr_watchdog/esp32_pwr_watchdog.ino). '
                 'No OTA for this type — flash manual via USB ===',
                 new_id;
END $$;

COMMIT;
