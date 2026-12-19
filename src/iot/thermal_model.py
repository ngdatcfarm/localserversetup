"""
Thermal model layer (S2, 2026-12-06) — pure, testable, NO side effects.

Two jobs:

1. ``fit_zone_model`` — OLS regression P% ~ (setpoint − t_ambient) on steady
   samples from a zone. Gives the "physics card": how many % of heater
   capacity the zone burns per °C of heating demand (b), plus the base load
   (a). Feeds feed-forward in S3's ThermalController.

2. ``classify_env`` — one-directional environment verdict per the operator
   spec (06/12): a hot afternoon is NEVER an alarm; only a genuine control
   failure at heating hours is. Classes:

   - ``env_hot``        — sun hours (9–14h, 19–21h VN) or ambient already
                          near setpoint with low power. Never alert.
   - ``capacity_gap``   — heaters pinned (P ≥ 92) yet still short > 0.5 °C.
                          Hardware ceiling, not a PID bug.
   - ``control_error``  — only inside the heating window (22–08h VN), power
                          in the modulating band (10, 92), still off target.
                          This is the class S3 exists to eliminate.
   - ``sensor_stale``   — telemetry older than the freshness bound.
   - ``ok``             — within tolerance.

Everything here is a plain function/dataclass so pytest needs neither DB
nor MQTT.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence

# ─── fit gates (plan S2) ───────────────────────────────────────
FIT_MIN_N = 200          # samples after the steady filter
FIT_MIN_R2 = 0.30        # below this the zone is not predictable enough
FIT_LOOKBACK_DAYS = 14   # rolling window for the daily fit job

# Steady-sample filter: power must be quiet for this long to count
STEADY_WINDOW_S = 600    # 10′
STEADY_MAX_DPCT = 1.0    # |ΔP| < 1% across the window

# ─── model lifecycle (S7, 2026-12-08) ──────────────────────────
# A fit describes ONE flock-era: litter state, bird mass, brooder area.
# z50 lesson (04/10): day-7 expansion changed the load step-wise — the old
# curve silently fed the wrong P_ff. Same class of error when a NEW flock
# starts after the fit (day-1 chicks ≠ day-20 birds). The nightly fit job
# refreshes during brooding, so age-gating also catches a broken job.
MODEL_STALE_MAX_AGE_D = FIT_LOOKBACK_DAYS   # 14 — same window the fit uses


def model_staleness(fit_at: Optional[datetime],
                    flock_started_at: Optional[datetime],
                    now: Optional[datetime] = None) -> Optional[str]:
    """Why the current model can NO LONGER be trusted (None = trustworthy).

    ``flock_started_at`` is the latest cycle start for the zone's barn —
    a model fitted BEFORE that date describes the previous flock.
    ``fit_at=None`` (legacy/manual rows) is treated as stale: better to
    degrade to HOLD than to trust an undated curve as feed-forward.
    """
    if fit_at is None:
        return "không rõ ngày fit — coi như model cũ"
    if now is None:
        now = datetime.now(timezone.utc)
    if (flock_started_at is not None
            and fit_at < flock_started_at):
        return "đàn mới bắt đầu SAU lần fit — đường cong tải đã đổi, cần đo lại"
    if (now - fit_at).total_seconds() >= MODEL_STALE_MAX_AGE_D * 86400:
        return f"model già quá {MODEL_STALE_MAX_AGE_D} ngày — job fit có thể đang chết"
    return None


# ─── classify_env thresholds ───────────────────────────────────
ENV_HOT_MORNING = (9, 14)    # VN hours [start, end) — nắng dội
ENV_HOT_EVENING = (19, 21)   # VN hours — nắng chiều muộn còn nóng
CAPACITY_GAP_POWER = 92.0    # P ≥ this → pinning ceiling
CAPACITY_GAP_DEFICIT = 0.5   # °C short of setpoint
HEATING_WINDOW = (22, 8)     # VN hours — đêm sưởi thật (wraps midnight)
CTRL_POWER_LOW = 10.0        # modulating band open bound
CTRL_POWER_HIGH = 92.0       # modulating band closed bound
SENSOR_STALE_S = 180.0       # telemetry older than this → sensor_stale
TOL_C = 0.5                  # |err| within this → ok

ENV_CLASSES = ("env_hot", "capacity_gap", "control_error", "sensor_stale", "ok")


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


# ─── zone model ────────────────────────────────────────────────
@dataclass
class ZoneModelFit:
    """P*(sp, t_amb) = a + b·(sp − t_amb), the zone's steady-state curve."""
    a_pct: float                 # base power at ΔT = 0
    b_pct_per_c: float           # extra % per °C of heating demand
    r2: float
    n: int
    age_band: Optional[str] = None
    source: str = "fit"          # fit | initial | manual
    fit_at: Optional[datetime] = None
    window_days: int = FIT_LOOKBACK_DAYS
    extras: Dict = field(default_factory=dict)

    def p_star(self, sp_c: float, t_amb_c: float) -> float:
        """Feed-forward power demand in %, clamped to the actuator range."""
        return clamp(self.a_pct + self.b_pct_per_c * (sp_c - t_amb_c), 0.0, 100.0)

    def to_dict(self) -> Dict:
        return {
            "a_pct": round(self.a_pct, 2),
            "b_pct_per_c": round(self.b_pct_per_c, 3),
            "r2": round(self.r2, 3),
            "n": self.n,
            "age_band": self.age_band,
            "source": self.source,
            "fit_at": self.fit_at.isoformat() if self.fit_at else None,
            "window_days": self.window_days,
        }


