/**
 * Admin — Gương kho (mirror của sổ tay).
 *
 * Kiến trúc hai sổ (operator chốt 26/11): kho VẬT LÝ do sổ tay quản lý —
 * app cố ý không ghi đầu vào, tồn kho trong DB không phải "số thật".
 * Mọi cờ trang này là GHI CHÚ ĐỐI CHIẾU (xám), không phải cảnh báo.
 * Bất thường thật nằm ở trang Tiêu thụ (dải đo đầu ra).
 */
const { ref, computed, onMounted } = Vue;

const FLAG_LABELS = {
    'negative': 'Tồn âm so với sổ app',
    'negative_stock': 'Tồn âm so với sổ app',
    'no_stock_movement': 'Chưa ghi nhập kỳ này',
    'unexpected_drop': 'Xuất > ghi ăn',
    'stock_lt_window_consumption': 'Sổ app < lượng ăn cửa sổ',
    'running_low': 'Sổ app sắp cạn',
};
// Policy 'mirror' (backend ledger_policy): tất cả tham chiếu → xám
const FLAG_BADGE = {
    'negative': 'badge-gray',
    'negative_stock': 'badge-gray',
    'no_stock_movement': 'badge-gray',
    'unexpected_drop': 'badge-gray',
    'stock_lt_window_consumption': 'badge-gray',
    'running_low': 'badge-gray',
};

