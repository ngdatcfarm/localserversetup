-- 088_brooder_power_history_boost_source.sql
-- Date: 2026-09-27
-- Purpose: Extend brooder_power_history.source CHECK constraint to allow
--          the 'boost' value written by HeaterController._force_boost_publish
--          (one-shot preheat "sấy trấu" feature, Phase 1).
--
--          Without this, the audit row insert in _force_boost_publish()
--          raises CheckViolation, gets caught by _record_power_change()'s
--          try/except, and is logged at DEBUG only — so the operator sees
--          the boost power hit ESP32 but no row in the timeline showing
--          "source=boost, power=95%, note=one-shot preheat boost".
--
--          Discovered during Zone 50 end-to-end test (2026-09-27): boost
--          published correctly (cmd_ack rows show power=95%) but no
--          source=boost row in brooder_power_history. Manual INSERT with
--          source='boost' reproduces the CheckViolation.
--
--          Idempotent: drops + recreates the constraint unconditionally.
--          Run via: python run_all_new_migrations.py

BEGIN;

DO $$ BEGIN
    ALTER TABLE brooder_power_history
        DROP CONSTRAINT brooder_power_history_source_check;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '088: constraint drop skipped (%)', SQLERRM;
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
            -- 2026-09-27: one-shot preheat boost (sấy trấu).
            -- _force_boost_publish() writes this on activation + on
            -- the next telemetry-driven tick while the boost is active,
            -- so the timeline shows the operator's preheat intent even
            -- though the actual published value comes from the keepalive
            -- loop (which records source='cmd_ack' via the cmd_ack ack).
            'boost'
        ));
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '088: constraint add failed (%)', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 088: brooder_power_history source extended '
                 '(boost) ===';
END $$;

COMMIT;