def _ols(xs: Sequence[float], ys: Sequence[float]):
    """Plain OLS slope/intercept + R². Returns None on degenerate input."""
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-9:                 # flat ΔT — nothing to regress on
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    b = sxy / sxx
    a = my - b * mx
    sse = sum((y - (a + b * x)) ** 2 for x, y in zip(xs, ys))
    sst = sum((y - my) ** 2 for y in ys)
    r2 = 1.0 - sse / sst if sst > 1e-9 else 0.0
    return a, b, r2


def is_steady(samples: Sequence[Dict], i: int,
              window_s: float = STEADY_WINDOW_S,
              max_dpct: float = STEADY_MAX_DPCT) -> bool:
    """True if power at index ``i`` was quiet for the preceding window.

    ``samples`` are dicts with ``ts`` (datetime, ascending) and
    ``power_pct`` (float). Index 0 is never steady (no history).
    """
    if i <= 0:
        return False
    t0 = samples[i]["ts"]
    p0 = samples[i]["power_pct"]
    if p0 is None:
        return False
    lo_p, hi_p = p0, p0
    for j in range(i - 1, -1, -1):
        dt = (t0 - samples[j]["ts"]).total_seconds()
        if dt > window_s:
            break
        pj = samples[j]["power_pct"]
        if pj is None:
            return False
        lo_p = min(lo_p, pj)
        hi_p = max(hi_p, pj)
    return (hi_p - lo_p) < max_dpct


def fit_zone_model(samples: Sequence[Dict], min_n: int = FIT_MIN_N,
                   min_r2: float = FIT_MIN_R2,
                   age_band: Optional[str] = None,
                   fit_at: Optional[datetime] = None) -> Optional[ZoneModelFit]:
    """Regress P ~ (sp − t_amb) over steady samples that are neither
    sun-fed (env_hot) nor hardware-censored (capacity_gap).

    Each sample: ``{ts, power_pct, sp_c, t_amb_c, env}`` (ts ascending).
    Returns None when gates fail (too few steady points or R² too low) —
    the caller keeps the previous model and records the reason.
    """
    xs: List[float] = []
    ys: List[float] = []
    for i, s in enumerate(samples):
        # 17/12: capacity_gap samples are CENSORED, not steady — the zone
        # sat flat at the ceiling while still cold (true demand > what the
        # heater can give), so (ΔT, 100%) is a lie about the curve and it
        # drags b down exactly at the large-ΔT end the model needs most.
        # env_hot stays excluded as before (sun-powered output). Genuine
        # "100 % holds setpoint" nights carry err ≈ 0 → not classified as
        # a gap → still count, which is the physics answer to "is 100 % a
        # legal hold level?" — yes, when the data says it holds.
        if s.get("env") in ("env_hot", "capacity_gap"):
            continue
        p = s.get("power_pct")
        sp = s.get("sp_c")
        amb = s.get("t_amb_c")
        if p is None or sp is None or amb is None:
            continue
        dT = sp - amb
        if dT <= 0:                 # no heating demand → not on the curve
            continue
        if not is_steady(samples, i):
            continue
        xs.append(dT)
        ys.append(float(p))
    if len(xs) < min_n:
        return None
    res = _ols(xs, ys)
    if res is None:
        return None
    a, b, r2 = res
    if r2 < min_r2 or b <= 0:       # negative slope = not a heating curve
        return None
    return ZoneModelFit(a_pct=a, b_pct_per_c=b, r2=r2, n=len(xs),
                        age_band=age_band, source="fit", fit_at=fit_at)


