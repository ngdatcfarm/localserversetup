-- 082_heater_first_pid_backfill_fix.sql
-- Date: 2026-09-22
-- Purpose: Fix the round-robin backfill in 081_heater_first_pid.sql which
--          missed sensors that had an exact channel match. The 081 query
--          always applied `OFFSET counter`, but when an exact match
--          (sub_sensor='a'→channel=1, 'b'→channel=2) returned only ONE
--          matching row, OFFSET counter (>=1) skipped past it →
--          heater_record.id IS NULL → UPDATE skipped.
--
-- Symptom seen on zone 22 (2 heaters: esp-brooder-000000 ch1+ch2):
--   sensor id=5 (sub='a') → heater 41 (ch1) ✓
--   sensor id=6 (sub='b') → NULL  ✗  (expected heater 43, ch2)
--
-- Fix: split the backfill into two queries per sensor — exact channel
-- match first (deterministic, no OFFSET), then round-robin via OFFSET
-- counter ONLY in the NOT-EXISTS fallback branch. The counter still
-- advances inside the fallback so future fallback rows balance load.
--
-- Idempotent: only assigns sensors that are still heater_id IS NULL, so
-- re-running after 081's partial backfill is safe and won't disturb
-- already-correct rows.

BEGIN;

DO $$
DECLARE
    zid INTEGER;
    sensor_record RECORD;
    assigned_id INTEGER;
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
            -- Branch 1: exact channel match (deterministic, no OFFSET).
            assigned_id := NULL;
            SELECT h.id INTO assigned_id
            FROM brooder_heaters h
            WHERE h.zone_id = zid AND h.is_active = TRUE
              AND ((sensor_record.sub_sensor = 'a' AND h.channel = 1)
                   OR (sensor_record.sub_sensor = 'b' AND h.channel = 2))
            ORDER BY h.channel
            LIMIT 1;

            -- Branch 2: round-robin fallback (only when no channel match).
            IF assigned_id IS NULL THEN
                SELECT h.id INTO assigned_id
                FROM brooder_heaters h
                WHERE h.zone_id = zid AND h.is_active = TRUE
                ORDER BY h.channel
                LIMIT 1 OFFSET counter;
                counter := (counter + 1) % 2;
            END IF;

            IF assigned_id IS NOT NULL THEN
                UPDATE brooder_zone_sensors
                SET heater_id = assigned_id
                WHERE id = sensor_record.id;
            END IF;
        END LOOP;
    END LOOP;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 082: backfill fix applied (re-ran for NULL heater_ids) ===';
END $$;

COMMIT;
