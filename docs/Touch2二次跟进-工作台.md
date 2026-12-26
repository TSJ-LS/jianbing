# Touch 2 二次轻跟进 + 工作台 v3.2（信息减负 / SVG 知识图谱 / 活水预留槽位）

> 2026-12-22 上线。v3.1 阶段 1 = 纯后端 + 数据迁移 + API（commit `abf8bf5`）；v3.2 阶段 2 = Web 工作台改版 + Touch 2 前端工作区 + 知识图谱（commit `2f46f8e`）。
> 红线：冷开发 / Touch 2 只推草稿箱、绝不自动发信（工作台独有的 SMTP 仅限「销售反馈 → 客户对话」1 对 1 人工确认单封回复，与 Touch 2 隔离）；Touch 2 生成只落 `draft`，必须人工确认推箱；不新增 Hermes cron；不碰 B 线采集 / 出卡脚本；`outreach_drafts` 的 `UNIQUE(candidate_id, recipient_email)` 与首封审稿逻辑零改动。

## 1. 数据表 `followup_drafts`

`workbench/db.py::migrate_touch2()`（幂等，缺表时先 `backup_db("before-touch2")` 再建表）：

- 列：`id` PK AUTOINCREMENT、`parent_draft_id`、`candidate_id`、`touch_no`（默认 2）、`recipient_email`、`in_reply_to_message_id`、`angle`、`subject`、`body`、`qa_passed`、`qa_errors`、`status`（`draft` / `pushed` / `sent` / `skipped`）、`imap_pushed_on`、`sent_message_id`、`sent_at`、`skip_reason`、`created_at`、`updated_at`
- 唯一约束：`UNIQUE(parent_draft_id, touch_no)`
- 状态流转：`draft` →（push）`pushed` →（sync_sent 回填）`sent`；或 `draft` →（skip）`skipped`

## 2. 资格与 7 重免打扰硬锁（6 重基础锁 + 工作台人工回复锁，`tools/touch2.py`）

**严格准入**：仅 `outreach_drafts` 中 `COALESCE(sent_message_id,'')<>''` 且 `COALESCE(sent_at,'')<>''` 的首封（排除早期无真实发信 ID 的批次）。

**5 个工作日硬口径**：按 `outreach_drafts.sent_at` 转本地日期算到今天的工作日天数（周一至周五，`min_biz_days=5`，`max_cal_days=30` 超窗排除）；**不回落** `candidates.sent_on` 或 `card_date`。

**6 重基础硬锁 + 第 7 锁**（命中任一即进 `blocked_summary` 并返回 `blocked_reason`；v3.4.1 起 `reply_events` 硬锁含未忽略 `mailbox_moved`，`auto_ack` 不锁；第 7 锁见下表后说明）：

| # | 锁 | 判定 |
|---|---|---|
| 1 | 回信 / 退信 / 邮箱迁移 | `reply_events` 同 `candidate_id` 或 `draft_id` 有未忽略（`COALESCE(ignored,0)=0`）的 `replied / referral / bounced / mailbox_moved`（无论是否 confirm）；`ooo` 则距 `received_at` 额外顺延 +7 自然日并带 `had_ooo=True`；`auto_ack` 不进此锁 |
| 2 | 销售反馈 | `feedback` 存在该 `candidate_id` 或邮箱的非空有效记录（含 `FB_RESULTS` 新增「旧箱迁移」：不写「回复」不计有效回信率，但仍触发本硬锁） |
| 3 | 退订 | `unsubscribe_blacklist` 命中邮箱或 `root_domain` |
| 4 | 候选死亡 / 硬剔 | `candidates.verify_status in ('invalid','spamtrap')` 或 `status in ('rejected','parked_qdd')` 或 **`LOWER(COALESCE(bucket,''))='hard_reject'`**（B 线 27bc524：已发单保留 `status='delivered'` 只改 bucket，如 #888 → 返回 `candidate_bucket:hard_reject`，绝不进 Touch 2） |
| 5 | 已有跟进 | 已存在 `followup_drafts` 且 `status in ('pushed','sent','skipped')` |
| 6 | 推箱二次复查 | `POST /api/followups/{id}/push` 前 `precheck_push` 走 `_evaluate(today)` 实时重跑 1–4 项，并补 `ooo_pending` → `ooo_gate` 与 30 天超窗 → `out_of_window`（防生成后客户恰好回信 / 退信 / 回 OOO / 跨窗） |

