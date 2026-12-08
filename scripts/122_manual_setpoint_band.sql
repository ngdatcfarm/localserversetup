-- 122: Manual setpoint operator band [28.0, 35.0] °C (spec 2026-12-05)
--
-- Operator rule: "không muốn nó quá 35 °C và nó không thể dưới 28 °C".
-- Applies ONLY to manual overrides (brooder_zones / brooder_heaters /
-- brooder_nodes .manual_setpoint). The automatic cascade (profile /
-- day-age SETPOINT_TABLE) still reaches 22 °C for week 4+ flocks — that
-- is legitimate husbandry, not a manual intervention.
--
-- Mirrors MANUAL_SP_MIN_C / MANUAL_SP_MAX_C in src/iot/brooder_service.py.
-- Pydantic already rejects out-of-band values (422); this is the DB layer
-- of the three-layer guard (Pydantic → service clamp → constraint).
--
-- Data cleanup first: the 22 °C rows are wizard-test residue from
-- 26-27/10/2026 (zones 49/50 + heaters 60/61/65). NULL = clear override,
-- which drops those zones back to the automatic profile/day-age cascade.

BEGIN;

-- 1) Purge out-of-band manual overrides (would violate the new check).
UPDATE brooder_zones  SET manual_setpoint = NULL, updated_at = NOW()
 WHERE manual_setpoint IS NOT NULL
   AND (manual_setpoint < 28.0 OR manual_setpoint > 35.0);

UPDATE brooder_heaters SET manual_setpoint = NULL, updated_at = NOW()
 WHERE manual_setpoint IS NOT NULL
   AND (manual_setpoint < 28.0 OR manual_setpoint > 35.0);

UPDATE brooder_nodes  SET manual_setpoint = NULL, updated_at = NOW()
 WHERE manual_setpoint IS NOT NULL
   AND (manual_setpoint < 28.0 OR manual_setpoint > 35.0);

-- 2) Tighten existing checks (were: 0..45).
DO $$ BEGIN
  ALTER TABLE brooder_zones
    DROP CONSTRAINT IF EXISTS brooder_zones_manual_setpoint_check,
    ADD CONSTRAINT brooder_zones_manual_setpoint_check
      CHECK (manual_setpoint IS NULL
             OR (manual_setpoint >= 28.0 AND manual_setpoint <= 35.0));
EXCEPTION WHEN OTHERS THEN NULL;
END $$;

DO $$ BEGIN
  ALTER TABLE brooder_heaters
    DROP CONSTRAINT IF EXISTS brooder_heaters_manual_setpoint_check,
    ADD CONSTRAINT brooder_heaters_manual_setpoint_check
      CHECK (manual_setpoint IS NULL
             OR (manual_setpoint >= 28.0 AND manual_setpoint <= 35.0));
EXCEPTION WHEN OTHERS THEN NULL;
END $$;

-- 3) brooder_nodes never had a check at all — add it.
DO $$ BEGIN
  ALTER TABLE brooder_nodes
    ADD CONSTRAINT brooder_nodes_manual_setpoint_check
      CHECK (manual_setpoint IS NULL
             OR (manual_setpoint >= 28.0 AND manual_setpoint <= 35.0));
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

COMMIT;
