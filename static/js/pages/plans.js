/**
 * Trang Kế hoạch — sổ dự án Now/Next/Later + việc + ma trận rollout trại.
 *
 * Thiết kế chốt 2026-12-09: bảng 3 cột (lane) trả lời "làm gì trước", mỗi card
 * hiện BƯỚC KẾ TIẾP + blocker; bấm card → modal chi tiết (sửa, việc, rollout).
 * Chuyển lane bằng nút ◀ ▶ (không kéo thả — mobile-first). Theo docs/ui_style_guide.md.
 */
const { ref, reactive, computed, onMounted } = Vue;

const LANES = ['now', 'next', 'later'];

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

        const STAGES = {
            idea:      { label: 'Ý tưởng',    badge: 'badge-gray' },
            design:    { label: 'Thiết kế',   badge: 'badge-blue' },
            prototype: { label: 'Nguyên mẫu', badge: 'badge-purple' },
            pilot:     { label: 'Pilot',      badge: 'badge-yellow' },
            rollout:   { label: 'Triển khai', badge: 'badge-green' },
            paused:    { label: 'Tạm dừng',   badge: 'badge-gray' },
            done:      { label: 'Xong',       badge: 'badge-green' },
        };
        const CATS = {
            hardware:  'Thiết bị/Cứng',
            software:  'Phần mềm/TĐH',
            husbandry: 'Quy trình',
            finance:   'Tài chính/Kho',
            other:     'Khác',
        };
        const stageOf = s => STAGES[s] || STAGES.idea;
        const catLabel = c => CATS[c] || c;

        function todayLocal() {
            const d = new Date();
            const pad = n => String(n).padStart(2, '0');
            return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
        }
        const fmtDue = iso => iso ? iso.slice(8, 10) + '/' + iso.slice(5, 7) : '';
        const isOverdue = iso => iso && iso < todayLocal();

        const byLane = computed(() => {
            const g = { now: [], next: [], later: [], done: [] };
            for (const p of projects.value) {
                if (p.stage === 'done') g.done.push(p); else g[p.lane].push(p);
            }
            return g;
        });
        const tasksOf = pid => tasks.value.filter(t => t.project_id === pid);
        const rolloutOf = pid => rollout.value.filter(r => r.project_id === pid);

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

        // ── Lane ──
        async function moveLane(p, dir) {
            const i = LANES.indexOf(p.lane) + dir;
            if (i < 0 || i >= LANES.length) return;
            try { await API.plans.updateProject(p.id, { lane: LANES[i] }); await load(); }
            catch (e) { showToast(e.message, 'error'); }
        }

        // ── Modal chi tiết dự án ──
        const showDetail = ref(false);
        const detail = ref(null);          // project đang xem
        const pForm = reactive({ title: '', category: 'other', stage: 'idea', lane: 'later',
                                 next_action: '', waiting_on: '', notes: '', track_rollout: false });
        const saving = ref(false);

        function openDetail(p) {
            detail.value = p;
            Object.assign(pForm, {
                title: p.title, category: p.category, stage: p.stage, lane: p.lane,
                next_action: p.next_action || '', waiting_on: p.waiting_on || '',
                notes: p.notes || '', track_rollout: !!p.track_rollout,
            });
            taskForm.title = ''; taskForm.due = '';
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

        // ── Việc trong modal ──
        const taskForm = reactive({ title: '', due: '' });
        const addingTask = ref(false);

        async function addTask() {
            if (!taskForm.title.trim()) return;
            addingTask.value = true;
            try {
                await API.plans.createTask({
                    project_id: detail.value.id, title: taskForm.title.trim(),
                    due_date: taskForm.due || null });
                taskForm.title = ''; taskForm.due = '';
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
        async function skipTask(t) {
            try { await API.plans.updateTask(t.id, { status: 'skipped' }); await load(); }
            catch (e) { showToast(e.message, 'error'); }
        }
        async function delTask(t) {
            try { await API.plans.deleteTask(t.id); await load(); }
            catch (e) { showToast(e.message, 'error'); }
        }

        // ── Rollout ──
        async function toggleRollout(barnId) {
            const row = rolloutOf(detail.value.id).find(r => r.barn_id === barnId);
            const applied = !(row && row.applied);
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

        // ── Dự án mới / xóa ──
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
        const confirmDel = ref(null);   // project chờ xác nhận xóa
        function askDelete(p) { confirmDel.value = p; }
        async function doDelete() {
            try {
                await API.plans.deleteProject(confirmDel.value.id);
                confirmDel.value = null;
                showDetail.value = false;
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

        onMounted(load);

        return {
            loading, refreshing, projects, summary, byLane, includeDone,
            stageOf, catLabel, fmtDue, isOverdue, tasksOf, rolloutOf, isApplied,
            load, moveLane, openDetail, showDetail, detail, pForm, saving,
            saveDetail, taskForm, addTask, addingTask, toggleTask, skipTask, delTask,
            toggleRollout, barns, showNew, nForm, createProject,
            confirmDel, askDelete, doDelete, setDone,
            LANES,
        };
    },

    template: `
<div class="cf-container">
    <div class="cf-header-bar">
        <div class="cf-header-left">
            <div class="cf-header-icon" style="background:#0891b2">🗓️</div>
            <div>
                <h1 class="cf-h1">Kế hoạch</h1>
                <p class="cf-subtitle">Dự án &amp; việc của trang trại — biết ngay nên làm gì trước</p>
            </div>
        </div>
        <div class="cf-header-right">
            <button class="btn btn-ghost btn-sm" :disabled="refreshing" @click="load"
                    title="Làm mới">{{ refreshing ? '⏳' : '🔄' }}</button>
            <button class="btn btn-primary btn-sm" @click="showNew = true">+ Dự án</button>
        </div>
    </div>

    <!-- Tổng hợp -->
    <div v-if="!loading" class="flex flex-wrap gap-2 mb-4">
        <span class="badge" :class="summary.overdue ? 'badge-red' : 'badge-gray'">
            ⚠ {{ summary.overdue }} việc quá hạn</span>
        <span class="badge" :class="summary.due_today ? 'badge-yellow' : 'badge-gray'">
            📌 {{ summary.due_today }} hôm nay</span>
        <span class="badge" :class="summary.waiting ? 'badge-purple' : 'badge-gray'">
            ⏳ {{ summary.waiting }} đang chờ quyết</span>
        <label class="form-checkbox text-sm text-gray-500 ml-auto">
            <input type="checkbox" v-model="includeDone" @change="load"> Hiện dự án đã xong
        </label>
    </div>

    <!-- Skeleton first load -->
    <div v-if="loading" class="grid grid-cols-1 md:grid-cols-3 gap-3">
        <div v-for="i in 3" :key="i" class="card animate-pulse">
            <div class="h-4 bg-gray-200 rounded w-1/3 mb-3"></div>
            <div class="h-16 bg-gray-200 rounded mb-2"></div>
            <div class="h-16 bg-gray-200 rounded"></div>
        </div>
    </div>

    <!-- Board 3 cột -->
    <div v-else class="grid grid-cols-1 md:grid-cols-3 gap-3">
        <div v-for="lane in LANES" :key="lane">
            <h3 class="text-sm font-semibold uppercase tracking-wide mb-2"
                :class="lane === 'now' ? 'text-red-600' : lane === 'next' ? 'text-yellow-600' : 'text-gray-400'">
                {{ lane === 'now' ? '🔥 Bây giờ' : lane === 'next' ? '📍 Kế tiếp' : '🌙 Sau này' }}
                <span class="text-gray-400 font-normal">({{ byLane[lane].length }})</span>
            </h3>
            <div class="flex flex-col gap-2">
                <div v-if="!byLane[lane].length" class="text-xs text-gray-400 italic p-2">— trống —</div>
                <div v-for="p in byLane[lane]" :key="p.id"
                     class="card p-3 cursor-pointer hover:shadow-md transition-shadow"
                     @click="openDetail(p)">
                    <div class="flex items-start justify-between gap-2">
                        <span class="font-semibold text-sm">{{ p.title }}</span>
                        <span class="badge text-xs" :class="stageOf(p.stage).badge">{{ stageOf(p.stage).label }}</span>
                    </div>
                    <div class="text-xs text-gray-500 mt-0.5">{{ catLabel(p.category) }}</div>
                    <div v-if="p.next_action" class="text-xs mt-2 bg-blue-50 text-blue-700 rounded p-1.5">
                        → {{ p.next_action }}</div>
                    <div v-if="p.waiting_on" class="text-xs mt-1 bg-yellow-50 text-yellow-700 rounded p-1.5">
                        ⏳ chờ: {{ p.waiting_on }}</div>
                    <div class="flex flex-wrap items-center gap-1.5 mt-2 text-xs">
                        <span v-if="p.open_tasks" class="badge"
                              :class="p.overdue_tasks ? 'badge-red' : 'badge-gray'">
                            {{ p.overdue_tasks ? '⚠ ' : '' }}{{ p.open_tasks }} việc</span>
                        <span v-if="p.track_rollout" class="badge badge-blue">
                            🏠 {{ p.rollout_applied }}/{{ p.rollout_total }} trại</span>
                        <span class="ml-auto flex gap-1">
                            <button class="btn btn-ghost btn-xs" :disabled="lane === 'now'"
                                    title="Chuyển sang cột trái"
                                    @click.stop="moveLane(p, -1)">◀</button>
                            <button class="btn btn-ghost btn-xs" :disabled="lane === 'later'"
                                    title="Chuyển sang cột phải"
                                    @click.stop="moveLane(p, 1)">▶</button>
                        </span>
                    </div>
                </div>
            </div>
        </div>

        <!-- Đã xong -->
        <div v-if="includeDone && byLane.done.length" class="md:col-span-3">
            <h3 class="text-sm font-semibold uppercase tracking-wide mb-2 text-green-600">
                ✅ Đã xong ({{ byLane.done.length }})</h3>
            <div class="flex flex-wrap gap-2">
                <div v-for="p in byLane.done" :key="p.id"
                     class="card p-2 text-xs text-gray-400 cursor-pointer" @click="openDetail(p)">
                    {{ p.title }}</div>
            </div>
        </div>
    </div>

    <!-- Modal chi tiết dự án -->
    <teleport to="body">
        <div v-if="showDetail && detail" class="cf-modal-overlay" @click.self="showDetail = false">
            <div class="cf-modal-box" style="max-width: 36rem;">
                <div class="cf-modal-header">
                    <div class="cf-modal-header-left">
                        <div class="cf-modal-header-icon">🗓️</div>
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
                            <label class="form-label">Cột</label>
                            <select v-model="pForm.lane" class="form-input">
                                <option value="now">Bây giờ</option>
                                <option value="next">Kế tiếp</option>
                                <option value="later">Sau này</option>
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

                    <!-- Việc -->
                    <div class="mt-4">
                        <div class="text-sm font-semibold mb-2">Việc ({{ tasksOf(detail.id).length }})</div>
                        <div v-for="t in tasksOf(detail.id)" :key="t.id"
                             class="flex items-center gap-2 py-1.5 border-b border-gray-100 text-sm">
                            <input type="checkbox" class="form-checkbox" :checked="t.status === 'done'"
                                   @change="toggleTask(t)">
                            <span :class="t.status !== 'open' ? 'line-through text-gray-400' : ''">
                                {{ t.title }}
                                <span v-if="t.status === 'skipped'" class="text-xs text-gray-400">(bỏ)</span>
                            </span>
                            <span v-if="t.due_date" class="badge text-xs ml-auto"
                                  :class="t.status === 'open' && isOverdue(t.due_date) ? 'badge-red' : 'badge-gray'">
                                {{ fmtDue(t.due_date) }}</span>
                            <button v-if="t.status === 'open'" class="btn btn-ghost btn-xs" title="Bỏ việc này"
                                    @click="skipTask(t)">⏭</button>
                            <button class="btn btn-ghost btn-xs text-red-500" title="Xóa việc"
                                    @click="delTask(t)">✕</button>
                        </div>
                        <div class="flex gap-2 mt-2">
                            <input v-model="taskForm.title" type="text" class="form-input flex-1"
                                   placeholder="+ Việc mới..." @keyup.enter="addTask">
                            <input v-model="taskForm.due" type="date" class="form-input" style="width:9.5rem">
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

    <!-- Modal dự án mới -->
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
                            <label class="form-label">Cột</label>
                            <select v-model="nForm.lane" class="form-input">
                                <option value="now">Bây giờ</option>
                                <option value="next">Kế tiếp</option>
                                <option value="later">Sau này</option>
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
                    "{{ confirmDel.title }}" và toàn bộ việc + rollout của nó sẽ bị xóa.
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
