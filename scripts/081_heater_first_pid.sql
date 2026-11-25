-- 081_heater_first_pid.sql
-- Date: 2026-09-21
-- Purpose: Per-heater PID refactor (heater-first refactor).
--          Adds per-heater setpoint override columns to brooder_heaters,
--          adds nullable heater_id FK to brooder_zone_sensors, creates
--          heater_setpoint_history audit table, extends power_history source
--          enum with per-heater event types, backfills sensors to heaters
--          in zones with >= 2 heaters using round-robin by sub_sensor.
--
-- Backward-compat note: Zone-level manual_setpoint / fallback_delta_c are
-- RETAINED (read-only legacy state) so existing /zones/{id}/setpoint and
-- /zones/{id}/fallback-delta endpoints keep working. The new Heater-level
-- columns are the source of truth going forward.

BEGIN;

-- 2a. brooder_heaters: per-heater override state
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name='brooder_heaters' AND column_name='manual_setpoint') THEN
        ALTER TABLE brooder_heaters ADD COLUMN manual_setpoint DOUBLE PRECISION
            CHECK (manual_setpoint IS NULL OR (manual_setpoint >= 0 AND manual_setpoint <= 45));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name='brooder_heaters' AND column_name='fallback_delta_c') THEN
        ALTER TABLE brooder_heaters ADD COLUMN fallback_delta_c DOUBLE PRECISION NOT NULL DEFAULT 0.0
            CHECK (fallback_delta_c >= -5.0 AND fallback_delta_c <= 5.0);
    END IF;
END $$;

-- 2b. brooder_zone_sensors: per-heater sensor assignment (nullable)
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_name='brooder_zone_sensors' AND column_name='heater_id') THEN
        ALTER TABLE brooder_zone_sensors ADD COLUMN heater_id INTEGER
            REFERENCES brooder_heaters(id) ON DELETE SET NULL;
        CREATE INDEX IF NOT EXISTS idx_bzs_heater ON brooder_zone_sensors(heater_id);
    END IF;
END $$;

-- 2c. New audit table — heater_setpoint_history (mirrors zone_setpoint_history)
CREATE TABLE IF NOT EXISTS heater_setpoint_history (
    id                  SERIAL PRIMARY KEY,
    heater_id           INTEGER NOT NULL
        REFERENCES brooder_heaters(id) ON DELETE CASCADE,
    manual_setpoint     DOUBLE PRECISION,
    effective_setpoint  DOUBLE PRECISION NOT NULL,
    source              VARCHAR(20) NOT NULL DEFAULT 'manual'
        CHECK (source IN ('manual', 'auto', 'cycle_change', 'system')),
    note                TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_hsh_heater_time
    ON heater_setpoint_history(heater_id, created_at DESC);

-- 2d. Backfill: for zones with N>=2 heaters, distribute sensors round-robin.
--     Sensors stay zone-level (heater_id=NULL) when zone has 1 heater (backward compat).
DO $$
DECLARE
    zid INTEGER;
    heater_record RECORD;
    sensor_record RECORD;
    counter INTEGER;
BEGIN
    FOR zid IN
        SELECT DISTINCT zone_id FROM brooder_heaters
        WHERE is_active = TRUE
        GROUP BY zone_id
        HAVING COUNT(*) >= 2
    LOOP
        counter := 0;
        FOR sensor_record IN
            SELECT id, sensor_device_code, sub_sensor
            FROM brooder_zone_sensors
            WHERE zone_id = zid AND heater_id IS NULL
            ORDER BY sensor_device_code, sub_sensor
        LOOP
            -- Pick heater by sub_sensor match (a -> ch1, b -> ch2); fall back
            -- to round-robin via OFFSET counter when no channel match exists.
            SELECT id INTO heater_record
            FROM brooder_heaters
            WHERE zone_id = zid AND is_active = TRUE
              AND (
                  (sensor_record.sub_sensor = 'a' AND channel = 1)
                  OR (sensor_record.sub_sensor = 'b' AND channel = 2)
                  OR NOT EXISTS (
                      SELECT 1 FROM brooder_heaters h2
                      WHERE h2.zone_id = zid AND h2.is_active = TRUE
                        AND ((sensor_record.sub_sensor = 'a' AND h2.channel = 1)
                          OR (sensor_record.sub_sensor = 'b' AND h2.channel = 2))
                  )
              )
            ORDER BY channel
            LIMIT 1 OFFSET counter;

            IF heater_record.id IS NOT NULL THEN
                UPDATE brooder_zone_sensors
                SET heater_id = heater_record.id
                WHERE id = sensor_record.id;
            END IF;
            counter := (counter + 1) % 2;  -- assume 2 channels
        END LOOP;
    END LOOP;
END $$;

-- 2e. Extend brooder_power_history source enum (per-heater events)
DO $$ BEGIN
    ALTER TABLE brooder_power_history DROP CONSTRAINT IF EXISTS brooder_power_history_source_check;
    ALTER TABLE brooder_power_history ADD CONSTRAINT brooder_power_history_source_check
        CHECK (source IN ('pid','setpoint_change','mode_change','manual_override',
                          'heater_setpoint_change','heater_mode_change'));
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '081: source enum extension skipped (%)', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 081: heater-first PID schema done ===';
END $$;

COMMIT;
