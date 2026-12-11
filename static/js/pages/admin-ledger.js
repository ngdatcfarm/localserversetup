/**
 * Admin · Kế toán — sổ cái sản lượng × kho × sản phẩm.
 *
 * Thước CHÍNH là kg; VND luôn là ƯỚC TÍNH gắn nhãn nguồn giá (operator 27/11).
 * Form điền giá ngay trong tab (PUT /api/admin/prices — write đầu tiên của
 * admin console, có kiểm soát). Sổ app nghỉ ghi thì đầu kỳ = "không rõ",
 * không phải 0.
 */
const { ref, computed, onMounted } = Vue;

const DAYS_KEY = 'cfarm_admin_ledger_days';
const PRICE_SRC = {
    manual:   { label: 'form', badge: 'badge-green' },
    txn:      { label: 'import', badge: 'badge-blue' },
    catalog:  { label: 'catalog', badge: 'badge-gray' },
    default:  { label: 'mặc định', badge: 'badge-gray' },
};

export default {
    setup() {
        const data = ref(null);
        const loading = ref(true);
        const refreshing = ref(false);
        const error = ref('');
        const days = ref(Number(localStorage.getItem(DAYS_KEY) || 30));

        async function load() {
            refreshing.value = true;
            error.value = '';
            try {
                data.value = await API.admin.ledger(days.value);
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

        // ── Form giá ──
        const priceForm = ref({ product_id: '', price: '', feed_default: '' });
        const saving = ref(false);
        const saveMsg = ref('');

        const productOptions = computed(() => {
            const seen = new Map();
            (data.value?.rows || []).forEach(r => {
                if (!seen.has(r.product_id)) {
                    seen.set(r.product_id, { id: r.product_id, name: r.product_name, unit: r.unit });
                }
            });
            return [...seen.values()];
        });

        async function saveProductPrice() {
            const pid = Number(priceForm.value.product_id);
            const v = Number(priceForm.value.price);
            if (!pid || !(v > 0)) { saveMsg.value = 'Chọn sản phẩm và giá > 0'; return; }
            saving.value = true; saveMsg.value = '';
            try {
                const res = await API.admin.setPrices({ product_id: pid, price_per_unit: v });
                saveMsg.value = res.note || 'Đã lưu giá (nguồn: form)';
                priceForm.value.price = '';
                await load();
            } catch (e) { saveMsg.value = '⚠️ ' + e.message; }
            finally { saving.value = false; }
        }
        async function saveFeedDefault() {
            const v = Number(priceForm.value.feed_default);
            if (!(v > 0)) { saveMsg.value = 'Giá mặc định phải > 0'; return; }
            saving.value = true; saveMsg.value = '';
            try {
                await API.admin.setPrices({ feed_default_price: v });
                saveMsg.value = 'Đã lưu giá cám mặc định ' + fmtNum(v) + ' đ/kg';
                priceForm.value.feed_default = '';
                await load();
            } catch (e) { saveMsg.value = '⚠️ ' + e.message; }
            finally { saving.value = false; }
        }

        const kpi = computed(() => {
            const dd = data.value;
            if (!dd) return null;
            const rows = dd.rows || [];
            const priced = rows.filter(r => r.price_source).length;
            return {
                import: dd.totals.import,
                export: dd.totals.export,
                consumed: dd.totals.consumed_feed,
                unmappedKg: dd.unmapped_feed.kg,
                unmappedN: dd.unmapped_feed.records,
                estCost: dd.totals.est_cost,
                priceCover: rows.length ? Math.round(priced / rows.length * 100) : null,
                noOpening: rows.filter(r => r.opening === null).length,
            };
        });

        function srcBadge(s) { return PRICE_SRC[s] || null; }

        onMounted(load);
        return { data, loading, refreshing, error, days, setDays, load, kpi,
                 priceForm, saving, saveMsg, saveProductPrice, saveFeedDefault,
                 productOptions, srcBadge, fmtNum };
    },
    template: `
<div>
  <div class="flex items-center justify-between mb-3 flex-wrap gap-2">
    <div class="flex gap-1">
      <button v-for="d in [14, 30, 60, 90, 120]" :key="d" @click="setDays(d)"
              class="btn btn-sm" :class="days === d ? 'btn-primary' : 'btn-secondary'">{{ d }} ngày</button>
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
      📐 <b>Sản lượng (kg) là thước chính.</b> Mọi số VND dưới đây là <b>ước tính</b> —
      nguồn giá ghi theo từng dòng. Đầu vào kho thật thuộc sổ tay (kiến trúc hai sổ 26/11).
    </div>

    <div class="kpi-grid mb-6">
      <div class="cf-stat-card">
        <span class="cf-stat-label">Nhập kho {{ days }}ng</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val">{{ fmtNum(kpi.import, 1) }}</span><span class="cf-stat-unit">kg</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Xuất kho {{ days }}ng</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val">{{ fmtNum(kpi.export, 1) }}</span><span class="cf-stat-unit">kg</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Tiêu thụ app</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val val-blue">{{ fmtNum(kpi.consumed, 1) }}</span><span class="cf-stat-unit">kg</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Cám chưa ánh xạ</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.unmappedN ? 'val-amber' : ''">{{ fmtNum(kpi.unmappedKg, 1) }}</span>
          <span class="cf-stat-unit">kg / {{ kpi.unmappedN }} dòng</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Chi phí ước tính *</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val" style="color:#64748b">{{ fmtNum(kpi.estCost) }}</span><span class="cf-stat-unit">đ</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Dòng có giá</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.priceCover === 0 ? 'val-rose' : 'val-blue'">
            {{ kpi.priceCover === null ? '—' : kpi.priceCover }}</span>
          <span class="cf-stat-unit">%</span>
        </div>
      </div>
    </div>

    <!-- Data gaps: những gì số KHÔNG nói lên -->
    <div v-if="data.data_gaps.length" class="card mb-4" style="border-color:#fde68a;background:#fffbeb">
      <h3 class="font-semibold mb-2" style="color:#92400e">⚠️ Khoảng trống dữ liệu</h3>
      <ul class="text-sm space-y-1" style="color:#92400e">
        <li v-for="g in data.data_gaps" :key="g.key">• {{ g.label }}</li>
      </ul>
    </div>

    <!-- Sổ cái -->
    <div class="card mb-4">
      <h3 class="font-semibold text-primary mb-4">Sổ cái sản lượng × kho × sản phẩm</h3>
      <div v-if="!data.rows.length" class="empty-state">
        <div class="icon">📒</div><p>Chưa có dòng tồn kho nào — vào trang Kho để nhập</p>
      </div>
      <div v-else class="overflow-x-auto">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Kho</th><th>Sản phẩm</th>
            <th class="text-right">Đầu kỳ</th><th class="text-right">Nhập</th>
            <th class="text-right">Xuất</th><th class="text-right">Chuyển vào/ra</th>
            <th class="text-right">Tiêu thụ app</th><th class="text-right">Cuối kỳ</th>
            <th class="text-right">Giá *</th><th class="text-right">Chi phí ước *</th>
          </tr></thead>
          <tbody>
            <tr v-for="(r, i) in data.rows" :key="i">
              <td class="text-xs text-gray-500 whitespace-nowrap">{{ r.warehouse_name }}</td>
              <td class="whitespace-nowrap">{{ r.product_name }} <span class="text-xs text-gray-400">{{ r.unit || '' }}</span></td>
              <td class="text-right">
                <span v-if="r.opening === null" class="text-gray-400" title="Chưa chốt sổ — không suy được đầu kỳ">?</span>
                <span v-else :style="r.opening < 0 ? 'color:#dc2626' : ''">{{ fmtNum(r.opening, 1) }}</span>
              </td>
              <td class="text-right">{{ fmtNum(r.import_qty, 1) }}</td>
              <td class="text-right">{{ fmtNum(r.export_qty, 1) }}</td>
              <td class="text-right text-xs">{{ (r.transfer_in || r.transfer_out) ? fmtNum(r.transfer_in, 1) + ' / ' + fmtNum(r.transfer_out, 1) : '—' }}</td>
              <td class="text-right" :style="r.consumed_feed_kg > 0 ? 'color:#2563eb;font-weight:600' : ''">
                {{ fmtNum(r.consumed_feed_kg, 1) }}
                <span v-if="r.consumed_med_qty" class="text-xs text-gray-400">+ {{ fmtNum(r.consumed_med_qty, 0) }}{{ r.consumed_med_unit || '' }} thuốc</span>
              </td>
              <td class="text-right" :style="r.closing < 0 ? 'color:#dc2626;font-weight:600' : ''">{{ fmtNum(r.closing, 1) }}</td>
              <td class="text-right whitespace-nowrap">
                <span v-if="!r.price_source" class="text-gray-400">chưa giá</span>
                <template v-else>
                  {{ fmtNum(r.price_per_unit ?? r.price_per_kg, 0) }}<span class="text-xs text-gray-400"> đ/{{ r.price_per_unit ? r.price_unit : 'kg' }}</span>
                  <span v-if="srcBadge(r.price_source)" class="badge ml-1" :class="srcBadge(r.price_source).badge">{{ srcBadge(r.price_source).label }}</span>
                </template>
              </td>
              <td class="text-right">
                <span v-if="r.est_cost_feed === null && !r.est_cost_med" class="text-gray-400">—</span>
                <template v-else>
                  <div v-if="r.est_cost_feed">{{ fmtNum(r.est_cost_feed) }} đ</div>
                  <div v-if="r.est_cost_med" class="text-xs text-gray-500">+{{ fmtNum(r.est_cost_med) }} đ thuốc</div>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Cám chưa ánh xạ: đường chắc chắn có số -->
    <div v-if="data.unmapped_feed.records" class="card mb-4">
      <h3 class="font-semibold text-primary mb-4">Cám chưa ánh xạ sản phẩm · {{ fmtNum(data.unmapped_feed.kg, 1) }} kg</h3>
      <p class="text-xs text-gray-500 mb-3">
        {{ data.unmapped_feed.records }} dòng cho ăn không gắn product_id — ước theo giá mặc định
        {{ data.defaults.feed_price_per_kg ? fmtNum(data.defaults.feed_price_per_kg) + ' đ/kg *' : '(chưa đặt)' }}.
      </p>
      <div class="overflow-x-auto">
        <table class="cf-inv-stock-table">
          <thead><tr><th>Chuồng</th><th class="text-right">kg</th><th class="text-right">Dòng</th><th class="text-right">Chi phí ước *</th></tr></thead>
          <tbody>
            <tr v-for="b in data.unmapped_feed.by_barn" :key="b.barn_id">
              <td>{{ b.barn_id }}</td>
              <td class="text-right">{{ fmtNum(b.kg, 1) }}</td>
              <td class="text-right text-gray-500">{{ b.records }}</td>
              <td class="text-right">{{ b.est_cost === null ? '—' : fmtNum(b.est_cost) + ' đ' }}</td>
            </tr>
            <tr style="font-weight:700;border-top:2px solid #e2e8f0">
              <td>Tổng</td>
              <td class="text-right">{{ fmtNum(data.unmapped_feed.kg, 1) }}</td>
              <td class="text-right">{{ data.unmapped_feed.records }}</td>
              <td class="text-right">{{ data.unmapped_feed.est_cost === null ? '—' : fmtNum(data.unmapped_feed.est_cost) + ' đ' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Form điền giá -->
    <div class="card">
      <h3 class="font-semibold text-primary mb-1">Điền giá *</h3>
      <p class="text-xs text-gray-500 mb-4">Giá nhập ghi vào sản phẩm (nguồn <span class="badge badge-green">form</span>) —
        ưu tiên cao nhất khi ước chi phí. Đơn vị: đ/đơn vị sản phẩm (kg, g, chai…).</p>
      <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div class="form-group">
          <label class="form-label">Sản phẩm</label>
          <select v-model="priceForm.product_id" class="form-input">
            <option value="">— chọn sản phẩm —</option>
            <option v-for="p in productOptions" :key="p.id" :value="p.id">{{ p.name }} ({{ p.unit || '?' }})</option>
          </select>
        </div>
        <div class="form-group">
          <label class="form-label">Giá đ/đơn vị</label>
          <div class="flex gap-2">
            <input v-model="priceForm.price" class="form-input" type="number" min="0" step="any" placeholder="vd 12600">
            <button @click="saveProductPrice" class="btn btn-primary btn-sm whitespace-nowrap" :disabled="saving">Lưu</button>
          </div>
        </div>
        <div class="form-group">
          <label class="form-label">Giá cám mặc định (đ/kg) — cho dòng chưa ánh xạ</label>
          <div class="flex gap-2">
            <input v-model="priceForm.feed_default" class="form-input" type="number" min="0" step="any"
                   :placeholder="data.defaults.feed_price_per_kg ? 'hiện: ' + fmtNum(data.defaults.feed_price_per_kg) : 'chưa đặt'">
            <button @click="saveFeedDefault" class="btn btn-secondary btn-sm whitespace-nowrap" :disabled="saving">Lưu</button>
          </div>
        </div>
      </div>
      <div v-if="saveMsg" class="mt-3 text-sm" :style="saveMsg.startsWith('⚠️') ? 'color:#b91c1c' : 'color:#047857'">{{ saveMsg }}</div>
    </div>
  </template>
</div>`,
};