- `upcoming`：已发但未满 5 个工作日且未命锁的封数（仅预览，`/api/followups/eligible` 同时返回 `upcoming_items` 供 UI 展示，含 `biz_days` / `biz_days_left` / `wait_reason` / `ooo_gate_date`）。
- **工作台人工回复锁（2026-12-25 新增，第 7 锁）**：`customer_outbound_emails` 表存在且该候选已有工作台「销售反馈 → 客户对话」人工发出记录时，`_check_locks` 追加 `customer_outbound:manual_reply`，与既有锁同样阻断 Touch 2 / `blocked_summary` / `upcoming`；表不存在时安全跳过。

## 3. 生成、角度与硬 QA

- 复用 `tools/llm_client.py`（DeepSeek）；输入首封 subject + body 与候选背调。
- 5 类新筹码角度：`step_cad`（3D STEP 图纸）、`wire_custom`（线长 / 端子定制）、`sample_spec`（样机实测 / 规格）、`referral_nudge`（轻转介）、`moq_restock`（渠道 7 天混批）。
- 主题默认 `Re: <去前缀后的首封主题>`。
- `qa_check_touch2(subject, body, parent_body)` 硬门禁：
  - 去签名正文词数 ≤ 55 词（落款保留 `Best,` / `Suzhi Ou`）
  - 禁空话黑名单（just checking in / circling back / bumping this / touching base / did you see my last email 等）
  - 严禁出现首封正文未提及的新 SKU 型号；严禁改价（SKU 识别 = 原大写严格式 ∪ 大小写无关且**必含数字**式：小写新 SKU `ds-r099x` 也拦，`low-cost` / `high-torque` / `re-check` 不误伤）
  - 纯 ASCII、无外链、至多 1 个 `?` 且落结尾
- 生成最多自动打回重试 2 轮；**只落 `status='draft'` 预览，绝不自动推草稿箱**。

## 4. REST API（`workbench/app.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/followups/eligible` | `eligible`（待跟进）/ `eligible_count` / `upcoming` / `upcoming_items` / `blocked_summary` |
| GET | `/api/followups?status=` | 跟进草稿列表（含 `parent_body` / `parent_sent_message_id` / `parent_subject` / `parent_sent_at`） |
| POST | `/api/followups/generate` | body `{parent_draft_id, angle, instruction?}` → 生成 / 重写入库 draft，返回 `{id, qa_passed, qa_errors, attempts, ...}` |
| PUT | `/api/followups/{id}` | `{subject, body}` 手工修改并重新更新 QA 状态（仅 `draft` 可改） |
| POST | `/api/followups/{id}/qa` | 实时校验；可带未保存覆盖 `{subject, body}`（不写库，返回 `persisted=false`） |
| POST | `/api/followups/{id}/push` | `precheck_push`（全部免打扰锁（7 锁）+ `ooo_gate` / `out_of_window` + 实时 QA）→ `backup_db("before-touch2-push")` → 同线程推 `\Drafts` → 按新 Message-ID 读回 → 删同收件人同 `Re:` 旧草稿（绝不删首封）→ 写审计；与 `_REPLY_SYNC_MUTEX` 互斥 |
| POST | `/api/followups/{id}/skip` | `{reason?}` → `status='skipped'` + 写动态 |

`workbench/activity.py` 新增 `followup` 分组：`followup_generated` / `followup_pushed` / `followup_skipped` 等；`_activity.jsonl` 不记正文。

CLI：`python tools/touch2.py --eligible [--db PATH] [--today YYYY-MM-DD]` 只读打印 eligible / upcoming / blocked 统计；不传 `--eligible` 直接 `ap.error` 退出。

## 5. 推箱与双向联动

- `workbench/mailbox.py::build_followup_message(env, to_addr, subject, body, in_reply_to)`：写入 `Subject: Re: ...`、`In-Reply-To: <parent_mid>`、`References: <parent_mid>`；复用 `ImapSession` 6 步安全推 `\Drafts`，只替换同主题 / 同收件人的旧 `Re:` 草稿。
- `tools/outreach_push.py::sync_sent`：`_sync_sent_followups` 三重门禁 + `sent_day` 消歧 → 回填 `followup_drafts.sent_message_id / sent_at / status='sent'`：① Sent 主题本身必须带回复前缀（`Re:/AW:/SV:/Fwd:/回复:` 等，无前缀首封绝不走 `_base` 匹配）；② 头里带 `In-Reply-To` 时优先按 `in_reply_to_message_id` 精确校验；③ 待写 mid 与对应 `parent_draft.sent_message_id` 归一化相同 → 拒写；同收件人同 `Re:` 主题多行时优先 `imap_pushed_on` 为空或 `<= sent_day` 的最近一行；外层 `has_fu` 传入避免逐收件人重查 `sqlite_master`。
- `tools/reply_sync.py::_find_sent_draft_by_mids`：同时查询 `outreach_drafts.sent_message_id` 与 `followup_drafts.sent_message_id`（表存在时），命中 Touch 2 回信自动关联回原 `candidate_id` / `parent_draft_id`。

