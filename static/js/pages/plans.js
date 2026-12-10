/**
 * Trang Kế hoạch — SƠ ĐỒ MINDMAP (SVG thuần, không thư viện ngoài).
 *
 * Cấu trúc cây: Gốc → lane (Bây giờ/Kế tiếp/Sau này) → dự án → việc.
 * - Màu node = tiến trình: xanh (xong) · vàng (đang làm) · đỏ (chờ blocker) · xám (chưa).
 * - Việc phần cứng (hw_work) hiện chuỗi 5 mốc ●●◐○○: Mua VL→Thi công→Flash→Lắp→Nghiệm.
 * - Bấm dự án/việc → modal chi tiết (sửa, đẩy mốc, rollout). Bấm ▾ để thu gọn nhánh.
 * - Pan: kéo nền · Zoom: con lăn hoặc nút +/− · Fit: nút ⟲.
 *
 * Thiết kế chốt 2026-12-09 với operator (thay board list). Theo docs/ui_style_guide.md.
 */
const { ref, reactive, computed, onMounted, onBeforeUnmount } = Vue;

const HW_STEPS = ['mua_vl', 'thi_cong', 'flash', 'lap', 'nghiem_thu'];
const HW_LABELS = { mua_vl: 'Mua VL', thi_cong: 'Thi công', flash: 'Flash', lap: 'Lắp', nghiem_thu: 'Nghiệm' };
const LANE_TITLES = { now: '🔥 Bây giờ', next: '📍 Kế tiếp', later: '🌙 Sau này' };
const CAT_ICON = { hardware: '🔧', software: '💻', husbandry: '📋', finance: '💰', other: '📦' };

const COLX = [16, 150, 320, 560];
const NODEW = [110, 120, 210, 250];
const ROWH = 46;

