-- 091_zone_49_pool.sql
-- Date: 2026-09-28
-- Purpose: Migrate Zone 49 (esp32-2588 + 2 heaters) to zone-pool mode — all 4
--          sub-sensors (esp32-6796/a, esp32-6796/b, esp32-6798/a, esp32-6798/b)
--          averaged together for PID input instead of 2 divergent per-heater
--          readings (ch1=32.87°C / ch2=33.17°C → output 100% vs 60%, total 160%).
--
-- Background: Zone 49 is a small brooder where a single shared temperature
-- reading is more useful than divergent per-heater inputs. This migration
-- deletes the 2 per-heater bindings and creates 4 zone-pool rows.
--
-- Idempotent: if zone-pool rows already exist for both devices (6796 + 6798),
-- the migration skips. Run via: python run_all_new_migrations.py

BEGIN;

DO $$
DECLARE
    v_already_pool_a BOOLEAN;
    v_already_pool_b BOOLEAN;
    v_per_heater_count INT;
BEGIN
    -- Idempotency: skip if zone-pool rows already exist for both devices
    SELECT EXISTS(
        SELECT 1 FROM brooder_zone_sensors
         WHERE zone_id = 49 AND sensor_device_code = 'esp32-6796'
           AND sub_sensor = 'a' AND heater_id IS NULL AND is_shared = TRUE
    ) INTO v_already_pool_a;

    SELECT EXISTS(
        SELECT 1 FROM brooder_zone_sensors
         WHERE zone_id = 49 AND sensor_device_code = 'esp32-6798'
           AND sub_sensor = 'a' AND heater_id IS NULL AND is_shared = TRUE
    ) INTO v_already_pool_b;

    IF v_already_pool_a AND v_already_pool_b THEN
        RAISE NOTICE 'Zone 49 already migrated to zone-pool — skipping';
        RETURN;
    END IF;

    -- 1) Delete all per-heater bindings currently in zone 49
    DELETE FROM brooder_zone_sensors
     WHERE zone_id = 49 AND heater_id IS NOT NULL;
    GET DIAGNOSTICS v_per_heater_count = ROW_COUNT;
    RAISE NOTICE 'Deleted % per-heater binding rows from zone 49', v_per_heater_count;

    -- 2) Delete any legacy zone-pool rows to avoid duplicate-key conflicts
    DELETE FROM brooder_zone_sensors
     WHERE zone_id = 49 AND heater_id IS NULL;

    -- 3) Insert 4 zone-pool rows: all 4 sub-sensors of both devices
    INSERT INTO brooder_zone_sensors
        (brooder_device_code, sensor_device_code, sub_sensor, zone_id,
         weight, label, heater_id, is_shared)
    VALUES
        ('esp32-2588', 'esp32-6796', 'a', 49, 1.0, 'Zone 49 mean (6796 SHT40#1)', NULL, TRUE),
        ('esp32-2588', 'esp32-6796', 'b', 49, 1.0, 'Zone 49 mean (6796 SHT40#2)', NULL, TRUE),
        ('esp32-2588', 'esp32-6798', 'a', 49, 1.0, 'Zone 49 mean (6798 SHT40#1)', NULL, TRUE),
        ('esp32-2588', 'esp32-6798', 'b', 49, 1.0, 'Zone 49 mean (6798 SHT40#2)', NULL, TRUE)
    ON CONFLICT (zone_id, sensor_device_code, sub_sensor) DO NOTHING;

    RAISE NOTICE 'Zone 49 migration to zone-pool complete (4 sub_sensor rows)';
END $$;

COMMIT;