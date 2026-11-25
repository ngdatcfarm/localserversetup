-- 096: add trim_rate_pct to PLUS TIME tuning (2026-09-30)
--
-- The controller moved from a binary Zone1/Zone2 split to a continuous rate
-- law (src/iot/inverter_temp_controller.py). The drive channel now scales with
-- distance outside deadband_c, so the PID needs a separate, small ceiling that
-- applies EVERYWHERE — including inside the band — so a standing offset is
-- walked out by integral action instead of freezing the output.
--
-- trim_rate_pct is that ceiling (% per tick). The old code hard-froze ΔU=0
-- inside the deadband, which left the heater holding whatever level it
-- happened to be at; this is the "keep adjusting, but gently" knob.
--
-- Also re-seeds deadband_c / t_band_c to the semantics the new rate law
-- expects: deadband_c is the inner no-fast-drive radius, t_band_c is where
-- the full slew cap is reached. Existing rows keep their operator-tuned kp/ki/kd
-- and slew values.

DO $$ BEGIN
  ALTER TABLE brooder_plus_time_tuning
    ADD COLUMN IF NOT EXISTS trim_rate_pct DOUBLE PRECISION NOT NULL DEFAULT 2.0;
EXCEPTION WHEN others THEN NULL;
END $$;

-- Align the two band thresholds with the new continuous rate law. Only touches
-- zones still on the original 2026-09-29 values; rows the operator has since
-- tuned by hand are left alone.
UPDATE brooder_plus_time_tuning
   SET deadband_c = 0.20,
       t_band_c   = 0.80
 WHERE id = 1
   AND deadband_c = 0.12
   AND t_band_c   = 1.0;

BEGIN;
COMMIT;
