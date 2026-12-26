# v4.0-Shadow 双轨实时获客与动态种树执行计划

> **文档状态**：实施中（Phase 1 / Phase 2 / Phase 3 / Phase 4 已完成并通过审查修复；Phase 4 UI 可视化/英文（中文）/节点拖拽 1e5cdb5；Phase 4.1 DeepSeek Search 兜底 + 总控驾驶舱改版 4c902e8；晚间审查修复 13 条 c82832f；情报雷达兜底 47bb84c；Phase 4.2 Autopilot 全自动闭环 + 质量门禁 596e8cc；12-25 代码审查 11 条 4224a73；reply_sync v2 f0decee）
> **制定日期**：2026-12-23  
> **核心目标**：在不影响现有 Hermes 定时任务稳定产出的前提下，通过物理隔离的「影子轨（Shadow Mode）」跑通**动态种新树 + 外部情报雷达 + 本地实时 Worker**，达标后再平滑切出卡并解耦 Hermes 定时。

---

## 一、五条不可突破的硬红线

1. **物理双库隔离**
   - 独立影子库：`02-线索/shadow_leads.db`（已被 `.gitignore` 排除，不入 git）。
   - 影子轨对生产主库 `02-线索/leads.db` 全程强制只读（SQLite `mode=ro` + `PRAGMA query_only=ON`），仅单向汲取赢家经验、真实反馈、已入库域名黑名单和竞品断货记录，绝不反向写入。
2. **Hermes 定时任务零改动**
   - 现有 `jobs.json` 与 `mode.json` 原样不动，早班日更、开发信、下午蓄水班、周一缺货巡检、三日复盘继续稳定产出。
3. **硬关出卡与发信**
   - 影子轨严禁调用 `daily_card.py`、`outreach_push.py` 或任何 IMAP/SMTP 推信接口；仅在工作台「影子视图」生成只读模拟卡供人工验收。
4. **Reoon 零碎余量四道安全阀**
   - **时段隔离**：仅允许每日 `15:00–23:30` 运行抽验，完全错开主轨 07:00 与 13:00 高峰。
   - **只吃日额**：开启 `--daily-only`（与 `--allow-instant` 互斥），绝不消耗一次性即时包 `remaining_instant_credits`。
   - **强留底仓**：3 把 Key 实时日额合计必须保留 `>= 10` 条安全缓冲（`--reserve-daily 10`），单次抽验硬上限 `--budget 12`（约 3–4 家高潜新终端）。
   - **绝不动 Hunter**：Hunter 月度额度 100% 留给主轨。
5. **合规与禁区继承**
   - 继承主轨全部红线：不碰飞特（FEETECH）欧洲存量经销商、不主动开发敏感无人机业务、纯表单域不猜前缀。

---

## 二、分阶段施工进度与计划

### Phase 1：底层解耦与影子地基（已完成 ✅）

- **B 线（commit `9d7a24cd`，411 条断言 ✅）**
  - `tools/harvest_tavily.py`：新增 `--db`、`--exclude-db`（只读跨库主域去重）、`--batch-id N`（仅消费指定已审批批次词）。
  - `tools/enrich_candidates.py`、`classify.py`、`deep_probe.py`、`email_hunt.py`：统一新增 `--db` 支持，所有内部辅助连接接通传入库。
  - `tools/verify_api.py`：新增 `--db`、`--reserve-daily N`（底仓熔断）、`--daily-only`（与 `--allow-instant` 互斥）。
  - 同步更新 `README.md`、`docs/变更记录-2026-12-15.md`、`00-方案/14-日更管线.md`。
- **A 线（commit `dc74feb`，当时 651 条断言 ✅；Phase 2 后 665，Phase 3 审查修复后 697，Phase 4 + 审查修复 + UI 优化 723，Phase 4.1 后 743，雷达兜底后 748，Phase 4.2 Autopilot 后 767，12-25 代码审查修复后 775，reply_sync v2 后 798，ai_draft 防呆后 833，销售反馈客户对话 + 审计收口后 838，reply_sync v2.1 + 企邮手动往来 + 历史引用折叠后累计 876，代码审查 15 条修复后 885，商机 5 字段 + 回信公司级统计后 894，工作台 UI v1.2 视觉重做后 919，V4.3 A 线第一波后 948，第二波 2A/2B 后 1016，A 线 S4 收口 / N3-N4 审查修复 / UI 改造完成后 1026，run #2 deep_probe 收口 / 模拟卡背调待补后 1029）**
  - `tools/living_water.py`：修复引号单边截断 Bug，改为成对包裹且内部平衡时才剥离外层引号。
  - `workbench/shadow_db.py`：实现 `init_shadow_db()` 幂等建表（7 张兼容基础表 + `tree_nodes` / `intel_signals` / `shadow_jobs` 3 张核心表），已初始化 `02-线索/shadow_leads.db`（同步 3 树干 + 33 叶子 = 36 个基线节点）；封装 `get_main_ro_conn()` 与 4 个只读汲取函数。

