-- 079_skip_trigger_for_dual_sht40.sql
-- Date: 2026-09-20
-- Purpose: Phase B cleanup — skip update_sensor_latest() trigger for
--          dual_sht40 (sub-sensor) devices so sub_a is no longer overwritten
--          by sub_b's INSERT.
--
-- Context: Migration 078 fixed the trigger to use the new
--   UNIQUE (device_id, sensor_type, sub_sensor)
-- constraint, but the trigger always writes sub_sensor='a' on every INSERT
-- INTO sensor_data. For dual_sht40 devices, mqtt_listener.py ALSO writes
-- the explicit sub_sensor='a' and 'b' rows to sensor_latest. The trigger
-- fires FIRST on each sensor_data insert — so when sub_b's sensor_data
-- INSERT lands, the trigger overwrites sub_a's sensor_latest row with
-- sub_b's value. Net result: sub_a and sub_b in sensor_latest show
-- identical (latest-arrived) values, even though sensor_data correctly
-- stores both.
--
-- Symptom (pre-fix): For esp32-6796 (dual_sht40):
--   temperature sub_a = 31.11772   <- should be 31.09369 from sub A
--   temperature sub_b = 31.11772   <- correct, latest sub_b arrived
--   humidity    sub_a = 75.60143   <- should be 75.73876 from sub A
--   humidity    sub_b = 75.60143   <- correct, latest sub_b arrived
-- Every sensor_data INSERT overwrites sub_a via the trigger; the explicit
-- dual-write in mqtt_listener.py only restores sub_b (it never re-writes
-- sub_a). So sub_a is permanently behind by one cycle.
--
-- Fix: Skip the trigger entirely for dual_sht40 (and any future
-- sub-sensor) device types. The mqtt_listener.py dual-write already
-- maintains sensor_latest correctly for these devices. Legacy
-- single-sensor devices (sensor / mixed / brooder / etc.) keep the
-- existing trigger behavior — sub_sensor='a' is written on every
-- sensor_data insert.
--
-- Why this is safe for legacy devices:
--   - All legacy single-sensor devices default to sub_sensor='a'.
--   - Their sensor_latest UNIQUE constraint is on (device_id,
--     sensor_type, sub_sensor), and the trigger continues to write
--     sub_sensor='a' on every INSERT, so dedupe behavior is unchanged.
--   - mqtt_listener.py also writes sub_sensor='a' for legacy devices
--     (the dual-write uses default sub_sensor='a'), so trigger + app
--     dual-write together produce the same result as before.
--
-- How to add a new sub-sensor device type later:
--   1. Add row to device_types with code IN (...) — extend the IN list
--      below to include the new code.
--   2. Have mqtt_listener.py dual-write sensor_latest with the correct
--      sub_sensor for that type.
--   No trigger changes needed; the trigger simply no-ops for these.
--
-- Run via: python run_all_new_migrations.py (added to SCRIPTS list).
-- Idempotent: CREATE OR REPLACE FUNCTION.

BEGIN;

CREATE OR REPLACE FUNCTION public.update_sensor_latest()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
DECLARE
    is_subsensor_device BOOLEAN;
BEGIN
    -- Check whether the source device uses sub-sensor identity (e.g.
    -- dual_sht40). If yes, skip — mqtt_listener.py is responsible for
    -- writing the per-sub-sensor rows to sensor_latest. Writing from
    -- the trigger here would clobber sub_a every time sub_b's
    -- sensor_data INSERT lands.
    SELECT EXISTS (
        SELECT 1
        FROM devices d
        JOIN device_types dt ON dt.id = d.device_type_id
        WHERE d.id = NEW.device_id
          AND dt.code IN ('dual_sht40')
    ) INTO is_subsensor_device;

    IF is_subsensor_device THEN
        RETURN NEW;
    END IF;

    -- Legacy single-sensor path: every sensor_data INSERT writes
    -- sub_sensor='a' into sensor_latest (sensor_data hypertable does
    -- not carry sub_sensor per migration 072 design).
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

-- Diagnostic: confirm trigger function got rewritten and the dual_sht40
-- row will be skipped. (RAISE NOTICE shows up in run_all_new_migrations.py
-- stdout.)
DO $$
DECLARE
    fn_text TEXT;
    dual_count INTEGER;
BEGIN
    SELECT prosrc INTO fn_text
    FROM pg_proc WHERE proname = 'update_sensor_latest';
    IF fn_text LIKE '%is_subsensor_device%' THEN
        RAISE NOTICE 'Script 079: trigger function now skips dual_sht40 devices';
    ELSE
        RAISE WARNING 'Script 079: trigger function did NOT get the sub-sensor guard!';
    END IF;

    SELECT COUNT(*) INTO dual_count
    FROM sensor_latest sl
    JOIN devices d ON d.id = sl.device_id
    JOIN device_types dt ON dt.id = d.device_type_id
    WHERE dt.code = 'dual_sht40';
    RAISE NOTICE 'Script 079: current sensor_latest rows for dual_sht40 devices: % (will become correct on next mqtt_listener dual-write)', dual_count;
END $$;

COMMIT;