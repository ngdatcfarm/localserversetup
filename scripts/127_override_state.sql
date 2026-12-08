-- 127_override_state.sql
-- Date: 2026-12-06
-- Purpose: S4 — emergency powers survive restart ("chết im lặng" fix).
--
--   brooder_zone_override_state stores the operator's ACTIVE manual
--   overrides per zone: boost (now up to 4h / continuous with a deadman),
--   standby (chờ gà), test_mode (S2, open-loop experiment), and
--   emergency_stop (latched, release requires admin). Before S4 these
--   lived only in HeaterController dicts — a server restart silently
--   dropped them and the heaters went back to PID without anyone asking.
--
--   PK is (zone_id, kind) rather than zone_id alone: emergency_stop is
--   latched and must coexist with a still-running boost row (the stop
--   wins in dispatch, but the boost entry must survive so release is
--   honest about what resumes).
--
-- Idempotent. Run via: python run_all_new_migrations.py
--   or: docker exec -i cfarm-db psql -U cfarm -d cfarm_local < scripts/127_override_state.sql

BEGIN;

CREATE TABLE IF NOT EXISTS brooder_zone_override_state (
    zone_id             INTEGER NOT NULL
        REFERENCES brooder_zones(id) ON DELETE CASCADE,
    kind                VARCHAR(16) NOT NULL
        CHECK (kind IN ('boost', 'standby', 'test_mode', 'emergency_stop')),
    power_pct           SMALLINT CHECK (power_pct IS NULL OR power_pct BETWEEN 0 AND 100),
    until_at            TIMESTAMPTZ,          -- NULL = no auto-expiry (standby / estop)
    started_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ack_at              TIMESTAMPTZ,          -- deadman clock base: last operator ack
    deadman_reminded_at TIMESTAMPTZ,          -- 45' push already sent?
    activated_by        VARCHAR(64),
    note                TEXT,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (zone_id, kind)
);

-- One restore read per startup: whole table, tiny (< #zones × #kinds rows).
CREATE INDEX IF NOT EXISTS idx_bzos_kind
    ON brooder_zone_override_state (kind);

DO $$ BEGIN
    RAISE NOTICE '=== Script 127: brooder_zone_override_state created ===';
END $$;

COMMIT;
