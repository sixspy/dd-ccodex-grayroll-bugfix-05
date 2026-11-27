import { api } from "../api.js";
import { MapDriftBanner } from "../map_drift_banner.js";
const { ref, onMounted } = Vue;
export const EvaluateView = {
  components: { MapDriftBanner },
  setup() {
    const form = ref({ flag_key: "checkout.new_pay", env_code: "prod", subject_key: "u-1001" });
    const result = ref(null); const board = ref(null); const err = ref("");
    const envCodes = ref(["dev", "staging", "prod"]);
    async function loadEnvs() {
      try { envCodes.value = (await api("/api/envs")).items.map(e => e.code); } catch {}
    }
    async function reloadBoard() { board.value = await api("/api/evaluate/board"); }
    async function reloadAll() { await loadEnvs(); await reloadBoard(); }
    async function run() {
      err.value = "";
      try { result.value = await api("/api/evaluate", { method: "POST", body: JSON.stringify(form.value) }); }
      catch (e) { err.value = e.message || String(e); }
    }
    onMounted(reloadAll);
    return { form, result, board, err, envCodes, run, reloadBoard, reloadAll };
  },
  template: `
  <div class="grid">
    <map-drift-banner @repaired="reloadAll" />
    <div class="panel span-5">
      <h2>在线求值</h2>
      <p class="hint">求值与规则列表共用同一映射源；漂移联迁后按 new_slot 即可读到正式规则。</p>
      <div class="field"><label>开关键</label><input v-model="form.flag_key" /></div>
      <div class="field"><label>环境（映射键）</label>
        <select v-model="form.env_code">
          <option v-for="c in envCodes" :key="c" :value="c">{{ c }}</option>
        </select>
      </div>
      <div class="field"><label>主体键</label><input v-model="form.subject_key" /></div>
      <button class="btn" @click="run">求值</button>
      <div class="err" v-if="err">{{ err }}</div>
      <div v-if="result" style="margin-top:0.8rem">
        <p class="muted">
          规范环境键 <code>{{ result.canonical_env_code || form.env_code }}</code>
          <span class="pill" :class="result.mapping_aligned ? '' : 'danger'">
            {{ result.mapping_aligned ? '映射同源' : '映射漂移' }}
          </span>
          <span v-if="result.mapping_redirect">（旧键 {{ result.mapping_redirect.from_key }} 已溯源至 {{ result.mapping_redirect.to_key }}）</span>
        </p>
        <pre>{{ result }}</pre>
      </div>
    </div>
    <div class="panel span-7">
      <h2>正式规则板
        <span class="pill" :class="board?.mapping?.aligned ? '' : 'danger'">
          {{ board?.mapping ? (board.mapping.aligned ? '映射同源' : '旧键漂移') : '…' }}
        </span>
      </h2>
      <table v-if="board">
        <thead><tr><th>开关</th><th>环境(同源键)</th><th>类型</th><th>%</th><th>版本</th></tr></thead>
        <tbody>
          <tr v-for="(r,i) in board.rules" :key="i">
            <td>{{ r.flag_key }}</td><td><code>{{ r.env_code }}</code></td><td>{{ r.kind }}</td><td>{{ r.percent }}</td><td>v{{ r.version }}</td>
          </tr>
        </tbody>
      </table>
      <button class="btn secondary" style="margin-top:0.7rem" @click="reloadBoard">刷新</button>
    </div>
  </div>`
};
