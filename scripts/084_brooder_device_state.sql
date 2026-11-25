-- 084_brooder_device_state.sql
-- Date: 2026-09-24
-- Purpose: Add device-state telemetry columns to `devices` so the server has
--          visibility into ESP32 internal health without parsing logs.
--
-- Triggered by firmware v1.4.6 (esp32_brooder/esp32_brooder.ino) which
-- publishes a heartbeat payload extended with these counters and publishes
-- a separate `cfarm/{code}/diagnostic` topic for state-transition events.
--
-- Columns added (all safe for non-brooder devices — they default to NULL/0
-- and never trigger writes from existing firmware):
--
--   reset_reason           VARCHAR(32)   -- esp_reset_reason() string at last boot
--   boot_count             BIGINT        -- cumulative, persisted in RTC_NOINIT_ATTR
--   wdt_reset_count        BIGINT        -- ESP_RST_TASK_WDT / ESP_RST_WDT
--   brownout_count         BIGINT        -- ESP_RST_BROWNOUT
--   panic_count            BIGINT        -- ESP_RST_PANIC / ESP_RST_INT_WDT
--   max_uptime_s           BIGINT        -- longest uptime observed (reset on WDT)
--   i2c_error_count        BIGINT        -- cumulative SHT40 read failures
--   i2c_recovery_count     BIGINT        -- cumulative bus-recovery attempts
--   wifi_disconnect_count  BIGINT        -- cumulative WiFi drops
--   mqtt_disconnect_count  BIGINT        -- cumulative MQTT broker disconnects
--   sensor_state           VARCHAR(32)   -- "ok"|"unresponsive"|"recovered"|"latched_dead"
--   heap_min               BIGINT        -- minimum free heap observed (bytes)
--   last_diagnostic_at     TIMESTAMPTZ   -- timestamp of last /diagnostic event
--   last_diagnostic_event  JSONB         -- full payload of last diagnostic event
--
-- Why `last_diagnostic_event` is JSONB (not normalised columns): the
-- /diagnostic event_type and details vary per firmware ("boot", "sensor_state_change",
-- "i2c_recovery", "mode_transition", "heap_low"). Storing the full payload
-- preserves the audit trail without locking the schema to v1.4.6's set.
--
-- Idempotent: ADD COLUMN IF NOT EXISTS (PostgreSQL 9.6+).
--
-- Run via: python run_all_new_migrations.py (added to SCRIPTS list).

BEGIN;

-- ─────────────────────────────────────────────────────
-- 1. Add columns (idempotent — ADD COLUMN IF NOT EXISTS)
-- ─────────────────────────────────────────────────────

ALTER TABLE devices
    ADD COLUMN IF NOT EXISTS reset_reason           VARCHAR(32),
    ADD COLUMN IF NOT EXISTS boot_count             BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS wdt_reset_count        BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS brownout_count         BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS panic_count            BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS max_uptime_s           BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS i2c_error_count        BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS i2c_recovery_count     BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS wifi_disconnect_count  BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS mqtt_disconnect_count  BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS sensor_state           VARCHAR(32),
    ADD COLUMN IF NOT EXISTS heap_min               BIGINT,
    ADD COLUMN IF NOT EXISTS last_diagnostic_at     TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_diagnostic_event  JSONB;

-- ─────────────────────────────────────────────────────
-- 2. CHECK constraint on sensor_state (defensive against bad firmware payloads)
-- ─────────────────────────────────────────────────────

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'devices_sensor_state_chk'
    ) THEN
        ALTER TABLE devices
            ADD CONSTRAINT devices_sensor_state_chk
            CHECK (sensor_state IS NULL OR sensor_state IN
                   ('ok', 'unresponsive', 'recovered', 'latched_dead', 'unknown'));
    END IF;
END $$;

-- ─────────────────────────────────────────────────────
-- 3. CHECK constraint on reset_reason (free-form strings from firmware)
-- ─────────────────────────────────────────────────────

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'devices_reset_reason_chk'
    ) THEN
        ALTER TABLE devices
            ADD CONSTRAINT devices_reset_reason_chk
            CHECK (reset_reason IS NULL OR length(reset_reason) <= 32);
    END IF;
END $$;

-- ─────────────────────────────────────────────────────
-- 4. Index for the abnormal-reset-reason sweep
--    Future alert rule: surface devices that booted with WDT/brownout/panic
-- ─────────────────────────────────────────────────────

CREATE INDEX IF NOT EXISTS idx_devices_abnormal_reset
    ON devices (reset_reason)
    WHERE reset_reason IS NOT NULL
      AND reset_reason NOT IN ('power_on', 'external', 'software');

CREATE INDEX IF NOT EXISTS idx_devices_last_diagnostic_at
    ON devices (last_diagnostic_at DESC)
    WHERE last_diagnostic_at IS NOT NULL;

-- ─────────────────────────────────────────────────────
-- 5. Notice: confirm migration + report
-- ─────────────────────────────────────────────────────

DO $$
DECLARE
    n_devices       INTEGER;
    n_with_diag     INTEGER;
    n_abnormal_boot INTEGER;
BEGIN
    SELECT COUNT(*) INTO n_devices FROM devices;
    SELECT COUNT(*) INTO n_with_diag FROM devices WHERE last_diagnostic_at IS NOT NULL;
    SELECT COUNT(*) INTO n_abnormal_boot
      FROM devices
     WHERE reset_reason IS NOT NULL
       AND reset_reason NOT IN ('power_on', 'external', 'software');

    RAISE NOTICE '=== Script 084: device-state columns added. '
                 '% devices total; % have diagnostic events; % booted abnormally '
                 '(reset_reason != power_on/external/software). '
                 'Awaiting v1.4.6 heartbeats from brooder nodes. ===',
                 n_devices, n_with_diag, n_abnormal_boot;
END $$;

COMMIT;
