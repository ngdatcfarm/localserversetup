/**
 * Admin — Thuốc (dải đo mức dùng).
 *
 * log_medication là pure log — ghi thuốc KHÔNG trừ kho (đầu vào vẫn thuộc sổ
 * tay). Trang này trả lời "đàn nào đang dùng gì, bao nhiêu, từ hôm nào",
 * đặt cạnh dải thụt ăn của Tiêu thụ: kháng sinh + thụt cùng ngày = câu chuyện.
 *
 * Cẩn thận số liệu (bất khả kiểm có chủ ý của tên tự do):
 *  - "Axit hữu cơ" ≠ "Acid hữu cơ" — alias chưa map thì vẫn 2 dòng
 *  - tổng chỉ có nghĩa TRONG cùng thuốc × unit (g/ml/liều lẫn lộn)
 */
const { ref, computed, onMounted } = Vue;

const TYPE_LABEL = {
    medicine: 'thuốc', antibiotic: 'KS', probiotic: 'men',
    vaccine: 'vac-xin', vitamin: 'vitamin',
};
const TYPE_BADGE = {
    antibiotic: 'badge-red', medicine: 'badge-blue', vaccine: 'badge-yellow',
    probiotic: 'badge-gray', vitamin: 'badge-gray',
};

export default {
    setup() {
        const data = ref(null);
        const loading = ref(true);
        const refreshing = ref(false);
        const error = ref('');
        const days = ref(Number(localStorage.getItem('cfarm_admin_med_days') || 14));

        async function load() {
            refreshing.value = true;
            error.value = '';
            try {
                data.value = await API.admin.medications(days.value);
            } catch (e) {
                error.value = e.message;
                if (data.value === null) data.value = { cycles: [] };
            } finally {
                refreshing.value = false;
                loading.value = false;
            }
        }

        function setDays(d) {
            days.value = d;
            localStorage.setItem('cfarm_admin_med_days', String(d));
            load();
        }

        const cycles = computed(() => {
            const dd = data.value;
            if (!dd) return [];
            // đàn đang KS lên đầu, rồi đến đàn có dùng thuốc, rồi đàn sạch
            return [...(dd.cycles || [])].sort((a, b) =>
                (b.antibiotic_active ? 2 : b.entries ? 1 : 0) -
                (a.antibiotic_active ? 2 : a.entries ? 1 : 0));
        });

        const kpi = computed(() => {
            const cs = cycles.value;
            return {
                total: cs.length,
                abActive: cs.filter(c => c.antibiotic_active).length,
                using: cs.filter(c => c.entries > 0).length,
                entries: cs.reduce((s, c) => s + c.entries, 0),
            };
        });

        const open = ref({});
        function toggle(cid) { open.value = { ...open.value, [cid]: !open.value[cid] }; }

        function fmtQty(n) { return n >= 100 ? Math.round(n) : Math.round(n * 10) / 10; }

        onMounted(load);

        return { data, loading, refreshing, error, days, setDays, load, cycles, kpi,
                 open, toggle, fmtQty, TYPE_LABEL, TYPE_BADGE, fmtNum };
    },
    template: `
<div class="page">
  <div class="page-header">
    <h2 class="page-title">💊 Admin · Thuốc</h2>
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
    💊 Ghi thuốc là <b>pure log</b> — không trừ kho (đầu vào thuộc sổ tay, y như cám).
    Trang này đo <b>mức dùng</b>: đàn nào đang kháng sinh, thuốc gì, tổng theo thuốc × đơn vị.
    Lưu ý: tên chưa qua alias sẽ tách thành 2 dòng (VD "Axit" vs "Acid").
  </div>

  <!-- First load: skeleton -->
  <div v-if="loading" class="kpi-grid mb-6">
    <div v-for="i in 4" :key="i" class="cf-stat-card animate-pulse">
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
        <span class="cf-stat-label">Đang kháng sinh</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.abActive ? 'val-rose' : ''">{{ kpi.abActive }}</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Có dùng thuốc {{ days }} ngày</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val val-blue">{{ kpi.using }}</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Dòng ghi</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val">{{ kpi.entries }}</span></div>
      </div>
    </div>

    <div v-if="!cycles.length" class="empty-state">
      <div class="icon">💊</div><p>Không có đàn đang nuôi</p>
    </div>

    <div v-for="c in cycles" :key="c.cycle_id" class="card mb-4">
      <div class="flex items-center justify-between flex-wrap gap-2 cursor-pointer" @click="toggle(c.cycle_id)">
        <div class="flex items-center gap-2">
          <span :style="{ width:'8px', height:'8px', borderRadius:'50%', display:'inline-block',
                         background: c.antibiotic_active ? '#dc2626' : c.entries ? '#3b82f6' : '#cbd5e1' }"></span>
          <span class="font-semibold text-primary">{{ c.name }}</span>
          <span class="text-xs text-gray-400">{{ c.barn_id }}</span>
          <span v-if="c.antibiotic_active" class="badge badge-red">đang KS</span>
        </div>
        <div class="text-xs text-gray-500 flex items-center gap-3">
          <span>{{ c.entries }} dòng · {{ c.days_used }} ngày dùng</span>
          <span v-if="c.antibiotic_days" style="color:#dc2626">{{ c.antibiotic_days }} ngày KS</span>
          <span v-if="c.last_med_date">cuối: {{ c.last_med_date.slice(5) }}</span>
          <span style="color:#94a3b8">{{ open[c.cycle_id] ? '▲' : '▼' }}</span>
        </div>
      </div>

      <div v-if="c.entries" class="mt-3 overflow-x-auto">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Thuốc</th><th>Loại</th><th class="text-right">Tổng {{ days }} ngày</th>
            <th class="text-right">Số ngày</th><th>Cách dùng</th><th class="text-right">Dùng cuối</th>
          </tr></thead>
          <tbody>
            <tr v-for="(d, i) in c.drugs" :key="i">
              <td>{{ d.drug }}</td>
              <td>
                <span v-for="t in d.med_types" :key="t" class="badge mr-1" :class="TYPE_BADGE[t] || 'badge-gray'">
                  {{ TYPE_LABEL[t] || t }}</span>
              </td>
              <td class="text-right" style="white-space:nowrap">
                <b>{{ fmtQty(d.total) }}</b> <span class="text-xs text-gray-400">{{ d.unit }}</span></td>
              <td class="text-right">{{ d.days }}</td>
              <td class="text-xs text-gray-500">{{ d.methods.join(', ') || '—' }}</td>
              <td class="text-right text-xs text-gray-500">{{ d.last_date.slice(5) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- Timeline ngày × thuốc (thu gọn — bấm thẻ để mở) -->
      <div v-if="open[c.cycle_id] && c.daily.length" class="mt-3">
        <div class="text-xs font-medium text-gray-500 mb-2">Diễn biến theo ngày</div>
        <div v-for="day in c.daily" :key="day.date"
             class="flex gap-2 py-1.5 text-xs" style="border-bottom:1px solid #f1f5f9">
          <span class="text-gray-400 whitespace-nowrap" style="width:52px">{{ day.date.slice(5) }}</span>
          <span class="flex-1 flex flex-wrap gap-1">
            <span v-for="(e, i) in day.entries" :key="i" class="badge"
                  :class="TYPE_BADGE[e.type] || 'badge-gray'"
                  :title="(e.method || '?') + ' · ' + (e.shift || '')">
              {{ e.drug }} {{ fmtQty(e.qty) }}{{ e.unit }}</span>
          </span>
        </div>
      </div>
      <div v-else-if="c.entries" class="mt-2 text-xs text-gray-400">
        Bấm vào thẻ để xem diễn biến từng ngày
      </div>
      <div v-else class="mt-2 text-xs text-gray-400">Không có dòng ghi thuốc nào trong cửa sổ</div>
    </div>
  </template>
</div>`,
};