---

### Phase 2：动态树谱 + 真正「种新树 / 开新枝 / 剪枝」（已完成 ✅ · A 线，commit `526c764`）

**落地结果（2026-12-23，commit `526c764`，workbench 665/0，invariants 411 ✅）**：

- 新建 `workbench/shadow_trees.py`：`build_forest()` 动态读取影子库全部树干/分支（移除硬编码 3 棵树），含 6 段漏斗、`health_score` / `suggested_weight` 与主库只读 `delivered/sent/replied` 参考基线；预置 `competitor / policy_expo / spec` 模板与 `create_tree_template()`；树谱管理 `create_trunk / create_branch / promote_node / prune_node / update_node_weight / update_node`（全部 `BEGIN IMMEDIATE` + slug 校验，重名 409）。
- 影子活水三模式 `fission / new_branch / new_tree`：活跃沙盒（`new_branch/new_tree/sandbox` 且 `approved/running`）≤2；跨库合并主库赢家 + feedback + 影子赢家、主库+影子 `query_queue` 去重、主库 0 产出 + 影子 `pruned/stopped` 避坑；Prompt 禁止强行用引号绑死 `servo motor`/`actuator`，优先行业产品词 + 商业实体锚点（manufacturer/OEM/studio/Hersteller/fabricant），内置 FEETECH 欧洲存量经销商与敏感军用无人机红线。
- 原子联动：`shadow_save_proposed_batch` 单事务写 `tree_nodes`（新树/新枝 sandbox）+ 批次 + `query_queue` + 事件；`shadow_promote_batch` 仅 `approved/running/evaluated` 并同步升级目标节点/树干 `sandbox→active`；`shadow_stop_batch(prune_node=True)` 止损剪枝；日志独立 `02-线索/_shadow_activity.jsonl`。
- 工作台新增 14 条 `/api/shadow/*` 路由（forest / trees / batches / propose / queries / approve / stop / promote / evaluate），全部自动 `shadow_db.init_shadow_db()`，绝不调用 `daily_card` / `outreach_push` / 邮件；现有 `/api/tree-graph`、`/api/living-water/*` 契约不变。
- `[M22]` 14 条覆盖：动态第 4 棵树 + 语义新枝 forest 渲染；`new_branch/new_tree` 提议→改词→批准→转正；`stop(prune_node=True)` 剪枝 + Prompt 避坑；主库 `query_queue` 跨库去重；生产 `leads.db` / `_activity.jsonl` 零改动。

**原目标**：打破原有 3 棵树硬编码限制，让系统能在影子库中长出第 4、第 5 棵新树干，并把「转正入谱 / 止损剪枝」做成真实数据闭环。

1. **动态树谱读写层（已落地 `workbench/shadow_trees.py`）**
   - 图谱与节点下拉框全部读 `shadow_leads.db` 的 `tree_nodes` 表渲染，移除 `TRUNK_ORDER` / `TRUNK_LABELS` 硬编码限制。
   - 支持 3 类预置新树模板：`competitor`（竞品替代树）、`policy_expo`（政策与展会机遇树）、`spec`（特种规格需求树），并允许自定义任意新树干。
2. **影子活水引擎升级（支持 3 种模式）**
   - `fission`：老枝多语种 / 细分子场景裂变。
   - `new_branch`：现有树干下开新枝，强制要求语义节点名（如 `industry/medical-sim · 医学仿真假人`），不再生成无含义临时编号。
   - `new_tree`：开辟全新树干并挂载首批验证枝干与 6 条沙盒词。
3. **转正入谱与止损剪枝闭环**
   - **转正（`promote`）**：将 `tree_nodes.status` 由 `sandbox` 升级为 `active`，成为常驻节点，可参与后续自动裂变。
   - **止损剪枝（`stop / prune`）**：将节点标记为 `pruned` 并记录避坑摘要，后续生词 Prompt 自动读取避开同类废枝。
   - **节点健康分**：按 6 段漏斗（新域 → 存活终端 → 官网出邮 → Reoon 抽验有效率）自动计算节点权重建议。

---

### Phase 3：外部情报雷达 + 本地实时 Worker（已完成 ✅ · A 线，commit `2839a51`；审查修复 `186365b`）

**落地结果（2026-12-23，commit `2839a51`；审查修复 `186365b`，workbench 697/0，invariants 411 ✅）**：

