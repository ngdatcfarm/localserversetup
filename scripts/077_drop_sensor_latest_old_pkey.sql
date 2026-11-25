-- 077_drop_sensor_latest_old_pkey.sql
-- Date: 2026-09-20
-- Purpose: Phase B cleanup — drop sensor_latest_pkey (PRIMARY KEY on
--          (device_id, sensor_type)) which prevents sub-sensor coexistence.
--
-- Context: Migration 072 added sensor_latest_device_type_sub_key as
--   UNIQUE (device_id, sensor_type, sub_sensor)
-- to support dual-SHT40 nodes (one row per sub-sensor). However it forgot
-- to drop the original PRIMARY KEY which is on (device_id, sensor_type)
-- WITHOUT sub_sensor.
--
-- Symptom (pre-fix): only the FIRST sub-sensor to write a (device_id,
-- sensor_type) pair keeps its row. The second sub-sensor's INSERT fails
-- with "duplicate key value violates unique constraint
-- sensor_latest_pkey" — but the failure is swallowed by the broker path,
-- so the symptom is silent (sub B never appears in sensor_latest, sub B
-- never reaches brooder blend, sub B readings are lost).
--
-- Fix: drop the PRIMARY KEY constraint. The UNIQUE constraint on
-- (device_id, sensor_type, sub_sensor) still enforces uniqueness — there
-- just isn't a primary key anymore. We use UNIQUE as the dedupe key
-- everywhere.
--
-- Trade-off: losing the PK means no clustered index. sensor_latest is a
-- tiny snapshot table (one row per device×type×sub) so PK bloat isn't
-- an issue.
--
-- Run via: python run_all_new_migrations.py (added to SCRIPTS list).
-- Idempotent: guard via information_schema.

BEGIN;

DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname      = 'sensor_latest_pkey'
          AND conrelid     = 'sensor_latest'::regclass
          AND contype      = 'p'
    ) THEN
        ALTER TABLE sensor_latest DROP CONSTRAINT sensor_latest_pkey;
        RAISE NOTICE 'Script 077: dropped sensor_latest_pkey (old primary key on device_id+sensor_type)';
    ELSE
        RAISE NOTICE 'Script 077: sensor_latest_pkey not present, skipping';
    END IF;
END $$;

DO $$
DECLARE after_count INTEGER;
BEGIN
    SELECT COUNT(*) INTO after_count
    FROM sensor_latest
    WHERE device_id = (
        SELECT id FROM devices WHERE device_code = 'esp32-6796'
    );
    RAISE NOTICE 'Script 077: sensor_latest rows for esp32-6796: %', after_count;
END $$;

COMMIT;
