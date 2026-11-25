/**
 * Ánh sáng — per-barn lighting dashboard (2026-10-09).
 *
 * Data source is `GET /api/dimmer/barns`, NOT `/zones`. Every barn gets a
 * card whether or not it has a lighting zone: iterating zones would hide the
 * unlit barns entirely, and with 3 lit barns out of 11 the page would look
 * like a complete list while quietly omitting eight.
 *
 * What is measured and what is not:
 *   - `Kế hoạch` is PLANNED: what the server computed from the schedule
 *     and dispatched. `Thiết bị báo` is MEASURED: what the brain says
 *     its output actually is. They are shown side by side and never
 *     merged — one number standing in for both claims is exactly how the
 *     "28 phút trước" tooltip happened (commit bde9176).
 *   - Lux is null until a reading exists. It renders as "—", never 0:
 *     0 lx and "no sensor" are different facts.
 *
 * Four states, kept distinct because they call for different actions:
 *   unset — no zone yet            (grey)   → offer to create
 *   off   — zone exists, disabled  (grey)   → operator turns it on
 *   on    — zone exists, enabled   (green)  → edit schedule
 *   err   — device unreachable     (red)    → fix the device first
 *
 * The "Thiết bị báo" cell has its own four states, all of which are
 * different facts rather than shades of the same one:
 *   none    — no brain attached          → offer to attach
 *   pending — brain attached, never spoke → look at the device, not the code
 *   stale   — spoke, but not for >5 min  → the value is not current
 *   drift   — differs from plan by >=5%  → the most actionable thing on the card
 *
 * Layout per docs/ui_style_guide.md §4.2 (Dashboard): header, KPI strip,
 * then one card per barn. The schedule opens in a modal on the card itself —
 * editing should not require a second navigation step for the task an
 * operator does daily.
 */

// Vue is loaded as a global (farm.html), so the reactivity helpers come off it
// here rather than an import — same as every other page module. Without this
// line `ref` is undefined and setup() throws on the first line.
const { ref, computed, onMounted, onUnmounted } = Vue;

