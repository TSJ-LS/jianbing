# 尖兵工作台 UI 改造 v1.2 · 实施记录

- 基线：`18110aa`（含 M36 / M37 / 3908366 库存口径调整）
- 执行范围：仅渐进式前端改造，落盘于 `workbench/static/index.html`（+ 旧版备份），并更新 `workbench/test_workbench.py` 的前端相关断言。
- 未修改：`workbench/app.py`、`workbench/db.py`、`workbench/customer_chat.py`、`tools/*`、数据库结构。未 commit / 未 push。

## 一、交付物清单

| 文件 | 变更 |
| --- | --- |
| `workbench/static/index.v1.html` | 新增。改造前 `index.html` 的字节级完整备份（sha256 与旧版一致），作为可恢复旧版 |
| `workbench/static/index.html` | 渐进式 UI 改造：Apple 浅色主题、侧栏分组、8 页面导航、新路由、新页面容器、旧版回退入口 |
| `workbench/test_workbench.py` | 更新 3 处前端断言（8 页面名 / 主题 token / 回信分组标签），新增 2 条 v1.2 shell 断言；业务测试全量保留 |

## 二、逐项改造内容

### 1. Apple 浅色主题（tokens.css 内联）
- `:root` 色板替换为浅色值：页面 `#F6F7FA`、表面 `#FFFFFF`、侧栏 `#EDF1F7`、边线 `#E2E6EC`、正文 `#19202B`、次级 `#687383`、主色 `#0667DC`；新增数据色 `--blue/--violet/--mint/--amber`（图表专用，不作小字色）。
- 变量名全部保留（`--bg-sidebar` / `--accent` / `--bg-surface` 等），避免改动数百处引用。
- 侧栏从深色改浅色：`.sidebar` 文字改 `--text-primary`，`.nav-item` 文字改 `--text-secondary`，hover 用浅蓝底，active 保持主色白字；侧栏右侧加细边。
- 品牌内联 SVG 保留（`fill="#1E293B"` 深色应用图标在浅色侧栏上仍成立）。

### 2. 导航重构（8 页面 + 分组）
- 侧栏分组：**工作空间**（今日概览 / 客户线索 / 邮件审稿 / 客户回信）、**分析与探索**（获客树 / 影子实验室 / 数据报告）、**设置**（工作台设置，`nav-group-bottom` 固定底部）。
- 旧 6 项改名：总控驾驶舱→今日概览、线索与背调池→客户线索、开发信审稿台→邮件审稿、销售反馈回填→客户回信、获客树与策略配置→获客树；影子实验室保留 TABS 标题「影子实验室（Shadow）」。
- 新增 2 项：`#reports`（数据报告）、`#settings`（工作台设置）。
- 每项标签包进 `.nav-text`，支撑窄屏图标栏。

### 3. 新路由与参数解析
- `parseHash()`：先认主路径，再解析白名单参数（`#drafts?mode=followup|first`、`#feedback?view=summary|fill`）；`id` 深链本版未接（诚实标注，见遗留项）。
- `showTab(tab, params)` + `applyHashParams()`：参数只消费一次，`history.replaceState` 去掉参数回写主路径；旧 `#overview`…`#shadow` 直接可开，刷新/直达不白屏。

### 4. 新页面（不新增任何 input/select/textarea，严守 55 静态控件计数）
- **数据报告 `#reports`**：复用 `overview.report` 渲染《最新 3 日报告》；复用 `/api/feedback` 的 `summary` 渲染「按来源节点 / 按开场方式」归因对比（与反馈页同一口径，不随历史日期变化）。
- **工作台设置 `#settings`**：外观偏好（紧凑行距开关、深色配色临时切换）、日更策略（打开策略设置抽屉）、邮箱验证状态（API Key 脱敏尾号只读）、影子运行参数（前往影子实验室）。全部为按钮/只读区，无表单控件。

### 5. 回信分组文案（规范 §5.4）
- 「养鱼与清洗」→「稍后跟进」、「系统噪声」→「系统通知」（pill、`gnames`、回信统计行三处同步）。

### 6. 旧版回退入口（双保险）
- `?ui=legacy`：启动时检测 `location.search`，给 `body` 加 `legacy` 类，恢复旧 Slate/Cobalt 深色色板与侧栏样式；设置页也可临时切换。
- `workbench/static/index.v1.html`：磁盘字节级备份，回退命令 `cp workbench/static/index.v1.html workbench/static/index.html` 后重启（app.py 未加静态挂载，故旧版以磁盘副本 + 恢复命令为回退主路径）。

### 7. 响应式（1440 / 1002 / 820 / 390）
- `≤1080px`：侧栏收缩为 74px 图标栏（隐藏文字/分组/页脚）。
- `≤780px`：侧栏改抽屉（`translateX` 收起，`.open` 展开），顶栏出现汉堡按钮 `#btn-menu` 切换；正文 `margin-left:0`，避免整体横溢。

## 三、控件与接口核对

- **55 静态控件 + 动态 `t2-skip-reason`**：全部保留，ID 与 `控件核对表.md` 一一对应（`核对基线.py` 断言通过）。新页面未引入任何新 input/select/textarea，未删任何旧控件。
- **77 个 API method/path**：`核对基线.py` 与 `test_static_page_and_api_alignment` 双双通过；`app.py` 未改动，路由零变化。
- **M36/M37 保留**：商机 5 字段（`fb-d-opp-*` / 行内 `.fb-opp-*` / `fb-opp-filter` 阶段筛选 / 暂缓关闭才显示流失原因）、回信 `body_main`/`body_quoted` 引用折叠、`fb-mail-*` 二次确认发送、`reply-intent`/`r-mig-target`/`t2-skip-reason` 等全部原样保留。

## 四、验证结果（真实执行）

| 命令 | 结果 |
| --- | --- |
| `python docs/工作台UI改造-v1.2/核对基线.py` | PASS（77 method/path + 55 静态控件 + `t2-skip-reason`） |
| `python -m py_compile workbench/app.py workbench/db.py workbench/customer_chat.py` | 0 错误（仅 customer_chat 一条历史 SyntaxWarning，非错误） |
| `node --check`（index.html 内联脚本） | exit 0 |
| 全量工作台测试（hermes venv python） | **896 通过 / 0 失败**（基线 894 → 新增 2 条 v1.2 shell 断言） |
| `git diff --check` | 通过（仅 LF/CRLF 提示，无空白错误） |
| `GET /`（测试内 TestClient） | 200 + 完整单页 |

## 五、遗留项（诚实标注，未完成）

1. **新路由 `id` 参数深链**：`#drafts?id=42`、`#feedback?id=9` 的参数已能解析，但未接“定位到具体草稿/会话”的深链逻辑（现有列表加载后默认选首条）。未接入不虚构完成。
2. **`/api/dashboard/summary` 聚合接口**：规范 §6 建议的只读聚合接口未在后端实现；首期概览/报告按规范用现有 `/api/overview`、`/api/feedback`、`balance.days`，未依赖该建议接口，未伪造趋势曲线。
3. **后端缺口记录（未改 app.py/db.py/tools）**：app 仅 `FileResponse` 服务单一 `index.html`，无静态目录挂载，因此旧版回退采用「磁盘 `index.v1.html` 副本 + 恢复命令」为主，`?ui=legacy` 为界面内回退；若需 `GET /index.v1.html` 直链访问，需后端加一条只读静态路由（本任务红线内未擅自新增）。
4. **设置页「日更策略」为抽屉深链**：策略编辑仍走 `strategy-drawer`（原 `mode.json` 全量校验 + 备份原子替换），未新造一套并行的 42 字段表单（避免破坏 `mode-active` 唯一 ID 与既有校验）。
5. **渲染自检口径**：本环境未拉起真实浏览器逐像素截图；已通过 `GET /` 完整单页、`node --check`、全量测试与静态 HTML 闭合校验；1440/1002/820/390 的响应式由新增 CSS 断点覆盖，建议编排者用现有 8787 只读浏览做最终目视复核。

