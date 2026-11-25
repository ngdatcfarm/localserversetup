-- 083_zone_shared_sensor_flag.sql
-- Date: 2026-09-22
-- Purpose: Add `is_shared` boolean to brooder_zone_sensors so that one sensor
--          row can feed ALL heaters in a zone via the Tier-1 PID UNION
--          (instead of requiring one row per heater). This restores the
--          docstring semantics at src/server/routes/brooder.py:953-957
--          ("heater_id=None → acts as Tier-2 fallback for ALL heaters"),
--          and lets the wizard's "shared from 1 dual SHT40" mode create
--          1 row (heater_id IS NULL, is_shared=TRUE) instead of N copies.
--
-- Heater-first PID refactor (2026-09-21) introduced heater_id FK so the
-- Tier-1 query became "WHERE bzs.heater_id = $1". That correctly feeds
-- heater-specific rows but silently DROPS zone-level (heater_id IS NULL)
-- rows from PID input. The docstring said they should fall through to
-- Tier 2 — but the code never implemented that contract.
--
-- This migration:
--   a) adds is_shared BOOLEAN NOT NULL DEFAULT FALSE
--   b) creates a partial index for fast shared-row lookup
--   c) backfills all existing heater_id IS NULL rows to is_shared=TRUE
--      (matches the old docstring promise; conservative default).
--
-- The HeaterController._compute_pid_input Tier-1 query (src/iot/brooder_service.py)
-- is updated in the same change-set to UNION heater-specific + shared rows.

BEGIN;

-- 1. Add column (idempotent)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'brooder_zone_sensors' AND column_name = 'is_shared'
    ) THEN
        ALTER TABLE brooder_zone_sensors
            ADD COLUMN is_shared BOOLEAN NOT NULL DEFAULT FALSE;
        CREATE INDEX idx_bzs_shared ON brooder_zone_sensors(zone_id)
            WHERE is_shared = TRUE AND heater_id IS NULL;
        COMMENT ON COLUMN brooder_zone_sensors.is_shared IS
            'TRUE: this sensor feeds every heater in the zone (Tier 1 union). '
            'FALSE (default): sensor is bound to one specific heater or is zone-pool-only.';
    END IF;
END $$;

-- 2. Backfill: existing zone-level rows become shared by default
--    (preserves the docstring semantics at routes/brooder.py:953-957).
UPDATE brooder_zone_sensors
SET is_shared = TRUE
WHERE heater_id IS NULL AND is_shared = FALSE;

DO $$ BEGIN
    RAISE NOTICE '=== Script 083: is_shared column added + zone-level rows backfilled ===';
END $$;

COMMIT;