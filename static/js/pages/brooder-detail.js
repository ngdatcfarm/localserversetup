/**
 * Brooder Zone Detail — Phase D.
 *
 * Sections (per docs/ui_style_guide.md §4.3 detail page):
 *   1. Header bar (back + zone name + status pill)
 *   2. KPI grid (4 cards): zone temp, setpoint, total power%, online heaters
 *   3. Members section (NEW): ESP32 brooders + SHT40 + mode + online dot
 *   4. Zone sensors: attached sensors table with weight/label
 *   5. Heaters section (NEW): per-channel table with current power + add/edit
 *   6. Available members panel: barn ESPs not yet in zone
 *   7. Available heater channels panel: (device, channel) not yet assigned
 *   8. Manual override + Fallback delta (2-col grid)
 *   9. 24h chart (zone temp + total power + per-heater thin lines)
 *   10. Audit log (zone_setpoint_history)
 *
 * Props: { id: Number } (zone ID)
 */

import {
    buildChartPath, CHART_W, CHART_H, CHART_PAD,
    secondsToRelString, formatLastSeen, lastSeenClass,
    MANUAL_PRESETS as dayAgePresets,
    MANUAL_SP_MIN_C, MANUAL_SP_MAX_C,
} from '../brooder-shared.js';

const { ref, reactive, computed, onMounted, onUnmounted, watch } = Vue;


