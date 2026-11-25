-- 114_pwr_receiver_mother_firmware.sql
-- Date: 2026-11-21
-- Purpose: Seed the "mother firmware" row for device_type 'pwr_receiver'
--          (type registered by migration 113) so the firmware service can:
--            (a) generate_child_firmware(device) — returns customized .ino
--                source per unit (DEVICE_CODE → PWR-RX01, PWR-RX02...) via
--                _get_source_file mapping in src/iot/firmware_service.py
--                (added in the same change: pwr_receiver → esp32_pwr_receiver).
--            (b) get_default_firmware('pwr_receiver') — row for the
--                /firmware UI display.
--
-- NOTE: this node is NOT MQTT-managed — no OTA. The .bin upload path
--       still works for version tracking; flashing is manual (USB).
--
-- The mother source is firmware/esp32_pwr_receiver/esp32_pwr_receiver.ino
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
     WHERE device_type_code = 'pwr_receiver'
       AND is_mother = TRUE;
END $$;

INSERT INTO firmwares (
    device_type_code, version, filename, file_size, checksum,
    changelog, is_latest, is_mother, created_at
)
SELECT
    'pwr_receiver',
    '1.0.0',
    'esp32_pwr_receiver_v1.0.0.bin',
    0,                                  -- placeholder; real size after compile
    NULL,                               -- placeholder; real sha256 after upload
    'Initial release: WiFi/UDP standalone alarm receiver for pwr_watchdog TX. '
    || 'Multi-monitor table (8), token filter, (DEV,SEQ) dedup, seq-reset '
    || 'reboot resync, HB-mask source of truth (self-heal dropped events), '
    || 'dead-man silence >30s, boot grace 30s, WiFi-loss >30s local alarm + '
    || 'non-blocking reconnect, setSleep(false), buzzer LATCH until button '
    || '(release = silence, hold 3s = test), CH_LOST beep 400/400ms vs DEAD '
    || 'continuous, WDT 30s. Not MQTT-managed — flash manual via USB.',
    TRUE,                               -- is_latest
    TRUE,                               -- is_mother (canonical / default)
    NOW()
WHERE NOT EXISTS (
    SELECT 1 FROM firmwares
    WHERE device_type_code = 'pwr_receiver' AND version = '1.0.0'
);

DO $$
DECLARE new_id INTEGER;
BEGIN
    SELECT id INTO new_id FROM firmwares
     WHERE device_type_code = 'pwr_receiver' AND version = '1.0.0';
    RAISE NOTICE '=== Script 114: pwr_receiver mother firmware row seeded '
                 '(id=%, source=firmware/esp32_pwr_receiver/esp32_pwr_receiver.ino). '
                 'No OTA for this type — flash manual via USB ===',
                 new_id;
END $$;

COMMIT;
