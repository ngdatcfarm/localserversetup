-- 072_dual_sensor_zones.sql
-- Date: 2026-09-19
-- Purpose: Allow a single ESP32 device to carry multiple SHT40 sub-sensors
--          (e.g. floor vs ceiling) and let admins attach one specific
--          sub-sensor to a brooder zone as the reference temperature.
--
--          Adds `sub_sensor` column ('a' / 'b') to:
--            - brooder_zone_sensors (junction)
--            - sensor_latest        (snapshot)
--
--          We DO NOT add sub_sensor to sensor_data (hypertable) — that would
--          force re-partitioning. Historical graphs stay at (device_id,
--          sensor_type); per-sub-sensor history is out of scope for now.
--
-- Idempotent: all DDL guarded with information_schema lookups. Re-running
-- the migration is a no-op.
--
-- Run via: python run_all_new_migrations.py (added to SCRIPTS list).

BEGIN;

-- ─────────────────────────────────────────────────────────
-- 1. brooder_zone_sensors: add sub_sensor column
-- ─────────────────────────────────────────────────────────
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'brooder_zone_sensors'
          AND column_name = 'sub_sensor'
    ) THEN
        ALTER TABLE brooder_zone_sensors
            ADD COLUMN sub_sensor VARCHAR(8) NOT NULL DEFAULT 'a'
            CHECK (sub_sensor IN ('a', 'b'));
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────
-- 2. Drop old unique constraint, add new one with sub_sensor
-- ─────────────────────────────────────────────────────────
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_brooder_sensor') THEN
        ALTER TABLE brooder_zone_sensors DROP CONSTRAINT uq_brooder_sensor;
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'uq_brooder_sensor_subsensor'
    ) THEN
        ALTER TABLE brooder_zone_sensors
            ADD CONSTRAINT uq_brooder_sensor_subsensor
            UNIQUE (zone_id, sensor_device_code, sub_sensor);
    END IF;
END $$;

-- Legacy per-brooder attach used a different unique name. Drop it if it
-- exists so the new constraint is the only one in play.
DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'uq_brooder_node_sensor'
    ) THEN
        ALTER TABLE brooder_zone_sensors DROP CONSTRAINT uq_brooder_node_sensor;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_bzs_subsensor
    ON brooder_zone_sensors (zone_id, sensor_device_code, sub_sensor);

-- ─────────────────────────────────────────────────────────
-- 3. sensor_latest: add sub_sensor column (defensive — schema unknown to migrations)
-- ─────────────────────────────────────────────────────────
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'sensor_latest') THEN
        IF NOT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'sensor_latest'
              AND column_name = 'sub_sensor'
        ) THEN
            ALTER TABLE sensor_latest
                ADD COLUMN sub_sensor VARCHAR(8) NOT NULL DEFAULT 'a'
                CHECK (sub_sensor IN ('a', 'b'));
        END IF;
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────
-- 4. sensor_latest: extend unique constraint to include sub_sensor
--    We only drop a constraint we know about — never guess at constraint names.
-- ─────────────────────────────────────────────────────────
DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'sensor_latest_device_type_key'
          AND conrelid = 'sensor_latest'::regclass
    ) THEN
        ALTER TABLE sensor_latest DROP CONSTRAINT sensor_latest_device_type_key;
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'sensor_latest_device_type_sub_key'
    ) THEN
        ALTER TABLE sensor_latest
            ADD CONSTRAINT sensor_latest_device_type_sub_key
            UNIQUE (device_id, sensor_type, sub_sensor);
    END IF;
END $$;

-- ─────────────────────────────────────────────────────────
-- 5. Operator-facing notice (count of multi-sub-sensor devices)
-- ─────────────────────────────────────────────────────────
DO $$
DECLARE multi_count INTEGER;
BEGIN
    SELECT COUNT(*) INTO multi_count
    FROM (
        SELECT device_id
        FROM sensor_latest
        WHERE sub_sensor IN ('a', 'b')
        GROUP BY device_id
        HAVING COUNT(DISTINCT sub_sensor) > 1
    ) m;
    IF multi_count > 0 THEN
        RAISE NOTICE 'Script 072: % devices now have multi-sub_sensor rows in sensor_latest. '
                     'Zone blends use brooder_zone_sensors.sub_sensor to disambiguate.', multi_count;
    ELSE
        RAISE NOTICE 'Script 072: sub_sensor column added. No multi-sub-sensor devices detected yet.';
    END IF;
END $$;

COMMIT;
