import { api } from "../api.js";
import { MapDriftBanner } from "../map_drift_banner.js";
const { ref, onMounted } = Vue;
export const HistoryView = {
  components: { MapDriftBanner },
  setup() {
    const items = ref([]); const mapping = ref({ aligned: true }); const err = ref("");
    async function reload() {
      try {
        const res = await api("/api/history");
        items.value = res.items || [];
        mapping.value = res.mapping || { aligned: true };
      }
      catch (e) { err.value = e.message || String(e); }
    }
    onMounted(reload);
    return { items, mapping, err, reload };
  },
  template: `
  <div class="grid">
    <map-drift-banner @repaired="reload" />
    <div class="panel span-12">
      <h2>变更历史
        <span class="pill" :class="mapping.aligned ? '' : 'danger'">{{ mapping.aligned ? '映射同源' : '旧键漂移' }}</span>
      </h2>
      <p class="hint">映射联迁同事务更新 history.env_id，历史行 JOIN 出的环境键与规则列表、求值同源。</p>
      <div class="err" v-if="err">{{ err }}</div>
      <table>
        <thead><tr><th>时间动作</th><th>开关</th><th>环境(同源键)</th><th>详情</th><th>操作者</th></tr></thead>
        <tbody>
          <tr v-for="it in items" :key="it.id">
            <td>{{ it.action }}</td><td>{{ it.flag_key || '-' }}</td>
            <td><code>{{ it.canonical_env_code || it.env_code || '-' }}</code></td>
            <td>{{ it.detail }}</td><td>{{ it.actor }}</td>
          </tr>
        </tbody>
      </table>
      <button class="btn secondary" style="margin-top:0.7rem" @click="reload">刷新</button>
    </div>
  </div>`
};
