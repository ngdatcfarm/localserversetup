-- 078_fix_sensor_latest_trigger.sql
-- Date: 2026-09-20
-- Purpose: Phase B cleanup — fix update_sensor_latest() trigger function to
--          use the new sensor_latest unique constraint.
--
-- Context: Migration 072 added sub_sensor column to sensor_latest with a new
--   UNIQUE constraint sensor_latest_device_type_sub_key
--   on (device_id, sensor_type, sub_sensor).
-- Migration 077 dropped the old PRIMARY KEY sensor_latest_pkey which was
--   on (device_id, sensor_type) WITHOUT sub_sensor.
--
-- The trigger function update_sensor_latest() (created BEFORE migration 072)
-- does:
--   INSERT INTO sensor_latest (..., sub_sensor NOT MENTIONED ...)
--     ON CONFLICT (device_id, sensor_type) DO UPDATE SET ...
--
-- After migration 072 added sub_sensor NOT NULL DEFAULT 'a', the INSERT
-- worked (defaults to 'a') but the ON CONFLICT (device_id, sensor_type)
-- was still ambiguous (matched the old PK at the time).
--
-- After migration 077 dropped sensor_latest_pkey, there is NO constraint
-- matching ON CONFLICT (device_id, sensor_type) anymore — and the trigger
-- fires on EVERY INSERT INTO sensor_data (which is the hypertable that
-- mqtt_listener.py writes to FIRST), so every MQTT message fails with:
--   "there is no unique or exclusion constraint matching the
--    ON CONFLICT specification"
--
-- Symptom (pre-fix): sub A and sub B sensor messages from dual-SHT40 nodes
-- silently fail to update sensor_latest. Direct INSERT tests work (ON
-- CONFLICT matches the new constraint), but the trigger fires first.
--
-- Fix: rewrite the trigger function to include sub_sensor='a' as default
-- (sensor_data hypertable does NOT carry sub_sensor per migration 072
-- notes — both sub A and sub B writing to sensor_data default to 'a' in
-- sensor_latest via the trigger). The explicit dual-write in
-- mqtt_listener.py:_insert_sensor_reading() then OVERWRITES these default
-- rows with sub_sensor='b' where appropriate, giving us 4 rows per device
-- (temp/a, temp/b, hum/a, hum/b).
--
-- Idempotent: CREATE OR REPLACE FUNCTION.

BEGIN;

CREATE OR REPLACE FUNCTION public.update_sensor_latest()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    -- sensor_data hypertable does NOT have a sub_sensor column (per
    -- migration 072 design — would force re-partitioning). The trigger
    -- must default to 'a' since sensor_data rows can't distinguish
    -- between sub A and sub B writes. The explicit dual-write in
    -- mqtt_listener.py:_insert_sensor_reading() OVERWRITES these 'a'
    -- rows with 'b' where appropriate, producing 4 rows per device
    -- (temp/a, temp/b, hum/a, hum/b).
    INSERT INTO sensor_latest
        (device_id, sensor_type, sub_sensor, value, unit, time, barn_id)
    VALUES
        (NEW.device_id,
         NEW.sensor_type,
         'a',
         NEW.value,
         NEW.unit,
         NEW.time,
         NEW.barn_id)
    ON CONFLICT (device_id, sensor_type, sub_sensor) DO UPDATE SET
        value    = EXCLUDED.value,
        unit     = EXCLUDED.unit,
        time     = EXCLUDED.time,
        barn_id  = EXCLUDED.barn_id;
    RETURN NEW;
END;
$function$;

DO $$
DECLARE after_count INTEGER;
BEGIN
    SELECT COUNT(*) INTO after_count
    FROM sensor_latest
    WHERE device_id = (
        SELECT id FROM devices WHERE device_code = 'esp32-6796'
    );
    RAISE NOTICE 'Script 078: sensor_latest rows for esp32-6796 after trigger fix: %', after_count;
END $$;

COMMIT;