- **树谱增强（`workbench/shadow_trees.py`）**：`create_branch` 支持 `parent_id` 指向已有 `branch/sub_branch/leaf` → 3–4 层递归 `sub_branch`（`industry/animatronics/de-sfx → .../sound`）；`build_forest` 按 `parent_id` 递归组装并向上汇总（保留 `direct_metrics` + `aggregate_metrics` / `metrics_with_children` / `funnel_with_children`）；`prune_type=pruned_query`（仅失败词入 `lexical_avoid_queries` 词法避坑，不封杀赛道）/ `pruned_niche`（赛道避坑，Prompt 规避）；`evaluate_batch` 输出 `lone_star_buds`；新增 `graft_bud`（孤星芽嫁接 sandbox + 原赢家种子）、`wake_node`（休眠枝唤醒回 sandbox + 审计）。
- **外部情报雷达（`tools/intel_radar.py`）**：4 路信号 `stock_out / policy / expo / winner_review`；Tavily 硬上限 4 次；按 `url` 或 `source_type+title` 去重；`dry_run` 不写库；`propose_from_signal` 支持 `new_tree / new_branch / wake_dormant`（原文链接、五问假设、最多 6 条去重词），仅落 `proposed + pending_approval`；已 proposed 信号 409 守卫在调 LLM 之前；信号状态更新与批次/节点/query 通过 `shadow_save_proposed_batch(..., before_commit=...)` 同一事务；外部内容进 Prompt 前清洗并包 `<untrusted_reference>`；Tavily/主库只读异常返回 `warnings` + `degraded`。
- **本地实时 Worker（`workbench/shadow_worker.py`）**：`tools/workbench.py --no-shadow-worker` 开关；8787 lifespan 挂载 `shadow-worker` 守护线程；独立 `02-线索/.shadow_worker.lock` 串行消费 `shadow_jobs`（queued→running→done/failed，日志/耗时落 `log_text/result_json`，审计 `_shadow_activity.jsonl`）；`run_batch` 5 步强制 `--db shadow` + `harvest --exclude-db --batch-id` + 影子 DeepSeek 背调 ≤15 + `evaluate_batch`；`verify_surplus` 15:00–23:30 门禁 + 日额 ≤10 熔断 + `verify_api --phase a --daily-only --reserve-daily 10 --budget 12`；`radar_scan`（周一/四 10:30 或手动）；每日 15:30 幂等入队；`GET /api/shadow/status` 返回 Worker 运行态 + 队列数 + Reoon 3 key 日额与底仓线。
- **工作台 API**：新增 `POST /api/shadow/trees/{node_id:path}/graft|wake`、`GET /api/shadow/radar/signals`、`POST /api/shadow/radar/scan`、`POST /api/shadow/radar/signals/{id}/propose`、`POST /api/shadow/batches/{id}/run`、`GET /api/shadow/jobs` / `{job_id}`、`POST /api/shadow/verify-surplus`、`GET /api/shadow/status`；`approve` 支持 `run_now`；`prune` 支持 `prune_type`；全部自动 `init_shadow_db()`，不调用 `daily_card` / `outreach_push` / 邮件。
- **验收**：`[M23]` 20 条 + 审查修复回归 12 条（合计 32 条）→ workbench **697 通过 / 0 失败**；`[M23]` 覆盖递归子枝/漏斗汇总、剪枝分型+孤星芽+graft+wake、雷达 4 路去重与提案、Worker 传参、时段/日额门禁、生产指纹零改动；`test_invariants 411 ✅`、`health_check ✅`、`py_compile` OK。OCR 4 组审查 14 条（无 P0）已全部处理；commit `2839a51` + `186365b`；未 push、未重启 8787（留待 Phase 4 统一验收）。

**原目标**：打破“闭关锁国”，结合旧树经验与外部实事/政策/竞品断货自动出种树提案，并脱离 Hermes 定时实现事件驱动秒级执行。

1. **外部情报雷达（`tools/intel_radar.py`）**
   - 汇聚 4 路信号落入 `intel_signals`：
     1. **竞品断货信号**：只读读取主库 `stock_events` 新增断货记录（零成本复用）。
     2. **政策与供应链实事**：Tavily 定向扫描欧美机电/机器人关税变动、本土制造补贴、产业链转移热点。
     3. **行业新锐与展会名录**：Tavily 定向扫描近期欧美专业展（Automatica、IMSH、IAAPA 等）与新兴硬件项目。
     4. **旧树赢家复盘**：只读结合主库 `feedback` 真实回信痛点做交叉匹配。
   - **自动起草种树提案**：DeepSeek 综合内外信号生成 1–2 份「种新树 / 开新枝提案」（附原文链接、假设与 6 条验证词），落 `proposed` 态并在工作台亮红点提醒，不经批准不耗采集额度。
2. **本地实时 Worker（`workbench/shadow_worker.py`）**
   - 内置进 `8787` 工作台后台线程（复用 `:35` 自动同步守护模式，提供 `--no-shadow-worker` 开关），采用**单任务串行队列 + 独立锁文件**防并发冲突。
   - **批准即秒跑**：在影子控制台点「批准并立即执行」→ 串行拉起 `harvest_tavily(--db shadow --exclude-db leads.db --batch-id N)` → `enrich_candidates` → `classify` → `deep_probe` → `email_hunt` → 轻量背调（`f_what / f_hook / f_pain`）→ 自动刷新漏斗与诊断。
   - **零碎 Reoon 余量抽验**：每日 `15:30`（或 15:00 后手动触发），探测 3 把 Key 日额合计 `> 10` 时，挑 Top 3–4 家已过背调且带公开邮箱的新终端，执行 `verify_api(--db shadow --daily-only --reserve-daily 10 --budget 12)` 并回刷节点有效邮率。

