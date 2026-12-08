-- 124_actuator_log.sql
-- Date: 2026-12-06
-- Purpose: S1/F9 — honest actuator logging.
--
--   brooder_actuator_log answers what brooder_power_history never could:
--   for EVERY /power command the server sends — one row per heater —
--   what was sent (p_sent_pct), with which PID input (pid_input_c), in
--   which mode, and did the firmware ack it (ack_status, p_ack_pct,
--   latency_ms). The old code recorded cmd round-trips by APPENDING new
--   rows to brooder_power_history with source='cmd_ack'/'cmd_ack_timeout'
--   (~215k rows) that duplicated the original command row and carried
--   pid_input_c only for the FIRST heater of each publish (0/224k rows
--   had a useful per-heater input). Those rows are deleted here; acks
--   now UPDATE the matching 'sent' rows in place.
--
--   Hypertable, 1-day chunks, 90-day retention (keeps ~3 months of
--   every-4s keepalive + per-telemetry tick commands per device).
--
-- Idempotent. Run via: python run_all_new_migrations.py
--   or: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/124_actuator_log.sql

BEGIN;

CREATE TABLE IF NOT EXISTS brooder_actuator_log (
    time         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    cmd_id       BIGINT NOT NULL,
    zone_id      INTEGER
        REFERENCES brooder_zones(id) ON DELETE SET NULL,
    heater_id    INTEGER
        REFERENCES brooder_heaters(id) ON DELETE SET NULL,
    device_code  VARCHAR(64) NOT NULL,
    channel      SMALLINT NOT NULL,
    p_sent_pct   SMALLINT NOT NULL CHECK (p_sent_pct BETWEEN 0 AND 100),
    p_ack_pct    SMALLINT CHECK (p_ack_pct IS NULL OR p_ack_pct BETWEEN 0 AND 100),
    pid_input_c  DOUBLE PRECISION,
    setpoint_c   DOUBLE PRECISION,
    mode         VARCHAR(24) NOT NULL,   -- pid | keepalive | boost | standby | test_mode | thermal | emergency_stop ...
    ack_status   VARCHAR(8) NOT NULL DEFAULT 'sent'
        CHECK (ack_status IN ('sent', 'acked', 'timeout')),
    latency_ms   DOUBLE PRECISION,
    note         TEXT
);

-- Convert to hypertable (1-day chunks) — idempotent via if_not_exists
DO $$ BEGIN
    PERFORM create_hypertable(
        'brooder_actuator_log', 'time',
        chunk_time_interval => INTERVAL '1 day',
        if_not_exists => TRUE
    );
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'brooder_actuator_log: not a hypertable (%)', SQLERRM;
END $$;

-- Latest-first reads (zone detail chart, per-heater command history) and
-- the ack UPDATE path (cmd_id equality).
CREATE INDEX IF NOT EXISTS idx_bal_zone_time
    ON brooder_actuator_log (zone_id, time DESC);
CREATE INDEX IF NOT EXISTS idx_bal_heater_time
    ON brooder_actuator_log (heater_id, time DESC);
CREATE INDEX IF NOT EXISTS idx_bal_device_time
    ON brooder_actuator_log (device_code, time DESC);
CREATE INDEX IF NOT EXISTS idx_bal_cmd
    ON brooder_actuator_log (cmd_id);

-- 90-day retention
DO $$ BEGIN
    PERFORM add_retention_policy(
        'brooder_actuator_log', INTERVAL '90 days',
        if_not_exists => TRUE
    );
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'brooder_actuator_log: retention policy skipped (%)', SQLERRM;
END $$;

-- ── Cleanup: cmd_ack write-amplification garbage in power_history ──────
-- Idempotent: after the first run the sources stop being written at all
-- (mark_acked / _sweep_once now resolve brooder_actuator_log instead).
DELETE FROM brooder_power_history
 WHERE source IN ('cmd_ack', 'cmd_ack_timeout');

DO $$ BEGIN
    RAISE NOTICE '=== Script 124: brooder_actuator_log created + cmd_ack garbage purged ===';
END $$;

COMMIT;
