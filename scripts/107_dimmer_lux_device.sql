-- 107_dimmer_lux_device.sql
-- Date: 2026-10-09
-- Purpose: let a dimmer zone point at the device that measures its lux.
--
-- Why a column and not a join: migration 106 deliberately kept lux OUT of
-- the zone — a stored copy of a sensor reading is a second source of truth
-- that can silently disagree with the sensor. This column is not a copy of a
-- reading; it is only the *pointer* to which device to read. The reading
-- itself is still fetched from the sensor at request time, so there is
-- nothing here that can go stale.
--
-- No FK to devices: no lux device type exists yet, so any FK target would
-- have to be invented. The code is validated in the API against the devices
-- table instead, which fails the same way for a device that does not exist.
--
-- Idempotent: skips silently if the column already exists.

BEGIN;

DO $$ BEGIN
    ALTER TABLE dimmer_zones ADD COLUMN lux_device_code VARCHAR(50);
    RAISE NOTICE '107: dimmer_zones.lux_device_code added';
EXCEPTION WHEN duplicate_column THEN
    RAISE NOTICE '107: dimmer_zones.lux_device_code already exists, skipping';
END $$;

COMMIT;