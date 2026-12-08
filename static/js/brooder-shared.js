/**
 * Brooder shared helpers — dùng chung cho các trang brooder
 * (brooder.js, brooder-detail.js, brooder-profiles*.js).
 *
 * Gom từ code trùng lặp giữa dashboard + detail (dọn FE 05/12/2026,
 * bản legacy đã xóa). CHỈ chứa hằng số + hàm thuần, không state.
 */

// ── Firmware safety caps ──────────────────────────────────────
// MAX_SAFE_C: firmware clamp setpoint thủ công ≤ 34.6 °C — slider FE
// không được cho vượt trần này.
// EMERGENCY_CUTOFF_MAX_C: trần cho emergency cutoff (over-temp latch).
export const MAX_SAFE_C = 34.6;
export const EMERGENCY_CUTOFF_MAX_C = 35.1;

// MANUAL_SP_*: dải cho phép khi người vận hành đặt setpoint THỦ CÔNG
// (spec 05/12/2026: không dưới 28, không quá 35). Mirror hằng số trong
// src/iot/brooder_service.py — backend cũng clamp + DB check constraint.
// Cascade tự động (profile/day-age) KHÔNG bị kẹp dải này.
export const MANUAL_SP_MIN_C = 28.0;
export const MANUAL_SP_MAX_C = 35.0;

// ── Chart geometry (SVG line/area charts) ─────────────────────
export const CHART_W = 720;
export const CHART_H = 220;
export const CHART_PAD = { l: 36, r: 36, t: 12, b: 32 };

export function buildChartPath(samples, accessor, yMin, yMax) {
    if (!samples.length) return { line: '', area: '', points: [] };
    const innerW = CHART_W - CHART_PAD.l - CHART_PAD.r;
    const innerH = CHART_H - CHART_PAD.t - CHART_PAD.b;
    const t0 = new Date(samples[0].time).getTime();
    const t1 = new Date(samples[samples.length - 1].time).getTime();
    const tSpan = Math.max(1, t1 - t0);
    const points = samples.map(s => {
        const x = CHART_PAD.l
            + ((new Date(s.time).getTime() - t0) / tSpan) * innerW;
        const v = accessor(s);
        const y = CHART_PAD.t + innerH - ((v - yMin) / (yMax - yMin)) * innerH;
        return { x, y, v };
    });
    const line = 'M ' + points.map(p => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(' L ');
    const baseline = CHART_PAD.t + innerH;
    const area = line
        + ` L ${points[points.length - 1].x.toFixed(1)},${baseline}`
        + ` L ${points[0].x.toFixed(1)},${baseline} Z`;
    return { line, area, points };
}

// ── "last seen" humanizer + freshness bucket ──────────────────
// Server returns `last_seen_seconds` (null when never seen).
//   <2 min   = green   (just talked)
//   2-15 min = yellow  (quiet but not concerning)
//   >15 min  = red     (something is wrong)
//   null     = gray    (never reported)
export function secondsToRelString(sec) {
    if (sec < 60)        return sec + ' giây trước';
    if (sec < 3600)      return Math.floor(sec / 60) + ' phút trước';
    if (sec < 86400)     return Math.floor(sec / 3600) + ' giờ trước';
    return Math.floor(sec / 86400) + ' ngày trước';
}

export function formatLastSeen(seconds) {
    if (seconds === null || seconds === undefined) return '— chưa có dữ liệu';
    return secondsToRelString(seconds);
}

export function lastSeenClass(seconds) {
    if (seconds === null || seconds === undefined) return 'cf-badge-gray';
    if (seconds < 120)   return 'cf-badge-green';   // <2 min
    if (seconds < 900)   return 'cf-badge-yellow';  // 2-15 min
    return 'cf-badge-red';                          // >15 min
}

// ── Day-age quick-pick presets ────────────────────────────────
// Mirrors SETPOINT_TABLE in src/iot/brooder_service.py:50-57.
// Simulator page (brooder-profile-simulator.js) cũng dựa trên bảng này
// khi sinh setpoint mặc định — sửa ở đây thì đối chiếu cả hai nơi.
export const SETPOINT_TABLE = [
    { label: '1-3 ngày',   value: 33.5, note: 'preset 1-3 ngày tuổi' },
    { label: '4-7 ngày',   value: 32.0, note: 'preset 4-7 ngày tuổi' },
    { label: '8-14 ngày',  value: 29.5, note: 'preset 8-14 ngày tuổi' },
    { label: '15-21 ngày', value: 27.0, note: 'preset 15-21 ngày tuổi' },
    { label: '22-28 ngày', value: 25.0, note: 'preset 22-28 ngày tuổi' },
    { label: '29+ ngày',   value: 22.0, note: 'preset 29+ ngày (ngừng úm)' },
];

// Chỉ preset nằm trong dải manual [28, 35] được phép làm quick-pick
// override. Bands lạnh hơn (15-21 / 22-28 / 29+ ngày) do cascade tự động
// (profile/day-age) lo — manual không chạm tới (spec 05/12/2026).
export const MANUAL_PRESETS = SETPOINT_TABLE.filter(
    p => p.value >= MANUAL_SP_MIN_C && p.value <= MANUAL_SP_MAX_C);
