import { api } from "./api.js";
const { ref, computed, onMounted } = Vue;

// gbf05 五页共用的「映射键同源」条：数据来自 /api/map-drift/status，
// 联迁按钮走甲路径同事务接口，成功后 emit repaired 让各页重拉本页数据。
// 这不是角标动画：漂移对、跨表挂旧键计数与联迁动作全部来自后端账实联查。
export const MapDriftBanner = {
  name: "MapDriftBanner",
  emits: ["repaired"],
  setup(_props, { emit }) {
    const status = ref(null);
    const me = ref(null);
    const busyKey = ref("");
    const err = ref("");
    const msg = ref("");

    async function reload() {
      try { status.value = await api("/api/map-drift/status"); }
      catch (e) { status.value = null; }
    }
    async function loadMe() {
      try { me.value = await api("/api/me"); } catch { me.value = null; }
    }
    const canWrite = computed(() => {
      const role = me.value ? me.value.role : "";
      return role === "admin" || role === "writer";
    });
    async function repair(p) {
      err.value = ""; msg.value = "";
      busyKey.value = p.old_key + ">" + p.new_key;
      try {
        const res = await api("/api/map-drift/repair", {
          method: "POST",
          body: JSON.stringify({ old_key: p.old_key, new_key: p.new_key }),
        });
        msg.value = `已同票联迁 ${res.old_key} → ${res.new_key}（${res.migrated_total || 0} 行跨表归位）`;
        await reload();
        emit("repaired", res);
      } catch (e) {
        err.value = e.message || String(e);
      } finally {
        busyKey.value = "";
      }
    }
    onMounted(() => { reload(); loadMe(); });
    return { status, me, canWrite, busyKey, err, msg, reload, repair };
  },
  template: `
  <div class="panel span-12" style="margin-bottom:0.9rem" v-if="status">
    <div style="display:flex;align-items:center;gap:0.6rem;flex-wrap:wrap">
      <strong>映射键同源</strong>
      <span class="pill" v-if="status.aligned">已对齐 · 列表与求值同源</span>
      <span class="pill danger" v-else>检测到 {{ status.drift_pairs }} 处键漂移 · {{ status.formal_on_old_key }} 条正式规则仍挂旧键</span>
      <button class="btn secondary" style="margin-left:auto" @click="reload">复检漂移</button>
    </div>
    <div v-if="!status.aligned" style="margin-top:0.6rem">
      <table>
        <thead><tr><th>旧键 old_slot</th><th>新键 new_slot</th><th>跨表挂旧键行数</th><th>来源</th><th></th></tr></thead>
        <tbody>
          <tr v-for="(p,i) in status.pairs.filter(x=>x.pending)" :key="i">
            <td><code>{{ p.old_key }}</code></td>
            <td><code>{{ p.new_key }}</code></td>
            <td>{{ p.rows_on_old_total }} <span class="muted" v-if="p.formal_on_old_key">（正式规则 {{ p.formal_on_old_key }}）</span></td>
            <td class="muted">{{ p.source }}</td>
            <td>
              <button class="btn"
                v-if="canWrite"
                :disabled="busyKey===(p.old_key+'>'+p.new_key)"
                @click="repair(p)">
                {{ busyKey===(p.old_key+'>'+p.new_key) ? '联迁中…' : '漂移检测 + 同事务联迁（甲）' }}
              </button>
              <span class="muted" v-else>只读账号不可联迁</span>
            </td>
          </tr>
        </tbody>
      </table>
      <p class="hint">甲路径：漂移检测与映射联迁同一事务、同票跨表联查账实；撞约束则整体回滚，正式区零增。争用时败方 409 且零正式改。</p>
    </div>
    <p class="muted" v-if="msg" style="margin-top:0.4rem">{{ msg }}</p>
    <p class="err" v-if="err">{{ err }}</p>
  </div>`
};
