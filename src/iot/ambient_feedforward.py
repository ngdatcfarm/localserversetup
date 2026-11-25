"""Ambient feedforward for the MANIFEST anchor — a bias term, nothing more.

    P*_eff = P*_anchor + k · (T_ref − T_ambient)

Note the order of the difference. The gain `k` is bounded to [0, 4] —
deliberately, so a single field can never be used to invert the
relationship. That bound fixes the sign: with `k·(T_ambient − T_ref)` a
colder day would produce a *negative* correction, i.e. less heater on the
coldest nights, which is exactly backwards. Written as `T_ref − T_ambient`
the term is positive below the reference (more heat lost, more power) and
negative above it, and the non-negativity of `k` is what guarantees the
direction rather than leaving it to a sign someone can typo.

WHY A SHARED BIAS AND NOT A NEW P* FORMULA
------------------------------------------
The obvious move is to replace the anchor with the old
`P* = 393.2 − 11.7·T_ambient`. That coefficient does not survive contact
with the data. It was fit on 44 hourly points that were the same daily
curve sampled three times, so hour-of-day and outdoor temperature were
collinear — the fit could not tell "heat leaked through the wall" apart
from "everything moves with the hour". The arithmetic also fails: 11.7 %/°C
over an 8 °C night is +94%, essentially the entire power range, for a
barn with walls. And against the live zone it predicts 59.7% at 28.5 °C
ambient where the zone actually holds 45–47%.

So `k` is not 11.7 and is not 393.2-derived. It starts at **0.0**, and at
0.0 this whole module returns 0.0% for every input. The round that
introduced it changed no power output at all; it built the pipe and started
filling it. `brooder_ambient_log` is collecting the matched-hour, multi-day
observations that a real coefficient needs. Raise `k` only from that
evidence.

WHY THE BIAS IS SEPARATE FROM THE CONTROLLER
--------------------------------------------
The bias is added to the anchor *before* `ManifestController.__call__`
sees it. `inverter_temp_controller.py` is untouched and the control law is
untouched: the bias is feedforward, not feedback. That matters because the
controller's deadband and slew already express what should happen when the
zone is off target. Folding ambient into its error term would put two
different opinions about the same zone into one loop and make the slew
meaningless.

The clamp is the safety rail. There is one outdoor temperature for the
whole site — one sky, one wall thickness, one wind — so the correction is a
single number shared by every zone, and a hard cap means a bad reading, a
stale reading or a genuinely extreme day cannot swing a heater across its
whole range.

Kept as pure functions with no database access so the arithmetic can be
tested without standing up the service.
"""

from typing import Optional

#: Hard cap on |bias|, in percent of power. A barn does not need more than
#: ~15 points of correction for a day/night swing; anything past that is a
#: bad reading rather than a real heat-loss term.
AMBIENT_BIAS_CLAMP_PCT = 15.0


def compute_bias(t_ambient_c: Optional[float],
                 t_ref_c: Optional[float],
                 gain: float,
                 clamp_pct: float = AMBIENT_BIAS_CLAMP_PCT) -> float:
    """Percent of power to add to the anchor, given the outdoor reading.

    Returns 0.0 whenever any input is missing or the feature is off. That
    is not defensive padding — it is the contract. `gain = 0` is the
    shipped configuration, and a bias of exactly 0.0 is what makes this
    round a physical no-op: the dispatched power is bit-for-bit what it
    was before the pipe existed.

    The sign: `t_ambient < t_ref` (colder outside than the reference
    average) yields a positive bias, because the barn loses heat faster
    and needs more power to hold the same temperature. This holds for
    every `gain >= 0`, which is the only range the tuning bound allows.

    `t_ref_c` is only meaningful when `gain > 0`. Callers are expected to
    skip computing the 7-day average entirely in that case; passing None
    here costs nothing but the caller should not have paid for it.
    """
    if not gain:
        return 0.0
    if t_ambient_c is None or t_ref_c is None:
        return 0.0
    bias = float(gain) * (float(t_ref_c) - float(t_ambient_c))
    if bias > clamp_pct:
        return float(clamp_pct)
    if bias < -clamp_pct:
        return -float(clamp_pct)
    return bias
