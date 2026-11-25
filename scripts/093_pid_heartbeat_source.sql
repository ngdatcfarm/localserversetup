-- 093_pid_heartbeat_source.sql
-- Date: 2026-09-28
-- Purpose: Extend brooder_power_history.source CHECK constraint to allow
--          the 'pid_heartbeat' value written by HeaterController._maybe_record_pid_heartbeat
--          (per-tick "I'm alive" audit row even when output % doesn't change).
--
--          Without this, the heartbeat insert raises CheckViolation, gets
--          caught by _record_power_change()'s try/except, and is logged at
--          DEBUG only — same silent-fail trap that bit the boost feature
--          (migration 088) and standby feature (migration 089).
--
--          The pid_heartbeat rows are NOT real changes — they're diagnostic
--          rows so the operator can confirm "PID is reading temp vs setpoint
--          even when output is stable". Distinguishing them from real-change
--          rows ('pid', 'boost', 'standby', etc.) lets the UI badge show
--          them as informational (gray-outline) instead of action-taken.
--
--          Cadence is controlled by env BROODER_PID_HEARTBEAT_S (default 30s).
--          Env var is read at module import — server restart required to tune.
--
--          Idempotent: drops + recreates the constraint unconditionally.
--          Run via: python run_all_new_migrations.py

BEGIN;

DO $$ BEGIN
    ALTER TABLE brooder_power_history
        DROP CONSTRAINT brooder_power_history_source_check;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '093: constraint drop skipped (%)', SQLERRM;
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
            -- 2026-09-28: PID heartbeat — diagnostic row written by
            -- _maybe_record_pid_heartbeat() every ~30s when PID is alive
            -- but output % hasn't changed (steady-state zone or
            -- clamped output). Lets the operator confirm PID is reading
            -- SP/input even when no action is taken.
            'pid_heartbeat'
        ));
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '093: constraint add failed (%)', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 093: brooder_power_history source extended '
                 '(pid_heartbeat) ===';
END $$;

COMMIT;
