-- 103_manifest_far_gain.sql
-- Date: 2026-10-01
-- Purpose: add kp_far — a separate proportional gain for the far-from-
--          setpoint tier.
--
--          What prompted it, from the live zone 49 trace: temp 32.19,
--          setpoint 32.7, anchor 56%, dispatched 60%. The zone was half a
--          degree cold and the output was 0.3% from its target.
--
--          The tempting read is that the slew was throttling it. It was
--          not. At kp_manifest=12 a 0.5 °C error yields corr = 12 ×
--          (0.5 − 0.15) = +4.2%, so the target was 60.2 and the output
--          was already there. No slew cap binds when the target and the
--          output are 0.3% apart — raising the cap changes nothing, which
--          is exactly what happened.
--
--          One gain cannot serve both halves of the job. The near gain has
--          to stay low so the zone settles onto the anchor instead of
--          overshooting it; the far gain has to be high enough that a zone
--          genuinely away from target gets enough power to come back. So the
--          gain is split at the same fast_err_c the slew already uses, and
--          both read one tier decision so they cannot drift apart.
--
--          kp_far=40: at 0.5 °C cold that is +14%, at 1.0 °C +34%, still
--          inside corr_band_pct=60 and under max_output_pct=95.
--
--          Idempotent. Run via: python run_all_new_migrations.py

BEGIN;

ALTER TABLE brooder_manifest_tuning
    ADD COLUMN IF NOT EXISTS kp_far DOUBLE PRECISION;

-- Backfill NULLs without clobbering an operator's existing value.
UPDATE brooder_manifest_tuning
SET kp_far = COALESCE(kp_far, 40.0)
WHERE id = 1;

DO $$
BEGIN
    ALTER TABLE brooder_manifest_tuning
        ALTER COLUMN kp_far SET NOT NULL;
EXCEPTION WHEN others THEN
    RAISE NOTICE '103: could not tighten NOT NULL on kp_far (%)', SQLERRM;
END $$;

COMMENT ON COLUMN brooder_manifest_tuning.kp_far IS
    'Proportional gain used while |temperature − setpoint| >= fast_err_c. '
    'kp_manifest covers the near band. Splitting them is what lets the zone '
    'settle gently on the anchor and still recover promptly when it drifts.';

DO $$
BEGIN
    RAISE NOTICE '=== Script 103: MANIFEST far-tier gain ===';
END $$;

COMMIT;
