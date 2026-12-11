/**
 * Admin — Thuốc (dải đo mức dùng + tiền thuốc ước tính).
 *
 * log_medication là pure log — ghi thuốc KHÔNG trừ kho (đầu vào vẫn thuộc sổ
 * tay). Trang này trả lời "đàn nào đang dùng gì, bao nhiêu, từ hôm nào",
 * đặt cạnh dải thụt ăn của Tiêu thụ: kháng sinh + thụt cùng ngày = câu chuyện.
 *
 * Hai chế độ xem (11/12): "Theo đàn" (timeline ngày × thuốc) và "Theo loại
 * thuốc" (gom cross-đàn, gán giá từng loại — modal 💰). Tiền thuốc là
 * ƯỚC TÍNH lúc hiển thị: sửa giá hôm nay → mọi đàn trong cửa sổ tính lại
 * (đúng nguyên tắc VND-kèm-nhãn của ledger, không snapshot vào care_medications).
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
const SRC_LABEL = {
    thuoc: 'giá thuốc', manual: 'form', txn: 'import',
    catalog: 'catalog', default: 'mặc định',
};
const SRC_BADGE = {
    thuoc: 'badge-green', manual: 'badge-green', txn: 'badge-blue',
    catalog: 'badge-gray', default: 'badge-gray',
};

export default {
    setup() {
        const data = ref(null);
        const loading = ref(true);
        const refreshing = ref(false);
        const error = ref('');
        const days = ref(Number(localStorage.getItem('cfarm_admin_med_days') || 14));
        const view = ref(localStorage.getItem('cfarm_admin_med_view') || 'cycle');

        async function load() {
            refreshing.value = true;
            error.value = '';
            try {
                data.value = await API.admin.medications(days.value);
            } catch (e) {
                error.value = e.message;
                if (data.value === null) data.value = { cycles: [], by_drug: [], medications: [], unit_specs: [] };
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
        function setView(v) {
            view.value = v;
            localStorage.setItem('cfarm_admin_med_view', v);
        }

        const cycles = computed(() => {
            const dd = data.value;
            if (!dd) return [];
            // đàn đang KS lên đầu, rồi đến đàn có dùng thuốc, rồi đàn sạch
            return [...(dd.cycles || [])].sort((a, b) =>
                (b.antibiotic_active ? 2 : b.entries ? 1 : 0) -
                (a.antibiotic_active ? 2 : a.entries ? 1 : 0));
        });

        const byDrug = computed(() => (data.value && data.value.by_drug) || []);

        const kpi = computed(() => {
            const cs = cycles.value;
            const cost = cs.reduce((s, c) => s + (c.cost_total || 0), 0);
            return {
                total: cs.length,
                abActive: cs.filter(c => c.antibiotic_active).length,
                using: cs.filter(c => c.entries > 0).length,
                entries: cs.reduce((s, c) => s + c.entries, 0),
                cost,
                hasCost: cs.some(c => c.cost_total !== null && c.cost_total !== undefined),
            };
        });

        const open = ref({});
        function toggle(cid) { open.value = { ...open.value, [cid]: !open.value[cid] }; }

        function fmtQty(n) { return n >= 100 ? Math.round(n) : Math.round(n * 10) / 10; }
        function fmtMoney(n) { return n >= 100 ? fmtNum(Math.round(n)) : fmtNum(Math.round(n * 100) / 100); }

        // "12.000 đ/g · 3.000 đ/liều" — thiếu thì '—', không bịa
        function priceLine(p) {
            if (!p) return '—';
            const bits = [];
            if (p.per_base) bits.push(fmtMoney(p.per_base) + ' đ/' + p.base_unit);
            if (p.per_dose) bits.push(fmtMoney(p.per_dose) + ' đ/liều');
            return bits.join(' · ') || '—';
        }

        // ── Modal gán giá (pattern cf-modal — KHÔNG confirm/alert natives) ──
        const priceMed = ref(null);     // row catalog {id, name, unit, unit_spec, packaging, price_per_unit}
        const priceHint = ref(null);    // entry giá đang suy (đ/gói · đ/liều hiển thị)
        const priceInput = ref('');
        const pricePkg = ref('');       // giá CẢ GÓI — ô trợ giúp, suy 2 chiều qua size
        const priceSaving = ref(false);
        const priceMsg = ref('');

        function openPrice(g) {
            const row = ((data.value && data.value.medications) || [])
                .find(m => m.id === g.med_id);
            if (!row) return;
            priceMed.value = row;
            priceHint.value = g.price || null;
            priceInput.value = row.price_per_unit != null ? String(row.price_per_unit) : '';
            priceMsg.value = '';
            fillSpecForm(row);
            syncFromBase();
        }
        async function savePrice() {
            if (!priceMed.value) return;
            priceSaving.value = true;
            priceMsg.value = '';
            try {
                // MedicationRequest bắt buộc name — gửi kèm để PUT partial hợp lệ
                await API.medications.update(priceMed.value.id, {
                    name: priceMed.value.name,
                    price_per_unit: Number(priceInput.value) || 0,
                });
                priceMed.value = null;
                await load();
            } catch (e) {
                priceMsg.value = e.message || 'Lưu thất bại';
            } finally {
                priceSaving.value = false;
            }
        }

        // ── Quy cách gắn THẲNG theo thuốc (139) — chưa nối kho vẫn khai được ──
        const SPEC_PKG = ['chai', 'lọ', 'túi', 'viên', 'ống', 'gói', 'bao'];
        const SPEC_BASE = ['ml', 'g', 'kg', 'lít', 'liều'];
        const specForm = ref({ package_unit: 'gói', package_size: '', base_unit: 'g',
                               dose_per_package: '' });
        const specId = ref(null);          // có id → PUT sửa, không → POST tạo theo medication_id
        const specSaving = ref(false);
        const specMsg = ref('');
        const specFallback = ref(null);    // spec qua product bắc (chỉ đọc, sửa ở Danh mục)

        function medSpecOf(med) {
            const specs = (data.value && data.value.unit_specs) || [];
            const direct = specs.find(s => s.medication_id === med.id);
            const viaProduct = !direct && med.product_id
                ? specs.find(s => s.product_id === med.product_id) : null;
            return { direct: direct || null, viaProduct: viaProduct || null };
        }
        function fillSpecForm(med) {
            const { direct, viaProduct } = medSpecOf(med);
            specId.value = direct ? direct.id : null;
            specFallback.value = !direct ? viaProduct : null;
            const src = direct || viaProduct;
            specForm.value = src
                ? { package_unit: src.package_unit || 'gói',
                    package_size: src.package_size != null ? String(src.package_size) : '',
                    base_unit: src.base_unit || 'g',
                    dose_per_package: src.dose_per_package != null ? String(src.dose_per_package) : '' }
                : { package_unit: 'gói', package_size: '', base_unit: 'g', dose_per_package: '' };
            specMsg.value = '';
        }
        // Suy 2 chiều giá lẻ ⇄ giá cả gói theo cỡ gói đang khai (không cần lưu spec trước)
        function specSize() {
            const s = Number(specForm.value.package_size);
            return s > 0 ? s : 0;
        }
        function syncFromBase() {
            const per = Number(priceInput.value), size = specSize();
            pricePkg.value = (per > 0 && size > 0) ? String(Math.round(per * size)) : '';
        }
        function syncFromPkg() {
            const pkg = Number(pricePkg.value), size = specSize();
            priceInput.value = (pkg > 0 && size > 0)
                ? String(Math.round(pkg / size * 100) / 100) : '';
        }
        async function saveSpec() {
            if (!priceMed.value) return;
            const f = specForm.value;
            const size = Number(f.package_size);
            if (!(size > 0)) { specMsg.value = 'Cỡ gói phải > 0'; return; }
            specSaving.value = true;
            specMsg.value = '';
            const dose = f.dose_per_package === '' ? null : Number(f.dose_per_package);
            const body = {
                package_unit: f.package_unit, package_size: size, base_unit: f.base_unit,
                dose_per_package: dose,
                // backend chỉ suy đ/liều khi dose_unit khớp base_unit
                dose_unit: dose ? f.base_unit : null,
            };
            try {
                if (specId.value) await API.admin.updateSpec(specId.value, body);
                else await API.admin.createSpec({ ...body, medication_id: priceMed.value.id, active: true });
                await load();
                fillSpecForm(priceMed.value);   // modal Ở LẠI — lưu quy cách xong gõ giá luôn
                specMsg.value = 'Đã lưu quy cách ✓';
                syncFromBase();
            } catch (e) {
                specMsg.value = e.message || 'Lưu thất bại';
            } finally {
                specSaving.value = false;
            }
        }

        onMounted(load);

        return { data, loading, refreshing, error, days, setDays, load, cycles, byDrug, kpi,
                 open, toggle, fmtQty, fmtMoney, priceLine, view, setView,
                 priceMed, priceHint, priceInput, pricePkg, priceSaving, priceMsg,
                 openPrice, savePrice, specSize, syncFromBase, syncFromPkg,
                 specForm, specId, specSaving, specMsg, specFallback, saveSpec,
                 SPEC_PKG, SPEC_BASE,
                 TYPE_LABEL, TYPE_BADGE, SRC_LABEL, SRC_BADGE, fmtNum };
    },
    template: `
<div class="page">
  <div class="page-header">
    <h2 class="page-title">💊 Admin · Thuốc</h2>
    <div class="flex items-center gap-2 flex-wrap">
      <div class="flex gap-1">
        <button @click="setView('cycle')" class="btn btn-sm"
                :class="view === 'cycle' ? 'btn-primary' : 'btn-secondary'">Theo đàn</button>
        <button @click="setView('drug')" class="btn btn-sm"
                :class="view === 'drug' ? 'btn-primary' : 'btn-secondary'">Theo loại thuốc</button>
      </div>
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
    Lưu ý: tên chưa qua alias sẽ tách thành 2 dòng (VD "Axit" vs "Acid").<br>
    💰 {{ (data && data.price_note) || 'Tiền thuốc là ước tính — sửa giá hôm nay tính lại toàn cửa sổ; VND chỉ là ước tính.' }}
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
      <div class="cf-stat-card" title="Ước tính lúc hiển thị — đơn giá gán theo LOẠI thuốc (tab 'Theo loại thuốc')">
        <span class="cf-stat-label">Tiền thuốc ước tính *</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="kpi.hasCost ? 'val-emerald' : ''">{{ kpi.hasCost ? '≈' + fmtNum(kpi.cost) + ' đ' : '—' }}</span>
        </div>
      </div>
    </div>

    <!-- ══ Chế độ: THEO LOẠI THUỐC (gom cross-đàn + gán giá) ══ -->
    <template v-if="view === 'drug'">
      <div v-if="!byDrug.length" class="empty-state">
        <div class="icon">💊</div><p>Chưa có dòng ghi thuốc nào trong cửa sổ</p>
      </div>
      <div v-else class="card">
        <div class="overflow-x-auto">
          <table class="cf-inv-stock-table">
            <thead><tr>
              <th>Thuốc</th><th>Loại</th>
              <th class="text-right">Đàn dùng</th>
              <th class="text-right">Tổng {{ days }} ngày</th>
              <th>Giá (đ/lẻ · đ/liều)</th>
              <th class="text-right">💰 Tiền thuốc</th>
              <th></th>
            </tr></thead>
            <tbody>
              <tr v-for="(g, i) in byDrug" :key="i">
                <td>{{ g.drug }}
                  <span v-if="g.price && g.price.source" class="badge ml-1"
                        :class="SRC_BADGE[g.price.source] || 'badge-gray'"
                        :title="'Nguồn giá: ' + (SRC_LABEL[g.price.source] || g.price.source)">
                    {{ SRC_LABEL[g.price.source] || g.price.source }}</span>
                  <span v-if="!g.cycles_n" class="badge badge-gray ml-1"
                        title="Chưa có dòng ghi trong cửa sổ — gán giá trước cho lần dùng sau">chưa dùng</span>
                </td>
                <td>
                  <span v-for="t in g.types" :key="t" class="badge mr-1" :class="TYPE_BADGE[t] || 'badge-gray'">
                    {{ TYPE_LABEL[t] || t }}</span>
                </td>
                <td class="text-right">{{ g.cycles_n }}</td>
                <td class="text-right" style="white-space:nowrap">
                  <b>{{ fmtQty(g.total) }}</b> <span class="text-xs text-gray-400">{{ g.unit }}</span></td>
                <td class="text-xs" style="white-space:nowrap">{{ priceLine(g.price) }}</td>
                <td class="text-right text-sm" style="white-space:nowrap">
                  {{ g.cost ? '≈' + fmtNum(g.cost) + ' đ' : '—' }}</td>
                <td class="text-right">
                  <button @click="openPrice(g)" :disabled="!g.med_id" class="btn btn-ghost btn-sm"
                          :title="g.med_id ? 'Gán giá cho loại thuốc này' : 'Thuốc tự do chưa duyệt vào danh mục — duyệt alias ở trang Thuốc'">✏️</button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="mt-2 text-xs text-gray-400">
          Bảng gồm <b>toàn bộ danh mục thuốc</b> — thuốc chưa dùng (badge xám) vẫn gán được giá trước.
          Sắp theo tiền giảm dần. Giá suy đ/gói · đ/liều từ quy cách khai ngay trong modal ✏️
          (hoặc unit_spec / tab Danh mục) — thiếu thì "—".
          (Form "Điền giá" dưới Kế toán chỉ phủ sản phẩm kho; giá thuốc nằm ở đây.)
        </div>
      </div>
    </template>

    <!-- ══ Chế độ: THEO ĐÀN ══ -->
    <template v-else>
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
          <span v-if="c.cost_total !== null && c.cost_total !== undefined" style="color:#047857"
                title="Tiền thuốc ước tính — giá gắn theo loại thuốc">💰 ~{{ fmtNum(c.cost_total) }} đ<template v-if="Object.keys(c.cost_unpriced || {}).length"> · {{ Object.keys(c.cost_unpriced).length }} đơn vị chưa giá</template></span>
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
            <th>Giá</th><th class="text-right">Tiền *</th>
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
              <td class="text-xs" style="white-space:nowrap">{{ priceLine(d.price) }}</td>
              <td class="text-right text-sm" style="white-space:nowrap">
                {{ d.cost ? '≈' + fmtNum(d.cost) + ' đ' : '—' }}</td>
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
  </template>

  <!-- ── Modal gán giá theo loại thuốc ── -->
  <div v-if="priceMed" class="cf-modal-overlay" @click.self="priceMed = null">
    <div class="cf-modal-box" style="max-width: 26rem;">
      <div class="cf-modal-header">
        <div class="cf-modal-header-left">
          <div class="cf-modal-header-icon" style="background-color:#e0f2fe;color:#0369a1">💰</div>
          <h3 class="cf-modal-title">Giá — {{ priceMed.name }}</h3>
        </div>
      </div>
      <div class="cf-modal-body text-sm space-y-2">
        <p class="text-xs text-gray-500">
          Đơn vị catalog: <b>{{ priceMed.unit || '—' }}</b> ·
          quy cách: {{ priceMed.unit_spec || priceMed.packaging || 'chưa khai' }}
        </p>

        <div>
          <div class="text-xs font-medium text-gray-500 mb-2">
            📐 Quy cách đóng gói <span v-if="specId" class="badge badge-gray">đang sửa spec #{specId}</span>
          </div>
          <p v-if="specFallback" class="text-xs mb-2" style="color:#b45309">
            Đang dùng spec của sản phẩm bắc: 1 {{ specFallback.package_unit }} =
            {{ fmtNum(specFallback.package_size, 1) }} {{ specFallback.base_unit }}
            <template v-if="specFallback.dose_per_package"> · {{ specFallback.dose_per_package }} liều</template>
            — sửa/xóa ở tab Danh mục, hoặc khai spec riêng theo thuốc bên dưới (ưu tiên cao hơn).
          </p>
          <div class="flex flex-wrap items-end gap-2">
            <select v-model="specForm.package_unit" class="cf-input text-sm" style="width:5.5rem">
              <option v-for="u in SPEC_PKG" :key="u" :value="u">{{ u }}</option>
            </select>
            <input v-model="specForm.package_size" type="number" min="0" step="any"
                   class="cf-input text-sm" style="width:6rem" placeholder="100"
                   @input="syncFromBase">
            <select v-model="specForm.base_unit" class="cf-input text-sm" style="width:5rem">
              <option v-for="u in SPEC_BASE" :key="u" :value="u">{{ u }}</option>
            </select>
            <input v-model="specForm.dose_per_package" type="number" min="0" step="1"
                   class="cf-input text-sm" style="width:5.5rem" placeholder="liều/gói">
            <button @click="saveSpec" :disabled="specSaving" class="btn btn-secondary btn-sm flex-1">
              {{ specSaving ? 'Đang lưu...' : (specId ? 'Cập nhật quy cách' : '+ Lưu quy cách') }}
            </button>
          </div>
          <p class="text-xs text-gray-400 mt-1">
            1 [gói] = [ cỡ ] [ đơn vị gốc ] · liều/gói (tùy chọn). Lưu quy cách xong modal Ở LẠI để gõ giá.
          </p>
          <p v-if="specMsg" class="text-xs" style="color:#b91c1c">⚠️ {{ specMsg }}</p>
        </div>

        <div class="pt-2" style="border-top:1px solid #e2e8f0">
          <p class="text-xs text-gray-400 mb-1">
            Gõ <b>1 trong 2 ô</b> — ô còn lại tự suy theo cỡ gói
            (VD: chai 1000 ml giá 200.000 đ → suy ra 200 đ/ml).
          </p>
          <label v-if="specSize()" class="block text-xs text-gray-600">
            Giá (đ/{{ specForm.package_unit }}) — CẢ GÓI {{ fmtNum(specSize(), 0) }} {{ specForm.base_unit }}
            <input v-model="pricePkg" type="number" min="0" step="any" class="cf-input text-sm mt-1"
                   placeholder="VD: 200000" @input="syncFromPkg">
          </label>
          <label class="block text-xs text-gray-600">
            Giá (đ/[{{ priceMed.unit || 'đvt' }}]) — đơn vị LẺ
            <input v-model="priceInput" type="number" min="0" step="any" class="cf-input text-sm mt-1"
                   placeholder="VD: 1500" @input="syncFromBase">
          </label>
        </div>

        <p v-if="priceHint" class="text-xs text-gray-500">
          Đang suy ra:
          <template v-if="priceHint.per_package">≈{{ fmtMoney(priceHint.per_package) }} đ/{{ priceHint.package_unit || 'gói' }}</template>
          <template v-if="priceHint.per_dose"> · ≈{{ fmtMoney(priceHint.per_dose) }} đ/liều</template>
        </p>
        <p class="text-xs text-gray-400">Nhập 0 = xóa giá. Sửa hôm nay → tính lại toàn cửa sổ (VND là ước tính).</p>
        <p v-if="priceMsg" class="text-xs" style="color:#b91c1c">⚠️ {{ priceMsg }}</p>
      </div>
      <div class="cf-modal-footer">
        <button @click="priceMed = null" class="btn btn-ghost flex-1">Hủy</button>
        <button @click="savePrice" :disabled="priceSaving"
                class="btn btn-primary flex-1">{{ priceSaving ? 'Đang lưu...' : 'Lưu giá' }}</button>
      </div>
    </div>
  </div>
</div>`,
};