---

### Phase 4：工作台「影子实验室」视图 + 虚拟模拟卡 + 人工晋升通道（已完成 ✅ · A 线，commit `37bbd51`；审查修复 `dbd4f79`；UI 可视化/拖拽 `1e5cdb5`；Phase 4.1 联网兜底/总控改版 `4c902e8`）

**目标**：可视化双循环全貌，支持人工验收虚拟模拟卡并将优质线索单向反哺主库。

**落地结果（2026-12-23 commit `37bbd51`；2026-12-24 审查修复 `dbd4f79` + UI 优化 `1e5cdb5` + Phase 4.1 `4c902e8` + c82832f + 47bb84c + Phase 4.2 `596e8cc`；12-25 代码审查 `4224a73` + reply_sync v2 `f0decee` + ai_draft 防呆 `c99517f` + 销售反馈客户对话 `d27c6c2` + 审计收口 `66a76fc` + reply_sync v2.1 `f38a7dc` + 企邮手动往来 `19c2761` + 历史引用折叠 `4febe34` + 代码审查修复 `d6cf250` + 商机 5 字段/公司级统计 `5b1643e` + B 线库存口径 `3908366` + B 线 V4.3 第一枪 `d8dd9a6` + H1 数据层 `bfc820b` + 工作台 UI v1.2 视觉重做 `cf227d3` + A 线 V4.3 第一波 `3d161f9` + ANSI 清理 `24b13d0` + A 线 V4.3 2A `199f337` + 2B `fd76e0a` + S4 收口 `8e7601e` + A 线 N3/N4 审查修复 `53936e4` + UI 改造完成 `b0fc602` + C01 同步 + run #2 收口 `5bd861c` + 模拟卡背调待补 `2d83377`；workbench 1029/0，invariants 480 ✅）**：

- **虚拟模拟卡池与人工晋升（新建 `workbench/shadow_cards.py` + `workbench/shadow_db.py` 补表）**：`shadow_promotions` 晋升追踪表（幂等）；`list_shadow_cards()` 纯只读（影子库 `fetched=1` + 非 rejected/parked_qdd + `f_what` 非空；`verified_only` / `promoted` / `tree_node_id` / `bucket` / `limit`；主库 `get_main_ro_conn()` 只读比对 candidates+leads 打 `already_in_main / promoted / main_candidate_id / promoted_at`；完整客户卡字段）；`promote_shadow_card_to_main()` 唯一受控回流（API 层 `confirm===true`、硬门禁：非拒绝/搁置、`root_domain` 非空、`f_what/f_hook/f_pain` 齐全、禁区地区、飞特欧洲存量经销商/敏感军用无人机红线且扫描全部内容字段并处理否定句；`file_lock + BEGIN IMMEDIATE` 二次查重主域 409；白名单固定 `source='shadow_promoted'` / `handle='shadow:'+root_domain` / `status='enriched'` / `delivered_on=sent_on=NULL`，note 带 `[shadow_promoted sid=... node=...]`；同步 `candidate_nodes`；主库提交成功后写 `shadow_promotions` + 独立 `_shadow_activity.jsonl`）。
- **API（`workbench/app.py`）**：`GET /api/shadow/cards`、`POST /api/shadow/cards/{id}/promote`（400/404/409 透传）、`GET /api/shadow/activity`（最近 50 条，缺失返回 `[]`）；既有 `/api/shadow/*` 全保留。
- **前端「影子实验室（Shadow）」独立视图**：隔离横幅；实时状态栏（Worker/队列/Reoon 3 Key 日额 vs 底仓线/15:00–23:30 窗口/warnings/手动抽验/刷新）；动态森林与活水控制台；外部情报雷达（安全 http(s) 外链 + rel=noopener noreferrer）；虚拟模拟卡池（筛选、正式客户卡字段、晋升二次确认「唯一写主库动作」、已晋升/已在主库置灰）。
- **2026-12-24 UI 优化（commit `1e5cdb5`）**：动态森林改 SVG 左→右递归树谱（root→trunk→branch/sub_branch/leaf，滚轮缩放/拖空白平移/点击节点右侧精简详情与操作）；节点支持**拖拽**（关联连线实时重绘、「重置节点布局」恢复、拖空白仍平移）；提议表单/批次详情/卡池完整字段收进折叠区，默认只展示 4–5 个关键指标；状态/模式/层级/桶位/验活/任务/信号/剪枝类型与字段标签统一展示「英文（中文）」。
- **Phase 4 审查修复（`dbd4f79`）**：OCR 3 组 4 文件 11 条（无 P0）→ P1 2 条（红线扫描覆盖 f_pain 等全内容字段；按钮失败恢复可重试）+ P2 8 条（否定句窗口/子句边界/不代理·do not 等词；删 `_is_verified`；`list_shadow_cards` SQL 下推 LIMIT/排序/promoted EXISTS + 只查返回行关联；递归深度防护 2 处；`diagnostic_codes` 数组防护；`batch-approve/batch-promote` 二次确认；activity 双形状兼容）；`promote_shadow_card_to_main` 不增 `confirm` 参数（API 层强制，按 Phase4 规格保留）。
- **验收**：`[M24]` 22 条 + 审查修复 2 条 + M24-UI 断言 → workbench **723 通过 / 0 失败**；`test_invariants 411 ✅`、`health_check ✅`、`py_compile` / `node --check` OK；生产 `leads.db`/`_activity.jsonl`/`_shadow_activity.jsonl` 指纹零改动；8787 于 12-24 11:39 重启（监听 PID `38288`），线上 `/api/shadow/status|forest|cards|radar/signals|activity`、`/api/overview`、`/api/replies` 全 200；12-24 09:12 雷达巡检生成首条 `proposed（待审批）` 提案 `LW-20261224-01`（new_tree 竞品替代树 · 4 词，未人工批准未消耗采集额度）；浏览器实测 38 节点渲染、节点拖拽/连线更新/重置布局；提交 `37bbd51` + `dbd4f79` + `1e5cdb5`（Shadow UI 可视化/拖拽）+ `4c902e8`（Phase 4.1 联网兜底/总控改版）+ `c82832f`（晚间审查修复 13 条）；未 push。