export default {
    setup() {
        const data = ref(null);
        const loading = ref(true);
        const refreshing = ref(false);
        const error = ref('');
        const days = ref(Number(localStorage.getItem('cfarm_admin_days') || 7));

        async function load() {
            refreshing.value = true;
            error.value = '';
            try {
                data.value = await API.admin.warehouseOverview(days.value);
            } catch (e) {
                error.value = e.message;
                if (data.value === null) data.value = { rows: [], barn_flows: [], orphan_barns: [] };
            } finally {
                refreshing.value = false;
                loading.value = false;
            }
        }

        function setDays(d) {
            days.value = d;
            localStorage.setItem('cfarm_admin_days', String(d));
            load();
        }

        const kpi = computed(() => {
            const dd = data.value;
            if (!dd) return null;
            const rows = dd.rows || [];
            const flagged = rows.filter(r => r.flags && r.flags.length).length;
            const barnFlagged = (dd.barn_flows || []).filter(b => b.flags && b.flags.length).length;
            const feedStock = rows
                .filter(r => r.warehouse_type === 'feed')
                .reduce((s, r) => s + r.quantity, 0);
            const feedLogged = (dd.barn_flows || []).reduce((s, b) => s + b.feed_logged, 0);
            const exportLogged = (dd.barn_flows || []).reduce((s, b) => s + b.export_logged, 0);
            return {
                feedStock: Math.round(feedStock),
                feedLogged: Math.round(feedLogged),
                exportLogged: Math.round(exportLogged),
                flagged: flagged + barnFlagged,
                orphans: (dd.orphan_barns || []).length,
                coverage: dd.feed_product_coverage_pct,
            };
        });

        function flagBadge(f) { return FLAG_BADGE[f] || 'badge-gray'; }
        function flagLabel(f) { return FLAG_LABELS[f] || f; }

        onMounted(load);

        return { data, loading, refreshing, error, days, setDays, load, kpi, flagBadge, flagLabel, fmtNum };
    },
    template: `
<div class="page">
  <div class="page-header">
    <h2 class="page-title">🛠️ Admin · Gương kho</h2>
    <div class="flex items-center gap-2">
      <div class="flex gap-1">
        <button v-for="d in [7, 14, 30]" :key="d" @click="setDays(d)"
                class="btn btn-sm" :class="days === d ? 'btn-primary' : 'btn-secondary'">{{ d }} ngày</button>
      </div>
      <button @click="load" class="btn btn-ghost btn-sm" :disabled="refreshing" title="Làm mới">
        <span v-if="refreshing" class="animate-spin">↻</span><span v-else>↻</span>
      </button>
    </div>
  </div>

  <div v-if="error" class="mb-4 p-3 rounded-lg text-sm flex items-center justify-between"
       style="background:#fef2f2;color:#b91c1c;border:1px solid #fecaca">
    <span>⚠️ {{ error }}</span>
    <button @click="load" class="btn btn-sm btn-ghost">Thử lại</button>
  </div>

  <div class="mb-4 p-3 rounded-lg text-xs" style="background:#f1f5f9;color:#475569;border:1px solid #e2e8f0">
    📖 <b>Kho vật lý do sổ tay quản lý</b> — app chỉ ghi đầu ra tiêu thụ, cố ý không ghi
    đầu vào. Số tồn và các ghi chú xám dưới đây là <b>gương đối chiếu</b>, lệch là thiết kế,
    không phải lỗi. Bất thường đàn nằm ở <a href="#/admin?tab=consumption" style="color:#2563eb">tab Tiêu thụ</a>.
  </div>

  <!-- First load: skeleton -->
  <div v-if="loading" class="kpi-grid mb-6">
    <div v-for="i in 5" :key="i" class="cf-stat-card animate-pulse">
      <div class="h-3 bg-gray-200 rounded w-20 mb-2"></div>
      <div class="h-6 bg-gray-200 rounded w-12"></div>
    </div>
  </div>

  <template v-else-if="data">
    <!-- KPI strip -->
    <div class="kpi-grid mb-6">
      <div class="cf-stat-card">
        <span class="cf-stat-label">Tồn cám</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val">{{ fmtNum(kpi.feedStock) }}</span><span class="cf-stat-unit">kg</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Ghi cho ăn {{ days }} ngày</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val">{{ fmtNum(kpi.feedLogged) }}</span><span class="cf-stat-unit">kg</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Xuất kho {{ days }} ngày</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val">{{ fmtNum(kpi.exportLogged) }}</span><span class="cf-stat-unit">kg</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Dòng lệch sổ</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" style="color:#64748b">{{ kpi.flagged }}</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Ánh xạ cám→kho</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="!kpi.coverage ? 'val-amber' : 'val-blue'">
            {{ kpi.coverage === null ? '—' : fmtNum(kpi.coverage, 1) }}</span>
          <span class="cf-stat-unit">%</span>
        </div>
      </div>
    </div>

    <p v-if="kpi.coverage === 0" class="text-xs text-gray-500 mb-4 -mt-2">
      Chưa có dòng cho ăn nào ánh xạ được sang sản phẩm trong kho (feed_type→product chưa map)
      — cột burn theo sản phẩm dưới đây sẽ bằng 0, dùng bảng đối chiếu barn ở trên.
    </p>

    <!-- Barn-level reconciliation: works WITHOUT product mapping -->
    <div class="card mb-6">
      <h3 class="font-semibold text-primary mb-4">Đối chiếu chuồng × kho ({{ days }} ngày)</h3>
      <div v-if="refreshing && !data.barn_flows.length" class="empty-state"><div class="cf-spinner"></div></div>
      <div v-else-if="!data.barn_flows.length" class="empty-state">
        <div class="icon">📭</div><p>Chưa có ghi nhận cho ăn nào gắn chuồng trong cửa sổ</p>
      </div>
      <div v-else class="overflow-x-auto">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Chuồng</th><th>Kho</th>
            <th class="text-right">Ghi ăn (kg)</th><th class="text-right">Xuất kho (kg)</th>
            <th class="text-right">Tồn cám (kg)</th><th class="text-right">Còn (ngày)</th><th>Cờ</th>
          </tr></thead>
          <tbody>
            <tr v-for="b in data.barn_flows" :key="b.barn_id">
              <td class="text-xs text-gray-400 whitespace-nowrap">{{ b.barn_id }}</td>
              <td>{{ (b.warehouses || []).join(', ') || '—' }}</td>
              <td class="text-right">{{ fmtNum(b.feed_logged, 1) }}</td>
              <td class="text-right" :style="b.feed_logged > 0 && !b.export_logged ? 'color:#dc2626' : ''">
                {{ fmtNum(b.export_logged, 1) }}</td>
              <td class="text-right" :style="b.feed_stock < 0 ? 'color:#dc2626' : ''">{{ fmtNum(b.feed_stock, 1) }}</td>
              <td class="text-right">
                <span v-if="b.days_left === null">—</span>
                <span v-else-if="b.days_left < 5" style="color:#d97706;font-weight:600">{{ fmtNum(b.days_left, 1) }}</span>
                <span v-else>{{ fmtNum(b.days_left, 1) }}</span>
              </td>
              <td>
                <span v-for="f in b.flags" :key="f" class="badge mr-1" :class="flagBadge(f)">{{ flagLabel(f) }}</span>
                <span v-if="!b.flags.length" class="text-gray-400">—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="data.orphan_barns && data.orphan_barns.length" class="mt-3 p-3 rounded-lg" style="background:#fef3c7">
        <div v-for="o in data.orphan_barns" :key="o.barn_id" class="text-sm" style="color:#92400e">
          ⚠️ <b>{{ o.barn_id }}</b>: đã ghi {{ fmtNum(o.feed_logged, 1) }} kg ăn — {{ o.reason }}
        </div>
      </div>
    </div>

    <!-- Product-level rows -->
    <div class="card">
      <h3 class="font-semibold text-primary mb-4">Tồn kho × sản phẩm</h3>
      <div v-if="!data.rows.length" class="empty-state">
        <div class="icon">📦</div><p>Chưa có dòng tồn kho nào</p>
      </div>
      <div v-else class="overflow-x-auto">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Kho</th><th>Sản phẩm</th>
            <th class="text-right">Tồn</th><th class="text-right">Ăn {{ days }}ng</th>
            <th class="text-right">Xuất {{ days }}ng</th><th class="text-right">Nhập {{ days }}ng</th>
            <th class="text-right">Còn (ngày)</th><th>Cập nhật kho</th><th>Cờ</th>
          </tr></thead>
          <tbody>
            <tr v-for="(r, i) in data.rows" :key="i">
              <td class="text-xs text-gray-500 whitespace-nowrap">{{ r.warehouse_name }}</td>
              <td>{{ r.product_name }} <span class="text-xs text-gray-400">{{ r.unit || '' }}</span></td>
              <td class="text-right" :style="r.quantity < 0 ? 'color:#dc2626;font-weight:600' : ''">
                {{ fmtNum(r.quantity, 1) }}</td>
              <td class="text-right">{{ fmtNum(r.feed_logged, 1) }}</td>
              <td class="text-right">{{ fmtNum(r.export_logged, 1) }}</td>
              <td class="text-right">{{ fmtNum(r.import_logged, 1) }}</td>
              <td class="text-right">
                <span v-if="r.days_left === null">—</span>
                <span v-else-if="r.days_left < data.low_supply_days" style="color:#d97706;font-weight:600">{{ fmtNum(r.days_left, 1) }}</span>
                <span v-else>{{ fmtNum(r.days_left, 1) }}</span>
              </td>
              <td class="text-xs text-gray-500 whitespace-nowrap">
                {{ r.stock_updated_at ? new Date(r.stock_updated_at).toLocaleDateString('vi-VN') : '—' }}</td>
              <td>
                <span v-for="f in r.flags" :key="f" class="badge mr-1" :class="flagBadge(f)">{{ flagLabel(f) }}</span>
                <span v-if="!r.flags.length" class="text-gray-400">—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-if="data.unmapped_feed && data.unmapped_feed.quantity > 0"
         class="text-xs text-gray-500 mt-3">
        Chưa ánh xạ: {{ fmtNum(data.unmapped_feed.quantity, 1) }} kg /
        {{ data.unmapped_feed.records }} dòng cho ăn — gán sản phẩm ở trang Thức ăn để trừ được theo sản phẩm.
      </p>
    </div>
  </template>
</div>`,
};
