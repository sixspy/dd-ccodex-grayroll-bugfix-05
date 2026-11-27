# 灰度发布台（grayroll）

**所属领域：应用开发 · 子方向：全栈开发**

全栈产品：功能开关登记 → 环境绑定 → 人群圈选 → 灰度规则 → 发布生效 → 紧急熔断 → 单点覆盖 → 变更历史 → 在线求值。

## 骨架一句话

功能开关按环境配置灰度比例与人群，发布须版本落库才能生效，紧急熔断与变更历史同源。

## H3 切口候选（写路径互斥 · 须择一）

1. **发布生效**：同事务写入正式生效配置并升版本锁旧版，或只写影子发布草案、升正时原子落正式区（正式区升正前零改）。
2. **紧急熔断**：同事务立即写正式关闭并记变更，或影子紧急草案确认后原子熔断。
3. **人群绑定**：同事务写正式人群规则，或影子绑定草案升正。

正确性口径只能走甲乙中的一种且两边不得混用。

## 一键起环境

```bash
docker compose up -d --build
```

浏览器：http://localhost:11720

- `admin` / `admin123`（管理员）
- `writer` / `writer123`（发布员）
- `viewer` / `viewer123`（只读）

## 本地开发

```powershell
cd projects/17-grayroll
$env:PYTHONPATH="backend"
python -m uvicorn app:app --app-dir backend --reload --port 8020
python -m pytest
python scripts/count_loc.py
```

## 空桩

- 远程配置推送（`remote_push`）
- 实验平台桥接（`experiment_bridge`）

接口固定返回 501，题面可点名。

## grayroll-bugfix-05 · 映射键漂移（甲路径）

规则页映射键从 `old_slot` 漂到 `new_slot` 后，列表仍显示旧键、求值按新键读空；
埋雷点是展示层各读面（规则/求值/历史/发布/总览）未随映射表联迁。环境 code
（`environments.code`）就是求值把 `env_code` 解析成 `env_id` 的映射键。

- 埋雷旧实现：`POST /api/envs/{id}/rename` 只 INSERT 新环境行、把旧 code 改成
  `<code>__old`，却不迁 `flag_rules.env_id` 等跨表账。现已改为「映射漂移互斥」下
  原地改 code（主键稳定，跨表外键不悬空），并写 `key_mappings` 台账。
- 甲路径（本班封死，不混乙影子草案）：`POST /api/map-drift/repair`
  （别名 `/migrate`、`/api/mapping/*`、`/api/map-key-drift/*`）在**同一事务**内
  做漂移检测 + 跨所有带 `env_id` 账表的联迁 + 同票 `map_drift_tickets`，并联查
  跨表账实（旧 id 零残留）后才提交；撞唯一约束/联查失败整体回滚，正式区零增。
- 互斥：全局锁键 `map-key-drift`（别名 `map-drift`），持有者令牌 + 原子条件
  UPSERT；并发两路恰好一路 200，败方 409 且 `detail.formal_changed=false`。
  同票重复联迁返回 `map_drift_already_committed`(409)，保证败方正式零增。
- 五个读面共用 `map_drift_svc.alignment_snapshot/detect_drift` 同源结论，返回
  `mapping.aligned`（总览为 `map_drift`/`mapping`），列表行带
  `canonical_env_code`、`mapping_stale`；求值返回 `canonical_env_code`、
  `mapping_aligned`。五页（规则/求值/历史/发布/总览）接入同一个
  `map_drift_banner.js`，可在页内直接做同事务联迁并联动重拉，不是角标动画。

复现与验收：

```bash
# 三红文件（先见红，修复后转绿），彼此独立库
PYTHONPATH=backend python -m pytest \
  tests/gbf05_map_drift_red.py tests/gbf05_map_list_fake.py tests/gbf05_map_race.py

# 并发双请求决斗（标准库脚本，可直接用系统 python3）
python scripts/duel_map_key_drift.py --base-url http://127.0.0.1:8020
# 或无扩展名入口 / 可执行 shebang：
python scripts/duel_map_key_drift
```

夹具见 `fixtures/map_drift_case.json`（「映射已漂列表仍旧」），
`POST /api/map-drift/duel-setup` 可幂等布置同一漂移态。登录与 Bearer token
机制未改，登录保持。