export default {
    setup() {
        const loading = ref(true);
        const refreshing = ref(false);
        const projects = ref([]);
        const tasks = ref([]);
        const barns = ref([]);
        const rollout = ref([]);
        const summary = reactive({ overdue: 0, due_today: 0, waiting: 0, active: 0 });
        const includeDone = ref(false);
        const collapsed = ref([]);          // node id đã thu gọn

        const stageOf = s => ({ idea: 'Ý tưởng', design: 'Thiết kế', prototype: 'Nguyên mẫu',
                                pilot: 'Pilot', rollout: 'Triển khai', paused: 'Tạm dừng',
                                done: 'Xong' }[s] || s);
        const catLabel = c => ({ hardware: 'Thiết bị/Cứng', software: 'Phần mềm/TĐH',
                                 husbandry: 'Quy trình', finance: 'Tài chính/Kho',
                                 other: 'Khác' }[c] || c);

        function todayLocal() {
            const d = new Date();
            const pad = n => String(n).padStart(2, '0');
            return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
        }
        const fmtDue = iso => iso ? iso.slice(8, 10) + '/' + iso.slice(5, 7) : '';
        const isOverdue = iso => iso && iso < todayLocal();
        const clip = (s, n) => { s = s || ''; return s.length > n ? s.slice(0, n - 1) + '…' : s; };

        async function load() {
            refreshing.value = !!projects.value.length;
            try {
                const d = await API.plans.board(includeDone.value);
                projects.value = d.projects;
                tasks.value = d.tasks;
                barns.value = d.barns;
                rollout.value = d.rollout;
                Object.assign(summary, d.summary);
            } catch (e) { showToast(e.message, 'error'); }
            loading.value = false;
            refreshing.value = false;
        }

        // ── Trạng thái suy diễn cho tô màu ──
        function projState(p) {
            if (p.stage === 'done') return 'done';
            const ts = tasks.value.filter(t => t.project_id === p.id && t.status !== 'skipped');
            if (p.waiting_on) return 'waiting';
            if (ts.length && ts.every(t => t.status === 'done')) return 'done';
            if (ts.some(t => t.hw_step || t.status === 'done')) return 'doing';
            return p.lane === 'now' ? 'doing' : 'idle';
        }
        const STATE_FILL = { done: '#dcfce7', doing: '#fef3c7', waiting: '#fee2e2', idle: '#f3f4f6' };
        const STATE_LINE = { done: '#16a34a', doing: '#d97706', waiting: '#dc2626', idle: '#9ca3af' };
        function taskState(t) {
            if (t.status === 'done') return 'done';
            if (t.status === 'skipped') return 'idle';
            if (t.hw_step) return 'doing';
            return t.due_date && isOverdue(t.due_date) ? 'waiting' : 'idle';
        }

        // ── Dựng cây + layout ──
        const tree = computed(() => {
            const lanes = ['now', 'next', 'later'].map(l => ({
                id: 'lane-' + l, kind: 'lane', lane: l,
                title: LANE_TITLES[l],
                children: projects.value
                    .filter(p => p.lane === l && p.stage !== 'done')
                    .map(p => ({
                        id: 'p-' + p.id, kind: 'project', project: p,
                        title: (CAT_ICON[p.category] || '📦') + ' ' + p.title,
                        children: tasks.value
                            .filter(t => t.project_id === p.id && t.status !== 'skipped')
                            .map(t => ({
                                id: 't-' + t.id, kind: 'task', task: t, project: p,
                                title: t.title,
                            })),
                    })),
            }));
            const root = { id: 'root', kind: 'root', title: '🌐 Trang trại', children: lanes };
            const nodes = [], links = [];
            let row = 0;
            (function walk(n, depth) {
                n.x = COLX[Math.min(depth, 3)]; n.w = NODEW[Math.min(depth, 3)]; n.depth = depth;
                const kids = collapsed.value.includes(n.id) ? [] : (n.children || []);
                if (!kids.length) { n.y = row * ROWH + 30; row += 1; }
                else { kids.forEach(k => { k.parent = n; links.push({ from: n, to: k }); walk(k, depth + 1); });
                       n.y = (kids[0].y + kids[kids.length - 1].y) / 2; }
                n.count = (n.children || []).length;
                n.collapsedHere = collapsed.value.includes(n.id);
                nodes.push(n);
            })(root, 0);
            if (includeDone.value) {
                const done = projects.value.filter(p => p.stage === 'done');
                if (done.length) {
                    const dn = { id: 'lane-done', kind: 'lane', title: '✅ Đã xong', parent: root,
                                 x: COLX[1], w: NODEW[1], depth: 1,
                                 y: row * ROWH + 30, count: done.length, children: [] };
                    root.children.push(dn); links.push({ from: root, to: dn }); nodes.push(dn);
                }
            }
            return { nodes, links, height: row * ROWH + 70 };
        });

        function toggleCollapse(id) {
            const i = collapsed.value.indexOf(id);
            if (i >= 0) collapsed.value.splice(i, 1); else collapsed.value.push(id);
        }

        // ── Pan / zoom ──
        const view = reactive({ k: 1, tx: 20, ty: 20 });
        const svgEl = ref(null);
        let dragging = null;

        function onWheel(e) {
            e.preventDefault();
            const k2 = Math.min(2.2, Math.max(0.35, view.k * Math.exp(-e.deltaY * 0.0012)));
            const r = svgEl.value.getBoundingClientRect();
            const mx = e.clientX - r.left, my = e.clientY - r.top;
            view.tx = mx - (mx - view.tx) * (k2 / view.k);
            view.ty = my - (my - view.ty) * (k2 / view.k);
            view.k = k2;
        }
        function onDown(e) {
            if (e.target.closest('g.plan-node')) return;    // node click ≠ pan
            dragging = { x: e.clientX, y: e.clientY, tx: view.tx, ty: view.ty };
        }
        function onMove(e) {
            if (!dragging) return;
            view.tx = dragging.tx + (e.clientX - dragging.x);
            view.ty = dragging.ty + (e.clientY - dragging.y);
        }
        function onUp() { dragging = null; }
        function zoom(f) { view.k = Math.min(2.2, Math.max(0.35, view.k * f)); }
        function fit() {
            const el = svgEl.value; if (!el) return;
            const w = el.clientWidth || 1000;
            const contentW = COLX[3] + NODEW[3] + 40;
            view.k = Math.min(1.1, w / contentW);
            view.tx = 10; view.ty = 10;
        }

        // ── Node click ──
        function nodeClick(n) {
            if (n.kind === 'root' || n.kind === 'lane') { toggleCollapse(n.id); return; }
            if (n.kind === 'task') { openDetail(n.project); return; }
            openDetail(n.project);
        }

        // ── Modal dự án (giữ nguyên mô hình 134) ──
        const showDetail = ref(false);
        const detail = ref(null);
        const pForm = reactive({ title: '', category: 'other', stage: 'idea', lane: 'later',
                                 next_action: '', waiting_on: '', notes: '', track_rollout: false });
        const saving = ref(false);
        const taskForm = reactive({ title: '', due: '', hw: false });
        const addingTask = ref(false);

        function openDetail(p) {
            detail.value = p;
            Object.assign(pForm, {
                title: p.title, category: p.category, stage: p.stage, lane: p.lane,
                next_action: p.next_action || '', waiting_on: p.waiting_on || '',
                notes: p.notes || '', track_rollout: !!p.track_rollout,
            });
            taskForm.title = ''; taskForm.due = ''; taskForm.hw = false;
            showDetail.value = true;
        }
        async function saveDetail() {
            saving.value = true;
            try {
                await API.plans.updateProject(detail.value.id, { ...pForm });
                showDetail.value = false;
                showToast('Đã lưu dự án', 'success');
                await load();
            } catch (e) { showToast(e.message, 'error'); }
            saving.value = false;
        }

        async function addTask() {
            if (!taskForm.title.trim()) return;
            addingTask.value = true;
            try {
                await API.plans.createTask({
                    project_id: detail.value.id, title: taskForm.title.trim(),
                    due_date: taskForm.due || null, hw_work: taskForm.hw,
                    hw_step: taskForm.hw ? null : undefined });
                taskForm.title = ''; taskForm.due = ''; taskForm.hw = false;
                await load();
            } catch (e) { showToast(e.message, 'error'); }
            addingTask.value = false;
        }
        async function toggleTask(t) {
            try {
                await API.plans.updateTask(t.id, { status: t.status === 'open' ? 'done' : 'open' });
                await load();
            } catch (e) { showToast(e.message, 'error'); }
        }
        async function advanceTask(t) {
            try { await API.plans.advanceTask(t.id); await load(); showToast('Đã đẩy mốc', 'success'); }
            catch (e) { showToast(e.message, 'error'); }
        }
        async function delTask(t) {
            try { await API.plans.deleteTask(t.id); await load(); }
            catch (e) { showToast(e.message, 'error'); }
        }
        const hwIndex = s => s ? HW_STEPS.indexOf(s) : -1;

        async function toggleRollout(barnId) {
            const rows = rollout.value.filter(r => r.project_id === detail.value.id && r.barn_id === barnId);
            const applied = !(rows.length && rows[0].applied);
            try {
                await API.plans.setRollout(detail.value.id, barnId, { applied });
                await load();
                detail.value = projects.value.find(p => p.id === detail.value.id) || detail.value;
            } catch (e) { showToast(e.message, 'error'); }
        }
        const isApplied = pid => barnId => {
            const row = rollout.value.find(r => r.project_id === pid && r.barn_id === barnId);
            return !!(row && row.applied);
        };

        // ── Dự án mới / xóa / xong ──
        const showNew = ref(false);
        const nForm = reactive({ title: '', category: 'hardware', lane: 'now',
                                 next_action: '', track_rollout: false });
        async function createProject() {
            if (!nForm.title.trim()) return;
            saving.value = true;
            try {
                await API.plans.createProject({ ...nForm, title: nForm.title.trim(),
                    next_action: nForm.next_action.trim() || null });
                showNew.value = false;
                Object.assign(nForm, { title: '', category: 'hardware', lane: 'now',
                                       next_action: '', track_rollout: false });
                showToast('Đã thêm dự án', 'success');
                await load();
            } catch (e) { showToast(e.message, 'error'); }
            saving.value = false;
        }
        const confirmDel = ref(null);
        function askDelete(p) { confirmDel.value = p; }
        async function doDelete() {
            try {
                await API.plans.deleteProject(confirmDel.value.id);
                confirmDel.value = null; showDetail.value = false;
                showToast('Đã xóa dự án', 'success');
                await load();
            } catch (e) { showToast(e.message, 'error'); }
        }
        async function setDone(p) {
            try {
                await API.plans.updateProject(p.id, { stage: 'done' });
                showDetail.value = false;
                showToast('Đánh dấu hoàn thành 🎉', 'success');
                await load();
            } catch (e) { showToast(e.message, 'error'); }
        }

        function onDocUp() { onUp(); }
        onMounted(() => {
            load().then(() => Vue.nextTick(fit));
            window.addEventListener('pointerup', onDocUp);
        });
        onBeforeUnmount(() => window.removeEventListener('pointerup', onDocUp));

        const tasksOf = pid => tasks.value.filter(t => t.project_id === pid);

        return {
            loading, refreshing, summary, includeDone, tree, view, svgEl,
            collapsed, toggleCollapse, nodeClick, onWheel, onDown, onMove, onUp,
            zoom, fit, projState, taskState, STATE_FILL, STATE_LINE,
            stageOf, catLabel, catIcon: c => CAT_ICON[c] || '📦',
            fmtDue, isOverdue, clip, hwIndex, HW_STEPS, HW_LABELS,
            tasksOf, load,
            showDetail, detail, pForm, saving, openDetail, saveDetail,
            taskForm, addTask, addingTask, toggleTask, advanceTask, delTask,
            toggleRollout, isApplied, barns, rollout,
            showNew, nForm, createProject, confirmDel, askDelete, doDelete, setDone,
        };
    },

    template: `
<div class="cf-container">
    <div class="cf-header-bar">
        <div class="cf-header-left">
            <div class="cf-header-icon" style="background:#0891b2">🗓️</div>
            <div>
                <h1 class="cf-h1">Kế hoạch</h1>
                <p class="cf-subtitle">Sơ đồ công việc trang trại — bấm vào node để xem &amp; cập nhật</p>
            </div>
        </div>
        <div class="cf-header-right flex items-center gap-1">
            <button class="btn btn-ghost btn-sm" @click="zoom(0.8)" title="Thu nhỏ">−</button>
            <button class="btn btn-ghost btn-sm" @click="fit" title="Vừa khung">{{ refreshing ? '⏳' : '⟲' }}</button>
            <button class="btn btn-ghost btn-sm" @click="zoom(1.25)" title="Phóng to">+</button>
            <button class="btn btn-primary btn-sm" @click="showNew = true">+ Dự án</button>
        </div>
    </div>

    <!-- Tổng hợp + chú giải -->
    <div v-if="!loading" class="flex flex-wrap gap-2 mb-2 text-xs items-center">
        <span class="badge" :class="summary.overdue ? 'badge-red' : 'badge-gray'">⚠ {{ summary.overdue }} quá hạn</span>
        <span class="badge" :class="summary.waiting ? 'badge-purple' : 'badge-gray'">⏳ {{ summary.waiting }} chờ quyết</span>
        <span class="badge badge-gray">{{ summary.active }} dự án đang mở</span>
        <label class="form-checkbox ml-auto">
            <input type="checkbox" v-model="includeDone" @change="load"> Hiện đã xong
        </label>
    </div>
    <div v-if="!loading" class="flex flex-wrap gap-3 mb-2 text-xs text-gray-500">
        <span><span style="display:inline-block;width:10px;height:10px;border-radius:3px;background:#dcfce7;border:1px solid #16a34a"></span> xong</span>
        <span><span style="display:inline-block;width:10px;height:10px;border-radius:3px;background:#fef3c7;border:1px solid #d97706"></span> đang làm</span>
        <span><span style="display:inline-block;width:10px;height:10px;border-radius:3px;background:#fee2e2;border:1px solid #dc2626"></span> chờ / quá hạn</span>
        <span><span style="display:inline-block;width:10px;height:10px;border-radius:3px;background:#f3f4f6;border:1px solid #9ca3af"></span> chưa bắt đầu</span>
        <span class="hidden sm:inline">Việc 🔧: ● mốc đã qua ◐ đang làm ○ chưa — dây chuyền Mua VL→Thi công→Flash→Lắp→Nghiệm</span>
    </div>

    <div v-if="loading" class="card animate-pulse" style="height:300px"></div>

    <!-- MINDMAP -->
    <div v-else class="card" style="padding:0;overflow:hidden">
        <svg ref="svgEl" :height="Math.max(420, tree.height * view.k)" width="100%"
             style="display:block;touch-action:none;cursor:grab"
             @wheel="onWheel" @pointerdown="onDown" @pointermove="onMove" @pointerup="onUp">
            <g :transform="'translate(' + view.tx + ',' + view.ty + ') scale(' + view.k + ')'">
                <!-- cạnh -->
                <path v-for="(l, i) in tree.links" :key="'e'+i"
                      :d="'M' + (l.from.x + l.from.w) + ',' + l.from.y +
                          ' C' + (l.from.x + l.from.w + 30) + ',' + l.from.y +
                          ' ' + (l.to.x - 30) + ',' + l.to.y +
                          ' ' + l.to.x + ',' + l.to.y"
                      fill="none"
                      :stroke="l.to.kind === 'task' ? STATE_LINE[taskState(l.to.task)]
                              : (l.to.kind === 'project' ? STATE_LINE[projState(l.to.project)] : '#cbd5e1')"
                      :stroke-width="l.to.kind === 'project' ? 2 : 1.4"
                      :stroke-dasharray="l.to.collapsedHere || (l.to.kind === 'project' && l.to.project.waiting_on) ? '4 3' : ''"
                      :opacity="l.to.kind === 'task' && l.to.task.status === 'done' ? 0.4 : 0.8" />
                <!-- node -->
                <g v-for="n in tree.nodes" :key="n.id" class="plan-node"
                   :transform="'translate(' + n.x + ',' + (n.y - 16) + ')'"
                   style="cursor:pointer" @click.stop="nodeClick(n)">
                    <title v-if="n.kind === 'task' && n.task.notes">{{ n.task.notes }}</title>
                    <title v-else-if="n.kind === 'project' && n.project.next_action">→ {{ n.project.next_action }}</title>
                    <rect :width="n.w" height="32" rx="8"
                          :fill="n.kind === 'root' ? '#ccfbf1' : n.kind === 'lane' ? '#ffffff'
                                  : n.kind === 'project' ? STATE_FILL[projState(n.project)]
                                  : STATE_FILL[taskState(n.task)]"
                          :stroke="n.kind === 'root' ? '#0891b2' : n.kind === 'lane' ? '#94a3b8'
                                  : n.kind === 'project' ? STATE_LINE[projState(n.project)]
                                  : STATE_LINE[taskState(n.task)]"
                          stroke-width="1.3"/>
                    <text x="9" y="20" font-size="12.5"
                          :font-weight="n.kind === 'root' || n.kind === 'lane' ? 700 : 500"
                          :fill="n.kind === 'task' && n.task.status === 'done' ? '#9ca3af' : '#111827'">
                        <tspan v-if="n.kind === 'task'" :fill="n.task.hw_work ? '#d97706' : '#9ca3af'">{{ n.task.hw_work ? '🔧' : (n.task.status === 'done' ? '✔' : '○') }}</tspan><tspan>{{ n.collapsedHere ? '▸ ' : '' }}{{ n.kind === 'lane' ? n.title + ' (' + n.count + ')' : n.kind === 'root' ? n.title : clip(n.title, n.kind === 'task' ? 26 : 24) }}</tspan><tspan v-if="n.kind === 'project'" fill="#6b7280" font-size="10.5">  {{ n.project.rollout_applied ? n.project.rollout_applied + '/' + n.project.rollout_total + '🏠 ' : '' }}{{ n.project.open_tasks || n.count ? n.project.done_tasks + '/' + (n.project.done_tasks + n.project.open_tasks) + '✔' : '' }}</tspan><tspan v-else-if="n.kind === 'task' && n.task.due_date" :fill="taskState(n.task) === 'waiting' ? '#dc2626' : '#9ca3af'" font-size="10.5">  {{ fmtDue(n.task.due_date) }}</tspan>
                    </text>
                    <!-- chuỗi mốc HW dưới node việc -->
                    <g v-if="n.kind === 'task' && n.task.hw_work" :transform="'translate(9,30)'">
                        <circle v-for="(s, si) in HW_STEPS" :key="s"
                                :cx="si * 14" cy="4" r="3.6"
                                :fill="si < hwIndex(n.task.hw_step) ? '#16a34a'
                                      : si === hwIndex(n.task.hw_step) ? '#d97706' : '#e5e7eb'"
                                :stroke="si === hwIndex(n.task.hw_step) ? '#92400e' : 'none'"
                                :stroke-width="1.5"/>
                    </g>
                </g>
            </g>
        </svg>
    </div>

    <!-- ===== Modal chi tiết dự án ===== -->
    <teleport to="body">
        <div v-if="showDetail && detail" class="cf-modal-overlay" @click.self="showDetail = false">
            <div class="cf-modal-box" style="max-width: 38rem;">
                <div class="cf-modal-header">
                    <div class="cf-modal-header-left">
                        <div class="cf-modal-header-icon">{{ catIcon(pForm.category) }}</div>
                        <h3 class="cf-modal-title">{{ detail.title }}</h3>
                    </div>
                    <button @click="showDetail = false" class="cf-modal-close-btn">✕</button>
                </div>
                <div class="cf-modal-body">
                    <div class="form-group">
                        <label class="form-label">Tên <span class="req">*</span></label>
                        <input v-model="pForm.title" type="text" class="form-input">
                    </div>
                    <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
                        <div class="form-group">
                            <label class="form-label">Nhóm</label>
                            <select v-model="pForm.category" class="form-input">
                                <option value="hardware">Thiết bị/Cứng</option>
                                <option value="software">Phần mềm/TĐH</option>
                                <option value="husbandry">Quy trình</option>
                                <option value="finance">Tài chính/Kho</option>
                                <option value="other">Khác</option>
                            </select>
                        </div>
                        <div class="form-group">
                            <label class="form-label">Giai đoạn</label>
                            <select v-model="pForm.stage" class="form-input">
                                <option value="idea">Ý tưởng</option>
                                <option value="design">Thiết kế</option>
                                <option value="prototype">Nguyên mẫu</option>
                                <option value="pilot">Pilot</option>
                                <option value="rollout">Triển khai</option>
                                <option value="paused">Tạm dừng</option>
                                <option value="done">Xong</option>
                            </select>
                        </div>
                        <div class="form-group">
                            <label class="form-label">Nhánh cây</label>
                            <select v-model="pForm.lane" class="form-input">
                                <option value="now">🔥 Bây giờ</option>
                                <option value="next">📍 Kế tiếp</option>
                                <option value="later">🌙 Sau này</option>
                            </select>
                        </div>
                    </div>
                    <div class="form-group">
                        <label class="form-label">Bước kế tiếp</label>
                        <input v-model="pForm.next_action" type="text" class="form-input"
                               placeholder="1 hành động nhỏ nhất tiếp theo">
                    </div>
                    <div class="form-group">
                        <label class="form-label">Đang chờ gì (blocker)</label>
                        <input v-model="pForm.waiting_on" type="text" class="form-input"
                               placeholder="Trống = không chờ gì">
                    </div>
                    <label class="form-checkbox text-sm">
                        <input type="checkbox" v-model="pForm.track_rollout">
                        Theo dõi áp dụng từng trại (ma trận rollout)
                    </label>

                    <!-- Việc + dây chuyền HW -->
                    <div class="mt-4">
                        <div class="text-sm font-semibold mb-2">Việc ({{ tasksOf(detail.id).length }})</div>
                        <div v-for="t in tasksOf(detail.id)" :key="t.id"
                             class="border rounded-lg p-2 mb-2"
                             :class="t.status !== 'open' ? 'opacity-60' : ''">
                            <div class="flex items-center gap-2 text-sm">
                                <input type="checkbox" class="form-checkbox" :checked="t.status === 'done'"
                                       @change="toggleTask(t)">
                                <span :class="t.status !== 'open' ? 'line-through text-gray-400' : 'font-medium'">
                                    {{ t.title }}</span>
                                <span v-if="t.due_date && t.status === 'open'"
                                      class="badge text-xs"
                                      :class="isOverdue(t.due_date) ? 'badge-red' : 'badge-gray'">
                                    {{ fmtDue(t.due_date) }}</span>
                                <button class="btn btn-ghost btn-xs ml-auto text-red-500"
                                        title="Xóa việc" @click="delTask(t)">✕</button>
                            </div>
                            <!-- hướng dẫn việc (migration 137) -->
                            <div v-if="t.notes" class="text-xs text-gray-500 mt-1 pl-6"
                                 style="white-space: pre-wrap">{{ t.notes }}</div>
                            <!-- dây chuyền mốc -->
                            <div v-if="t.hw_work" class="flex items-center gap-1 mt-1.5 flex-wrap">
                                <span v-for="(s, si) in HW_STEPS" :key="s" class="text-xs px-1.5 py-0.5 rounded"
                                      :class="si < hwIndex(t.hw_step) ? 'bg-green-100 text-green-700'
                                              : si === hwIndex(t.hw_step) ? 'bg-yellow-100 text-yellow-700 font-semibold'
                                              : 'bg-gray-100 text-gray-400'">
                                    {{ HW_LABELS[s] }}</span>
                                <button v-if="t.status === 'open'" class="btn btn-secondary btn-xs ml-auto"
                                        @click="advanceTask(t)">
                                    {{ hwIndex(t.hw_step) === 4 ? '✔ Nghiệm thu xong' : 'Xong bước này →' }}</button>
                            </div>
                        </div>
                        <div class="flex gap-2 mt-2 flex-wrap">
                            <input v-model="taskForm.title" type="text" class="form-input flex-1"
                                   placeholder="+ Việc mới..." @keyup.enter="addTask" style="min-width:10rem">
                            <input v-model="taskForm.due" type="date" class="form-input" style="width:9.5rem">
                            <label class="form-checkbox text-sm flex items-center gap-1">
                                <input type="checkbox" v-model="taskForm.hw"> 🔧 tự thi công
                            </label>
                            <button class="btn btn-secondary btn-sm" :disabled="addingTask"
                                    @click="addTask">{{ addingTask ? '...' : 'Thêm' }}</button>
                        </div>
                    </div>

                    <!-- Ma trận trại -->
                    <div v-if="pForm.track_rollout" class="mt-4">
                        <div class="text-sm font-semibold mb-2">Đã áp dụng trại nào</div>
                        <div class="grid grid-cols-2 gap-1">
                            <label v-for="b in barns" :key="b.id"
                                   class="flex items-center gap-2 text-sm p-1 rounded hover:bg-gray-50">
                                <input type="checkbox" class="form-checkbox"
                                       :checked="isApplied(detail.id)(b.id)"
                                       @change="toggleRollout(b.id)">
                                {{ b.name }}
                            </label>
                        </div>
                    </div>

                    <div class="form-group mt-4">
                        <label class="form-label">Ghi chú</label>
                        <textarea v-model="pForm.notes" class="form-input" rows="3"></textarea>
                    </div>
                </div>
                <div class="cf-modal-footer">
                    <button class="btn btn-ghost btn-sm text-red-500 mr-auto"
                            @click="askDelete(detail)">Xóa</button>
                    <button v-if="detail.stage !== 'done'" class="btn btn-secondary btn-sm"
                            @click="setDone(detail)">✔ Xong</button>
                    <button class="btn btn-secondary" @click="showDetail = false">Đóng</button>
                    <button class="btn btn-primary" :disabled="saving" @click="saveDetail">
                        {{ saving ? 'Đang lưu...' : 'Lưu' }}</button>
                </div>
            </div>
        </div>
    </teleport>

    <!-- ===== Modal dự án mới ===== -->
    <teleport to="body">
        <div v-if="showNew" class="cf-modal-overlay" @click.self="showNew = false">
            <div class="cf-modal-box" style="max-width: 28rem;">
                <div class="cf-modal-header">
                    <div class="cf-modal-header-left">
                        <div class="cf-modal-header-icon">➕</div>
                        <h3 class="cf-modal-title">Dự án mới</h3>
                    </div>
                    <button @click="showNew = false" class="cf-modal-close-btn">✕</button>
                </div>
                <div class="cf-modal-body">
                    <div class="form-group">
                        <label class="form-label">Tên <span class="req">*</span></label>
                        <input v-model="nForm.title" type="text" class="form-input"
                               placeholder="VD: Quạt thông gió trại 9" @keyup.enter="createProject">
                    </div>
                    <div class="grid grid-cols-2 gap-3">
                        <div class="form-group">
                            <label class="form-label">Nhóm</label>
                            <select v-model="nForm.category" class="form-input">
                                <option value="hardware">Thiết bị/Cứng</option>
                                <option value="software">Phần mềm/TĐH</option>
                                <option value="husbandry">Quy trình</option>
                                <option value="finance">Tài chính/Kho</option>
                                <option value="other">Khác</option>
                            </select>
                        </div>
                        <div class="form-group">
                            <label class="form-label">Nhánh</label>
                            <select v-model="nForm.lane" class="form-input">
                                <option value="now">🔥 Bây giờ</option>
                                <option value="next">📍 Kế tiếp</option>
                                <option value="later">🌙 Sau này</option>
                            </select>
                        </div>
                    </div>
                    <div class="form-group">
                        <label class="form-label">Bước kế tiếp</label>
                        <input v-model="nForm.next_action" type="text" class="form-input">
                    </div>
                    <label class="form-checkbox text-sm">
                        <input type="checkbox" v-model="nForm.track_rollout">
                        Theo dõi áp dụng từng trại
                    </label>
                </div>
                <div class="cf-modal-footer">
                    <button class="btn btn-secondary" @click="showNew = false">Hủy</button>
                    <button class="btn btn-primary" :disabled="saving" @click="createProject">
                        {{ saving ? 'Đang lưu...' : 'Tạo' }}</button>
                </div>
            </div>
        </div>
    </teleport>

    <!-- Xác nhận xóa -->
    <teleport to="body">
        <div v-if="confirmDel" class="cf-modal-overlay" @click.self="confirmDel = null">
            <div class="cf-modal-box" style="max-width: 24rem;">
                <div class="cf-modal-header">
                    <h3 class="cf-modal-title">Xóa dự án?</h3>
                </div>
                <div class="cf-modal-body text-sm">
                    "{{ confirmDel.title }}" và toàn bộ việc + rollout sẽ bị xóa.
                </div>
                <div class="cf-modal-footer">
                    <button class="btn btn-secondary" @click="confirmDel = null">Hủy</button>
                    <button class="btn btn-danger" @click="doDelete">Xóa</button>
                </div>
            </div>
        </div>
    </teleport>
</div>`
};