- **独立顶部入口「影子实验室（Shadow）」**：顶部醒目标注「影子试跑态 · 仅验证不出卡 · 主轨零影响」。
- **4 个核心面板**：
  1. **实时状态栏**：Worker 运行进度、实时日志、3 把 Reoon Key 剩余日额与底仓线。
  2. **动态森林图谱**：统一展示「老 3 棵树 + 新种的第 4/5 棵树」，支持发起 `new_tree / new_branch / fission`、转正入谱、止损剪枝。
  3. **外部情报雷达区**：展示政策/实事/竞品断货卡片与来源链接，支持一键「基于此情报生成种树提案」。
  4. **虚拟模拟卡池**：按正式客户卡排版展示影子库高优客户（不写 xlsx、不推草稿箱），每张卡提供 **「晋升入主库」** 按钮（人工确认后，单事务安全复制到 `leads.db`，标记 `source='shadow_promoted'`，交由主轨正常出卡）。
### Phase 4.1：Shadow DeepSeek Search 兜底 + 总控驾驶舱改版 + 晚间审查修复（2026-12-24 晚 · A 线，commit `4c902e8` + `c82832f`）

- **Shadow WebSearch 兜底（新增 `workbench/shadow_websearch.py`）**：Tavily 432 时 `harvest_tavily` 退出 rc=3，Worker 自动调 `shadow_websearch.py --db shadow --exclude-db main --batch-id N`；搜索改走工作台同源 **DeepSeek API Search** `POST /v1/tools/search`（`llm_client.get_config()`，DEEPSEEK_API_KEY，`served_by=deepseek_search`；首版误接 Hermes `web_search_tool`，已按用户指正替换）；复用 harvest 取词/主域/过滤/写库字段，只写影子库；失败 query 保持 pending；兜底成功继续 enrich/classify/deep_probe/email_hunt；失败回写批次 `failed`（不再卡 running）；`failed` 批次可重审批重试；pending=0 重试跳过 harvest；enrich 超时 1800s；M25 9 条回归。
- **总控驾驶舱 UI 改版**：动态懒加载（`/api/activity` offset 分页，首屏不加载，进入视口/点按钮加载 20 条，加载更多/滚动自动）；3 日报告修复 `\r\r\n` 导致的 105 单行表 → 8 张完整表 + separator 数字右对齐 + `##` 章节 `details.md-sec` 默认折叠 8 章节；余额跳过 NA、今日实时 quota 覆盖今日柱、刷新按钮 loading/摘要；撤回误做的总控 6 栏折叠恢复原布局；M26 10 条。
- **晚间 OCR 审查修复（13 条：0 P0 / 4 P1 / 9 P2，commit `c82832f`）**：P1 `_read_balance` 缺 key3 旧 5 列兼容；动态翻页失败保留列表+重试；滚动 `activityCardInView()` 防隐藏页触发；`state.activity.failed` 防重试风暴；P2 `shadow_websearch` 清理/优先级、worker sqlite 异常日志、app 删死代码、额度 q.ok=false 文案、报告相邻表不合并。
- **验收**：workbench **743 通过 / 0 失败**（M25 9 + M26 10）、invariants 411 ✅、health ✅、py_compile/node --check 0；实测 `_deepseek_search` 0.58s/5 条；批次 1/2 重跑 evaluated（影子候选 91、模拟卡 27）；8787 监听 PID 38812；`4c902e8` + `c82832f` 已提交；未 push。
### Phase 4.2：Autopilot 全自动闭环 + 定时窗口补跑 + 质量门禁（2026-12-24 深夜 · A 线，commit `596e8cc`；含雷达兜底 `47bb84c`）

