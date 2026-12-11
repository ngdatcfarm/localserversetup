/**
 * Admin — Tiêu thụ (dải đo đầu ra).
 *
 * Đây là nơi bất thường THẬT sống: kho vật lý do sổ tay giữ (đầu vào),
 * app chỉ ghi tiêu thụ — nên tín hiệu đàn nằm ở đây, không phải Gương kho.
 * Quy tắc vàng (phát hiện 24/10): ngày KHÔNG ghi ≠ ngày không ăn
 * ⇒ "đứt ghi" là cờ KỶ LUẬT GHI, tách riêng khỏi "thụt ăn" (cờ đàn).
 */
const { ref, computed, onMounted } = Vue;

const FLAG_INFO = {
    'no_feed_records': { label: 'Chưa ghi cám trong cửa sổ', badge: 'badge-yellow' },
    'feed_gaps':       { label: 'Đứt ghi', badge: 'badge-yellow' },
    'feed_drop_days':  { label: 'Ngày thụt ăn', badge: 'badge-red' },
    'no_water_data':   { label: 'Chưa có dữ liệu nước', badge: 'badge-gray' },
};
const FLAG_ORDER = ['feed_drop_days', 'no_feed_records', 'feed_gaps', 'no_water_data'];

export default {
    setup() {
        const data = ref(null);
        const loading = ref(true);
        const refreshing = ref(false);
        const error = ref('');
        const days = ref(Number(localStorage.getItem('cfarm_admin_cons_days') || 14));

        async function load() {
            refreshing.value = true;
            error.value = '';
            try {
                data.value = await API.admin.consumption(days.value);
            } catch (e) {
                error.value = e.message;
                if (data.value === null) data.value = { cycles: [], thresholds: {} };
            } finally {
                refreshing.value = false;
                loading.value = false;
            }
        }

        function setDays(d) {
            days.value = d;
            localStorage.setItem('cfarm_admin_cons_days', String(d));
            load();
        }

        // Đàn có cờ thật (thụt/nhảy) nổi lên đầu; cờ kỷ luật ghi sau; sạch cuối
        const cycles = computed(() => {
            const dd = data.value;
            if (!dd) return [];
            return [...(dd.cycles || [])].sort((a, b) => rank(a) - rank(b));
        });
        function rank(c) {
            if (c.flags.includes('feed_drop_days')) return 0;
            if (c.flags.includes('no_feed_records')) return 1;
            if (c.flags.includes('feed_gaps')) return 2;
            return 3;
        }

        const kpi = computed(() => {
            const cs = cycles.value;
            const cost = cs.reduce((s, c) => s + ((c.feed_cost && c.feed_cost.cost) || 0), 0);
            return {
                total: cs.length,
                withDrop: cs.filter(c => c.flags.includes('feed_drop_days')).length,
                withGaps: cs.filter(c => c.flags.includes('feed_gaps')).length,
                noFeed: cs.filter(c => c.flags.includes('no_feed_records')).length,
                cost,
                hasCost: cs.some(c => c.feed_cost && c.feed_cost.cost !== null),
            };
        });

        // 💰 cám ước tính — VND chỉ là ước tính gắn nhãn nguồn (rule của ledger)
        const COST_SRC = { manual: 'form', txn: 'import', catalog: 'catalog', default: 'mặc định' };
        function feedCostTitle(c) {
            const fc = c.feed_cost;
            if (!fc) return '';
            const parts = [];
            if (fc.sources && fc.sources.length) {
                parts.push('Nguồn giá: ' + fc.sources.map(s => COST_SRC[s] || s).join(', '));
            }
            if (fc.unpriced_kg) parts.push(fc.unpriced_kg + ' kg chưa giá');
            if (fc.cost === null) parts.push('chưa suy được giá');
            return parts.join(' · ');
        }

        function flagLabel(f) { return FLAG_INFO[f] ? FLAG_INFO[f].label : f; }
        function flagBadge(f) { return FLAG_INFO[f] ? FLAG_INFO[f].badge : 'badge-gray'; }
        function sortedFlags(c) {
            return [...c.flags].sort((a, b) => FLAG_ORDER.indexOf(a) - FLAG_ORDER.indexOf(b));
        }

        // ── SVG bar chart: g/con/ngày theo ngày cửa sổ ──
        const CHART_H = 64, BAR_W = 16, GAP = 3;
        function chartGeom(c) {
            const n = c.series.length || 1;
            return { w: n * (BAR_W + GAP) + 4, h: CHART_H + 14, max: Math.max(1, ...c.series.map(s => s.g_per_bird || 0)) };
        }
        function barX(c, i) { return 2 + i * (BAR_W + GAP); }
        function barRect(c, s) {
            const g = chartGeom(c);
            const h = Math.max(2, Math.round((s.g_per_bird / g.max) * CHART_H));
            return { x: barX(c, c.series.indexOf(s)), y: g.h - 12 - h, w: BAR_W, h };
        }
        function barColor(s) {
            if (s.flag === 'drop') return '#dc2626';
            if (s.flag === 'spike') return '#d97706';
            return '#3b82f6';
        }
        function barTitle(c, s) {
            const parts = [`ngày ${s.day_age} (${s.date})`];
            if (s.g_per_bird !== null) {
                parts.push(`${fmtNum(s.g_per_bird, 1)} g/con`);
                parts.push(`${fmtNum(s.feed_kg, 1)} kg / ${fmtNum(s.birds)} con`);
                if (s.water_l !== null) parts.push(`nước ${fmtNum(s.water_l, 1)} L`);
                if (s.flag) parts.push(s.flag === 'drop' ? '⚠ thụt so với 7 ngày nền' : '⚠ nhảy bất thường');
            } else {
                parts.push('không ghi cám');
            }
            return parts.join(' · ');
        }
        function hasWater(c) { return c.water_days > 0; }

        onMounted(load);

        return { data, loading, refreshing, error, days, setDays, load, cycles, kpi,
                 flagLabel, flagBadge, sortedFlags, chartGeom, barRect, barX, barColor, barTitle,
                 hasWater, feedCostTitle, fmtNum };
    },
    template: `
<div class="page">
  <div class="page-header">
    <h2 class="page-title">📉 Admin · Tiêu thụ</h2>
    <div class="flex items-center gap-2">
      <div class="flex gap-1">
        <button v-for="d in [7, 14, 30, 60, 120]" :key="d" @click="setDays(d)"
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
    📖 Đàn ăn bao nhiêu g/con/ngày là <b>số đo thật duy nhất</b> app nắm về kho vật lý.
    Cờ đỏ = đàn ăn thụt (so trung bình {{ data && data.thresholds ? data.thresholds.drop_ratio * 100 : 70 }}% nền 7 ngày
    {{ data && data.thresholds ? '(nền ' + data.thresholds.baseline_days + ' ngày có ghi)' : '' }}).
    Cờ vàng = <b>kỷ luật ghi sổ</b>: ngày trống chưa chắc đàn không ăn — ghi thiếu.
  </div>

  <!-- First load: skeleton -->
  <div v-if="loading" class="kpi-grid mb-6">
    <div v-for="i in 5" :key="i" class="cf-stat-card animate-pulse">
      <div class="h-3 bg-gray-200 rounded w-20 mb-2"></div>
      <div class="h-6 bg-gray-200 rounded w-12"></div>
    </div>
  </div>

  <template v-else-if="data">
    <div class="kpi-grid mb-6">
      <div class="cf-stat-card">
        <span class="cf-stat-label">Đàn đang nuôi</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val">{{ kpi.total }}</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Có ngày thụt ăn</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.withDrop ? 'val-rose' : ''">{{ kpi.withDrop }}</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Đứt ghi cám</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.withGaps ? 'val-amber' : ''">{{ kpi.withGaps }}</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Chưa ghi gì {{ days }} ngày</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.noFeed ? 'val-amber' : ''">{{ kpi.noFeed }}</span>
        </div>
      </div>
      <div class="cf-stat-card" title="Tiền cám ước tính lúc hiển thị — giá sản phẩm → catalog cám → mặc định (rule của ledger)">
        <span class="cf-stat-label">Tiền cám ước tính *</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.hasCost ? 'val-emerald' : ''">{{ kpi.hasCost ? '≈' + fmtNum(kpi.cost) + ' đ' : '—' }}</span>
        </div>
      </div>
    </div>

    <div v-if="!cycles.length" class="empty-state">
      <div class="icon">🐔</div><p>Không có đàn đang nuôi (cycle active có ngày bắt đầu)</p>
    </div>

    <div v-for="c in cycles" :key="c.cycle_id" class="card mb-4">
      <div class="flex items-center justify-between flex-wrap gap-2 mb-2">
        <div>
          <span class="font-semibold text-primary">{{ c.name }}</span>
          <span class="text-xs text-gray-400 ml-2">{{ c.barn_id }} · ngày tuổi {{ c.day_age }} ·
            {{ fmtNum(c.birds) }} con (suy từ sổ chết/xuất)</span>
        </div>
        <div>
          <span v-for="f in sortedFlags(c)" :key="f" class="badge mr-1" :class="flagBadge(f)">
            {{ flagLabel(f) }}<template v-if="f === 'feed_gaps'"> {{ c.missing_days }} ngày</template><template v-if="f === 'feed_drop_days'"> {{ c.drop_days }}</template>
          </span>
          <span v-if="!c.flags.length" class="badge badge-green">ổn</span>
        </div>
      </div>

      <div class="flex gap-4 text-xs text-gray-500 mb-3 flex-wrap">
        <span>TB <b style="color:#0f172a">{{ c.avg_g_per_bird === null ? '—' : fmtNum(c.avg_g_per_bird, 1) }}</b> g/con/ngày</span>
        <span>Ghi {{ c.recorded_days }}/{{ c.series.length }} ngày</span>
        <span>Nước: <b :style="hasWater(c) ? 'color:#0f172a' : 'color:#94a3b8'">{{ hasWater(c) ? c.water_days + ' ngày' : 'chưa có' }}</b></span>
        <span v-if="c.feed_cost && c.feed_cost.cost !== null" style="color:#047857"
              :title="feedCostTitle(c)">💰 cám ~{{ fmtNum(c.feed_cost.cost) }} đ</span>
        <span v-else-if="c.feed_cost" style="color:#94a3b8"
              :title="feedCostTitle(c)">💰 cám chưa giá</span>
      </div>

      <!-- g/con/ngày theo ngày; gạch rỗng = ngày không ghi -->
      <div v-if="c.series.length" style="overflow-x:auto">
        <svg :width="chartGeom(c).w" :height="chartGeom(c).h" style="display:block">
          <template v-for="(s, i) in c.series" :key="s.date">
            <rect v-if="s.g_per_bird !== null"
                  :x="barRect(c, s).x" :y="barRect(c, s).y" :width="barRect(c, s).w" :height="barRect(c, s).h"
                  rx="2" :fill="barColor(s)" :title="barTitle(c, s)"></rect>
            <rect v-else :x="barX(c, i) + 5" :y="chartGeom(c).h - 16" width="6" height="4"
                  rx="1" fill="none" stroke="#cbd5e1" stroke-width="1" :title="barTitle(c, s)"></rect>
          </template>
          <line x1="0" :y1="chartGeom(c).h - 11" :x2="chartGeom(c).w" :y2="chartGeom(c).h - 11"
                stroke="#e2e8f0" stroke-width="1"></line>
        </svg>
        <div class="text-xs text-gray-400 mt-1">
          {{ c.series[0].date }} → {{ c.series[c.series.length - 1].date }} ·
          cao nhất {{ fmtNum(Math.max(...c.series.map(s => s.g_per_bird || 0)), 0) }} g/con ·
          <span style="color:#dc2626">■</span> thụt
          <span style="color:#d97706">■</span> nhảy
          <span style="color:#3b82f6">■</span> bình thường
          <span style="color:#cbd5e1">▫</span> không ghi
        </div>
      </div>
      <div v-else class="text-xs text-gray-400">Chưa có ngày nào trong cửa sổ</div>

      <div v-if="c.missing_dates && c.missing_dates.length" class="text-xs text-gray-400 mt-2">
        Ngày đứt ghi: <span v-for="d in c.missing_dates" :key="d" class="mr-1" style="color:#b45309">{{ d.slice(5) }}</span>
      </div>
    </div>
  </template>
</div>`,
};
