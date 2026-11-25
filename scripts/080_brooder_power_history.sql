-- 080_brooder_power_history.sql
-- Date: 2026-09-21
-- Purpose: Append-only audit log of brooder heater power adjustments.
--          Captures every power % change the server publishes (PID tick,
--          manual override, mode transition) so an admin can replay
--          "why was the heater at 87% at 02:14?" post-hoc.
-- Idempotent: TimescaleDB-aware DO blocks (skip on re-run).
-- Run via: python run_all_new_migrations.py

BEGIN;

CREATE TABLE IF NOT EXISTS brooder_power_history (
    id              BIGSERIAL,
    zone_id         INTEGER
        REFERENCES brooder_zones(id) ON DELETE SET NULL,
    heater_id       INTEGER
        REFERENCES brooder_heaters(id) ON DELETE SET NULL,
    device_code     VARCHAR(64) NOT NULL,
    channel         SMALLINT NOT NULL DEFAULT 1,
    power_pct       SMALLINT NOT NULL,
    setpoint_c      DOUBLE PRECISION,
    pid_input_c     DOUBLE PRECISION,
    source          VARCHAR(16) NOT NULL
        CHECK (source IN ('pid','setpoint_change','mode_change','manual_override')),
    note            TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (id, created_at)
);

-- Convert to hypertable (1-day chunks) — idempotent via if_not_exists
DO $$ BEGIN
    PERFORM create_hypertable(
        'brooder_power_history', 'created_at',
        chunk_time_interval => INTERVAL '1 day',
        if_not_exists => TRUE
    );
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'brooder_power_history: not a hypertable (%)', SQLERRM;
END $$;

-- Latest-first indexes for dashboard "last N adjustments per zone/heater"
CREATE INDEX IF NOT EXISTS idx_bph_zone_time
    ON brooder_power_history (zone_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bph_heater_time
    ON brooder_power_history (heater_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bph_device_time
    ON brooder_power_history (device_code, created_at DESC);

-- 30-day retention: auto-drop chunks older than 30 days
DO $$ BEGIN
    PERFORM add_retention_policy(
        'brooder_power_history', INTERVAL '30 days',
        if_not_exists => TRUE
    );
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'brooder_power_history: retention policy skipped (%)', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 080: brooder_power_history created ===';
END $$;

COMMIT;