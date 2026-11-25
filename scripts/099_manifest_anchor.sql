-- 099_manifest_anchor.sql
-- Date: 2026-10-01
-- Purpose: MANIFEST mode — the balanced-power anchor (P*).
--
--          Manifest holds heater power AROUND a known balanced operating
--          point instead of hunting for a setpoint and then falling to
--          0 %. This table stores that point, one row per zone, with two
--          sources:
--
--            'manual'  — the operator typed the value. It is the prior
--                        and the system never overwrites it; the online
--                        estimator still reports P*_measured alongside so
--                        the operator can compare.
--            'auto'    — the online estimator owns the row. The value is
--                        pulled toward the measured P* with a slow
--                        exponential rate (lambda_correction).
--
--          setpoint_at_anchor records the setpoint in force when the
--          anchor was last established. P* depends on temperature
--          (docs/plus-time-discussion-log.md §16.5), so once the current
--          setpoint drifts more than STALE_SETPOINT_C from that value the
--          auto-correction is suspended and the row is flagged — the
--          system does NOT silently rewrite the anchor.
--
--          Also: extend brooder_power_history.source to accept
--          'manifest'. _record_power_change() swallows CheckViolation at
--          DEBUG level, so enabling the mode before this migration runs
--          writes NO audit rows and shows NO error (see
--          docs/memory/brooder-constraints.md). This migration MUST run
--          before the operator enables MANIFEST on any zone.
--
--          Idempotent: drops + recreates the constraint unconditionally.
--          Run via: python run_all_new_migrations.py

BEGIN;

-- ── anchor table ────────────────────────────────────────────────────────
DO $$ BEGIN
    CREATE TABLE brooder_zone_anchor (
        zone_id            INTEGER PRIMARY KEY
                                  REFERENCES brooder_zones(id) ON DELETE CASCADE,
        p_star_pct         DOUBLE PRECISION NOT NULL,
        -- Raw output of the most recent online estimation, stored
        -- independently of p_star_pct so the operator can always see what
        -- the system believes against what the controller is running. On a
        -- 'manual' row the two are expected to differ and stay different:
        -- that gap is the whole point of showing both.
        p_star_measured    DOUBLE PRECISION,
        source             TEXT NOT NULL DEFAULT 'manual'
                                  CHECK (source IN ('manual', 'auto', 'initial')),
        -- Exponential pull rate toward the measured P*. 0.15 means the
        -- operator's value is treated as a prior that survives ~7
        -- consecutive agreeing measurements before it moves appreciably.
        lambda_correction  DOUBLE PRECISION NOT NULL DEFAULT 0.15,
        setpoint_at_anchor DOUBLE PRECISION,
        measured_at        TIMESTAMPTZ,
        -- Quality of the most recent estimation window that moved the
        -- anchor (R^2 of the local regression). NULL when never measured.
        r2                 DOUBLE PRECISION,
        notes              TEXT,
        updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_by         TEXT
    );
EXCEPTION WHEN duplicate_table THEN
    RAISE NOTICE '099: brooder_zone_anchor already exists';
END $$;

-- p_star_measured was added after the first run of this script, so the
-- CREATE above is a no-op on a database that already has the table.
-- Add it explicitly to let a re-run converge instead of silently leaving
-- the column missing.
ALTER TABLE brooder_zone_anchor
    ADD COLUMN IF NOT EXISTS p_star_measured DOUBLE PRECISION;

COMMENT ON TABLE brooder_zone_anchor IS
    'MANIFEST balanced-power anchor (P*) per zone. source=manual rows are '
    'operator-owned and never auto-rewritten; source=auto rows are pulled '
    'toward the online estimate at lambda_correction.';

COMMENT ON COLUMN brooder_zone_anchor.lambda_correction IS
    'Exponential pull rate p += lambda * (P*_measured - p). 0 disables pull.';

COMMENT ON COLUMN brooder_zone_anchor.setpoint_at_anchor IS
    'Setpoint in force when the anchor was last established. If the live '
    'setpoint drifts more than 0.5C from this, auto-correction is suspended '
    '(P* is temperature-dependent) and the UI shows a stale_setpoint flag.';

-- ── power history source: add 'manifest' ────────────────────────────────
DO $$ BEGIN
    ALTER TABLE brooder_power_history
        DROP CONSTRAINT brooder_power_history_source_check;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '099: constraint drop skipped (%)', SQLERRM;
END $$;

DO $$ BEGIN
    ALTER TABLE brooder_power_history
        ADD CONSTRAINT brooder_power_history_source_check
        CHECK (source IN (
            'pid',
            'setpoint_change',
            'mode_change',
            'manual_override',
            'heater_setpoint_change',
            'heater_mode_change',
            'cmd_ack',
            'cmd_ack_timeout',
            -- 2026-09-27: one-shot preheat boost (sấy trấu)
            'boost',
            -- 2026-09-28: persistent low-power standby (chờ gà)
            'standby',
            -- 2026-09-28: PID heartbeat (PID still running but output % unchanged)
            'pid_heartbeat',
            -- 2026-09-29: PLUS TIME mode
            'plus_time',
            -- 2026-10-01: MANIFEST mode (hold power around the balanced-
            -- power anchor P*, with proportional correction around it)
            'manifest'
        ));
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '099: constraint add failed (%)', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 099: brooder_zone_anchor + power source '
                 '''manifest'' ===';
END $$;

COMMIT;
