import { api } from "../api.js";
const { ref, onMounted } = Vue;
export const EnvsView = {
  // gbf05：更名即映射键漂移，原地改 code 并在同一把「映射漂移互斥」下留台账，
  // 不再 INSERT 新环境行把 flag_rules 等跨表 env_id 留在旧 id。
  setup() {
    const items = ref([]); const err = ref(""); const msg = ref("");
    const renameId = ref(2); const newCode = ref(""); const busy = ref(false);
    async function reload() {
      try { items.value = (await api("/api/envs")).items || []; }
      catch (e) { err.value = e.message || String(e); }
    }
    async function rename() {
      err.value = ""; msg.value = ""; busy.value = true;
      try {
        const res = await api(`/api/envs/${renameId.value}/rename`, {
          method: "POST",
          body: JSON.stringify({ new_code: newCode.value }),
        });
        msg.value = res.unchanged
          ? "编码未变化"
          : `已原地漂移 ${res.old_code} → ${res.new_code}，跨表外键不悬空（rules_migrated=${res.rules_migrated}）`;
        newCode.value = "";
        await reload();
      } catch (e) { err.value = e.message || String(e); }
      finally { busy.value = false; }
    }
    onMounted(reload);
    return { items, err, msg, renameId, newCode, busy, rename, reload };
  },
  template: `
  <div class="grid">
    <div class="panel span-5">
      <h2>环境映射键更名</h2>
      <p class="hint">环境 code 是求值解析 env 的映射键。更名原地更新并写 key_mappings 台账；主键不变，规则/发布/历史/覆盖等跨表账无需改 id。若历史埋雷已造成 old_slot/new_slot 双行漂移，请到规则/求值/总览页点「同事务联迁」。</p>
      <div class="field"><label>环境ID</label><input type="number" v-model.number="renameId" /></div>
      <div class="field"><label>新编码 new_slot</label><input v-model="newCode" placeholder="例如 pre / new_slot" /></div>
      <button class="btn" :disabled="busy" @click="rename">{{ busy ? '提交中…' : '原地更名（映射键漂移）' }}</button>
      <p class="muted" v-if="msg">{{ msg }}</p>
      <div class="err" v-if="err">{{ err }}</div>
    </div>
    <div class="panel span-7">
      <h2>环境目录</h2>
      <table>
        <thead><tr><th>ID</th><th>代码（映射键）</th><th>名称</th><th>风险等级</th></tr></thead>
        <tbody><tr v-for="it in items" :key="it.id">
          <td>{{ it.id }}</td><td><code>{{ it.code }}</code></td><td>{{ it.title }}</td><td>{{ it.risk_level }}</td>
        </tr></tbody>
      </table>
    </div>
  </div>`
};