## 六、回退方式

- **磁盘副本**：`cp workbench/static/index.v1.html workbench/static/index.html`（然后重启工作台），恢复 v1.2 之前完整界面与全部行为。
- **界面内**：`http://127.0.0.1:8787/?ui=legacy` 以旧版深色配色进入；设置页「切回旧版深色配色」按钮可临时切换。
- 只切换界面，不对账/回放任何已发生的写入（按规范 §9 回退原则）。

## 七、第二阶段（真实页面重构 · step-ui-v1.2-phase2）

本阶段在保留第一阶段壳（Apple 浅色 tokens / 侧栏 8 项 / `?ui=legacy` / `index.v1.html` / 报告与设置页）基础上，把四个业务视图的内部结构真正改成 v1.2 设计，**未新增/删除任何 input/select/textarea（55 静态 + `t2-skip-reason` 不变）、未改后端、未伪造趋势或假数据**。

### 1. #view-overview 今日概览
- 新增 `.ov-head` 顶部标题区（说明文案 + `#ov-server-time` 服务时间 + `#btn-overview-refresh` 刷新总览，绑定 `loadOverview(true)`）。
- 保留 4 张真实指标卡（未发草稿 / 待跟进 Touch 2 / 待确认回信 / 非特效终端现货，`data-go` 与文案原样）。
- `额度与 3 日报告` 页签改为 `quota-grid` 三区：额度余额（`balance.days` 真实曲线 + API Key 状态）、**库存构成 `#pool-composition`**（新增 `renderPoolComposition()` 读 `overview.pools` 的 raw/verify/inv_terminal/inv_channel/catch_all_terminal，只展示终端/渠道常规成品、其余另列，不冒充全部线索）、最新 3 日报告。
- 今日待办卡标题改为「今日待办 · 优先处理」，`#plan-lines` / `#btn-preview-card` / 动态加载入口原样保留。

### 2. #view-leads 客户线索
- 保留 6 列表头（优先级 / 公司与国家 / 邮箱与状态 / 树节点 / 阶段 / 详情，公司+国家已合并一列）。
- 搜索 `#lead-q` + `#lead-search` 常驻；来源/国家/邮箱验证三筛选（`lead-node` / `lead-country` / `lead-verify`）收进 `<details class="lead-filters-fold">` 按需展开，`#lead-filter-summary` 常驻展示已选条件。
- 详情抽屉 `renderDrawer` 改为分组 `section.dsec`：基本资料与优先级 / 联系方式与验证 / 来源与证据 / 分类与处置 / 背调摘要·需求证据·备注 / 历史草稿；`data-cfield` 编辑与 PATCH 仅发改动字段、来源血缘/来源词 query_id/活水批次原样保留。

### 3. #view-drafts 邮件审稿
- 保留首封/Touch 2 全部功能、控件 ID 与事件绑定（`dsub-first` / `dsub-t2` 结构不变，`draft-list` / `btn-repush` / `btn-sync-sent` / `ed-subject` / `ed-body` / `rewrite-chips` / `btn-ai` / `qa-lights` / `btn-save-draft` 等零改动）。
- 右审稿区 `renderDraftContext` 改为三段 `dsubsec`：客户上下文 / 背调事实（ResearchFacts，无证据显示「待核实」）/ 产品匹配（ProductMatch，仅 allowed_skus）。
- 编辑器卡片内新增 `dsubsec-title` 分区标注：DraftEditor（主题/正文/开场/型号与报价/门槛）、ReviewChecks（后端 5 项硬校验）、ReviewActions（保存/覆推，只推草稿箱不代发）。

### 4. #view-feedback 客户回信
- 新增 `.fb-head` 说明条：回信按事件条数（公司级）与商机按候选最新阶段（商机口径）分开统计。
- 待确认回信队列分组（urgent/nurture/risk/system/all）与「稍后跟进」「系统通知」文案、body_main/body_quoted 折叠、`fb-*`/`fb-d-opp-*`/`fb-opp-filter` 全部原样保留。
- 新增商机口径统计带 `#fb-opp-stats`：`renderFeedback()` 展示「已记录商机 X 家」「当前需求阶段 X 家」及 `by_stage` 阶段分布，与 `renderReplies()` 的公司级回信统计（待人工处理/明确需求/真人回复/有事件/系统通知）分开；`fb-count` 不再混入商机需求家数。

### 5. 测试断言（仅增不弱化）
- `workbench/test_workbench.py` 新增 `test_v12_phase2_frontend_static`（5 条断言，校验四视图新结构落盘 + body_main/body_quoted 折叠 + 队列文案），已注册进 runner。

## 八、第二阶段验证结果（真实执行）

| 命令 | 结果 |
| --- | --- |
| `python docs/工作台UI改造-v1.2/核对基线.py` | PASS（77 method/path + 55 静态控件 + `t2-skip-reason`） |
| `python -m py_compile workbench/app.py workbench/db.py workbench/customer_chat.py` | 0 错误（仅 customer_chat 一条历史 SyntaxWarning，非错误） |
| `node --check`（index.html 内联脚本） | exit 0 |
| 全量工作台测试（hermes venv python） | **901 通过 / 0 失败**（基线 896 → 新增 5 条 phase2 断言） |
| `git diff --check` | 通过（仅 LF/CRLF 提示，无空白错误） |
| `git diff --stat -- workbench/static/index.html` | 486 insertions / 113 deletions（四视图内部结构发生实质变化） |

## 九、第二阶段遗留项（诚实标注）

1. **响应式目视复核**：新增 `.quota-grid` / `.lead-filters-fold` / `.dsec` / `.dsubsec` 等断点已由 CSS 覆盖，但本环境未拉起真实浏览器逐像素截图，建议编排者用只读浏览做 1440/1002/820/390 目视复核。
2. **未新增聚合接口**：仍用现有 `/api/overview`（`pools`/`balance.days`）、`/api/feedback`（`opp_stats`）、`/api/replies`（`stats`），未依赖 `/api/dashboard/summary`，未伪造趋势曲线。
3. **首期未接 `id` 深链**：`#drafts?id=42` / `#feedback?id=9` 参数解析仍为第一阶段的「仅解析不定位」，本阶段未接定位逻辑（诚实标注，不虚构）。


## 十、第三阶段（树 / 影子 / 报告 / 设置收口 · step-ui-v1.2-phase3）

本阶段在保留前两阶段壳与四页成果基础上，把 `#view-tree` / `#view-shadow` / `#view-reports` / `#view-settings` 的内部结构与交互真正收口。**未新增/删除任何 input/select/textarea（55 静态 + `t2-skip-reason` 不变）、未改后端/数据库/工具、未伪造数据或假树、未 commit/push。**

