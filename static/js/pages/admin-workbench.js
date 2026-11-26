/**
 * Admin — Query workbench (read-only).
 *
 * Thay dần ~100 script _diag_*.py vứt đi: mọi câu nhìn dữ liệu lặp lại
 * lưu được thành saved view (bảng admin_saved_views) + xuất CSV.
 *
 * An toàn thật nằm ở backend (SELECT-only guard + READ ONLY transaction +
 * statement_timeout 15s, src/server/routes/admin.py) — UI chỉ nhắc, không quyết.
 */
const { ref, computed, onMounted } = Vue;

const PAGE_ROWS = 500;

export default {
    setup() {
        const sql = ref(localStorage.getItem('cfarm_admin_sql') ||
            "SELECT b.name AS chuong, c.code AS dot, c.current_count AS consong\nFROM cycles c JOIN barns b ON b.id = c.barn_id\nWHERE c.status = 'active'\nORDER BY b.name");
        const result = ref(null);
        const running = ref(false);
        const error = ref('');
        const shownRows = ref(PAGE_ROWS);

        const views = ref([]);
        const loadingViews = ref(true);

        // Save-view modal
        const saveOpen = ref(false);
        const saveName = ref('');
        const saveDesc = ref('');
        const saving = ref(false);
        // Delete confirm (pattern A, ui_style_guide §7.1)
        const confirmDel = ref(null);

        const displayRows = computed(() =>
            result.value ? result.value.rows.slice(0, shownRows.value) : []);

        async function run(query) {
            const q = (query !== undefined ? query : sql.value) || '';
            if (query !== undefined) sql.value = query;
            running.value = true;
            error.value = '';
            result.value = null;
            try {
                result.value = await API.admin.query(q);
                shownRows.value = PAGE_ROWS;
                localStorage.setItem('cfarm_admin_sql', q);
            } catch (e) {
                error.value = e.message;
            } finally {
                running.value = false;
            }
        }

        async function exportCsv() {
            try {
                await API.admin.downloadCsv(sql.value);
                showToast('Đã tải query.csv', 'success');
            } catch (e) {
                showToast('Lỗi xuất CSV: ' + e.message, 'error');
            }
        }

        async function loadViews() {
            try {
                views.value = await API.admin.savedViews();
            } catch (e) {
                views.value = [];
            } finally {
                loadingViews.value = false;
            }
        }

        function openSave() {
            if (!sql.value.trim()) { showToast('Chưa có câu truy vấn để lưu', 'error'); return; }
            saveName.value = '';
            saveDesc.value = '';
            saveOpen.value = true;
        }

        async function doSave() {
            saving.value = true;
            try {
                await API.admin.createView({
                    name: saveName.value.trim(),
                    description: saveDesc.value.trim() || null,
                    sql: sql.value,
                });
                saveOpen.value = false;
                showToast('Đã lưu view', 'success');
                loadViews();
            } catch (e) {
                showToast('Lỗi: ' + e.message, 'error');
            } finally {
                saving.value = false;
            }
        }

        async function doDelete() {
            const v = confirmDel.value;
            confirmDel.value = null;
            try {
                await API.admin.deleteView(v.id);
                showToast('Đã xóa ' + v.name, 'success');
                loadViews();
            } catch (e) {
                showToast('Lỗi xóa: ' + e.message, 'error');
            }
        }

        function onKey(e) {
            if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); run(); }
        }

        onMounted(loadViews);

        return {
            sql, result, running, error, shownRows, displayRows, PAGE_ROWS,
            views, loadingViews, run, exportCsv, loadViews,
            saveOpen, saveName, saveDesc, saving, openSave, doSave,
            confirmDel, doDelete, onKey, fmtNum,
        };
    },
    template: `
<div class="page">
  <div class="page-header">
    <h2 class="page-title">🔎 Admin · Workbench dữ liệu</h2>
    <div class="flex gap-1">
      <button @click="openSave" class="btn btn-secondary btn-sm">💾 Lưu truy vấn</button>
      <button @click="exportCsv" class="btn btn-secondary btn-sm"
              :disabled="!result">⬇️ CSV</button>
      <button @click="run()" class="btn btn-primary btn-sm" :disabled="running">
        <span v-if="running" class="animate-spin">⏳</span><span v-else>▶</span> Chạy
      </button>
    </div>
  </div>

  <p class="text-xs text-gray-500 mb-3">
    Chỉ đọc (SELECT / WITH) — một câu, giới hạn 5.000 dòng, timeout 15 giây. Ctrl+Enter để chạy.
  </p>

  <textarea v-model="sql" @keydown="onKey" rows="7" spellcheck="false"
            class="form-input w-full mb-3" style="font-family:ui-monospace,Consolas,monospace;font-size:0.8125rem"></textarea>

  <div v-if="error" class="mb-4 p-3 rounded-lg text-sm flex items-center justify-between"
       style="background:#fef2f2;color:#b91c1c;border:1px solid #fecaca">
    <span style="white-space:pre-wrap">⚠️ {{ error }}</span>
    <button @click="run()" class="btn btn-sm btn-ghost">Thử lại</button>
  </div>

  <!-- Result status bar -->
  <div v-if="result" class="text-xs text-gray-500 mb-2">
    {{ fmtNum(result.row_count) }} dòng · {{ result.elapsed_ms }} ms
    <span v-if="result.truncated" style="color:#d97706">
      — đã cắt ở 5.000 dòng, thêm WHERE/LIMIT hẹp hơn</span>
  </div>

  <!-- Result table -->
  <div v-if="running" style="text-align:center;padding:2rem"><div class="cf-spinner"></div></div>
  <div v-else-if="result && !result.columns.length" class="empty-state">
    <div class="icon">📭</div><p>Query trả về 0 dòng</p>
  </div>
  <div v-else-if="result" class="card">
    <div class="overflow-x-auto" style="max-height:60vh">
      <table class="cf-inv-stock-table">
        <thead><tr>
          <th v-for="c in result.columns" :key="c" class="whitespace-nowrap">{{ c }}</th>
        </tr></thead>
        <tbody>
          <tr v-for="(r, i) in displayRows" :key="i">
            <td v-for="(v, j) in r" :key="j" class="whitespace-nowrap"
                style="max-width:24rem;overflow:hidden;text-overflow:ellipsis">
              <span v-if="v === null" class="text-gray-400">NULL</span>
              <span v-else>{{ v }}</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="result.rows.length > displayRows.length" class="mt-3 text-center">
      <button @click="shownRows += PAGE_ROWS" class="btn btn-secondary btn-sm">
        Hiện thêm (đang {{ displayRows.length }}/{{ result.rows.length }})
      </button>
    </div>
  </div>

  <!-- Saved views -->
  <div class="card mt-6">
    <h3 class="font-semibold text-primary mb-4">Truy vấn đã lưu ({{ views.length }})</h3>
    <div v-if="loadingViews" class="empty-state"><div class="cf-spinner"></div></div>
    <div v-else-if="!views.length" class="empty-state">
      <div class="icon">🗂️</div>
      <p>Chưa lưu truy vấn nào — viết câu SQL ở trên rồi bấm 💾 Lưu</p>
    </div>
    <div v-else class="overflow-x-auto">
      <table class="cf-inv-stock-table">
        <thead><tr><th>Tên</th><th>Mô tả</th><th class="whitespace-nowrap">SQL</th><th></th></tr></thead>
        <tbody>
          <tr v-for="v in views" :key="v.id">
            <td class="whitespace-nowrap"><b>{{ v.name }}</b></td>
            <td class="text-xs text-gray-500">{{ v.description || '—' }}</td>
            <td class="text-xs text-gray-400" style="max-width:20rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
                :title="v.sql">{{ v.sql }}</td>
            <td>
              <div class="flex gap-1 justify-end">
                <button @click="run(v.sql)" class="btn btn-ghost btn-xs" title="Chạy">▶</button>
                <button @click="confirmDel = v" class="btn btn-ghost btn-xs" title="Xóa"
                        style="color:#dc2626">🗑</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>

  <!-- Save modal -->
  <teleport to="body">
    <div v-if="saveOpen" class="cf-modal-overlay" @click.self="saveOpen = false">
      <div class="cf-modal-box" style="max-width:28rem">
        <div class="cf-modal-header">
          <div class="cf-modal-header-left">
            <div class="cf-modal-header-icon">💾</div>
            <h3 class="cf-modal-title">Lưu truy vấn</h3>
          </div>
          <button @click="saveOpen = false" class="cf-modal-close-btn">✕</button>
        </div>
        <div class="cf-modal-body">
          <div class="form-group">
            <label class="form-label">Tên <span class="req">*</span></label>
            <input v-model="saveName" class="form-input" type="text" maxlength="100"
                   placeholder="vd: Cám ăn theo đàn 7 ngày">
          </div>
          <div class="form-group">
            <label class="form-label">Mô tả</label>
            <input v-model="saveDesc" class="form-input" type="text" placeholder="ngắn gọn, tùy chọn">
          </div>
        </div>
        <div class="cf-modal-footer">
          <button @click="saveOpen = false" class="btn btn-secondary">Hủy</button>
          <button @click="doSave" class="btn btn-primary" :disabled="saving || !saveName.trim()">
            {{ saving ? 'Đang lưu...' : 'Lưu' }}</button>
        </div>
      </div>
    </div>
  </teleport>

  <!-- Delete confirm -->
  <teleport to="body">
    <div v-if="confirmDel" class="cf-modal-overlay" @click.self="confirmDel = null">
      <div class="cf-modal-box" style="max-width:24rem">
        <div class="cf-modal-header">
          <h3 class="cf-modal-title">Xóa truy vấn đã lưu?</h3>
          <button @click="confirmDel = null" class="cf-modal-close-btn">✕</button>
        </div>
        <div class="cf-modal-body">
          <p><b>{{ confirmDel.name }}</b></p>
          <p class="text-xs text-gray-500 mt-1" style="word-break:break-all">{{ confirmDel.sql }}</p>
        </div>
        <div class="cf-modal-footer">
          <button @click="confirmDel = null" class="btn btn-secondary">Hủy</button>
          <button @click="doDelete" class="btn btn-danger">Xóa</button>
        </div>
      </div>
    </div>
  </teleport>
</div>`,
};