export default {
    props: {
        id: { type: [Number, String], required: true },
    },
    setup(props) {
        const zoneId = computed(() => Number(props.id));

        // ── State ─────────────────────────────────────────────
        const zone = ref(null);
        const members = ref([]);
        const heaters = ref([]);
        const sensors = ref([]);
        const availableMembers = ref([]);
        const availableHeaterChannels = ref([]);
        const history = ref([]);
        const telemetry = ref({ zone_temp: [], total_power: [], per_heater: {} });
        // Server activities — raw rows from brooder_power_history for this zone.
        // Lets the operator see WHY each heater was last commanded, not just the
        // current % from the in-memory Heater cache.
        const powerHistory = ref([]);
        const loading = ref(true);
        const refreshing = ref(false);
        const lastUpdated = ref(null);

        // Manual override form
        const manualEnabled = ref(false);
        const manualTemp = ref(30.0);
        const manualNote = ref('');
        const submittingOverride = ref(false);

        // Fallback delta form
        const fallbackDelta = ref(0.0);
        const savingDelta = ref(false);

        // Heater edit modal
        const heaterEditOpen = ref(false);
        const heaterEditTarget = ref(null);  // existing heater or null for new
        // Heater delete confirm (modal thay native confirm — style guide)
        const heaterToDelete = ref(null);    // heater đang chờ xác nhận gỡ
        const heaterEditForm = reactive({
            device_code: '',
            channel: 1,
            label: '',
            max_power_w: 1500.0,
            enabled: true,
        });
        const heaterEditSaving = ref(false);

        // Phase C — per-heater override modal (setpoint + delta). Distinct
        // from the existing zone-level manual override / fallback-delta cards
        // (which remain for backward-compat fan-out shims).
        const heaterOverrideOpen = ref(false);
        const heaterOverrideTarget = ref(null);  // heater being edited
        const heaterOverrideForm = reactive({
            manual_setpoint: 33.0,
            fallback_delta_c: 0.0,
            note: '',
        });
        const heaterOverrideSaving = ref(false);
        const sensorAssignBusy = ref(false);

        // Sensor add form
        const zsAddOpen = ref(false);
        const zsAddSensor = ref('');
        const zsAddSubSensor = ref('a');
        const zsAddWeight = ref(1.0);
        const zsAddLabel = ref('');
        const zsCandidates = ref([]);
        const zsAvailableSubs = ref([]);
        const zsSaving = ref(false);
        // 2026-09-27: track attached (device_code, sub_sensor) tuples instead
        // of just device_code. Without this, a dual-SHT40 device already
        // attached via sub=B would be hidden from the dropdown entirely,
        // preventing the operator from adding the OTHER sub (e.g. sub=A).
        // The sub-sensor picker now filters out already-attached subs.
        const attachedSubs = computed(() => {
            return new Set(
                sensors.value.map(s => `${s.sensor_device_code}::${s.sub_sensor || 'a'}`)
            );
        });
        const availableCandidates = computed(() => {
            // Show ALL barn candidates. The sub-sensor picker will hide
            // already-attached subs and disable Lưu when nothing left to add.
            // (Filtering by device_code here was the original bug — see above.)
            return zsCandidates.value;
        });
        // Temperature sub-sensors of the selected device that are NOT yet
        // attached to this zone. Drives the picker visibility + Lưu gate.
        const availableTempSubs = computed(() => {
            if (!zsAddSensor.value) return [];
            return zsAvailableSubs.value
                .filter(s => s.sensor_type === 'temperature')
                .filter(s => !attachedSubs.value.has(
                    `${zsAddSensor.value}::${s.sub_sensor || 'a'}`
                ));
        });
        // Lưu-button gate: must have a device AND either (single-sub device)
        // or (multi-sub device with at least one un-attached sub selected).
        const canAddSelected = computed(() => {
            if (!zsAddSensor.value) return false;
            const tempSubs = zsAvailableSubs.value.filter(s => s.sensor_type === 'temperature');
            // Single-sub device: always OK (no picker shown, defaults to 'a').
            if (tempSubs.length <= 1) return true;
            // Multi-sub device: must have at least one un-attached sub to pick.
            return availableTempSubs.value.length > 0;
        });

        // Dải manual override của operator (spec 05/12/2026): 28–35 °C.
        // Backend clamp + Pydantic + DB constraint cùng một dải — FE chỉ
        // là lớp chặn sớm. Cold regimes (< 28) thuộc cascade tự động.
        const TEMP_MIN = MANUAL_SP_MIN_C;
        const TEMP_MAX = MANUAL_SP_MAX_C;
        const DELTA_MIN = -5.0;
        const DELTA_MAX = 5.0;

        // Day-age quick-pick chips — SETPOINT_TABLE import từ
        // brooder-shared.js (mirror của src/iot/brooder_service.py:50-57).
        // Click a chip to lock the zone setpoint to the recommended
        // temperature for that age band; ESPs receive the value via the
        // retained MQTT /setpoint topic and the audit row is auto-tagged
        // with the band name.
        async function applyPreset(preset) {
            // One-click apply: enable override, set value, save with the
            // preset's auto-tagged audit note. Skipped if a save is in flight
            // or the value falls outside the slider range (shouldn't happen —
            // dayAgePresets = MANUAL_PRESETS, already filtered to [28, 35]).
            if (!zone.value || submittingOverride.value) return;
            if (preset.value < TEMP_MIN || preset.value > TEMP_MAX) {
                showToast(`Setpoint ${preset.value}°C ngoài khoảng ${TEMP_MIN}-${TEMP_MAX}°C`, 'error');
                return;
            }
            manualTemp.value = preset.value;
            manualEnabled.value = true;
            manualNote.value = preset.note;
            await saveOverride();
        }

        // ── Polling (S5: 1 dashboard call / 5s, not 10 chained calls) ──
        let pollTimer = null;      // refreshLive — 5s
        let telemetryTimer = null; // 24h chart — 60s (heavy hypertable read)
        let pollTicks = 0;
        const pollError = ref(null);   // nuốt lỗi → banner nhỏ cạnh nút Tải lại

        // Phân phối payload dashboard vào các ref hiện có. Toàn bộ state
        // live (zone/members/heaters/boost/standby/manifest/thermal/estop/
        // test) nằm trong MỘT response — không còn race giữa các call.
        function applyDashboard(d) {
            zone.value = d.zone;
            members.value = d.members || [];
            heaters.value = d.heaters || [];
            computeAvailableHeaterChannels();
            applyBoostState(d.boost);
            applyStandbyState(d.standby);
            applyManifestState(d.manifest);
            applyThermalState(d.thermal);
            applyEstopState(d.emergency_stop);
            applyTestModeState(d.test_mode);
            applyWeanState(d.wean);
            controllerOwner.value = d.controller_owner || 'PLUS_TIME';
        }

        async function fetchAll() {
            // Mount / reload: dashboard (nội bộ refreshLive) + các loader
            // tần suất thấp chạy song song.
            await refreshLive();
            await Promise.all([
                loadSensors(),
                loadHistory(),
                loadTelemetry(),
                loadAvailableMembers(),
            ]);
            lastUpdated.value = new Date();
        }
        async function refreshLive() {
            try {
                const d = await API.brooder.zones.dashboard(zoneId.value);
                applyDashboard(d);
                pollError.value = null;
                lastUpdated.value = new Date();
                // Low-freq side-polls every 3rd tick (15s): outdoor sensor
                // and the server-activities feed (hypertable-backed).
                pollTicks += 1;
                if (pollTicks % 3 === 0) {
                    syncEvOutdoor();
                    loadPowerHistory();
                }
            } catch (e) {
                console.warn('zone dashboard refresh error:', e);
                pollError.value = e.message || String(e);
            }
        }
        function startPolling() {
            stopPolling();
            pollTimer = setInterval(refreshLive, 5000);
            telemetryTimer = setInterval(loadTelemetry, 60000);
        }
        function stopPolling() {
            if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
            if (telemetryTimer) { clearInterval(telemetryTimer); telemetryTimer = null; }
        }

        function backToBrooder() {
            // `router` lives in app.js module scope (invisible from here).
            // window.location.hash always works in browser context and
            // Vue Router picks up the #/brooder hash to navigate.
            window.location.hash = '#/brooder';
        }

        // ── Section loaders ───────────────────────────────────
        // Members + heaters come from the dashboard poll now (in-memory
        // overlay — the split endpoints read the same objects). Only the
        // available-members list (wizard-ish, rarely changes) has its own
        // loader, run on mount + after member add/remove.
        async function loadAvailableMembers() {
            try {
                const bid = zone.value?.barn_id;
                const r = await API.brooder.zones.members.listAvailable(
                    zoneId.value, { barn_id: bid || null },
                );
                availableMembers.value = r.members || [];
            } catch (e) { availableMembers.value = []; }
        }
        // refreshLive + (khi member thay đổi) nạp lại danh sách ESP khả dụng
        async function refreshWithAvailable() {
            await refreshLive();
            await loadAvailableMembers();
        }
        function computeAvailableHeaterChannels() {
            const assigned = new Set(heaters.value.map(h => `${h.device_code}#${h.channel}`));
            const avail = [];
            for (const m of members.value) {
                for (const ch of [1, 2]) {
                    const key = `${m.device_code}#${ch}`;
                    if (!assigned.has(key)) {
                        avail.push({ device_code: m.device_code, channel: ch });
                    }
                }
            }
            availableHeaterChannels.value = avail;
        }
        // Loader fail → set pollError (banner cạnh nút Tải lại) — không im
        // lặng nuốt lỗi nữa. Loader nào cũng-safe: data cũ giữ nguyên.
        function noteLoaderError(where, e) {
            console.warn(`brooder detail ${where} error:`, e);
            pollError.value = `${where}: ${e.message || e}`;
        }
        async function loadSensors() {
            try {
                const r = await API.brooder.zones.sensors.list(zoneId.value);
                sensors.value = r.zone_sensors || [];
            } catch (e) { sensors.value = []; noteLoaderError('sensors', e); }
        }
        async function loadHistory() {
            try {
                const r = await API.brooder.zones.setpointHistory(zoneId.value, 20);
                history.value = r.history || [];
            } catch (e) { history.value = []; noteLoaderError('history', e); }
        }
        async function loadTelemetry() {
            try {
                const r = await API.brooder.zones.telemetry(zoneId.value, 24);
                telemetry.value = {
                    zone_temp:   r.zone_temp || [],
                    total_power: r.total_power || [],
                    per_heater:  r.per_heater || {},
                };
            } catch (e) {
                telemetry.value = { zone_temp: [], total_power: [], per_heater: {} };
                noteLoaderError('telemetry', e);
            }
        }
        async function loadPowerHistory() {
            // Server-side 5s cache; polled every 15s now (3rd dashboard tick).
            try {
                const r = await API.brooder.zones.heaters.powerHistory(zoneId.value, 20);
                powerHistory.value = r.rows || [];
            } catch (e) { powerHistory.value = []; noteLoaderError('activities', e); }
        }
        // "X phút trước" formatter for power-history rows (created_at ISO
        // string). secondsToRelString() import từ brooder-shared.js —
        // dùng chung bucket với formatLastSeen() nên hai nơi luôn sync.
        function relTime(iso) {
            if (!iso) return '—';
            const ms = Date.now() - new Date(iso).getTime();
            if (Number.isNaN(ms)) return '—';
            if (ms < 0)   return 'vừa xong';
            return secondsToRelString(Math.floor(ms / 1000));
        }
        // Source badge color — pid = gray (recurring), setpoint/manual = colored.
        // Returns the cf-badge class string for a given source value.
        function powerSourceClass(src) {
            switch (src) {
                case 'pid':                       return 'cf-badge-gray';
                case 'pid_heartbeat':             return 'cf-badge-gray-outline';
                case 'setpoint_change':           return 'cf-badge-blue';
                case 'mode_change':               return 'cf-badge-purple';
                case 'manual_override':           return 'cf-badge-yellow';
                case 'heater_setpoint_change':    return 'cf-badge-blue';
                case 'heater_mode_change':        return 'cf-badge-purple';
                case 'plus_time':                 return 'cf-badge-purple-outline';
                case 'manifest':                  return 'cf-badge-green';
                default:                          return 'cf-badge-gray';
            }
        }
        // Source tooltip text — human-readable explanation for each source
        // value shown on hover of the "Lý do" badge in the power-history table.
        // Lookup map (vs nested ternary) so we can extend without rewriting.
        const sourceTooltips = {
            'pid':                    'PID tự động: server đã tính output dựa trên PID input vs setpoint',
            'pid_heartbeat':          'PID heartbeat: vòng lặp PID còn chạy, output không đổi vì zone đang đủ ấm (hoặc clamped)',
            'manual_override':        'Operator vừa bật/tắt manual override cho heater',
            'heater_setpoint_change': 'Setpoint vừa thay đổi — PID chạy lại với giá trị mới',
            'setpoint_change':        'Setpoint zone vừa thay đổi',
            'heater_mode_change':     'ESP32 vừa đổi chế độ (normal/failsafe/offline)',
            'mode_change':            'Zone mode vừa thay đổi',
            'boost':                  'One-shot preheat boost đang active',
            'standby':                'Chờ gà — low-power standby mode',
            'plus_time':              'PLUS TIME (bộ điều khiển mặc định) đang chạy',
            'manifest':               'MANIFEST — giữ công suất quanh điểm cân bằng P*, hiệu chỉnh quanh nó',
            'cmd_ack':                'Firmware ack lệnh /power',
            'cmd_ack_timeout':        'Firmware không ack lệnh /power trong timeout',
        };
        function sourceTooltip(src) {
            return sourceTooltips[src] || 'Sự kiện server-side khác';
        }
        // Power % badge color — 0 = green (at/above setpoint, idling),
        // 1-50 = yellow (warming), 51-100 = orange/red (working hard).
        function powerPctClass(pct) {
            if (pct == null)            return 'cf-badge-gray';
            if (pct === 0)              return 'cf-badge-green';
            if (pct < 50)               return 'cf-badge-yellow';
            if (pct < 90)               return 'cf-badge-orange';
            return 'cf-badge-red';
        }
        async function loadCandidates() {
            try {
                const bid = zone.value?.barn_id;
                const r = await API.brooder.listAvailableSensors(bid);
                zsCandidates.value = r.sensors || [];
            } catch (e) { zsCandidates.value = []; }
        }

        async function reloadAll() {
            try {
                refreshing.value = true;
                await fetchAll();
            } finally {
                refreshing.value = false;
            }
        }

        // ── Manual override ───────────────────────────────────
        function syncManualFormToZone() {
            if (!zone.value) return;
            manualEnabled.value = zone.value.manual_setpoint != null;
            manualTemp.value = zone.value.manual_setpoint
                            ?? zone.value.effective_setpoint
                            ?? 30.0;
            fallbackDelta.value = zone.value.fallback_delta_c ?? 0.0;
        }
        async function saveOverride() {
            if (!zone.value) return;
            if (!manualEnabled.value) {
                return clearOverride();
            }
            if (manualTemp.value < TEMP_MIN || manualTemp.value > TEMP_MAX) {
                showToast(`Setpoint phải trong khoảng ${TEMP_MIN}-${TEMP_MAX}°C`, 'error');
                return;
            }
            try {
                submittingOverride.value = true;
                await API.brooder.zones.setSetpoint(
                    zoneId.value,
                    Number(manualTemp.value.toFixed(1)),
                    manualNote.value || null,
                );
                showToast(`Đã đặt setpoint zone ${manualTemp.value.toFixed(1)}°C`, 'success');
                manualNote.value = '';
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                submittingOverride.value = false;
            }
        }
        async function clearOverride() {
            if (!zone.value) return;
            try {
                submittingOverride.value = true;
                await API.brooder.zones.setSetpoint(
                    zoneId.value, null, manualNote.value || null,
                );
                showToast('Đã xoá manual override — về chế độ auto', 'success');
                manualEnabled.value = false;
                manualNote.value = '';
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                submittingOverride.value = false;
            }
        }
        async function saveFallbackDelta() {
            if (!zone.value) return;
            const v = Number(fallbackDelta.value);
            if (v < DELTA_MIN || v > DELTA_MAX) {
                showToast(`Delta phải trong khoảng ${DELTA_MIN} → ${DELTA_MAX}°C`, 'error');
                return;
            }
            try {
                savingDelta.value = true;
                await API.brooder.zones.setFallbackDelta(zoneId.value, v);
                showToast(`Đã lưu fallback delta ${v.toFixed(2)}°C`, 'success');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                savingDelta.value = false;
            }
        }

        // ── One-shot preheat boost (sấy trấu) ────────────────
        // Forces every enabled heater in the zone to a fixed % for up to
        // 60s, then automatically returns control to PID. Polls /boost
        // GET every second while active so the countdown stays accurate
        // without re-pinging the API on the tick.
        const boostActive = ref(false);
        const boostPower = ref(95);
        const boostSecondsLeft = ref(0);
        const boostBusy = ref(false);
        let boostTimer = null;

        // Custom-boost modal (2026-12-15 — cho phép ≤12h + continuous).
        const boostModalOpen = ref(false);
        const boostModalPower = ref(95);
        const boostDurationMin = ref(5);
        const boostContinuous = ref(false);

        // 43200s = 12h — API upper bound. Continuous mode server-side backstop
        // vẫn 4h, duration_s chỉ là hint khi continuous=true.
        const BOOST_MAX_S = 43200;

        function fmtBoostDuration(secTotal) {
            const s = Math.max(0, Math.round(Number(secTotal) || 0));
            if (s >= 3600) {
                const h = Math.floor(s / 3600);
                const m = Math.floor((s % 3600) / 60);
                return m > 0 ? h + 'h ' + m + 'm' : h + 'h';
            }
            if (s >= 60) {
                const m = Math.floor(s / 60);
                const r = s % 60;
                return r > 0 ? m + 'm ' + r + 's' : m + 'm';
            }
            return s + 's';
        }

        function openBoostModal() {
            boostModalOpen.value = true;
        }

        async function submitCustomBoost() {
            if (boostBusy.value) return;
            const pct = Number(boostModalPower.value) || 0;
            if (pct < 1 || pct > 100) {
                showToast('Công suất phải từ 1 đến 100%', 'error');
                return;
            }
            let durationS;
            if (boostContinuous.value) {
                durationS = BOOST_MAX_S; // server sẽ dùng backstop 4h khi continuous=true
            } else {
                const min = Number(boostDurationMin.value) || 0;
                const s = Math.round(min * 60);
                if (s < 1 || s > BOOST_MAX_S) {
                    showToast(
                        'Thời lượng phải từ 1 phút đến ' +
                        (BOOST_MAX_S / 60) + ' phút (≤12h)',
                        'error',
                    );
                    return;
                }
                durationS = s;
            }
            try {
                boostBusy.value = true;
                const r = await API.brooder.zones.boost(
                    zoneId.value, durationS, pct, boostContinuous.value,
                );
                if (r.boost_active) {
                    boostActive.value = true;
                    boostPower.value = r.boost_power_pct;
                    boostSecondsLeft.value = r.seconds_remaining;
                    showToast(
                        'Đang gia nhiệt ' + r.boost_power_pct + '% · '
                        + (boostContinuous.value
                            ? 'continuous (deadman 4h)'
                            : fmtBoostDuration(r.seconds_remaining)),
                        'success',
                    );
                    startBoostCountdown();
                }
                boostModalOpen.value = false;
                await refreshLive();
            } catch (e) {
                showToast('Lỗi: ' + e.message, 'error');
            } finally {
                boostBusy.value = false;
            }
        }

        async function startBoost(durationS, powerPct) {
            if (boostBusy.value) return;
            try {
                boostBusy.value = true;
                const r = await API.brooder.zones.boost(
                    zoneId.value, durationS, powerPct,
                );
                if (r.boost_active) {
                    boostActive.value = true;
                    boostPower.value = r.boost_power_pct;
                    boostSecondsLeft.value = r.seconds_remaining;
                    showToast(
                        `Đang gia nhiệt nhanh ${r.boost_power_pct}% / `
                        + `${r.seconds_remaining}s`,
                        'success',
                    );
                    startBoostCountdown();
                }
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                boostBusy.value = false;
            }
        }
        async function cancelBoost() {
            if (boostBusy.value) return;
            try {
                boostBusy.value = true;
                await API.brooder.zones.boost(zoneId.value, 0, 0);
                boostActive.value = false;
                boostSecondsLeft.value = 0;
                stopBoostCountdown();
                showToast('Đã huỷ gia nhiệt nhanh — về PID', 'info');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                boostBusy.value = false;
            }
        }
        // S5: đếm ngược TRỪ CỤC BỘ từ seconds_remaining của poll 5s —
        // không còn HTTP mỗi giây. Hết boost → refreshLive xác nhận với
        // server (applyBoostState sẽ tắt badge nếu server đã clear).
        function startBoostCountdown() {
            stopBoostCountdown();
            boostTimer = setInterval(async () => {
                if (boostSecondsLeft.value > 1) {
                    boostSecondsLeft.value -= 1;
                    return;
                }
                boostSecondsLeft.value = 0;
                stopBoostCountdown();
                await refreshLive();
                if (!boostActive.value) {
                    showToast('Hết thời gian gia nhiệt nhanh — về PID', 'info');
                }
            }, 1000);
        }
        function stopBoostCountdown() {
            if (boostTimer) {
                clearInterval(boostTimer);
                boostTimer = null;
            }
        }
        // Make sure the countdowns are torn down if the user navigates away
        // mid-boost/mid-test — otherwise the intervals would keep firing
        // after the component is unmounted.
        onUnmounted(() => {
            stopBoostCountdown();
            stopTestCountdown();
        });

        // ── Persistent low-power standby (chờ gà) ───────────────
        // Mirror of boost without auto-expiry. Holds every enabled heater
        // in the zone at `standbyPower`% until the operator cancels or
        // starts a boost (mutually exclusive). Used during the "before
        // chicks arrive" window so the heater-zone stays warm enough to
        // prevent equipment freeze but well below the brooding setpoint.
        const standbyActive = ref(false);
        const standbyPower = ref(10);
        const standbySince = ref(null);
        const standbyBusy = ref(false);

        async function startStandby(powerPct) {
            if (standbyBusy.value) return;
            const wasBoost = boostActive.value;
            try {
                standbyBusy.value = true;
                const r = await API.brooder.zones.standby(
                    zoneId.value, true, powerPct,
                );
                applyStandbyState(r);
                await refreshLive();
                // Boost là mutual-exclusive — standby vừa cancel boost
                // trên server; dashboard refresh sẽ phản ánh, ta chỉ toast.
                if (wasBoost && !boostActive.value) {
                    showToast('Chế độ chờ gà đã huỷ gia nhiệt nhanh', 'info');
                }
                if (standbyActive.value) {
                    showToast(
                        `Đã bật chế độ chờ gà — giữ ${standbyPower.value}%`,
                        'success',
                    );
                }
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                standbyBusy.value = false;
            }
        }
        async function cancelStandby() {
            if (standbyBusy.value) return;
            try {
                standbyBusy.value = true;
                await API.brooder.zones.standby(zoneId.value, false);
                standbyActive.value = false;
                standbySince.value = null;
                showToast('Đã huỷ chờ gà — về PID', 'info');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                standbyBusy.value = false;
            }
        }
        // ── Cai nhiệt (140, 2026-12-16) ─────────────────────────
        // Ramp mọi heater của zone về 0% theo %/phút rồi GIỮ 0 tới khi
        // operator dừng. Controller vẫn sync theo mức thật → resume
        // bumpless, kinh nghiệm tự học (p_ff + I) không mất. Restart giữa
        // chừng tiếp tục ĐÚNG bậc (vị trí suy từ đồng hồ wall-clock).
        const weanActive = ref(false);
        const weanPct = ref(null);
        const weanFrom = ref(null);
        const weanRate = ref(null);
        const weanHoldingZero = ref(false);
        const weanBusy = ref(false);

        async function startWean(ratePctPerMin) {
            if (weanBusy.value) return;
            try {
                weanBusy.value = true;
                const r = await API.brooder.zones.wean.start(
                    zoneId.value, ratePctPerMin);
                applyWeanState(r);
                await refreshLive();
                if (weanActive.value) {
                    showToast('Đang cai nhiệt từ '
                        + (weanFrom.value != null ? weanFrom.value : '—')
                        + '%, giảm ' + weanRate.value + '%/phút', 'success');
                }
            } catch (e) {
                showToast('Lỗi: ' + e.message, 'error');
            } finally {
                weanBusy.value = false;
            }
        }
        async function stopWean() {
            if (weanBusy.value) return;
            try {
                weanBusy.value = true;
                await API.brooder.zones.wean.stop(zoneId.value);
                weanActive.value = false;
                weanPct.value = null;
                weanHoldingZero.value = false;
                showToast('Đã dừng cai nhiệt — THERMAL chiếm lại bumpless', 'info');
                await refreshLive();
            } catch (e) {
                showToast('Lỗi: ' + e.message, 'error');
            } finally {
                weanBusy.value = false;
            }
        }
        function applyWeanState(r) {
            if (!r) return;
            if (r.wean_active) {
                weanActive.value = true;
                weanPct.value = r.wean_pct;
                weanFrom.value = r.from_pct;
                weanRate.value = r.rate_pct_per_min;
                weanHoldingZero.value = !!r.holding_zero;
            } else if (weanActive.value) {
                weanActive.value = false;
                weanPct.value = null;
                weanHoldingZero.value = false;
            }
        }

        // ── Trao quyền THERMAL (2026-12-16) ──────────────────────
        // Một nút dọn MỌI lệnh chủ động (sấy/trấu · chờ gà · test ·
        // MANIFEST) + bật THERMAL. Không nhả dừng nóng — admin release riêng.
        const releaseBusy = ref(false);
        const hasActiveOverride = computed(() =>
            boostActive.value || standbyActive.value ||
            testActive.value || weanActive.value ||
            manifestActive.value || !thermalEnabled.value);
        async function releaseToThermal() {
            if (releaseBusy.value) return;
            try {
                releaseBusy.value = true;
                const r = await API.brooder.zones.releaseToThermal(zoneId.value);
                const n = (r.cleared || []).length;
                if (r.emergency_stop_active) {
                    showToast('Đã hủy lệnh chủ động nhưng zone vẫn DỪNG NÓNG ' +
                              '— cần admin nhả dừng nóng', 'error');
                } else if (n > 0) {
                    showToast('Đã hủy ' + r.cleared.join(' · ') +
                              ' — trao quyền THERMAL', 'success');
                } else {
                    showToast(r.thermal_enabled
                        ? 'Không có lệnh chủ động nào — THERMAL đang chạy'
                        : 'Đã bật THERMAL', 'info');
                }
                await refreshLive();
            } catch (e) {
                showToast('Lỗi: ' + e.message, 'error');
            } finally {
                releaseBusy.value = false;
            }
        }
        // apply* nhận thẳng payload con từ dashboard (không tự fetch) —
        // badge luôn sync với server mỗi 5s kể cả khi tab khác đổi state.
        function applyStandbyState(r) {
            if (!r) return;
            if (r.standby_active) {
                standbyActive.value = true;
                standbyPower.value = r.standby_power_pct;
                standbySince.value = r.since;
            } else if (standbyActive.value) {
                // Server cleared it (boost/external) — drop silently.
                standbyActive.value = false;
                standbySince.value = null;
            }
        }
        function applyBoostState(r) {
            if (!r) return;
            if (r.boost_active) {
                const wasOff = !boostActive.value;
                boostActive.value = true;
                boostPower.value = r.boost_power_pct;
                boostSecondsLeft.value = r.seconds_remaining;
                if (wasOff) startBoostCountdown();
            } else if (boostActive.value) {
                // Server cleared it (auto-expired or external cancel)
                boostActive.value = false;
                boostSecondsLeft.value = 0;
                stopBoostCountdown();
            }
        }

        // ── MANIFEST mode (2026-10-01) ─────────────────────────
        // Holds power at a known balanced point (P*) instead of hunting
        // for the setpoint and then drifting to 0%. A 'manual' anchor is
        // the operator's own number and is never rewritten. An 'auto' or
        // 'initial' anchor belongs to the online observer, which walks it
        // toward the real balance point on temperature error — the same
        // loop as trimming by hand, just closed. The observed heat rate is
        // shown beside the anchor because it is the evidence behind it: a
        // temperature sitting still means the anchor is right.
        const manifestActive = ref(false);
        const manifestPStar = ref(null);       // the anchor in use
        const manifestSource = ref(null);       // 'manual' | 'auto' | 'initial'
        const manifestRate = ref(null);        // observed dT/dt, °C/min
        const manifestHolding = ref(false);
        const manifestObserverOwned = ref(false);
        const manifestMeasuredAt = ref(null);
        const manifestStale = ref(false);
        const manifestBusy = ref(false);
        const manifestOpen = ref(false);
        const manifestInput = ref(null);
        const manifestTuning = ref({});

        // Outdoor ambient temperature and the feedforward bias it currently
        // produces. The old `P* = 393.2 - 11.7 * T_ambient` coefficient is
        // REJECTED (it was fit on one daily curve repeated three times, so
        // hour-of-day and ambient temperature were collinear) — what ships
        // instead is a single shared bias, k*(T_amb - T_ref), with k = 0.0.
        // At k=0 the bias is exactly 0.0% and no power moves. The cell is
        // shown anyway: the point of the disabled state is that the operator
        // can watch what it would act on before turning it on.
        const manifestAmbC = ref(null);
        const manifestAmbOffset = ref(0);
        const manifestAmbStale = ref(false);
        const evOutdoor = ref(null);

        async function syncEvOutdoor() {
            try {
                const rows = await API.evSensors.latest();
                evOutdoor.value = (rows || []).find(r => r.is_online) || (rows || [])[0] || null;
            } catch (e) {
                evOutdoor.value = null;
            }
        }

        function evOutdoorAge() {
            const r = evOutdoor.value;
            if (!r || r.age_seconds == null) return '';
            const m = Math.round(r.age_seconds / 60);
            if (m < 1) return 'vừa mới';
            if (m < 60) return m + ' phút trước';
            const h = Math.floor(m / 60);
            if (h < 24) return h + ' giờ trước';
            return Math.floor(h / 24) + ' ngày trước';
        }

        function applyManifestState(r) {
            if (!r) return;
            manifestActive.value = !!r.manifest_active;
            manifestPStar.value = r.p_star_pct;
            manifestSource.value = r.source;
            manifestStale.value = !!r.stale_setpoint;
            manifestObserverOwned.value = !!r.observer_owned;
            const amb = r.ambient || {};
            manifestAmbC.value = amb.t_ambient_c != null ? amb.t_ambient_c : null;
            manifestAmbOffset.value = amb.offset_pct || 0;
            manifestAmbStale.value = !!amb.stale;
            if (r.observed) {
                manifestRate.value = r.observed.rate_c_min;
                manifestHolding.value = !!r.observed.holding;
                manifestMeasuredAt.value = r.observed.measured_at;
            } else {
                manifestRate.value = null;
                manifestHolding.value = false;
                manifestMeasuredAt.value = null;
            }
        }
        async function loadManifestTuning() {
            try {
                manifestTuning.value = await API.brooder.zones.manifestTuning();
            } catch (e) {
                console.warn('brooder loadManifestTuning failed:', e);
            }
        }
        function openManifestDialog() {
            // Pre-fill with whatever the anchor already says, so editing is
            // an adjustment rather than a retype.
            manifestInput.value = manifestPStar.value != null
                ? manifestPStar.value
                : 50;
            manifestOpen.value = true;
        }
        async function measureManifest() {
            if (manifestBusy.value) return;
            try {
                manifestBusy.value = true;
                // 168 h, not 6: the gates need real excitation, and a 6 h
                // slice is almost always daytime with span(P) = 0. The
                // default used to be 6, which is why this button so often
                // came back empty.
                const m = await API.brooder.zones.manifestMeasure(
                    zoneId.value, 168,
                );
                manifestInput.value = Math.round(m.p_star_pct);
                showToast(
                    'Đo được P* = ' + m.p_star_pct.toFixed(1)
                    + '% (R² ' + m.r2.toFixed(2) + ', '
                    + m.windows + ' cửa sổ) — đã điền vào ô',
                    'success',
                );
            } catch (e) {
                showToast('Không đo được: ' + e.message, 'error');
            } finally {
                manifestBusy.value = false;
            }
        }
        async function startManifest() {
            if (manifestBusy.value) return;
            const v = parseFloat(manifestInput.value);
            if (isNaN(v) || v < 0 || v > 100) {
                showToast('P* phải là số từ 0 đến 100', 'error');
                return;
            }
            try {
                manifestBusy.value = true;
                const r = await API.brooder.zones.manifest(
                    zoneId.value, true, v,
                );
                applyManifestState(r);
                manifestOpen.value = false;
                showToast(
                    'Đã bật MANIFEST — giữ quanh P* = ' + v
                    + '%. PLUS TIME của zone này đã dừng.',
                    'success',
                );
                await refreshLive();
            } catch (e) {
                // The 400 here is the "no anchor" case, and its message is
                // written for the operator — show it verbatim.
                showToast(e.message, 'error');
            } finally {
                manifestBusy.value = false;
            }
        }
        async function cancelManifest() {
            if (manifestBusy.value) return;
            try {
                manifestBusy.value = true;
                const r = await API.brooder.zones.manifest(zoneId.value, false);
                applyManifestState(r);
                showToast('Đã tắt MANIFEST — về PLUS TIME', 'info');
                await refreshLive();
            } catch (e) {
                showToast('Lỗi: ' + e.message, 'error');
            } finally {
                manifestBusy.value = false;
            }
        }
        async function toggleObserverOwnership() {
            if (manifestBusy.value) return;
            const give = !manifestObserverOwned.value;
            // No confirm modal: the action is reversible from the same
            // button and it does not move the number, only who may move it.
            try {
                manifestBusy.value = true;
                const r = await API.brooder.zones.manifestObserver(
                    zoneId.value, give);
                applyManifestState(r);
                showToast(
                    give
                        ? 'Đã trao P* cho observer — tự điều chỉnh theo sai số nhiệt'
                        : 'Đã lấy lại quyền kiểm soát — P* khoá cứng',
                    give ? 'success' : 'info');
            } catch (e) {
                showToast('Lỗi: ' + e.message, 'error');
            } finally {
                manifestBusy.value = false;
            }
        }
        // The observer's evidence, not a second number to compare against.
        // A temperature holding still means the anchor is right; a rate
        // still climbing means the anchor is too high and the observer will
        // walk it down. This is the reasoning, shown rather than asserted.
        function manifestRateText() {
            if (manifestRate.value == null) return 'chưa quan sát được';
            const r = manifestRate.value;
            if (manifestHolding.value) return 'đang giữ (≈ 0)';
            return (r > 0 ? '+' : '') + r.toFixed(3) + ' °C/min'
                + (r > 0 ? ' — anchor còn thấp' : ' — anchor còn cao');
        }
        function manifestFreshness() {
            if (!manifestMeasuredAt.value) return 'chưa có';
            const t = Date.parse(manifestMeasuredAt.value);
            if (isNaN(t)) return 'chưa có';
            const mins = Math.round((Date.now() - t) / 60000);
            if (mins < 1) return 'vừa mới';
            if (mins < 60) return mins + ' phút trước';
            return Math.round(mins / 60) + ' giờ trước';
        }

        // ── PLUS TIME tuning (hot-reloadable, 2026-09-30) ────────────────
        // S5: PLUS TIME *status* card + syncPlusTime deleted — the mode is
        // always on (theater). Ownership is now one badge on the controller
        // card (dashboard.controller_owner). Tuning editor lives in the
        // advanced-params <details>, fetched lazily on open.
        // 10 weights served by GET /api/brooder/plus-time/tuning. Operator
        // can edit + Save (POST) without restarting the server. The card
        // also offers "Áp dụng ngay" which force-recreates the running
        // controller via the existing toggle off → on (no server restart,
        // no file edit). Bounds mirror PLUS_TIME_TUNING_BOUNDS on the server.
        const PLUS_TIME_FIELDS = [
            { key: 'kp',                   label: 'Kp (incremental P)',     step: 0.1,    min: 0, max: 100 },
            { key: 'ki',                   label: 'Ki (incremental I)',     step: 0.001,  min: 0, max: 5 },
            { key: 'kd',                   label: 'Kd (incremental D)',     step: 0.1,    min: 0, max: 100 },
            { key: 'deadband_c',           label: 'Vùng giữ (&plusmn;&deg;C)', step: 0.01, min: 0, max: 5 },
            { key: 'max_delta_per_cycle',  label: 'Slew cap (%/tick)',      step: 0.1,    min: 0, max: 50 },
            { key: 'min_output_pct',       label: 'Min output (%)',         step: 1,      min: 0, max: 100 },
            { key: 'max_output_pct',       label: 'Max output (%)',         step: 1,      min: 0, max: 100 },
            { key: 't_band_c',             label: 'T_band (full slew, &deg;C)', step: 0.05, min: 0, max: 10 },
            { key: 't_over_c',             label: 'T_over (cutoff, &deg;C)', step: 0.05,   min: 0, max: 5 },
            { key: 'ramp_rate_c_per_min',  label: 'Ramp rate (&deg;C/min)',  step: 0.05,   min: 0, max: 5 },
            { key: 'trim_rate_pct',        label: 'Trim rate (%/tick)',     step: 0.1,    min: 0, max: 20 },
            { key: 'descent_scale',        label: 'H&#7841;m nhanh (h&#7887;)', step: 0.1, min: 1, max: 5 },
            { key: 'min_step_pct',         label: 'B&#432;c nh&#7841;y (%/k&#234;nh)', step: 0.5, min: 0, max: 50 },
        ];
        const plusTimeTuning = reactive({});
        const plusTimeTuningBusy = ref(false);
        const plusTimeTuningSavedAt = ref(null);
        const plusTimeTuningNote = ref('');

        async function loadPlusTimeTuning() {
            try {
                const r = await API.brooder.zones.plusTimeTuning();
                Object.assign(plusTimeTuning, r);
            } catch (e) {
                showToast(`Không tải được tuning: ${e.message}`, 'error');
            }
        }

        async function savePlusTimeTuning() {
            if (plusTimeTuningBusy.value) return;
            try {
                plusTimeTuningBusy.value = true;
                const updates = {};
                // Validate against the same bounds the server enforces
                // (PLUS_TIME_TUNING_BOUNDS in src/iot/brooder_service.py) so the
                // operator gets a named field instead of a bare 422.
                const bad = [];
                for (const f of PLUS_TIME_FIELDS) {
                    const raw = plusTimeTuning[f.key];
                    // v-model.number leaves '' when the box is cleared and
                    // Number('') === 0 — skip blanks so an empty field never
                    // silently overwrites a real weight with 0.
                    if (raw === '' || raw === null || raw === undefined) continue;
                    const v = Number(raw);
                    if (!Number.isFinite(v)) continue;
                    if (v < f.min || v > f.max) {
                        bad.push(f.label + ' phải nằm trong [' + f.min + ', ' + f.max + '] (đang nhập ' + v + ')');
                        continue;
                    }
                    updates[f.key] = v;
                }
                if (bad.length) {
                    showToast(bad.join(' — '), 'error');
                    return;
                }
                if (Object.keys(updates).length === 0) {
                    showToast('Không có giá trị hợp lệ để lưu', 'error');
                    return;
                }
                const r = await API.brooder.zones.plusTimeTuningUpdate(updates);
                Object.assign(plusTimeTuning, r);
                plusTimeTuningSavedAt.value = new Date();
                plusTimeTuningNote.value =
                    'Đã lưu — áp dụng cho tick kế tiếp của controller đang chạy.';
                showToast('Đã lưu PLUS TIME tuning', 'success');
            } catch (e) {
                showToast(`Lỗi lưu tuning: ${e.message}`, 'error');
            } finally {
                plusTimeTuningBusy.value = false;
            }
        }


        // ── S5: Bộ điều khiển hợp nhất (owner badge) ─────────────────
        // _controller_owner() trên server giải chuỗi ưu tiên
        // estop > boost > standby > test > THERMAL > MANIFEST > PLUS TIME.
        // FE chỉ render ĐÚNG MỘT badge — không tự suy lại chuỗi này.
        const controllerOwner = ref('PLUS_TIME');
        const OWNER_META = {
            ESTOP:     { label: '🛑 DỪNG KHẨN CẤP', cls: 'cf-badge-red' },
            BOOST:     { label: '🔥 GIA NHIỆT NHANH', cls: 'cf-badge-orange' },
            STANDBY:   { label: '🐔 CHỜ GÀ', cls: 'cf-badge-blue' },
            TEST:      { label: '🧪 TEST MODE', cls: 'cf-badge-yellow' },
            WEAN:      { label: '🐥 CAI NHIỆT', cls: 'cf-badge-yellow' },
            THERMAL:   { label: '🌡 THERMAL', cls: 'cf-badge-green' },
            MANIFEST:  { label: 'MANIFEST', cls: 'cf-badge-green' },
            PLUS_TIME: { label: 'PLUS TIME', cls: 'cf-badge-purple-outline' },
        };
        function ownerMeta(owner) {
            return OWNER_META[owner] || OWNER_META.PLUS_TIME;
        }

        // ── S6 (2026-12-07): lớp ngôn ngữ đời thường ────────────────
        // Operator không đọc P* = a + b·ΔT — mọi trạng thái dịch thành
        // 1 câu ngắn; giá trị kỹ thuật thật lùi vào title tooltip.
        const ENV_BADGE = {
            env_hot:       'cf-badge-yellow',
            capacity_gap:  'cf-badge-red',
            control_error: 'cf-badge-orange',
            sensor_stale:  'cf-badge-gray',
            ok:            'cf-badge-green',
        };
        const statusSentence = computed(() => {
            const z = zone.value;
            if (!z) return '';
            let head = 'chưa có dữ liệu nhiệt độ';
            if (z.effective_setpoint != null) {
                if (z.last_zone_temp != null) {
                    const d = z.effective_setpoint - z.last_zone_temp;
                    const verdict = d > 0.4 ? 'hơi lạnh'
                                  : d < -0.4 ? 'hơi nóng' : 'đúng nhiệt';
                    head = fmtNum(z.last_zone_temp, 1) + '°C · mục tiêu '
                         + fmtNum(z.effective_setpoint, 1) + '°C — ' + verdict;
                } else {
                    head = 'mục tiêu ' + fmtNum(z.effective_setpoint, 1)
                         + '°C · chưa có nhiệt độ zone';
                }
            }
            let act = 'đang giữ';
            switch (controllerOwner.value) {
                case 'ESTOP':
                    act = 'đã cắt toàn bộ nhiệt'; break;
                case 'BOOST':
                    act = 'đang ép ' + boostPower.value + '%'; break;
                case 'STANDBY':
                    act = 'đang ép ' + standbyPower.value + '% (chờ gà)'; break;
                case 'TEST':
                    act = 'đang ép ' + (testPowerNow.value != null ? testPowerNow.value : '—') + '% (test)'; break;
                case 'WEAN':
                    act = weanHoldingZero.value
                        ? 'đã cai xong — đang giữ 0%'
                        : 'đang cai nhiệt → '
                          + (weanPct.value != null ? weanPct.value : '—') + '%'; break;
                default:
                    act = z.last_power_total_pct != null
                        ? 'đang sưởi ' + fmtNum(z.last_power_total_pct, 0) + '%'
                        : 'đang giữ';
            }
            return head + '. ' + act;
        });
        // "trời bằng trong thì giữ ~a% · mỗi lạnh hơn 1°C += b%" — dịch
        // P* = a + b·(sp − t_amb) ra tiếng người; số gốc ở tooltip.
        function thermalModelSentence(m) {
            if (!m) return 'chưa có model — THERMAL chạy PID thuần';
            // S7: model cũ (đàn mới sau lần fit / job fit chết) — server đã
            // hạ feed-forward, câu này là lời khuyên đo lại cho operator.
            if (m.stale) return '⚠ ' + m.stale + ' — THERMAL đang bỏ feed-forward';
            const a = m.a_pct != null ? m.a_pct.toFixed(1) : '?';
            const b = m.b_pct_per_c != null ? m.b_pct_per_c.toFixed(2) : '?';
            const r = m.r2 != null ? Math.round(m.r2 * 100) : '?';
            return 'trời bằng trong thì giữ ~' + a + '% · mỗi lạnh hơn 1 °C += '
                 + b + '% · độ tin cậy ' + r + '% (model '
                 + thermalModelSourceLabel(m.source) + ')';
        }
        function thermalModelTooltip(m) {
            if (!m) return 'Chưa đủ dữ liệu fit — THERMAL chạy PID thuần, không feed-forward';
            return 'P* = a + b·(setpoint − nhiệt ngoài trời)'
                 + '\na = ' + (m.a_pct != null ? m.a_pct.toFixed(2) + ' %' : '?')
                 + ' · b = ' + (m.b_pct_per_c != null ? m.b_pct_per_c.toFixed(2) + ' %/°C' : '?')
                 + ' · R² = ' + (m.r2 != null ? m.r2.toFixed(3) : '?')
                 + ' · n = ' + (m.n || 0)
                 + ' · nguồn: ' + thermalModelSourceLabel(m.source)
                 + (m.fit_at ? ' · lúc ' + fmtDate(m.fit_at) : '');
        }

        // Lazy fetch cho <details> tham số nâng cao (manifest + plus-time).
        const advTuningLoaded = ref(false);
        function onAdvTuningToggle(e) {
            if (!e.target.open || advTuningLoaded.value) return;
            advTuningLoaded.value = true;
            loadManifestTuning();
            loadPlusTimeTuning();
        }

        // ── S5: THERMAL (S3 unified controller) ─────────────────────
        const thermalEnabled = ref(false);
        const thermalModel = ref(null);      // {a_pct,b_pct_per_c,r2,n,source,fit_at,...}
        const thermalEnv = ref(null);        // {env_class, note}
        const thermalBusy = ref(false);
        const thermalOffConfirm = ref(false); // modal xác nhận TẮT
        const thermalTuning = reactive({});
        const thermalTuningBusy = ref(false);
        const thermalTuningSavedAt = ref(null);
        // Bounds mirror ThermalTuningRequest (src/server/routes/brooder.py)
        const THERMAL_FIELDS = [
            { key: 'kp',                label: 'Kp (%/°C)',              step: 0.1,  min: 0,   max: 50 },
            { key: 'ki',                label: 'Ki (%/°C·phút)',         step: 0.01, min: 0,   max: 10 },
            { key: 'deadband_c',        label: 'Vùng giữ (°C)',          step: 0.01, min: 0,   max: 2 },
            { key: 'i_min',             label: 'I sàn (%)',              step: 0.5,  min: -50, max: 0 },
            { key: 'i_max',             label: 'I trần (%)',             step: 0.5,  min: 0,   max: 50 },
            { key: 'fast_err_c',        label: 'Ngưỡng lỗi nhanh (°C)',  step: 0.1,  min: 0,   max: 5 },
            { key: 'fast_step_pct',     label: 'Bước nhanh (%/tick)',    step: 1,    min: 0,   max: 100 },
            { key: 'slow_step_pct',     label: 'Bước chậm (%/tick)',     step: 1,    min: 0,   max: 100 },
            { key: 'u_min',             label: 'U sàn (%)',              step: 1,    min: 0,   max: 100 },
            { key: 'u_max',             label: 'U trần (%)',             step: 1,    min: 0,   max: 100 },
            { key: 't_over_c',          label: 'T_over cutoff (°C)',     step: 0.1,  min: 0,   max: 5 },
            { key: 't_over_release_c',  label: 'T_over nhả (°C)',        step: 0.1,  min: 0,   max: 2 },
            { key: 'max_dt_s',          label: 'Chậm nhất chấp nhận (s)', step: 5,   min: 10,  max: 600 },
        ];
        function applyThermalState(t) {
            if (!t) return;
            thermalEnabled.value = !!t.thermal_enabled;
            thermalModel.value = t.model || null;
            thermalEnv.value = t.env || null;
            if (t.tuning) Object.assign(thermalTuning, t.tuning);
        }
        // Badge màu theo nguồn fit của model (mirror nhiệt độ màu r²):
        // test = đáng tin nhất (khóa mở vòng), auto = ước lượng nền.
        function thermalModelSourceClass(src) {
            switch (src) {
                case 'test':   return 'cf-badge-green';
                case 'manual': return 'cf-badge-blue';
                case 'auto':   return 'cf-badge-yellow';
                default:       return 'cf-badge-gray';
            }
        }
        function thermalModelSourceLabel(src) {
            const m = { test: 'từ test mở vòng', auto: 'tự ước lượng',
                        manual: 'nhập tay' };
            return m[src] || (src || '—');
        }
        async function toggleThermal() {
            if (thermalBusy.value) return;
            if (thermalEnabled.value) {
                // TẮT là quyết định lớn (về MANIFEST/PLUS TIME) — confirm.
                thermalOffConfirm.value = true;
                return;
            }
            await doThermalToggle(true);
        }
        async function doThermalToggle(enabled) {
            thermalOffConfirm.value = false;
            try {
                thermalBusy.value = true;
                const r = await API.brooder.zones.thermal.toggle(
                    zoneId.value, enabled);
                applyThermalState(r);
                await refreshLive();
                showToast(enabled
                    ? 'Đã bật THERMAL — bộ điều khiển hợp nhất chạy zone này'
                    : 'Đã tắt THERMAL — zone về MANIFEST/PLUS TIME',
                    enabled ? 'success' : 'info');
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                thermalBusy.value = false;
            }
        }
        async function saveThermalTuning() {
            if (thermalTuningBusy.value) return;
            try {
                thermalTuningBusy.value = true;
                const updates = {};
                const bad = [];
                for (const f of THERMAL_FIELDS) {
                    const raw = thermalTuning[f.key];
                    if (raw === '' || raw === null || raw === undefined) continue;
                    const v = Number(raw);
                    if (!Number.isFinite(v)) continue;
                    if (v < f.min || v > f.max) {
                        bad.push(f.label + ' phải trong [' + f.min + ', '
                                 + f.max + '] (đang nhập ' + v + ')');
                        continue;
                    }
                    updates[f.key] = v;
                }
                if (bad.length) { showToast(bad.join(' — '), 'error'); return; }
                if (!Object.keys(updates).length) {
                    showToast('Không có giá trị hợp lệ để lưu', 'error');
                    return;
                }
                const r = await API.brooder.zones.thermal.tuningUpdate(updates);
                Object.assign(thermalTuning, r);
                thermalTuningSavedAt.value = new Date();
                showToast('Đã lưu THERMAL tuning — áp dụng tick kế tiếp',
                          'success');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi lưu tuning: ${e.message}`, 'error');
            } finally {
                thermalTuningBusy.value = false;
            }
        }

        // ── S5: Khẩn cấp / Thí nghiệm (S4 e-stop + S2 test-mode) ────
        const estopActive = ref(false);
        const estopSince = ref(null);
        const estopBy = ref(null);
        const estopNoteText = ref(null);
        const estopBusy = ref(false);
        const estopModal = ref(null);        // 'activate' | 'release' | null
        const estopActivateNote = ref('');
        function applyEstopState(s) {
            if (!s) return;
            estopActive.value = !!s.emergency_stop;
            estopSince.value = s.since || null;
            estopBy.value = s.activated_by || null;
            estopNoteText.value = s.note || null;
        }
        function openEstopActivate() {
            estopActivateNote.value = '';
            estopModal.value = 'activate';
        }
        async function confirmEstopActivate() {
            if (estopBusy.value) return;
            try {
                estopBusy.value = true;
                const r = await API.brooder.zones.estop.activate(
                    zoneId.value, estopActivateNote.value || null);
                applyEstopState(r);
                estopModal.value = null;
                showToast('🛑 Đã dừng nóng toàn zone — heater về 0%', 'info');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                estopBusy.value = false;
            }
        }
        async function confirmEstopRelease() {
            if (estopBusy.value) return;
            try {
                estopBusy.value = true;
                const r = await API.brooder.zones.estop.release(zoneId.value);
                applyEstopState(r);
                estopModal.value = null;
                showToast('Đã nhả dừng nóng — điều khiển nối lại từ 0%',
                          'success');
                await refreshLive();
            } catch (e) {
                // 403 = không phải admin — server đã trả message tiếng Việt.
                showToast('Không nhả được: ' + e.message, 'error');
            } finally {
                estopBusy.value = false;
            }
        }

        const testActive = ref(false);
        const testPowerInput = ref(50);
        const testDurationMin = ref(10);
        const testSecondsLeft = ref(0);
        const testPowerNow = ref(null);
        const testBusy = ref(false);
        let testTimer = null;
        function applyTestModeState(s) {
            if (!s) return;
            if (s.test_mode_active) {
                const wasOff = !testActive.value;
                testActive.value = true;
                testPowerNow.value = s.test_power_pct;
                testSecondsLeft.value = s.seconds_remaining || 0;
                if (wasOff) startTestCountdown();
            } else if (testActive.value) {
                testActive.value = false;
                testSecondsLeft.value = 0;
                testPowerNow.value = null;
                stopTestCountdown();
            }
        }
        // Đếm ngược cục bộ — dashboard poll 5s là neo hiệu chỉnh, không
        // HTTP mỗi giây (same pattern as boost countdown).
        function startTestCountdown() {
            stopTestCountdown();
            testTimer = setInterval(async () => {
                if (testSecondsLeft.value > 1) {
                    testSecondsLeft.value -= 1;
                    return;
                }
                testSecondsLeft.value = 0;
                stopTestCountdown();
                await refreshLive();
                if (!testActive.value) {
                    showToast('Test run kết thúc — controller cũ nối lại',
                              'info');
                }
            }, 1000);
        }
        function stopTestCountdown() {
            if (testTimer) { clearInterval(testTimer); testTimer = null; }
        }
        async function startTestMode() {
            if (testBusy.value) return;
            const p = Number(testPowerInput.value);
            const d = Math.round(Number(testDurationMin.value) * 60);
            if (!Number.isFinite(p) || p < 0 || p > 100) {
                showToast('Công suất test phải từ 0 đến 100%', 'error');
                return;
            }
            if (!Number.isFinite(d) || d < 60 || d > 14400) {
                showToast('Thời lượng phải từ 1 đến 240 phút', 'error');
                return;
            }
            try {
                testBusy.value = true;
                const r = await API.brooder.zones.testMode.start(
                    zoneId.value, p, d);
                applyTestModeState(r);
                showToast('🧪 Đã bắt đầu test run ' + p + '% / ' + d + 's',
                          'success');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                testBusy.value = false;
            }
        }
        async function cancelTestMode() {
            if (testBusy.value) return;
            try {
                testBusy.value = true;
                const r = await API.brooder.zones.testMode.cancel(zoneId.value);
                applyTestModeState(r);
                showToast('Đã huỷ test run', 'info');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                testBusy.value = false;
            }
        }

        // ── Member add/remove ─────────────────────────────────
        const memberAddCode = ref('');
        const memberAdding = ref(false);
        async function addMember() {
            if (!memberAddCode.value) {
                showToast('Chọn ESP32 trước', 'error');
                return;
            }
            try {
                memberAdding.value = true;
                await API.brooder.zones.members.add(
                    zoneId.value,
                    memberAddCode.value.trim(),
                );
                showToast('Đã thêm member', 'success');
                memberAddCode.value = '';
                await refreshWithAvailable();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                memberAdding.value = false;
            }
        }
        async function removeMember(code) {
            try {
                await API.brooder.zones.members.remove(zoneId.value, code);
                showToast(`Đã gỡ ${code}`, 'success');
                await refreshWithAvailable();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            }
        }

        // ── Heater CRUD ───────────────────────────────────────
        // Anchor-scroll helper: jumps to the Members section so users can add
        // ESP32 first when the "Thêm heater" button is disabled.
        function scrollToMembersSection() {
            const el = document.getElementById('brooder-members-section');
            if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }

        function openHeaterNew() {
            heaterEditTarget.value = null;
            heaterEditForm.device_code = members.value[0]?.device_code || '';
            heaterEditForm.channel = 1;
            heaterEditForm.label = '';
            heaterEditForm.max_power_w = 1500.0;
            heaterEditForm.enabled = true;
            heaterEditOpen.value = true;
        }
        function openHeaterEdit(h) {
            heaterEditTarget.value = h;
            heaterEditForm.device_code = h.device_code;
            heaterEditForm.channel = h.channel;
            heaterEditForm.label = h.label || '';
            heaterEditForm.max_power_w = h.max_power_w || 1500.0;
            heaterEditForm.enabled = h.enabled;
            heaterEditOpen.value = true;
        }
        async function saveHeater() {
            if (!heaterEditForm.device_code) {
                showToast('Chọn ESP32 trước', 'error');
                return;
            }
            try {
                heaterEditSaving.value = true;
                if (heaterEditTarget.value) {
                    await API.brooder.zones.heaters.update(
                        heaterEditTarget.value.id,
                        {
                            label: heaterEditForm.label || null,
                            max_power_w: Number(heaterEditForm.max_power_w),
                            enabled: heaterEditForm.enabled,
                        },
                    );
                    showToast('Đã cập nhật heater', 'success');
                } else {
                    await API.brooder.zones.heaters.create(zoneId.value, {
                        device_code: heaterEditForm.device_code,
                        channel: Number(heaterEditForm.channel),
                        label: heaterEditForm.label || null,
                        max_power_w: Number(heaterEditForm.max_power_w),
                        enabled: heaterEditForm.enabled,
                    });
                    showToast('Đã thêm heater', 'success');
                }
                heaterEditOpen.value = false;
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                heaterEditSaving.value = false;
            }
        }
        function deleteHeater(h) {
            // Mở modal xác nhận (KHÔNG dùng native confirm — ui_style_guide)
            heaterToDelete.value = h;
        }
        function cancelDeleteHeater() {
            heaterToDelete.value = null;
        }
        async function confirmDeleteHeater() {
            const h = heaterToDelete.value;
            if (!h) return;
            heaterToDelete.value = null;
            try {
                await API.brooder.zones.heaters.delete(h.id);
                showToast('Đã gỡ heater', 'success');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            }
        }
        async function quickAssignHeaterChannel(item) {
            try {
                await API.brooder.zones.heaters.create(zoneId.value, {
                    device_code: item.device_code,
                    channel: item.channel,
                    label: `Chảo ${item.channel} (${item.device_code})`,
                    max_power_w: 1500.0,
                    enabled: true,
                });
                showToast(`Đã gán ${item.device_code} ch${item.channel}`, 'success');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            }
        }

        // ── Heater per-channel override (Phase C) ────────────────
        // Each heater runs its own PID with its own setpoint. The modal
        // edits BOTH the manual setpoint override AND the Tier-2 fallback
        // delta in one place — they're paired concerns for one heater.
        function openHeaterOverride(h) {
            heaterOverrideTarget.value = h;
            heaterOverrideForm.manual_setpoint = h.manual_setpoint ?? h.effective_setpoint ?? 33.0;
            heaterOverrideForm.fallback_delta_c = h.fallback_delta_c ?? 0.0;
            heaterOverrideForm.note = '';
            heaterOverrideOpen.value = true;
        }
        async function saveHeaterOverride() {
            const h = heaterOverrideTarget.value;
            if (!h) return;
            const sp = Number(heaterOverrideForm.manual_setpoint);
            const delta = Number(heaterOverrideForm.fallback_delta_c);
            if (sp < TEMP_MIN || sp > TEMP_MAX) {
                showToast(`Setpoint phải trong khoảng ${TEMP_MIN}-${TEMP_MAX}°C`, 'error');
                return;
            }
            if (delta < DELTA_MIN || delta > DELTA_MAX) {
                showToast(`Delta phải trong khoảng ${DELTA_MIN} → ${DELTA_MAX}°C`, 'error');
                return;
            }
            try {
                heaterOverrideSaving.value = true;
                // Setpoint first (null = clear override), then delta.
                await API.brooder.zones.heaters.setSetpoint(
                    h.id, sp, heaterOverrideForm.note || null,
                );
                await API.brooder.zones.heaters.setFallbackDelta(h.id, delta);
                showToast(`Đã lưu override cho ${h.device_code} ch${h.channel}`, 'success');
                heaterOverrideOpen.value = false;
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                heaterOverrideSaving.value = false;
            }
        }
        async function clearHeaterOverride(h) {
            try {
                heaterOverrideSaving.value = true;
                await API.brooder.zones.heaters.setSetpoint(h.id, null, 'clear');
                showToast(`Đã xoá manual setpoint cho ${h.device_code} ch${h.channel}`, 'success');
                await refreshLive();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                heaterOverrideSaving.value = false;
            }
        }

        // ── Sensor → heater assignment (Phase C) ────────────────
        // heaterId === null or ''  → detach (sensor → zone-pool, is_shared=TRUE)
        // heaterId === undefined    → no-op (don't fire API)
        // heaterId === <int>        → assign (sensor → that heater, is_shared=FALSE)
        // 2026-09-28: empty-string detach support lets the segmented toggle
        // call assignSensorToHeater(id, '') directly without needing a
        // separate detachSensor function.
        async function assignSensorToHeater(sensorId, heaterId) {
            if (heaterId === undefined) return;
            try {
                sensorAssignBusy.value = true;
                // Coerce '' to null for the API (Phase C endpoint expects null)
                const payload = heaterId === '' ? null : heaterId;
                await API.brooder.zones.assignSensorToHeater(sensorId, payload);
                const action = payload === null ? 'gỡ' : 'gán';
                showToast(`Đã ${action} sensor ↔ heater`, 'success');
                await Promise.all([refreshLive(), loadSensors()]);
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                sensorAssignBusy.value = false;
            }
        }

        // 2026-09-28 segmented toggle handler. mode='pool' → detach (heater_id=null).
        // mode='heater' → if no heater assigned yet, auto-pick the first heater in
        // the zone so the toggle has immediate effect; if already assigned, no-op
        // (the heater dropdown below lets the user change WHICH heater).
        async function setSensorMode(sensorId, mode) {
            const sensor = sensors.value.find(x => x.id === sensorId);
            if (!sensor) return;
            if (mode === 'pool') {
                if (sensor.heater_id == null) return; // already pool
                await assignSensorToHeater(sensorId, '');
            } else if (mode === 'heater') {
                if (sensor.heater_id != null) return; // already per-heater
                if (!heaters.value.length) {
                    showToast('Chưa có heater nào trong zone — thêm heater trước', 'error');
                    return;
                }
                // Auto-pick first available heater
                await assignSensorToHeater(sensorId, heaters.value[0].id);
            }
        }

        // ── Sensor add/remove ─────────────────────────────────
        async function openSensorAdd() {
            zsAddOpen.value = true;
            zsAddSensor.value = '';
            zsAddSubSensor.value = 'a';
            zsAddWeight.value = 1.0;
            zsAddLabel.value = '';
            zsAvailableSubs.value = [];
            await loadCandidates();
        }
        // Watch the selected device — fetch its sub-sensor list when the
        // operator picks a multi-sub-sensor device (e.g. esp32_dual_sht40).
        async function fetchAvailableSubs(code) {
            if (!code) {
                zsAvailableSubs.value = [];
                zsAddSubSensor.value = 'a';
                return;
            }
            try {
                const res = await API.brooder.zones.sensors.listSubSensors(code);
                const subs = res.sub_sensors || [];
                zsAvailableSubs.value = subs;
                // Default selection: first UN-ATTACHED temperature sub. For a
                // dual-SHT40 already attached via sub=B, this picks sub=A so
                // the operator can immediately save. Falls back to first temp
                // sub if none un-attached (UI also disables Lưu in that case).
                const tempSubs = subs.filter(s => s.sensor_type === 'temperature');
                const unAttachedTemp = tempSubs.filter(s =>
                    !attachedSubs.value.has(`${code}::${s.sub_sensor || 'a'}`)
                );
                if (unAttachedTemp.length) {
                    zsAddSubSensor.value = unAttachedTemp[0].sub_sensor;
                } else if (tempSubs.length) {
                    zsAddSubSensor.value = tempSubs[0].sub_sensor;
                } else {
                    zsAddSubSensor.value = 'a';
                }
            } catch (e) {
                // Non-fatal — single-sub-sensor devices just won't show picker.
                console.warn('listSubSensors failed:', e);
                zsAvailableSubs.value = [];
                zsAddSubSensor.value = 'a';
            }
        }
        watch(zsAddSensor, (newCode) => {
            fetchAvailableSubs(newCode);
        });
        async function addSensor() {
            if (!zsAddSensor.value) {
                showToast('Chọn sensor trước', 'error');
                return;
            }
            try {
                zsSaving.value = true;
                await API.brooder.zones.sensors.add(zoneId.value, {
                    sensor_device_code: zsAddSensor.value,
                    sub_sensor: zsAddSubSensor.value,
                    weight: Number(zsAddWeight.value),
                    label: zsAddLabel.value || null,
                });
                showToast('Đã thêm zone sensor', 'success');
                zsAddOpen.value = false;
                await loadSensors();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                zsSaving.value = false;
            }
        }
        async function removeSensor(code, subSensor) {
            try {
                zsSaving.value = true;
                // 2026-09-27: pass sub_sensor so the server only deletes the
                // specific (zone, sensor, sub) row, not all subs of this sensor.
                await API.brooder.zones.sensors.remove(zoneId.value, code, subSensor);
                showToast('Đã gỡ sensor', 'success');
                await loadSensors();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                zsSaving.value = false;
            }
        }
        async function updateSensorWeight(code, weight) {
            try {
                await API.brooder.zones.sensors.update(zoneId.value, code, {
                    weight: Number(weight),
                });
                await loadSensors();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            }
        }

        // ── Chart geometry ────────────────────────────────────
        // CHART_W / CHART_H / CHART_PAD / buildChartPath import từ
        // brooder-shared.js.

        const tempChart = computed(() => {
            const samples = telemetry.value.zone_temp || [];
            const minT = 15, maxT = 40;
            const lineData = buildChartPath(samples, s => s.value, minT, maxT);
            const innerH = CHART_H - CHART_PAD.t - CHART_PAD.b;
            const sp = zone.value?.effective_setpoint;
            let spLineY = null;
            if (sp != null) {
                spLineY = CHART_PAD.t + innerH
                    - ((sp - minT) / (maxT - minT)) * innerH;
            }
            return { ...lineData, spLineY, minT, maxT };
        });
        const powerChart = computed(() => {
            const samples = telemetry.value.total_power || [];
            return buildChartPath(samples, s => s.value, 0, 100);
        });
        function tempTicks(minT, maxT) {
            const innerH = CHART_H - CHART_PAD.t - CHART_PAD.b;
            const ticks = [];
            for (let i = 0; i <= 4; i++) {
                const v = minT + (i * (maxT - minT)) / 4;
                const y = CHART_PAD.t + innerH - (i * innerH) / 4;
                ticks.push({ v: v.toFixed(0), y });
            }
            return ticks;
        }

        // X-axis time labels (5 ticks evenly across the 24h window).
        // Pick the longer of zone_temp / total_power as the time reference
        // (whichever stream has more samples defines the visible window).
        // Format: "HH:MM" using local browser timezone.
        function fmtChartTime(d) {
            const h = String(d.getHours()).padStart(2, '0');
            const m = String(d.getMinutes()).padStart(2, '0');
            return `${h}:${m}`;
        }
        const timeAxisTicks = computed(() => {
            const zt = telemetry.value.zone_temp || [];
            const pw = telemetry.value.total_power || [];
            const samples = pw.length >= zt.length ? pw : zt;
            if (samples.length < 2) return [];
            const t0 = new Date(samples[0].time).getTime();
            const t1 = new Date(samples[samples.length - 1].time).getTime();
            const innerW = CHART_W - CHART_PAD.l - CHART_PAD.r;
            const tSpan = Math.max(1, t1 - t0);
            const ticks = [];
            for (let i = 0; i <= 4; i++) {
                const frac = i / 4;
                const x = CHART_PAD.l + frac * innerW;
                const t = t0 + frac * tSpan;
                ticks.push({ x, label: fmtChartTime(new Date(t)) });
            }
            return ticks;
        });

        // ── Lifecycle ─────────────────────────────────────────
        onMounted(async () => {
            try {
                loading.value = true;
                await fetchAll();
            } finally {
                loading.value = false;
            }
            startPolling();
        });
        onUnmounted(() => stopPolling());

        // Re-fetch when zone id changes (router navigation)
        watch(zoneId, async (newId, oldId) => {
            if (newId === oldId) return;
            try {
                loading.value = true;
                await fetchAll();
            } finally {
                loading.value = false;
            }
        });

        // ── Computed helpers ──────────────────────────────────
        const onlineHeaterCount = computed(() =>
            heaters.value.filter(h => h.enabled).length
        );

        // ── "last seen" humanizer + freshness bucket ─────────────
        // formatLastSeen / lastSeenClass import từ brooder-shared.js
        // (chung bucket với dashboard → freshness signal nhất quán).
        // Convert ISO timestamp → seconds since now (null if invalid/missing).
        // Used by Heaters row to show "cập nhật X giây trước" under the
        // power % bar — tells the operator if the value is still fresh
        // (e.g. <30s = ESP just acked) or stale (>5 min = WiFi flap).
        function heaterFreshnessSeconds(iso) {
            if (!iso) return null;
            const t = new Date(iso).getTime();
            if (Number.isNaN(t)) return null;
            return Math.max(0, Math.floor((Date.now() - t) / 1000));
        }
        // Build tooltip text for a Heater row. Uses server-provided
        // "last_reason_*" fields from brooder_power_history first (the
        // authoritative server-side explanation), then layers in
        // client-side heuristics for cases the server didn't audit
        // (heater disabled, no history yet, etc.).
        function heaterReason(h) {
            const lines = [];
            const src = h.last_reason_source;
            const sp  = h.last_reason_setpoint_c;
            const inp = h.last_reason_pid_input_c;
            // Tier-1: server's authoritative reason
            if (src === 'pid' && sp != null && inp != null) {
                if (inp >= sp) {
                    lines.push('Server PID: temp '
                               + inp.toFixed(1) + '°C đạt setpoint '
                               + sp.toFixed(1) + '°C → output 0% (đang đủ ấm).');
                } else {
                    const gap = (sp - inp).toFixed(1);
                    lines.push('Server PID: temp ' + inp.toFixed(1)
                               + '°C còn thấp hơn setpoint '
                               + sp.toFixed(1) + '°C ' + gap + '°C → đang cấp '
                               + (h.last_power_pct || 0) + '% để bù.');
                }
            } else if (src === 'setpoint_change' || src === 'heater_setpoint_change') {
                lines.push('Server vừa đổi setpoint do operator');
                if (h.last_reason_note) lines.push(h.last_reason_note);
            } else if (src === 'mode_change') {
                lines.push('Server: ESP đổi chế độ');
                if (h.last_reason_note) lines.push(h.last_reason_note);
            } else if (src === 'manual_override') {
                lines.push('Server: manual override đang active');
            }
            // Tier-2: client-side heuristics (fill gaps the server didn't cover)
            if (!h.enabled) {
                lines.push('Heater bị tắt trong DB (enabled=false)');
            }
            if (h.last_published_at == null) {
                lines.push('Server chưa gửi lệnh power cho heater này');
            } else {
                const ageSec = heaterFreshnessSeconds(h.last_published_at);
                if (ageSec != null && ageSec > 300) {
                    lines.push('Lệnh power cuối ' + formatLastSeen(ageSec)
                               + ' — ESP có thể đang mất kết nối');
                }
            }
            if (!lines.length) {
                lines.push('PID đang chạy bình thường, chưa có audit row để giải trình chi tiết');
            }
            return lines.join('\n');
        }

        // ── PID heartbeat ────────────────────────────────────
        // When PID output is steady (e.g. 0% because zone reached setpoint),
        // brooder_power_history gets no new rows — `_record_power_change()`
        // only writes when out_pct != last. The audit table looks frozen
        // even though HeaterController.tick() still runs every 5s and bumps
        // `heater.last_published_at` on each iteration. So derive a
        // "PID is alive" signal from the freshest last_published_at across
        // enabled heaters — confirms the loop is running without needing
        // extra audit rows.
        const pidHeartbeatSec = computed(() => {
            if (!heaters.value || !heaters.value.length) return null;
            let minAge = null;
            for (const h of heaters.value) {
                if (!h.enabled) continue;
                const age = heaterFreshnessSeconds(h.last_published_at);
                if (age == null) continue;
                if (minAge === null || age < minAge) minAge = age;
            }
            return minAge;  // null = no enabled heater has published yet
        });
        function pidHeartbeatClass(sec) {
            if (sec == null)         return 'cf-badge-gray';
            if (sec < 60)            return 'cf-badge-green';   // < 1 min — actively ticking
            if (sec < 900)           return 'cf-badge-yellow';  // 1-15 min
            return 'cf-badge-red';                              // > 15 min — stalled
        }
        function pidHeartbeatLabel(sec) {
            if (sec == null)         return 'PID · —';
            if (sec < 60)            return 'PID · ' + sec + ' giây trước';
            if (sec < 3600)          return 'PID · ' + Math.floor(sec / 60) + ' phút trước';
            return 'PID · ' + Math.floor(sec / 3600) + ' giờ trước';
        }

        // ── Template ──────────────────────────────────────────
        return {
            zone, members, heaters, sensors, availableMembers,
            availableHeaterChannels, history, telemetry,
            powerHistory,                        // server activities feed
            loading, refreshing, lastUpdated,
            manualEnabled, manualTemp, manualNote, submittingOverride,
            fallbackDelta, savingDelta,
            heaterEditOpen, heaterEditTarget, heaterEditForm, heaterEditSaving,
            heaterOverrideOpen, heaterOverrideTarget, heaterOverrideForm, heaterOverrideSaving,
            sensorAssignBusy,
            zsAddOpen, zsAddSensor, zsAddSubSensor, zsAddWeight, zsAddLabel,
            zsCandidates, zsAvailableSubs, zsSaving, availableCandidates,
            availableTempSubs, canAddSelected,
            memberAddCode, memberAdding,
            backToBrooder,
            TEMP_MIN, TEMP_MAX, DELTA_MIN, DELTA_MAX,
            dayAgePresets, applyPreset,
            CHART_W, CHART_H, CHART_PAD, tempChart, powerChart, tempTicks,
            timeAxisTicks,
            onlineHeaterCount,
            formatLastSeen, lastSeenClass,
            heaterFreshnessSeconds, heaterReason,
            pidHeartbeatSec, pidHeartbeatClass, pidHeartbeatLabel,
            syncManualFormToZone,
            reloadAll, saveOverride, clearOverride, saveFallbackDelta,
            openHeaterNew, openHeaterEdit, saveHeater, deleteHeater,
            heaterToDelete, confirmDeleteHeater, cancelDeleteHeater,
            quickAssignHeaterChannel,
            openHeaterOverride, saveHeaterOverride, clearHeaterOverride,
            assignSensorToHeater, setSensorMode,
            scrollToMembersSection,
            addMember, removeMember,
            openSensorAdd, addSensor, removeSensor, updateSensorWeight,
            // Boost (sấy trấu) + standby (chờ gà) state + handlers.
            // Without these the template @click="startBoost(...)" throws
            // "startBoost is not a function" and v-if="boostActive" is always
            // falsy (undefined) — the cancel/active UI never shows.
            boostActive, boostPower, boostSecondsLeft, boostBusy,
            standbyActive, standbyPower, standbySince, standbyBusy,
            // PLUS TIME is always on — no handlers to expose.
            startBoost, cancelBoost,
            startStandby, cancelStandby,
            // Cai nhiệt (140, 2026-12-16).
            weanActive, weanPct, weanFrom, weanRate, weanHoldingZero, weanBusy,
            startWean, stopWean,
            // Trao quyền THERMAL (2026-12-16).
            releaseToThermal, releaseBusy, hasActiveOverride,
            // Custom boost modal (≤12h + continuous).
            boostModalOpen, boostModalPower, boostDurationMin, boostContinuous,
            openBoostModal, submitCustomBoost, fmtBoostDuration,
            // MANIFEST state + handlers (2026-10-01)
            manifestActive, manifestPStar, manifestSource, manifestRate,
            manifestHolding, manifestObserverOwned, manifestMeasuredAt,
            manifestStale, manifestBusy,
            manifestOpen, manifestInput, manifestTuning,
            // Ambient feedforward display (2026-10-02) — k ships at 0.
            manifestAmbC, manifestAmbOffset, manifestAmbStale,
            openManifestDialog, measureManifest, startManifest, cancelManifest,
            toggleObserverOwnership,
            manifestRateText, manifestFreshness,
            // Outdoor ambient reference (display only, 2026-10-02)
            evOutdoor, syncEvOutdoor, evOutdoorAge,
            // PLUS TIME tuning (hot-reloadable, 2026-09-30) — lives in
            // the advanced-params <details> now (lazy fetch on open).
            PLUS_TIME_FIELDS,
            plusTimeTuning, plusTimeTuningBusy,
            plusTimeTuningSavedAt, plusTimeTuningNote,
            savePlusTimeTuning,
            // S5: owner card + THERMAL + khẩn cấp/test-mode
            pollError,
            controllerOwner, ownerMeta,
            // S6 language layer
            statusSentence, ENV_BADGE,
            thermalModelSentence, thermalModelTooltip,
            advTuningLoaded, onAdvTuningToggle,
            thermalEnabled, thermalModel, thermalEnv, thermalBusy,
            thermalOffConfirm, doThermalToggle, toggleThermal,
            thermalTuning, thermalTuningBusy, thermalTuningSavedAt,
            THERMAL_FIELDS, saveThermalTuning,
            thermalModelSourceClass, thermalModelSourceLabel,
            estopActive, estopSince, estopBy, estopNoteText, estopBusy,
            estopModal, estopActivateNote,
            openEstopActivate, confirmEstopActivate, confirmEstopRelease,
            testActive, testPowerInput, testDurationMin, testSecondsLeft,
            testPowerNow, testBusy, startTestMode, cancelTestMode,
            relTime, powerSourceClass, powerPctClass,   // server-activities row formatters
            sourceTooltip,                              // human-readable source badge tooltip
            fmtNum, fmtDate,
        };
    },

    template: `
    <div class="cf-container">

        <!-- 1. Header bar with back button -->
        <div class="cf-header-bar">
            <div class="cf-header-left">
                <button class="btn btn-ghost" @click="backToBrooder">
                    &larr; Quay lại
                </button>
                <div class="cf-header-icon" style="background-color: #d97706;">
                    <svg xmlns="http://www.w3.org/2000/svg" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                        <path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/>
                    </svg>
                </div>
                <div>
                    <h1 class="cf-h1">{{ zone ? zone.name : 'Zone' }}</h1>
                    <p class="cf-subtitle">
                        <span v-if="zone && zone.barn_name">Trại {{ zone.barn_name }} &middot; </span>
                        {{ members.length }} ESP32 &middot; {{ heaters.length }} heater
                    </p>
                </div>
            </div>
            <div class="cf-header-right">
                <span v-if="zone" class="cf-brooder-status-pill"
                      :class="zone.mode === 'failsafe' ? 'is-warning'
                              : zone.mode === 'stale' ? 'is-warning'
                              : zone.online ? 'is-connected' : 'is-disconnected'">
                    <span class="dot"></span>
                    <span v-if="zone.mode === 'failsafe'">Failsafe</span>
                    <span v-else-if="zone.mode === 'stale'">Stale</span>
                    <span v-else-if="zone.online">Online</span>
                    <span v-else>Offline</span>
                </span>
                <button class="cf-btn-secondary cf-btn-sm" :disabled="refreshing" @click="reloadAll">
                    <span v-if="refreshing">&#9203;</span>
                    <span v-else>&#128260;</span>
                    Tải lại
                </button>
            </div>
        </div>

        <!-- S5: loader/dashboard error — hiển thị thay vì nuốt im lặng -->
        <div v-if="pollError" class="cf-brooder-nozone-banner mt-2"
             style="background:#fef2f2;border-color:#fecaca;">
            <div class="cf-brooder-nozone-banner-icon">&#9888;&#65039;</div>
            <div class="cf-brooder-nozone-banner-body">
                <div class="cf-brooder-nozone-banner-title">
                    Lỗi tải dữ liệu: {{ pollError }}
                </div>
                <div class="cf-brooder-nozone-banner-text">
                    Số liệu trên màn hình có thể đã cũ. Bấm Tải lại để thử tiếp.
                </div>
            </div>
        </div>

        <!-- Skeleton -->
        <div v-if="loading" class="cf-cards-grid mt-4">
            <div v-for="i in 4" :key="i" class="cf-barn-card animate-pulse">
                <div class="cf-card-content">
                    <div class="h-3 bg-gray-200 rounded w-1/3 mb-3"></div>
                    <div class="h-8 bg-gray-200 rounded w-1/2"></div>
                </div>
            </div>
        </div>

        <template v-else-if="zone">

            <!-- v1.5.3: warning banner when zone has no reference sensors.
                 The firmware's heaterEnabled gate flips false when
                 zone_temp_sources === 0, so the ESP32's heater is OFF until
                 an operator adds at least one zone sensor via the
                 Zone Sensors panel below. Mirrors the loud "HEATER DISABLED"
                 log the firmware emits once per device lifetime. -->
            <div v-if="!zone.zone_sensors_count"
                 class="cf-brooder-nozone-banner mt-4">
                <div class="cf-brooder-nozone-banner-icon">&#9888;&#65039;</div>
                <div class="cf-brooder-nozone-banner-body">
                    <div class="cf-brooder-nozone-banner-title">
                        Chưa cấu hình Zone Sensor — heater đang TẮT
                    </div>
                    <div class="cf-brooder-nozone-banner-text">
                        Firmware v1.5.3 bỏ Tier-2 fallback (server là nguồn
                        quyết định duy nhất). Brooder sẽ KHÔNG chạy heater
                        cho tới khi zone này nhận được ít nhất 1 zone sensor.
                        Thêm ở panel <em>Zone Sensors</em> bên dưới.
                    </div>
                </div>
            </div>

            <!-- 2. KPI grid (4 cards) -->
            <div class="cf-cards-grid mt-4">
                <div class="cf-barn-card">
                    <div class="cf-card-content">
                        <div class="cf-card-top-row">
                            <div class="cf-card-identity">
                                <div class="cf-card-icon-box" style="background:#fef2f2;color:#dc2626;">
                                    <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                                        <path d="M14 4v10.54a4 4 0 1 1-4 0V4a2 2 0 0 1 4 0Z"/>
                                    </svg>
                                </div>
                                <div>
                                    <h3 class="cf-card-title">Nhiệt zone (weighted avg)</h3>
                                    <div class="cf-card-meta-line">
                                        {{ zone.zone_sensors_count || 0 }} sensor
                                        <span v-if="zone.pid_source" class="cf-card-meta-bullet">&middot;</span>
                                        <span v-if="zone.pid_source">{{ zone.pid_source }}</span>
                                    </div>
                                </div>
                            </div>
                        </div>
                        <div class="mt-3 text-2xl font-bold text-gray-900">
                            <span v-if="zone.last_zone_temp != null">{{ fmtNum(zone.last_zone_temp, 1) }}&deg;C</span>
                            <span v-else class="cf-text-muted text-base font-normal">&mdash;</span>
                        </div>
                    </div>
                </div>

                <div class="cf-barn-card">
                    <div class="cf-card-content">
                        <div class="cf-card-top-row">
                            <div class="cf-card-identity">
                                <div class="cf-card-icon-box" style="background:#f0fdf4;color:#16a34a;">
                                    <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                                        <circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/>
                                    </svg>
                                </div>
                                <div>
                                    <h3 class="cf-card-title">Setpoint</h3>
                                    <div class="cf-card-meta-line">
                                        <span v-if="zone.manual_setpoint != null">Manual override</span>
                                        <span v-else>Auto theo ngày tuổi</span>
                                    </div>
                                </div>
                            </div>
                            <span v-if="zone.manual_setpoint != null" class="cf-badge cf-badge-yellow">Manual</span>
                            <span v-else class="cf-badge cf-badge-green">Auto</span>
                        </div>
                        <div class="mt-3 text-2xl font-bold text-gray-900">
                            <span v-if="zone.effective_setpoint != null">{{ fmtNum(zone.effective_setpoint, 1) }}&deg;C</span>
                            <span v-else class="cf-text-muted text-base font-normal">&mdash;</span>
                        </div>
                    </div>
                </div>

                <div class="cf-barn-card">
                    <div class="cf-card-content">
                        <div class="cf-card-top-row">
                            <div class="cf-card-identity">
                                <div class="cf-card-icon-box"
                                     :style="zone.online ? 'background:#fffbeb;color:#d97706;' : 'background:#f1f5f9;color:#64748b;'">
                                    <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                                        <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>
                                    </svg>
                                </div>
                                <div>
                                    <h3 class="cf-card-title">Tổng công suất</h3>
                                    <div class="cf-card-meta-line">
                                        Tổng {{ heaters.length }} chảo
                                    </div>
                                </div>
                            </div>
                        </div>
                        <div class="mt-3 text-2xl font-bold text-gray-900">
                            <span v-if="zone.last_power_total_pct != null">{{ fmtNum(zone.last_power_total_pct, 0) }}%</span>
                            <span v-else class="cf-text-muted text-base font-normal">&mdash;</span>
                        </div>
                    </div>
                </div>

                <div class="cf-barn-card">
                    <div class="cf-card-content">
                        <div class="cf-card-top-row">
                            <div class="cf-card-identity">
                                <div class="cf-card-icon-box" style="background:#eff6ff;color:#2563eb;">
                                    <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                                        <rect x="4" y="4" width="16" height="16" rx="2"/>
                                        <path d="M9 9h6v6H9z"/>
                                    </svg>
                                </div>
                                <div>
                                    <h3 class="cf-card-title">Heater online</h3>
                                    <div class="cf-card-meta-line">
                                        {{ onlineHeaterCount }} / {{ heaters.length }} bật
                                    </div>
                                </div>
                            </div>
                        </div>
                        <div class="mt-3 text-2xl font-bold text-gray-900">
                            {{ onlineHeaterCount }}
                        </div>
                    </div>
                </div>
            </div>

            <!-- 3. Members section (ESP32 brooders in this zone) -->
            <div id="brooder-members-section" class="card mt-4">
                <div class="flex items-start justify-between gap-3 mb-3">
                    <div>
                        <div class="card-title">ESP32 brooder trong zone</div>
                        <div class="cf-text-muted text-sm mt-1">
                            Mỗi ESP32 có thể điều khiển tối đa 2 chảo (DAC1 + DAC2).
                            Zone controller sẽ publish lệnh <code>power</code> tới tất cả ESP bên dưới.
                        </div>
                    </div>
                </div>
                <div v-if="members.length" class="cf-table-wrapper">
                    <table class="cf-table">
                        <thead>
                            <tr>
                                <th>ESP32</th>
                                <th>Mode</th>
                                <th>SHT40 (T_min)</th>
                                <th>PID nguồn</th>
                                <th class="text-center">Online</th>
                                <th></th>
                            </tr>
                        </thead>
                        <tbody>
                            <tr v-for="m in members" :key="m.device_code" class="cf-brooder-member-row">
                                <td>
                                    <code>{{ m.device_code }}</code>
                                    <span v-if="m.cycle_id" class="cf-text-muted">&middot; cycle #{{ m.cycle_id }}</span>
                                </td>
                                <td>
                                    <span v-if="m.mode === 'failsafe'" class="cf-badge cf-badge-red">Failsafe</span>
                                    <span v-else-if="m.mode === 'normal'" class="cf-badge cf-badge-green">Normal</span>
                                    <span v-else-if="m.mode === 'offline'" class="cf-badge cf-badge-gray">Offline</span>
                                    <span v-else class="cf-badge cf-badge-gray">{{ m.mode || '?' }}</span>
                                </td>
                                <td>
                                    <span v-if="m.last_temp_min != null">{{ fmtNum(m.last_temp_min, 1) }}&deg;C</span>
                                    <span v-else class="cf-text-muted">&mdash;</span>
                                    <span v-if="m.last_hum_avg != null" class="cf-text-muted text-xs ml-1">
                                        H {{ fmtNum(m.last_hum_avg, 0) }}%
                                    </span>
                                </td>
                                <td>
                                    <span v-if="m.pid_source" class="cf-badge"
                                          :class="m.pid_source === 'local+delta' ? 'cf-badge-green'
                                                : m.pid_source === 'local' ? 'cf-badge-yellow'
                                                : 'cf-badge-gray'"
                                          :title="'PID input source ESP32 báo cáo: ' + m.pid_source">
                                        {{ m.pid_source }}
                                    </span>
                                    <span v-else class="cf-text-muted">&mdash;</span>
                                </td>
                                <td class="text-center">
                                    <span :class="['cf-badge', lastSeenClass(m.last_seen_seconds)]"
                                          :title="m.last_telemetry_at
                                                  ? 'Cập nhật lúc ' + m.last_telemetry_at
                                                  : 'Chưa từng nhận telemetry'">
                                        {{ formatLastSeen(m.last_seen_seconds) }}
                                    </span>
                                </td>
                                <td>
                                    <button class="cf-btn cf-btn-ghost cf-btn-xs"
                                            @click="removeMember(m.device_code)">
                                        &#10005; Gỡ
                                    </button>
                                </td>
                            </tr>
                        </tbody>
                    </table>
                </div>
                <div v-else class="cf-empty-inline">
                    Chưa có ESP32 nào trong zone. Bấm <b>+ Thêm ESP</b> ở panel bên dưới.
                </div>
            </div>

            <!-- 5. Heaters section -->
            <div class="card mt-4">
                <div class="flex items-start justify-between gap-3 mb-3">
                    <div>
                        <div class="card-title">Heaters trong zone</div>
                        <div class="cf-text-muted text-sm mt-1">
                            <b>Heater</b> = 1 đầu ra vật lý trên ESP32
                            (<code>ch1</code> hoặc <code>ch2</code> = 1 bóng sưởi / chảo nhiệt).
                            Mỗi ESP32 có tối đa 2 heater (DAC1 + DAC2).
                            Zone controller chia PID output theo tỷ lệ
                            <code>max-power</code> của từng heater
                            (<code>heater_i&nbsp;% = pid &times; w_i / &Sigma;w</code>).
                        </div>
                    </div>
                    <button class="cf-btn-primary cf-btn-sm flex-shrink-0"
                            :disabled="!members.length"
                            :title="!members.length
                                    ? 'Cần thêm ESP32 vào zone trước (xem panel phía dưới)'
                                    : 'Gán 1 channel ESP32 làm heater'"
                            @click="openHeaterNew">
                        + Thêm heater
                    </button>
                </div>
                <div v-if="heaters.length" class="cf-table-wrapper">
                    <table class="cf-table">
                        <thead>
                            <tr>
                                <th>ESP32</th>
                                <th class="text-center">Channel</th>
                                <th>Nhãn</th>
                                <th class="text-right">Max (W)</th>
                                <th class="text-right">Hiện tại (%)</th>
                                <th class="text-right">Setpoint</th>
                                <th class="text-right">Delta</th>
                                <th class="text-center">Bật</th>
                                <th></th>
                            </tr>
                        </thead>
                        <tbody>
                            <tr v-for="h in heaters" :key="h.id" class="cf-brooder-heater-row">
                                <td><code>{{ h.device_code }}</code></td>
                                <td class="text-center">
                                    <span class="cf-badge cf-badge-blue">ch{{ h.channel }}</span>
                                </td>
                                <td>{{ h.label || '—' }}</td>
                                <td class="text-right">{{ fmtNum(h.max_power_w, 0) }}</td>
                                <td class="text-right">
                                    <div class="cf-brooder-heater-power-bar">
                                        <div class="cf-brooder-heater-power-fill"
                                             :style="'width:' + (h.last_power_pct || 0) + '%'"></div>
                                        <span class="cf-brooder-heater-power-text">
                                            {{ h.last_power_pct || 0 }}%
                                        </span>
                                    </div>
                                    <div class="cf-text-muted text-xs mt-0.5"
                                         style="cursor:help; border-bottom:1px dotted #cbd5e1;"
                                         :title="heaterReason(h)">
                                        <template v-if="h.last_published_at">
                                            {{ formatLastSeen(heaterFreshnessSeconds(h.last_published_at)) }}
                                        </template>
                                        <template v-else>
                                            chưa có lệnh
                                        </template>
                                    </div>
                                </td>
                                <td class="text-right">
                                    <span :class="h.manual_setpoint != null ? 'cf-badge cf-badge-yellow' : 'cf-text-muted'">
                                        {{ fmtNum(h.effective_setpoint ?? h.manual_setpoint, 1) }}&deg;C
                                        <template v-if="h.manual_setpoint != null">&nbsp;Manual</template>
                                    </span>
                                </td>
                                <td class="text-right">
                                    <span :class="h.fallback_delta_c ? 'cf-badge' : 'cf-text-muted'">
                                        {{ (h.fallback_delta_c || 0) >= 0 ? '+' : '' }}{{ fmtNum(h.fallback_delta_c || 0, 1) }}&deg;C
                                    </span>
                                </td>
                                <td class="text-center">
                                    <span :class="h.enabled ? 'cf-badge cf-badge-green' : 'cf-badge cf-badge-gray'">
                                        {{ h.enabled ? 'on' : 'off' }}
                                    </span>
                                </td>
                                <td>
                                    <button class="cf-btn cf-btn-ghost cf-btn-xs mr-1"
                                            @click="openHeaterOverride(h)">Override</button>
                                    <button class="cf-btn cf-btn-ghost cf-btn-xs mr-1"
                                            @click="openHeaterEdit(h)">Sửa</button>
                                    <button class="cf-btn cf-btn-ghost cf-btn-xs"
                                            @click="deleteHeater(h)">&#10005;</button>
                                </td>
                            </tr>
                        </tbody>
                    </table>
                </div>
                <div v-else-if="!members.length" class="cf-brooder-heater-empty-pre">
                    <div class="cf-brooder-heater-empty-pre-title">
                        ⚠ Chưa có ESP32 trong zone — không thể tạo heater
                    </div>
                    <div class="cf-text-muted text-sm mt-1 mb-3">
                        Heater phải gắn với <b>1 channel của 1 ESP32</b>.
                        Bước 1: cuộn xuống panel <b>"ESP32 brooder trong trại nhưng chưa thuộc zone"</b>
                        và bấm <b>+ Thêm</b> bên cạnh ESP32 muốn gán vào zone này.
                    </div>
                    <button class="cf-btn-secondary cf-btn-sm"
                            @click="scrollToMembersSection">
                        ↓ Đi tới panel ESP32
                    </button>
                </div>
                <div v-else class="cf-empty-inline">
                    Có {{ members.length }} ESP32 trong zone nhưng chưa gán heater.
                    Bấm <b>+ Thêm heater</b> hoặc dùng panel <b>"Channel ESP32 chưa gán"</b> phía dưới.
                </div>

                <!-- 7. Available heater channels -->
                <div v-if="availableHeaterChannels.length" class="cf-brooder-available-panel mt-4 pt-3 border-t border-gray-200">
                    <div class="text-sm font-semibold text-gray-800 mb-2">
                        Channel ESP32 chưa gán ({{ availableHeaterChannels.length }})
                    </div>
                    <div class="cf-text-muted text-xs mb-3">
                        Mỗi ESP có 2 channel (ch1, ch2). Bấm <b>Gán</b> để thêm vào zone.
                    </div>
                    <div class="flex flex-wrap gap-2">
                        <div v-for="item in availableHeaterChannels" :key="item.device_code + '#' + item.channel"
                             class="cf-brooder-available-pill">
                            <code>{{ item.device_code }}</code>
                            <span class="cf-badge cf-badge-blue ml-1">ch{{ item.channel }}</span>
                            <button class="cf-btn-primary cf-btn-xs ml-2"
                                    @click="quickAssignHeaterChannel(item)">+ Gán</button>
                        </div>
                    </div>
                </div>
            </div>

            <!-- 4. Zone sensors -->
            <div class="card mt-4">
                <div class="flex items-start justify-between gap-3 mb-3">
                    <div>
                        <div class="card-title">Sensor tham chiếu vùng</div>
                        <div class="cf-text-muted text-sm mt-1">
                            Weighted avg các sensor này được publish tới tất cả ESP trong zone mỗi 20s.
                        </div>
                    </div>
                    <button v-if="!zsAddOpen" class="cf-btn-primary cf-btn-sm flex-shrink-0"
                            @click="openSensorAdd">+ Thêm sensor</button>
                </div>

                <div v-if="sensors.length" class="cf-table-wrapper">
                    <table class="cf-table">
                        <thead>
                            <tr>
                                <th>Sensor</th>
                                <th class="text-center">Sub</th>
                                <th class="text-center">Weight</th>
                                <th>Heater</th>
                                <th class="text-right">Nhiệt</th>
                                <th>Cập nhật</th>
                                <th>Ghi chú</th>
                                <th></th>
                            </tr>
                        </thead>
                        <tbody>
                            <tr v-for="s in sensors" :key="s.id">
                                <td>
                                    <code>{{ s.sensor_device_code }}</code>
                                    <span v-if="s.sensor_name" class="cf-text-muted">&middot; {{ s.sensor_name }}</span>
                                </td>
                                <td class="text-center">
                                    <span v-if="s.sub_sensor"
                                          class="cf-badge cf-badge-blue">{{ (s.sub_sensor || 'a').toUpperCase() }}</span>
                                    <span v-else class="cf-text-muted">&mdash;</span>
                                </td>
                                <td class="text-center">
                                    <input type="number" step="0.1" min="0" max="10"
                                           :value="s.weight" :disabled="zsSaving"
                                           class="cf-input"
                                           style="width:5rem; text-align:center; padding:0.25rem 0.5rem;"
                                           @change="(e) => updateSensorWeight(
                                               s.sensor_device_code,
                                               e.target.value)">
                                </td>
                                <td>
                                    <!-- 2026-09-28 zone-pool default — segmented toggle
                                         switches between Zone-pool (mặc định) and Per-heater.
                                         Heater picker dropdown appears only in Heater mode. -->
                                    <div class="cf-segmented"
                                         :class="sensorAssignBusy ? 'opacity-50' : ''"
                                         role="group"
                                         :aria-label="'Chế độ sensor ' + s.sensor_device_code">
                                        <button type="button"
                                                class="cf-segmented-btn cf-segmented-pool"
                                                :class="s.heater_id == null ? 'active' : ''"
                                                :disabled="sensorAssignBusy"
                                                :title="'Zone-pool: trung bình hoá sensor cho cả zone'"
                                                @click="setSensorMode(s.id, 'pool')">
                                            ◯ Zone-pool
                                        </button>
                                        <button type="button"
                                                class="cf-segmented-btn cf-segmented-heater"
                                                :class="s.heater_id != null ? 'active' : ''"
                                                :disabled="sensorAssignBusy"
                                                :title="'Gán riêng sensor cho 1 heater cụ thể'"
                                                @click="setSensorMode(s.id, 'heater')">
                                            ● Per-heater
                                        </button>
                                    </div>
                                    <!-- Heater picker — shown only in Per-heater mode -->
                                    <select v-if="s.heater_id != null"
                                            class="cf-input mt-1"
                                            style="padding:0.2rem 0.5rem; font-size:0.75rem; min-width:9rem;"
                                            :value="s.heater_id"
                                            :disabled="sensorAssignBusy"
                                            @change="(e) => assignSensorToHeater(s.id, Number(e.target.value))">
                                        <option v-for="h in heaters" :key="h.id" :value="h.id">
                                            {{ h.device_code }} ch{{ h.channel }}{{ h.label ? ' (' + h.label + ')' : '' }}
                                        </option>
                                    </select>
                                    <div v-else class="cf-text-muted text-xs mt-1">
                                        Trung bình hoá cho cả zone
                                    </div>
                                </td>
                                <td class="text-right">
                                    <span v-if="s.last_value != null">{{ fmtNum(s.last_value, 1) }}&deg;C</span>
                                    <span v-else class="cf-text-muted">&mdash;</span>
                                </td>
                                <td>
                                    <span v-if="s.last_time" class="cf-text-muted text-xs">{{ fmtDate(s.last_time) }}</span>
                                    <span v-else class="cf-text-muted">&mdash;</span>
                                </td>
                                <td>{{ s.label || '' }}</td>
                                <td>
                                    <button class="cf-btn cf-btn-ghost cf-btn-xs" :disabled="zsSaving"
                                            @click="removeSensor(s.sensor_device_code, s.sub_sensor)">
                                        &#10005; Gỡ
                                    </button>
                                </td>
                            </tr>
                        </tbody>
                    </table>
                </div>
                <div v-else class="cf-empty-inline">
                    Chưa có zone sensor nào. Thêm sensor để PID hoạt động.
                    Mặc định sensor sẽ ở chế độ <b>Zone-pool</b> — phù hợp cho
                    zone úm nhỏ (cảm biến được trung bình hoá cho mọi heater).
                </div>

                <!-- Sensor add form -->
                <div v-if="zsAddOpen" class="bg-gray-50 rounded p-3 mt-3">
                    <div class="cf-form-group">
                        <label class="cf-label">Sensor (cùng trại)</label>
                        <select v-model="zsAddSensor" class="cf-select">
                            <option value="" disabled>— chọn sensor —</option>
                            <option v-for="c in availableCandidates" :key="c.device_code" :value="c.device_code">
                                {{ c.device_code }}<template v-if="c.name"> · {{ c.name }}</template><template v-if="c.no_data"> — ⚠ chưa có dữ liệu</template>
                            </option>
                        </select>
                    </div>
                    <!-- Sub-sensor picker (shown only for multi-SHT40 devices
                         with at least one un-attached temperature sub) -->
                    <div v-if="zsAddSensor && zsAvailableSubs.filter(s => s.sensor_type === 'temperature').length > 1"
                         class="cf-form-group mt-2">
                        <label class="cf-label">Sub-sensor (cảm biến con)</label>
                        <div v-if="availableTempSubs.length > 0"
                             class="flex gap-2 flex-wrap">
                            <label v-for="sub in availableTempSubs"
                                   :key="sub.sub_sensor"
                                   class="cf-badge cf-badge-blue"
                                   style="cursor:pointer; padding:0.4rem 0.7rem;">
                                <input type="radio" v-model="zsAddSubSensor"
                                       :value="sub.sub_sensor"
                                       style="margin-right:0.3rem;">
                                {{ (sub.sub_sensor || 'a').toUpperCase() }}
                                <span class="cf-text-muted text-xs ml-1"
                                      style="font-weight:400;">
                                    ({{ sub.value != null ? sub.value.toFixed(1) : '—' }}&deg;C)
                                </span>
                            </label>
                        </div>
                        <div v-else class="cf-text-muted text-sm">
                            Tất cả sub-sensor của device này đã được gán vào zone.
                        </div>
                    </div>
                    <div class="grid grid-cols-2 gap-3 mt-2">
                        <div class="cf-form-group">
                            <label class="cf-label">Weight (0 → 10)</label>
                            <input type="number" v-model.number="zsAddWeight" step="0.1" min="0" max="10" class="cf-input">
                        </div>
                        <div class="cf-form-group">
                            <label class="cf-label">Ghi chú</label>
                            <input type="text" v-model="zsAddLabel" class="cf-input" placeholder="optional">
                        </div>
                    </div>
                    <!-- 2026-09-28 zone-pool default hint. Mode chỉ hiển thị ở
                         danh sách sensor (badge Zone-pool/Heater) — server tự
                         auto-flip khi sensor được gắn vào zone (heater_id=null
                         → is_shared=TRUE). Chỉ tick "Gán riêng cho heater" khi
                         zone có nhiều khu vực cần PID độc lập. -->
                    <div class="cf-text-muted text-xs mt-2 p-2 bg-gray-50 rounded">
                        <b>Chế độ mặc định:</b> Zone-pool — sensor được trung bình hoá
                        cho tất cả heater trong zone. Phù hợp cho zone úm nhỏ.
                        Để gán riêng sensor cho 1 heater, dùng dropdown <i>Heater</i>
                        ở bảng danh sách bên dưới sau khi thêm xong.
                    </div>
                    <div class="flex gap-2 mt-3">
                        <button class="cf-btn-primary cf-btn-sm"
                                :disabled="zsSaving || !zsAddSensor || !canAddSelected"
                                @click="addSensor">
                            <span v-if="zsSaving">&#9203;</span> Lưu
                        </button>
                        <button class="cf-btn cf-btn-ghost cf-btn-sm" :disabled="zsSaving" @click="zsAddOpen = false">
                            Huỷ
                        </button>
                    </div>
                </div>
            </div>

            <!-- 6. Available members panel -->
            <div v-if="zone.barn_id" class="card mt-4">
                <div class="cf-brooder-available-panel">
                    <div class="text-sm font-semibold text-gray-800 mb-2">
                        ESP32 brooder trong trại nhưng chưa thuộc zone
                    </div>
                    <div class="cf-text-muted text-xs mb-3">
                        ESP32 chưa được gán vào zone nào. Bấm <b>+ Thêm</b> để đưa vào zone này.
                    </div>
                    <div v-if="availableMembers.length" class="flex flex-wrap gap-2">
                        <div v-for="m in availableMembers" :key="m.device_code"
                             class="cf-brooder-available-pill">
                            <code>{{ m.device_code }}</code>
                            <button class="cf-btn-primary cf-btn-xs ml-2"
                                    :disabled="memberAdding" @click="memberAddCode = m.device_code; addMember()">
                                + Thêm
                            </button>
                        </div>
                    </div>
                    <div v-else class="cf-empty-inline">
                        Tất cả ESP32 brooder trong trại đã thuộc zone này (hoặc zone khác).
                    </div>
                </div>
            </div>

            <!-- 8. Vùng hành động (S6, 2026-12-07): đúng 3 card —
                 "Bộ điều khiển" | "Thí nghiệm & Khẩn cấp" |
                 "Cấu hình nâng cao" (ui_style_guide §4.3: 1–3 action card).
                 Lớp ngôn ngữ S6: statusSentence + badge env tiếng Việt;
                 chữ kỹ thuật lùi vào title tooltip. -->
            <div class="grid grid-cols-1 gap-4 mt-4">

                <!-- Card 1 — Bộ điều khiển -->
                <div class="card">
                    <div class="card-title mb-1 flex items-center gap-2">
                        <span>Bộ điều khiển</span>
                        <span class="cf-badge" :class="ownerMeta(controllerOwner).cls"
                              title="Ưu tiên: dừng khẩn cấp > gia nhiệt nhanh > chờ gà > test > cai nhiệt > THERMAL > MANIFEST > PLUS TIME">
                            {{ ownerMeta(controllerOwner).label }}
                        </span>
                    </div>
                    <div class="text-sm font-medium mb-3">{{ statusSentence }}</div>

                    <!-- Nút trao quyền THERMAL — LUÔN hiện (người dùng muốn
                         một lối "về THERMAL" nằm sẵn). Disable + đổi hint khi
                         chẳng còn gì để hủy. -->
                    <div class="flex flex-wrap items-center gap-2 mb-3">
                        <button class="cf-btn cf-btn-sm bg-green-50 hover:bg-green-100 text-green-800 border border-green-300 disabled:opacity-50"
                                :disabled="releaseBusy || !hasActiveOverride"
                                :title="hasActiveOverride
                                    ? 'Hủy MỌI lệnh chủ động (sấy trấu / chờ gà / test / MANIFEST) và trao quyền điều khiển lại cho THERMAL. KHÔNG nhả Dừng nóng — dừng nóng phải admin nhả riêng.'
                                    : 'Không có lệnh chủ động nào đang chạy — THERMAL đã là chủ zone.'">
                            <span v-if="releaseBusy">&#9203;</span> 🌡 Trao quyền THERMAL
                        </button>
                        <span class="cf-text-muted text-xs">
                            {{ hasActiveOverride
                                ? 'Hủy sấy / chờ gà / test / MANIFEST đang chạy'
                                : 'Đang chạy THERMAL — không có lệnh nào để hủy' }}
                        </span>
                    </div>

                    <!-- Hàng 1: Chế độ tạm thời (boost + standby compact) -->
                    <div class="border-t pt-3 mb-3">
                        <div class="cf-text-muted text-xs uppercase mb-2">Chế độ tạm thời</div>
                        <div v-if="!boostActive && !standbyActive && !weanActive" class="flex flex-wrap items-center gap-2">
                            <button class="cf-btn cf-btn-sm bg-red-100 hover:bg-red-200 text-red-800 border border-red-300 disabled:opacity-50"
                                    :disabled="boostBusy"
                                    title="Ép toàn bộ heater lên 95% trong 60 giây — sấy trấu, nâng nhiệt trước khi thả gà con. Hết giờ tự trả về điều khiển thường."
                                    @click="startBoost(60, 95)">
                                🔥 Sấy trấu 95% / 60s
                            </button>
                            <button class="cf-btn cf-btn-sm bg-red-50 hover:bg-red-100 text-red-700 border border-red-200 disabled:opacity-50"
                                    :disabled="boostBusy"
                                    title="Bản ngắn của sấy trấu — 95% trong 30 giây"
                                    @click="startBoost(30, 95)">95% / 30s</button>
                            <button class="cf-btn cf-btn-sm bg-red-50 hover:bg-red-100 text-red-700 border border-red-200 disabled:opacity-50"
                                    :disabled="boostBusy"
                                    title="Nhẹ hơn — 80% trong 15 giây"
                                    @click="startBoost(15, 80)">80% / 15s</button>
                            <button class="cf-btn cf-btn-sm bg-red-50 hover:bg-red-100 text-red-700 border border-red-200 disabled:opacity-50"
                                    :disabled="boostBusy"
                                    title="Chọn công suất + thời lượng tùy ý (≤12h) — hoặc Continuous mode có deadman nhắc 45′/90′."
                                    @click="openBoostModal">⏱ Tùy chỉnh…</button>
                            <span class="text-gray-300 mx-1">|</span>
                            <button class="cf-btn cf-btn-sm bg-blue-100 hover:bg-blue-200 text-blue-800 border border-blue-300 disabled:opacity-50"
                                    :disabled="standbyBusy"
                                    title="Giữ toàn bộ heater ở mức thấp cho tới khi bạn tắt (hoặc bật sấy trấu) — ủ ấm chuồng chờ gà về, không đốt lò vô ích."
                                    @click="startStandby(10)">
                                🐔 Chờ gà 10%
                            </button>
                            <button class="cf-btn cf-btn-sm bg-blue-50 hover:bg-blue-100 text-blue-700 border border-blue-200 disabled:opacity-50"
                                    :disabled="standbyBusy" @click="startStandby(15)">15%</button>
                            <button class="cf-btn cf-btn-sm bg-blue-50 hover:bg-blue-100 text-blue-700 border border-blue-200 disabled:opacity-50"
                                    :disabled="standbyBusy" @click="startStandby(20)">20%</button>
                            <span class="text-gray-300 mx-1">|</span>
                            <button class="cf-btn cf-btn-sm bg-amber-100 hover:bg-amber-200 text-amber-800 border border-amber-300 disabled:opacity-50"
                                    :disabled="weanBusy"
                                    title="Cai nhiệt: giảm từ từ mọi chảo về 0% (5%/phút ≈ 20 phút từ 100%→0) rồi GIỮ 0 tới khi bạn dừng. THERMAL vẫn học âm thầm nên bật lại không mất kinh nghiệm — dùng khi gần tới ngày thả gà khỏi úm."
                                    @click="startWean(5)">🐥 Cai nhiệt</button>
                            <button class="cf-btn cf-btn-sm bg-amber-50 hover:bg-amber-100 text-amber-700 border border-amber-200 disabled:opacity-50"
                                    :disabled="weanBusy"
                                    title="Cai chậm hơn — 2%/phút (≈50 phút từ 100%→0)"
                                    @click="startWean(2)">chậm 2%/ph</button>
                        </div>
                        <div v-else class="flex flex-wrap items-center gap-2">
                            <span v-if="boostActive" class="cf-badge cf-badge-orange animate-pulse">
                                ĐANG ÉP {{ boostPower }}% · còn {{ fmtBoostDuration(boostSecondsLeft) }}
                            </span>
                            <button v-if="boostActive" class="cf-btn-danger cf-btn-sm"
                                    :disabled="boostBusy" @click="cancelBoost">✕ Huỷ sấy</button>
                            <span v-if="standbyActive" class="cf-badge cf-badge-blue animate-pulse">
                                ĐANG GIỮ {{ standbyPower }}%
                            </span>
                            <button v-if="standbyActive" class="cf-btn-primary cf-btn-sm"
                                    :disabled="standbyBusy" @click="cancelStandby">✓ Về bình thường</button>
                            <span v-if="weanActive && !weanHoldingZero" class="cf-badge cf-badge-yellow animate-pulse">
                                ĐANG CAI NHIỆT → {{ weanPct != null ? weanPct : '—' }}%
                                (−{{ weanRate }}%/ph)
                            </span>
                            <span v-else-if="weanActive && weanHoldingZero" class="cf-badge cf-badge-gray">
                                ĐANG GIỮ 0% — cai xong
                            </span>
                            <button v-if="weanActive" class="cf-btn-primary cf-btn-sm"
                                    :disabled="weanBusy" @click="stopWean">✓ Về bình thường</button>
                        </div>
                        <div class="cf-text-muted text-xs mt-2">
                            Ép cả zone theo ý bạn trong lúc chuẩn bị — tự nối lại điều khiển thường khi tắt.
                        </div>
                    </div>

                    <!-- Hàng 2: Bộ điều khiển dài hạn (THERMAL + MANIFEST/PLUS TIME) -->
                    <div class="border-t pt-3 mb-3">
                        <div class="cf-text-muted text-xs uppercase mb-2">Bộ điều khiển dài hạn</div>
                        <div class="flex items-center gap-3 mb-2">
                            <label class="cf-brooder-toggle">
                                <input type="checkbox" :checked="thermalEnabled"
                                       :disabled="thermalBusy" @click.prevent="toggleThermal">
                                <span class="cf-brooder-toggle-slider"></span>
                            </label>
                            <span class="text-sm font-medium"
                                  :class="thermalEnabled ? 'text-green-700' : 'text-gray-500'">
                                <span v-if="thermalBusy">&#9203; Đang gửi…</span>
                                <span v-else-if="thermalEnabled">THERMAL đang chạy — model nhiệt + PID hợp nhất</span>
                                <span v-else>THERMAL tắt — zone chạy MANIFEST / PLUS TIME</span>
                            </span>
                        </div>
                        <div v-if="thermalEnabled" class="flex flex-wrap items-center gap-2 mb-2">
                            <span v-if="thermalEnv" class="cf-badge"
                                  :class="ENV_BADGE[thermalEnv.env_class] || 'cf-badge-gray'"
                                  :title="thermalEnv.note || ''">
                                {{ thermalEnv.label || thermalEnv.env_class || '—' }}
                            </span>
                            <span class="cf-text-muted text-xs"
                                  :title="thermalModelTooltip(thermalModel)">{{ thermalModelSentence(thermalModel) }}</span>
                        </div>
                        <!-- MANIFEST compact — 4-stat grid + details cũ tan thành 1 dòng -->
                        <div v-if="manifestActive" class="bg-green-50 border border-green-200 rounded p-2">
                            <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
                                <span class="font-medium text-green-900">
                                    P* {{ manifestPStar != null ? manifestPStar.toFixed(1) + '%' : '—' }}
                                </span>
                                <span class="cf-text-muted text-xs"
                                      title="MANIFEST giữ công suất quanh điểm cân bằng P* — mức mà zone đứng yên về nhiệt độ">
                                    {{ manifestSource === 'manual' ? 'bạn nhập tay' : manifestSource === 'auto' ? 'tự ước lượng' : (manifestSource || 'chưa rõ nguồn') }}<span v-if="manifestObserverOwned"> · observer tự chỉnh</span><span v-else> · P* khoá tay</span>
                                </span>
                                <span class="cf-text-muted text-xs"
                                      :title="manifestRateText() + ' · ' + manifestFreshness()">
                                    {{ manifestRate != null ? (manifestHolding ? 'đang giữ nhiệt' : (manifestRate > 0 ? '+' : '') + manifestRate.toFixed(3) + ' °C/phút') : 'chưa quan sát được tốc độ đổi nhiệt' }}
                                </span>
                                <span v-if="evOutdoor" class="cf-text-muted text-xs"
                                      title="Nhiệt độ ngoài trời tham chiếu + lượng bù vào P*">
                                    ngoài trời {{ evOutdoor.temperature_c.toFixed(1) }}°C ·
                                    {{ manifestAmbOffset !== 0
                                       ? 'bù ' + (manifestAmbOffset > 0 ? '+' : '') + manifestAmbOffset.toFixed(1) + '%'
                                       : 'bù tắt (k=0)' }}
                                </span>
                                <span v-if="manifestStale" class="cf-badge cf-badge-yellow"
                                      title="P* được đo ở setpoint khác — chỉ là điểm khởi đầu, hệ thống đã ngừng tự hiệu chỉnh">P* cũ</span>
                            </div>
                            <div class="flex flex-wrap gap-2 mt-2">
                                <button class="cf-btn cf-btn-sm" :disabled="manifestBusy"
                                        @click="openManifestDialog">✎ Sửa P*</button>
                                <button class="cf-btn cf-btn-sm" :disabled="manifestBusy"
                                        title="Đo P* ngay trên 6 giờ dữ liệu gần nhất (không ghi đè anchor)"
                                        @click="measureManifest">📐 Đo P*</button>
                                <button class="cf-btn cf-btn-sm"
                                        :disabled="manifestBusy || manifestPStar == null"
                                        :title="manifestObserverOwned ? 'Observer đang tự nâng/giảm P* theo sai số nhiệt — bấm để khoá lại, P* đứng nguyên ở số bạn nhập' : 'P* đang khoá tay, không tự đổi theo đêm — bấm để observer tự chỉnh theo sai số nhiệt'"
                                        @click="toggleObserverOwnership">
                                    {{ manifestObserverOwned ? '🔒 Lấy lại quyền chỉnh' : '🔓 Cho tự chỉnh' }}
                                </button>
                                <button class="cf-btn cf-btn-sm" :disabled="manifestBusy"
                                        @click="cancelManifest">✓ Tắt (về PLUS TIME)</button>
                            </div>
                        </div>
                        <div v-else-if="!thermalEnabled" class="flex flex-wrap items-center gap-2">
                            <span class="cf-text-muted text-xs">
                                Đang chạy PLUS TIME (mặc định, luôn bật) — bật MANIFEST để giữ quanh điểm cân bằng P*:
                            </span>
                            <button class="cf-btn cf-btn-sm" :disabled="manifestBusy"
                                    @click="openManifestDialog">Bật MANIFEST</button>
                            <button class="cf-btn cf-btn-sm" :disabled="manifestBusy"
                                    title="Đo P* trước khi bật — không ghi đè anchor"
                                    @click="measureManifest">📐 Đo P*</button>
                        </div>
                    </div>

                    <!-- Hàng 3: Setpoint thủ công — giữ nổi bật, gọn hơn -->
                    <div class="border-t pt-3 pb-1 rounded"
                         :class="manualEnabled ? 'bg-amber-50 border border-amber-300 px-3' : ''">
                        <div class="cf-text-muted text-xs uppercase mb-2">Setpoint thủ công (Manual Override)</div>
                        <div class="flex items-center gap-3 mb-3">
                            <label class="cf-brooder-toggle">
                                <input type="checkbox" v-model="manualEnabled">
                                <span class="cf-brooder-toggle-slider"></span>
                            </label>
                            <span class="text-sm font-medium"
                                  :class="manualEnabled ? 'text-yellow-700' : 'text-gray-500'">
                                {{ manualEnabled ? 'Đang khoá setpoint thủ công' : 'Đang theo bảng ngày tuổi' }}
                            </span>
                            <span class="cf-text-muted text-xs"
                                  title="Setpoint áp dụng cho cả zone, publish retained tới tất cả member ESP32.">
                                áp dụng cả zone
                            </span>
                        </div>

                    <!-- Day-age preset chips: one-click apply of the
                         SETPOINT_TABLE values from brooder_service.py. -->
                    <div class="mb-4">
                        <div class="text-xs text-gray-500 mb-2">Setpoint nhanh theo ngày tuổi:</div>
                        <div class="flex flex-wrap gap-2">
                            <button v-for="p in dayAgePresets" :key="p.label"
                                    class="cf-preset-chip px-2.5 py-1 text-xs rounded-md
                                           bg-blue-50 hover:bg-blue-100 border border-blue-200
                                           text-blue-800 transition
                                           disabled:opacity-50 disabled:cursor-not-allowed"
                                    :disabled="submittingOverride"
                                    :title="'Setpoint ' + p.value + '°C — ' + p.note"
                                    @click="applyPreset(p)">
                                <span class="font-medium">{{ p.label }}:</span>
                                <span class="font-bold ml-1">{{ p.value }}&deg;C</span>
                            </button>
                        </div>
                    </div>

                    <div v-if="manualEnabled" class="mb-4">
                        <div class="cf-brooder-slider-row">
                            <span class="text-xs text-gray-500">Setpoint:</span>
                            <input type="range" :min="TEMP_MIN" :max="TEMP_MAX" step="0.1"
                                   v-model.number="manualTemp" class="cf-brooder-slider">
                            <span class="cf-brooder-slider-value">{{ manualTemp.toFixed(1) }}&deg;C</span>
                        </div>
                    </div>
                    <div class="cf-form-group mb-3">
                        <label class="cf-label">Ghi chú (audit)</label>
                        <input type="text" v-model="manualNote" class="cf-input"
                               placeholder="VD: úm gà con ngày 3">
                    </div>
                    <div class="flex gap-2">
                        <button class="cf-btn-primary cf-btn-sm" :disabled="submittingOverride" @click="saveOverride">
                            <span v-if="submittingOverride">&#9203;</span>
                            {{ manualEnabled ? 'Áp dụng' : 'Xoá override (về auto)' }}
                        </button>
                        <button v-if="manualEnabled" class="cf-btn cf-btn-ghost cf-btn-sm"
                                :disabled="submittingOverride" @click="clearOverride">
                            Xoá thủ công
                        </button>
                    </div>
                </div>

                </div>

                <!-- Card 2 — Thí nghiệm & Khẩn cấp (e-stop tách riêng,
                     đáy card, divider đỏ — không lẫn với nút thường) -->
                <div class="card" :class="estopActive ? 'border-red-500 border-2' : ''">
                    <div class="card-title mb-2">Thí nghiệm &amp; Khẩn cấp</div>

                    <div class="mb-1 flex flex-wrap items-center gap-2">
                        <span class="text-sm font-medium">Test mode</span>
                        <span v-if="testActive" class="cf-badge cf-badge-yellow animate-pulse">
                            🧪 {{ testPowerNow }}% · còn {{ testSecondsLeft }}s
                        </span>
                        <button v-if="testActive" class="cf-btn cf-btn-sm"
                                :disabled="testBusy" @click="cancelTestMode">
                            <span v-if="testBusy">&#9203;</span> Huỷ test run
                        </button>
                        <template v-else>
                            <label class="text-xs text-gray-500" for="test-power">Công suất (%)</label>
                            <input id="test-power" type="number" min="0" max="100" step="1"
                                   v-model.number="testPowerInput"
                                   class="cf-input cf-input-sm w-20">
                            <label class="text-xs text-gray-500" for="test-dur">Phút</label>
                            <input id="test-dur" type="number" min="1" max="240" step="1"
                                   v-model.number="testDurationMin"
                                   class="cf-input cf-input-sm w-20">
                            <button class="cf-btn-primary cf-btn-sm"
                                    :disabled="testBusy" @click="startTestMode">
                                <span v-if="testBusy">&#9203;</span> Bắt đầu test
                            </button>
                        </template>
                    </div>
                    <div class="cf-text-muted text-xs mb-4"
                         title="Ép toàn zone chạy một mức công suất cố định trong thời gian chọn trước — dùng để đo model nhiệt (nguồn fit = test). Hết giờ, bộ điều khiển cũ tự nối lại.">
                        Giữ cứng một mức công suất để đo phản ứng nhiệt — chỉ dùng khi được hướng dẫn.
                    </div>

                    <div class="pt-3" style="border-top: 2px solid #fecaca;">
                        <div class="text-sm font-medium mb-1 flex items-center gap-2">
                            🛑 Dừng nóng toàn zone
                            <span v-if="estopActive" class="cf-badge cf-badge-red animate-pulse">ĐANG DỪNG</span>
                        </div>
                        <div v-if="estopActive" class="cf-text-muted text-xs mb-2">
                            từ {{ estopSince ? fmtDate(estopSince) : '—' }}
                            <span v-if="estopBy"> · bởi {{ estopBy }}</span>
                            <span v-if="estopNoteText"> · {{ estopNoteText }}</span>
                        </div>
                        <div v-else class="cf-text-muted text-xs mb-2"
                             title="Cắt mọi heater trong zone ngay lập tức, bất chấp bộ điều khiển nào đang chạy. Nhả lock cần quyền quản trị (admin).">
                            Tắt mọi heater ngay lập tức khi quá nhiệt / mất an toàn. Nhả cần quyền admin.
                        </div>
                        <button v-if="!estopActive" class="cf-btn-danger cf-btn w-full"
                                :disabled="estopBusy" @click="openEstopActivate">
                            🛑 Dừng nóng ngay
                        </button>
                        <button v-else class="cf-btn-primary cf-btn w-full"
                                :disabled="estopBusy" @click="estopModal = 'release'">
                            <span v-if="estopBusy">&#9203;</span> Nhả dừng nóng
                        </button>
                    </div>
                </div>

                <!-- Card 3 — Cấu hình nâng cao: mọi thứ kỹ thuật dồn
                     vào đây, mặc định đóng; tuning lazy-fetch khi mở. -->
                <div class="card">
                    <div class="card-title mb-1">Cấu hình nâng cao</div>
                    <div class="cf-text-muted text-sm mb-3">
                        Chỉ chỉnh khi được hướng dẫn — mỗi số ở đây đổi cách
                        cả zone sưởi.
                    </div>

                    <div class="mb-4">
                        <div class="text-sm font-medium mb-1"
                             title="Khi 3 phút không có zone_temp, ESP dùng local_SHT40 − delta làm ước lượng nhiệt chick-zone. Dương = phía heater đọc nóng hơn phía gà (+1.5 → +3.0°C).">
                            Fallback delta (nhiệt dự phòng khi mất cảm biến zone)
                        </div>
                        <div class="cf-brooder-slider-row">
                            <span class="text-xs text-gray-500">Delta (&deg;C):</span>
                            <input type="range" :min="DELTA_MIN" :max="DELTA_MAX" step="0.1"
                                   v-model.number="fallbackDelta" class="cf-brooder-slider">
                            <span class="cf-brooder-slider-value">
                                {{ fallbackDelta >= 0 ? '+' : '' }}{{ fallbackDelta.toFixed(1) }}&deg;C
                            </span>
                        </div>
                        <button class="cf-btn-primary cf-btn-sm mt-2"
                                :disabled="savingDelta" @click="saveFallbackDelta">
                            <span v-if="savingDelta">&#9203;</span> Lưu delta
                        </button>
                    </div>

                    <details @toggle="onAdvTuningToggle">
                        <summary class="cursor-pointer text-sm text-gray-600">
                            Tham số nâng cao — MANIFEST / PLUS TIME / THERMAL tuning
                        </summary>
                        <div v-if="!advTuningLoaded" class="cf-text-muted text-xs mt-2">
                            Lần mở đầu sẽ tải tham số hiện tại từ server.
                        </div>
                        <div class="mt-2">
                            <div class="text-xs font-medium text-gray-600 mb-1">
                                MANIFEST (read-only — chỉnh qua API)
                            </div>
                            <div class="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-sm">
                                <div v-for="(v, k) in manifestTuning" :key="k"
                                     class="flex justify-between border-b border-gray-100 py-0.5">
                                    <span class="text-gray-600">{{ k }}</span>
                                    <span class="font-mono">{{ v }}</span>
                                </div>
                            </div>
                        </div>
                        <div class="mt-3 pt-2 border-t">
                            <div class="text-xs font-medium text-gray-600 mb-1">
                                PLUS TIME tuning (hot-reload) —
                                <span class="cf-badge cf-badge-purple-outline">12 tham số</span>
                            </div>
                            <div class="cf-text-muted text-xs mb-2">
                                Sửa + <b>Lưu</b> → tick kế tiếp của
                                <code>IncrementalInverterController</code> dùng
                                giá trị mới (seed từ <code>last_power_pct</code>,
                                không "snap"). Không cần restart server.
                            </div>
                            <div class="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-2 mb-2">
                                <div v-for="f in PLUS_TIME_FIELDS" :key="f.key"
                                     class="flex items-center gap-2">
                                    <label class="text-xs text-gray-600 flex-1"
                                           :for="'plus-time-' + f.key">
                                        {{ f.label }}
                                    </label>
                                    <input :id="'plus-time-' + f.key"
                                           type="number"
                                           :step="f.step"
                                           :min="f.min"
                                           :max="f.max"
                                           v-model.number="plusTimeTuning[f.key]"
                                           class="cf-input cf-input-sm w-24 text-right">
                                </div>
                            </div>
                            <button class="cf-btn-primary cf-btn-sm"
                                    :disabled="plusTimeTuningBusy"
                                    @click="savePlusTimeTuning">
                                <span v-if="plusTimeTuningBusy">&#9203;</span>
                                <span v-else>&#128190;</span>
                                Lưu
                            </button>
                            <span v-if="plusTimeTuningSavedAt"
                                  class="text-xs text-gray-500 ml-2">
                                Đã lưu lúc {{ fmtDate(plusTimeTuningSavedAt) }}
                            </span>
                            <div v-if="plusTimeTuningNote"
                                 class="cf-brooder-callout mt-2 text-xs">
                                {{ plusTimeTuningNote }}
                            </div>
                        </div>
                        <div class="mt-3 pt-2 border-t">
                            <div class="text-xs font-medium text-gray-600 mb-1">
                                THERMAL tuning (13 tham số — hot-reload)
                            </div>
                            <div class="cf-text-muted text-xs mb-2">
                                ⚠ Bảng tuning <b>toàn cục (singleton)</b> — lưu
                                sẽ áp dụng cho <b>mọi zone đang bật THERMAL</b>.
                            </div>
                            <div class="grid grid-cols-2 sm:grid-cols-4 gap-x-4 gap-y-2 mb-2">
                                <div v-for="f in THERMAL_FIELDS" :key="f.key"
                                     class="flex items-center gap-2">
                                    <label class="text-xs text-gray-600 flex-1"
                                           :for="'thermal-' + f.key">{{ f.label }}</label>
                                    <input :id="'thermal-' + f.key"
                                           type="number"
                                           :step="f.step" :min="f.min" :max="f.max"
                                           v-model.number="thermalTuning[f.key]"
                                           class="cf-input cf-input-sm w-24 text-right">
                                </div>
                            </div>
                            <button class="cf-btn-primary cf-btn-sm"
                                    :disabled="thermalTuningBusy"
                                    @click="saveThermalTuning">
                                <span v-if="thermalTuningBusy">&#9203;</span>
                                <span v-else>&#128190;</span> Lưu tuning
                            </button>
                            <span v-if="thermalTuningSavedAt" class="text-xs text-gray-500 ml-2">
                                Đã lưu lúc {{ fmtDate(thermalTuningSavedAt) }}
                            </span>
                        </div>
                    </details>
                </div>

                <!-- MANIFEST: nhập / sửa điểm cân bằng P* -->
                <div v-if="manifestOpen" class="cf-modal-backdrop" @click.self="manifestOpen = false">
                    <div class="cf-modal">
                        <div class="cf-modal-header">
                            <div class="cf-modal-title">
                                Đặt điểm công suất cân bằng P*
                            </div>
                        </div>
                        <div class="cf-modal-body">
                            <p class="cf-text-muted text-sm mb-3">
                                P* là công suất mà zone giữ nguyên nhiệt độ.
                                Hệ thống sẽ đứng ở mức này khi đã đúng setpoint,
                                và chỉ đi lệch quanh nó để sửa sai số.
                            </p>
                            <label class="cf-form-label" for="manifest-pstar">
                                Công suất cân bằng P* (%)
                            </label>
                            <input id="manifest-pstar"
                                   type="number"
                                   v-model.number="manifestInput"
                                   min="0" max="100" step="1"
                                   class="cf-form-input mb-3" />
                            <div class="cf-text-muted text-sm mb-3">
                                <span v-if="manifestRate != null">
                                    Quan sát: {{ manifestRateText() }} &middot; {{ manifestFreshness() }}
                                </span>
                                <span v-else>Quan sát: chưa đủ dữ liệu.</span>
                                <button class="cf-btn cf-btn-sm ml-2"
                                        :disabled="manifestBusy"
                                        @click="measureManifest">
                                    Đo lại
                                </button>
                            </div>
                            <div v-if="manifestPStar != null && manifestRate != null
                                      && !manifestHolding && Math.abs(manifestRate) > 0.05"
                                 class="text-sm text-amber-800 font-medium mb-3">
                                Nhiệt vẫn {{ manifestRate > 0 ? 'đang lên' : 'đang xuống' }} ở mức
                                {{ manifestPStar.toFixed(1) }}% — có thể thử
                                {{ manifestRate > 0 ? 'tăng' : 'giảm' }} anchor một chút.
                            </div>
                        </div>
                        <div class="cf-modal-footer">
                            <button class="cf-btn" @click="manifestOpen = false">
                                Huỷ
                            </button>
                            <button class="cf-btn-primary"
                                    :disabled="manifestBusy"
                                    @click="startManifest">
                                <span v-if="manifestBusy">⏳</span>
                                Bật MANIFEST
                            </button>
                        </div>
                    </div>
                </div>

                <!-- S5: xác nhận TẮT THERMAL (thay native confirm) -->
                <div v-if="thermalOffConfirm" class="cf-modal-backdrop" @click.self="thermalOffConfirm = false">
                    <div class="cf-modal">
                        <div class="cf-modal-header">
                            <div class="cf-modal-title">Tắt THERMAL?</div>
                        </div>
                        <div class="cf-modal-body">
                            <p class="cf-text-muted text-sm">
                                Zone sẽ quay về bộ điều khiển cũ (MANIFEST nếu
                                đang bật, ngược lại PLUS TIME). Không mất dữ
                                liệu model — bật lại bất cứ lúc nào.
                            </p>
                        </div>
                        <div class="cf-modal-footer">
                            <button class="cf-btn" @click="thermalOffConfirm = false">Huỷ</button>
                            <button class="cf-btn-danger" :disabled="thermalBusy"
                                    @click="doThermalToggle(false)">Tắt THERMAL</button>
                        </div>
                    </div>
                </div>

                <!-- S5: xác nhận dừng nóng / nhả dừng nóng (thay native confirm) -->
                <div v-if="estopModal === 'activate'" class="cf-modal-backdrop" @click.self="estopModal = null">
                    <div class="cf-modal">
                        <div class="cf-modal-header">
                            <div class="cf-modal-title">🛑 Dừng nóng toàn zone?</div>
                        </div>
                        <div class="cf-modal-body">
                            <p class="cf-text-muted text-sm mb-3">
                                Toàn bộ heater trong zone tắt ngay — gà con mất
                                nguồn sưởi cho tới khi nhả lock. Chỉ dùng khi
                                quá nhiệt hoặc mất an toàn.
                            </p>
                            <label class="cf-form-label" for="estop-note">Lý do (audit)</label>
                            <input id="estop-note" type="text" class="cf-form-input"
                                   v-model="estopActivateNote"
                                   placeholder="VD: zone vượt 38°C, kiểm tra quạt" />
                        </div>
                        <div class="cf-modal-footer">
                            <button class="cf-btn" @click="estopModal = null">Huỷ</button>
                            <button class="cf-btn-danger" :disabled="estopBusy"
                                    @click="confirmEstopActivate">
                                <span v-if="estopBusy">&#9203;</span> Dừng nóng ngay
                            </button>
                        </div>
                    </div>
                </div>
                <div v-if="estopModal === 'release'" class="cf-modal-backdrop" @click.self="estopModal = null">
                    <div class="cf-modal">
                        <div class="cf-modal-header">
                            <div class="cf-modal-title">Nhả dừng nóng?</div>
                        </div>
                        <div class="cf-modal-body">
                            <p class="cf-text-muted text-sm">
                                Bộ điều khiển sẽ nối lại từ 0% (không snap lên
                                công suất cũ). Xác nhận zone đã an toàn.
                            </p>
                        </div>
                        <div class="cf-modal-footer">
                            <button class="cf-btn" @click="estopModal = null">Huỷ</button>
                            <button class="cf-btn-primary" :disabled="estopBusy"
                                    @click="confirmEstopRelease">
                                <span v-if="estopBusy">&#9203;</span> Nhả lock
                            </button>
                        </div>
                    </div>
                </div>

                <!-- Custom boost (≤12h + continuous, 2026-12-15) -->
                <div v-if="boostModalOpen" class="cf-modal-backdrop" @click.self="boostModalOpen = false">
                    <div class="cf-modal">
                        <div class="cf-modal-header">
                            <div class="cf-modal-title">🔥 Gia nhiệt nhanh — tùy chỉnh</div>
                        </div>
                        <div class="cf-modal-body">
                            <p class="cf-text-muted text-sm mb-3">
                                Ép toàn bộ heater trong zone lên % cố định, bypass PID.
                                Tự trả về điều khiển thường khi hết giờ.
                            </p>
                            <label class="cf-form-label" for="boost-pct">Công suất (%)</label>
                            <input id="boost-pct" type="number" class="cf-form-input"
                                   min="1" max="100" step="5"
                                   v-model.number="boostModalPower" />
                            <div class="cf-text-muted text-xs mb-3">1–100 · mặc định 95</div>

                            <label class="cf-form-label" for="boost-min">Thời lượng (phút)</label>
                            <input id="boost-min" type="number" class="cf-form-input"
                                   min="1" max="720" step="1"
                                   v-model.number="boostDurationMin"
                                   :disabled="boostContinuous" />
                            <div class="cf-text-muted text-xs mb-3">
                                Tối đa 720′ (12h) · gợi ý 5–15′ cho sấy trấu
                            </div>

                            <label class="flex items-start gap-2 mb-3 text-sm cursor-pointer">
                                <input type="checkbox" v-model="boostContinuous" class="mt-1" />
                                <span>
                                    Continuous mode
                                    <span class="cf-text-muted text-xs block">
                                        Backstop cứng 4h · nhắc push sau 45′ nếu chưa ack ·
                                        tự huỷ sau 90′ (deadman, S4 2026-12-06)
                                    </span>
                                </span>
                            </label>

                            <div class="cf-text-muted text-xs">
                                ⚠ Không chồng được với 🛑 Dừng nóng —
                                nhả estop trước khi chạy boost dài.
                            </div>
                        </div>
                        <div class="cf-modal-footer">
                            <button class="cf-btn" @click="boostModalOpen = false"
                                    :disabled="boostBusy">Huỷ</button>
                            <button class="cf-btn-primary" :disabled="boostBusy"
                                    @click="submitCustomBoost">
                                <span v-if="boostBusy">&#9203;</span> Bắt đầu
                            </button>
                        </div>
                    </div>
                </div>

            </div>

            <!-- 9. 24h chart -->
            <div class="card mt-4">
                <div class="card-title mb-1">24h gần nhất</div>
                <div class="cf-text-muted text-sm mb-3">
                    Đường đỏ = nhiệt zone (°C, trục trái); vùng mờ xanh = tổng công suất (% trục phải);
                    đường đứt nét xanh = setpoint.
                </div>
                <svg :viewBox="'0 0 ' + CHART_W + ' ' + CHART_H"
                     class="cf-brooder-chart" preserveAspectRatio="none">
                    <g>
                        <g v-for="t in tempTicks(tempChart.minT, tempChart.maxT)" :key="'y' + t.v">
                            <line :x1="CHART_PAD.l" :x2="CHART_W - CHART_PAD.r" :y1="t.y" :y2="t.y"
                                  class="cf-brooder-chart-grid"/>
                            <text :x="CHART_PAD.l - 6" :y="t.y + 3" text-anchor="end"
                                  class="cf-brooder-chart-tick">{{ t.v }}&deg;</text>
                        </g>
                    </g>
                    <g>
                        <g v-for="i in 5" :key="'pr' + i">
                            <text :x="CHART_W - CHART_PAD.r + 6"
                                  :y="CHART_PAD.t + (i - 1) *
                                      (CHART_H - CHART_PAD.t - CHART_PAD.b) / 4 + 3"
                                  class="cf-brooder-chart-tick">{{ (100 - (i - 1) * 25) }}%</text>
                        </g>
                    </g>
                    <path v-if="powerChart.area" :d="powerChart.area" class="cf-brooder-chart-area-power"/>
                    <path v-if="powerChart.line" :d="powerChart.line" class="cf-brooder-chart-line-power"/>
                    <line v-if="tempChart.spLineY != null"
                          :x1="CHART_PAD.l" :x2="CHART_W - CHART_PAD.r"
                          :y1="tempChart.spLineY" :y2="tempChart.spLineY"
                          class="cf-brooder-chart-line-setpoint"/>
                    <path v-if="tempChart.line" :d="tempChart.line" class="cf-brooder-chart-line-temp"/>
                    <g>
                        <g v-for="(tk, i) in timeAxisTicks" :key="'x' + i">
                            <line :x1="tk.x" :x2="tk.x"
                                  :y1="CHART_PAD.t" :y2="CHART_H - CHART_PAD.b"
                                  class="cf-brooder-chart-grid"/>
                            <text :x="tk.x" :y="CHART_H - CHART_PAD.b + 14"
                                  text-anchor="middle"
                                  class="cf-brooder-chart-tick">{{ tk.label }}</text>
                        </g>
                    </g>
                </svg>
                <div class="cf-brooder-chart-legend">
                    <span><span class="cf-brooder-legend-swatch is-temp"></span>Nhiệt zone (°C)</span>
                    <span><span class="cf-brooder-legend-swatch is-power"></span>Tổng công suất (%)</span>
                    <span><span class="cf-brooder-legend-swatch is-setpoint"></span>Setpoint</span>
                </div>
            </div>

            <!-- 9b. Server activities — what PID/setpoint/manual just did -->
            <div class="card mt-4">
                <div class="flex items-start justify-between gap-3 mb-2">
                    <div>
                        <div class="card-title">Hoạt động của server</div>
                        <div class="cf-text-muted text-sm mt-1">
                            20 lệnh gần nhất mà <b>server</b> đã ghi vào
                            <code>brooder_power_history</code> cho zone này.
                            Cột <b>Lý do</b> cho biết tại sao server ra lệnh đó
                            (<code>pid</code> = tự động theo PID, các loại khác
                            = do operator hoặc chế độ failsafe).
                        </div>
                        <div class="cf-text-muted text-xs mt-1">
                            <b>PID heartbeat:</b> server ghi thêm 1 dòng mỗi ~30s khi vòng lặp
                            PID còn chạy, kể cả khi output % không đổi — để biết PID có đang
                            <i>thấy</i> heat pool hay không (cột Setpoint / PID input).
                            Dòng có <code>Lý do = pid_heartbeat</code> là heartbeat, không phải thay đổi output.
                        </div>
                    </div>
                    <div class="whitespace-nowrap"
                         :title="'PID heartbeat dựa trên heaters[*].last_published_at (refresh 5s từ /zones/' + id + '/power-history)'">
                        <span :class="['cf-badge', pidHeartbeatClass(pidHeartbeatSec)]">
                            {{ pidHeartbeatLabel(pidHeartbeatSec) }}
                        </span>
                    </div>
                </div>
                <div v-if="!powerHistory.length" class="cf-text-muted text-sm py-2">
                    Chưa có lệnh nào được ghi — server có thể chưa PID publish,
                    hoặc zone chưa có heater nào được bật.
                </div>
                <div v-else class="cf-table-wrapper">
                    <table class="cf-table">
                        <thead>
                            <tr>
                                <th>Khi nào</th>
                                <th>Heater</th>
                                <th class="text-right">% Power</th>
                                <th class="text-right">Setpoint / PID input</th>
                                <th>Lý do</th>
                                <th>Ghi chú</th>
                            </tr>
                        </thead>
                        <tbody>
                            <tr v-for="row in powerHistory" :key="row.id">
                                <td class="cf-text-muted text-xs whitespace-nowrap"
                                    :title="fmtDate(row.created_at) + ' ' + new Date(row.created_at).toLocaleTimeString('vi-VN')">
                                    {{ relTime(row.created_at) }}
                                </td>
                                <td class="whitespace-nowrap">
                                    <code class="text-xs">{{ row.device_code }}</code>
                                    <span class="cf-text-muted text-xs">ch{{ row.channel }}</span>
                                </td>
                                <td class="text-right">
                                    <span class="cf-badge" :class="powerPctClass(row.power_pct)">
                                        {{ fmtNum(row.power_pct, 0) }}%
                                    </span>
                                </td>
                                <td class="text-right text-xs whitespace-nowrap">
                                    <span v-if="row.setpoint_c != null"
                                          :title="'Setpoint khi ra lệnh: ' + fmtNum(row.setpoint_c, 2) + '°C'">
                                        SP {{ fmtNum(row.setpoint_c, 1) }}&deg;C
                                    </span>
                                    <span v-if="row.pid_input_c != null" class="cf-text-muted">
                                        / {{ fmtNum(row.pid_input_c, 1) }}&deg;C
                                    </span>
                                    <span v-if="row.setpoint_c == null && row.pid_input_c == null"
                                          class="cf-text-muted">—</span>
                                </td>
                                <td>
                                    <span class="cf-badge" :class="powerSourceClass(row.source)"
                                          :title="sourceTooltip(row.source)">
                                        {{ row.source }}
                                    </span>
                                </td>
                                <td class="cf-text-muted text-xs">
                                    {{ row.note || '' }}
                                </td>
                            </tr>
                        </tbody>
                    </table>
                </div>
            </div>

            <!-- 10. Audit log -->
            <div v-if="history.length" class="card mt-4">
                <div class="card-title mb-3">Lịch sử can thiệp zone</div>
                <div class="cf-table-wrapper">
                    <table class="cf-table">
                        <thead>
                            <tr>
                                <th>Thời gian</th>
                                <th class="text-right">Setpoint đặt</th>
                                <th class="text-right">Hiệu lực</th>
                                <th>Source</th>
                                <th>Ghi chú</th>
                            </tr>
                        </thead>
                        <tbody>
                            <tr v-for="h in history" :key="h.id">
                                <td class="cf-text-muted text-xs whitespace-nowrap">{{ fmtDate(h.created_at) }}</td>
                                <td class="text-right">
                                    <span v-if="h.manual_setpoint != null">{{ fmtNum(h.manual_setpoint, 1) }}&deg;C</span>
                                    <span v-else class="cf-text-muted">(clear)</span>
                                </td>
                                <td class="text-right">{{ fmtNum(h.effective_setpoint, 1) }}&deg;C</td>
                                <td>
                                    <span class="cf-badge"
                                          :class="h.source === 'manual' ? 'cf-badge-yellow' : ''">
                                        {{ h.source }}
                                    </span>
                                </td>
                                <td>{{ h.note || '' }}</td>
                            </tr>
                        </tbody>
                    </table>
                </div>
            </div>

            <!-- Heater edit/create modal -->
            <div v-if="heaterEditOpen" class="cf-modal-backdrop" @click.self="heaterEditOpen = false">
                <div class="cf-modal">
                    <div class="cf-modal-header">
                        <div class="cf-modal-title">
                            {{ heaterEditTarget ? 'Sửa heater' : 'Thêm heater' }}
                        </div>
                        <button class="cf-btn cf-btn-ghost cf-btn-sm" @click="heaterEditOpen = false">&#10005;</button>
                    </div>
                    <div class="cf-modal-body">
                        <div class="cf-form-group">
                            <label class="cf-label">ESP32</label>
                            <select v-model="heaterEditForm.device_code" class="cf-select"
                                    :disabled="!!heaterEditTarget">
                                <option v-for="m in members" :key="m.device_code" :value="m.device_code">
                                    {{ m.device_code }}
                                </option>
                            </select>
                        </div>
                        <div class="grid grid-cols-2 gap-3">
                            <div class="cf-form-group">
                                <label class="cf-label">Channel</label>
                                <select v-model.number="heaterEditForm.channel" class="cf-select"
                                        :disabled="!!heaterEditTarget">
                                    <option :value="1">ch1 (DAC1)</option>
                                    <option :value="2">ch2 (DAC2)</option>
                                </select>
                            </div>
                            <div class="cf-form-group">
                                <label class="cf-label">Max power (W)</label>
                                <input type="number" v-model.number="heaterEditForm.max_power_w"
                                       step="100" min="0" max="10000" class="cf-input">
                            </div>
                        </div>
                        <div class="cf-form-group">
                            <label class="cf-label">Nhãn</label>
                            <input type="text" v-model="heaterEditForm.label" class="cf-input"
                                   placeholder="VD: chảo chính giữa" maxlength="100">
                        </div>
                        <div class="cf-form-group">
                            <label class="flex items-center gap-2">
                                <input type="checkbox" v-model="heaterEditForm.enabled">
                                <span>Bật heater này</span>
                            </label>
                        </div>
                    </div>
                    <div class="cf-modal-footer">
                        <button class="cf-btn cf-btn-ghost cf-btn-sm"
                                :disabled="heaterEditSaving" @click="heaterEditOpen = false">Huỷ</button>
                        <button class="cf-btn-primary cf-btn-sm"
                                :disabled="heaterEditSaving" @click="saveHeater">
                            <span v-if="heaterEditSaving">&#9203;</span>
                            {{ heaterEditTarget ? 'Lưu thay đổi' : 'Tạo heater' }}
                        </button>
                    </div>
                </div>
            </div>

            <!-- Heater per-channel override modal (Phase C — heater-first PID) -->
            <div v-if="heaterOverrideOpen" class="cf-modal-backdrop"
                 @click.self="heaterOverrideOpen = false">
                <div class="cf-modal">
                    <div class="cf-modal-header">
                        <div class="cf-modal-title">
                            Override heater
                            <span v-if="heaterOverrideTarget" class="cf-text-muted text-sm font-normal ml-2">
                                {{ heaterOverrideTarget.device_code }} ch{{ heaterOverrideTarget.channel }}
                            </span>
                        </div>
                        <button class="cf-btn cf-btn-ghost cf-btn-sm"
                                @click="heaterOverrideOpen = false">&#10005;</button>
                    </div>
                    <div class="cf-modal-body">
                        <div class="cf-text-muted text-sm mb-3">
                            PID riêng cho heater này. Setpoint = manual override (để trống bằng cách xoá = auto theo cascade).
                            Delta = bias Tier-2 khi không có zone sensor tươi.
                        </div>
                        <div class="cf-form-group">
                            <label class="cf-label">Manual setpoint (&deg;C)</label>
                            <div class="cf-brooder-slider-row">
                                <input type="range" :min="TEMP_MIN" :max="TEMP_MAX" step="0.1"
                                       v-model.number="heaterOverrideForm.manual_setpoint"
                                       class="cf-brooder-slider">
                                <span class="cf-brooder-slider-value">
                                    {{ heaterOverrideForm.manual_setpoint.toFixed(1) }}&deg;C
                                </span>
                            </div>
                        </div>
                        <div class="cf-form-group">
                            <label class="cf-label">Fallback delta (&deg;C)</label>
                            <div class="cf-brooder-slider-row">
                                <input type="range" :min="DELTA_MIN" :max="DELTA_MAX" step="0.1"
                                       v-model.number="heaterOverrideForm.fallback_delta_c"
                                       class="cf-brooder-slider">
                                <span class="cf-brooder-slider-value">
                                    {{ heaterOverrideForm.fallback_delta_c >= 0 ? '+' : '' }}{{ heaterOverrideForm.fallback_delta_c.toFixed(1) }}&deg;C
                                </span>
                            </div>
                        </div>
                        <div class="cf-form-group">
                            <label class="cf-label">Ghi chú (audit)</label>
                            <input type="text" v-model="heaterOverrideForm.note" class="cf-input"
                                   placeholder="VD: úm gà con ngày 3, chảo này nóng hơn">
                        </div>
                    </div>
                    <div class="cf-modal-footer">
                        <button v-if="heaterOverrideTarget && heaterOverrideTarget.manual_setpoint != null"
                                class="cf-btn cf-btn-ghost cf-btn-sm"
                                :disabled="heaterOverrideSaving"
                                @click="clearHeaterOverride(heaterOverrideTarget)">
                            Xoá manual
                        </button>
                        <button class="cf-btn cf-btn-ghost cf-btn-sm"
                                :disabled="heaterOverrideSaving"
                                @click="heaterOverrideOpen = false">Huỷ</button>
                        <button class="cf-btn-primary cf-btn-sm"
                                :disabled="heaterOverrideSaving"
                                @click="saveHeaterOverride">
                            <span v-if="heaterOverrideSaving">&#9203;</span> Lưu override
                        </button>
                    </div>
                </div>
            </div>

            <!-- Heater delete confirm modal (thay native confirm) -->
            <div v-if="heaterToDelete" class="cf-modal-backdrop"
                 @click.self="cancelDeleteHeater">
                <div class="cf-modal">
                    <div class="cf-modal-header">
                        <div class="cf-modal-title">Gỡ heater?</div>
                        <button class="cf-btn cf-btn-ghost cf-btn-sm"
                                @click="cancelDeleteHeater">&#10005;</button>
                    </div>
                    <div class="cf-modal-body">
                        <div class="cf-text-muted text-sm">
                            Gỡ chảo nhiệt
                            <b>{{ heaterToDelete.device_code }} ch{{ heaterToDelete.channel }}</b>
                            khỏi zone? Heater sẽ được soft-delete (is_active=FALSE)
                            và có thể tạo lại bất cứ lúc nào.
                        </div>
                    </div>
                    <div class="cf-modal-footer">
                        <button class="cf-btn cf-btn-ghost cf-btn-sm"
                                @click="cancelDeleteHeater">Huỷ</button>
                        <button class="cf-btn-danger cf-btn-sm"
                                @click="confirmDeleteHeater">Gỡ heater</button>
                    </div>
                </div>
            </div>

        </template>

        <div v-else-if="!loading" class="cf-empty-box">
            <div class="cf-empty-icon">&#128683;</div>
            <div class="cf-empty-title">Zone không tồn tại</div>
            <div class="cf-empty-desc">Zone #{{ $props.id }} không tìm thấy hoặc đã bị xoá.</div>
        </div>
    </div>
    `,
};