# ─── environment classification ────────────────────────────────
def _in_hour_window(hour: int, start: int, end: int) -> bool:
    """Half-open [start, end); wraps midnight when start > end."""
    if start <= end:
        return start <= hour < end
    return hour >= start or hour < end


def classify_env(now_vn: datetime, *, err_c: Optional[float] = None,
                 t_amb_c: Optional[float] = None, sp_c: Optional[float] = None,
                 p_avg: Optional[float] = None,
                 age_s: Optional[float] = None) -> str:
    """One-directional verdict — order matters (spec 06/12, guard 16/12).

    ``err_c`` is signed: setpoint − measured (positive = too cold).
    Sun-window check runs FIRST so a genuinely hot afternoon (err ≤ 0,
    or only a small deficit within ``TOL_C``) never reaches the alarm
    classes. The 16/12 guard stops that rule from masking a REAL winter
    deficit: sun hours + zone still clearly cold (err > TOL_C) → the sun
    is NOT carrying the load → fall through so the integral keeps
    learning. (Zone 234 case: 27.8 °C vs 33.5 °C target, 12:54 VN —
    old rule froze I at +5.2%, "auto" heated nothing.)
    """
    h = now_vn.hour
    # 1. Sun windows: 9–14h and 19–21h VN — nắng dội, nhưng chỉ khi
    #    zone thực sự đủ/nóng. Lạnh rõ (err > TOL_C) → nắng không gánh
    #    nổi → không được nhân nhượng, rơi qua để I học bù.
    if _in_hour_window(h, *ENV_HOT_MORNING) or _in_hour_window(h, *ENV_HOT_EVENING):
        if err_c is None or err_c <= TOL_C:
            return "env_hot"
    # 2. Stale telemetry beats any inference from numbers.
    if age_s is not None and age_s > SENSOR_STALE_S:
        return "sensor_stale"
    # 3. Ambient riding at/above setpoint with low power — trời ấm, zone ổn.
    if (t_amb_c is not None and sp_c is not None and p_avg is not None
            and t_amb_c >= sp_c - 0.5 and p_avg < 15.0):
        return "env_hot"
    # Deficit-based classes need an error reading (err > 0 = colder than sp).
    # 4. Pinned at the ceiling yet still short → hardware gap.
    if (p_avg is not None and err_c is not None
            and p_avg >= CAPACITY_GAP_POWER and err_c > CAPACITY_GAP_DEFICIT):
        return "capacity_gap"
    # 5. Real control error: night heating window, modulating power, off target.
    if (_in_hour_window(h, *HEATING_WINDOW) and err_c is not None
            and p_avg is not None
            and CTRL_POWER_LOW < p_avg < CTRL_POWER_HIGH
            and abs(err_c) > TOL_C):
        return "control_error"
    return "ok"


ENV_LABELS_VN = {
    "env_hot": "NÓNG DO TRỜI — không phải lỗi",
    "capacity_gap": "THIẾU NHIỆT — TRẦN PHẦN CỨNG",
    "control_error": "LỖI ĐIỀU KHIỂN",
    "sensor_stale": "CẢM BIẾN im lặng",
    # 16/12: 'ok' nghĩa là "không có cớ thời tiết / phần cứng — vòng
    # điều khiển đang chạy bình thường, I được tích". Không hàm ý đã đạt
    # setpoint; zone còn lạnh vẫn có thể ra 'ok' (và đó là lúc I học bù).
    "ok": "BÌNH THƯỜNG",
}
