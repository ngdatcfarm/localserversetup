-- 094_plus_time_source.sql
-- Date: 2026-09-29
-- Purpose: Extend brooder_power_history.source CHECK constraint to allow
--          the 'plus_time' value written by HeaterController when the
--          PLUS TIME mode is active. PLUS TIME is a new operator-toggleable
--          mode (scaffolding added 2026-09-29) intended to eventually host
--          a "super smooth PID" — for now, when active it runs the same PID
--          logic as default, just labels audit rows as 'plus_time' so the
--          operator can see when the mode was engaged in brooder-detail UI.
--
--          Without this, the audit row insert in _record_power_change() with
--          source='plus_time' raises CheckViolation, gets caught by
--          _record_power_change()'s try/except, and is logged at DEBUG only
--          — same silent-fail trap that bit boost (migration 088) and
--          standby (migration 089).
--
--          Idempotent: drops + recreates the constraint unconditionally.
--          Run via: python run_all_new_migrations.py

BEGIN;

DO $$ BEGIN
    ALTER TABLE brooder_power_history
        DROP CONSTRAINT brooder_power_history_source_check;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '094: constraint drop skipped (%)', SQLERRM;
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
            -- 2026-09-29: PLUS TIME mode (operator toggleable; currently runs
            -- same PID logic, future iteration will swap in "super smooth"
            -- PID tuning). When this mode is active, every PID source row
            -- is relabeled to 'plus_time' so the operator can verify in the
            -- brooder-detail UI timeline that PLUS TIME was engaged for the
            -- duration shown.
            'plus_time'
        ));
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '094: constraint add failed (%)', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 094: brooder_power_history source extended '
                 '(plus_time) ===';
END $$;

COMMIT;