/**
 * Admin — Danh mục & ánh xạ (giai đoạn 2).
 *
 * Nền cho kế toán: mọi join key (feed_types.product_id, feed_brands.product_id,
 * medications.product_id) đã có sẵn cột — thiếu là CHÍNH SÁCH ánh xạ. Tab này
 * sửa đúng chỗ đó, 4 khối:
 *  1. Ánh xạ cám   — loại cám + thương hiệu ↔ sản phẩm kho (nhóm 'feed')
 *  2. Thuốc ↔ kho  — medications ↔ sản phẩm kho (nhóm 'medicine'/'medication')
 *  3. Đơn vị thuốc — medication_unit_specs CRUD + sửa unit sản phẩm NULL
 *  4. Kho ↔ chuồng — gán kho cho chuồng + default warehouse cho chuồng mồ côi
 *
 * Không backfill dòng cũ — ánh xạ chỉ tác động ghi sổ từ lúc bật (ràng buộc đã chốt).
 */
const { ref, computed, onMounted } = Vue;

// Allowlist khớp backend (_PACKAGE_UNITS/_BASE_UNITS trong admin.py)
const PACKAGE_UNITS = ['chai', 'lọ', 'túi', 'viên', 'ống', 'gói', 'bao'];
const BASE_UNITS = ['ml', 'g', 'kg', 'lít', 'liều'];
const WH_TYPE_LABEL = { feed: 'cám', medication: 'thuốc', mixed: 'hỗn hợp' };
const WH_TYPE_BADGE = { feed: 'badge-yellow', medication: 'badge-blue', mixed: 'badge-gray' };