- **情报雷达兜底（`47bb84c`）**：`tools/intel_radar.py` `_default_tavily()` 在全部 Tavily Key 432/失败或无 Key 时自动降级 DeepSeek Search（复用 `workbench.shadow_websearch._deepseek_search`，`POST {LLM_BASE_URL}/v1/tools/search`），保留 `MAX_TAVILY_CALLS=4` / dry-run 只读；实测 dry-run policy 8 + expo 8，主/影子库 sha256 零改动；`[M27]` 5 条。
- **定时窗口补跑**：`maybe_enqueue_scheduled_jobs` 改窗口补跑（verify 15:30–23:00、radar 10:30 后每日一次/`JIANBING_RADAR_WEEKDAYS` 可配，同日幂等），避免单线程 enrich 错过整天定时。
- **shadow_settings**：`autopilot_enabled=false / max_auto_batches_per_day=2 / max_auto_queries_per_day=8 / auto_prune_zero_live=true`；`GET/POST /api/shadow/autopilot`；预算按当日 `actor='autopilot'` approve 事件统计。
- **Autopilot 4 段接力**：`autopilot_tick`（Worker 轮询+任务收尾，全部 `actor=autopilot`，只写影子库）——Top1 信号（`stock_out > policy/expo > winner_review`）自动起草 ≤4 词（new_tree 撞已有树干→new_branch；分支撞名后缀重试）→ 自动审批入队 run_batch（预算/沙盒≤2 熔断）→ 评估后窗口内自动 verify_surplus（严格 daily-only reserve 10 budget 12）或自动批次 queries_done≥3+live_terminal=0 自动 stop+pruned_query 写避坑词；不自动晋升。
- **质量门禁**：影子只读过滤同行原厂/门户/空壳（被拦不计 live_terminal、不进默认模拟卡池、禁晋升）；evaluate_batch 绿灯收紧 `live_terminal>=2 + with_email>=1 + verified_ok>=1`，未验活 `ready_state=awaiting_verify`。
- **UI**：顶部 Autopilot 开关 + 今日配额进度（已跑 X/2 批·Y/8 词）+「立即巡检并自动种树」（一次性 1 批/4 词，不改长期开关）；批次卡 `ready_state` 徽章。
- **验收**：`[M28]` 14 条 → workbench **767 通过 / 0 失败**（M27 748 → M28 767）；py_compile/node --check/diff --check 0；实测第一轮 1 批小预算（21:20–22:14）radar job #11 新增 16 信号 → 自动批准 LW-20261224-04（4 词）→ job #12 enrich 1800s 超时 failed → 放宽 3600s → job #13 重试 evaluate live=0 → 自动 stop+pruned_query 写 4 条避坑词；该批未触发 verify（0 存活，verify 链由 M28 覆盖）；22:36 开关启用后自动 LW-20261224-05（policy_expo/eu-robotics-adoption）job #14 running（22:41 快照用量 2/2 批 8/8 词）；8787 PID 18892；提交 `596e8cc`；未 push。**遗留优化项（下一轮）**：Worker 启动清理 `shadow_jobs.status='running'` 僵尸任务（job #9）并回退批次状态释放沙盒槽位。


### Phase 4.3 / V4.3 A 线 v1.1 第一波：需求优先选样 + 影子去 Reoon + 探索判定 v2（2026-12-25 · commits `3d161f9` + `24b13d0`）

- **S0 清理**：生产 shadow DB 备份 `02-线索/backups/shadow-leads-20261225-232956-before-s0-cleanup.db`（`integrity_check=ok`，18 jobs）；僵尸 `shadow_jobs #9`（batch 3 已 stopped）核实无在途 worker/无锁后置 `failed`（`stale_orphaned_running`），批次 #3 原样保留未重跑，写 `job_reconciled` 审计。
- **P1/C01**：`api_overview` 同快照传 `inventory_pools` + `simulate_delivery_days`，返回 `inventory`/`delivery_simulation`，保留旧 `pools` 字段；生产数值与 `plan.py` 一致（非特效 2 / 特效 33 / 渠道 68 / 通配 45，满额 2 天 / 缺 3 家）。
- **S1-A**：`read_winner_candidates` M37 需求优先（terminal/channel_parked 保真分桶，两类各保 1 席，画像补位，降级/异常告警）；生产 3/3 真实需求稳定进影子 Top6 + 雷达 Top5；`shadow_trees` / `intel_radar` 投影 `sample_kind/bucket/opp_stage/≤120 字脱敏 need_summary`（雷达 ≤12 键，无邮箱/控制字符/ANSI 泄漏）。
- **S1-B**：影子定时只留雷达、autopilot 去掉抽验、旧 queued 抽验 `skipped(policy_disabled)`、verify-surplus 409 `SHADOW_VERIFY_DISABLED`、status `reoon=null/main_only`；`exploration_v2` 五档判定（E01–E16 16/16，绿灯 R≥2+E≥1 不依赖 `verified_ok`；未完成/渠道不误剪）；`_health_score` 去掉 Reoon/草稿/回复奖惩；A09 主库/跨批历史重复域去重明细；晋升清空正式验活标识、仅表单 `form_only` 待办；前端动态 `contact_kind` 筛选并移除手动抽验/Reoon 余量。
- **验收**：workbench **948 通过 / 0 失败**（A01–A14/C01 29 条）；`核对基线.py` PASS；`py_compile` / `node --check` / `test_invariants` 463 / `test_task_center` 6/6 全过；8787 重启 PID 51128；M36/M37 生产回归通过。
- **边界**：仅 S1；S2/S3/S4/H1 接线未在本波范围；`tools/plan.py` CLI 的估算尾部与缺口建议未并入 overview。


