-- 108_dimmer_brain.sql
-- Date: 2026-10-09
-- Purpose: the "brain" ESP32 that actually drives barn lighting —
--          device type, zone attachment table, and dispatch audit history.
--
-- Until this migration, the dimmer feature had a schedule nobody read:
-- `dimmer_schedules` existed and was rendered by the UI, but nothing
-- turned "80% at 06:00" into an actual output. This adds the three
-- pieces that make the chain closed from schedule to PWM.
--
-- Design decisions encoded here:
--
--   1. channel_count = 0 on the device type. The brain has two physical
--      MOSFET channels, but the /devices page draws one relay toggle per
--      channel when channel_count > 0 and drives them through
--      device_states, whose `state` column is boolean — there is nowhere
--      in that schema to store 90% versus 10%. Registering 2 channels
--      would grow two fake switches on a page that cannot represent a
--      duty cycle. The real channel count lives in the firmware pin map
--      and in dimmer_zone_devices.channel_count.
--
--   2. Lux rides on `sensor_data` / `sensor_latest` as sensor_type
--      'light', NOT on a private table like EV-Sensor. EV needed its own
--      tables because it has barn_id = NULL and would poison the
--      `sensor_hourly` aggregate. A lighting brain sits inside a barn and
--      has a real barn_id, so the shared tables are correct and buy a
--      free lux column on the /sensors page.
--
--   3. planned_pct is NOT NULL, applied_pct is nullable. A row saying
--      "server commanded 90%, device has never acknowledged" is a real,
--      deliberate fact — not missing data. Collapsing the two columns is
--      exactly how the "28 phút trước" bug (commit bde9176) happened:
--      one value standing in for two different claims.
--
--   4. failsafe_boot / failsafe_lost are distinct from 'command'.
--      They are written by ingest, when the device reports the brightness
--      it fell back to by itself. If they were folded into 'command' the
--      audit trail would claim the server set 90% when in fact nobody
--      told it to and it got there alone.
--
-- Idempotent: every statement is guarded.

BEGIN;

-- ── (i) device type ───────────────────────────────────────────────
-- MUST be inserted before the first heartbeat: an unknown device_type
-- falls back to id 4 ('mixed') in mqtt_listener._store_heartbeat,
-- silently, with only a WARNING. Same trap as migration 104 for EV.

INSERT INTO device_types (code, name, channel_count, description, is_active)
VALUES ('dimmer_brain', 'Lux-Dimmer (não ánh sáng)', 0,
        'Não ánh sáng mỗi chuồng: 2 kênh PWM D4184 active-high + lux BH1750. '
        'Máy chủ tính %, ESP32 chỉ xuất xung.',
        TRUE)
ON CONFLICT (code) DO NOTHING;

-- ── (ii) zone ↔ brain ──────────────────────────────────────────────
-- UNIQUE on both columns: one brain drives exactly one zone, and one
-- zone has exactly one brain. Either violation would otherwise show up
-- as two competing dispatchers fighting over the same barn.

DO $$ BEGIN
    CREATE TABLE IF NOT EXISTS dimmer_zone_devices (
        id            SERIAL PRIMARY KEY,
        zone_id       INTEGER     NOT NULL REFERENCES dimmer_zones(id) ON DELETE CASCADE,
        device_code   VARCHAR(50) NOT NULL,
        channel_count SMALLINT    NOT NULL DEFAULT 2 CHECK (channel_count BETWEEN 1 AND 4),
        -- 'open_loop' is what ships. 'closed_loop_lux' is reserved: the
        -- value is parsed and stored so an audit row always records the
        -- mode the command was issued under, but firmware v1.0.0 does
        -- not act on it.
        mode          VARCHAR(16) NOT NULL DEFAULT 'open_loop'
                      CHECK (mode IN ('open_loop','closed_loop_lux')),
        is_active     BOOLEAN     NOT NULL DEFAULT TRUE,
        attached_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_dzd_device UNIQUE (device_code),
        CONSTRAINT uq_dzd_zone  UNIQUE (zone_id)
    );
    RAISE NOTICE '108: dimmer_zone_devices created';
EXCEPTION WHEN duplicate_table THEN
    RAISE NOTICE '108: dimmer_zone_devices already exists, skipping';
END $$;

