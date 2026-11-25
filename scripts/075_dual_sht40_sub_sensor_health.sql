-- 075_dual_sht40_sub_sensor_health.sql
-- Date: 2026-09-19
-- Purpose: Persist the dual-SHT40 firmware's per-sub-sensor health signal so
--          the server can:
--            (a) Render a degradation badge on the devices page when one
--                sub-sensor is DEGRADED (3-9 consecutive fails) or BAD
--                (10+ consecutive fails, publishing stopped).
--            (b) Trigger an alert via alert_service when a sub-sensor has
--                been BAD for > 1 hour — the zone-reference sub-sensor
--                going dark is a real brooder risk, not just a noisy warning.
--
-- The dual-SHT40 firmware (firmware/esp32_dual_sht40/esp32_dual_sht40.ino
-- v1.0.0) publishes these fields in every heartbeat (60s cadence):
--
--   {
--     "device_code": "dual-001",
--     "device_type": "dual_sht40",
--     "sub_sensors_present": 3,            -- bitmask 0b01=A 0b10=B → 3 = both
--     "sub_sensor_health": {"a": "GOOD", "b": "DEGRADED"},
--     "sub_sensor_total_fails": {"a": 0, "b": 7}
--   }
--
-- Storage strategy:
--   - sub_sensor_health JSONB : the raw {"a": ..., "b": ...} object (audit trail)
--   - sub_sensor_a_state VARCHAR(16) : normalised state for indexed queries
--   - sub_sensor_b_state VARCHAR(16) : same
--   - sub_sensor_a_bad_since TIMESTAMPTZ : NULL when not BAD; set on BAD
--                                          transition; cleared on GOOD/DEGRADED.
--                                          Powers the > 1h alert rule.
--   - sub_sensor_a_fails BIGINT : cumulative fail count (matches firmware)
--   - sub_sensor_b_fails BIGINT : same
--   - sub_sensors_present SMALLINT : bitmask (0=none, 1=A only, 2=B only, 3=both)
--
-- All columns DEFAULT to safe values so non-dual_sht40 devices stay unaffected:
--   - state columns default to 'UNKNOWN' (no badge shown)
--   - bad_since defaults to NULL (no alert fires)
--   - present defaults to 0 (no sub-sensors)
--   - fails defaults to 0
--
-- Idempotent: information_schema guards + IF NOT EXISTS on column adds.
--
-- Run via: python run_all_new_migrations.py (added to SCRIPTS list).

BEGIN;

-- ─────────────────────────────────────────────────────
-- 1. Add columns (defensive: information_schema guards)
-- ─────────────────────────────────────────────────────

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'devices' AND column_name = 'sub_sensor_health'
    ) THEN
        ALTER TABLE devices ADD COLUMN sub_sensor_health JSONB DEFAULT NULL;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'devices' AND column_name = 'sub_sensors_present'
    ) THEN
        ALTER TABLE devices ADD COLUMN sub_sensors_present SMALLINT NOT NULL DEFAULT 0;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'devices' AND column_name = 'sub_sensor_a_state'
    ) THEN
        ALTER TABLE devices ADD COLUMN sub_sensor_a_state VARCHAR(16) NOT NULL DEFAULT 'UNKNOWN';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'devices' AND column_name = 'sub_sensor_b_state'
    ) THEN
        ALTER TABLE devices ADD COLUMN sub_sensor_b_state VARCHAR(16) NOT NULL DEFAULT 'UNKNOWN';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'devices' AND column_name = 'sub_sensor_a_bad_since'
    ) THEN
        ALTER TABLE devices ADD COLUMN sub_sensor_a_bad_since TIMESTAMPTZ DEFAULT NULL;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'devices' AND column_name = 'sub_sensor_b_bad_since'
    ) THEN
        ALTER TABLE devices ADD COLUMN sub_sensor_b_bad_since TIMESTAMPTZ DEFAULT NULL;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'devices' AND column_name = 'sub_sensor_a_fails'
    ) THEN
        ALTER TABLE devices ADD COLUMN sub_sensor_a_fails BIGINT NOT NULL DEFAULT 0;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'devices' AND column_name = 'sub_sensor_b_fails'
    ) THEN
        ALTER TABLE devices ADD COLUMN sub_sensor_b_fails BIGINT NOT NULL DEFAULT 0;
    END IF;
END $$;

-- ─────────────────────────────────────────────────────
-- 2. CHECK constraints on state columns
-- ─────────────────────────────────────────────────────

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'devices_sub_sensor_a_state_chk'
    ) THEN
        ALTER TABLE devices
            ADD CONSTRAINT devices_sub_sensor_a_state_chk
            CHECK (sub_sensor_a_state IN ('UNKNOWN', 'GOOD', 'DEGRADED', 'BAD'));
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'devices_sub_sensor_b_state_chk'
    ) THEN
        ALTER TABLE devices
            ADD CONSTRAINT devices_sub_sensor_b_state_chk
            CHECK (sub_sensor_b_state IN ('UNKNOWN', 'GOOD', 'DEGRADED', 'BAD'));
    END IF;
END $$;

-- ─────────────────────────────────────────────────────
-- 3. Index for the > 1h alert rule: find BAD devices quickly
-- ─────────────────────────────────────────────────────

CREATE INDEX IF NOT EXISTS idx_devices_sub_sensor_bad_a
    ON devices (sub_sensor_a_bad_since)
    WHERE sub_sensor_a_bad_since IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_devices_sub_sensor_bad_b
    ON devices (sub_sensor_b_bad_since)
    WHERE sub_sensor_b_bad_since IS NOT NULL;

-- ─────────────────────────────────────────────────────
-- 4. Notice: confirm migration + count affected rows
-- ─────────────────────────────────────────────────────

DO $$
DECLARE
    n_dual_sht40 INTEGER;
    n_health_populated INTEGER;
BEGIN
    SELECT COUNT(*) INTO n_dual_sht40
    FROM devices d
    JOIN device_types dt ON d.device_type_id = dt.id
    WHERE dt.code = 'dual_sht40';

    SELECT COUNT(*) INTO n_health_populated
    FROM devices
    WHERE sub_sensor_health IS NOT NULL;

    RAISE NOTICE '=== Script 075: dual_sht40 sub-sensor health columns added. '
                 '% dual_sht40 devices exist; % already have health data from heartbeats. '
                 'Alert rule fires when sub_sensor_x_state=BAD for > 1h. ===',
                 n_dual_sht40, n_health_populated;
END $$;

COMMIT;