### Phase 4.4 / V4.3 2A：H1 只读任务中心 API 与设置页接线（2026-12-25 23:58 · commit `199f337`）

- **B 数据层**：`workbench/task_center.py` 6 tests OK（仅 6 个尖兵任务 ID、只读 SQLite mode=ro+query_only、心跳独立、脱敏模板、降级）。
- **A 接线**：`GET /api/tasks` 返回 `items`（6 项尖兵 Hermes 任务）+ `services[]`（回信自动同步精简投影、影子 Worker 内存/未初始化快照；不建库/不查余额）、`GET /api/tasks/{task_id}/runs`（limit 1–50/offset≥0、404/422、脱敏字段）；设置页只读「任务中心」两栏（Hermes 6 项 + 内置服务 2 项），行字段/三层状态/展开历史/分页/刷新，无调度操作按钮；55 静态控件不变。
- **验收**：`test_v43_2a_h1_task_center` 31 条 → workbench **979 通过 / 0 失败**（含 H1-01..05、C07/C08）；8787 核实 6 任务（三日复盘 skipped、缺货巡检 partial 3/5）+ 2 服务；旧 `核对基线.py` 仅因 API 77→79 差异失败（按增量核对）。

### Phase 4.5 / V4.3 2B：S2-websearch + S3/S4 单批加速最小可交付（2026-12-26 00:50 · commit `fd76e0a`）

- **S2**：`shadow_websearch.py` 支持 `--query-ids/--only-query-ids`、`empty_scope`、`--strict-scope`、`--usage-json` 请求前原子记账（失败/重试照计；DeepSeek 搜索同时记 search+model）；B06 空/同路径拒绝，主库查重失败即停。
- **S3**：`shadow_db.py` 增量 4 表 `shadow_boost_runs/shadow_batch_control/shadow_boost_hits/shadow_boost_usage` + `shadow_jobs.job_key` + 活动会话部分唯一索引 + 建表前自动备份（生产 `02-线索/backups/leads-20261226-004508-962077-before-boost-schema.db`）；`shadow_boost.py` 单批 trial 引擎：既有单 Worker `boost_step` 微批 `harvest→enrich→classify→deep_probe→email_hunt→backfill→finalize`；首轮每词≤2 新主域/整批≤8 家；预算 12/6/120 与日 24/12/240；`preview` 零副作用、`start` 202 原子批准+冻结+首步入队、`request_id` 幂等/异参 409、`manifest_changed` 409、`control` stop/resume 乐观锁；状态机 `queued/running/waiting/stopping/interrupted/completed/partial/cancelled/failed`；15s 心跳 + 90s 租约；保护窗口/限流 waiting；unknown 用量保守占预算；停止/中断不剪枝；旧入口 `batch_reserved` 拒绝，旧 stop 委托取消流程；5 条 `/api/shadow/boost/*` 路由。
- **S4**：影子页「加速跑」入口（默认禁用 + 开关提示）+ 三步抽屉 + 进度卡（普通自动 vs 加速当日用量分列、剩余时间、已判定/新主域/相关/公开邮箱/表单、证据、停止新增任务）；运行 4s/空闲 30s 轮询、页面隐藏暂停、停止防连点、失败保留 selection/request_id 不自动重试；双批对照 S5/渠道/Reoon/Hunter/新建提案预留锁定；默认 `shadow_boost_enabled=false` / `shadow_compare_enabled=false`。
- **验收**：workbench **1016 通过 / 0 失败**（2A +31、2B +37；B01–B12/C05–C06/A01）；旧 `核对基线.py` 仅因 API 77→84 差异失败（未删新路由），增量 84 routes / 55 静态控件 / dynamic 仅 `t2-skip-reason`；8787 重启 PID 20388，默认开关下总控/影子/M36/M37/设置页任务中心无回归。

### Phase 4.6 / V4.3 S4 试跑收口 + A 线 N3/N4 审查修复 + UI 完成（2026-12-26 · commits `8e7601e` / `53936e4` / `b0fc602`）