-- ── (iii) dispatch audit ───────────────────────────────────────────
-- A plain table, NOT a hypertable. Dispatch only writes when the target
-- changes — a few rows a day per zone — so chunking and retention
-- policies would be pure overhead.
--
-- channel = 0 is the brain's aggregate output; 1 and 2 are the
-- individual MOSFET boards, reserved for when per-channel dispatch
-- ships.

DO $$ BEGIN
    CREATE TABLE IF NOT EXISTS dimmer_power_history (
        id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        zone_id      INTEGER     REFERENCES dimmer_zones(id) ON DELETE SET NULL,
        device_code  VARCHAR(50) NOT NULL,
        channel      SMALLINT    NOT NULL DEFAULT 0,
        planned_pct  SMALLINT    NOT NULL CHECK (planned_pct BETWEEN 0 AND 100),
        applied_pct  SMALLINT             CHECK (applied_pct BETWEEN 0 AND 100),
        mode         VARCHAR(16) NOT NULL DEFAULT 'open_loop'
                     CHECK (mode IN ('open_loop','closed_loop_lux')),
        source       VARCHAR(24) NOT NULL
                     CHECK (source IN ('schedule','reconnect','manual',
                                       'failsafe_boot','failsafe_lost',
                                       'command','ack_timeout')),
        seq          INTEGER,
        ack_at       TIMESTAMPTZ,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    RAISE NOTICE '108: dimmer_power_history created';
EXCEPTION WHEN duplicate_table THEN
    RAISE NOTICE '108: dimmer_power_history already exists, skipping';
END $$;

DO $$ BEGIN
    CREATE INDEX idx_dph_zone_time
        ON dimmer_power_history (zone_id, created_at DESC);
    RAISE NOTICE '108: idx_dph_zone_time created';
EXCEPTION WHEN duplicate_object OR duplicate_table THEN
    RAISE NOTICE '108: idx_dph_zone_time already exists, skipping';
END $$;

DO $$ BEGIN
    CREATE INDEX idx_dph_device_time
        ON dimmer_power_history (device_code, created_at DESC);
    RAISE NOTICE '108: idx_dph_device_time created';
EXCEPTION WHEN duplicate_object OR duplicate_table THEN
    RAISE NOTICE '108: idx_dph_device_time already exists, skipping';
END $$;

-- Open dispatch rows, looked up by the ack path. Partial index: only
-- un-acknowledged rows are ever candidates, and those are rare.
DO $$ BEGIN
    CREATE INDEX idx_dph_open_ack
        ON dimmer_power_history (device_code, seq)
        WHERE applied_pct IS NULL;
    RAISE NOTICE '108: idx_dph_open_ack created';
EXCEPTION WHEN duplicate_object OR duplicate_table THEN
    RAISE NOTICE '108: idx_dph_open_ack already exists, skipping';
END $$;

-- ── (iv) firmware seed ─────────────────────────────────────────────

-- Clear the flags first. `idx_firmwares_mother_type` is a PARTIAL UNIQUE
-- index on (device_type_code) WHERE is_mother, so there can be exactly
-- one mother per type — inserting a new mother without demoting the old
-- one is a unique violation, and it only escapes on a virgin database
-- because there is nothing to collide with yet. firmware_service.upload()
-- demotes for exactly this reason; the seed has to as well, or re-running
-- this migration against a populated DB fails.
UPDATE firmwares
   SET is_mother = FALSE,
       is_latest = FALSE
 WHERE device_type_code = 'dimmer_brain'
   AND version <> '1.0.1';

INSERT INTO firmwares (
    device_type_code, version, filename, file_size, checksum,
    changelog, is_latest, is_mother, created_at
)
SELECT
    'dimmer_brain',
    '1.0.1',
    'esp32_lux_dimmer.ino',
    0,
    NULL,
    '2-channel PWM (D4184, ACTIVE-HIGH, duty = pct*4095/100 @ 4 kHz), '
    || 'BH1750 lux, failsafe 90% on command loss (>120s) and on boot. '
    || 'REQUIRES server-side RESEND_INTERVAL_S=60.',
    TRUE,
    TRUE,
    NOW()
WHERE NOT EXISTS (
    SELECT 1 FROM firmwares
    WHERE device_type_code = 'dimmer_brain' AND version = '1.0.1'
);

COMMIT;