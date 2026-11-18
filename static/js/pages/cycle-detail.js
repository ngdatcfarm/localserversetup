/**
 * Cycle Detail Page - KPIs + history tabs + vaccines + health notes
 */
const { ref, reactive, onMounted, computed } = Vue;
const { useRoute } = VueRouter;

// Ngay hom nay theo gio LOCAL cua trinh duyet (nong trai GMT+7).
// Khong dung toISOString() — no tra ve ngay UTC, lech 1 ngay luc 00:00-07:00 VN.
function todayLocal() {
    const d = new Date();
    return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
}

export default{
    props: ['id'],

    setup(props) {
        const route = useRoute();
        const TABS = ['feed', 'death', 'medication', 'weight', 'sale', 'vaccine', 'health'];
        const cycle = ref({});
        const dash = ref(null);
        const tab = ref(TABS.includes(route.query.tab) ? route.query.tab : 'feed');
        const history = ref([]);
        const vaccineSchedules = ref([]);
        const healthNotes = ref([]);

        const columns = computed(() => {
            switch(tab.value) {
                case 'feed': return [
                    { key: 'product_name', label: 'San pham' },
                    { key: 'quantity', label: 'Kg', fmt: v => fmtNum(v, 1) },
                    { key: 'notes', label: 'Ghi chu' },
                ];
                case 'death': return [
                    { key: 'count', label: 'So con' },
                    { key: 'cause', label: 'Nguyen nhan' },
                    { key: 'symptoms', label: 'Trieu chung' },
                ];
                case 'medication': return [
                    { key: 'product_name', label: 'Thuoc' },
                    { key: 'method', label: 'Cach dung' },
                    { key: 'quantity', label: 'So luong', fmt: v => fmtNum(v, 2) },
                ];
                case 'weight': return [
                    { key: 'day_age', label: 'Ngay tuoi' },
                    { key: 'sample_count', label: 'Mau' },
                    { key: 'total_weight', label: 'Tong (g)', fmt: v => fmtNum(v, 0) },
                    { key: 'min_weight', label: 'Min', fmt: v => fmtNum(v, 0) },
                    { key: 'max_weight', label: 'Max', fmt: v => fmtNum(v, 0) },
                ];
                case 'sale': return [
                    { key: 'count', label: 'So con' },
                    { key: 'total_weight', label: 'Kg', fmt: v => fmtNum(v, 1) },
                    { key: 'unit_price', label: 'Gia/kg', fmt: v => fmtNum(v, 0) },
                    { key: 'total_amount', label: 'Tong tien', fmt: v => fmtNum(v, 0) },
                ];
                default: return [];
            }
        });

        async function loadTab() {
            if (tab.value === 'vaccine') { await loadVaccines(); return; }
            if (tab.value === 'health') { await loadHealth(); return; }
            try {
                const id = props.id;
                switch(tab.value) {
                    case 'feed': history.value = await API.care.feedHistory(id); break;
                    case 'death': history.value = await API.care.deathHistory(id); break;
                    case 'medication': history.value = await API.care.medHistory(id); break;
                    case 'weight': history.value = await API.care.weightHistory(id); break;
                    case 'sale': history.value = await API.care.saleHistory(id); break;
                }
            } catch(e) { history.value = []; }
        }

        async function loadVaccines() {
            try { vaccineSchedules.value = await API.vaccines.schedules.list(props.id); }
            catch(e) { vaccineSchedules.value = []; }
        }

        async function loadHealth() {
            try { healthNotes.value = await API.healthNotes.list(props.id); }
            catch(e) { healthNotes.value = []; }
        }

        async function markVaccineDone(s) {
            try { await API.vaccines.schedules.done(s.id); showToast('Da hoan thanh'); await loadVaccines(); }
            catch(e) { showToast(e.message, 'error'); }
        }

        async function markVaccineSkip(s) {
            const reason = prompt('Ly do bo qua?');
            if (reason === null) return;
            try { await API.vaccines.schedules.skip(s.id, reason); showToast('Da bo qua'); await loadVaccines(); }
            catch(e) { showToast(e.message, 'error'); }
        }

        async function resolveNote(n) {
            try { await API.healthNotes.resolve(n.id); showToast('Da giai quyet'); await loadHealth(); }
            catch(e) { showToast(e.message, 'error'); }
        }

        // Stage derive tu day_age (backend compute_stage) — cot cycles.stage
        // bi dong bang luc tao, khong dung.
        const STAGE_LABELS = { chick: 'Um', starter: 'Choai', grower: 'Tang truong', finisher: 'Vo beo' };
        function stageLabel(s) { return STAGE_LABELS[s] || s || '-'; }

        // Form xuat ban — truoc day SPA khong co cho nao ghi phieu ban
        // (API.care.logSale co san nhung khong UI nao goi) → care_sales = 0
        // toan he thong, doanh thu chi con nam trong notes nhu C15.
        const saleForm = reactive({
            sale_date: todayLocal(),
            count: null, total_weight: null, unit_price: null,
            buyer: '', notes: '',
        });
        const saleSubmitting = ref(false);
        const saleAmount = computed(() => {
            const w = parseFloat(saleForm.total_weight);
            const p = parseFloat(saleForm.unit_price);
            return (w > 0 && p >= 0) ? Math.round(w * p) : null;
        });

        async function saveSale() {
            if (!saleForm.count || saleForm.count <= 0) { showToast('So con phai lon hon 0', 'error'); return; }
            if (!saleForm.sale_date) { showToast('Chon ngay ban', 'error'); return; }
            if (!cycle.value.barn_id) { showToast('Chua tai duoc thong tin dot nuoi', 'error'); return; }
            saleSubmitting.value = true;
            try {
                const payload = {
                    cycle_id: Number(props.id),
                    barn_id: cycle.value.barn_id,
                    sale_date: saleForm.sale_date,
                    count: Number(saleForm.count),
                };
                const w = parseFloat(saleForm.total_weight);
                const p = parseFloat(saleForm.unit_price);
                if (w > 0) payload.total_weight = w;
                if (p >= 0) payload.unit_price = p;
                if (saleAmount.value !== null) payload.total_amount = saleAmount.value;
                if (saleForm.buyer.trim()) payload.buyer = saleForm.buyer.trim();
                if (saleForm.notes.trim()) payload.notes = saleForm.notes.trim();
                await API.care.logSale(payload);
                showToast('Da luu phieu xuat ban');
                saleForm.count = null; saleForm.total_weight = null; saleForm.unit_price = null;
                saleForm.buyer = ''; saleForm.notes = '';
                // current_count vua bi tru → tai lai ca KPI header lan history
                await Promise.all([loadTab(), loadHeader()]);
            } catch(e) { showToast(e.message, 'error'); }
            finally { saleSubmitting.value = false; }
        }

        async function loadHeader() {
            try {
                const [c, d] = await Promise.all([
                    API.cycles.get(props.id),
                    API.cycles.dashboard(props.id).catch(() => null),
                ]);
                cycle.value = c || {};
                dash.value = d;
            } catch(e) { showToast(e.message, 'error'); }
        }

        onMounted(async () => {
            await loadHeader();
            loadTab();
        });

        return { cycle, dash, tab, history, columns, vaccineSchedules, healthNotes,
                 saleForm, saleSubmitting, saleAmount, saveSale,
                 loadTab, markVaccineDone, markVaccineSkip, resolveNote, stageLabel, fmtDate, fmtNum };
    },

    template: `
    <div>
        <div class="mb-4">
            <router-link to="/cycles" class="text-sm text-green-600 hover:underline">&larr; Dot nuoi</router-link>
            <h2 class="text-xl font-bold">{{ cycle.name || cycle.code || 'Dot nuoi' }}</h2>
        </div>

        <!-- KPI Cards -->
        <div class="grid grid-cols-2 md:grid-cols-4 gap-3 mb-4" v-if="dash">
            <div class="card text-center p-3">
                <div class="text-xs text-gray-500 uppercase">Con song</div>
                <div class="text-2xl font-bold text-green-600">{{ fmtNum(dash.alive_count) }}</div>
            </div>
            <div class="card text-center p-3">
                <div class="text-xs text-gray-500 uppercase">Ty le chet</div>
                <div class="text-2xl font-bold text-red-600">{{ fmtNum(dash.mortality_rate, 1) }}%</div>
            </div>
            <div class="card text-center p-3">
                <div class="text-xs text-gray-500 uppercase">Tong cam</div>
                <div class="text-2xl font-bold text-blue-600">{{ fmtNum(dash.total_feed_kg, 1) }}kg</div>
            </div>
            <div class="card text-center p-3">
                <div class="text-xs text-gray-500 uppercase">FCR</div>
                <div v-if="dash.fcr" class="text-2xl font-bold text-purple-600">{{ fmtNum(dash.fcr, 2) }}</div>
                <div v-else-if="dash.weight_age_days > 7" class="text-sm font-medium text-amber-600 mt-1">can cu {{ dash.weight_age_days }} ngay</div>
                <div v-else class="text-2xl font-bold text-purple-600">-</div>
            </div>
            <div class="card text-center p-3">
                <div class="text-xs text-gray-500 uppercase">Cam/con/ngay ({{ dash.feed_window_days || 7 }} ngay)</div>
                <div class="text-xl font-bold">{{ dash.feed_per_bird_day ? fmtNum(dash.feed_per_bird_day, 0) + 'g' : '-' }}</div>
                <div v-if="dash.feed_window_days" class="text-xs text-gray-400 mt-0.5">{{ dash.feed_days_recorded }}/{{ dash.feed_window_days }} ngay co ghi</div>
            </div>
            <div class="card text-center p-3">
                <div class="text-xs text-gray-500 uppercase">TB trong luong</div>
                <div class="text-xl font-bold">{{ dash.latest_weight ? fmtNum(dash.latest_weight.avg_weight, 0) + 'g' : '-' }}</div>
            </div>
            <div class="card text-center p-3">
                <div class="text-xs text-gray-500 uppercase">Chet hom nay</div>
                <div class="text-xl font-bold text-red-500">{{ fmtNum(dash.today_deaths) }}</div>
            </div>
            <div class="card text-center p-3">
                <div class="text-xs text-gray-500 uppercase">Cam hom nay</div>
                <div class="text-xl font-bold">{{ dash.today_feed_kg ? fmtNum(dash.today_feed_kg, 1) + 'kg' : '-' }}</div>
            </div>
        </div>

        <!-- Cycle Info -->
        <div class="card mb-4">
            <div class="grid grid-cols-2 md:grid-cols-4 gap-3 text-sm">
                <div><span class="text-gray-500">Giong:</span> {{ cycle.breed || '-' }}</div>
                <div><span class="text-gray-500">Bat dau:</span> {{ fmtDate(cycle.start_date) }}</div>
                <div><span class="text-gray-500">Ban dau:</span> {{ fmtNum(cycle.initial_count) }} con</div>
                <div><span class="text-gray-500">TT:</span>
                    <span :class="cycle.status==='active' ? 'text-green-600 font-medium' : 'text-gray-400'">
                        {{ cycle.status === 'active' ? 'Dang nuoi' : 'Ket thuc' }}
                    </span>
                </div>
                <div><span class="text-gray-500">Giai doan:</span>
                    <span v-if="cycle.stage && cycle.stage !== 'unknown'" class="cf-stage-badge" :class="cycle.stage">{{ stageLabel(cycle.stage) }}</span>
                    <span v-else>-</span>
                </div>
            </div>
        </div>

        <!-- Tabs -->
        <div class="flex gap-1 mb-4 flex-wrap">
            <button v-for="t in ['feed','death','medication','weight','sale','vaccine','health']" :key="t"
                    @click="tab=t; loadTab()"
                    :class="tab===t ? 'bg-green-600 text-white' : 'bg-gray-200'"
                    class="px-3 py-1.5 rounded-lg text-sm font-medium">
                {{ {feed:'Cho an', death:'Tu vong', medication:'Thuoc', weight:'Can', sale:'Ban', vaccine:'Vaccine', health:'Suc khoe'}[t] }}
            </button>
        </div>

        <!-- Sale entry form (tab sale) -->
        <div v-if="tab==='sale'" class="card p-3 mb-3">
            <div class="text-sm font-bold mb-2">Ghi phieu xuat ban</div>
            <div class="grid grid-cols-2 md:grid-cols-3 gap-2">
                <label class="block text-xs text-gray-500">Ngay ban *
                    <input v-model="saleForm.sale_date" type="date" class="form-input w-full mt-0.5" required>
                </label>
                <label class="block text-xs text-gray-500">So con *
                    <input v-model="saleForm.count" type="number" min="1" class="form-input w-full mt-0.5" required>
                </label>
                <label class="block text-xs text-gray-500">Tong kg
                    <input v-model="saleForm.total_weight" type="number" min="0" step="0.1" class="form-input w-full mt-0.5">
                </label>
                <label class="block text-xs text-gray-500">Gia/kg (VND)
                    <input v-model="saleForm.unit_price" type="number" min="0" class="form-input w-full mt-0.5">
                </label>
                <label class="block text-xs text-gray-500">Nguoi mua
                    <input v-model="saleForm.buyer" type="text" maxlength="200" class="form-input w-full mt-0.5">
                </label>
                <label class="block text-xs text-gray-500">Ghi chu
                    <input v-model="saleForm.notes" type="text" maxlength="500" class="form-input w-full mt-0.5">
                </label>
            </div>
            <div class="flex items-center justify-between mt-2">
                <div class="text-sm text-gray-600">Thanh tien: <strong>{{ saleAmount !== null ? fmtNum(saleAmount) + ' VND' : '-' }}</strong></div>
                <button @click="saveSale" :disabled="saleSubmitting" class="btn btn-primary btn-sm">
                    {{ saleSubmitting ? 'Dang luu...' : 'Luu phieu ban' }}
                </button>
            </div>
        </div>

        <!-- History Table (feed/death/medication/weight/sale) -->
        <div v-if="['feed','death','medication','weight','sale'].includes(tab)">
            <div v-if="history.length" class="card overflow-x-auto">
                <table class="w-full text-sm">
                    <thead><tr class="text-left border-b">
                        <th class="pb-2">Ngay</th>
                        <th v-for="col in columns" :key="col.key" class="pb-2">{{ col.label }}</th>
                    </tr></thead>
                    <tbody>
                        <tr v-for="h in history" :key="h.id" class="border-b last:border-0">
                            <td class="py-1.5">{{ fmtDate(h.feed_date || h.death_date || h.med_date || h.weigh_date || h.sale_date || h.created_at) }}</td>
                            <td v-for="col in columns" :key="col.key">{{ col.fmt ? col.fmt(h[col.key]) : (h[col.key] ?? '-') }}</td>
                        </tr>
                    </tbody>
                </table>
            </div>
            <div v-else class="text-center text-gray-400 py-8">Chua co du lieu</div>
        </div>

        <!-- Vaccine Schedule -->
        <div v-if="tab==='vaccine'">
            <div v-if="vaccineSchedules.length" class="card overflow-x-auto">
                <table class="w-full text-sm">
                    <thead><tr class="text-left border-b">
                        <th class="pb-2">Ngay</th><th class="pb-2">Tuoi</th><th class="pb-2">Vaccine</th><th class="pb-2">Cach</th><th class="pb-2">TT</th><th class="pb-2"></th>
                    </tr></thead>
                    <tbody>
                        <tr v-for="s in vaccineSchedules" :key="s.id" class="border-b last:border-0" :class="s.done ? 'opacity-50' : ''">
                            <td class="py-1.5">{{ fmtDate(s.scheduled_date) }}</td>
                            <td class="font-mono">{{ s.day_age_target || '-' }}</td>
                            <td class="font-medium">{{ s.vaccine_name }}</td>
                            <td>{{ s.method || '-' }}</td>
                            <td>
                                <span v-if="s.done" class="px-2 py-0.5 bg-green-100 text-green-700 rounded text-xs">OK</span>
                                <span v-else-if="s.skipped" class="px-2 py-0.5 bg-gray-100 text-gray-500 rounded text-xs">Skip</span>
                                <span v-else class="px-2 py-0.5 bg-yellow-100 text-yellow-700 rounded text-xs">Chua</span>
                            </td>
                            <td class="text-right">
                                <template v-if="!s.done && !s.skipped">
                                    <button @click="markVaccineDone(s)" class="text-green-600 text-xs mr-1">Done</button>
                                    <button @click="markVaccineSkip(s)" class="text-gray-500 text-xs">Skip</button>
                                </template>
                            </td>
                        </tr>
                    </tbody>
                </table>
            </div>
            <div v-else class="text-center text-gray-400 py-8">Chua co lich vaccine</div>
        </div>

        <!-- Health Notes -->
        <div v-if="tab==='health'">
            <div v-if="healthNotes.length" class="space-y-2">
                <div v-for="n in healthNotes" :key="n.id" class="card p-3" :class="n.resolved ? 'opacity-50' : ''">
                    <div class="flex justify-between items-start">
                        <div>
                            <span class="text-xs text-gray-500">{{ fmtDate(n.recorded_at || n.created_at) }}</span>
                            <span v-if="n.day_age" class="text-xs ml-2 text-green-700 font-mono">D{{ n.day_age }}</span>
                            <span v-if="n.severity" class="ml-2 px-2 py-0.5 rounded text-xs"
                                  :class="n.severity==='high' ? 'bg-red-100 text-red-700' : n.severity==='medium' ? 'bg-yellow-100 text-yellow-700' : 'bg-blue-100 text-blue-700'">
                                {{ n.severity }}
                            </span>
                            <span v-if="n.resolved" class="ml-2 px-2 py-0.5 bg-green-100 text-green-700 rounded text-xs">Resolved</span>
                        </div>
                        <button v-if="!n.resolved" @click="resolveNote(n)" class="text-green-600 text-xs">Giai quyet</button>
                    </div>
                    <p class="mt-1 text-sm">{{ n.symptoms || '-' }}</p>
                </div>
            </div>
            <div v-else class="text-center text-gray-400 py-8">Chua co ghi chu suc khoe</div>
        </div>
    </div>`
};