- **S4（`8e7601e`）**：run #1（批次 #10 / `LW-20261226-03`）兜底根因为 Tavily 432（3 把 key 首词受限）；`shadow_websearch.py` 搜索提示仅海外目标市场独立官网，硬过滤 `.cn/.com.cn/.org.cn`、国内 B2B/企业库、中文标题/备案信号并记 `filtered` 不占首轮抽样名额，主域剥离 `m./www./B2B` 前缀；`shadow_boost.py` `has_form` 仅 enrich/deep_probe 检出，`screened_domains` 仅 enrich+classify，样本不足落 `insufficient/insufficient_screened` 不误红，证据接口补齐 `candidate_status/bucket/location/reject_reason`；前端「最近加速会话」+「加速证据」弹窗（55 静态控件）；批次 #10 重评 `red`→`insufficient`（Q4/N27/S7/R0）；8787 重启 PID 23824，boost=true/compare=false，S5 未开；1024 断言。
- **A 线 N3/N4（`53936e4`）**：空 opp payload 拒绝；`_latest_opp_maps` / `customer_chat.load_conversation` 部分更新保留最近非空字段；清理 `OPP_LOSS_STAGES`、重复 `opp_stats`；`task_center` 缺失时间返回 `unknown/evidence_missing`、overlap 全组合不依赖行序、删不可达分支；`test_task_center` 8/8、`test_review_a_fixes` 3/3。
- **UI（`b0fc602`）**：工作台 UI 改造最终提交（仅 `index.html` + `test_workbench.py`），影子加速证据/最近会话、商机进展卡片、审稿区/报告/总览口径收口，55 控件与旧版回退保留。
- **验收**：C01 同步满额 2→1 天后 `workbench/test_workbench.py` **1026 通过 / 0 失败**；`py_compile` OK；`test_invariants` 480 ✅；A 线 53936e4 / UI 提交后 8787 尚未重启加载。

### Phase 4.7 / V4.3 run #2 deep_probe 收口 + 模拟卡背调待补（2026-12-26 · commits `5bd861c` / `2d83377`）

- **deep_probe（`5bd861c`）**：选池仅非 rejected/parked_qdd/hard_reject 且无公开邮箱（`_row_credible_email` false）；单步≤2 域，游标 `deep_probe_done_ids` 分批，剩余续排 deep_probe；超时/非 0 非限流按真实 usage 或预留页数保守记 `spent`，summary 顶层与 steps 标 `deep_probe_partial_timeout`，继续 email_hunt→backfill→finalize 不误标 failed；`_do_backfill` 跳过 rejected/parked/hard_reject 并优先 new+unknown。
- **run #2 核销**：unknown page 40 人工核销 spent（保留计费；备份 `leads-20261226-150501-372709-before-run2-unknown-settle.db`，审计 `boost_usage_manual_settle`，今日 unknown=0）。
- **模拟卡背调待补（`2d83377`）**：`list_shadow_cards` 放宽可见性（已抽样 `sample_rank>0` / 公开邮箱 / `bucket=terminal` 且 fetched=1 非拒）并返回 `backfill_pending`；缺字段卡片前端显示「背调待补」角标（55 控件保持）；晋升 `_missing_required` 硬门禁保留。
- **批次 #11 背调**：对 332 experienceuk.org / 333 simtec.de / 335 xdinos.com 受限 `_shadow_backfill` attempted=3/updated=3（3 模型调用；备份 `leads-20261226-151316-793853-before-batch11-manual-backfill.db`，审计 `batch11_manual_backfill`）；补齐后 3 家模拟卡可见 `backfill_pending=false`、promotable=true；未补齐 315/316/324 可见 `backfill_pending=true`、promotable=false。
- **验收**：`py_compile`/`node --check` OK；`workbench/test_workbench.py` **1029 通过 / 0 失败**；8787 重启监听 PID **59936**。

---

## 三、试跑验收与解耦 Hermes 切班标准

影子轨上线后连续试跑 **7–14 天**，同时满足以下 **4 条量化红线** 再进入切班：

1. **运行零事故**：连续 7 天 Worker 无卡死、主库 `leads.db` 零异常写入、Reoon `instant_credits` 零消耗。
2. **种树见真章**：至少种出 1–2 个新树或新枝完成 `promote` 转正，其快筛存活终端率与 Reoon 抽验有效邮率达到或超过老树均值。
3. **模拟卡可直发**：人工抽检虚拟模拟卡，无需大改即可发信的比例 `>= 80%`，且零重复老域名、零触碰禁区。
4. **外部雷达有增量**：外部情报至少贡献 2 份脱离老树视野的高质量新机会提案。

**两步平稳切班：**
- **第一步（先供血，不拆旧）**：通过「晋升入主库」把影子轨挖出的优质新树线索送进主库，验证真实开发信回信率。
- **第二步（正式接班 + 解耦 Hermes）**：新调度器连续稳跑满一周后，将 `daily_card` 和 `outreach_push` 接入本地 Worker，最后停用 Hermes 对应定时任务，彻底完成解耦。