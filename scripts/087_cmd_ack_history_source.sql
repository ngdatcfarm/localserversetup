-- 087_cmd_ack_history_source.sql
-- Date: 2026-09-27
-- Purpose: Extend brooder_power_history.source CHECK constraint to allow
--          the new cmd_ack / cmd_ack_timeout values written by the
--          CmdAckTracker (Phase 1 of end-to-end cmd_id + cmd_ack plan).
--
--          Without this, _record_power_change() silently catches the
--          constraint violation and DEBUG-logs it — no row written, no
--          audit trail of "did ESP32 actually receive this command?".
--
--          Idempotent: drops + recreates the constraint unconditionally
--          (safe because constraints are schema objects, not data).
--          Run via: python run_all_new_migrations.py

BEGIN;

DO $$ BEGIN
    ALTER TABLE brooder_power_history
        DROP CONSTRAINT brooder_power_history_source_check;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '087: constraint drop skipped (%)', SQLERRM;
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
            -- Phase 1 (2026-09-27): end-to-end cmd_id round-trip audit.
            -- cmd_ack          = ESP32 echoed back matching cmd_id
            -- cmd_ack_timeout  = no ack within CMD_ACK_TIMEOUT_S (5s)
            'cmd_ack',
            'cmd_ack_timeout'
        ));
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE '087: constraint add failed (%)', SQLERRM;
END $$;

DO $$ BEGIN
    RAISE NOTICE '=== Script 087: brooder_power_history source extended '
                 '(cmd_ack, cmd_ack_timeout) ===';
END $$;

COMMIT;