## 6. 工作台 v3.2 使用说明

**开发信审稿台**顶部二级子标签：`首封审稿`（默认，原区域 / 交互零改动）｜ `Touch 2 跟进`（角标 `待跟进 N · 冷却中 M`）。

Touch 2 子视图操作步骤：

1. 左侧筛选选「冷却中预览 / 待跟进」→ 点选客户；右侧显示「首封摘要」（主题 + 正文 + 发信时间 + UUID 锚定状态，可折叠）。
2. 选 5 个角度芯片之一，可填补充指令，点「DeepSeek 生成 / 重写」（仅待跟进或已有 draft 可点）；成功后落 draft，自动填入 Re: 主题与正文。
3. 手工微调正文，观察 `xx / 55 词` 与「实时 QA」绿灯 / 红灯（`POST /api/followups/{id}/qa`，320ms 防抖）；红灯项会列出具体原因。
4.「保存草稿」只更新 DB；「安全推入草稿箱」弹 `confirmDialog` 二次确认，成功后 toast 提示删除的旧 `Re:` 草稿数；「跳过本条」填原因后置 `skipped`。
5. `draft` 状态下才可编辑 / 推箱 / 跳过；`pushed` / `sent` 后只读展示。
6. 推箱 / 跳过成功后 `state.t2.selected` 同步为 `{kind:'followup', ...}`；「DeepSeek 重写」仅在 `(selected.kind==='eligible' && !fu) || fu.status==='draft'` 时可点；`t2Push` 只在失败路径恢复按钮，成功后由 `renderT2Panel` 按只读态禁用。

**总控行动卡**：4 张卡（待审首封 / 待跟进 Touch 2 / 待确认回信 / 非鬼屋终端现货）可点击直达；「今日行动与动态｜额度与 3 日报告」二级切换；动态筛选新增「二次跟进」。

**获客树知识图谱**（`GET /api/tree-graph`）：

- 三层：`root` → `trunks`（industry / ecosystem / geo / signal / card / websearch）→ `leaves`（当前 33 叶）。
- 状态：`core`（高良率主力，绿）、`active`（活跃 / 渠道现货，蓝）、`stopped`（0 产出止损，灰虚线）；预留 `sandbox` / `pending_approval`（琥珀虚线）——在 `sources.json` 中给条目声明 `"tree":"sandbox"` 或 `"status":"pending_approval"` 即可自动点亮，阶段 3 活水直接使用。
- 每个叶子：`id / trunk / label / status / total / live / in_stock / delivered / sent / replied / pending_queries / done_queries / yield_rate / queries[] / living_water`；`queries[]` 含 `id / query / bucket_hint / status / found_cnt`；`living_water: {status: "reserved", batches: [], events: []}`（顶层同结构，阶段 3 直接写批次与事件，UI 零改动渲染）。
- 视觉：纯原生 SVG 左→右三层，三次贝塞尔连线；连线粗细按 存活 + 交付 + 已发 体量分档（0 产出细虚线）；叶子按树干分组、每组 3 列排布（viewBox 约 1114×694，一屏可读）；滚轮缩放、拖拽平移（位移 >4px 松手不触发节点 click，避免误开溯源抽屉）、状态筛选胶囊、「自适应居中」、「活水待审批（0）」徽章。
- 抽屉：「策略设置」（原 `mode.json` 表单）、「词库与台账全表」（`query_queue` / `sources.json` / `channels`）、点击节点「节点溯源」（① 漏斗 采词→入池→存活→现货→交付→回复 + 去线索池看该节点客户；② 查询词明细与就地新增 / 删除；③ 活水血缘与溯源日志预留空态）。

**其余页面**：线索池主表 6 列 + 背调抽屉顶部「来源血缘（树节点 / 来源）+ 活水批次预留槽位」；反馈页拆「客户反馈回填｜归因统计（按 tree_node_id / hook_type）」二级子标签，顶部「待确认回信 / 退信」卡片与 `:35` 自动同步状态保留；确认回信重渲染前采集 `.fb-note` 未保存备注到 `state.feedback.notes` 并优先回填（不冲掉手工输入）。

## 7. 生产迁移与当前数据（2026-12-22 15:08 迁移 · 17:11 重启 · 12-23 09:05 实测）

