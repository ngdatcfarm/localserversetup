-- 089_cho_ga_standby_source.sql
-- Date: 2026-09-28
-- Purpose: Extend brooder_power_history.source CHECK constraint to allow
--          the 'standby' value written by HeaterController._force_standby_publish
--          (persistent low-power "chờ gà" mode — opposite of boost).
--
--          Without this, the audit row insert in _force_standby_publish()
--          raises CheckViolation, gets caught by _record_power_change()'s
--          try/except, and is logged at DEBUG only — same silent-fail trap
--          that bit the boost feature (migration 088).
--
--          Idempotent: drops + recreates the constraint unconditionally.
--          Run via: python run_all_new_migrations.py

BEGIN;

DO $$ BEGIN
    ALTER TABLE brooder_power_history
        DROP CONSTRAINT brooder_power_history_source_check;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '089: constraint drop skipped (%)', SQLERRM;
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
            -- _force_standby_publish() writes this on activation +
            -- whenever the standby-driven power value differs from the
            -- last PID-driven value (zone settles into 10% override).
            'standby'
        ));
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '089: constraint add failed (%)', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 089: brooder_power_history source extended '
                 '(standby) ===';
END $$;

COMMIT;
