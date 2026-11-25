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

        const TEMP_MIN = 18.0;
        const TEMP_MAX = 36.0;
        const DELTA_MIN = -5.0;
        const DELTA_MAX = 5.0;

        // Day-age quick-pick chips — mirrors SETPOINT_TABLE in
        // src/iot/brooder_service.py:50-57. Click a chip to lock the zone
        // setpoint to the recommended temperature for that age band; ESPs
        // receive the value via the retained MQTT /setpoint topic and the
        // audit row is auto-tagged with the band name.
        const dayAgePresets = [
            { label: '1-3 ngày',   value: 33.5, note: 'preset 1-3 ngày tuổi' },
            { label: '4-7 ngày',   value: 32.0, note: 'preset 4-7 ngày tuổi' },
            { label: '8-14 ngày',  value: 29.5, note: 'preset 8-14 ngày tuổi' },
            { label: '15-21 ngày', value: 27.0, note: 'preset 15-21 ngày tuổi' },
            { label: '22-28 ngày', value: 25.0, note: 'preset 22-28 ngày tuổi' },
            { label: '29+ ngày',   value: 22.0, note: 'preset 29+ ngày (ngừng úm)' },
        ];
        async function applyPreset(preset) {
            // One-click apply: enable override, set value, save with the
            // preset's auto-tagged audit note. Skipped if a save is in flight
            // or the value falls outside the slider range (shouldn't happen —
            // every preset in dayAgePresets is in [22.0, 33.5] ⊂ [TEMP_MIN, TEMP_MAX]).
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

        // ── Polling (every 5s) ────────────────────────────────
        let pollTimer = null;

        async function fetchAll() {
            try {
                const z = await API.brooder.zones.get(zoneId.value);
                zone.value = z;
                syncManualFormToZone();
            } catch (e) {
                console.warn('zone fetch error:', e);
            }
            await Promise.all([
                loadMembers(),
                loadHeaters(),
                loadSensors(),
                loadHistory(),
                loadTelemetry(),
                loadPowerHistory(),
                syncBoost(),
                syncStandby(),
                syncPlusTime(),
                loadPlusTimeTuning(),
                syncManifest(),
                loadManifestTuning(),
                syncEvOutdoor(),
            ]);
            lastUpdated.value = new Date();
        }
        async function refreshLive() {
            try {
                const z = await API.brooder.zones.get(zoneId.value);
                zone.value = z;
                await loadMembers();
                await loadHeaters();
                // Server activities feed — poll every 5s so the operator
                // sees fresh PID/setpoint/manual commands as they happen.
                await loadPowerHistory();
                await syncBoost();
                await syncStandby();
                await syncPlusTime();
                await syncManifest();
                await syncEvOutdoor();
                lastUpdated.value = new Date();
            } catch (e) {
                console.warn('zone live refresh error:', e);
            }
        }
        function startPolling() {
            stopPolling();
            pollTimer = setInterval(refreshLive, 5000);
        }
        function stopPolling() {
            if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
        }

        function backToBrooder() {
            // `router` lives in app.js module scope (invisible from here).
            // window.location.hash always works in browser context and
            // Vue Router picks up the #/brooder hash to navigate.
            window.location.hash = '#/brooder';
        }

        // ── Section loaders ───────────────────────────────────
        async function loadMembers() {
            try {
                const r = await API.brooder.zones.members.list(zoneId.value);
                members.value = r.members || [];
            } catch (e) { members.value = []; }
            // Available members: barn ESPs not yet in this zone
            try {
                const bid = zone.value?.barn_id;
                const r = await API.brooder.zones.members.listAvailable(
                    zoneId.value, { barn_id: bid || null },
                );
                availableMembers.value = r.members || [];
            } catch (e) { availableMembers.value = []; }
        }
        async function loadHeaters() {
            try {
                const r = await API.brooder.zones.heaters.list(zoneId.value);
                heaters.value = r.heaters || [];
            } catch (e) { heaters.value = []; }
            // Available heater channels (members' (device, channel) pairs not yet assigned)
            computeAvailableHeaterChannels();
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
        async function loadSensors() {
            try {
                const r = await API.brooder.zones.sensors.list(zoneId.value);
                sensors.value = r.zone_sensors || [];
            } catch (e) { sensors.value = []; }
        }
        async function loadHistory() {
            try {
                const r = await API.brooder.zones.setpointHistory(zoneId.value, 20);
                history.value = r.history || [];
            } catch (e) { history.value = []; }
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
            }
        }
        async function loadPowerHistory() {
            // Server-side 5s cache; the SPA polls every 5s which translates
            // to ~1 hypertable hit / 20s / zone (cached hit otherwise).
            try {
                const r = await API.brooder.zones.heaters.powerHistory(zoneId.value, 20);
                powerHistory.value = r.rows || [];
            } catch (e) { powerHistory.value = []; }
        }
        // "X phút trước" formatter for power-history rows (created_at ISO string).
        // Mirrors formatLastSeen() but reads ISO timestamps instead of int seconds.
        // Both share secondsToRelString() so the bucketing stays in sync.
        function secondsToRelString(sec) {
            if (sec < 60)        return sec + ' giây trước';
            if (sec < 3600)      return Math.floor(sec / 60) + ' phút trước';
            if (sec < 86400)     return Math.floor(sec / 3600) + ' giờ trước';
            return Math.floor(sec / 86400) + ' ngày trước';
        }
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
                await fetchAll();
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
                await fetchAll();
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
                await fetchAll();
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
                await fetchAll();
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
                await fetchAll();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                boostBusy.value = false;
            }
        }
        function startBoostCountdown() {
            stopBoostCountdown();
            boostTimer = setInterval(async () => {
                try {
                    const r = await API.brooder.zones.boostStatus(zoneId.value);
                    if (r.boost_active) {
                        boostSecondsLeft.value = r.seconds_remaining;
                    } else {
                        boostActive.value = false;
                        boostSecondsLeft.value = 0;
                        stopBoostCountdown();
                        showToast('Hết thời gian gia nhiệt nhanh — về PID', 'info');
                        await fetchAll();
                    }
                } catch (e) {
                    // transient — keep ticking
                }
            }, 1000);
        }
        function stopBoostCountdown() {
            if (boostTimer) {
                clearInterval(boostTimer);
                boostTimer = null;
            }
        }
        // Make sure the countdown is torn down if the user navigates away
        // mid-boost — otherwise the interval would keep firing after the
        // component is unmounted.
        onUnmounted(() => {
            stopBoostCountdown();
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
            try {
                standbyBusy.value = true;
                const r = await API.brooder.zones.standby(
                    zoneId.value, true, powerPct,
                );
                if (r.standby_active) {
                    standbyActive.value = true;
                    standbyPower.value = r.standby_power_pct;
                    standbySince.value = r.since;
                    // Boost is mutually exclusive — if it was active, the
                    // server just cancelled it; surface that.
                    const boostNow = await API.brooder.zones.boostStatus(
                        zoneId.value,
                    );
                    if (!boostNow.boost_active && boostActive.value) {
                        showToast(
                            'Chế độ chờ gà đã huỷ gia nhiệt nhanh',
                            'info',
                        );
                        boostActive.value = false;
                        boostSecondsLeft.value = 0;
                        stopBoostCountdown();
                    }
                    showToast(
                        `Đã bật chế độ chờ gà — giữ ${r.standby_power_pct}%`,
                        'success',
                    );
                }
                await fetchAll();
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
                await fetchAll();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                standbyBusy.value = false;
            }
        }
        async function syncStandby() {
            // Pull authoritative server state — used after mount and on
            // the 5s refresh so the badge stays in sync with server-side
            // changes (e.g., another operator's tab, server-driven cancel).
            try {
                const r = await API.brooder.zones.standbyStatus(zoneId.value);
                if (r.standby_active) {
                    standbyActive.value = true;
                    standbyPower.value = r.standby_power_pct;
                    standbySince.value = r.since;
                } else if (standbyActive.value) {
                    // Server cleared it (boost or external change) — drop
                    // the badge silently, no toast (operator may already
                    // know if they're the one who triggered the change).
                    standbyActive.value = false;
                    standbySince.value = null;
                }
            } catch (e) { /* transient — keep ticking */ }
        }
        async function syncBoost() {
            // Mirror of syncStandby for boost. Restores the badge + starts
            // the countdown if the page is mounted mid-boost (e.g., reload
            // during a 60s window). Also clears local state if the server
            // already auto-expired the boost.
            try {
                const r = await API.brooder.zones.boostStatus(zoneId.value);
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
            } catch (e) { /* transient — keep ticking */ }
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
        async function syncManifest() {
            // Mirrors syncStandby — runs on mount and every 5s so the badge
            // survives a reload or another operator's tab.
            try {
                const r = await API.brooder.zones.manifestStatus(zoneId.value);
                applyManifestState(r);
            } catch (e) { /* transient — keep ticking */ }
        }
        async function loadManifestTuning() {
            try {
                manifestTuning.value = await API.brooder.manifestTuning();
            } catch (e) { /* tuning panel is optional */ }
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
                await fetchAll();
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
                await fetchAll();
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

        // ── PLUS TIME state (read-only since 2026-09-30) ───────
        // The mode is the always-on default controller; there is no toggle
        // to reflect. syncPlusTime() just mirrors the server's fixed state so
        // a future per-zone opt-out has somewhere to land.
        const plusTimeActive = ref(true);
        const plusTimeSince = ref(null);

        // ── PLUS TIME tuning (hot-reloadable, 2026-09-30) ────────────────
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

        async function syncPlusTime() {
            try {
                const r = await API.brooder.zones.plusTimeStatus(zoneId.value);
                if (r.plus_time_active) {
                    plusTimeActive.value = true;
                    plusTimeSince.value = r.since;
                } else if (plusTimeActive.value) {
                    // Server cleared it (external cancel). Drop the badge
                    // silently — operator may already know.
                    plusTimeActive.value = false;
                    plusTimeSince.value = null;
                }
            } catch (e) { /* transient — keep ticking */ }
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
                await fetchAll();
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
                await fetchAll();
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
                await fetchAll();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                heaterEditSaving.value = false;
            }
        }
        async function deleteHeater(h) {
            if (!confirm(`Gỡ heater ${h.device_code} ch${h.channel}?`)) return;
            try {
                await API.brooder.zones.heaters.delete(h.id);
                showToast('Đã gỡ heater', 'success');
                await fetchAll();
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
                await fetchAll();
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
                await fetchAll();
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
                await fetchAll();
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
                await fetchAll();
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
        const CHART_W = 720;
        const CHART_H = 220;
        const CHART_PAD = { l: 36, r: 36, t: 12, b: 32 };

        function buildChartPath(samples, accessor, yMin, yMax) {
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
        // Server returns `last_seen_seconds` (null when never seen).
        // Bucket mirrors the dashboard: <2 min green, 2-15 min yellow,
        // >15 min red, null gray. Same strings + classes so users see
        // consistent freshness signals on both pages.
        function formatLastSeen(seconds) {
            if (seconds === null || seconds === undefined) return '— chưa có dữ liệu';
            return secondsToRelString(seconds);
        }
        function lastSeenClass(seconds) {
            if (seconds === null || seconds === undefined) return 'cf-badge-gray';
            if (seconds < 120)   return 'cf-badge-green';   // <2 min
            if (seconds < 900)   return 'cf-badge-yellow';  // 2-15 min
            return 'cf-badge-red';                          // >15 min
        }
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
            // PLUS TIME tuning (hot-reloadable, 2026-09-30)
            PLUS_TIME_FIELDS,
            plusTimeTuning, plusTimeTuningBusy,
            plusTimeTuningSavedAt, plusTimeTuningNote,
            savePlusTimeTuning,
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
                                {{ c.device_code }}<template v-if="c.name"> · {{ c.name }}</template>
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

            <!-- 8. Manual Override + Fallback Delta -->
            <div class="grid grid-cols-1 md:grid-cols-2 gap-4 mt-4">
                <div class="card">
                    <div class="card-title mb-2">Manual Override (toàn zone)</div>
                    <div class="cf-text-muted text-sm mb-4">
                        Setpoint áp dụng cho cả zone. Publish retained tới tất cả member ESPs.
                    </div>
                    <div class="flex items-center gap-3 mb-4">
                        <label class="cf-brooder-toggle">
                            <input type="checkbox" v-model="manualEnabled">
                            <span class="cf-brooder-toggle-slider"></span>
                        </label>
                        <span class="text-sm font-medium"
                              :class="manualEnabled ? 'text-yellow-700' : 'text-gray-500'">
                            {{ manualEnabled ? 'Đang khoá setpoint thủ công' : 'Đang theo bảng ngày tuổi' }}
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

                <div class="card" :class="boostActive ? 'border-red-400 border-2' : ''">
                    <div class="card-title mb-2">
                        <span>Gia nhiệt nhanh (sấy trấu)</span>
                        <span v-if="boostActive"
                              class="cf-badge cf-badge-orange ml-2 animate-pulse">
                            ĐANG ÉP {{ boostPower }}%
                        </span>
                    </div>
                    <div class="cf-text-muted text-sm mb-4">
                        Ép công suất toàn bộ heater trong zone lên một mức cố định
                        trong tối đa 60 giây — phục vụ sấy trấu / nâng nhiệt trước
                        khi thả gà con. Sau khi hết thời gian, hệ thống tự trả về PID.
                        <span v-if="boostActive" class="block mt-2 text-red-700 font-medium">
                            Còn {{ boostSecondsLeft }} giây — tự động ngắt khi hết.
                        </span>
                    </div>
                    <div v-if="!boostActive">
                        <!-- Big primary "start" button (default preset). -->
                        <button class="cf-btn-danger cf-btn w-full"
                                :disabled="boostBusy"
                                @click="startBoost(60, 95)">
                            <span v-if="boostBusy">⏳</span>
                            <span v-else>🔥</span>
                            Bắt đầu sấy trấu — 95% / 60s
                        </button>
                        <!-- Secondary presets as smaller chips. -->
                        <div class="text-xs text-gray-500 mt-3 mb-1">
                            Hoặc chọn mức khác:
                        </div>
                        <div class="flex flex-wrap gap-2">
                            <button class="cf-btn cf-btn-sm bg-red-100 hover:bg-red-200 text-red-800 border border-red-300"
                                    :disabled="boostBusy"
                                    @click="startBoost(30, 95)">
                                95% / 30s
                            </button>
                            <button class="cf-btn cf-btn-sm bg-red-100 hover:bg-red-200 text-red-800 border border-red-300"
                                    :disabled="boostBusy"
                                    @click="startBoost(15, 80)">
                                80% / 15s
                            </button>
                        </div>
                    </div>
                    <div v-else>
                        <button class="cf-btn-danger cf-btn w-full"
                                :disabled="boostBusy"
                                @click="cancelBoost">
                            <span v-if="boostBusy">⏳</span>
                            <span v-else>✕</span>
                            Huỷ / Dừng sấy
                        </button>
                    </div>
                </div>

                <div class="card" :class="standbyActive ? 'border-blue-400 border-2' : ''">
                    <div class="card-title mb-2">
                        <span>Chờ gà (giữ nhiệt thấp)</span>
                        <span v-if="standbyActive"
                              class="cf-badge cf-badge-blue ml-2 animate-pulse">
                            ĐANG GIỮ {{ standbyPower }}%
                        </span>
                    </div>
                    <div class="cf-text-muted text-sm mb-4">
                        Ép toàn bộ heater trong zone xuống mức thấp (mặc định
                        10%) và giữ nguyên cho tới khi bạn tắt hoặc bật
                        <strong>Gia nhiệt nhanh</strong>. Dùng trong khoảng
                        "trước khi thả gà" — giữ thiết bị đủ ấm để không
                        ngưng tụ / đóng băng nhưng không đốt lò vô ích.
                        <span v-if="standbyActive" class="block mt-2 text-blue-700 font-medium">
                            Đang giữ {{ standbyPower }}% — tự động ngắt khi bạn tắt hoặc bật gia nhiệt nhanh.
                        </span>
                    </div>
                    <div v-if="!standbyActive">
                        <!-- Big primary "start" button (default preset = 10%). -->
                        <button class="bg-blue-600 hover:bg-blue-700 disabled:opacity-50
                                       text-white font-bold py-2.5 px-5 rounded-lg
                                       w-full transition cursor-pointer border-none
                                       inline-flex items-center justify-center gap-2"
                                :disabled="standbyBusy"
                                @click="startStandby(10)">
                            <span v-if="standbyBusy">⏳</span>
                            <span v-else>🐔</span>
                            Bắt đầu chờ gà — giữ 10%
                        </button>
                        <!-- Secondary presets as smaller chips. -->
                        <div class="text-xs text-gray-500 mt-3 mb-1">
                            Hoặc giữ ở mức khác:
                        </div>
                        <div class="flex flex-wrap gap-2">
                            <button class="cf-btn cf-btn-sm bg-blue-100 hover:bg-blue-200 text-blue-800 border border-blue-300"
                                    :disabled="standbyBusy"
                                    @click="startStandby(15)">
                                15%
                            </button>
                            <button class="cf-btn cf-btn-sm bg-blue-100 hover:bg-blue-200 text-blue-800 border border-blue-300"
                                    :disabled="standbyBusy"
                                    @click="startStandby(20)">
                                20%
                            </button>
                        </div>
                    </div>
                    <div v-else class="flex gap-2">
                        <button class="cf-btn-primary cf-btn w-full"
                                :disabled="standbyBusy"
                                @click="cancelStandby">
                            <span v-if="standbyBusy">⏳</span>
                            <span v-else>✓</span>
                            Về bình thường (PID)
                        </button>
                    </div>
                </div>

                <!-- MANIFEST — balanced-power hold (2026-10-01) -->
                <div class="card" :class="manifestActive ? 'border-green-500 border-2' : ''">
                    <div class="card-title mb-2 flex items-center gap-2">
                        <span>MANIFEST — giữ quanh P*</span>
                        <span v-if="manifestActive"
                              class="cf-badge cf-badge-green animate-pulse">
                            ĐANG GIỮ {{ manifestPStar != null ? Math.round(manifestPStar) : '?' }}%
                        </span>
                    </div>
                    <div class="cf-text-muted text-sm mb-4">
                        Thay vì đi tìm setpoint rồi rơi về 0%, MANIFEST giữ
                        công suất quanh <b>điểm cân bằng P*</b> — mức công suất
                        mà zone đứng yên về nhiệt độ — rồi hiệu chỉnh quanh
                        nó. Bật thì <b>PLUS TIME của zone này dừng</b>, không
                        có hai bộ cùng ra lệnh.
                        <span class="block mt-2">
                            P* bạn nhập là <b>giá trị chính</b> — hệ thống tự
                            đo để so sánh chứ không ghi đè. Muốn hệ thống tự
                            kéo P* về giá trị đo được thì đổi <code>source</code>
                            sang <code>auto</code> qua API.
                        </span>
                    </div>

                    <!-- Anchor + measurement, side by side -->
                    <div class="bg-green-50 border border-green-300 rounded p-3 mb-3">
                        <div class="grid grid-cols-4 gap-3">
                            <div>
                                <div class="text-xs text-green-800 font-medium">
                                    Đang dùng (bạn đặt)
                                </div>
                                <div class="text-2xl font-bold text-green-900">
                                    <span v-if="manifestPStar != null">{{ manifestPStar.toFixed(1) }}%</span>
                                    <span v-else class="text-green-500">chưa có</span>
                                </div>
                                <div class="text-xs text-green-700">
                                    <span v-if="manifestSource === 'manual'">nguồn: bạn nhập tay</span>
                                    <span v-else-if="manifestSource === 'auto'">nguồn: tự ước lượng</span>
                                    <span v-else>nguồn: {{ manifestSource || '—' }}</span>
                                </div>
                            </div>
                            <div>
                                <div class="text-xs text-green-800 font-medium">
                                    Tốc độ đổi nhiệt quan sát được
                                </div>
                                <div class="text-2xl font-bold text-green-900">
                                    <span v-if="manifestRate != null">{{ manifestHolding ? 'đang giữ' : (manifestRate > 0 ? '+' : '') + manifestRate.toFixed(3) }}</span>
                                    <span v-else class="text-green-500">chưa quan sát được</span>
                                </div>
                                <div class="text-xs text-green-700">
                                    <span v-if="manifestRate != null">{{ manifestRateText() }} &middot; {{ manifestFreshness() }}</span>
                                    <span v-else>&deg;C/min &middot; chờ đủ dữ liệu</span>
                                </div>
                            </div>
                            <div>
                                <div class="text-xs text-green-800 font-medium">
                                    Nhiệt độ ngoài trời
                                </div>
                                <div class="text-2xl font-bold text-blue-700">
                                    <span v-if="evOutdoor">{{ evOutdoor.temperature_c.toFixed(1) }}&deg;C</span>
                                    <span v-else class="text-green-500">chưa có</span>
                                </div>
                                <div class="text-xs text-green-700">
                                    <span v-if="evOutdoor">
                                        {{ evOutdoorAge() }}
                                        <span v-if="evOutdoor.stale">&middot; dữ liệu cũ</span>
                                    </span>
                                    <span v-else>tham chiếu P*</span>
                                </div>
                            </div>
                            <div>
                                <div class="text-xs text-green-800 font-medium">
                                    Bù nhiệt độ ngoài trời
                                </div>
                                <div class="text-2xl font-bold text-green-900">
                                    <span>{{ manifestAmbOffset > 0 ? '+' : '' }}{{ manifestAmbOffset.toFixed(1) }}%</span>
                                </div>
                                <div class="text-xs text-green-700">
                                    <span v-if="manifestAmbOffset !== 0">
                                        từ {{ manifestAmbC != null ? manifestAmbC.toFixed(1) : '?' }}&deg;C ngoài trời
                                        <span v-if="manifestAmbStale">&middot; dữ liệu cũ</span>
                                    </span>
                                    <span v-else>tắt (k=0)</span>
                                </div>
                            </div>
                        </div>
                        <div v-if="manifestObserverOwned"
                             class="mt-3 pt-2 border-t border-green-300 text-sm text-green-800">
                            Anchor do quan sát tự chỉnh theo sai số nhiệt —
                            cùng cách bạn chỉnh tay, nhưng chạy liên tục.
                            Đặt tay sẽ khoá lại, quan sát không đụng nữa.
                        </div>
                        <div v-if="manifestStale"
                             class="mt-2 text-sm text-amber-800 font-medium">
                            ⚠ P* được đo ở setpoint khác — P* phụ thuộc nhiệt
                            độ nên giá trị này chỉ là điểm khởi đầu, hệ thống
                            đã ngừng tự hiệu chỉnh.
                        </div>
                    </div>

                    <div v-if="!manifestActive" class="flex gap-2">
                        <button class="cf-btn-primary cf-btn w-full"
                                :disabled="manifestBusy"
                                @click="openManifestDialog">
                            Bật MANIFEST
                        </button>
                        <button class="cf-btn cf-btn-sm self-center whitespace-nowrap"
                                :disabled="manifestBusy"
                                title="Đo P* ngay trên 6 giờ dữ liệu gần nhất (không ghi đè anchor)"
                                @click="measureManifest">
                            <span v-if="manifestBusy">⏳</span>
                            <span v-else>📐</span>
                            Đo P*
                        </button>
                    </div>
                    <div v-else class="flex gap-2">
                        <button class="cf-btn cf-btn w-full"
                                :disabled="manifestBusy"
                                @click="openManifestDialog">
                            ✎ Sửa P*
                        </button>
                        <button class="cf-btn-primary cf-btn w-full"
                                :disabled="manifestBusy"
                                @click="cancelManifest">
                            <span v-if="manifestBusy">⏳</span>
                            <span v-else>✓</span>
                            Tắt (về PLUS TIME)
                        </button>
                    </div>

                    <!-- Ownership: who may move the anchor from here on.
                         Separate from the toggle above on purpose — the
                         number you enable with is yours, and giving up
                         manual control of the balance point is a bigger
                         decision than switching a mode on. -->
                    <div v-if="manifestActive"
                         class="mt-2 p-3 rounded border"
                         :class="manifestObserverOwned
                                 ? 'bg-green-50 border-green-300'
                                 : 'bg-amber-50 border-amber-300'">
                        <div class="text-sm font-medium mb-2"
                             :class="manifestObserverOwned
                                    ? 'text-green-800' : 'text-amber-800'">
                            <span v-if="manifestObserverOwned">
                                Observer đang tự điều chỉnh P*
                            </span>
                            <span v-else>
                                ⚠ P* đang bị khoá cứng — bạn nhập tay
                            </span>
                        </div>
                        <div class="text-xs mb-2"
                             :class="manifestObserverOwned
                                    ? 'text-green-700' : 'text-amber-700'">
                            <span v-if="manifestObserverOwned">
                                Mỗi chu kỳ quan sát, anchor bị nâng/giảm
                                theo sai số nhiệt. Đêm lạnh nó sẽ tự leo
                                lên thay vì kẹt ở con số bạn gõ lúc 8 giờ tối.
                            </span>
                            <span v-else>
                                Anchor không tự đổi theo đêm. Nhiệt ngoài
                                trời tụt ~12 °C công suất mỗi 1 °C, nên
                                một con số khoá cứng là chắc chắn trượt.
                            </span>
                        </div>
                        <button class="cf-btn cf-btn-sm w-full"
                                :disabled="manifestBusy || manifestPStar == null"
                                @click="toggleObserverOwnership">
                            <span v-if="manifestBusy">⏳</span>
                            <span v-else>{{ manifestObserverOwned ? '🔒' : '🔓' }}</span>
                            {{ manifestObserverOwned
                                ? 'Lấy lại quyền kiểm soát'
                                : 'Trao P* cho observer tự chỉnh' }}
                        </button>
                    </div>

                    <details class="mt-3">
                        <summary class="cursor-pointer text-sm text-gray-600">
                            Tham số MANIFEST (hot-reload)
                        </summary>
                        <div class="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 mt-2 text-sm">
                            <div v-for="(v, k) in manifestTuning" :key="k"
                                 class="flex justify-between border-b border-gray-100 py-0.5">
                                <span class="text-gray-600">{{ k }}</span>
                                <span class="font-mono">{{ v }}</span>
                            </div>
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

                <!-- PLUS TIME — default controller since 2026-09-30 -->
                <div class="card">
                    <div class="card-title mb-2 flex items-center gap-2">
                        <span>PLUS TIME</span>
                        <span class="cf-badge cf-badge-purple-outline">
                            {{ manifestActive ? 'đã bị MANIFEST thay' : 'luôn bật' }}
                        </span>
                    </div>
                    <div class="cf-text-muted text-sm mb-3">
                        Từ 30/09/2026, PLUS TIME là bộ điều khiển nhiệt độ
                        <b>duy nhất</b> của heater — PID cũ (positional) đã bị bỏ.
                        Mỗi dòng audit ghi <code>Lý do = plus_time</code>.
                    </div>
                    <div class="bg-purple-50 border border-purple-300 rounded p-3">
                        <div class="text-purple-900 font-medium">
                            <span v-if="manifestActive">
                                ⏸ Đã nhường cho MANIFEST
                            </span>
                            <span v-else>⏱ Đang chạy (mặc định)</span>
                        </div>
                        <div class="text-purple-800 text-xs mt-1">
                            <template v-if="manifestActive">
                                Zone đang chạy MANIFEST, nên dòng audit ghi
                                <code>Lý do = manifest</code> cho tới khi bạn
                                tắt MANIFEST. Tắt là PLUS TIME tự nối lại
                                liền mạch, không snap.
                            </template>
                            <template v-else>
                                Boost, Chờ gà và MANIFEST vẫn override được;
                                PLUS TIME tự nối lại liền mạch (không snap)
                                khi chúng kết thúc. Không có nút bật/tắt —
                                restart server không mất chế độ.
                            </template>
                        </div>
                    </div>
                </div>

                <!-- PLUS TIME tuning weights (hot-reloadable, 2026-09-30) -->
                <div class="card">
                    <div class="card-title mb-2 flex items-center gap-2">
                        <span>PLUS TIME Tuning</span>
                        <span class="cf-badge cf-badge-purple-outline">hot-reload</span>
                    </div>
                    <div class="cf-text-muted text-sm mb-3">
                        12 tham số cho <code>IncrementalInverterController</code>.
                        Sửa + <b>Lưu</b> → tick kế tiếp của controller sẽ
                        dùng giá trị mới (cache hash thay đổi ⇒ tạo controller
                        mới, seed từ <code>last_power_pct</code> để không bị
                        "snap"). Không cần restart server.
                    </div>
                    <div class="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-2 mb-3">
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
                    <div class="flex flex-wrap gap-2">
                        <button class="cf-btn-primary cf-btn-sm"
                                :disabled="plusTimeTuningBusy"
                                @click="savePlusTimeTuning">
                            <span v-if="plusTimeTuningBusy">&#9203;</span>
                            <span v-else>&#128190;</span>
                            Lưu
                        </button>
                    </div>
                    <div v-if="plusTimeTuningSavedAt"
                         class="text-xs text-gray-500 mt-2">
                        Đã lưu lúc {{ fmtDate(plusTimeTuningSavedAt) }}
                    </div>
                    <div v-if="plusTimeTuningNote"
                         class="cf-brooder-callout mt-2 text-xs">
                        {{ plusTimeTuningNote }}
                    </div>
                </div>

                <div class="card">
                    <div class="card-title mb-2">Fallback delta (Tier-2)</div>
                    <div class="cf-text-muted text-sm mb-4">
                        Khi 3 phút không có zone_temp, ESP dùng <code>local_SHT40 − delta</code> làm
                        ước lượng chick-zone. Dương = heater-zone đọc nóng hơn chick-zone (+1.5 → +3.0°C).
                    </div>
                    <div class="mb-4">
                        <div class="cf-brooder-slider-row">
                            <span class="text-xs text-gray-500">Delta (&deg;C):</span>
                            <input type="range" :min="DELTA_MIN" :max="DELTA_MAX" step="0.1"
                                   v-model.number="fallbackDelta" class="cf-brooder-slider">
                            <span class="cf-brooder-slider-value">
                                {{ fallbackDelta >= 0 ? '+' : '' }}{{ fallbackDelta.toFixed(1) }}&deg;C
                            </span>
                        </div>
                    </div>
                    <div class="flex gap-2">
                        <button class="cf-btn-primary cf-btn-sm" :disabled="savingDelta" @click="saveFallbackDelta">
                            <span v-if="savingDelta">&#9203;</span> Lưu delta
                        </button>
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

        </template>

        <div v-else-if="!loading" class="cf-empty-box">
            <div class="cf-empty-icon">&#128683;</div>
            <div class="cf-empty-title">Zone không tồn tại</div>
            <div class="cf-empty-desc">Zone #{{ $props.id }} không tìm thấy hoặc đã bị xoá.</div>
        </div>
    </div>
    `,
};