export default {
    setup() {
        const data = ref(null);
        const loading = ref(true);
        const refreshing = ref(false);
        const error = ref('');
        const busy = ref('');   // khóa dòng đang lưu ('feed_type:3', 'wh:1', ...)

        async function load() {
            refreshing.value = true;
            error.value = '';
            try {
                data.value = await API.admin.catalog();
            } catch (e) {
                error.value = e.message;
            } finally {
                refreshing.value = false;
                loading.value = false;
            }
        }

        // ── Nhóm sản phẩm ──
        const feedProducts = computed(() =>
            (data.value?.products || []).filter(p => (p.product_type || '').toLowerCase() === 'feed'));
        const medProducts = computed(() =>
            (data.value?.products || []).filter(p =>
                ['medicine', 'medication'].includes((p.product_type || '').toLowerCase())));
        const productName = computed(() => {
            const m = {};
            (data.value?.products || []).forEach(p => { m[p.id] = p.name; });
            return m;
        });

        // ── Khối 1+2: ánh xạ danh mục ↔ sản phẩm ──
        async function setMap(kind, id, val, label) {
            const key = kind + ':' + id;
            busy.value = key;
            try {
                await API.admin.setMapping({
                    kind, id, product_id: val ? Number(val) : null,
                });
                showToast(val ? `Đã ánh xạ "${label}" → kho` : `Đã gỡ ánh xạ "${label}"`);
                await load();
            } catch (e) {
                showToast('⚠️ ' + e.message, 'error');
                await load();   // restore giá trị cũ trong select
            } finally {
                busy.value = '';
            }
        }

        // ── Khối 3: quy cách đơn vị (medication_unit_specs) ──
        // 139: spec gắn THẲNG vào loại thuốc (medication_id) — thuốc chưa nối
        // kho vẫn khai quy cách được; chọn 1 trong 2 target
        const specForm = ref({
            product_id: '', medication_id: '', package_unit: 'chai', package_size: '',
            base_unit: 'ml', dose_per_package: '', notes: '',
        });
        const specSaving = ref(false);

        async function createSpec() {
            const f = specForm.value;
            const pid = Number(f.product_id) || null;
            const mid = Number(f.medication_id) || null;
            const size = Number(f.package_size);
            if (!pid && !mid) { showToast('⚠️ Chọn sản phẩm HOẶC thuốc', 'error'); return; }
            if (pid && mid) { showToast('⚠️ Chỉ chọn 1 trong 2: sản phẩm hoặc thuốc', 'error'); return; }
            if (!(size > 0)) { showToast('⚠️ Cỡ đóng gói phải > 0', 'error'); return; }
            specSaving.value = true;
            try {
                await API.admin.createSpec({
                    product_id: pid, medication_id: mid,
                    package_unit: f.package_unit,
                    package_size: size,
                    base_unit: f.base_unit,
                    dose_per_package: f.dose_per_package === '' ? null : Number(f.dose_per_package),
                    notes: f.notes || null,
                    active: true,
                });
                showToast('Đã thêm quy cách ' + f.package_unit);
                specForm.value = { ...specForm.value, product_id: '', medication_id: '',
                                   package_size: '', dose_per_package: '', notes: '' };
                await load();
            } catch (e) {
                showToast('⚠️ ' + e.message, 'error');
            } finally {
                specSaving.value = false;
            }
        }

        const specDel = ref(null);       // spec đang chờ xác nhận xóa
        const specDelBusy = ref(false);
        function askDeleteSpec(s) { specDel.value = s; }
        function cancelDeleteSpec() { if (!specDelBusy.value) specDel.value = null; }
        async function confirmDeleteSpec() {
            if (!specDel.value) return;
            specDelBusy.value = true;
            try {
                await API.admin.deleteSpec(specDel.value.id);
                showToast('Đã xóa quy cách');
                specDel.value = null;
                await load();
            } catch (e) {
                showToast('⚠️ ' + e.message, 'error');
            } finally {
                specDelBusy.value = false;
            }
        }

        // Sản phẩm thuốc unit NULL (BMD/Vetpro) — resolve_prices coi null ≈ kg, sai
        const unitDrafts = ref({});   // product_id → chuỗi đang gõ
        const missingUnitProducts = computed(() => medProducts.value.filter(p => !p.unit));
        async function saveProductUnit(p) {
            const u = (unitDrafts.value[p.id] || '').trim();
            if (!u) { showToast('⚠️ Gõ đơn vị tính (VD: chai, lọ, gói)', 'error'); return; }
            busy.value = 'unit:' + p.id;
            try {
                await API.admin.setProductUnit(p.id, u);
                showToast(`Đặt đơn vị "${p.name}" = ${u}`);
                delete unitDrafts.value[p.id];
                await load();
            } catch (e) {
                showToast('⚠️ ' + e.message, 'error');
            } finally {
                busy.value = '';
            }
        }

        // ── Khối 4: kho ↔ chuồng ──
        async function setWhBarn(w, val) {
            busy.value = 'wh:' + w.id;
            try {
                // PUT /warehouses/{id} cần đủ WarehouseRequest (code, name bắt buộc)
                await API.warehouses.update(w.id, {
                    code: w.code, name: w.name,
                    warehouse_type: w.warehouse_type || 'mixed',
                    barn_id: val || null,
                    farm_id: w.farm_id || 'farm-01',
                    is_central: !val,
                    active: true,
                });
                showToast(val ? `Kho "${w.name}" → chuồng ${val}` : `Kho "${w.name}" về trung tâm`);
                await load();
            } catch (e) {
                showToast('⚠️ ' + e.message, 'error');
                await load();
            } finally {
                busy.value = '';
            }
        }

        // Chuồng mồ côi: form gán default warehouse (feed | medication)
        const orphanForms = ref({});   // barn_id → { warehouse_type, warehouse_id }
        function orphanForm(barnId) {
            if (!orphanForms.value[barnId]) {
                orphanForms.value = {
                    ...orphanForms.value,
                    [barnId]: { warehouse_type: 'feed', warehouse_id: '' },
                };
            }
            return orphanForms.value[barnId];
        }
        function whOptionsFor(type) {
            return (data.value?.warehouses || []).filter(w =>
                w.warehouse_type === type || w.warehouse_type === 'mixed');
        }
        async function assignDefault(b) {
            const f = orphanForm(b.id);
            const wid = Number(f.warehouse_id);
            if (!wid) { showToast('⚠️ Chọn kho mặc định', 'error'); return; }
            busy.value = 'orphan:' + b.id;
            try {
                await API.barns.setDefaultWarehouse(b.id, {
                    warehouse_type: f.warehouse_type, warehouse_id: wid,
                });
                showToast(`Đã gán kho mặc định (${WH_TYPE_LABEL[f.warehouse_type]}) cho ${b.name}`);
                delete orphanForms.value[b.id];
                orphanForms.value = { ...orphanForms.value };
                await load();
            } catch (e) {
                showToast('⚠️ ' + e.message, 'error');
            } finally {
                busy.value = '';
            }
        }

        // Default đã gán (barn × type) — để hiển thị + gỡ
        function defaultFor(barnId, type) {
            return (data.value?.default_warehouses || [])
                .find(d => d.barn_id === barnId && d.warehouse_type === type);
        }
        async function removeDefault(barnId, type) {
            busy.value = 'def:' + barnId + ':' + type;
            try {
                await API.barns.deleteDefaultWarehouse(barnId, type);
                showToast('Đã gỡ kho mặc định');
                await load();
            } catch (e) {
                showToast('⚠️ ' + e.message, 'error');
            } finally {
                busy.value = '';
            }
        }

        function fmtVnd(v) { return v == null ? '—' : fmtNum(v) + ' đ'; }

        onMounted(load);

        return {
            data, loading, refreshing, error, busy, load,
            feedProducts, medProducts, productName,
            setMap,
            specForm, specSaving, createSpec,
            specDel, specDelBusy, askDeleteSpec, cancelDeleteSpec, confirmDeleteSpec,
            unitDrafts, missingUnitProducts, saveProductUnit,
            setWhBarn, orphanForm, whOptionsFor, assignDefault, defaultFor, removeDefault,
            fmtVnd, fmtNum,
            PACKAGE_UNITS, BASE_UNITS, WH_TYPE_LABEL, WH_TYPE_BADGE,
        };
    },
    template: `
<div>
  <div class="flex items-center justify-between flex-wrap gap-2 mb-4">
    <div class="text-xs text-gray-500">
      🗂️ Ánh xạ danh mục ↔ sản phẩm kho — nền cho kế toán. Không backfill dòng cũ:
      ánh xạ chỉ tác động ghi sổ <b>từ lúc bật</b>.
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

  <!-- First load: skeleton -->
  <div v-if="loading" class="kpi-grid mb-6">
    <div v-for="i in 5" :key="i" class="cf-stat-card animate-pulse">
      <div class="h-3 bg-gray-200 rounded w-20 mb-2"></div>
      <div class="h-6 bg-gray-200 rounded w-12"></div>
    </div>
  </div>

  <template v-else-if="data">
    <!-- ── Sức khỏe danh mục ── -->
    <div class="kpi-grid mb-6">
      <div class="cf-stat-card">
        <span class="cf-stat-label">Loại cám đã ánh xạ</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="data.health.feed_types.mapped === data.health.feed_types.total ? '' : 'val-rose'">
            {{ data.health.feed_types.mapped }}/{{ data.health.feed_types.total }}</span>
          <span v-if="data.health.feed_types.pct != null" class="text-xs text-gray-400">{{ data.health.feed_types.pct }}%</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Thuốc nối vào kho</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val val-blue">{{ data.health.medications.bridged }}/{{ data.health.medications.total }}</span>
          <span v-if="data.health.medications.pct != null" class="text-xs text-gray-400">{{ data.health.medications.pct }}%</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Quy cách đơn vị</span>
        <div class="cf-stat-val-row"><span class="cf-stat-val">{{ data.health.specs }}</span></div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Chuồng không có kho</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="data.health.orphan_barns.length ? 'val-rose' : ''">{{ data.health.orphan_barns.length }}</span>
        </div>
      </div>
      <div class="cf-stat-card">
        <span class="cf-stat-label">Cám chưa ánh xạ · {{ data.window.unmapped_days }} ngày</span>
        <div class="cf-stat-val-row">
          <span class="cf-stat-val" :class="data.health.unmapped_feed.records ? 'val-rose' : ''">{{ fmtNum(data.health.unmapped_feed.kg, 1) }}</span>
          <span class="text-xs text-gray-400">kg · {{ data.health.unmapped_feed.records }} dòng</span>
        </div>
      </div>
    </div>

    <!-- ══ Khối 1: Ánh xạ cám ══ -->
    <div class="card mb-4">
      <h3 class="font-semibold text-primary mb-1">🌾 Ánh xạ cám</h3>
      <p class="text-xs text-gray-500 mb-3">
        Loại cám + thương hiệu → sản phẩm kho (kg/bao lấy từ thương hiệu để quy giá đ/kg).
        Thiếu ánh xạ: sổ kế toán không tính được giá cám, form /care không nối được vào kho.
      </p>

      <div class="text-xs font-medium text-gray-500 mb-1">Loại cám (feed_types)</div>
      <div class="overflow-x-auto mb-4">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Loại cám</th><th>Thương hiệu</th><th class="text-right">Giá/bao</th>
            <th class="text-right">kg/bao</th><th>Sản phẩm kho</th><th>Trạng thái</th>
          </tr></thead>
          <tbody>
            <tr v-for="t in data.feed_types" :key="t.id">
              <td>
                <div class="font-medium">{{ t.name }}</div>
                <div v-if="t.code" class="text-xs text-gray-400">{{ t.code }}<span v-if="t.suggested_stage"> · {{ t.suggested_stage }}</span></div>
              </td>
              <td class="text-xs">{{ t.brand_name || '—' }}</td>
              <td class="text-right" style="white-space:nowrap">{{ fmtVnd(t.price_per_bag) }}</td>
              <td class="text-right">{{ t.kg_per_bag ? fmtNum(t.kg_per_bag, 1) : '—' }}</td>
              <td>
                <select class="cf-input text-sm" style="min-width:11rem"
                        :value="t.product_id || ''" :disabled="busy === 'feed_type:' + t.id"
                        @change="setMap('feed_type', t.id, $event.target.value, t.name)">
                  <option value="">— chưa ánh xạ —</option>
                  <option v-for="p in feedProducts" :key="p.id" :value="p.id">
                    {{ p.name }}<template v-if="p.price_per_unit"> · {{ fmtVnd(p.price_per_unit) }}</template>
                  </option>
                </select>
              </td>
              <td>
                <span v-if="t.product_id" class="badge badge-green" :title="'SP #' + t.product_id + (productName[t.product_id] ? ' · ' + productName[t.product_id] : '')">đã ánh xạ</span>
                <span v-else class="badge badge-red">chưa ánh xạ</span>
              </td>
            </tr>
            <tr v-if="!data.feed_types.length"><td colspan="6" class="text-center text-gray-400 py-4">Chưa có loại cám</td></tr>
          </tbody>
        </table>
      </div>

      <div class="text-xs font-medium text-gray-500 mb-1">Thương hiệu (feed_brands)</div>
      <div class="overflow-x-auto">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Thương hiệu</th><th class="text-right">kg/bao</th><th class="text-right">Số loại cám</th>
            <th>Sản phẩm kho</th><th>Trạng thái</th>
          </tr></thead>
          <tbody>
            <tr v-for="b in data.feed_brands" :key="b.id">
              <td class="font-medium">{{ b.name }}<span v-if="b.status && b.status !== 'active'" class="badge badge-gray ml-1">{{ b.status }}</span></td>
              <td class="text-right">{{ b.kg_per_bag ? fmtNum(b.kg_per_bag, 1) : '—' }}</td>
              <td class="text-right">{{ b.type_count }}</td>
              <td>
                <select class="cf-input text-sm" style="min-width:11rem"
                        :value="b.product_id || ''" :disabled="busy === 'feed_brand:' + b.id"
                        @change="setMap('feed_brand', b.id, $event.target.value, b.name)">
                  <option value="">— chưa ánh xạ —</option>
                  <option v-for="p in feedProducts" :key="p.id" :value="p.id">
                    {{ p.name }}<template v-if="p.price_per_unit"> · {{ fmtVnd(p.price_per_unit) }}</template>
                  </option>
                </select>
              </td>
              <td>
                <span v-if="b.product_id" class="badge badge-green">đã ánh xạ</span>
                <span v-else class="badge badge-red">chưa ánh xạ</span>
              </td>
            </tr>
            <tr v-if="!data.feed_brands.length"><td colspan="5" class="text-center text-gray-400 py-4">Chưa có thương hiệu</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- ══ Khối 2: Thuốc ↔ kho ══ -->
    <div class="card mb-4">
      <h3 class="font-semibold text-primary mb-1">💊 Thuốc ↔ kho</h3>
      <p class="text-xs text-gray-500 mb-3">
        Nối thuốc vào sản phẩm kho (nhóm medicine) để sổ thuốc rút tồn + tính giá vốn.
        "Dùng 90 ngày" = số dòng care_medications — ưu tiên nối thuốc đang dùng trước.
      </p>
      <div class="overflow-x-auto">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Thuốc</th><th>Đơn vị sổ</th><th class="text-right">Dùng 90 ngày</th>
            <th>Sản phẩm kho</th><th>Trạng thái</th>
          </tr></thead>
          <tbody>
            <tr v-for="m in data.medications" :key="m.id">
              <td>
                <div class="font-medium">{{ m.name }}</div>
                <div v-if="m.category" class="text-xs text-gray-400">{{ m.category }}</div>
              </td>
              <td class="text-xs">{{ m.unit || '—' }}</td>
              <td class="text-right">
                <b v-if="m.usage_90d">{{ m.usage_90d }}</b><span v-else class="text-gray-300">0</span>
              </td>
              <td>
                <select class="cf-input text-sm" style="min-width:11rem"
                        :value="m.product_id || ''" :disabled="busy === 'medication:' + m.id"
                        @change="setMap('medication', m.id, $event.target.value, m.name)">
                  <option value="">— chưa nối —</option>
                  <option v-for="p in medProducts" :key="p.id" :value="p.id">
                    {{ p.name }}<template v-if="p.unit"> ({{ p.unit }})</template>
                  </option>
                </select>
              </td>
              <td>
                <span v-if="m.product_id" class="badge badge-green">đã nối</span>
                <span v-else-if="m.usage_90d" class="badge badge-red">đang dùng · chưa nối</span>
                <span v-else class="badge badge-gray">chưa nối</span>
              </td>
            </tr>
            <tr v-if="!data.medications.length"><td colspan="5" class="text-center text-gray-400 py-4">Chưa có thuốc active</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- ══ Khối 3: Đơn vị thuốc ══ -->
    <div class="card mb-4">
      <h3 class="font-semibold text-primary mb-1">📐 Đơn vị thuốc</h3>
      <p class="text-xs text-gray-500 mb-3">
        Quy cách đóng gói (1 chai = 100 ml, 1 gói = 50 g…) — dùng để quy đổi đơn giá
        và liều. Gắn theo <b>sản phẩm kho</b> hoặc thẳng theo <b>loại thuốc</b> (thuốc
        chưa nối kho vẫn khai được — gán nhanh trong tab Thuốc). Đơn vị thuộc allowlist,
        mỗi target × quy cách là duy nhất.
      </p>

      <div class="overflow-x-auto mb-4">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Sản phẩm / Thuốc</th><th>Quy cách</th><th class="text-right">Cỡ gói</th>
            <th class="text-right">Liều/gói</th><th>Ghi chú</th><th></th>
          </tr></thead>
          <tbody>
            <tr v-for="s in data.unit_specs" :key="s.id" :class="s.active ? '' : 'opacity-50'">
              <td class="font-medium">{{ s.medication_name || s.product_name }}
                <span v-if="s.medication_id" class="badge badge-blue ml-1"
                      title="Quy cách gắn thẳng vào danh mục thuốc — không cần nối kho">thuốc</span>
              </td>
              <td><span class="badge badge-blue">{{ s.package_unit }}</span></td>
              <td class="text-right" style="white-space:nowrap">{{ fmtNum(s.package_size, s.package_size >= 100 ? 0 : 1) }} {{ s.base_unit }}</td>
              <td class="text-right">
                <template v-if="s.dose_per_package">{{ s.dose_per_package }}<span v-if="s.dose_unit" class="text-xs text-gray-400"> {{ s.dose_unit }}</span></template>
                <template v-else>—</template>
              </td>
              <td class="text-xs text-gray-500">{{ s.notes || '' }}</td>
              <td class="text-right">
                <button @click="askDeleteSpec(s)" class="btn btn-ghost btn-sm" style="color:#b91c1c" title="Xóa quy cách">✕</button>
              </td>
            </tr>
            <tr v-if="!data.unit_specs.length"><td colspan="6" class="text-center text-gray-400 py-4">Chưa có quy cách nào</td></tr>
          </tbody>
        </table>
      </div>

      <!-- Form thêm quy cách -->
      <div class="p-3 rounded-lg" style="background:#f8fafc;border:1px solid #e2e8f0">
        <div class="text-xs font-medium text-gray-500 mb-2">Thêm quy cách</div>
        <div class="flex flex-wrap items-end gap-2">
          <div>
            <label class="cf-label">Sản phẩm kho</label>
            <select v-model="specForm.product_id" class="cf-input text-sm" style="min-width:11rem">
              <option value="">— chọn —</option>
              <option v-for="p in medProducts" :key="p.id" :value="p.id">{{ p.name }}</option>
            </select>
          </div>
          <div>
            <label class="cf-label">…hoặc thuốc (danh mục)</label>
            <select v-model="specForm.medication_id" class="cf-input text-sm" style="min-width:11rem">
              <option value="">— chọn —</option>
              <option v-for="m in data.medications" :key="m.id" :value="m.id">{{ m.name }}</option>
            </select>
          </div>
          <div>
            <label class="cf-label">Quy cách</label>
            <select v-model="specForm.package_unit" class="cf-input text-sm">
              <option v-for="u in PACKAGE_UNITS" :key="u" :value="u">{{ u }}</option>
            </select>
          </div>
          <div>
            <label class="cf-label">Cỡ gói</label>
            <input v-model="specForm.package_size" type="number" min="0" step="any" class="cf-input text-sm" style="width:6rem" placeholder="100">
          </div>
          <div>
            <label class="cf-label">Đơn vị gốc</label>
            <select v-model="specForm.base_unit" class="cf-input text-sm">
              <option v-for="u in BASE_UNITS" :key="u" :value="u">{{ u }}</option>
            </select>
          </div>
          <div>
            <label class="cf-label">Liều/gói</label>
            <input v-model="specForm.dose_per_package" type="number" min="0" step="1" class="cf-input text-sm" style="width:6rem" placeholder="—">
          </div>
          <div class="flex-1" style="min-width:10rem">
            <label class="cf-label">Ghi chú</label>
            <input v-model="specForm.notes" type="text" class="cf-input text-sm" placeholder="VD: pha 1ml/2L nước">
          </div>
          <button @click="createSpec" :disabled="specSaving" class="btn btn-primary btn-sm whitespace-nowrap">
            {{ specSaving ? 'Đang lưu...' : '+ Thêm' }}
          </button>
        </div>
      </div>

      <!-- Sản phẩm thuốc unit NULL -->
      <div v-if="missingUnitProducts.length" class="mt-4 p-3 rounded-lg"
           style="background:#fffbeb;border:1px solid #fde68a">
        <div class="text-xs font-medium mb-2" style="color:#b45309">
          ⚠️ Sản phẩm thuốc chưa khai đơn vị tính — giá đang bị coi là đ/kg (sai với thuốc đóng chai/lọ):
        </div>
        <div v-for="p in missingUnitProducts" :key="p.id" class="flex items-center gap-2 py-1 text-sm">
          <span class="font-medium">{{ p.name }}</span>
          <input v-model="unitDrafts[p.id]" type="text" class="cf-input text-sm" style="width:7rem" placeholder="chai / lọ / gói">
          <button @click="saveProductUnit(p)" :disabled="busy === 'unit:' + p.id" class="btn btn-secondary btn-sm">Lưu</button>
        </div>
      </div>
    </div>

    <!-- ══ Khối 4: Kho ↔ chuồng ══ -->
    <div class="card mb-4">
      <h3 class="font-semibold text-primary mb-1">🏬 Kho ↔ chuồng</h3>
      <p class="text-xs text-gray-500 mb-3">
        Kho gắn chuồng thì nhập/xuất tại chuồng đó; bỏ trống = kho trung tâm.
        Chuồng <b>không có kho nào</b> (mồ côi) cần gán kho mặc định để form /care ghi đúng chỗ.
      </p>

      <div class="overflow-x-auto mb-4">
        <table class="cf-inv-stock-table">
          <thead><tr>
            <th>Kho</th><th>Loại</th><th>Chuồng</th><th>Trung tâm</th>
          </tr></thead>
          <tbody>
            <tr v-for="w in data.warehouses" :key="w.id">
              <td>
                <div class="font-medium">{{ w.name }}</div>
                <div class="text-xs text-gray-400">{{ w.code }}</div>
              </td>
              <td><span class="badge" :class="WH_TYPE_BADGE[w.warehouse_type] || 'badge-gray'">{{ WH_TYPE_LABEL[w.warehouse_type] || w.warehouse_type }}</span></td>
              <td>
                <select class="cf-input text-sm" style="min-width:10rem"
                        :value="w.barn_id || ''" :disabled="busy === 'wh:' + w.id"
                        @change="setWhBarn(w, $event.target.value)">
                  <option value="">— kho trung tâm —</option>
                  <option v-for="b in data.barns" :key="b.id" :value="b.id">{{ b.name }}</option>
                </select>
              </td>
              <td>
                <span v-if="w.is_central" class="badge badge-gray">trung tâm</span>
              </td>
            </tr>
            <tr v-if="!data.warehouses.length"><td colspan="4" class="text-center text-gray-400 py-4">Chưa có kho active</td></tr>
          </tbody>
        </table>
      </div>

      <!-- Chuồng mồ côi -->
      <div v-if="data.health.orphan_barns.length" class="p-3 rounded-lg"
           style="background:#fef2f2;border:1px solid #fecaca">
        <div class="text-xs font-medium mb-2" style="color:#b91c1c">
          🚨 {{ data.health.orphan_barns.length }} chuồng không có kho nào gắn — gán kho mặc định:
        </div>
        <div v-for="b in data.health.orphan_barns" :key="b.id"
             class="flex flex-wrap items-center gap-2 py-1.5 text-sm" style="border-bottom:1px solid #fee2e2">
          <span class="font-medium" style="min-width:9rem">{{ b.name }}</span>
          <span v-if="b.has_active_cycle" class="badge badge-red">đang nuôi</span>
          <select v-model="orphanForm(b.id).warehouse_type" class="cf-input text-sm" style="width:7.5rem">
            <option value="feed">cám</option>
            <option value="medication">thuốc</option>
          </select>
          <select v-model="orphanForm(b.id).warehouse_id" class="cf-input text-sm" style="min-width:10rem">
            <option value="">— chọn kho —</option>
            <option v-for="w in whOptionsFor(orphanForm(b.id).warehouse_type)" :key="w.id" :value="w.id">{{ w.name }}</option>
          </select>
          <button @click="assignDefault(b)" :disabled="busy === 'orphan:' + b.id" class="btn btn-primary btn-sm">Gán</button>
          <span class="flex-1"></span>
          <template v-for="tp in ['feed', 'medication']" :key="tp">
            <span v-if="defaultFor(b.id, tp)" class="badge badge-gray" style="cursor:pointer"
                  :title="'Bấm để gỡ'" @click="removeDefault(b.id, tp)">
              {{ WH_TYPE_LABEL[tp] }}: {{ defaultFor(b.id, tp).warehouse_name }} ✕</span>
          </template>
        </div>
      </div>
      <div v-else class="text-xs text-gray-400">✅ Mọi chuồng active đều có kho gắn hoặc kho mặc định.</div>

      <!-- Default đã gán của chuồng thường -->
      <div v-if="data.default_warehouses.length" class="mt-3">
        <div class="text-xs font-medium text-gray-500 mb-1">Kho mặc định đã gán</div>
        <div class="flex flex-wrap gap-1.5">
          <span v-for="(d, i) in data.default_warehouses" :key="i" class="badge badge-gray" style="cursor:pointer"
                :title="'Bấm để gỡ ' + d.warehouse_type + ' của ' + d.barn_id"
                @click="removeDefault(d.barn_id, d.warehouse_type)">
            {{ d.barn_id }} · {{ WH_TYPE_LABEL[d.warehouse_type] || d.warehouse_type }} → {{ d.warehouse_name }} ✕
          </span>
        </div>
      </div>
    </div>
  </template>

  <!-- ── Spec delete confirm modal ── -->
  <div v-if="specDel" class="cf-modal-overlay" @click.self="cancelDeleteSpec">
    <div class="cf-modal-box" style="max-width: 24rem;">
      <div class="cf-modal-header">
        <div class="cf-modal-header-left">
          <div class="cf-modal-header-icon" style="background-color: #fee2e2; color: #b91c1c;">🗑️</div>
          <h3 class="cf-modal-title">Xóa quy cách</h3>
        </div>
      </div>
      <div class="cf-modal-body text-sm space-y-2">
        <p><strong>{{ specDel.product_name }}</strong> — 1 {{ specDel.package_unit }} = {{ fmtNum(specDel.package_size, 1) }} {{ specDel.base_unit }}</p>
        <p class="text-gray-600 text-xs">Dòng ghi sổ cũ dùng quy cách này KHÔNG bị đổi — chỉ ảnh hưởng quy đổi từ giờ.</p>
      </div>
      <div class="cf-modal-footer">
        <button @click="cancelDeleteSpec" class="btn btn-ghost flex-1">Hủy</button>
        <button @click="confirmDeleteSpec" :disabled="specDelBusy"
                class="btn btn-danger flex-1">{{ specDelBusy ? 'Đang xóa...' : 'Xóa' }}</button>
      </div>
    </div>
  </div>
</div>`,
};
