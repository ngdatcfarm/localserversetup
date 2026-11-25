-- 115_pwr_watchdog_firmware_101.sql
-- Date: 2026-11-21
-- Purpose: Bump mother firmware row for 'pwr_watchdog' 1.0.0 -> 1.0.1.
--          Source: firmware/esp32_pwr_watchdog/esp32_pwr_watchdog.ino v1.0.1
--          (compiled PASS on core 3.3.8: flash 999,834 B / RAM 49,484 B).
--
-- v1.0.1 changes:
--   * LOST-repeat queue is now a ring buffer (8 slots) — 4 channels
--     losing power simultaneously no longer overwrite each other's
--     repeats (v1.0.0 had 2 slots shared across all channels).
--   * Network init follows core 3.x order: Network.onEvent BEFORE
--     ETH.begin; hostname + MAC set inside ARDUINO_EVENT_ETH_START
--     (v1.0.0 set hostname AFTER begin — never reached DHCP discover).
--   * Static-IP fallback: if ETH_GOT_IP yields != 192.168.1.189,
--     re-apply ETH.config (max 2 tries) — covers cores that ignore
--     pre-begin config.
--   * Logs real MAC + IP at ETH_START/CONNECTED/GOT_IP/LINK_UP for
--     router DHCP-reservation lookup.
--   * DEVICE_CODE = esp32-8962 (matches devices row, id=76).
--
-- NOTE: NOT MQTT-managed — no OTA; flashing is manual (USB).
--       devices.firmware_id for esp32-8962 stays on the old row until
--       operator confirms the 1.0.1 flash on hardware (UPDATE at bottom,
--       commented — run after confirmed flash).
--
-- Idempotent: defensive mother demote + INSERT WHERE NOT EXISTS
-- (partial unique idx_firmwares_mother_type: one mother per type —
-- demote first or re-run fails on a non-virgin DB).

BEGIN;

DO $$
BEGIN
    UPDATE firmwares
       SET is_mother = FALSE
     WHERE device_type_code = 'pwr_watchdog'
       AND is_mother = TRUE;

    -- also demote is_latest so /firmware/latest returns 1.0.1 only
    UPDATE firmwares
       SET is_latest = FALSE
     WHERE device_type_code = 'pwr_watchdog'
       AND is_latest = TRUE;
END $$;

INSERT INTO firmwares (
    device_type_code, version, filename, file_size, checksum,
    changelog, is_latest, is_mother, created_at
)
SELECT
    'pwr_watchdog',
    '1.0.1',
    'esp32_pwr_watchdog_v1.0.1.bin',
    0,                                  -- placeholder; real size after compile/upload
    NULL,                               -- placeholder; real sha256 after upload
    'Ring-buffer repeat queue (8 slots) — multi-channel LOST no longer '
    || 'overwrites pending repeats. Core 3.x init order: onEvent before '
    || 'ETH.begin; hostname+MAC in ETH_START (v1.0.0 hostname never made '
    || 'it into DHCP discover). Static-IP fallback re-applies ETH.config '
    || 'at ETH_GOT_IP (max 2x). Logs real MAC/IP at every net milestone '
    || 'for router reservation. DEVICE_CODE esp32-8962. Not MQTT-managed '
    || '— flash manual via USB.',
    TRUE,                               -- is_latest
    TRUE,                               -- is_mother (canonical / default)
    NOW()
WHERE NOT EXISTS (
    SELECT 1 FROM firmwares
    WHERE device_type_code = 'pwr_watchdog' AND version = '1.0.1'
);

DO $$
DECLARE new_id INTEGER;
BEGIN
    SELECT id INTO new_id FROM firmwares
     WHERE device_type_code = 'pwr_watchdog' AND version = '1.0.1';

    -- re-assert latest/mother on 1.0.1 (idempotent re-run after demotes above)
    UPDATE firmwares
       SET is_latest = TRUE, is_mother = TRUE
     WHERE id = new_id;
    RAISE NOTICE '=== Script 115: pwr_watchdog mother firmware bumped to '
                 '1.0.1 (id=%, source=firmware/esp32_pwr_watchdog/esp32_pwr_watchdog.ino). '
                 'Run the commented devices.firmware_id UPDATE only AFTER '
                 'confirmed flash on hardware ===', new_id;
END $$;

COMMIT;

-- AFTER operator confirms the 1.0.1 flash on esp32-8962:
-- UPDATE devices SET firmware_id = (
--     SELECT id FROM firmwares
--      WHERE device_type_code = 'pwr_watchdog' AND version = '1.0.1')
--  WHERE device_code = 'esp32-8962';