- B 线 `enrich_candidates.py` 长事务写锁导致 14:41–15:02 多次启动迁移 `database is locked`；锁释放后 15:08 启动完成迁移，备份 `02-线索/backups/leads-20261222-150839-025608-before-touch2.db`。
- 启动日志：`✅ Touch 2 表就位（followup_drafts）` / `✅ 自动同步回信 / 退信：已开启（每小时 :35，下次 15:35）`。
- 12-22 17:11 重启加载审查修复版（新 PID 67768）；`_read_balance` 兼容无表头 `balance_log.csv` → 总控额度图 days 151（此前为 0）。
- 生产只读冒烟（12-23 09:05）：`/api/overview` → `touch2_eligible_count 0` / `touch2_upcoming_count 36` / `replies_pending_count 0` / `non_anim_terminal_stock 0` / `drafts_pending_review_count 30`；`/api/followups/eligible` → eligible 0 / upcoming 36 / `blocked_summary {'reply_event:referral': 3, 'feedback': 3, 'candidate_bucket:hard_reject': 1}`；`/api/tree-graph` → 33 叶（core 18 / active 9 / stopped 6）。
- 首封最早 12-21 发出，未满 5 个工作日 → 当前 eligible 0 属预期。

## 8. 回归与验收

- `python workbench/test_workbench.py` → **1029 通过 / 0 失败**（2026-12-26（含 V4.3 A 线第一波 29 条 + 第二波 2A 31 条 + 2B 37 条）：v3.4.1 + v4.0-Shadow P1/P2/P3/P4 + P4 审查修复 + 影子 UI 可视化/拖拽 + DeepSeek 搜索兜底/总控 UI/晚间审查修复 + 雷达 DeepSeek 兜底/Phase 4.2 Autopilot/质量门禁 + 代码审查 11 条 [M29] 8 条 + reply_sync v2 [M30] 23 条 + 销售反馈客户对话 [M5] 34 条（含 Touch 2 `customer_outbound:manual_reply` 锁）+ ai_draft 防呆 [M32] 6 条后；v3.2 阶段 2：tree-graph 三层 / 状态 / 漏斗 / 查询词 / 活水预留 / sandbox·pending_approval 注入、overview 5 计数、Touch 2 前端静态 DOM、qa 覆盖态 `persisted=false`、API 路由 31 条；审查修复 `[M9]` 18 条：首封无 Re: 不命中 followup、父子同 Message-ID 拒写、多 parent 按 `imap_pushed_on <= sent_day` 消歧、`bucket='hard_reject'` 仍被拦、小写新 SKU 拦且 `low-cost` 不误伤、`precheck_push` 拦 OOO 顺延与 30 天超窗、`ensure_touch2_migration` 缺列补修、前端 4 项静态）；`customer_outbound_emails` 现区分 `workbench_chat` / `imap_sent` 两种来源，`customer_outbound:manual_reply` 锁按候选任一人工回复记录命中。
- `node --check`（内联 JS）0 报错；`python tools/test_invariants.py` 当前 **463 ✅**（12-25 V4.3 B 线 d8dd9a6 后）；`python tools/health_check.py` ✅
- 8788 端到端冒烟（临时库快照 + 真实前后端）：5 页 console 0 报错；首封审稿列表 / 编辑区 / QA 灯零回归；Touch 2 冷却中 32 + 拦截 1 + 首封摘要；图谱 33 叶 + ptz 溯源抽屉（漏斗 / 11 条查询词 / 活水空态）；线索池 6 列 + 25 行详情；反馈 112 行 + 归因统计。

## 9. 红线

- Touch 2 只推草稿箱、不代发（Touch 2 链路无 SMTP 发送、无 `/send`）；推箱必须过 `confirmDialog` 二次确认。工作台独有的 SMTP 仅用于「销售反馈 → 客户对话」1 对 1 人工确认单封回复，与 Touch 2 隔离。
- 生成只落 `draft`；`push` 前二次复查免打扰锁 + `qa_passed`。
- 绝不误删首封草稿（只删同收件人 + 同 `Re:` 主题旧草稿）。
- 不修改 `candidates.status` / `verify_status`（除人工在反馈页确认退信时显式 `mark_invalid`）。
- 首封 Sent 绝不误命中 followup：无回复前缀直接忽略，待写 mid == parent `sent_message_id` 拒写；`bucket='hard_reject'` 候选一律不进 Touch 2；推箱二次复查必须含 OOO 顺延与 30 天超窗。
- v3.4.1：未忽略 `mailbox_moved` 永久锁（同 bounced），`auto_ack` 不锁；`mark_auto_ack` 不写 feedback。
- 所有新增迁移先 `backup_db(...)`；测试只用临时库 + Mock IMAP / LLM。
- 2026-12-25 补充（M37）：商机进展写入 `feedback` 时 `result/note` 均为空，不命中 `feedback` 硬锁（Touch 2 查询要求 `result` 或 `note` 非空）；仅有实际反馈/备注的 feedback 行才拦 Touch 2。