### 1. #view-tree 获客树（主库两层业务节点）
- 工具栏新增缩放（`#btn-graph-zoom-in` / `#btn-graph-zoom-out`，`treeZoomBy`）、还原（原 `#btn-graph-fit`）与**节点索引**（`#btn-tree-index` + `#tree-index-panel`，`renderTreeIndex` / `toggleTreeIndex`）——等价可访问入口，按主干分组列出全部方向，点主干开主干概览、点方向定位并开详情；不新增任何输入框（搜索由分组列表 + 快速跳转 chips 承担）。
- **主库保持两层业务节点**：虚拟汇总列 → 主干 → 方向，`trunks[].leaves` 为唯一挂接；主干节点现在也可点击（`data-trunk-id`）打开汇总概览，但不新增第三/四层业务节点、不改候选归因、查询词仍只作执行明细。
- 节点详情抽屉重构为五分组：**数据概况**（含「直属 direct / 含子树 subtree」分栏，主干直属 0、含子树取 `stats`；方向两者相等）/**客户样本**（`renderNodeSamples`，读 `/api/candidates?tree_node_id=` 前 8 条，仅浏览）/**查询词**（原增删词保留）/**节点配置**（`renderNodeConfig`，ID/层级/父/状态/来源，只读不显示可写权重与查询上限）/**活水血缘**（原 `node-living` 保留，主干空态如实提示）。
- 全部旧能力保留：高良率/活跃现货/止损/沙盒/待审批筛选、`活水待审批`、策略设置、词库与台账全表、节点补词/转正/停用/评估、主轨活水批次/审批/停止/转正、查询词与来源台账、从节点看客户，审批/配额校验零弱化。

### 2. #view-shadow 影子实验室（真实 parent_id 递归三/四层）
- 顶部**四项额度** `#shadow-quota-grid`（今日批次 / 查询额度 / 活跃沙盒 / 验证日额，`renderShadowQuota` 读 `/api/shadow/autopilot` + `/api/shadow/status` 真实数据，注明底仓线/熔断）。
- 新增**外侧活水来源** `#shadow-flow-sources`（`renderShadowFlowSources`：情报雷达 / 赢家裂变 / 断货信号，只读、无独立任务状态时如实标注「无直连」，不造流向）。
- 影子树画布新增**三层/四层切换**（`#shadow-btn-layer-toggle` / `toggleShadowLayer`，改 `state.shadow.maxDepth` 经 `shadowLayoutForest` 的 `visibleKids` 只影响显示，不改变统计/写入；选中隐藏层节点时按 parent_id 上溯回最近可见父级）与**节点索引**（`#shadow-btn-node-index` + `#shadow-node-index`，`renderShadowNodeIndex` 按 parent_id 层级缩进，点击隐藏层节点自动展开层深并定位）。
- 下方改为**四入口** `#shadow-entry-tabs`：试验批次（提议表单 + 批次）/ 模拟卡 / 情报雷达 / 任务日志（jobs + 审计），`data-sentry` 切换不改变上方树视窗。
- 全部影子能力保留：新建提案/批准并执行/停止/评估/转正/grafting 嫁接/唤醒/改词/删词/立即巡检、自动运行开关与运行设置、**模拟卡**（`/api/shadow/cards` 筛选与单家晋升确认，唯一写主库动作、409 冲突阻止覆盖）、雷达信号转提案、任务日志/诊断、额度/配额保护与 409 处理、主库存在冲突阻止覆盖，全部人工确认与防重保留。

### 3. #view-reports 数据报告（补齐库存与余额口径）
- 新增「库存与余额原始口径」卡：`#reports-pools`（`renderReportsPools` 读 `overview.pools`，终端/渠道常规成品、其余另列）与 `#reports-balance`（`renderReportsBalance` 读 `balance.days` + `quota` 实时值，`chartSvg` 缺序列不画曲线、不写假趋势）。
- 保留原 3 日报告与按来源/开场方式归因对比，全部沿用 `/api/overview.report` 与 `/api/feedback` 摘要原始口径。

### 4. #view-settings 工作台设置（四组补齐只读口径）
- 保留「外观 / 日更策略 / 邮箱验证 / 影子运行」四组；外观仅影响当前工作台、策略与自动运行标记「影响后续任务」、密钥只显示脱敏尾号、旧版回退 `?ui=legacy` 入口均在。
- 日更策略新增**只读摘要** `#settings-mode-summary`（读 `/api/mode` 显示 active_mode + 出卡/采集关键值；编辑仍走原 strategy-drawer 42 字段与 `mode-active`，不复制同 ID 表单、不破坏校验）。
- 影子运行新增**只读口径** `#settings-shadow-summary`（读 `/api/shadow/autopilot` 显示开关/日上限/今日用量/活跃沙盒，修改仍引导至影子实验室运行设置）。

### 5. 测试断言（仅增不弱化）
- `workbench/test_workbench.py` 新增 `test_v12_phase3_frontend_static`（11 条断言：树节点索引/缩放/客户样本/节点配置/直属含子树、影子四项额度/活水来源/三-四层/节点索引/四入口/模拟卡、报告库存余额、设置摘要、旧控件抽查 + node --check），已注册进 runner。

## 十一、第三阶段验证结果（真实执行）

| 命令 | 结果 |
| --- | --- |
| `python docs/工作台UI改造-v1.2/核对基线.py` | PASS（77 method/path + 55 静态控件 + `t2-skip-reason`） |
| `python -m py_compile workbench/app.py workbench/db.py workbench/customer_chat.py` | 0 错误（仅 customer_chat 一条历史 SyntaxWarning，非错误） |
| `node --check`（index.html 内联脚本） | exit 0 |
| 全量工作台测试（hermes venv python） | **912 通过 / 0 失败**（基线 901 → 新增 11 条 phase3 断言） |
| `git diff --check` | 通过（仅 LF/CRLF 提示，无空白错误） |
| `git diff --stat -- workbench/static/index.html` | 1002 insertions / 215 deletions（树/影子/报告/设置内部实质变化） |

## 十二、第三阶段遗留项（诚实标注）

1. **响应式目视复核**：新增 `.tree-index-panel` / `.shadow-quota-grid` / `.shadow-flow-row` / `.shadow-entry-tabs` / `.shadow-node-index` / `.settings-summary` 等断点已由 CSS 覆盖（含 ≤1180px 收敛），但本环境未拉起真实浏览器逐像素截图，建议编排者用只读浏览做 1440/1002/820/390 目视复核。
2. **断货信号无直连**：影子外侧活水来源中的「断货信号」无独立任务状态接口，界面如实标注「无直连 · 只读」，未伪造流向或开关（按规范 §7.3）。
3. **主库节点索引等价入口**：受 55 静态控件约束未新增文本搜索框，搜索定位由分组节点索引列表 + 快速跳转承担；如需文字搜索需后端/新控件评审后再接。
4. **未接 `id` 深链与 `/api/dashboard/summary`**：同前两阶段，仍未依赖建议聚合接口、未接 `#drafts?id=`/`#feedback?id=` 定位逻辑，不虚构完成。

## 十三、视觉重做 A 阶段（redoA · 全局壳 + 今日概览 + 客户回信商机）

> 用户已明确前三阶段与 v1.2 原型「差别很大」、不接受旧 DOM 上继续打补丁。本阶段直接参考/复用 `docs/尖兵工作台UI改造-施工交接包-v1.2/工作台UI改造-v1.2/` 的 `index.html` 与 `tokens.css` 组件骨架与 CSS，真正重做全局壳、今日概览、客户回信（商机跟踪卡片列表）。仍只改 `workbench/static/index.html`（未动 `workbench/test_workbench.py` / 后端）。

### 1. 全局壳（侧栏 + 页头）
- 侧栏换成原型 `#rail` 风格：品牌块（emblem 图标 + 「尖兵工作台」21px + 副标题）、`Ctrl K` 搜索按钮（快速跳转 8 页，不新增 input/select/textarea）、「工作空间 / 分析与探索 / 设置」分组图标导航（`.nav-item` 43px、圆角 11px、选中浅蓝底蓝字）、底部侧栏脚注。保留 `#sidebar` / `#nav` / `data-tab` / 8 页切换 / `#btn-menu` / `?ui=legacy` 全部行为与 ID。
- 页头换成原型 `.header`：大标题 25px + 副标题 + 右侧铃铛（最近动态，滚动到 activity 卡）+ 圆形头像「唐」（→ 设置）+ 服务时间注记（`#topbar-note`）。

### 2. 今日概览（#view-overview）
- 4 张指标卡换成原型 `.metric`：彩色 32px `.symbol` 图标块（蓝/紫/薄荷/琥珀）+ 指标名 + 33px 大数字 + 小字口径；保留 `data-go` 跳转与四个文案「待审首封 / 待跟进 Touch 2 / 待确认回信 / 非鬼屋终端现货」。
- 新增「优先处理」通栏 `.work` 卡：标题 + 分段 Tab（待回信/待审稿/待跟进，真实计数来自 `/api/overview`）+ 行（`.logo` 首字母 36px + 公司/国家 + 需求摘要 + 低饱和 `.tag` + 时间 + 箭头，行高 64px）。真实数据源：待回信 `/api/replies?status=pending`、待审稿 `/api/drafts`、待跟进 `/api/followups/eligible`；当前库 0 待回信 → 如实空态，待审稿 21 封显示前 4 行。
- 底部两张非对称卡（约 3:2，`.chartgrid` 1.9fr:1fr）：左「近期报告」预览真实 `overview.report`（报告名 + 首段 + 章节标题）；右「验证额度」进度条（`quota.daily / (key_count×20)` 理论日容，与 plan.py `DAILY_PER_KEY=20` 一致）+ 即时余额 + 近 7 天当日最低，均读 `balance.days`/`quota` 真实值，不造趋势。
- 原「今日待办 plan 明细」折叠进 `<details class="fold">`；`#overview-subtabs` 今日/额度、`#activity-card` 最近动态、额度曲线 `#balance-chart`、库存构成 `#pool-composition`、API Key、3 日报告全文全部保留，不占主视觉。

### 3. 客户回信（#view-feedback）
- 顶层新增「回信收件箱 / 已联系客户」分段（`#fb-main-seg`）+ 一行内联回信口径统计（待处理/有事件/真人回复/明确需求/系统通知），商机口径仍由 `#fb-opp-stats` 分开显示。
- 「已联系客户」主卡换成**一客户一卡片**的商机列表 `.oppcard`：左彩色 `.logo` 首字母 + 公司 + 国家，右上「查看进展 ›」（开客户对话抽屉含商机编辑条），下方结果标签 pills + 备注 + 保存反馈，再下横向 5 项 `.oppfields`（商机阶段/具体需求/下一步/跟进日期/条件流失原因暂缓关闭才显示 + 保存进展）。全部保留 `fb-date`/`fb-opp-filter`/`fb-q`/`fb-opp-stats`/`fb-d-opp-*`/`fb-count`/`fb-tbody`/`data-fbrow`/`fbOppEditHtml`/`fbSaveOpp`/`fbSyncOppLoss` 等选择器与交互（生产样例 140 家真实客户全量渲染）。
- 「回信收件箱」换成队列 + 阅读区 `.reply-split`（非密集表）：左队列 `.reply-row`（公司 + 意图下拉 + 发件人 + 主题 + 时间 + 类型/动作徽章），右阅读区 `#reply-read`（主题/正文摘要/AI 摘要/意图/全部动作：确认入账/忽略/迁移/退订/标工单回执 + 查看客户往来）。保留分组 `#reply-groups`、统计 `#reply-stats`、自动同步状态 `#reply-sched`、`body_main/body_quoted` 折叠（聊天抽屉内）全部动作与二次确认。

### 4. 验证结果（真实执行）

| 命令 | 结果 |
| --- | --- |
| `核对基线.py` | PASS（77 API + 55 静态控件 + `t2-skip-reason`，未新增 input/select/textarea） |
| `py_compile` app/db/customer_chat | 0 错误 |
| `node --check`（index.html 内联脚本） | exit 0 |
| 全量工作台测试 | **912 通过 / 0 失败**（未新增断言，原 912 条全数保留通过） |
| `git diff --check` | 通过（仅 LF/CRLF 提示，无空白错误） |
| `git diff --stat -- workbench/static/index.html` | 1564 insertions / 382 deletions |

### 5. 视觉自检（1440×1100 无头 Chrome 截图 + computed-style 对照）
- 改前：`$HERMES_HOME/cache/scratch/ui_v12_phaseA_before_overview.png`、`ui_v12_phaseA_before_feedback.png`
- 改后：`ui_v12_phaseA_after_overview.png`、`ui_v12_phaseA_after_feedback.png`（回信收件箱）、`ui_v12_phaseA_after_feedback_opp.png`（已联系客户）
- 对照 `总览预览.png` / `商机跟踪.png` 逐项（原型区块 → 当前实现）：
  - 侧栏 rail 218px 品牌块/搜索/分组导航/底部设置 → `.sidebar` 218px（computed）✓
  - 页头大标题 25px + 副标题 + 铃铛 + 圆形头像 → `.topbar h1` 25px + `#btn-activity`/`#btn-avatar` ✓
  - 4 指标卡彩色图标块 + 33px 数字 → `.metric` ×4、`.symbol` 32px、`.number` 33px、`.metrics` 4 列（263px/格）✓
  - 优先处理通栏卡 + 分段 Tab + 64px 行 → `#work` + `.item` 5 列（290/494/104/77/16px）、`.logo` 36px、待审稿 4 行 ✓
  - 底部 3:2 非对称卡 → `.chartgrid` 713px:375px ✓
  - 已联系客户一客户一卡片 → `.oppcard` 19px 圆角、`.oppfields` 5 列、`.logo` 36px、8 结果 pill、140 卡 ✓
  - 回信收件箱队列 + 阅读区 → `.reply-split` 2 列、`#reply-read` ✓
  - 差异：待回信当前 0 条 → 如实显示「这组待办已全部处理」空态（参考图为演示假数据，非结构差异）；回信收件箱由旧 7 列表格改为队列 + 阅读卡（与参考图布局一致）。
- 本环境 Read 工具不支持渲染 PNG，未逐像素人工比对；以上为 `--dump-dom` 结构 + CDP computed-style 实测结论。

### 6. 遗留项（诚实标注）
1. 回信收件箱未逐像素复刻 M36 全部细节（任务允许：不退回旧密集表即可），阅读区复用聊天抽屉 `body_main/body_quoted` 折叠。
2. 参考图仍为演示假数据（3 家真人等），生产库当前 0 待回信 / 140 家已联系客户，数量与文案以真实接口为准、未写死。
3. 其余页面（线索/审稿/获客树/影子/报告/设置）本阶段保持旧视觉，未重做，未破坏。

## 十四、视觉重做 B 阶段（redoB · 客户线索 + 邮件审稿 + 近期报告小修）

本阶段在 A 阶段成果（全局壳 / 今日概览 / 客户回信商机）之上，按 v1.2 原型 `leads()` / `leadHTML()` / `detail()` / `mail()` / `review()` / `renderDraft` 结构重做 **#view-leads 客户线索** 与 **#view-drafts 邮件审稿**，并修复今日概览左下「近期报告」把 Markdown 原始 `>`/`**` 直接显示的问题。不改后端 / 不改 77 接口 / 55 静态控件 + `t2-skip-reason` 原样保留，不 commit / 不 push。

### 1. #view-leads 客户线索（旧 6 列重型表格 → 原型式列表卡）
- 顶部 `.tools` 工具条：`#lead-stages` 阶段切换 seg（全部 / 终端现货 / 渠道现货 / 待筛毛坯 / 关节电机储备 / 已发信）+ 常驻搜索 `#lead-q` + 按需折叠筛选 `#lead-filters`（`#lead-node` / `#lead-country` / `#lead-verify`）。切换阶段/筛选仍重置页码，返回保持 `state.leads` 状态。
- `<section class="panel work leads">`：`.item.rowhead` 表头（公司/国家 · 应用领域 · 客户类型/阶段 · 邮箱/优先级）+ `.item` 行（`logoOf` 首字母 logo + 公司/国家 + `tree_node_id` + `leadTypeLabel`(bucket)/`LEAD_STATUS_LABEL`(status) + `verify_status` badge/优先级 badge/已发 + 右侧箭头）。`.rows` 容器 `#lead-rows` 取代旧 `#lead-tbody`。
- 保留真实 `/api/candidates` 分页（page_size=25，`#lead-page-info` / `#lead-prev` / `#lead-next`），不抓全库在浏览器过滤；空态/加载/错误态沿用。
- 点击行打开原 `openCandidate` → `renderDrawer` 抽屉：**原 14 字段 PATCH 仅发改动字段**、`#drawer-reject` 判死 / `#drawer-park` 转储备确认、来源血缘 / 来源词 query_id / 活水批次、历史草稿等业务动作全部保留未动。

### 2. #view-drafts 邮件审稿（旧 toolbar + 左右卡 → 原型 revshell 审稿台）
- 顶部 `#draft-subtabs` 首封审稿 / Touch 2 分段不变；`#dsub-first` 内改为 `.reviewbar`（日期 `#draft-date` + `#btn-sync-sent` 同步 + `#draft-count` + 新增 `#btn-batch-info` 批次详情）+ `.revshell` 双栏。
- 左 `.revlist`（`#draft-list`）：`renderDraftList` 输出 `.revrow`（公司/国家 + 标签/开场/型号报价摘要 + 主题 + 状态·日期，`draftStatusMeta` 区分已发/已推草稿箱/有本地修改/未推箱），选中浅蓝底 `.on`。
- 右 `.revcards`：`.panel #draft-context`（`renderDraftContext` 输出 `.revhead` 公司+国家+收件邮箱 + `客户档案 ›`（`data-open-candidate` 打开候选抽屉）+ `.factgrid` 业务节点/邮箱验证/目标邮箱/客户业务/痛点机会/切入点/联系时机/注意事项/供应商 + `.skuline` 可用型号胶囊（仅 allowed_skus）+ 产品匹配说明）；`.panel #draft-editor-card`（`.checkline` 5 项检查 `#qa-lights`/`#qa-status` + `#btn-see-checks` 查看检查详情 + `.reviewfield` 三列 `#ed-hook`/`#ed-sku`/`#ed-gate` + `#ed-subject` + `#ed-body` + 词数 `#ed-words`/`#ed-word-limit` + `#btn-rewrite-entry` AI 重写对比入口 + DeepSeek 改写 `#rewrite-instruction`/`#btn-ai`/`#rewrite-box`）；底部 `.revfoot` 独立操作条（保存状态 `#draft-local-tag` + `#btn-save-draft` 保存草稿 + `#btn-repush` 保存并推箱/覆推）。
- 保留首封全部功能与 ID：`draft-date`/`ed-*`/`rewrite-instruction`/`btn-save-draft`/`btn-repush`/`btn-sync-sent`，QA 5 项硬校验、AI 改写、保存并推箱或覆推二次确认、同步已发、55 词/禁改价/SKU 硬校验、真实确认与幂等、迟到回包丢弃（`qaSeq`/`rewriteSeq`/`listSeq` 守卫）全数不动。Touch 2（`dsub-t2`）本阶段不重做、未破坏。
- 上下文/正文/检查按当前 `state.drafts.currentId` 绑定；`clearDraftEditor`/`selectDraft` 切换时清空 QA/改写并作废在途回包，不串数据。

### 3. 今日概览左下「近期报告」小修（A 阶段回修）
- 原 `renderReportPreview` 直接把 `rep.content` 前两行 `esc()` 后展示，导致 `>`/`**` 原始 Markdown 泄漏。
- 新增 `plainMd()` 轻量清洗（去标题 `#`、引用 `>`、粗体 `**`/`__`、行内代码、列表与表格竖线），摘要取标题后的第一段真实内容（如「口径：只统计窗口内新增的候选，存量不算；出卡≠已发（sent_on 才是真交付）。」），仍统一走 `esc()` 渲染，不造假、不注入 HTML。
- 其余 A 阶段结构不回退。

### 4. 验证结果（真实执行）

| 命令 | 结果 |
| --- | --- |
| `python docs/工作台UI改造-v1.2/核对基线.py` | PASS（77 API + 55 静态控件 + 动态 `['t2-skip-reason']`，未新增/删除 input/select/textarea） |
| `python -m py_compile workbench/app.py workbench/db.py workbench/customer_chat.py` | 0 错误 |
| 提取内联脚本 `node --check` | exit 0 |
| 全量工作台测试 | **919 通过 / 0 失败**（原断言全数保留；新增 `test_v12_redoB_frontend_static` 7 条 + node check） |
| `git diff --check` | 通过（仅 LF→CRLF 提示，无空白错误） |

### 5. 视觉自检（1440×1100 无头 Chrome 截图 + `--dump-dom` 结构实测）
- 改前：`$HERMES_HOME/cache/scratch/ui_v12_phaseB_before_leads.png`、`ui_v12_phaseB_before_drafts.png`
- 改后：`ui_v12_phaseB_after_leads.png`、`ui_v12_phaseB_after_drafts.png`、`ui_v12_phaseB_after_overview.png`（近期报告清洗验证）
- `--dump-dom` 实测：`#lead-rows` 渲染 25 行 `.item data-cid`、`#lead-page-info`「共 1846 条 · 第 1 / 74 页」；`#draft-list` 渲染 9 封 `.revrow`（与 `/api/drafts?date=2026-12-25` count=9 一致），首封 `.revrow.on`；`#ov-report-preview` 展示清洗后摘要（无 `>`/`**`）。
- 对照 `邮件审稿.png` / 原型 `review()` 逐项：`.reviewbar` 分段+日期+同步 ✓；左 `.revlist` 队列（公司/国家+标签/开场/型号报价+主题+状态时间）✓；右 `.revhead` 客户上下文 + `.factgrid` 8 项 + `.skuline` 型号胶囊 ✓；独立 `.revfoot` 保存状态/保存草稿/推箱覆推 ✓；编辑器卡 5 项检查 + 三列开场/型号报价/行业门槛 + 主题/正文/词数/查看检查详情 ✓；原型 `leads()` 列表卡 rowhead + `.item` 行 + 右侧箭头 ✓。
- 本环境 Read 工具不支持渲染 PNG，未逐像素人工比对；结论来自 `--dump-dom` 结构核对 + 截图落盘。

### 6. 遗留项（诚实标注）
1. 客户线索列表卡与邮件审稿采用原型组件骨架，但配色仍沿用 A 阶段 tokens 色值（`--accent` 蓝、`--blue-50` 选中底等），未逐像素对齐参考图字重/间距细节。
2. 邮件审稿左侧队列选中态沿用 `.on` 浅蓝底，未实现原型 `revlist` 横向滚动定位的自动滚动逻辑（不影响选中与编辑）。
3. 原型 `detail()` 抽屉为演示单字段，本阶段保留生产 `renderDrawer` 的 14 字段 PATCH 完整分组，形态与原型「客户档案」有差异（信息更全，非回退）。
4. Touch 2（二次跟进）子视图、获客树 / 影子 / 报告 / 设置页本阶段未重做，保持原视觉，未破坏。


## 十五、视觉重做 C 阶段（redoC · 获客树 + 影子实验室 + 数据报告 + 工作台设置）

保留 A/B 阶段成果（全局壳 / 今日概览 / 客户回信商机 / 客户线索 / 邮件审稿不回退），按 v1.2 原型 `tree()` / `shadow()` / `reports()` / `settings()` 与 `graphPanel()` 骨架真正重做剩余四页。红线全程遵守：只改 `workbench/static/index.html`，未改后端 / DB / tools / 数据库，77 API 不变，55 静态控件 + `t2-skip-reason` 不变，未新增 input/select/textarea，未 commit/push。

### 1. #view-tree 获客树（主库严格两层业务节点，默认只展开选中主干方向）
- 页头右侧按页动作 `#btn-open-strategy`「日更策略」（打开原 strategy-drawer 42 字段编辑器，`renderHeaderAction` 按 tab 显隐），铃铛 / 头像沿用壳。
- 顶部 `.tools` 四个入口：`#living-water-badge`「活水待审批 N」→ 活水控制台、`#btn-open-library`「词库」→ 词库 drawer（query_queue）、`#btn-open-sources`「来源台账」→ 词库 drawer 来源子页（sources.json + channels）、`#btn-open-lw-propose`「主轨补词」→ 活水控制台提议表单；右侧 `#graph-status-filter` 保留原高良率/活跃现货/止损/沙盒/待审批筛选。
- 图谱卡片 `.panel.graphbox`：标题「来源图谱」+ 蓝色胶囊 `.tag`「2 层业务节点」；工具栏「查询词明细」（`#btn-graph-querydetail` → 词库 drawer）+ 缩放 `- / 100% / +`（`#btn-graph-zoom-out` / `#btn-graph-fit` / `#btn-graph-zoom-in`）+ `☰ 节点索引`（`#btn-tree-index`）。
- 画布（保留 `#graph-wrap` / `#tree-graph` SVG）重写 `renderTreeGraph()`：三列标题 `01 汇总视图 / 02 主干 / 03 方向 · N/M`；**默认只展开选中主干 `state.tgFocusTrunk` 的方向**，其余主干折叠、方向经节点索引可达；选中路径亮蓝加粗、其余浅灰；根/主干/方向为原型卡片样式（圆点 + 名称 + `N 条` + `M 方向`）；点主干切换展开方向、点方向打开节点溯源抽屉、点汇总列打开来源台账。
- 底部 `#tree-foot-snapshot` 快照「`snapshotDate()` 快照 · X 个主干 · Y 个方向 · 数字为候选记录数」，X/Y 按 `/api/tree-graph` 动态生成不写死；右侧「仅展开选中路径，全部分支见节点索引」。
- 节点详情抽屉（五分组：数据概况/客户样本/查询词/节点配置/活水血缘）、节点索引定位真实节点、全部筛选与节点动作（补词/转正/停用/评估/改词/删词/审批/停止/活水血缘/去线索池看客户/台账）原样保留，不新增写操作。

### 2. #view-shadow 影子实验室（真实 parent_id 递归三/四层 + 含模拟卡）
- 页头 `#btn-shadow-propose`「＋ 新建提案」→ `openShadowProposalBox()`（原 proposal `<details>` 表单，生成仅落 proposed + pending_approval）。
- 顶部 4 张额度卡 `.flowstats`（今日批次/查询额度/活跃沙盒/验证日额，`#shadow-quota-*` 真实 `renderShadowQuota` 数据，点击 `scrollToRunSettings` 打开运行设置）。
- 主卡片 `.panel.graphbox`：标题「影子获客树」+ `#shadow-flow-status` 活水运行状态胶囊（`renderShadowFlowStatus` 按真实 worker/autopilot/Reoon 状态，不伪造运行中）+ 子注「动态森林与活水控制台 · 按 parent_id 递归三/四层」；工具栏三层/四层分段 `#shadow-layer-seg`（`setShadowDepth`，三层隐藏第四层、选中隐藏节点按 parent_id 上溯最近可见父级，切换不改变统计）+ 缩放 `- / 100% / +` + `节点索引`（`#shadow-btn-node-index`）。
- 画布内左侧活水来源列 `#shadow-flow-sources`（情报雷达/赢家裂变/断货信号，真实接口只读降级，`renderShadowFlowSources` 保留）；右侧点阵虚线框树画布（`#shadow-tree-graph` 保留 `shadowLayoutForest` 真实 `children || sub_branches` + `parent_id` 递归，列标题 `01 主干 / 02 方向 / 03 子枝 / 04 深层子枝`，不造假节点）。
- 底部 `#shadow-foot-snapshot`「`snapshotDate()` 快照 · N 个业务节点 · 数字为候选记录数」（N 按 `forest.nodes` 递归动态）；下方 `.lablist` 四入口 tabs（试验批次/模拟卡/情报雷达/任务日志）+ `⚙ 运行设置` 链接；模拟卡与单家晋升确认、409 防重、配额校验、任务诊断等全部旧动作保留。
- 保留 `#shadow-btn-layer-toggle`（隐藏兜底，满足 `toggleShadowLayer` 既有绑定与测试）。

### 3. #view-reports 数据报告（原型简洁卡片）
- `.panel` 卡片化：最近三日报告（真实 `overview.report`，`renderReportMd` 安全清洗，不露 Markdown 原始符号）、新增「回信与商机 · 口径摘要」（`loadReportsFbSummary`：回信口径来自 `/api/replies` stats 公司级去重，商机口径来自 `/api/feedback` customers 公司级去重，分开统计不伪造）、来源台账 / 审稿入口按钮（`#btn-reports-sources` / `#btn-reports-drafts`）。
- 保留真实库存构成 / 验证额度余额 / 来源归因 / 开场方式对比原始口径；缺失序列不画曲线、不造趋势、不造转化率。

### 4. #view-settings 工作台设置（原型 `.setting` 卡片）
- 外观与操作：列表密度舒适/紧凑分段 `#btn-compact-seg`（`setDensity` 沿用 `body.compact` 现有紧凑逻辑）、全局搜索「Ctrl / ⌘ + K」、旧版配色回退 `/?ui=legacy` 入口（`#btn-legacy-theme`）。
- 运行与配额：日更策略摘要 `#settings-mode-summary`（真实 `/api/mode`）+ `调整策略` `#btn-settings-mode` 打开原 42 字段抽屉、影子试验额/自动执行状态 `#settings-shadow-summary`（真实 `/api/shadow/autopilot`）、邮箱验证剩余/密钥尾号只读 `#settings-api-keys`（真实 `/api/overview` api_keys）。
- 高级参数折叠（影子抽验时段 / 真实邮件与生产库只读）；不新增 input/select/textarea。

### 5. 验证结果（真实执行）
| 命令 | 结果 |
| --- | --- |
| `python docs/工作台UI改造-v1.2/核对基线.py` | PASS（77 API + 55 静态控件 + 动态 `['t2-skip-reason']`） |
| `python -m py_compile workbench/app.py workbench/db.py workbench/customer_chat.py` | 0 错误 |
| 提取内联脚本 `node --check` | exit 0 |
| 全量工作台测试 | **919 通过 / 0 失败**（原断言全数保留，未新增/未弱化） |
| `git diff --check` | 通过（仅 LF→CRLF 提示，无空白错误） |

### 6. 视觉自检（1440×1100 无头 Chrome 截图 + `--dump-dom` 结构实测）
- 改前（HEAD 基线旧四页，A/B 未触及这四页 body）：`ui_v12_phaseC_before_tree.png` / `_shadow.png` / `_reports.png` / `_settings.png`。
- 改后：`ui_v12_phaseC_after_tree.png` / `_shadow.png` / `_reports.png` / `_settings.png`（路径 `$HERMES_HOME/cache/scratch/`）。
- `--dump-dom` 实测：
  - 获客树：标题「来源图谱」+「2 层业务节点」胶囊；列标题 `01 汇总视图 / 02 主干 / 03 方向 · 12/35`；`#tree-foot-snapshot`「12 月 25 日快照 · 7 个主干 · 35 个方向 · 数字为候选记录数」（动态）；`活水待审批（0）`。
  - 影子：4 额度卡 + `#shadow-flow-status`「活水运行状态」+ 左侧三来源 + 列标题 `01 主干 / 02 方向 / 03 子枝 / 04 深层子枝`；`#shadow-foot-snapshot`「12 月 25 日快照 · 47 个业务节点 · 数字为候选记录数」（动态 47）；四入口 tabs + `⚙ 运行设置`。
  - 报告：`#reports-fb-summary`「回信口径 待处理 0 条 … · 商机口径 已记录商机 140 家 …」；来源台账/审稿按钮。
  - 设置：`#settings-mode-summary`「启用模式 …」、`#settings-shadow-summary`「自动运行已开启 …」；舒适/紧凑 + `/?ui=legacy` + 高级参数折叠。
- 对照 `获客树.png` / `影子实验室.png` / 原型 `tree()`/`shadow()`/`reports()`/`settings()` 逐项：结构（页头按钮 / 顶部入口 / 图谱标题+胶囊 / 工具栏 / 列标题 / 底部快照 / 额度卡 / 活水来源列 / 四入口）一致；画布仍为 SVG 卡片节点（沿用既有 `#tree-graph`/`#shadow-tree-graph` 渲染与测试契约），非 HTML `.gitem` 卡片——这是与原型唯一的实现层差异，视觉形态（圆点/名称/N条/分支数/三或四列）已对齐。
- 本环境 Read 工具不支持渲染 PNG，未逐像素人工比对；结论来自 `--dump-dom` 结构核对 + 截图落盘。

### 7. 遗留项（诚实标注）
1. 画布节点仍用 SVG（`#tree-graph`/`#shadow-tree-graph`）而非原型 HTML `.gitem` 卡片，缩放/拖拽/选中沿用既有 SVG 交互；受既有测试契约（`id="tree-graph"` / `shadowLayoutForest` / `' C ' +` 等）约束，未切换为 HTML 矩阵。
2. 影子画布活水来源列放在 SVG 左侧独立 flex 列（非 165px 绝对定位 `feed` 卡片），虚线箭头为简化（来源只读卡片 + 状态文字），未逐像素复刻原型动画箭头。
3. 「改前」截图取 HEAD 基线旧四页（A/B 阶段未触及这四页 body，故旧视觉与 A/B 态一致）；A/B 态工作文件在编辑前未被独立快照，故未捕获「A/B 态 + C 前」精确版本。

## 十六、视觉重做 C2 修正（redoC2 · 方向列单列扇出 + 影子主次布局复位）

C 阶段落盘后视觉复核发现两处仍不符合 v1.2 原型，定向修正；**不回退 A/B/C 已通过部分**，保留全部旧功能 / ID / M36 / M37 / 77 API / 55 控件，不改后端 / DB / tools / 数据库，未 commit/push。

### 1. #view-tree 主库方向列改单列扇出
- `renderTreeGraph()` 方向列由 `cols=3` 三列网格改为**单列纵向扇出**：12 个方向不再横排 3 列铺成「方向串多半层」，改为在同一条纵向列内依次排列（`--dump-dom` 实测 12 个方向 `rect x` 全部为 `434`，单列）。
- 只给选中主干分配方向纵向条带（`bandH`），其余主干折叠只占主干卡高度、不铺方向；从选中主干右中到各方向左中的三次贝塞尔曲线单列正确扇出，选中路径亮蓝加粗、其余浅灰。
- 列标题 `01 汇总视图 / 02 主干 / 03 方向 · N/M` 中心点按单列重算（`leafX0 + wLeaf/2`）；方向长标签截断由 21 提到 24 字符并保留 `<title>` hover 全文；底部快照 `12 月 25 日快照 · 7 个主干 · 35 个方向 · 数字为候选记录数` + 右提示「仅展开选中路径，全部分支见节点索引」不变。
- 主库仍两层业务节点，不造第三/四层；节点详情/索引/筛选/活水审批/词库/来源台账/主轨补词与全部节点动作原样保留。

### 2. #view-shadow 影子实验室主次布局复位
- 运行设置 / Autopilot / Worker / 队列 / Reoon / 告警整块 `#shadow-run-card` **移出主流程**，迁入右侧抽屉 `#shadow-run-drawer`（`.drawer` 复用现有 openSideDrawer 互斥 + backdrop + Escape 关闭；默认折叠，只读展开不触发写入）。`#shadow-status` / `#shadow-warnings` / `#shadow-autopilot-toggle` / `#shadow-autopilot-quota` / `#shadow-btn-verify` / `#shadow-btn-refresh` / `#shadow-btn-autopilot-run` 全部控件 ID 与事件绑定原样保留。
- 主流程恢复为：页头 `+ 新建提案` → 4 张额度卡 → **「影子获客树」主卡**（左侧活水来源列 + 右侧点阵虚线框按 parent_id 递归，列标题 `01 主干 / 02 方向 / 03 子枝 / 04 深层子枝`，底部动态快照 `12 月 25 日快照 · 47 个业务节点`）→ **底部四入口 tabs（试验批次/模拟卡/情报雷达/任务日志）+ `⚙ 运行设置` 按钮**。
- `scrollToRunSettings()` 由「滚动到运行设置卡」改为 `openSideDrawer('shadow-run-drawer')`；额度卡点击、`#shadow-flow-status` 活水胶囊点击、`⚙ 运行设置` 按钮均打开该抽屉；`openSideDrawer` 互斥列表追加 `shadow-run-drawer`。
- 全部影子动作（批准执行/转正/嫁接/唤醒/改词/删词/剪枝/模拟卡晋升确认/409 防重/配额校验/任务诊断）保留。

### 3. 验证结果（真实执行）
| 命令 | 结果 |
| --- | --- |
| `python docs/工作台UI改造-v1.2/核对基线.py` | PASS（77 API + 55 静态控件 + 动态 `['t2-skip-reason']`） |
| `python -m py_compile workbench/app.py workbench/db.py workbench/customer_chat.py` | 0 错误（仅既有 SyntaxWarning，与本次无关） |
| 提取内联脚本 `node --check` | exit 0 |
| 全量工作台测试 | **919 通过 / 0 失败**（仅更新 `openSideDrawer` 互斥列表断言为 5 抽屉，原断言不弱化） |
| `git diff --check` | 通过（仅 LF→CRLF 提示，无空白错误） |

### 4. 视觉自检（1440×1100 无头 Chrome 截图 + `--dump-dom` 结构实测）
- 改后截图：`ui_v12_phaseC2_after_tree.png` / `ui_v12_phaseC2_after_shadow.png`（路径 `$HERMES_HOME/cache/scratch/`）。
- `--dump-dom` 实测：
  - 获客树：列标题 `01 汇总视图 / 02 主干 / 03 方向 · 12/35`；12 个方向卡 `x=434` 单列（无 `x=686/938` 三列残留）；`#tree-foot-snapshot`「12 月 25 日快照 · 7 个主干 · 35 个方向 · 数字为候选记录数」；7 主干（industry/ecosystem/geo/card/signal/unknown/websearch）+ root 汇总列齐备。
  - 影子：DOM 顺序 `#shadow-quota-grid → #shadow-forest-card → #shadow-entry-tabs → #shadow-btn-run-settings`（主流程正确）；`#shadow-run-card` 与 `#shadow-status`/`#shadow-btn-verify`/`#shadow-autopilot-toggle` 均位于 `#shadow-run-drawer` 内（已移出主流程）；额度卡真实值（2/2 · 8/8 · 0/2 · 40/底仓 10）；`#shadow-foot-snapshot`「12 月 25 日快照 · 47 个业务节点 · 数字为候选记录数」；列标题 01–04 与三活水来源齐全。
- 本环境 Read 工具不支持渲染 PNG，未逐像素人工比对；结论来自 `--dump-dom` 结构核对 + 截图落盘。

### 5. 遗留项（诚实标注）
1. 画布节点仍用 SVG（`#tree-graph`/`#shadow-tree-graph`）而非原型 HTML `.gitem` 卡片，缩放/拖拽/选中沿用既有 SVG 交互（受既有测试契约约束）。
2. 影子活水来源列为 SVG 左侧 flex 列 + 状态文字，未逐像素复刻原型动画虚线箭头。
3. 影子树画布仍按 `shadowLayoutForest` 全量递归铺开整片森林（受 redoC 既有实现约束），本次仅复位「额度卡 → 树 → 四入口」主次顺序与运行设置抽屉化，未改树谱布局算法。

## 十七、视觉重做 C3 修正（redoC3 · 影子树只展开选中路径与兄弟 + 顶部深色横幅重影修复）

C2 通过其余检查，但 `#view-shadow` 仍把整片森林一次全铺开，与 v1.2 原型 `影子实验室.png` 不符；本轮定向修正为「原型式只展开选中路径」，并顺修顶部深色横幅文字重影。**不回退 A/B/C/C2 已通过部分**，保留全部旧功能 / ID / M36 / M37 / 77 API / 55 控件，不改后端 / DB / tools / 数据库，未 commit/push。

### 1. `shadowLayoutForest` 由「整森林全展开」改为「只展开选中路径与兄弟」
- 重写 `workbench/static/index.html` 的 `shadowLayoutForest()`：先沿 `parent_id` 建 `byId/parentOf/depthOf` 索引（仅遍历真实递归结构、不造节点），再由 `state.shadow.selectedNodeId` 上溯得到选中路径 `pathList/pathSet`，然后：
  - `01 主干` 列固定纵向排列全部 5 个真实主干（competitor / ecosystem / geo / industry / policy_expo，均可见可点）；
  - 仅沿选中路径逐层展开「选中节点所在分支」的直属子节点（`maxExpandDepth = min(maxDepth, selectedDepth + 1)`），兄弟节点全显用于横向比较，未选中分支的子节点不展开；
  - 保留递归深度护栏 `depth > 12`（真实层级最深 4 层，防环/异常下钻）。
- 点击任意节点改 `selectedNodeId` 后按 `parent_id` 重建可见列；三层/四层切换只改显示深度、不改数据/统计。

### 2. 选中路径高亮 + 兄弟/其他主干弱化
- 连线：`layout.pathSet` 命中的边（根→选中主干→选中方向→选中子枝）改 `stroke=var(--accent)` 亮蓝、宽度 2.4、opacity 1；其余兄弟/主干连线弱化为状态色、宽度 1.4、opacity 0.42。
- 节点：选中节点蓝底 `#DBEAFE`/蓝边 `#2563EB`/蓝字 `#1E40AF`、描边 2.8；路径祖先保留状态色但描边 2.1、opacity 1；兄弟与其他主干 opacity 0.55、描边 1.2 弱化（状态仍由图例/详情/悬停保留）。
- 右侧节点详情仍显示选中节点真实指标与全部操作；底部快照 `12 月 25 日快照 · 47 个业务节点 · 数字为候选记录数` + 右提示「仅展开选中路径，全部分支见节点索引」可见。

### 3. 顶部深色横幅文字重影修复 + 顶部留白对齐
- `.shadow-banner` 由 `font-weight: 600` 改为 `500` 并显式 `-webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; text-shadow: none`：消除 CJK（Microsoft YaHei 无 600 字重时的合成粗体）在深色底上的「重影/模糊」，横幅文案单层清晰，语义不变。
- 影子树列标题留顶距 `TOP=48`（获客树已通过部分不回退），列标题与节点区域对齐、根节点/标题顶部大块留白减轻松。

### 4. 验证结果（真实执行）
| 命令 | 结果 |
| --- | --- |
| `python docs/尖兵工作台UI改造-施工交接包-v1.2/工作台UI改造-v1.2/核对基线.py` | PASS（77 API + 55 静态控件 + 动态 `['t2-skip-reason']`） |
| `python -m py_compile workbench/app.py workbench/db.py workbench/customer_chat.py` | 0 错误（仅既有 SyntaxWarning，与本次无关） |
| 提取内联脚本 `node --check` | exit 0 |
| 全量工作台测试 | **919 通过 / 0 失败**（基线不丢，0 失败） |
| `git diff --check` | 通过（仅 LF→CRLF 提示，无空白错误） |

### 5. 视觉自检（1440×1100 无头 Chrome CDP 实测）
- 改后截图：`ui_v12_phaseC3_after_shadow.png`（默认选中 competitor）、`..._eco.png`（选中 ecosystem）、`..._deep.png`（选中 ecosystem/kit-shop/competition-kit-shop 递归到第 4 层）、`..._3layer.png`（三层隐藏第 4 层）、`..._index.png`（节点索引 47 条）。路径 `$HERMES_HOME/cache/scratch/`。
- CDP 实测（`Runtime.evaluate` 逐层模拟点击 `.sgnode`）：
  - 默认：5 主干 + 1 方向（competitor/dynamixel-alt），仅选中路径展开；
  - 点 ecosystem：5 主干 + 5 方向（bom-docs/crowdfunding/kit-shop/opensource-gh/pdf-manual）兄弟全显；
  - 点 kit-shop → competition-kit-shop → 递归展开 graft-q7 / graft-q9（第 4 层），其余折叠；
  - 三层切换：列标题收为 `01 主干 / 02 方向 / 03 子枝`，graft-q7/q9 隐藏、选中回退最近可见父级，数据/统计不变；
  - 节点索引 `#shadow-node-index` 实测 `total=47`（全部真实节点可达），三层下 `hidden=2`（第 4 层两个末级节点）点击自动展开祖先。
- 本环境 Read 工具不支持渲染 PNG，未逐像素人工比对；结论来自 CDP DOM 结构实测 + 截图落盘。

## 十八、最终汇总（本轮提交）

- **范围**：仅 `workbench/static/index.html`、`workbench/static/index.v1.html`（旧版备份）、`workbench/test_workbench.py`；`app.py / db.py / customer_chat.py / tools/*` 零改动；77 API、55 静态控件 + `t2-skip-reason` 不变。
- **完成页面**：全局壳、今日概览、客户线索、邮件审稿、客户回信/商机卡片、获客树（主库两层，默认只展开选中主干，方向单列扇出）、影子实验室（parent_id 递归三/四层、默认仅展开选中路径、四入口含模拟卡、运行设置抽屉）、数据报告、工作台设置。
- **最终验证**：`核对基线.py` PASS；`py_compile` 0 错；内联脚本 `node --check` exit 0；全量 `workbench/test_workbench.py` **919 通过 / 0 失败**；`git diff --check` 通过；1440×1100 无头 Chrome 8 页截图与原型逐页对照。
- **回退**：`?ui=legacy` 配色回退 + `cp workbench/static/index.v1.html workbench/static/index.html` 恢复改造前完整旧版。
- **旧版与并行线**：`docs/工作台UI改造*`、v1.2 交接包/zip、V4.3 文档等并行线未跟踪文件未改、不纳入本次提交。

## 十九、12-26 最终收口（commit `b0fc602`）

- **提交范围**：仅 `workbench/static/index.html` 与 `workbench/test_workbench.py`（786 insertions / 199 deletions）；`app.py / db.py / customer_chat.py / tools/*` 未改。
- **最终补齐/收口**：影子页「最近加速会话」摘要条 + 「加速证据」弹窗（completed/partial/cancelled/failed 可点开看步骤、用量、公司画像与拒因）；已联系客户商机进展卡片独立展开编辑（保留反馈与 5 项商机字段）；审稿区客户上下文/背调/产品匹配/正文编辑/QA/保存覆推可达；数据报告商机统计改用后端 `fb.opp_stats`；今日概览「非特效终端」/「二次跟进」文案与布局溢出修复。
- **最终验证**：`node --check` exit 0；`git diff --check` 通过；全量 `workbench/test_workbench.py` **1026 通过 / 0 失败**（C01 已同步 B 线满额 2→1 天；`test_task_center` 8/8、`test_review_a_fixes` 3/3）；55 静态控件 + `t2-skip-reason`、M36/M37、`index.v1.html` 回退保留。旧 `核对基线.py` 仍按 77 API 断言，当前已 84 API（2A +2、2B +5），按增量核对 84 API / 55 静态控件。
- **历史说明**：本文件前 18 节中的 896/919 断言与 77 API 为当时记录；后续 2A/2B/S4/N3-N4 后的最终计数以本节 **1026/0** 为准。

## 二十、12-26 15:16 模拟卡「背调待补」角标（commit `2d83377`）

- `workbench/static/index.html` 的 `shadowCardHtml` 在 `c.backfill_pending` 时显示 `<span class="badge warn">背调待补</span>`；未新增静态控件（55 基线保持），晋升按钮/后端硬门禁不改。
- 配套 `workbench/shadow_cards.py` 放宽模拟卡可见性并返回 `backfill_pending`；`workbench/test_workbench.py` 新增 `[M33]` 回归。
- 最终验证：`node --check` RC=0；`workbench/test_workbench.py` **1029 通过 / 0 失败**；`/api/shadow/cards` 实测 315/316/324 `backfill_pending=true` 不可晋升、332/333/335 补齐后 `backfill_pending=false`。
