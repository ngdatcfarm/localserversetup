/**
 * Brooder Dashboard — Zone-based thermal control (Phase D).
 *
 * The legacy per-node dashboard has been moved to brooder-legacy.js for
 * rollback. This page shows the new zone model: 1 zone = 1 PID + N heaters
 * (across N ESP32 nodes, 2 channels each) + M reference sensors.
 *
 * Layout (per docs/ui_style_guide.md §4.2 Dashboard):
 *   - Header bar: title + status pill
 *   - Summary strip: total zones, total heaters online, any failsafe flag
 *   - Cards grid (one card per zone):
 *       - Zone name + barn name + day-age badge
 *       - KPI inline: zone temp, setpoint, total power%, online status
 *       - Heater count + member count
 *       - Click → /brooder/{id} (zone detail)
 *   - "+ Thêm zone" button (modal form)
 *
 * Data refresh: every 5s via /api/brooder/zones (cheap in-memory overlay).
 */

const { ref, reactive, computed, onMounted, onUnmounted } = Vue;


export default {
    setup() {
        // ── State ─────────────────────────────────────────────
        const zones = ref([]);
        const loading = ref(true);
        const refreshing = ref(false);
        const lastUpdated = ref(null);

        // ── Wizard state (Zone Creation Wizard — 2026-09-22) ────
        const wizardOpen = ref(false);
        const wizard = reactive({
            currentStep: 0,
            saving: false,
            meta: {
                name: '', barn_id: null,
                manual_setpoint: null, fallback_delta_c: 0.0,
                max_total_w: null, notes: '',
            },
            members: [],          // [{device_code, name, is_online, ...}]
            heaters: [],          // [{device_code, channel, max_power_w, label, enabled}]
            sensors: [],          // [{sensor_device_code, sub_sensor, is_shared, heater_id|null, weight, label}]
            availableMembers: [],
            availableSensors: [],
            // Sub-step state for sensor wizard pane
            sensorMode: 'per-heater',  // 'per-heater' | 'shared'
            sharedSensor: null,        // selected device_code when sensorMode='shared'
            sharedSubSensor: 'a',      // selected sub_sensor when sensorMode='shared'
        });
        const WIZARD_STEPS = [
            { id: 'meta',    label: 'Thông tin zone', icon: '📋' },
            { id: 'members', label: 'Chọn ESP32',     icon: '🔌' },
            { id: 'heaters', label: 'Chảo nhiệt',     icon: '🔥' },
            { id: 'sensors', label: 'Cảm biến SHT40', icon: '🌡️' },
            { id: 'review',  label: 'Xem lại & tạo',  icon: '✅' },
        ];
        const barns = ref([]);

        // Edit-zone modal state
        const editOpen = ref(false);
        const editSaving = ref(false);
        const editingZone = ref(null);
        const editForm = reactive({
            name: '',
            barn_id: null,
            manual_setpoint: null,
            fallback_delta_c: 0.0,
            max_total_w: null,
            enabled: true,
            notes: '',
        });

        // Delete-zone modal state
        const deleteOpen = ref(false);
        const deleteSaving = ref(false);
        const deletingZone = ref(null);
        const deleteHard = ref(false);

        // ── Polling ───────────────────────────────────────────
        let pollTimer = null;
        async function pollZones() {
            try {
                const r = await API.brooder.zones.list();
                zones.value = r.zones || [];
                lastUpdated.value = new Date();
            } catch (e) {
                console.warn('brooder zones poll error:', e);
            }
        }
        function startPolling() {
            stopPolling();
            pollTimer = setInterval(pollZones, 5000);
        }
        function stopPolling() {
            if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
        }

        async function reloadAll() {
            try {
                refreshing.value = true;
                await pollZones();
            } finally {
                refreshing.value = false;
            }
        }

        // ── Computed ──────────────────────────────────────────
        // v1.5.3: single-pass scan. Previously each KPI (totalZones /
        // totalHeaters / anyFailsafe / anyOnline / noZoneZones) was its own
        // computed → O(5n) recompute on every pollZones(). With ~6 zones
        // today that's noise, but consolidating keeps the cache uniform.
        // noZoneZones is the new v1.5.3 KPI — zones without reference sensors
        // have their heater OFF (Tier-2 fallback was removed in firmware).
        const zonesSummary = computed(() => {
            let totalHeaters = 0;
            let anyFailsafe = false;
            let anyOnline = false;
            let onlineZones = 0;
            let noZoneZones = 0;
            for (const z of zones.value) {
                totalHeaters += (z.heater_count || 0);
                if (z.mode === 'failsafe' || z.mode === 'stale') anyFailsafe = true;
                if (z.online) {
                    anyOnline = true;
                    onlineZones++;
                }
                if (!z.zone_sensors_count) noZoneZones++;
            }
            return {
                totalZones: zones.value.length,
                totalHeaters,
                anyFailsafe,
                anyOnline,
                onlineZones,
                noZoneZones,
            };
        });

        // ── "last seen" humanizer + freshness bucket ─────────────
        // Server returns `last_seen_seconds` (null when never seen).
        // We bucket by freshness so the user can tell at a glance:
        //   <2 min   = green   (just talked)
        //   2-15 min = yellow  (quiet but not concerning)
        //   >15 min  = red     (something is wrong)
        //   null     = gray    (never reported)
        function formatLastSeen(seconds) {
            if (seconds === null || seconds === undefined) return '— chưa có dữ liệu';
            if (seconds < 60)        return seconds + ' giây trước';
            if (seconds < 3600)      return Math.floor(seconds / 60) + ' phút trước';
            if (seconds < 86400)     return Math.floor(seconds / 3600) + ' giờ trước';
            return Math.floor(seconds / 86400) + ' ngày trước';
        }
        function lastSeenClass(seconds) {
            if (seconds === null || seconds === undefined) return 'cf-badge-gray';
            if (seconds < 120)   return 'cf-badge-green';   // <2 min
            if (seconds < 900)   return 'cf-badge-yellow';  // 2-15 min
            return 'cf-badge-red';                          // >15 min
        }

        const statusClass = computed(() => {
            if (!zones.value.length) return 'is-unknown';
            if (zonesSummary.value.anyFailsafe) return 'is-warning';
            if (zonesSummary.value.anyOnline) return 'is-connected';
            return 'is-disconnected';
        });
        const statusText = computed(() => {
            if (!zones.value.length) return 'Chưa có zone';
            if (zonesSummary.value.anyFailsafe) return 'Cảnh báo: Failsafe / Stale';
            if (zonesSummary.value.anyOnline) return 'Đang hoạt động';
            return 'Mất kết nối';
        });

        // ── Wizard helpers ───────────────────────────────────
        async function loadBarns() {
            try {
                const r = await API.barns.list();
                barns.value = (r.barns || []).map(b => ({
                    id: b.id, name: b.name,
                }));
            } catch (e) {
                console.warn('brooder load barns error:', e);
                barns.value = [];
            }
        }
        async function loadAvailableMembers() {
            // Legacy endpoint that doesn't require a zone_id. Lists every
            // ESP32 brooder node (online + offline) so the wizard can pick.
            // Returns {nodes:[...], count:N} — unwrap the array.
            try {
                const r = await API.brooder.list(true);
                const list = (r && r.nodes) || [];
                wizard.availableMembers = list.map(n => ({
                    device_code: n.device_code,
                    name: n.name || '',
                    barn_id: n.barn_id || null,
                    is_online: !!(n.is_online ?? n.online ?? false),
                }));
                // Filter by barn_id if set
                if (wizard.meta.barn_id) {
                    wizard.availableMembers = wizard.availableMembers.filter(
                        m => m.barn_id == null || String(m.barn_id) === String(wizard.meta.barn_id)
                    );
                }
            } catch (e) {
                console.warn('brooder load members error:', e);
                wizard.availableMembers = [];
            }
        }
        async function loadAvailableSensors() {
            try {
                // Endpoint returns {sensors:[...], count:N} — unwrap the array.
                const r = await API.brooder.listAvailableSensors(wizard.meta.barn_id || null);
                wizard.availableSensors = (r && r.sensors) || [];
            } catch (e) {
                console.warn('brooder load sensors error:', e);
                wizard.availableSensors = [];
            }
        }
        function openAddForm() {
            // Reset all wizard state
            wizard.currentStep = 0;
            wizard.saving = false;
            wizard.meta = {
                name: '', barn_id: null,
                manual_setpoint: null, fallback_delta_c: 0.0,
                max_total_w: null, notes: '',
            };
            wizard.members = [];
            wizard.heaters = [];
            wizard.sensors = [];
            wizard.availableMembers = [];
            wizard.availableSensors = [];
            wizard.sensorMode = 'per-heater';
            wizard.sharedSensor = null;
            wizard.sharedSubSensor = 'a';
            wizardOpen.value = true;
            // Pre-load barns + available nodes
            loadBarns();
            loadAvailableMembers();
            loadAvailableSensors();
        }
        const canAdvance = computed(() => {
            const s = WIZARD_STEPS[wizard.currentStep]?.id;
            if (s === 'meta')    return !!wizard.meta.name.trim() && !!wizard.meta.barn_id;
            if (s === 'members') return wizard.members.length > 0;
            if (s === 'heaters') return wizard.heaters.length > 0;
            if (s === 'sensors') {
                if (wizard.sensorMode === 'shared') {
                    return !!wizard.sharedSensor;
                }
                return wizard.sensors.length > 0;
            }
            return true;
        });
        const totalPower = computed(() => wizard.heaters
            .filter(h => h.enabled)
            .reduce((sum, h) => sum + (Number(h.max_power_w) || 0), 0)
        );
        function nextStep() {
            if (!canAdvance.value) return;
            if (wizard.currentStep < WIZARD_STEPS.length - 1) {
                wizard.currentStep++;
                // Auto-derive 2 heaters per member when entering the heaters step
                if (WIZARD_STEPS[wizard.currentStep].id === 'heaters' && wizard.heaters.length === 0) {
                    wizard.heaters = wizard.members.flatMap(m => [
                        { device_code: m.device_code, channel: 1, max_power_w: 1500,
                          label: `Chảo 1 (${m.device_code})`, enabled: true },
                        { device_code: m.device_code, channel: 2, max_power_w: 1500,
                          label: `Chảo 2 (${m.device_code})`, enabled: true },
                    ]);
                }
            }
        }
        function prevStep() {
            if (wizard.currentStep > 0) wizard.currentStep--;
        }
        function toggleMember(member) {
            const idx = wizard.members.findIndex(m => m.device_code === member.device_code);
            if (idx >= 0) {
                wizard.members.splice(idx, 1);
                // Also remove heaters + sensors that reference this member
                wizard.heaters = wizard.heaters.filter(h => h.device_code !== member.device_code);
                wizard.sensors = wizard.sensors.filter(s => s.sensor_device_code !== member.device_code);
            } else {
                wizard.members.push(member);
            }
        }
        function togglePerHeaterSensor(h, sensor, subSensor) {
            const idx = wizard.sensors.findIndex(s =>
                s.sensor_device_code === sensor.device_code
                && s.sub_sensor === subSensor
                && s.heater_id === h._localId  // local match for this heater row
            );
            if (idx >= 0) {
                wizard.sensors.splice(idx, 1);
            } else {
                // Remove any existing assignment for this (sensor, sub_sensor)
                wizard.sensors = wizard.sensors.filter(s =>
                    !(s.sensor_device_code === sensor.device_code && s.sub_sensor === subSensor)
                );
                wizard.sensors.push({
                    sensor_device_code: sensor.device_code,
                    sub_sensor: subSensor,
                    is_shared: false,
                    heater_id: null,  // resolved server-side from device_code + channel
                    _localHeaterKey: `${h.device_code}-${h.channel}`,  // local match key
                    weight: 1.0,
                    label: `${h.label || 'Chảo ' + h.channel} · ${sensor.device_code}/${subSensor}`,
                });
            }
        }
        function onSensorChange(h, sub, ev) {
            const dev = wizard.availableSensors.find(s => s.device_code === ev.target.value);
            if (dev) togglePerHeaterSensor(h, dev, sub);
        }
        function sensorForHeater(h) {
            return wizard.sensors.find(s =>
                s._localHeaterKey === `${h.device_code}-${h.channel}`
            );
        }
        function heaterLabelByLocalKey(key) {
            const h = wizard.heaters.find(x => `${x.device_code}-${x.channel}` === key);
            return h ? (h.label || `Chảo ${h.channel} (${h.device_code})`) : key;
        }
        async function submitWizard() {
            if (wizard.saving) return;
            wizard.saving = true;
            try {
                // Build sensors payload: shared mode collapses to 1 row,
                // per-heater mode sends one row per enabled heater assignment.
                let sensorsPayload = [];
                if (wizard.sensorMode === 'shared' && wizard.sharedSensor) {
                    sensorsPayload = [{
                        sensor_device_code: wizard.sharedSensor,
                        sub_sensor: wizard.sharedSubSensor,
                        is_shared: true,
                        heater_id: null,
                        weight: 1.0,
                        label: `Chia sẻ cho ${wizard.heaters.filter(h => h.enabled).length} chảo`,
                    }];
                } else {
                    sensorsPayload = wizard.sensors.map(s => ({
                        sensor_device_code: s.sensor_device_code,
                        sub_sensor: s.sub_sensor,
                        is_shared: false,
                        heater_id: s.heater_id,
                        weight: s.weight || 1.0,
                        label: s.label || null,
                    }));
                }
                const payload = {
                    barn_id: wizard.meta.barn_id || null,
                    name: wizard.meta.name.trim(),
                    manual_setpoint: wizard.meta.manual_setpoint,
                    fallback_delta_c: Number(wizard.meta.fallback_delta_c) || 0.0,
                    max_total_w: wizard.meta.max_total_w || null,
                    notes: (wizard.meta.notes || '').trim() || null,
                    members: wizard.members.map(m => ({ device_code: m.device_code })),
                    heaters: wizard.heaters.filter(h => h.enabled).map(h => ({
                        device_code: h.device_code,
                        channel: h.channel,
                        max_power_w: Number(h.max_power_w) || 1500,
                        label: h.label || null,
                        enabled: !!h.enabled,
                    })),
                    sensors: sensorsPayload,
                };
                const newZone = await API.brooder.zones.create(payload);
                const nESP = wizard.members.length;
                const nHeaters = wizard.heaters.filter(h => h.enabled).length;
                const nSensors = sensorsPayload.length;
                showToast(
                    `Đã tạo zone "${newZone.name}" với ${nESP} ESP, ${nHeaters} chảo, ${nSensors} cảm biến`,
                    'success'
                );
                wizardOpen.value = false;
                await pollZones();
            } catch (e) {
                const msg = e.message || String(e);
                if (msg.includes('409') || /already in another zone|already exists|already assigned/i.test(msg)) {
                    showToast(`Xung đột: ${msg}`, 'error');
                } else {
                    showToast(`Lỗi: ${msg}`, 'error');
                }
            } finally {
                wizard.saving = false;
            }
        }

        // ── Edit zone modal ───────────────────────────────────
        function openEditForm(z, ev) {
            if (ev) ev.stopPropagation();
            editingZone.value = z;
            editForm.name = z.name || '';
            editForm.barn_id = z.barn_id || null;
            editForm.manual_setpoint = z.manual_setpoint;
            editForm.fallback_delta_c = z.fallback_delta_c != null ? z.fallback_delta_c : 0.0;
            editForm.max_total_w = z.max_total_w;
            editForm.enabled = !!z.enabled;
            editForm.notes = z.notes || '';
            editOpen.value = true;
            loadBarns();
        }
        async function saveEdit() {
            if (!editingZone.value) return;
            if (!editForm.name.trim()) {
                showToast('Tên zone không được rỗng', 'error');
                return;
            }
            try {
                editSaving.value = true;
                await API.brooder.zones.update(editingZone.value.id, {
                    name: editForm.name.trim(),
                    barn_id: editForm.barn_id || null,
                    manual_setpoint: editForm.manual_setpoint,
                    fallback_delta_c: Number(editForm.fallback_delta_c) || 0.0,
                    max_total_w: editForm.max_total_w || null,
                    enabled: editForm.enabled,
                    notes: editForm.notes.trim() || null,
                });
                showToast('Đã cập nhật zone', 'success');
                editOpen.value = false;
                await pollZones();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                editSaving.value = false;
            }
        }

        // ── Delete zone modal (with confirmation) ─────────────
        function openDeleteConfirm(z, ev) {
            if (ev) ev.stopPropagation();
            deletingZone.value = z;
            deleteHard.value = false;
            deleteOpen.value = true;
        }
        async function confirmDelete() {
            if (!deletingZone.value) return;
            try {
                deleteSaving.value = true;
                const id = deletingZone.value.id;
                const url = '/api/brooder/zones/' + id + (deleteHard.value ? '?hard=true' : '');
                await API.del(url);
                showToast(deleteHard.value ? 'Đã xóa cứng zone' : 'Đã tắt zone', 'success');
                deleteOpen.value = false;
                deletingZone.value = null;
                await pollZones();
            } catch (e) {
                showToast(`Lỗi: ${e.message}`, 'error');
            } finally {
                deleteSaving.value = false;
            }
        }

        // ── Click → navigate to detail ────────────────────────
        function openZone(id) {
            // `router` lives in app.js module scope (invisible from here),
            // so always navigate via window.location.hash. Vue Router picks
            // up the hash change and loads brooder-detail.js (props: true).
            window.location.hash = '#/brooder/' + id;
        }

        // ── Lifecycle ─────────────────────────────────────────
        onMounted(async () => {
            try {
                loading.value = true;
                await pollZones();
            } finally {
                loading.value = false;
            }
            startPolling();
        });
        onUnmounted(() => stopPolling());

        // ── Template ──────────────────────────────────────────
        return {
            zones, loading, refreshing, lastUpdated,
            zonesSummary,
            statusClass, statusText,
            // Wizard state + computed
            wizard, WIZARD_STEPS, canAdvance, totalPower, barns,
            openAddForm, nextStep, prevStep, submitWizard,
            toggleMember, togglePerHeaterSensor, onSensorChange,
            sensorForHeater, heaterLabelByLocalKey,
            // (legacy addForm kept off the return — wizard replaces it)
            wizardOpen,
            editOpen, editSaving, editForm, editingZone,
            openEditForm, saveEdit,
            deleteOpen, deleteSaving, deletingZone, deleteHard,
            openDeleteConfirm, confirmDelete,
            reloadAll, openZone, fmtNum, fmtDate,
            formatLastSeen, lastSeenClass,
        };
    },

    template: `
    <div class="cf-container">

        <!-- Header bar -->
        <div class="cf-header-bar">
            <div class="cf-header-left">
                <div class="cf-header-icon" style="background-color: #d97706;">
                    <svg xmlns="http://www.w3.org/2000/svg" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                        <path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/>
                    </svg>
                </div>
                <div>
                    <h1 class="cf-h1">Brooder Heating</h1>
                    <p class="cf-subtitle">Zone-based PID &middot; 1 zone = 1 thermal control unit</p>
                </div>
            </div>
            <div class="cf-header-right">
                <span class="cf-brooder-status-pill" :class="statusClass">
                    <span class="dot"></span>
                    {{ statusText }}
                </span>
                <button class="cf-btn-secondary cf-btn-sm" :disabled="refreshing" @click="reloadAll">
                    <span v-if="refreshing">&#9203;</span>
                    <span v-else>&#128260;</span>
                    Tải lại
                </button>
                <button class="cf-btn-primary cf-btn-sm" @click="openAddForm">
                    + Thêm zone
                </button>
            </div>
        </div>

        <!-- Skeleton first load -->
        <div v-if="loading" class="cf-cards-grid">
            <div v-for="i in 3" :key="i" class="cf-barn-card animate-pulse">
                <div class="cf-card-content">
                    <div class="h-3 bg-gray-200 rounded w-1/3 mb-3"></div>
                    <div class="h-8 bg-gray-200 rounded w-1/2 mb-3"></div>
                    <div class="h-3 bg-gray-200 rounded w-2/3"></div>
                </div>
            </div>
        </div>

        <!-- Empty state -->
        <div v-else-if="!zones.length" class="cf-empty-box">
            <div class="cf-empty-icon">&#128293;</div>
            <div class="cf-empty-title">Chưa có zone brooder</div>
            <div class="cf-empty-desc">
                Zone = 1 PID + N heaters (N ESP32 &times; 2 chảo) + M sensor tham chiếu.
                Bấm <b>+ Thêm zone</b> để tạo zone đầu tiên.
            </div>
        </div>

        <!-- Summary strip -->
        <div v-else class="cf-brooder-summary-strip">
            <div class="cf-brooder-summary-stat">
                <span class="cf-brooder-summary-num">{{ zonesSummary.totalZones }}</span>
                <span class="cf-brooder-summary-label">Zone</span>
            </div>
            <div class="cf-brooder-summary-stat">
                <span class="cf-brooder-summary-num">{{ zonesSummary.totalHeaters }}</span>
                <span class="cf-brooder-summary-label">Heater đang bật</span>
            </div>
            <div class="cf-brooder-summary-stat"
                 :class="zonesSummary.anyFailsafe ? 'is-warn' : ''">
                <span class="cf-brooder-summary-num">{{ zonesSummary.onlineZones }}</span>
                <span class="cf-brooder-summary-label">Zone online</span>
            </div>
            <div v-if="zonesSummary.anyFailsafe" class="cf-brooder-summary-stat is-warn">
                <span class="cf-brooder-summary-num">!</span>
                <span class="cf-broeder-summary-label">Failsafe / Stale</span>
            </div>
            <!-- v1.5.3: zones with no reference sensors → firmware HEATER
                 DISABLED (no Tier-2 fallback). Tile only renders when count > 0
                 so the strip stays clean for well-configured zones. -->
            <div v-if="zonesSummary.noZoneZones > 0" class="cf-brooder-summary-stat is-warn">
                <span class="cf-brooder-summary-num">{{ zonesSummary.noZoneZones }}</span>
                <span class="cf-brooder-summary-label">Zone chưa gắn sensor</span>
            </div>
        </div>

        <!-- Zone cards grid -->
        <div v-if="!loading && zones.length" class="cf-cards-grid mt-4">
            <div v-for="z in zones" :key="z.id"
                 class="cf-barn-card cf-brooder-zone-card"
                 @click="openZone(z.id)">
                <div class="cf-brooder-zone-banner"
                     :class="z.mode === 'failsafe' ? 'is-failsafe'
                             : z.mode === 'stale' ? 'is-stale'
                             : z.online ? 'is-online' : 'is-offline'">
                </div>
                <div class="cf-card-content">
                    <div class="cf-card-top-row">
                        <div class="cf-card-identity">
                            <div class="cf-card-icon-box"
                                 :style="z.online ? 'background:#fffbeb;color:#d97706;' : 'background:#f1f5f9;color:#64748b;'">
                                <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                                    <path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/>
                                </svg>
                            </div>
                            <div>
                                <h3 class="cf-card-title">{{ z.name }}</h3>
                                <div class="cf-card-meta-line">
                                    <span v-if="z.barn_name">Trại {{ z.barn_name }}</span>
                                    <span v-else class="cf-text-muted">Chưa gán trại</span>
                                </div>
                            </div>
                        </div>
                        <span v-if="z.manual_setpoint != null"
                              class="cf-badge cf-badge-yellow">Manual</span>
                        <span v-else class="cf-badge cf-badge-green">Auto</span>
                        <span class="cf-brooder-zone-actions" @click.stop>
                            <button class="cf-btn cf-btn-ghost cf-btn-sm cf-btn-icon"
                                    @click="openEditForm(z, $event)"
                                    title="Sửa zone">
                                <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14"
                                     viewBox="0 0 24 24" fill="none" stroke="currentColor"
                                     stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                    <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/>
                                    <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>
                                </svg>
                            </button>
                            <button class="cf-btn cf-btn-ghost cf-btn-sm cf-btn-icon cf-btn-icon-danger"
                                    @click="openDeleteConfirm(z, $event)"
                                    title="Xóa zone">
                                <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14"
                                     viewBox="0 0 24 24" fill="none" stroke="currentColor"
                                     stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                    <polyline points="3 6 5 6 21 6"/>
                                    <path d="M19 6l-2 14a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2L5 6"/>
                                    <path d="M10 11v6M14 11v6"/>
                                    <path d="M9 6V4a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v2"/>
                                </svg>
                            </button>
                        </span>
                    </div>

                    <!-- KPI inline -->
                    <div class="cf-brooder-zone-kpi-row mt-3">
                        <div class="cf-brooder-zone-kpi">
                            <div class="cf-brooder-zone-kpi-label">Nhiệt zone</div>
                            <div class="cf-brooder-zone-kpi-val">
                                <span v-if="z.last_zone_temp != null">{{ fmtNum(z.last_zone_temp, 1) }}&deg;</span>
                                <span v-else class="cf-text-muted">&mdash;</span>
                            </div>
                        </div>
                        <div class="cf-brooder-zone-kpi">
                            <div class="cf-brooder-zone-kpi-label">Setpoint</div>
                            <div class="cf-brooder-zone-kpi-val">
                                <span v-if="z.effective_setpoint != null">{{ fmtNum(z.effective_setpoint, 1) }}&deg;</span>
                                <span v-else class="cf-text-muted">&mdash;</span>
                            </div>
                        </div>
                        <div class="cf-brooder-zone-kpi">
                            <div class="cf-brooder-zone-kpi-label">Công suất</div>
                            <div class="cf-brooder-zone-kpi-val">
                                <span v-if="z.last_power_total_pct != null">{{ fmtNum(z.last_power_total_pct, 0) }}%</span>
                                <span v-else class="cf-text-muted">&mdash;</span>
                            </div>
                        </div>
                    </div>

                    <!-- Footer: count + status -->
                    <div class="cf-brooder-zone-footer mt-3">
                        <div class="cf-text-muted text-xs">
                            {{ z.heater_count || 0 }} heater
                            &middot; {{ z.member_count || 0 }} ESP32
                            <span v-if="z.zone_sensors_count > 0">
                                &middot; {{ z.zone_sensors_count }} sensor
                            </span>
                        </div>
                        <div>
                            <span :class="['cf-badge', lastSeenClass(z.last_seen_seconds)]"
                                  :title="z.last_telemetry_at
                                          ? 'Cập nhật lúc ' + z.last_telemetry_at
                                          : 'Chưa từng nhận telemetry'">
                                {{ formatLastSeen(z.last_seen_seconds) }}
                            </span>
                            <span v-if="z.mode === 'failsafe'"
                                  class="cf-badge cf-badge-red ml-1">FS</span>
                            <span v-else-if="z.mode === 'stale'"
                                  class="cf-badge cf-badge-yellow ml-1">stale</span>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <!-- Add-zone WIZARD modal (replaces the old single-step form) -->
        <div v-if="wizardOpen" class="cf-modal-backdrop" @click.self="wizardOpen = false">
            <div class="cf-modal" style="max-width: 56rem;">
                <div class="cf-modal-header">
                    <div class="cf-modal-title">
                        Tạo zone mới
                        <span class="cf-text-muted text-sm ml-2">
                            Bước {{ wizard.currentStep + 1 }}/{{ WIZARD_STEPS.length }}
                        </span>
                    </div>
                    <button class="cf-btn cf-btn-ghost cf-btn-sm" @click="wizardOpen = false">&#10005;</button>
                </div>
                <div class="cf-modal-body">
                    <!-- Step indicator -->
                    <div class="cf-wizard-steps">
                        <div v-for="(s, idx) in WIZARD_STEPS" :key="s.id"
                             :class="['cf-wizard-step',
                                      idx === wizard.currentStep ? 'active' : '',
                                      idx < wizard.currentStep ? 'done' : '']"
                             @click="idx <= wizard.currentStep && (wizard.currentStep = idx)">
                            <span class="cf-wizard-step-icon">{{ s.icon }}</span>
                            <span class="cf-wizard-step-label">{{ s.label }}</span>
                        </div>
                    </div>

                    <!-- Step 1: Metadata -->
                    <div v-if="WIZARD_STEPS[wizard.currentStep].id === 'meta'" class="cf-wizard-pane">
                        <p class="cf-hint">Tên zone dùng để phân biệt các zone trong cùng trại. Bắt buộc.</p>
                        <div class="cf-form-group">
                            <label class="cf-label">Tên zone *</label>
                            <input type="text" v-model="wizard.meta.name" class="cf-input"
                                   placeholder="VD: Trại 4 - Zone A" maxlength="100">
                        </div>
                        <div class="cf-form-group">
                            <label class="cf-label">Trại *</label>
                            <select v-model="wizard.meta.barn_id" class="cf-select">
                                <option :value="null">— Chọn trại —</option>
                                <option v-for="b in barns" :key="b.id" :value="b.id">
                                    {{ b.name }} (#{{ b.id }})
                                </option>
                            </select>
                        </div>
                        <div class="grid grid-cols-2 gap-3">
                            <div class="cf-form-group">
                                <label class="cf-label">Manual setpoint (&deg;C)</label>
                                <input type="number" v-model.number="wizard.meta.manual_setpoint"
                                       step="0.1" min="0" max="45" class="cf-input"
                                       placeholder="null = theo ngày tuổi">
                            </div>
                            <div class="cf-form-group">
                                <label class="cf-label">Fallback delta (&deg;C)</label>
                                <input type="number" v-model.number="wizard.meta.fallback_delta_c"
                                       step="0.1" min="-5" max="5" class="cf-input">
                            </div>
                        </div>
                        <div class="cf-form-group">
                            <label class="cf-label">Tổng công suất tối đa (W)</label>
                            <input type="number" v-model.number="wizard.meta.max_total_w"
                                   step="100" min="0" class="cf-input"
                                   placeholder="optional cap">
                        </div>
                        <div class="cf-form-group">
                            <label class="cf-label">Ghi chú</label>
                            <textarea v-model="wizard.meta.notes" class="cf-input"
                                      rows="2" placeholder="optional"></textarea>
                        </div>
                    </div>

                    <!-- Step 2: Members -->
                    <div v-else-if="WIZARD_STEPS[wizard.currentStep].id === 'members'" class="cf-wizard-pane">
                        <p class="cf-hint">Chọn ESP32 brooder cho zone. Mỗi ESP32 chỉ thuộc 1 zone tại 1 thời điểm.</p>
                        <div class="cf-wizard-list">
                            <label v-for="m in wizard.availableMembers" :key="m.device_code" class="cf-wizard-card">
                                <input type="checkbox"
                                       :checked="wizard.members.some(x => x.device_code === m.device_code)"
                                       @change="toggleMember(m)">
                                <strong>{{ m.device_code }}</strong>
                                <span v-if="m.name">&middot;{{ m.name }}</span>
                                <span :class="['cf-badge', m.is_online ? 'cf-badge-green' : 'cf-badge-gray']">
                                    {{ m.is_online ? 'Online' : 'Offline' }}
                                </span>
                            </label>
                        </div>
                        <p v-if="wizard.members.length > 0" class="cf-info">
                            Đã chọn {{ wizard.members.length }} ESP
                            <span v-if="wizard.members.length > 0">
                                → sẽ có {{ wizard.members.length * 2 }} chảo ở bước tiếp theo.
                            </span>
                        </p>
                    </div>

                    <!-- Step 3: Heaters -->
                    <div v-else-if="WIZARD_STEPS[wizard.currentStep].id === 'heaters'" class="cf-wizard-pane">
                        <p class="cf-hint">Mỗi ESP32 brooder có 2 chảo (DAC1 + DAC2). Bỏ tick chảo không dùng.</p>
                        <table class="cf-table">
                            <thead>
                                <tr>
                                    <th>ESP32</th>
                                    <th>Kênh</th>
                                    <th>Nhãn</th>
                                    <th>Công suất (W)</th>
                                    <th>Bật?</th>
                                </tr>
                            </thead>
                            <tbody>
                                <tr v-for="h in wizard.heaters" :key="h.device_code + '-ch' + h.channel">
                                    <td><code>{{ h.device_code }}</code></td>
                                    <td>ch{{ h.channel }} (DAC{{ h.channel }})</td>
                                    <td><input type="text" v-model="h.label" class="cf-input cf-input-sm"></td>
                                    <td><input type="number" v-model.number="h.max_power_w"
                                               min="100" max="10000" step="100"
                                               class="cf-input cf-input-sm"></td>
                                    <td><input type="checkbox" v-model="h.enabled"></td>
                                </tr>
                            </tbody>
                        </table>
                        <p class="cf-info">
                            Tổng công suất zone:
                            <strong>{{ totalPower.toLocaleString() }} W</strong>
                            ({{ wizard.heaters.filter(h => h.enabled).length }} chảo active)
                        </p>
                    </div>

                    <!-- Step 4: Sensors -->
                    <div v-else-if="WIZARD_STEPS[wizard.currentStep].id === 'sensors'" class="cf-wizard-pane">
                        <div class="cf-form-group">
                            <label class="cf-label">Chế độ gán cảm biến</label>
                            <select v-model="wizard.sensorMode" class="cf-select">
                                <option value="per-heater">Mỗi chảo 1 cảm biến riêng</option>
                                <option value="shared">Chia sẻ 1 cảm biến cho cả zone</option>
                            </select>
                        </div>

                        <!-- Per-heater mode -->
                        <div v-if="wizard.sensorMode === 'per-heater'" class="cf-wizard-list">
                            <div v-for="h in wizard.heaters.filter(x => x.enabled)"
                                 :key="h.device_code + '-ch' + h.channel"
                                 class="cf-wizard-card"
                                 style="flex-direction: column; align-items: stretch;">
                                <div>
                                    <strong>{{ h.label || 'Chảo ' + h.channel }}</strong>
                                    <span class="cf-text-muted text-sm">
                                        ({{ h.device_code }} ch{{ h.channel }})
                                    </span>
                                </div>
                                <select v-for="sub in ['a','b']" :key="sub"
                                        class="cf-select cf-input-sm mt-1"
                                        @change="(ev) => onSensorChange(h, sub, ev)">
                                    <option value="">— chọn sensor (sub {{ sub.toUpperCase() }}) —</option>
                                    <option v-for="s in wizard.availableSensors" :key="s.device_code + '-' + sub"
                                            :value="s.device_code"
                                            :selected="sensorForHeater(h)
                                                && sensorForHeater(h).sensor_device_code === s.device_code
                                                && sensorForHeater(h).sub_sensor === sub">
                                        {{ s.device_code }}<template v-if="s.name"> · {{ s.name }}</template>
                                    </option>
                                </select>
                                <div v-if="sensorForHeater(h)" class="cf-text-muted text-xs mt-1">
                                    ✓ Đã gán {{ sensorForHeater(h).sensor_device_code }}/{{ sensorForHeater(h).sub_sensor }}
                                </div>
                            </div>
                        </div>

                        <!-- Shared mode -->
                        <div v-else>
                            <div class="cf-form-group">
                                <label class="cf-label">Cảm biến chia sẻ</label>
                                <select v-model="wizard.sharedSensor" class="cf-select">
                                    <option :value="null">— chọn sensor —</option>
                                    <option v-for="s in wizard.availableSensors" :key="s.device_code" :value="s.device_code">
                                        {{ s.device_code }}<template v-if="s.name"> · {{ s.name }}</template>
                                    </option>
                                </select>
                            </div>
                            <div class="cf-form-group" v-if="wizard.sharedSensor">
                                <label class="cf-label">Sub-sensor</label>
                                <div class="flex gap-3">
                                    <label class="cf-checkbox-label">
                                        <input type="radio" value="a" v-model="wizard.sharedSubSensor" class="cf-radio">
                                        <span class="cf-checkbox-text">A (sensor chính)</span>
                                    </label>
                                    <label class="cf-checkbox-label">
                                        <input type="radio" value="b" v-model="wizard.sharedSubSensor" class="cf-radio">
                                        <span class="cf-checkbox-text">B (sensor phụ)</span>
                                    </label>
                                </div>
                            </div>
                            <p class="cf-info">
                                ⚠️ Khi chia sẻ: 1 hàng trong DB với cờ <code>is_shared=true</code>.
                                Tất cả {{ wizard.heaters.filter(h => h.enabled).length }} chảo sẽ dùng cùng nhiệt độ
                                từ sub-sensor đã chọn.
                            </p>
                        </div>
                    </div>

                    <!-- Step 5: Review -->
                    <div v-else-if="WIZARD_STEPS[wizard.currentStep].id === 'review'" class="cf-wizard-pane">
                        <h4>📋 {{ wizard.meta.name }} ({{ wizard.meta.barn_id }})</h4>
                        <p>
                            {{ wizard.members.length }} ESP ·
                            {{ wizard.heaters.filter(h => h.enabled).length }} chảo ·
                            {{ totalPower.toLocaleString() }} W
                        </p>
                        <div class="grid grid-cols-2 gap-4 mt-3">
                            <div>
                                <h5>ESP32 members ({{ wizard.members.length }}):</h5>
                                <ul>
                                    <li v-for="m in wizard.members" :key="m.device_code">{{ m.device_code }}</li>
                                </ul>
                            </div>
                            <div>
                                <h5>Heaters ({{ wizard.heaters.filter(h => h.enabled).length }}):</h5>
                                <ul>
                                    <li v-for="h in wizard.heaters.filter(x => x.enabled)"
                                        :key="h.device_code + '-ch' + h.channel">
                                        {{ h.label }} — {{ h.max_power_w }} W
                                    </li>
                                </ul>
                            </div>
                            <div class="col-span-2">
                                <h5>Sensors ({{
                                    wizard.sensorMode === 'shared' && wizard.sharedSensor ? 1 : wizard.sensors.length
                                }}):</h5>
                                <ul>
                                    <li v-if="wizard.sensorMode === 'shared' && wizard.sharedSensor">
                                        {{ wizard.sharedSensor }}/{{ wizard.sharedSubSensor }}
                                        → chia sẻ cho {{ wizard.heaters.filter(h => h.enabled).length }} chảo
                                    </li>
                                    <li v-for="s in wizard.sensors" :key="s._localHeaterKey + '-' + s.sub_sensor">
                                        {{ s.sensor_device_code }}/{{ s.sub_sensor }}
                                        → {{ heaterLabelByLocalKey(s._localHeaterKey) }}
                                    </li>
                                </ul>
                            </div>
                        </div>
                    </div>
                </div>
                <div class="cf-modal-footer">
                    <button class="cf-btn cf-btn-ghost cf-btn-sm" @click="wizardOpen = false">Huỷ</button>
                    <button v-if="wizard.currentStep > 0" class="cf-btn-secondary cf-btn-sm" @click="prevStep">
                        ← Quay lại
                    </button>
                    <button v-if="wizard.currentStep < WIZARD_STEPS.length - 1"
                            class="cf-btn-primary cf-btn-sm"
                            :disabled="!canAdvance" @click="nextStep">
                        Tiếp theo →
                    </button>
                    <button v-else class="cf-btn-primary cf-btn-sm"
                            :disabled="wizard.saving" @click="submitWizard">
                        <span v-if="wizard.saving">⏳</span>
                        Tạo zone
                    </button>
                </div>
            </div>
        </div>

        <!-- Edit-zone modal -->
        <div v-if="editOpen" class="cf-modal-backdrop" @click.self="editOpen = false">
            <div class="cf-modal">
                <div class="cf-modal-header">
                    <div class="cf-modal-title">Sửa zone #{{ editingZone && editingZone.id }}</div>
                    <button class="cf-btn cf-btn-ghost cf-btn-sm" @click="editOpen = false">&#10005;</button>
                </div>
                <div class="cf-modal-body">
                    <div class="cf-form-group">
                        <label class="cf-label">Tên zone *</label>
                        <input type="text" v-model="editForm.name" class="cf-input"
                               placeholder="VD: Trại 4 - Zone A" maxlength="100">
                    </div>
                    <div class="cf-form-group">
                        <label class="cf-label">Trại</label>
                        <select v-model.number="editForm.barn_id" class="cf-select">
                            <option :value="null">— Không gán —</option>
                            <option v-for="b in barns" :key="b.id" :value="b.id">
                                {{ b.name }} (#{{ b.id }})
                            </option>
                        </select>
                    </div>
                    <div class="grid grid-cols-2 gap-3">
                        <div class="cf-form-group">
                            <label class="cf-label">Manual setpoint (&deg;C)</label>
                            <input type="number" v-model.number="editForm.manual_setpoint"
                                   step="0.1" min="0" max="45" class="cf-input"
                                   placeholder="null = theo ngày tuổi">
                        </div>
                        <div class="cf-form-group">
                            <label class="cf-label">Fallback delta (&deg;C)</label>
                            <input type="number" v-model.number="editForm.fallback_delta_c"
                                   step="0.1" min="-5" max="5" class="cf-input">
                        </div>
                    </div>
                    <div class="cf-form-group">
                        <label class="cf-label">Tổng công suất tối đa (W)</label>
                        <input type="number" v-model.number="editForm.max_total_w"
                               step="100" min="0" class="cf-input"
                               placeholder="optional cap">
                    </div>
                    <div class="cf-form-group">
                        <label class="cf-checkbox-label">
                            <input type="checkbox" v-model="editForm.enabled" class="cf-checkbox">
                            <span class="cf-checkbox-text">Zone enabled (cho phép PID chạy)</span>
                        </label>
                    </div>
                    <div class="cf-form-group">
                        <label class="cf-label">Ghi chú</label>
                        <textarea v-model="editForm.notes" class="cf-input"
                                  rows="2" placeholder="optional"></textarea>
                    </div>
                </div>
                <div class="cf-modal-footer">
                    <button class="cf-btn cf-btn-ghost cf-btn-sm"
                            :disabled="editSaving" @click="editOpen = false">Huỷ</button>
                    <button class="cf-btn-primary cf-btn-sm"
                            :disabled="editSaving" @click="saveEdit">
                        <span v-if="editSaving">&#9203;</span>
                        Lưu thay đổi
                    </button>
                </div>
            </div>
        </div>

        <!-- Delete-zone confirmation modal -->
        <div v-if="deleteOpen" class="cf-modal-backdrop" @click.self="deleteOpen = false">
            <div class="cf-modal cf-modal-sm">
                <div class="cf-modal-header">
                    <div class="cf-modal-title">Xóa zone</div>
                    <button class="cf-btn cf-btn-ghost cf-btn-sm" @click="deleteOpen = false">&#10005;</button>
                </div>
                <div class="cf-modal-body">
                    <p class="mb-2">
                        Bạn sắp xóa zone
                        <b v-if="deletingZone">&laquo;{{ deletingZone.name }}&raquo;</b>
                        <span v-if="deletingZone"> (id={{ deletingZone.id }})</span>.
                    </p>
                    <p v-if="deletingZone" class="cf-text-muted text-sm mb-3">
                        Zone này có {{ deletingZone.heater_count || 0 }} heater,
                        {{ deletingZone.member_count || 0 }} ESP32,
                        {{ deletingZone.zone_sensors_count || 0 }} sensor.
                    </p>
                    <label class="cf-checkbox-label">
                        <input type="checkbox" v-model="deleteHard" class="cf-checkbox">
                        <span class="cf-checkbox-text">
                            <b>Xóa cứng</b> (cascade members / heaters / sensors / history)
                        </span>
                    </label>
                    <p class="cf-text-muted text-xs mt-2">
                        Không tick = soft delete (chỉ tắt zone, giữ dữ liệu để audit).
                    </p>
                </div>
                <div class="cf-modal-footer">
                    <button class="cf-btn cf-btn-ghost cf-btn-sm"
                            :disabled="deleteSaving" @click="deleteOpen = false">Huỷ</button>
                    <button class="cf-btn cf-btn-danger cf-btn-sm"
                            :disabled="deleteSaving" @click="confirmDelete">
                        <span v-if="deleteSaving">&#9203;</span>
                        {{ deleteHard ? 'Xóa cứng' : 'Tắt zone' }}
                    </button>
                </div>
            </div>
        </div>
    </div>
    `,
};