export default {
    setup() {
        const barns = ref([]);
        const nowMinute = ref(0);
        const loading = ref(true);
        const saving = ref(false);

        // Schedule editor modal
        const schedOpen = ref(false);
        const schedBarn = ref(null);
        const schedBlocks = ref([]);
        const schedError = ref('');

        // Create-zone modal
        const createOpen = ref(false);
        const createBarn = ref(null);
        const createName = ref('');

        const MINUTES_PER_DAY = 1440;

        // Same values as MAX_BLOCKS / MIN_RAMP_MINUTES in
        // src/iot/dimmer_schedule.py. The server is the authority and
        // re-checks both; these exist so the editor can say why BEFORE a
        // round trip, not to decide.
        const MAX_BLOCKS = 32;
        const MIN_RAMP_MINUTES = 2;

        async function load() {
            try {
                const d = await API.dimmer.barns();
                barns.value = d.barns || [];
                nowMinute.value = d.now_minute ?? 0;
            } catch (e) {
                barns.value = [];
                showToast('Lỗi tải dữ liệu ánh sáng: ' + e.message, 'error');
            } finally {
                loading.value = false;
            }
        }

        // ── KPI strip ────────────────────────────────────────
        const stats = computed(() => {
            const list = barns.value;
            const on = list.filter(b => b.state === 'on');
            const unset = list.filter(b => b.state === 'unset');
            const withPlan = list.filter(b => b.planned_pct != null);
            const avg = withPlan.length
                ? withPlan.reduce((s, b) => s + b.planned_pct, 0) / withPlan.length
                : null;
            return {
                onCount: on.length,
                unsetCount: unset.length,
                avgPlanned: avg,
                plannedCount: withPlan.length,
                total: list.length,
            };
        });

        // ── Formatters ───────────────────────────────────────
        function hhmm(min) {
            if (min == null) return '--:--';
            const m = ((min % MINUTES_PER_DAY) + MINUTES_PER_DAY) % MINUTES_PER_DAY;
            return String(Math.floor(m / 60)).padStart(2, '0') + ':' + String(m % 60).padStart(2, '0');
        }

        function toMin(clock) {
            const [h, m] = String(clock).split(':').map(Number);
            if (Number.isNaN(h) || Number.isNaN(m)) return null;
            return h * 60 + m;
        }

        // Read an END time back. `end_minute = 1440` means "lights off at
        // midnight", but <input type="time"> has no 24:00 — it renders as
        // 00:00, and reading that back as 0 would end the block at the
        // start of the day and turn a five-hour evening into nothing.
        // So 00:00 typed as an END means midnight, unless the block also
        // starts at midnight (where 0 really is 0 and the block is empty —
        // which validation will say out loud).
        function parseEnd(clock, startMinute) {
            const m = toMin(clock);
            if (m === null) return null;
            return (m === 0 && startMinute > 0) ? MINUTES_PER_DAY : m;
        }

        function stateLabel(b) {
            if (b.state === 'unset') return 'Chưa cấu hình';
            if (b.state === 'off') return 'Đang tắt';
            if (b.state === 'err') return 'Mất kết nối';
            return 'Đang bật';
        }

        // A barn with a zone but no block covering right now is genuinely
        // "off right now" — that is different from the manual off switch,
        // and the card has to say which one it is.
        function planText(b) {
            if (b.state === 'unset') return 'chưa có hệ thống';
            if (b.state === 'off') return 'tắt thủ công';
            if (!b.block_count) return 'chưa có lịch';
            // Blocks exist but none covers this minute — the schedule is
            // saying the lights are off, which is not the same as having
            // no schedule at all.
            if (b.planned_pct == null) return 'đang tắt theo lịch';
            // Mid-ramp the percentage is travelling, not a set point.
            // Saying so stops the number looking like it should stay.
            if (b.planned_in_ramp) {
                return `${hhmm(b.planned_from_minute)}–${hhmm(b.planned_to_minute)} · đang chuyển dần`;
            }
            return `${hhmm(b.planned_from_minute)}–${hhmm(b.planned_to_minute)}`;
        }

        function luxText(b) {
            if (b.lux == null) return '—';
            return Math.round(b.lux);
        }

        // ── "Thiết bị báo" cell ──────────────────────────────
        // Four states, four different facts. The one rule that must not
        // bend: `chưa phản hồi` is NOT 0%. Rendering a device that has
        // never answered as "0%" is the bug this cell exists to avoid.
        function ageText(b) {
            if (!b.applied_at) return '';
            const secs = Math.max(0, (Date.now() - new Date(b.applied_at).getTime()) / 1000);
            const mins = Math.floor(secs / 60);
            if (mins < 1) return 'vừa xong';
            if (mins < 60) return `${mins} phút trước`;
            return `${Math.floor(mins / 60)} giờ trước`;
        }

        function appliedCell(b) {
            if (!b.brain_device_code) {
                return { kind: 'none', value: null, note: '', delta: null };
            }
            if (b.applied_pct == null) {
                return { kind: 'pending', value: null, note: '', delta: null };
            }
            const v = b.applied_pct;
            const delta = b.planned_pct == null ? null : v - b.planned_pct;
            if (b.applied_stale) {
                return { kind: 'stale', value: v, note: '⏱ đã cũ', delta };
            }
            if (delta != null && Math.abs(delta) >= 5) {
                return {
                    kind: 'drift', value: v, delta,
                    note: `⚠ lệch ${Math.abs(delta)}%`,
                };
            }
            return { kind: 'ok', value: v, note: '✓ khớp', delta };
        }

        // ── Ribbon ───────────────────────────────────────────
        // Blocks are laid out on a 24h track by width, not by dragging —
        // drag-and-drop that silently rewrites times is worse than a
        // precise numeric editor for a schedule that changes monthly.
        //
        // A ramp is drawn as a gradient from its start value to its end
        // value rather than a flat bar at the destination. A flat bar
        // would show 100% across the whole 45 minutes when the lamp is
        // actually climbing from 0 — the ribbon would be describing a
        // schedule the zone is not running.
        function ribbonBlocks(barn) {
            const blocks = barn.blocks || [];
            return blocks.map(bl => {
                const from = bl.from_pct == null ? bl.brightness_pct : bl.from_pct;
                const to = bl.brightness_pct;
                const ramp = Math.abs(to - from) >= 2;
                const a = (0.25 + from / 100 * 0.75).toFixed(3);
                const b = (0.25 + to / 100 * 0.75).toFixed(3);
                return {
                    key: bl.id,
                    left: (bl.start_minute / MINUTES_PER_DAY) * 100,
                    width: ((bl.end_minute - bl.start_minute) / MINUTES_PER_DAY) * 100,
                    pct: to,
                    ramp,
                    background: ramp
                        ? `linear-gradient(to right, rgba(217,119,6,${a}), rgba(217,119,6,${b}))`
                        : `rgba(217,119,6,${b})`,
                    title: ramp
                        ? `${hhmm(bl.start_minute)}–${hhmm(bl.end_minute)} · ${from}% → ${to}%`
                        : `${hhmm(bl.start_minute)}–${hhmm(bl.end_minute)} · ${to}%`,
                };
            });
        }

        // ── Zone create / delete ──────────────────────────────
        function openCreate(b) {
            createBarn.value = b;
            createName.value = b.barn_name + ' — ánh sáng';
            createOpen.value = true;
        }

        async function submitCreate() {
            if (saving.value || !createBarn.value) return;
            const name = createName.value.trim();
            if (!name) { showToast('Cần tên hệ thống', 'error'); return; }
            saving.value = true;
            try {
                await API.dimmer.createZone({ barn_id: createBarn.value.barn_id, name });
                showToast('Đã tạo hệ thống ánh sáng cho ' + createBarn.value.barn_name, 'success');
                createOpen.value = false;
                await load();
            } catch (e) {
                showToast('Lỗi: ' + e.message, 'error');
            } finally {
                saving.value = false;
            }
        }

        async function removeZone(b) {
            await ctxConfirm(
                `Xóa hệ thống ánh sáng của "${b.barn_name}"? Toàn bộ lịch sẽ mất.`,
                async () => {
                    try {
                        await API.dimmer.deleteZone(b.zone_id, true);
                        showToast('Đã xóa', 'info');
                        await load();
                    } catch (e) {
                        showToast('Lỗi: ' + e.message, 'error');
                    }
                }
            );
        }

        async function toggleEnabled(b) {
            try {
                await API.dimmer.updateZone(b.zone_id, { enabled: !b.enabled });
                await load();
            } catch (e) {
                showToast('Lỗi: ' + e.message, 'error');
            }
        }

        // ── Schedule editor ──────────────────────────────────
        async function openSchedule(b) {
            schedBarn.value = b;
            schedError.value = '';
            presetMsg.value = '';
            presetId.value = null;
            schedOpen.value = true;
            loadPresets();
            try {
                const d = await API.dimmer.getSchedule(b.zone_id);
                schedBlocks.value = (d.blocks || []).map(bl => ({
                    ...bl,
                    // Blocks saved before ramps existed have no from_pct
                    // on this client. Treat a missing one as "holds", so
                    // re-saving an untouched schedule cannot silently turn
                    // every hold into a ramp from 0.
                    from_pct: bl.from_pct == null ? bl.brightness_pct : bl.from_pct,
                }));
            } catch (e) {
                schedBlocks.value = [];
                schedError.value = e.message;
            }
        }

        function addBlock() {
            // from_pct defaults to the destination, which is what makes a
            // new block a HOLD. A block that ramps is the operator typing
            // a different number in the "Từ %" box — not a mode they have
            // to remember to switch on.
            schedBlocks.value.push({
                start_minute: 360, end_minute: 720,
                from_pct: 50, brightness_pct: 50,
            });
            sortBlocks();
        }

        function removeBlock(i) {
            schedBlocks.value.splice(i, 1);
        }

        function sortBlocks() {
            schedBlocks.value.sort((a, b) => a.start_minute - b.start_minute);
        }

        // Mirrors src/iot/dimmer_schedule.py. Same 2-point threshold and
        // same 2-minute floor, so a row the editor calls a ramp is a row
        // the dispatcher treats as one. The two are kept in step by being
        // the same rule written twice, not by being one — but they must
        // agree, so both spell out why.
        function isRamp(bl) {
            const from = bl.from_pct == null ? bl.brightness_pct : bl.from_pct;
            return Math.abs((bl.brightness_pct ?? 0) - from) >= 2;
        }

        function blockLabel(bl) {
            const from = bl.from_pct == null ? bl.brightness_pct : bl.from_pct;
            const to = bl.brightness_pct;
            if (!isRamp(bl)) return `Giữ ${to}%`;
            const mins = (bl.end_minute ?? 0) - (bl.start_minute ?? 0);
            // Rate per minute is the number the operator actually chose,
            // and it is what tells them whether the dispatcher can follow.
            const rate = ((to - from) / mins).toFixed(1);
            return `${from}% → ${to}% trong ${mins} phút (${rate}%/phút)`;
        }

        // Validate before POSTing so the error lands next to the row that
        // caused it, instead of as a server message about block #3 when the
        // operator is looking at block #1. The server re-runs the same
        // rules — this copy exists to put the text next to the row, not to
        // be the authority.
        function validateBlocks() {
            const b = schedBlocks.value;
            if (b.length > MAX_BLOCKS) {
                return `Tối đa ${MAX_BLOCKS} khối mỗi ngày — hãy gộp các khối liền nhau`;
            }
            const sorted = [...b].sort((x, y) => x.start_minute - y.start_minute);
            for (let i = 0; i < sorted.length; i++) {
                const k = sorted[i];
                const label = `Khối ${i + 1} (${hhmm(k.start_minute)}–${hhmm(k.end_minute)})`;
                if (!Number.isInteger(k.start_minute) || k.start_minute < 0 || k.start_minute > 1439)
                    return `${label}: giờ bắt đầu không hợp lệ`;
                // 00:00 is checked before the range test on purpose: it also
                // fails `end >= 1`, and showing both messages buries the
                // hint under a generic complaint.
                if (k.end_minute === 0) {
                    return `${label}: giờ kết thúc 00:00 nghĩa là hết ngày — muốn tắt đèn lúc nửa đêm hãy nhập 24:00`;
                }
                if (!Number.isInteger(k.end_minute) || k.end_minute < 1 || k.end_minute > 1440)
                    return `${label}: giờ kết thúc không hợp lệ`;
                if (k.end_minute <= k.start_minute) {
                    // Crossing midnight cannot be stored — one axis, 0..1440.
                    // Say how to type it instead of just refusing.
                    return `${label} đi qua nửa đêm, mà lịch tính theo một trục 00:00–24:00 nên không lưu được khối quá đêm. Hãy tách thành 2 khối: ${hhmm(k.start_minute)}–24:00 và 00:00–${hhmm(k.end_minute)}`;
                }
                if (k.from_pct == null || k.from_pct < 0 || k.from_pct > 100)
                    return `${label}: độ sáng đầu phải từ 0 đến 100%`;
                if (k.brightness_pct == null || k.brightness_pct < 0 || k.brightness_pct > 100)
                    return `${label}: độ sáng đích phải từ 0 đến 100%`;
                if (isRamp(k) && (k.end_minute - k.start_minute) < MIN_RAMP_MINUTES) {
                    return `${label}: khối chuyển dần phải dài ít nhất ${MIN_RAMP_MINUTES} phút — máy chủ báo mỗi 15 giây, khối ngắn hơn sẽ nhảy mất các mốc`;
                }
                if (i > 0 && k.start_minute < sorted[i - 1].end_minute) {
                    return `${label} chồng lấn khối ${i} (${hhmm(sorted[i - 1].start_minute)}–${hhmm(sorted[i - 1].end_minute)})`;
                }
            }
            return '';
        }

        async function submitSchedule() {
            if (saving.value) return;
            const err = validateBlocks();
            schedError.value = err;
            if (err) return;
            saving.value = true;
            try {
                await API.dimmer.saveSchedule(
                    schedBarn.value.zone_id,
                    schedBlocks.value.map(b => ({
                        start_minute: b.start_minute,
                        end_minute: b.end_minute,
                        from_pct: b.from_pct,
                        brightness_pct: b.brightness_pct,
                    }))
                );
                showToast('Đã lưu lịch ' + schedBarn.value.barn_name, 'success');
                schedOpen.value = false;
                await load();
            } catch (e) {
                schedError.value = e.message;
            } finally {
                saving.value = false;
            }
        }

        // ── Presets ────────────────────────────────────────
        // A preset is a snapshot of a zone's blocks, saved under a name so
        // the next barn gets the same shape without eleven rows being
        // typed again. Applying one LOADS the blocks into the editor and
        // stops there — it does not write. The write is still the same
        // button the operator has always pressed, so a preset can never
        // reach a live barn by a path that skips the review.
        const presets = ref([]);
        const presetName = ref('');
        const presetId = ref(null);
        const presetMsg = ref('');
        const presetBusy = ref(false);

        async function loadPresets() {
            try {
                const d = await API.dimmer.getPresets();
                presets.value = d.presets || [];
            } catch (e) {
                presets.value = [];
                presetMsg.value = 'Không tải được danh sách mô hình: ' + e.message;
            }
        }

        async function previewPreset() {
            if (!presetId.value) return;
            presetMsg.value = '';
            presetBusy.value = true;
            try {
                const p = await API.dimmer.getPreset(presetId.value);
                schedBlocks.value = (p.blocks || []).map(bl => ({
                    ...bl,
                    from_pct: bl.from_pct == null ? bl.brightness_pct : bl.from_pct,
                }));
                sortBlocks();
                presetMsg.value =
                    `Đang xem trước "${p.name}" (${schedBlocks.value.length} khối) — bấm "Lưu lịch" để ghi vào chuồng này.`;
            } catch (e) {
                presetMsg.value = 'Lỗi: ' + e.message;
            } finally {
                presetBusy.value = false;
            }
        }

        async function savePreset() {
            if (!schedBarn.value?.zone_id) return;
            const name = (presetName.value || '').trim();
            if (!name) { presetMsg.value = 'Cần đặt tên cho mô hình'; return; }
            presetMsg.value = '';
            presetBusy.value = true;
            try {
                // Snapshot what is ON SCREEN, including unsaved edits —
                // that is the whole point: the operator just drew the
                // shape they want to reuse.
                const d = await API.dimmer.savePreset({
                    name,
                    zone_id: schedBarn.value.zone_id,
                    description: `${schedBarn.value.barn_name} — lưu ${new Date().toLocaleDateString('vi-VN')}`,
                });
                presetId.value = d.id;
                presetName.value = '';
                await loadPresets();
                presetMsg.value = `Đã lưu mô hình "${d.name}" (${(d.blocks || []).length} khối).`;
            } catch (e) {
                presetMsg.value = 'Lỗi: ' + e.message;
            } finally {
                presetBusy.value = false;
            }
        }

        // Confirm without a native confirm() — banned by the style guide
        // (§7.1). A single-purpose promise wrapper around the shared modal
        // keeps this page from needing its own markup.
        let _confirmCb = null;
        const confirmOpen = ref(false);
        const confirmText = ref('');
        function ctxConfirm(text, cb) {
            confirmText.value = text;
            _confirmCb = cb;
            confirmOpen.value = true;
        }
        async function confirmYes() {
            confirmOpen.value = false;
            if (_confirmCb) { const cb = _confirmCb; _confirmCb = null; await cb(); }
        }

        // ── Lux device assignment ───────────────────────────
        // Lists every device in the barn, not only "lux" ones: there is no
        // lux device type yet, so filtering on type would show an empty list
        // forever and the button would look broken. The operator picks; the
        // server checks the device exists. What a lux device IS is the next
        // piece of work, and it does not block wiring this up now.
        const luxOpen = ref(false);
        const luxBarn = ref(null);
        const luxDevices = ref([]);
        const luxLoading = ref(false);
        const luxError = ref('');

        async function openLux(b) {
            luxBarn.value = b;
            luxError.value = '';
            luxOpen.value = true;
            luxDevices.value = [];
            luxLoading.value = true;
            try {
                const d = await API.devices.list(b.barn_id);
                luxDevices.value = (d && (d.devices || d)) || [];
            } catch (e) {
                luxError.value = e.message;
            } finally {
                luxLoading.value = false;
            }
        }

        async function submitLux(deviceCode) {
            if (!luxBarn.value?.zone_id) return;
            saving.value = true;
            try {
                await API.dimmer.setLux(luxBarn.value.zone_id, deviceCode);
                luxOpen.value = false;
                showToast(deviceCode ? 'Đã gán thiết bị ' + deviceCode : 'Đã bỏ gán thiết bị', 'success');
                await load();
            } catch (e) {
                luxError.value = e.message;
            } finally {
                saving.value = false;
            }
        }

        // ── Brain assignment ────────────────────────────────
        // Unlike the lux modal, this one FILTERS on device type. The lux
        // modal has to list everything because no lux device type existed;
        // 'dimmer_brain' does, so listing a relay board here would only
        // produce a 400 after the operator picked it.
        const brainOpen = ref(false);
        const brainBarn = ref(null);
        const brainDevices = ref([]);
        const brainLoading = ref(false);
        const brainError = ref('');

        async function openBrain(b) {
            brainBarn.value = b;
            brainError.value = '';
            brainOpen.value = true;
            brainDevices.value = [];
            brainLoading.value = true;
            try {
                const d = await API.devices.list(b.barn_id);
                const all = (d && (d.devices || d)) || [];
                brainDevices.value = all.filter(x => x.type_code === 'dimmer_brain');
            } catch (e) {
                brainError.value = e.message;
            } finally {
                brainLoading.value = false;
            }
        }

        async function submitBrain(deviceCode) {
            if (!brainBarn.value?.zone_id) return;
            saving.value = true;
            brainError.value = '';
            try {
                await API.dimmer.setBrain(brainBarn.value.zone_id, deviceCode);
                brainOpen.value = false;
                showToast(
                    deviceCode ? 'Đã gắn não ' + deviceCode : 'Đã gỡ não ánh sáng',
                    'success'
                );
                await load();
            } catch (e) {
                brainError.value = e.message;
            } finally {
                saving.value = false;
            }
        }

        let timer = null;
        onMounted(() => {
            load();
            // The card shows what is planned for *now*, so a page left open
            // across a block boundary would otherwise show yesterday's plan.
            timer = setInterval(load, 60000);
        });
        onUnmounted(() => { if (timer) clearInterval(timer); });

        return {
            barns, nowMinute, loading, saving, stats,
            hhmm, toMin, parseEnd, stateLabel, planText, luxText, ribbonBlocks,
            appliedCell, ageText,
            openCreate, submitCreate, createOpen, createBarn, createName,
            removeZone, toggleEnabled,
            brainOpen, brainBarn, brainDevices, brainLoading, brainError,
            openBrain, submitBrain,
            luxOpen, luxBarn, luxDevices, luxLoading, luxError, openLux, submitLux,
            openSchedule, schedOpen, schedBarn, schedBlocks, schedError,
            addBlock, removeBlock, submitSchedule,
            isRamp, blockLabel, MAX_BLOCKS,
            presets, presetId, presetName, presetMsg, presetBusy,
            loadPresets, previewPreset, savePreset,
            confirmOpen, confirmText, confirmYes,
            load, MINUTES_PER_DAY,
        };
    },

    template: `
    <div class="cf-container">
        <div class="cf-header-bar">
            <div class="cf-header-left">
                <div class="cf-header-icon" style="background:#d97706">💡</div>
                <div>
                    <h1 class="cf-h1">Ánh sáng</h1>
                    <p class="cf-subtitle">Dimmer PWM theo từng barn · hiện giờ <span class="font-mono">{{ hhmm(nowMinute) }}</span></p>
                </div>
            </div>
            <div class="cf-header-right">
                <button class="btn btn-ghost btn-sm" @click="load" :disabled="loading">↻ Tải lại</button>
            </div>
        </div>

        <div v-if="loading" class="empty-state"><div class="icon">⏳</div><p>Đang tải...</p></div>

        <template v-else>
            <!-- KPI strip -->
            <div class="kpi-grid mb-6">
                <div class="card">
                    <div class="cf-dimmer-kpi-label">Đang bật</div>
                    <div class="cf-dimmer-kpi-val">{{ stats.onCount }}<span class="cf-dimmer-kpi-unit">/{{ stats.total }} chuồng</span></div>
                </div>
                <div class="card">
                    <div class="cf-dimmer-kpi-label">Độ sáng kế hoạch</div>
                    <div class="cf-dimmer-kpi-val">
                        <template v-if="stats.avgPlanned != null">{{ stats.avgPlanned.toFixed(0) }}<span class="cf-dimmer-kpi-unit">% TB</span></template>
                        <template v-else>—</template>
                    </div>
                    <div class="cf-dimmer-kpi-sub">{{ stats.plannedCount }} chuồng có lịch</div>
                </div>
                <div class="card">
                    <div class="cf-dimmer-kpi-label">Chưa cấu hình</div>
                    <div class="cf-dimmer-kpi-val">{{ stats.unsetCount }}</div>
                    <div class="cf-dimmer-kpi-sub">chuồng chưa có hệ thống</div>
                </div>
            </div>

            <div v-if="!barns.length" class="empty-state">
                <div class="icon">💡</div>
                <p>Chưa có chuồng nào</p>
            </div>

            <div v-else class="cf-cards-grid">
                <div v-for="b in barns" :key="b.barn_id" class="cf-barn-card cf-dimmer-card"
                     :class="'is-' + b.state">
                    <div class="cf-dimmer-banner" :class="'is-' + b.state"></div>
                    <div class="cf-card-content">
                        <div class="cf-card-top-row">
                            <div class="cf-card-identity">
                                <div class="cf-card-icon-box" style="background:#fffbeb;color:#d97706;">💡</div>
                                <div>
                                    <h3 class="cf-card-title">{{ b.barn_name }}</h3>
                                    <div class="cf-card-meta-line">
                                        <span>{{ b.barn_id }}</span>
                                        <span v-if="b.capacity"> · {{ b.capacity }} con</span>
                                    </div>
                                </div>
                            </div>
                            <span class="cf-badge"
                                  :class="b.state === 'on' ? 'cf-badge-green'
                                        : b.state === 'err' ? 'cf-badge-red' : 'cf-badge-gray'">
                                {{ stateLabel(b) }}
                            </span>
                        </div>

                        <!-- 4 KPI cells: planned and measured sit SIDE BY SIDE.
                             Never merge them — they are different claims. -->
                        <div class="cf-brooder-zone-kpi-row mt-3">
                            <div class="cf-brooder-zone-kpi">
                                <div class="cf-brooder-zone-kpi-label">Độ sáng kế hoạch</div>
                                <div class="cf-brooder-zone-kpi-val">
                                    <template v-if="b.state === 'on' && b.planned_pct != null">{{ b.planned_pct }}<span class="text-xs">%</span></template>
                                    <template v-else>—</template>
                                </div>
                                <div class="cf-dimmer-kpi-sub">{{ planText(b) }}</div>
                            </div>
                            <div class="cf-brooder-zone-kpi">
                                <div class="cf-brooder-zone-kpi-label">Thiết bị báo</div>
                                <div class="cf-brooder-zone-kpi-val"
                                     :class="'is-applied-' + appliedCell(b).kind">
                                    <template v-if="appliedCell(b).value != null">{{ appliedCell(b).value }}<span class="text-xs">%</span></template>
                                    <template v-else>—</template>
                                </div>
                                <div class="cf-dimmer-kpi-sub" :class="'is-applied-' + appliedCell(b).kind">
                                    <template v-if="appliedCell(b).kind === 'none'">
                                        <button class="cf-dimmer-link-btn" @click="openBrain(b)">＋ Gắn não</button>
                                    </template>
                                    <template v-else-if="appliedCell(b).kind === 'pending'">
                                        <span>chưa phản hồi</span>
                                    </template>
                                    <template v-else>
                                        <span v-if="appliedCell(b).note">{{ appliedCell(b).note }}</span>
                                        <span class="cf-dimmer-kpi-sub-age">{{ ageText(b) }}</span>
                                    </template>
                                </div>
                            </div>
                            <div class="cf-brooder-zone-kpi">
                                <div class="cf-brooder-zone-kpi-label">Lux</div>
                                <div class="cf-brooder-zone-kpi-val">{{ luxText(b) }}<span v-if="b.lux != null" class="text-xs"> lx</span></div>
                                <div class="cf-dimmer-kpi-sub">
                                    <template v-if="b.lux == null">
                                        <button class="cf-dimmer-link-btn" @click="openLux(b)">＋ Gán cảm biến</button>
                                    </template>
                                    <template v-else>
                                        <button class="cf-dimmer-link-btn" @click="openLux(b)">{{ b.lux_device_code }}</button>
                                    </template>
                                </div>
                            </div>
                            <div class="cf-brooder-zone-kpi">
                                <div class="cf-brooder-zone-kpi-label">Nhiệt màu</div>
                                <div class="cf-brooder-zone-kpi-val">
                                    <template v-if="b.color_temp_k">{{ b.color_temp_k }}<span class="text-xs">K</span></template>
                                    <template v-else>—</template>
                                </div>
                                <div class="cf-dimmer-kpi-sub">{{ b.block_count }} khối/ngày</div>
                            </div>
                        </div>

                        <!-- 24h ribbon -->
                        <div class="cf-dimmer-ribbon">
                            <div v-if="!b.blocks || !b.blocks.length" class="cf-dimmer-ribbon-empty">chưa có lịch</div>
                            <template v-else>
                                <div class="cf-dimmer-ribbon-now" :style="{ left: (nowMinute / MINUTES_PER_DAY * 100) + '%' }"></div>
                                <div v-for="bl in ribbonBlocks(b)" :key="bl.key"
                                     class="cf-dimmer-ribbon-block"
                                     :class="{ 'is-ramp': bl.ramp }"
                                     :style="{ left: bl.left + '%', width: bl.width + '%', background: bl.background }"
                                     :title="bl.title"></div>
                            </template>
                        </div>
                        <div class="cf-dimmer-ribbon-scale">
                            <span>00:00</span><span>06:00</span><span>12:00</span><span>18:00</span><span>24:00</span>
                        </div>

                        <div class="cf-brooder-zone-footer mt-3">
                            <template v-if="b.state === 'unset'">
                                <button class="btn btn-primary btn-sm" @click="openCreate(b)">+ Gắn hệ thống</button>
                            </template>
                            <template v-else>
                                <button class="btn btn-ghost btn-sm" @click="toggleEnabled(b)">
                                    {{ b.enabled ? '⏻ Tắt' : '⏻ Bật' }}
                                </button>
                                <button class="btn btn-ghost btn-sm" @click="openSchedule(b)">🕐 Lịch</button>
                                <button class="btn btn-ghost btn-sm" @click="removeZone(b)">🗑</button>
                            </template>
                        </div>
                    </div>
                </div>
            </div>
        </template>

        <!-- Schedule modal -->
        <div v-if="schedOpen" class="cf-modal-backdrop" @click.self="schedOpen = false">
            <div class="cf-modal is-wide">
                <div class="cf-modal-header">
                    <div class="cf-modal-title">Lịch chiếu sáng — {{ schedBarn?.barn_name }}</div>
                    <button class="cf-modal-close" @click="schedOpen = false">✕</button>
                </div>
                <div class="cf-modal-body">
                    <p class="cf-text-muted text-sm mb-3">
                        Giờ cố định, lặp hằng ngày. Khoảnh thời gian không khai báo = đèn tắt.
                        Khối có "Từ %" khác "Đích %" sẽ chuyển dần trong suốt khối; bằng nhau là giữ nguyên.
                    </p>

                    <!-- Presets. Applying one loads the blocks into the
                         table below and stops — the write is still the
                         Lưu lịch button, so nothing reaches a live barn
                         without the operator pressing it. -->
                    <div class="cf-dimmer-preset-bar">
                        <label class="cf-dimmer-preset-label">Mô hình lịch</label>
                        <select class="cf-dimmer-preset-select" v-model="presetId">
                            <option :value="null">— chọn mô hình đã lưu —</option>
                            <option v-for="p in presets" :key="p.id" :value="p.id">
                                {{ p.name }} ({{ p.block_count }} khối)
                            </option>
                        </select>
                        <button class="btn btn-ghost btn-sm" @click="previewPreset"
                                :disabled="!presetId || presetBusy">Xem trước</button>
                        <input type="text" class="cf-care-form-input cf-dimmer-preset-name"
                               v-model="presetName" placeholder="Tên mô hình mới…">
                        <button class="btn btn-ghost btn-sm" @click="savePreset"
                                :disabled="presetBusy">💾 Lưu thành mô hình</button>
                    </div>
                    <div v-if="presetMsg" class="cf-dimmer-note mt-2">{{ presetMsg }}</div>

                    <div v-if="!schedBlocks.length" class="empty-state" style="padding:1rem;">
                        <p>Chưa có khối nào — đèn sẽ tắt suốt ngày</p>
                    </div>
                    <div v-for="(bl, i) in schedBlocks" :key="i" class="cf-dimmer-block-row"
                         :class="{ 'is-ramp': isRamp(bl) }">
                        <div class="cf-dimmer-block-line">
                            <input type="time" class="cf-dimmer-time-input" :value="hhmm(bl.start_minute)"
                                   @change="bl.start_minute = toMin($event.target.value)">
                            <span class="cf-text-muted">→</span>
                            <input type="time" class="cf-dimmer-time-input" :value="hhmm(bl.end_minute)"
                                   @change="bl.end_minute = parseEnd($event.target.value, bl.start_minute)">
                            <span class="cf-dimmer-pct-group">
                                <span class="cf-text-muted text-xs">Từ</span>
                                <input type="number" min="0" max="100" step="5" class="cf-dimmer-pct-input"
                                       v-model.number="bl.from_pct">
                            </span>
                            <span class="cf-text-muted">→</span>
                            <span class="cf-dimmer-pct-group">
                                <span class="cf-text-muted text-xs">Đích</span>
                                <input type="number" min="0" max="100" step="5" class="cf-dimmer-pct-input"
                                       v-model.number="bl.brightness_pct">
                            </span>
                            <button class="btn btn-ghost btn-sm" @click="removeBlock(i)">✕</button>
                        </div>
                        <div class="cf-dimmer-block-note">
                            <span v-if="isRamp(bl)" class="cf-dimmer-ramp-tag">chuyển dần</span>
                            {{ blockLabel(bl) }}
                        </div>
                    </div>
                    <button class="btn btn-ghost btn-sm mt-2" @click="addBlock">+ Thêm khối</button>
                    <div v-if="schedError" class="cf-dimmer-error mt-2">⚠ {{ schedError }}</div>
                </div>
                <div class="cf-modal-footer">
                    <button class="btn btn-ghost" @click="schedOpen = false">Huỷ</button>
                    <button class="btn btn-primary" @click="submitSchedule" :disabled="saving">
                        {{ saving ? 'Đang lưu...' : 'Lưu lịch' }}
                    </button>
                </div>
            </div>
        </div>

        <!-- Create zone modal -->
        <div v-if="createOpen" class="cf-modal-backdrop" @click.self="createOpen = false">
            <div class="cf-modal">
                <div class="cf-modal-header">
                    <div class="cf-modal-title">Gắn hệ thống ánh sáng — {{ createBarn?.barn_name }}</div>
                    <button class="cf-modal-close" @click="createOpen = false">✕</button>
                </div>
                <div class="cf-modal-body">
                    <label class="cf-care-form-label">Tên hệ thống</label>
                    <input type="text" class="cf-care-form-input" v-model="createName">
                    <p class="cf-text-muted text-sm mt-2">Mỗi barn một hệ thống ánh sáng.</p>
                </div>
                <div class="cf-modal-footer">
                    <button class="btn btn-ghost" @click="createOpen = false">Huỷ</button>
                    <button class="btn btn-primary" @click="submitCreate" :disabled="saving">Tạo</button>
                </div>
            </div>
        </div>

        <!-- Brain modal. Mirrors the lux modal, but the list is filtered to
             device_type = dimmer_brain — that type exists, so showing
             everything here would only offer the operator choices the
             server rejects with a 400. -->
        <div v-if="brainOpen" class="cf-modal-backdrop" @click.self="brainOpen = false">
            <div class="cf-modal">
                <div class="cf-modal-header">
                    <div class="cf-modal-title">Não ánh sáng — {{ brainBarn?.barn_name }}</div>
                    <button class="cf-modal-close" @click="brainOpen = false">✕</button>
                </div>
                <div class="cf-modal-body">
                    <p class="cf-text-muted text-sm mb-3">
                        Chọn ESP32 loại <span class="font-mono">dimmer_brain</span> cho chuồng này.
                        Não sẽ tự điều chỉnh về 90% nếu mất kết nối với máy chủ.
                    </p>
                    <div v-if="brainLoading" class="empty-state" style="padding:1rem;"><p>Đang tải...</p></div>
                    <div v-else-if="!brainDevices.length" class="empty-state" style="padding:1rem;">
                        <p>Chuồng này chưa có thiết bị loại dimmer_brain</p>
                    </div>
                    <div v-else class="cf-dimmer-device-list">
                        <button
                            v-for="d in brainDevices" :key="d.device_code"
                            class="cf-dimmer-device-row"
                            :class="{ 'is-current': d.device_code === brainBarn?.brain_device_code }"
                            @click="submitBrain(d.device_code)"
                            :disabled="saving">
                            <span class="cf-dimmer-device-name">{{ d.name }}</span>
                            <span class="cf-text-muted text-xs">{{ d.device_code }}</span>
                            <span v-if="!d.is_online" class="cf-badge cf-badge-red">mất kết nối</span>
                            <span v-else-if="d.device_code === brainBarn?.brain_device_code" class="cf-badge cf-badge-green">đang dùng</span>
                        </button>
                    </div>
                    <div v-if="brainBarn?.brain_device_code" class="mt-3">
                        <button class="btn btn-ghost btn-sm" @click="submitBrain(null)" :disabled="saving">
                            ✕ Gỡ não {{ brainBarn.brain_device_code }}
                        </button>
                    </div>
                    <div v-if="brainError" class="cf-dimmer-error mt-2">⚠ {{ brainError }}</div>
                </div>
                <div class="cf-modal-footer">
                    <button class="btn btn-ghost" @click="brainOpen = false">Đóng</button>
                </div>
            </div>
        </div>

        <!-- Lux device modal -->
        <div v-if="luxOpen" class="cf-modal-backdrop" @click.self="luxOpen = false">
            <div class="cf-modal">
                <div class="cf-modal-header">
                    <div class="cf-modal-title">Thiết bị đo lux — {{ luxBarn?.barn_name }}</div>
                    <button class="cf-modal-close" @click="luxOpen = false">✕</button>
                </div>
                <div class="cf-modal-body">
                    <p class="cf-text-muted text-sm mb-3">
                        Chọn thiết bị đo lux cho chuồng này. Nếu chuồng đã có
                        <span class="font-mono">não ánh sáng</span> thì lux đã được đo
                        bởi chính não đó — chỉ gán thêm khi cần một cảm biến lux riêng.
                    </p>
                    <div v-if="luxLoading" class="empty-state" style="padding:1rem;"><p>Đang tải...</p></div>
                    <div v-else-if="!luxDevices.length" class="empty-state" style="padding:1rem;">
                        <p>Chuồng này chưa có thiết bị nào</p>
                    </div>
                    <div v-else class="cf-dimmer-device-list">
                        <button
                            v-for="d in luxDevices" :key="d.device_code"
                            class="cf-dimmer-device-row"
                            :class="{ 'is-current': d.device_code === luxBarn?.lux_device_code }"
                            @click="submitLux(d.device_code)"
                            :disabled="saving">
                            <span class="cf-dimmer-device-name">{{ d.name }}</span>
                            <span class="cf-text-muted text-xs">{{ d.device_code }}</span>
                            <span v-if="d.device_code === luxBarn?.lux_device_code" class="cf-badge cf-badge-green">đang dùng</span>
                        </button>
                    </div>
                    <div v-if="luxBarn?.lux_device_code" class="mt-3">
                        <button class="btn btn-ghost btn-sm" @click="submitLux(null)" :disabled="saving">
                            ✕ Bỏ gán thiết bị
                        </button>
                    </div>
                    <div v-if="luxError" class="cf-dimmer-error mt-2">⚠ {{ luxError }}</div>
                </div>
                <div class="cf-modal-footer">
                    <button class="btn btn-ghost" @click="luxOpen = false">Đóng</button>
                </div>
            </div>
        </div>

        <!-- Confirm modal -->
        <div v-if="confirmOpen" class="cf-modal-backdrop" @click.self="confirmOpen = false">
            <div class="cf-modal">
                <div class="cf-modal-header"><div class="cf-modal-title">Xác nhận</div></div>
                <div class="cf-modal-body"><p>{{ confirmText }}</p></div>
                <div class="cf-modal-footer">
                    <button class="btn btn-ghost" @click="confirmOpen = false">Huỷ</button>
                    <button class="btn btn-danger" @click="confirmYes">Xóa</button>
                </div>
            </div>
        </div>
    </div>
    `
};