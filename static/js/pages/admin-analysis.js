/**
 * Admin · Phân tích đàn — tổng hợp ngày × đàn + so sánh giữa đàn.
 *
 * Thay ~80% script _diag dạng so sánh đàn. Thước chính: sản lượng thật
 * (g/con/ngày, FCR gate cân tươi 7 ngày); VND = ước tính có nhãn.
 * Bẫy đã chốt: ngày đứt ghi ≠ đàn không ăn — trung bình chia CẢ cửa sổ,
 * đứt ghi là cờ riêng (màu vàng kỷ luật ghi sổ, không đỏ bệnh).
 */
const { ref, computed, onMounted } = Vue;

const DAYS_KEY = 'cfarm_admin_an_days';
const CLOSED_KEY = 'cfarm_admin_an_closed';

const FLAG_META = {
    no_snapshots: { label: 'chưa có snapshot', badge: 'badge-gray' },
    before_window: { label: 'đóng trước cửa sổ', badge: 'badge-gray' },
    feed_gaps:    { label: 'đứt ghi cám', badge: 'badge-yellow' },
    no_weights:   { label: 'chưa cân', badge: 'badge-yellow' },
    stale_flock:  { label: 'cân cũ', badge: 'badge-yellow' },
    no_revenue:   { label: 'doanh thu 0', badge: 'badge-gray' },
};

