/**
 * Admin console — MỘT trang hợp nhất với tabs (operator chốt 27/11).
 *
 * Vỏ tab mount trực tiếp 7 module page (đều export default component Vue —
 * không build step). Tab state sync vào hash query (#/admin?tab=ledger) để
 * deep-link được, nhớ tab cuối vào localStorage.
 */
import Overview from './admin-dashboard.js';
import Consumption from './admin-consumption.js';
import Medications from './admin-medications.js';
import Catalog from './admin-catalog.js';
import Ledger from './admin-ledger.js';
import Analysis from './admin-analysis.js';
import Warehouse from './admin-warehouse.js';
import Workbench from './admin-workbench.js';

const TAB_KEY = 'cfarm_admin_tab';
const TABS = [
    { key: 'overview', label: 'Tổng quan', comp: 'tab-overview' },
    { key: 'consumption', label: 'Tiêu thụ', comp: 'tab-consumption' },
    { key: 'medications', label: 'Thuốc', comp: 'tab-medications' },
    { key: 'catalog', label: 'Danh mục', comp: 'tab-catalog' },
    { key: 'ledger', label: 'Kế toán', comp: 'tab-ledger' },
    { key: 'analysis', label: 'Phân tích', comp: 'tab-analysis' },
    { key: 'warehouse', label: 'Gương kho', comp: 'tab-warehouse' },
    { key: 'workbench', label: 'Workbench', comp: 'tab-workbench' },
];
const VALID = new Set(TABS.map(t => t.key));

export default {
    components: {
        'tab-overview': Overview,
        'tab-consumption': Consumption,
        'tab-medications': Medications,
        'tab-catalog': Catalog,
        'tab-ledger': Ledger,
        'tab-analysis': Analysis,
        'tab-warehouse': Warehouse,
        'tab-workbench': Workbench,
    },
    setup() {
        const route = VueRouter.useRoute();
        const router = VueRouter.useRouter();

        const initial = (() => {
            const fromUrl = route.query.tab;
            if (fromUrl && VALID.has(fromUrl)) return fromUrl;
            const last = localStorage.getItem(TAB_KEY);
            return VALID.has(last) ? last : 'overview';
        })();

        const activeKey = Vue.computed(() => {
            const q = route.query.tab;
            return q && VALID.has(q) ? q : initial;
        });

        function setTab(key) {
            if (key === activeKey.value) return;
            localStorage.setItem(TAB_KEY, key);
            router.replace({ path: '/admin', query: { tab: key } });
        }

        const tabs = TABS;
        return { tabs, activeKey, setTab };
    },
    template: `
<div class="page">
  <div class="page-header">
    <h2 class="page-title">🛠️ Admin</h2>
  </div>

  <div class="cf-tabs">
    <button v-for="t in tabs" :key="t.key" @click="setTab(t.key)"
            class="cf-tab-btn" :class="{ active: activeKey === t.key }">{{ t.label }}</button>
  </div>

  <component :is="'tab-' + activeKey" :key="activeKey" />
</div>`,
};
