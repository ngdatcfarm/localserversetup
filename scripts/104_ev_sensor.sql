-- 104_ev_sensor.sql
-- Date: 2026-10-02
-- Purpose: Outdoor ambient temperature/humidity sensor (EV-Sensor).
--          A device mounted OUTSIDE the barn, not belonging to any barn,
--          referenced by every barn. Its reading is the independent
--          T_ambient term in the MANIFEST anchor relationship
--              P* = 393.2 - 11.7 * T_ambient
--          which was previously approximated by in-barn SHT40 readings
--          (biased: the probe sits inside the wall whose loss we measure).
--
-- WHY A SEPARATE TABLE (not `sensor_data`):
--   `sensor_data` is barn-scoped — every consumer either groups by barn_id
--   or assumes a non-NULL barn. An EV device has barn_id = NULL, which
--   would pollute the `sensor_hourly` continuous aggregate and every
--   un-filtered `sensor_data` query. So EV readings get their own
--   hypertable and never touch the sensor_data write path.
--
-- THIS ROUND IS SERVER + DB ONLY. Firmware (.ino) does not exist yet —
--   the ingest path is exercised with `mosquitto_pub`. Nothing here is
--   wired into compute_power_manifest / manifest_observer: outdoor
--   temperature is DISPLAY-ONLY until it is trusted.
--
-- Idempotent: ON CONFLICT / IF NOT EXISTS / TimescaleDB-aware DO blocks.
-- Run via: python run_all_new_migrations.py

BEGIN;

-- ─────────────────────────────────────────────────────────────
-- 1. Device type. MUST exist before any heartbeat arrives: the
--    listener falls back to device_type_id = 4 ('mixed') when a
--    code is unknown, silently. Run this FIRST.
-- ─────────────────────────────────────────────────────────────
INSERT INTO device_types (code, name, channel_count, description)
VALUES (
    'ev_sensor',
    'EV-Sensor (ngoài trời)',
    0,
    'Cảm biến nhiệt độ/độ ẩm đặt NGOÀI chuồng — tham chiếu chung cho mọi barn, không thuộc barn nào'
)
ON CONFLICT (code) DO NOTHING;

-- ─────────────────────────────────────────────────────────────
-- 2. Time-series hypertable
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ev_sensor_data (
    time           TIMESTAMPTZ      NOT NULL,
    device_id      INTEGER          NOT NULL
        REFERENCES devices(id) ON DELETE CASCADE,
    temperature_c  DOUBLE PRECISION NOT NULL,
    humidity_c     DOUBLE PRECISION,
    rssi           SMALLINT,
    raw            JSONB,
    -- SHT40 outdoors in VN spans roughly -5..55 degC. The 80 upper
    -- bound is a garbage guard, not a working range: an outdoor
    -- reading above 80 degC is a broken probe or a bad payload and
    -- must not silently enter the reference dataset used to fit P*.
    CONSTRAINT ev_sensor_data_temperature_check
        CHECK (temperature_c BETWEEN -30.0 AND 80.0)
);

DO $$ BEGIN
    PERFORM create_hypertable(
        'ev_sensor_data', 'time',
        chunk_time_interval => INTERVAL '1 day',
        if_not_exists => TRUE
    );
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'ev_sensor_data: not a hypertable (%)', SQLERRM;
END $$;

CREATE INDEX IF NOT EXISTS idx_ev_sensor_data_device_time
    ON ev_sensor_data (device_id, time DESC);

-- 400-day retention. The yearly swing at HCM is ~15 degC; a 90-day
-- window can never distinguish "the anchor is mis-tuned" from "it is
-- February". This is reference data for fitting P* against outdoor
-- temperature — it needs a full season behind it.
DO $$ BEGIN
    PERFORM add_retention_policy(
        'ev_sensor_data', INTERVAL '400 days',
        if_not_exists => TRUE
    );
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'ev_sensor_data: retention policy skipped (%)', SQLERRM;
END $$;

-- ─────────────────────────────────────────────────────────────
-- 3. Latest-value snapshot, one row per device.
--    NOTE: deliberately NO trigger. `sensor_latest` has triggers
--    (migrations 078/079) because it is fed from `sensor_data` inserts.
--    `ev_sensor_data` has no such downstream, so the listener upserts
--    this table explicitly inside the same transaction. Do not
--    confuse the two paths.
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS ev_sensor_latest (
    device_id      INTEGER          NOT NULL
        REFERENCES devices(id) ON DELETE CASCADE,
    time           TIMESTAMPTZ      NOT NULL,
    temperature_c  DOUBLE PRECISION NOT NULL,
    humidity_c     DOUBLE PRECISION,
    rssi           SMALLINT,
    raw            JSONB,
    updated_at     TIMESTAMPTZ      NOT NULL DEFAULT NOW(),
    PRIMARY KEY (device_id)
);

DO $$ BEGIN
    RAISE NOTICE '=== Script 104: ev_sensor device_type + tables ready ===';
END $$;

COMMIT;
