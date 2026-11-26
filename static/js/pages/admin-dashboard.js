/**
 * Admin — Tổng quan (dashboard quản lý).
 *
 * Một màn hình trả lời: "hôm nay có gì đáng lo?" — gộp tín hiệu từ 3 trang
 * drill-down (Tiêu thụ / Gương kho / Workbench) qua API sẵn có, không
 * backend riêng. Mỗi khối link xuống trang chi tiết tương ứng.
 *
 * Phân màu theo vai (quyết định sổ-kép 26/11):
 *  ĐỎ    = bất thường ĐÀN (thụt ăn)     → Tiêu thụ
 *  VÀNG  = kỷ luật ghi sổ (đứt ghi)     → Tiêu thụ
 *  XÁM   = lệch gương kho (thiết kế)    → Gương kho
 */
const { ref, computed, onMounted } = Vue;

// Đồng bộ cửa sổ ngày với 2 trang con qua cùng key localStorage
const CONS_KEY = 'cfarm_admin_cons_days';
const WH_KEY = 'cfarm_admin_days';

export default {
    setup() {
        const cons = ref(null);      // /api/admin/consumption
        const meds = ref(null);      // /api/admin/medications
        const wh = ref(null);        // /api/admin/warehouse-overview
        const views = ref([]);       // /api/admin/saved-views
        const loading = ref(true);
        const refreshing = ref(false);
        const error = ref('');

        async function load() {
            refreshing.value = true;
            error.value = '';
            const cd = Number(localStorage.getItem(CONS_KEY) || 14);
            const wd = Number(localStorage.getItem(WH_KEY) || 7);
            try {
                const [c, m, w, v] = await Promise.all([
                    API.admin.consumption(cd),
                    API.admin.medications(cd),
                    API.admin.warehouseOverview(wd),
                    API.admin.savedViews().catch(() => []),   // phụ — không chặn trang
                ]);
                cons.value = c;
                meds.value = m;
                wh.value = w;
                views.value = Array.isArray(v) ? v : (v.views || []);
            } catch (e) {
                error.value = e.message;
            } finally {
                refreshing.value = false;
                loading.value = false;
            }
        }

        const consDays = computed(() => (cons.value ? cons.value.window.days : 14));
        const whDays = computed(() => (wh.value ? wh.value.window.days : 7));

        // Xếp hạng đàn: đỏ → vàng gaps → vàng chưa ghi → sạch
        const flocks = computed(() => {
            if (!cons.value) return [];
            return [...cons.value.cycles].sort((a, b) => rank(a) - rank(b));
        });
        function rank(c) {
            if (c.flags.includes('feed_drop_days')) return 0;
            if (c.flags.includes('feed_gaps')) return 1;
            if (c.flags.includes('no_feed_records')) return 2;
            return 3;
        }
        function dotColor(c) {
            const r = rank(c);
            return r === 0 ? '#dc2626' : r === 3 ? '#16a34a' : '#d97706';
        }
        function flockNote(c) {
            if (c.flags.includes('feed_drop_days')) return `${c.drop_days} ngày thụt ăn`;
            if (c.flags.includes('feed_gaps')) return `đứt ghi ${c.missing_days}/${c.series.length} ngày`;
            if (c.flags.includes('no_feed_records')) return `chưa ghi cám ${consDays.value} ngày`;
            return `đều (${c.recorded_days}/${c.series.length} ngày ghi)`;
        }

        // Đàn × thuốc: tên thuốc dùng trong 3 ngày cuối cửa sổ
        const medFlocks = computed(() => {
            if (!meds.value) return [];
            const end = new Date(meds.value.window.to + 'T00:00:00');
            const cutoff = new Date(end); cutoff.setDate(cutoff.getDate() - 2);
            const iso = cutoff.toISOString().slice(0, 10);
            return meds.value.cycles
                .filter(c => c.entries > 0)
                .map(c => ({
                    ...c,
                    recent: c.drugs.filter(d => d.last_date >= iso),
                    recentAb: c.drugs.filter(d => d.last_date >= iso && d.med_types.includes('antibiotic')),
                }))
                .sort((a, b) => (b.antibiotic_active ? 1 : 0) - (a.antibiotic_active ? 1 : 0));
        });

        const kpi = computed(() => {
            const cs = flocks.value;
            const rows = wh.value ? (wh.value.rows || []) : [];
            return {
                abActive: meds.value ? meds.value.cycles.filter(c => c.antibiotic_active).length : 0,
                drop: cs.filter(c => c.flags.includes('feed_drop_days')).length,
                gaps: cs.filter(c => c.flags.includes('feed_gaps') || c.flags.includes('no_feed_records')).length,
                orphans: wh.value ? (wh.value.orphan_barns || []).length : 0,
                grayNotes: rows.filter(r => r.flags && r.flags.length).length
                    + (wh.value ? (wh.value.barn_flows || []).filter(b => b.flags && b.flags.length).length : 0),
                coverage: wh.value ? wh.value.feed_product_coverage_pct : null,
            };
        });

        onMounted(load);

        return { cons, meds, medFlocks, wh, views, loading, refreshing, error, load, flocks, dotColor,
                 flockNote, kpi, consDays, whDays, fmtNum, fmtDate: d => d ? new Date(d + 'T00:00:00').toLocaleDateString('vi-VN') : '—' };
    },
    template: `
<div class="page">
  <div class="page-header">
    <h2 class="page-title">🛠️ Admin · Tổng quan</h2>
    <button @click="load" class="btn btn-ghost btn-sm" :disabled="refreshing" title="Làm mới">
      <span v-if="refreshing" class="animate-spin">↻</span><span v-else>↻</span>
    </button>
  </div>

  <div v-if="error" class="mb-4 p-3 rounded-lg text-sm flex items-center justify-between"
       style="background:#fef2f2;color:#b91c1c;border:1px solid #fecaca">
    <span>⚠️ {{ error }}</span>
    <button @click="load" class="btn btn-sm btn-ghost">Thử lại</button>
  </div>

  <!-- First load: skeleton -->
  <div v-if="loading" class="kpi-grid mb-6">
    <div v-for="i in 5" :key="i" class="cf-stat-card animate-pulse">
      <div class="h-3 bg-gray-200 rounded w-20 mb-2"></div>
      <div class="h-6 bg-gray-200 rounded w-12"></div>
    </div>
  </div>

  <template v-else-if="cons && wh">
    <!-- KPI strip -->
    <div class="kpi-grid mb-6">
      <div class="cf-stat-card">
        <span class="cf-stat-label">Đàn thụt ăn</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.drop ? 'val-rose' : ''">{{ kpi.drop }}</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Đàn đang kháng sinh</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.abActive ? 'val-rose' : ''">{{ kpi.abActive }}</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Đứt ghi cám</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.gaps ? 'val-amber' : ''">{{ kpi.gaps }}</span>
          <span class="cf-stat-unit">/{{ flocks.length }} đàn</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Chuồng mồ côi kho</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.orphans ? 'val-amber' : ''">{{ kpi.orphans }}</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Dòng lệch sổ</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" style="color:#64748b">{{ kpi.grayNotes }}</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Ánh xạ cám→kho</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.coverage ? 'val-blue' : 'val-amber'">
            {{ kpi.coverage === null ? '—' : fmtNum(kpi.coverage, 0) }}</span>
          <span class="cf-stat-unit">%</span>
        </div>
      </div>
    </div>

    <!-- Flocks: real anomalies live here -->
    <div class="card mb-4">
      <div class="flex items-center justify-between mb-3">
        <h3 class="font-semibold text-primary">Đàn đang nuôi · tiêu thụ {{ consDays }} ngày</h3>
        <a href="#/admin/consumption" class="text-xs" style="color:#2563eb">chi tiết →</a>
      </div>
      <div v-for="c in flocks" :key="c.cycle_id"
           class="flex items-center justify-between py-2 text-sm"
           style="border-bottom:1px solid #f1f5f9">
        <div class="flex items-center gap-2">
          <span :style="{ width:'8px', height:'8px', borderRadius:'50%', background: dotColor(c), display:'inline-block' }"></span>
          <span class="font-medium">{{ c.name }}</span>
          <span class="text-xs text-gray-400">{{ c.barn_id }} · ngày tuổi {{ c.day_age }}</span>
        </div>
        <div class="flex items-center gap-3 text-xs">
          <span class="text-gray-500">{{ flockNote(c) }}</span>
          <span style="color:#0f172a;font-weight:600">
            {{ c.avg_g_per_bird === null ? '—' : fmtNum(c.avg_g_per_bird, 1) + ' g/con' }}</span>
        </div>
      </div>
    </div>

    <!-- Medications: what the flocks are on right now -->
    <div v-if="meds" class="card mb-4">
      <div class="flex items-center justify-between mb-3">
        <h3 class="font-semibold text-primary">Thuốc đang dùng · {{ consDays }} ngày</h3>
        <a href="#/admin/medications" class="text-xs" style="color:#2563eb">chi tiết →</a>
      </div>
      <div v-if="!medFlocks.length" class="text-sm text-gray-500">
        Không đàn nào có dòng ghi thuốc trong cửa sổ.
      </div>
      <div v-for="c in medFlocks" :key="c.cycle_id"
           class="flex items-center justify-between py-2 text-sm flex-wrap gap-2"
           style="border-bottom:1px solid #f1f5f9">
        <div class="flex items-center gap-2">
          <span :style="{ width:'8px', height:'8px', borderRadius:'50%', display:'inline-block',
                         background: c.antibiotic_active ? '#dc2626' : '#3b82f6' }"></span>
          <span class="font-medium">{{ c.name }}</span>
          <span v-if="c.antibiotic_active" class="badge badge-red">đang KS</span>
        </div>
        <div class="text-xs text-gray-500 flex flex-wrap gap-1 items-center">
          <span v-for="d in c.recent" :key="d.drug + d.unit" class="badge"
                :class="d.med_types.includes('antibiotic') ? 'badge-red' : 'badge-blue'">
            {{ d.drug }} {{ Math.round(d.total) }}{{ d.unit }}</span>
          <span v-if="!c.recent.length" class="text-gray-400">ngừng {{ (c.last_med_date || '').slice(5) }}</span>
        </div>
      </div>
    </div>

    <!-- Warehouse mirror summary -->
    <div class="card mb-4">
      <div class="flex items-center justify-between mb-3">
        <h3 class="font-semibold text-primary">Gương kho · đối chiếu {{ whDays }} ngày</h3>
        <a href="#/admin/warehouse" class="text-xs" style="color:#2563eb">chi tiết →</a>
      </div>
      <div v-if="!wh.orphan_barns.length && !kpi.grayNotes" class="text-sm text-gray-500">
        Sổ app khớp gương — không ghi chú lệch.
      </div>
      <div v-if="wh.orphan_barns.length" class="mb-2 p-3 rounded-lg text-sm" style="background:#fef3c7;color:#92400e">
        <div v-for="o in wh.orphan_barns" :key="o.barn_id">
          ⚠️ <b>{{ o.barn_id }}</b>: đã ghi {{ fmtNum(o.feed_logged, 0) }} kg ăn — {{ o.reason }}
        </div>
      </div>
      <div v-if="kpi.grayNotes" class="text-xs text-gray-500">
        {{ kpi.grayNotes }} dòng lệch sổ (xám) — lệch đầu vào là thiết kế của sổ kép,
        xem ngữ cảnh từng dòng ở trang Gương kho.
      </div>
    </div>

    <!-- Workbench -->
    <div class="card">
      <div class="flex items-center justify-between mb-3">
        <h3 class="font-semibold text-primary">Workbench</h3>
        <a href="#/admin/workbench" class="text-xs" style="color:#2563eb">mở →</a>
      </div>
      <div v-if="!views.length" class="text-sm text-gray-500">
        Chưa có view lưu — câu hỏi số liệu lặp lại nên lưu thành view ở Workbench.
      </div>
      <div v-else>
        <div v-for="v in views.slice(0, 5)" :key="v.id" class="py-1.5 text-sm" style="border-bottom:1px solid #f1f5f9">
          <span class="font-medium">{{ v.name }}</span>
          <span v-if="v.description" class="text-xs text-gray-400 ml-2">{{ v.description }}</span>
          <span class="text-xs text-gray-400 float-right">lưu {{ fmtDate((v.updated_at || v.created_at || '').slice(0, 10)) }}</span>
        </div>
      </div>
    </div>
  </template>
</div>`,
};
