-- 076_relax_brooder_device_code_not_null.sql
-- Date: 2026-09-19
-- Purpose: Phase B cleanup — relax brooder_zone_sensors.brooder_device_code
--          from NOT NULL to NULL.
--
-- Context: Migration 064 (brooder_zone_sensors) created the junction with
-- `brooder_device_code` NOT NULL because the original model was per-node
-- (each sensor was attached to a parent brooder ESP32).
--
-- Phase B (migration 065) introduced zone_id as the new primary grouping,
-- making brooder_device_code redundant for zone-based rows. Migration 072
-- added sub_sensor + zone_id-based unique constraint, but forgot to relax
-- the NOT NULL on the legacy column.
--
-- Symptom (pre-fix): POST /api/brooder/zones/{id}/sensors returns 500
--   "null value in column 'brooder_device_code' of relation
--    'brooder_zone_sensors' violates not-null constraint"
-- because add_zone_sensor() in src/server/routes/brooder.py:1340 explicitly
-- writes NULL to the (now redundant) legacy column.
--
-- Fix: relax the column to NULL. The legacy per-node path still works
-- because:
--   - Postgres UNIQUE treats NULL as distinct, so a row with
--     brooder_device_code=NULL never conflicts with a legacy non-NULL row
--   - Queries that filter on brooder_device_code=$1 (brooder_service.py:555)
--     correctly skip zone-based rows (which have NULL there)
--   - Queries that filter on zone_id=$1 (brooder_service.py:1946) return
--     only zone-based rows
--
-- Run via: python run_all_new_migrations.py (added to SCRIPTS list).
-- Idempotent: only drops the constraint if it's still NOT NULL.

BEGIN;

DO $$ BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_name  = 'brooder_zone_sensors'
          AND column_name = 'brooder_device_code'
          AND is_nullable = 'NO'
    ) THEN
        ALTER TABLE brooder_zone_sensors
            ALTER COLUMN brooder_device_code DROP NOT NULL;
        RAISE NOTICE 'Script 076: dropped NOT NULL on brooder_zone_sensors.brooder_device_code';
    ELSE
        RAISE NOTICE 'Script 076: brooder_zone_sensors.brooder_device_code already nullable, skipping';
    END IF;
END $$;

DO $$
DECLARE legacy_count INTEGER;
    DECLARE zone_count  INTEGER;
BEGIN
    SELECT COUNT(*) INTO legacy_count
    FROM brooder_zone_sensors WHERE brooder_device_code IS NOT NULL;
    SELECT COUNT(*) INTO zone_count
    FROM brooder_zone_sensors WHERE zone_id IS NOT NULL;
    RAISE NOTICE 'Script 076: rows by group — legacy (brooder_device_code set): %, zone (zone_id set): %',
        legacy_count, zone_count;
END $$;

COMMIT;
