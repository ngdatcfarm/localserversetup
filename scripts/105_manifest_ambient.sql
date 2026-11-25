-- 105_manifest_ambient.sql
-- Date: 2026-10-02
-- Purpose: outdoor-temperature feedforward for the MANIFEST anchor —
--          the tuning knob and the dataset needed to decide its value.
--
-- THE FORMULA THAT IS NOT USED
-- ----------------------------
-- P* = 393.2 - 11.7 * T_ambient  appears in exactly two places in this
-- repo — a comment in 104_ev_sensor.sql and a comment in
-- brooder-detail.js. No function evaluates it. Its coefficient was fit on
-- 44 hourly points, but those 44 points were the same daily curve repeated
-- three times, so hour-of-day and outdoor temperature were collinear and
-- the fit could not separate "heat lost through the wall" from "everything
-- else changes with the hour". The physical check fails too: 11.7 %/degC
-- across an 8 degC night is +94%, nearly the whole power range, for an
-- insulated barn. Against the live data the formula predicts 59.7% at
-- 28.5 degC ambient while the zone is actually holding 45-47%.
--
-- So the coefficient is REJECTED, not carried forward. What this round
-- builds is the pipe: a single shared bias term k * (T_amb - T_ref) added
-- to the anchor before the controller sees it, with k = 0.0. At k = 0 the
-- bias is identically zero and dispatched power is bit-for-bit what it is
-- today. That is the point — the round is a physical no-op whose only job
-- is to start collecting the evidence needed to fit k properly, over
-- 2-4 weeks, at matched hour-of-day across days.
--
-- k lives in brooder_manifest_tuning beside every other MANIFEST weight so
-- the operator can see it, and it is bounded [0, 4] rather than unbounded:
-- a negative k would mean the barn gains heat when it is cold, and 4 %/degC
-- is already a very large correction for a set of barns sharing one
-- climate.
--
-- WHY A SEPARATE LOG TABLE
-- -------------------------
-- brooder_power_history only writes when power CHANGES, so consecutive
-- rows are not consecutive ticks and it cannot be joined against ambient
-- temperature on time. This table is a fixed-cadence sample — one row per
-- zone every 5 minutes — with T_ambient, T_barn, setpoint, P*, error, the
-- dispatched power and the bias beside each other. It is written from the
-- observer loop, which runs unconditionally, so a zone whose anchor is
-- `manual` (and which the observer refuses to tune) is still sampled. The
-- whole point is to gather data about the zones the observer will not touch.
--
-- t_ambient_c IS NULLABLE on purpose. A dead EV node must not delete that
-- zone's row — the barn temperature, the setpoint and the error are still
-- the most valuable thing in the table, and dropping the sample because the
-- outdoor probe is off would bias the dataset toward whatever days the
-- sensor happened to be alive.
--
-- Idempotent. Run via: python run_all_new_migrations.py

BEGIN;

-- ─────────────────────────────────────────────────────────────
-- 1. The gain. Defaults to 0.0 = off.
-- ─────────────────────────────────────────────────────────────
ALTER TABLE brooder_manifest_tuning
    ADD COLUMN IF NOT EXISTS amb_gain_pct_per_c DOUBLE PRECISION;

UPDATE brooder_manifest_tuning
SET amb_gain_pct_per_c = COALESCE(amb_gain_pct_per_c, 0.0)
WHERE id = 1;

DO $$
BEGIN
    ALTER TABLE brooder_manifest_tuning
        ALTER COLUMN amb_gain_pct_per_c SET NOT NULL;
EXCEPTION WHEN others THEN
    RAISE NOTICE '105: could not tighten NOT NULL on amb_gain_pct_per_c (%)', SQLERRM;
END $$;

COMMENT ON COLUMN brooder_manifest_tuning.amb_gain_pct_per_c IS
    'Outdoor feedforward gain: percent of power added per degC that ambient '
    'is below the 7-day reference. 0.0 = DISABLED, and it ships disabled — '
    'at 0.0 the bias is exactly 0.0% and dispatched power is unchanged. '
    'The 11.7 %/degC of the old P* = 393.2 - 11.7*T_ambient formula is NOT '
    'a valid value here: it was fit on 44 hourly points that were the same '
    'daily curve three times over, so hour-of-day and ambient temperature '
    'were collinear, and it predicts 59.7% where the zone holds 45-47%. '
    'Refit from brooder_ambient_log over 2-4 weeks at matched hour-of-day '
    'before raising this above zero.';

-- ─────────────────────────────────────────────────────────────
-- 2. Fixed-cadence ambient sample log.
-- ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS brooder_ambient_log (
    time               TIMESTAMPTZ      NOT NULL,
    zone_id            INTEGER          REFERENCES brooder_zones(id) ON DELETE CASCADE,
    t_ambient_c        DOUBLE PRECISION,   -- NULL when the EV node is dead
    t_barn_c           DOUBLE PRECISION,
    setpoint_c         DOUBLE PRECISION,
    p_star_pct         DOUBLE PRECISION,
    err_c              DOUBLE PRECISION,   -- setpoint - t_barn
    power_pct          DOUBLE PRECISION,   -- dispatched at sample time
    amb_offset_pct     DOUBLE PRECISION    -- the bias that was applied (0 while k=0)
);

DO $$ BEGIN
    PERFORM create_hypertable(
        'brooder_ambient_log', 'time',
        chunk_time_interval => INTERVAL '1 day',
        if_not_exists => TRUE
    );
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'brooder_ambient_log: not a hypertable (%)', SQLERRM;
END $$;

CREATE INDEX IF NOT EXISTS idx_brooder_ambient_log_zone_time
    ON brooder_ambient_log (zone_id, time DESC);

-- 400-day retention, matching ev_sensor_data. The question being answered
-- is "how does heat loss depend on outdoor temperature", and HCM swings
-- about 15 degC over a year. A 30-day window covers maybe 3 degC of that
-- and cannot distinguish a badly-tuned anchor from a mild week.
DO $$ BEGIN
    PERFORM add_retention_policy(
        'brooder_ambient_log', INTERVAL '400 days',
        if_not_exists => TRUE
    );
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'brooder_ambient_log: retention policy skipped (%)', SQLERRM;
END $$;

COMMENT ON TABLE brooder_ambient_log IS
    'Fixed 5-minute sample of (ambient, barn, setpoint, P*, error, power, '
    'ambient bias) per zone, written regardless of anchor source. This is '
    'the evidence set for fitting amb_gain_pct_per_c; it is a no-op while '
    'that gain is 0.';

DO $$
BEGIN
    RAISE NOTICE '=== Script 105: MANIFEST ambient feedforward (k=0) ready ===';
END $$;

COMMIT;
