-- Migration 086: dedup sensor_data via BEFORE INSERT trigger
--
-- Problem: dual_sht76 firmware occasionally delivers the same MQTT message
-- twice (per observation on 2026-09-26, ~17% dup rate across all 7 devices,
-- firmware 1.0.0/1.0.1). Each duplicate lands a 2nd row in sensor_data with
-- identical (device_id, time, sensor_type) and identical value.
--
-- Solution: BEFORE INSERT trigger that returns NULL if a row with same
-- (device_id, time, sensor_type) already exists. Effectively dedups at INSERT
-- time without requiring the row to land first.
--
-- Why trigger and not UNIQUE INDEX:
--   * sensor_data is a TimescaleDB hypertable — UNIQUE INDEX requires deduping
--     ALL existing chunks (some old chunks from June/July 2026 still have
--     historical mq135_raw dups on device_id=16).
--   * The trigger handles future INSERTs cheaply, no cleanup needed.
--   * Old chunks age out via the existing retention policy.
--   * If/when we clean old chunks in a future maintenance window, we can
--     replace this trigger with CREATE UNIQUE INDEX for faster INSERTs.
--
-- Trade-off: every INSERT now does a SELECT EXISTS — small overhead vs UNIQUE
-- INDEX, but acceptable given our ~50 INSERTs/min/device rate.

CREATE OR REPLACE FUNCTION dedup_sensor_data_insert() RETURNS trigger AS $func$
BEGIN
    -- Skip if a row with same (device_id, time, sensor_type) already exists.
    -- The sensor_data hypertable has no sub_sensor column (per migration 072
    -- dual_sht40 design), so two readings from different sub-sensors at the
    -- same instant would conflict. In practice dual_sht40 firmware reads
    -- sub_a then sub_b with 100-200ms gap, so EXACT (time, sensor_type)
    -- collision only happens on duplicate MQTT delivery — which is what we
    -- want to drop.
    IF EXISTS (
        SELECT 1 FROM sensor_data
        WHERE device_id = NEW.device_id
          AND time = NEW.time
          AND sensor_type = NEW.sensor_type
    ) THEN
        RETURN NULL;
    END IF;
    RETURN NEW;
END;
$func$ LANGUAGE plpgsql;

-- Drop existing trigger if present (idempotent)
DROP TRIGGER IF EXISTS sensor_data_dedup_trigger ON sensor_data;

CREATE TRIGGER sensor_data_dedup_trigger
    BEFORE INSERT ON sensor_data
    FOR EACH ROW EXECUTE FUNCTION dedup_sensor_data_insert();

-- Verification query (run manually):
-- SELECT tgname FROM pg_trigger WHERE tgrelid='sensor_data'::regclass;
-- Expected: sensor_data_dedup_trigger + sensor_latest_trigger