export default {
    setup() {
        const data = ref(null);
        const loading = ref(true);
        const refreshing = ref(false);
        const error = ref('');
        const days = ref(Number(localStorage.getItem(DAYS_KEY) || 60));
        const includeClosed = ref(localStorage.getItem(CLOSED_KEY) !== '0');

        async function load() {
            refreshing.value = true;
            error.value = '';
            try {
                data.value = await API.admin.analysis(days.value, includeClosed.value);
            } catch (e) {
                error.value = e.message;
            } finally {
                refreshing.value = false;
                loading.value = false;
            }
        }
        function setDays(d) {
            days.value = d;
            localStorage.setItem(DAYS_KEY, String(d));
            load();
        }
        function toggleClosed() {
            localStorage.setItem(CLOSED_KEY, includeClosed.value ? '1' : '0');
            load();
        }

        const flocks = computed(() => data.value ? data.value.flocks : []);
        const kpi = computed(() => {
            const fs = flocks.value;
            const withAvg = fs.filter(f => f.avg_g_per_bird_day !== null);
            return {
                n: fs.length,
                avgG: withAvg.length
                    ? Math.round(withAvg.reduce((s, f) => s + f.avg_g_per_bird_day, 0) / withAvg.length)
                    : null,
                gaps: fs.filter(f => f.flags.includes('feed_gaps')).length,
                noWeight: fs.filter(f => f.flags.includes('no_weights') || f.flags.includes('stale_flock')).length,
                fcrs: fs.filter(f => f.fcr !== null).length,
                revenue: fs.reduce((s, f) => s + (f.revenue || 0), 0),
            };
        });

        // series ters: 14 ngày gần nhất, mới → cũ
        function recentSeries(f) {
            return (f.series || []).slice(-14).reverse();
        }
        function flagMeta(k) { return FLAG_META[k] || { label: k, badge: 'badge-gray' }; }
        function flagTitle(f, k) {
            if (k === 'feed_gaps') return `${f.gap_days}/${f.window_days} ngày không có ghi nhận cám`;
            if (k === 'stale_flock') return f.weight_age_days !== null ? `cân gần nhất ${f.weight_age_days} ngày trước` : '';
            if (k === 'no_weights') return 'đàn chưa từng được cân — FCR không tính được';
            return '';
        }
        function statusBadge(f) {
            return f.status === 'active'
                ? { label: 'đang nuôi', badge: 'badge-green' }
                : { label: 'đã đóng', badge: 'badge-gray' };
        }

        onMounted(load);
        return { data, loading, refreshing, error, days, setDays, includeClosed, toggleClosed,
                 load, flocks, kpi, recentSeries, flagMeta, flagTitle, statusBadge, fmtNum };
    },
    template: `
<div>
  <div class="flex items-center justify-between mb-3 flex-wrap gap-2">
    <div class="flex items-center gap-3">
      <div class="flex gap-1">
        <button v-for="d in [30, 60, 120]" :key="d" @click="setDays(d)"
                class="btn btn-sm" :class="days === d ? 'btn-primary' : 'btn-secondary'">{{ d }} ngày</button>
      </div>
      <label class="text-sm flex items-center gap-1.5 cursor-pointer" style="color:#475569">
        <input type="checkbox" v-model="includeClosed" @change="toggleClosed" class="form-checkbox">
        kèm đàn đã đóng
      </label>
    </div>
    <button @click="load" class="btn btn-ghost btn-sm" :disabled="refreshing" title="Làm mới">
      <span v-if="refreshing" class="animate-spin">↻</span><span v-else>↻</span>
    </button>
  </div>

  <div v-if="error" class="mb-4 p-3 rounded-lg text-sm flex items-center justify-between"
       style="background:#fef2f2;color:#b91c1c;border:1px solid #fecaca">
    <span>⚠️ {{ error }}</span>
    <button @click="load" class="btn btn-sm btn-ghost">Thử lại</button>
  </div>

  <div v-if="loading" class="kpi-grid mb-6">
    <div v-for="i in 5" :key="i" class="cf-stat-card animate-pulse">
      <div class="h-3 bg-gray-200 rounded w-20 mb-2"></div>
      <div class="h-6 bg-gray-200 rounded w-12"></div>
    </div>
  </div>

  <template v-else-if="data">
    <div class="mb-4 p-3 rounded-lg text-xs" style="background:#f1f5f9;color:#475569;border:1px solid #e2e8f0">
      📐 Nguồn: snapshot ngày × đàn + sổ chăm sóc. {{ data.note }}.
      FCR chỉ tính khi cân trong {{ data.weight_fresh_days }} ngày.
    </div>

    <div class="kpi-grid mb-6">
      <div class="cf-stat-card">
        <span class="cf-stat-label">Đàn phân tích</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val">{{ kpi.n }}</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Cám TB</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val val-blue">{{ kpi.avgG === null ? '—' : fmtNum(kpi.avgG, 0) }}</span>
          <span class="cf-stat-unit">g/con/ngày</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Đứt ghi cám</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val" :class="kpi.gaps ? 'val-amber' : ''">{{ kpi.gaps }}</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Cân thiếu/cũ</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val" :class="kpi.noWeight ? 'val-amber' : ''">{{ kpi.noWeight }}</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">FCR tính được</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val" :class="kpi.fcrs ? 'val-emerald' : 'val-amber'">{{ kpi.fcrs }}</span><span class="cf-stat-unit">/{{ kpi.n }}</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Doanh thu {{ days }}ng</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val" :class="!kpi.revenue ? 'val-rose' : ''">{{ fmtNum(kpi.revenue) }}</span><span class="cf-stat-unit">đ</span></div>
      </div>
    </div>

    <!-- Bảng so sánh giữa đàn -->
    <div class="card mb-4">
      <h3 class="font-semibold text-primary mb-4">So sánh đàn · {{ days }} ngày</h3>
      <div v-if="!flocks.length" class="empty-state">
        <div class="icon">🐔</div><p>Không đàn nào trong phạm vi — bật "kèm đàn đã đóng" hoặc kiểm tra đợt nuôi</p>
      </div>
      <div v-else class="overflow-x-auto">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Đàn</th><th class="text-right">Cám (kg)</th><th class="text-right">g/con/ngày</th>
            <th class="text-right">Chết</th><th class="text-right">Cân (g)</th><th class="text-right">FCR</th>
            <th class="text-right">Chi phí cám *</th><th class="text-right">Doanh thu</th><th>Cờ</th>
          </tr></thead>
          <tbody>
            <tr v-for="f in flocks" :key="f.cycle_id">
              <td class="whitespace-nowrap">
                <a :href="'#/cycles/' + f.cycle_id" style="color:#2563eb;font-weight:600">{{ f.name }}</a>
                <span class="badge ml-1" :class="statusBadge(f).badge">{{ statusBadge(f).label }}</span>
                <div class="text-xs text-gray-400">{{ f.barn_id }} · {{ fmtNum(f.birds_now, 0) }} con</div>
              </td>
              <td class="text-right">{{ fmtNum(f.feed_kg, 1) }}<span class="text-xs text-gray-400">/{{ f.window_days }}ng</span></td>
              <td class="text-right" :style="f.avg_g_per_bird_day === null ? 'color:#9ca3af' : 'font-weight:600'">
                {{ f.avg_g_per_bird_day === null ? '—' : fmtNum(f.avg_g_per_bird_day, 1) }}</td>
              <td class="text-right">
                <span :style="(f.mortality_pct || 0) > 3 ? 'color:#dc2626;font-weight:600' : ''">
                  {{ f.mortality_pct === null ? '—' : fmtNum(f.mortality_pct, 2) + '%' }}</span>
                <div class="text-xs text-gray-400">{{ f.deaths }} con</div>
              </td>
              <td class="text-right">
                <span v-if="f.latest_weight_g">{{ fmtNum(f.latest_weight_g, 0) }}</span>
                <span v-else class="text-gray-400">chưa cân</span>
                <div v-if="f.weight_age_days !== null" class="text-xs"
                     :style="f.status === 'active' && f.weight_age_days > data.weight_fresh_days ? 'color:#d97706' : 'color:#9ca3af'">
                  {{ f.weight_age_days }}ng trước</div>
              </td>
              <td class="text-right" :style="f.fcr !== null ? 'font-weight:600;color:#047857' : 'color:#9ca3af'">
                {{ f.fcr === null ? '—' : fmtNum(f.fcr, 2) }}</td>
              <td class="text-right">
                <span v-if="f.est_feed_cost === null" class="text-gray-400">chưa giá</span>
                <span v-else>{{ fmtNum(f.est_feed_cost) }} đ<span class="text-xs text-gray-400"> toàn kỳ</span></span>
                <div v-if="f.est_med_cost" class="text-xs text-gray-500">+{{ fmtNum(f.est_med_cost) }} đ thuốc<span v-if="f.med_partial">*</span></div>
              </td>
              <td class="text-right" :style="!f.revenue ? 'color:#9ca3af' : ''">{{ f.revenue ? fmtNum(f.revenue) + ' đ' : '0' }}</td>
              <td>
                <span v-for="k in f.flags" :key="k" class="badge mr-1" :class="flagMeta(k).badge"
                      :title="flagTitle(f, k)">{{ flagMeta(k).label }}</span>
                <span v-if="!f.flags.length" class="text-gray-400">—</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Chuỗi ngày từng đàn (mở rộng trong details) -->
    <div class="card">
      <h3 class="font-semibold text-primary mb-4">Chuỗi ngày × đàn</h3>
      <details v-for="f in flocks" :key="f.cycle_id" class="mb-2" style="border:1px solid #f1f5f9;border-radius:0.5rem">
        <summary class="p-3 text-sm cursor-pointer" style="color:#0f172a;font-weight:600">
          {{ f.name }} · {{ f.series.length }} snapshot
          <span class="text-xs font-normal text-gray-400">
            (nước {{ fmtNum(f.water_l, 0) }} L · nhiệt TB {{ f.temp_avg === null ? '—' : fmtNum(f.temp_avg, 1) + ' °C' }}
            · cân {{ f.weight_points.length }} điểm)</span>
        </summary>
        <div class="px-3 pb-3 overflow-x-auto">
          <div v-if="!f.weight_points.length" class="text-xs text-gray-400 mb-2">Không có điểm cân trong cửa sổ.</div>
          <div v-else class="text-xs mb-2" style="color:#475569">
            ⚖️ <span v-for="w in f.weight_points" :key="w.date" class="mr-2">{{ w.date.slice(5) }}: {{ fmtNum(w.g, 0) }} g</span>
          </div>
          <table class="cf-inv-stock-table" v-if="f.series.length">
            <thead><tr>
              <th>Ngày</th><th class="text-right">Tuổi</th><th class="text-right">Cám kg</th>
              <th class="text-right">Nước L</th><th class="text-right">Chết</th>
              <th class="text-right">Đàn</th><th class="text-right">Nhiệt °C</th>
            </tr></thead>
            <tbody>
              <tr v-for="s in recentSeries(f)" :key="s.date">
                <td class="text-xs whitespace-nowrap">{{ s.date.slice(5) }}</td>
                <td class="text-right text-xs text-gray-400">{{ s.day_age }}</td>
                <td class="text-right" :style="!s.feed_kg ? 'color:#d97706' : ''">
                  {{ s.feed_kg ? fmtNum(s.feed_kg, 1) : '∅' }}</td>
                <td class="text-right">{{ s.water_l === null ? '—' : fmtNum(s.water_l, 0) }}</td>
                <td class="text-right" :style="s.deaths ? 'color:#dc2626' : ''">{{ s.deaths || 0 }}</td>
                <td class="text-right">{{ s.count === null ? '—' : fmtNum(s.count, 0) }}</td>
                <td class="text-right">{{ s.temp === null ? '—' : fmtNum(s.temp, 1) }}</td>
              </tr>
            </tbody>
          </table>
          <div v-else class="text-sm text-gray-500">Không có snapshot trong cửa sổ.</div>
          <a :href="'#/cycles/' + f.cycle_id" class="text-xs" style="color:#2563eb">mở chi tiết đàn →</a>
        </div>
      </details>
    </div>
  </template>
</div>`,
};
