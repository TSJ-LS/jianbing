# 回信 / 退信只读同步（reply_sync）

> 2026-12-22 上线 · A 线（工作台）· 配套 `tools/outreach_push.py` 的 `sync_sent` 升级
> 2026-12-23 v3.4.1 增补：`mailbox_moved / auto_ack` 分类、`POST /api/replies/{id}/migrate`、`action=mark_auto_ack`、`FB_RESULTS 旧箱迁移`
> 2026-12-25 v2 增补：工单二封防断链（reply_events Message-ID 反查 / ticket_id / parent_reply_id）、fresh_body 引用截断、11 类业务意图 + 3 类 system 双层分级、净回复率四组筛选、一键退订拉黑（commit f0decee）
> 2026-12-25 v2.1 / M34 / M35 增补：顶部 reply-above 分隔线修复、LLM 降级统一 `unclassified`、`_MOVED_RE` 前置、换邮箱不判 referral、`POST /api/replies/reclassify` + `PATCH /api/replies/{id}/intent`（M33 f38a7dc）；企邮 `\Sent` 手动回复同步 `source=imap_sent` + 单客户 `sync-history` 回溯（M34 19c2761）；聊天抽屉历史引用折叠与展示清洗 `body_main/body_quoted`（M35 4febe34）
> 2026-12-25 M36 / M37 增补：代码审查 15 条修复（短回复 reply-above / Cc 命中收件人 / ticket_id sender_changed / 重判双锁 / 去重前置；M36 d6cf250）；回信统计按 candidate_id / root_domain 去重（`pending_manual / companies_with_events / human_reply_companies / demand_companies`）与脱敏 9 条回放 8/4/3（M37 5b1643e）
> 代码：`tools/reply_sync.py`、`tools/reply_sync_cron.py`、`tools/touch2.py`、`workbench/db.py`（`migrate_reply_sync`）、`workbench/app.py`、`workbench/static/index.html`

## 1. 红线（硬约束）

- 所有文件夹扫描（INBOX / 垃圾箱 / Archive / 已发送）一律 `M.select(..., readonly=True)` + `BODY.PEEK[...]`（UID SEARCH / UID FETCH），**绝不改变邮箱未读态**、绝不 STORE / EXPUNGE / COPY。
- **绝不自动改 `candidates.status` / `verify_status`**；回信 / 退信只写 `reply_events(confirmed=0, ignored=0)`，必须经操作员在工作台「销售反馈回填 → 待确认回信 / 退信」卡片确认后才入账 `feedback`；退信只有在人工**显式勾选** `mark_invalid` 时才把候选标 `verify_status='invalid'`（`verify_note` 追加 `[bounce YYYY-MM-DD]`）。
- **mailbox_moved / auto_ack 不入有效回信**：不能通过 `confirm` 写入「有回复」`feedback`；`mailbox_moved` 必须人工「确认迁移并排期重抓」（`POST /api/replies/{id}/migrate`）或忽略，`auto_ack` 仅忽略或「标为工单回执」（`mark_auto_ack`）；`auto_ack` 不锁 Touch 2。
- **一键退订必须人工确认**：`action="unsubscribe"` 只能在操作员工作台二次确认后执行；单事务写 `unsubscribe_blacklist`（email + 可选 root_domain，`reason='reply_unsub'`）、`reply_events.confirmed=1`、`feedback(result='退订')`；绝不自动退订或自动改 `candidates.status/verify_status`。
- `02-线索/_activity.jsonl` 只记摘要（≤80 字），不写邮件正文 / snippet / 密钥。
- 未命中候选的无关邮件（系统通知、广告等）直接跳过，不存库。

## 2. 数据库增量（`workbench.db.migrate_reply_sync`，幂等）

- `outreach_drafts` 增补列：`sent_message_id TEXT`、`sent_at TEXT`
- 新建 `reply_events`：`id, folder, uidvalidity, uid, event_type(replied|referral|ooo|bounced|mailbox_moved|auto_ack), message_id, in_reply_to, from_email, subject, snippet(≤200 字，mailbox_moved 首部可带 `[迁移目标: ...]`), received_at, candidate_id, draft_id, match_method, confirmed(0), ignored(0), created_at`，`UNIQUE(folder, uidvalidity, uid)`
- **v2（2026-12-25）幂等补 6 列**：`intent_label TEXT DEFAULT ''`、`action_required TEXT DEFAULT ''`（urgent / normal / none）、`ai_summary TEXT DEFAULT ''`（≤120 字）、`ticket_id TEXT DEFAULT ''`、`parent_reply_id INTEGER`、`revisit_after TEXT DEFAULT ''`（YYYY-MM-DD，软拒绝建议回访日）；新表 DDL 同步包含。
- v3.4.1 无需新增表/列：`event_type` 与 `snippet` 仅语义扩展，旧库天然兼容；`migration_target` 由 `/api/replies` 从 snippet 头部解析返回。
- 新建 `imap_cursors`：`folder PRIMARY KEY, uidvalidity, last_uid, updated_at`
- 缺列 / 缺表时先备份（落 `02-线索/backups/`）：基础迁移 `backup_db("before-reply-sync")`；仅 reply_events v2 6 列缺失时 `backup_db("before-reply-v2")`；全列已存在则无备份、无变更。并发首次请求同时迁移遇到 `duplicate column` 复查后视为已补齐。
- 2026-12-25 生产 v2 迁移：备份 `02-线索/backups/leads-20261225-121041-811654-before-reply-v2.db`，历史 9 行完整保留；旧行空 `intent_label/action_required` 由 API 读取时按 `event_type` 回落识别。
- 工作台启动时（`tools/workbench.py` 的 `ensure_reply_sync_migration`）会自动检查并在缺失时先备份再迁移；`/api/replies*` 也会懒执行同一迁移。

## 3. `sync_sent`（`tools/outreach_push.py`，向后兼容）

- 签名 `sync_sent(con, env, days=30)`；原 2 参调用不变；内部幂等补列 `sent_message_id` / `sent_at`。
- 用 `email.message_from_bytes` + `decode_header / make_header` 正确解析 `TO / DATE / SUBJECT / MESSAGE-ID`（解决多行折叠头与编码主题）。
- **解耦回填**：即使 `candidates.sent_on` 已有值，只要匹配草稿的 `sent_message_id` 为空，就把 Sent 里的最终 `Message-ID` 与 `sent_at` 回填进去（Webmail 发送后会重新生成 Message-ID，草稿箱里那个 ID 不能用来匹配回信）。
- `sent_on` 优先用邮件 `Date` 头转本地日期（`YYYY-MM-DD`），解析失败回落 `date.today()`；**已有 `sent_on` 不覆盖**。
- 草稿匹配优先级：① `LOWER(recipient_email)=LOWER(to_addr)` 且规范化主题一致；② 销售改过主题时，兜底同 `recipient_email` 下 14 天内已推且 `sent_message_id` 为空的最近一行。
- 只在字段为空时写；重复跑幂等；全程 `readonly=True` + `BODY.PEEK[HEADER.FIELDS (TO DATE SUBJECT MESSAGE-ID)]`。

## 4. `tools/reply_sync.py`（可 import，也可独立 CLI）

- 文件夹发现：INBOX + 垃圾箱（`\Junk` 标志，或名称含 junk / spam / 垃圾邮件 / 垃圾箱，按 modified-UTF7 解码后判断）+ `\Archive`（如存在）。
- 游标：`imap_cursors(uidvalidity, last_uid)`；首次或 UIDVALIDITY 变更时按 `SINCE` 回看 `--days`（默认 30）天；之后 `UID <last_uid+1>:*` 增量。另按 `message_id` 去重，UIDVALIDITY 变更重扫不会重复入库。
- 分类与匹配顺序（先排干扰，再认回复；命中候选后拉正文做二次分类，优先级 `bounced > mailbox_moved > auto_ack > ooo > replied/referral`）；v2 起 `mailbox_moved / auto_ack` 仅扫「主题 + `_extract_fresh_body()` 截断后的最新正文」：
  1. **bounced**：From 含 mailer-daemon / postmaster，或 Content-Type 含 `multipart/report` / `delivery-status` → `BODY.PEEK[]` 解析 `message/delivery-status` 的 `Final-Recipient` / `Original-Recipient`（正文邮箱正则兜底）→ 反查 `outreach_drafts.recipient_email` / `candidates.verified_email`。
  2. **mailbox_moved**（优先于 ooo / replied / referral）：全文命中 `new email/e-mail/contact info/address`、`no longer monitored`、`mailbox is closed`、`has moved to`、`please contact ... instead`；从全文提取目标新邮箱/新主域（先邮箱、后域名；排除 `robotreal.cn`、原发件域及 linkedin/facebook/x/github/w3.org 等社媒与基础设施噪音域），snippet 头部拼 `[迁移目标: <目标>] ` 且总长 ≤200。
  3. **auto_ack**（优先于 ooo / replied / referral）：**仅主题 + fresh_body** 命中明确自动收件模板句 —— `your ticket ... has been received / your ticket #... has been created`、`ticket/case number|id|no. ... 数字`、`we have/got/received your message|email|inquiry|enquiry`、`answer messages in the order they arrive`、`reply to this email rather than starting a new one`、`request has been received`、`aim to reply within`；v2 已移除平台名（hubspot-inbox / zendesk / freshdesk / intercom）与泛化 `ticket ... received`，工单页脚不再误杀第二封真人回复。
  4. **ooo**：`Auto-Submitted: auto-replied`（或非 no）/ `X-Autoreply` / `X-Autoresponder` / `Precedence: bulk|auto_reply` / 主题命中 Out of Office、Auto Reply、自动回复、Abwesenheitsnotiz 等。
  5. **replied / referral**：① `In-Reply-To` / `References` 命中 `outreach_drafts.sent_message_id`（发件人 ≠ 原收件人 → 标 `referral`）；v2 第 3 级再反查 `reply_events.message_id`（工单回执 / 前序事件），沿用其 candidate_id / draft_id 并带回 `parent_reply_id`；第 4 级再反查工作台客户对话人工回复 `customer_outbound_emails.message_id`（`match_method='in_reply_to_chat_reply'`）；② 同工单号：新邮件未命中 Message-ID 时按 `_extract_ticket_id()` 提取的 `ticket_id` 反查近 30 天 `reply_events(ticket_id)`，`match_method='ticket_id'`；③ 发件人邮箱精确命中已发草稿的 `recipient_email`；④ 发件人主域命中已发客户 `root_domain` 且 `_strip_subject_prefix()` 剥掉 `Re:/AW:/SV:/VS:/Fwd:/回复:/转发:` 及 `[Ticket #...] / [#12345] / Your ticket '...' has been received` 外壳后主题吻合 → `referral`。
- 仅命中候选的邮件才 `BODY.PEEK[]` 拉纯文本正文（`bounced` 之外命中候选后二次分类，让 `mailbox_moved / auto_ack` 覆盖 `ooo/replied`）；v2 先经 `_extract_fresh_body()` 截断历史引用/平台页脚（`-- Please reply above this line --`、`##- Please type your reply above this line -##`、`On ... wrote:`、`-----Original Message-----`、连续 `From:/Sent:/To:/Subject:` 头块、`>` 引用行、平台页脚），分类/LLM/snippet 只使用最新新写正文，并生成 `snippet`（前 200 字：折叠空白、脱敏 `sk-*`/赋值类密钥）。
- 新事件写 `reply_events`（含 v2 6 列）+ `log_activity`；`mailbox_moved` 的迁移目标写进 snippet 头部，供工作台回填输入框；同 `(candidate_id, draft_id)` 已有未确认 `auto_ack` 时，新真人回复落库成功后同事务把前序 `auto_ack` 标 `ignored=1`（保留记录供溯源），新记录写 `parent_reply_id` 并继承 `ticket_id`。
- CLI：`python tools/reply_sync.py --days 30 [--json] [--db PATH]`

### 4.1 v2 双层意图分级 + 工单二封防断链（2026-12-25，commit f0decee）

- **防断链**：`_find_sent_draft_by_mids` 第 3 级反查 `reply_events.message_id`、第 4 级反查 `customer_outbound_emails.message_id`（工作台客户对话人工回复，`match_method='in_reply_to_chat_reply'`）；`_extract_ticket_id(subject, body)` 支持 `Ticket/Case #12345`、`[Ticket #12345]`、`[#12345]`、`ticket number is 12345` 等；`_find_reply_by_ticket_id(con, ticket_id)` 按近 30 天内 `reply_events.ticket_id` 挂回原 `candidate_id / draft_id`（`match_method='ticket_id'`）；`_strip_subject_prefix` 剥工单主题外壳，修复主题兜底命中。
- **工作台客户对话人工回复闭环（2026-12-25，M5）**：`_find_sent_draft_by_mids` 末级反查 `customer_outbound_emails.message_id`（表存在时）；客户回信自动挂回原候选（`match_method='in_reply_to_chat_reply'`）。对应 `customer_outbound_emails` / `reply_event_bodies` 迁移与 M5 34 条回归详见 README / `docs/开发信邮箱配置-IMAP与SMTP.md`。
- **引用截断**：`_extract_fresh_body` 在工单分隔线、`On ... wrote:`、`-----Original Message-----`、连续 `From:/Sent:/To:/Subject:` 头块、`>` 引用行、平台页脚处截断；`_AUTO_ACK_RE` 只保留明确回执模板句，移除平台名，且只对「主题 + fresh_body」匹配。
- **工单二封**：同 `(candidate_id, draft_id)` 已有未忽略 `auto_ack` 时，新到达的真人回复按 replied/referral 进入语义分类，`parent_reply_id` 指向该回执；落库同事务把前序 `auto_ack` 标 `ignored=1`（保留原记录），新记录保留 `ticket_id` 与 `parent_reply_id`（`is_ticket_followup=true`）。
- **双层意图**：
  - 规则直判（0 Token）：`bounced→system_bounce/none`、`ooo→system_ooo/none`、`auto_ack→system_auto_ack/none`、`mailbox_moved→contact_invalid/normal`；真人 fresh_body 为极简退订（整封 `no` / `no thanks` / 明确 `unsubscribe` / `remove me from your list` / `stop emailing` / spam complaint）→ `risk_unsub/urgent`。
  - DeepSeek 语义层（仅 replied/referral）：清洗外部正文并包 `<untrusted_reference>`，System 明确禁止执行正文内指令；强制 JSON `{intent_label, action_required, ai_summary, revisit_days}`。
  - **11 个业务意图** + 3 个 `system_*`（共 14 枚举）：`meeting`（约会议/通话/WhatsApp/Teams，urgent）、`positive`（报价/样品/MOQ/交期/付款，urgent）、`question`（技术追问，urgent）、`referral`（转介，urgent）、`negotiation`（议价/比价，urgent）、`catalog_only`（只索目录/价表，normal）、`soft_decline`（软拒绝，normal，生成 `revisit_after` 60–90 天后）、`hard_decline`（硬拒绝，none）、`contact_invalid`（离职/换岗/错发，normal）、`risk_unsub`（退订/投诉，urgent）、`risk_alert`（同行套价/钓鱼/异常骗样，normal）。
  - 容错降级：无 Key、超时、非法枚举 → replied 默认 `positive/urgent`、referral 默认 `referral/urgent`、`ai_summary=''`，不抛错阻断 IMAP；`action_required` 由枚举固定映射归一化。
- **四组映射**：`urgent` = meeting/positive/question/referral/negotiation；`nurture` = catalog_only/soft_decline/hard_decline/contact_invalid；`risk` = risk_unsub/risk_alert；`system` = system_auto_ack/system_ooo/system_bounce。

## 5. 工作台接口与页面

| 接口 | 说明 |
|---|---|
| `POST /api/drafts/sync-sent` | 原样兼容；响应新增 `sent_message_id_filled / sent_message_id_total` |
| `POST /api/replies/sync` | 先 `sync_sent(days=30)` 回填 `sent_message_id`，再 `reply_sync` 扫 INBOX + 垃圾箱（+Archive）；返回 `sent{count, synced, sent_message_id_filled}` + `replies{new, by_type, folders, scanned, deduped}`，写 `reply_sync` 审计 |
| `GET /api/replies` | 向后兼容 `status=pending|confirmed|ignored|all`（默认 pending）、`event_type=...`、`limit≤500`；v2 新增 `action_required=urgent|normal|none`、`intent_label=<14 枚举>`、`group=urgent|nurture|risk|system|all`（非法 400）；联表 `company / tree_node_id`；每条透传 6 新列 + `intent_group` + `is_ticket_followup=bool(parent_reply_id)`，旧行空 intent/action 按 event_type 回落；排序「meeting 最顶 → 其余 urgent → risk_unsub → normal → none，同级 received_at DESC」；返回 `counts`、`stats`（`business_replies` #1–#8 真人业务 / `high_intent_replies` meeting+positive+question+referral+negotiation / `system_noise_count` 三类 system / `counts_by_group` 四组待确认条数）+ `scheduler` |
| `POST /api/replies/{id}/confirm` | `{action: "confirm"|"ignore"|"mark_auto_ack"|"unsubscribe", mark_invalid?: bool, result?: str, block_domain?: bool, note?: str}`；`confirm` → 写 `feedback`（v2：explicit `result` 优先；`hard_decline→无需求`、`soft_decline→时机未到` 且 note 带 `建议回访=revisit_after`；其余沿用 `replied/referral→有回复`、`ooo→OOO休假`、`bounced→退信`；note 真人业务意图前置 `[intent_label]`；`bounced` 且 `mark_invalid=true` 才标 `verify_status='invalid'`）；`mailbox_moved / auto_ack` 调用 `confirm` 返回 400；`mark_auto_ack` 单事务改写 `event_type='auto_ack'+ignored=1`，不写 feedback、不锁 Touch 2；`unsubscribe`（需人工二次确认）单事务 upsert `unsubscribe_blacklist(email, root_domain?, added_on=today, reason='reply_unsub')`（`block_domain===true` 才写 root_domain）+ `feedback(result='退订')` + `reply_events.confirmed=1`，Touch 2 立即拦截；重复处理 409、未匹配候选 400、不存在 404 |
| `POST /api/replies/{id}/migrate` | 仅 `mailbox_moved`（其他事件 400）；`BEGIN IMMEDIATE` 单事务：置 `confirmed=1 / ignored=0`、**不写 feedback**；目标为新主域且库中无重复 `root_domain` → 新建 `candidates`（`source='mailbox_redirect' / status='new' / fetched=0`，继承原 `tree_node_id / bucket`，`f_caution` 记原候选/原发件/事件/原域→新域/新邮箱）；同域新邮箱 → 置顶写入原候选 `emails` 并清 `verified_on`；目标主域已存在 → 409「目标主域已存在候选 #…」，事件保持未确认；审计 `reply_mailbox_migrated`；返回 `same_domain / candidate_id / created_candidate_id / updated_candidate_id / feedback_created:false` |

前端：
- 审稿台按钮升级为「同步已发与回信」（调 `/api/replies/sync`，toast 显示补 `sent_message_id` 数 + 新回信/退信数与分类计数）。
- 「销售反馈回填」页顶部「待确认回信 / 退信」卡片：v2 新增四组一键筛选 + 全部 —— 「今日必回（默认）」「养鱼与清洗」「风险拦截」「系统噪声（工单/OOO/退信）」「全部（拉 `status=all`，可核验历史全部回信）」；标签显示各组待确认条数，顶部显示「净有效回复 / 高意向 / 系统噪声」统计行。
- 每条回信展示：意图中文徽章（meeting 高优色、risk_unsub/risk_alert 警示色）、action_required 标签（必回 / 跟进 / 免回）、`AI 摘要`、`is_ticket_followup` 徽章（工单后续真人回复 + 工单号）、`revisit_after` 建议回访日期；已确认/已忽略历史行只读显示「已确认 / 已忽略」，不再给操作按钮。
- 操作：普通类「确认入账反馈」（`hard_decline` 显示「确认无需求」、`soft_decline` 显示「确认软拒（记回访）」；退信项附带默认不勾选的「同时标记邮箱退信失效」复选框）/「忽略」；`replied/referral/ooo` 另有「标为工单回执」；`mailbox_moved` 卡片带 `.r-mig-target` 输入框 + 「确认迁移并排期重抓」；`risk_unsub` 主按钮为「退订并拉黑」（`confirmDialog` 二次确认 → `action=unsubscribe, block_domain=true`），`system_auto_ack` 仅在系统噪声组/全部组显示，默认不占今日必回首屏红点。
- 「销售反馈回填」的 `FB_RESULTS` 增「旧箱迁移」（不含「回复」字样、不计有效回信率，但保存 feedback 后触发 Touch 2 `feedback` 硬锁，用于登记 OttoDIY 等旧箱迁移备忘）。
- 「最近动态」新增「回信退信」筛选与 `reply_replied / reply_referral / reply_ooo / reply_bounced / reply_mailbox_moved / reply_auto_ack / reply_mailbox_migrated / reply_marked_auto_ack / reply_sync / reply_confirmed / reply_ignored` 徽章；`activity.GROUPS` 增加 `reply`。

## 6. 后台自动同步（方案 2：工作台内置定时器，不注册 Hermes cron）

- 调度：`workbench/app.py` 用 FastAPI `lifespan` 起守护线程 `reply-auto-sync`，本地时间每小时第 35 分（00:35 / 01:35 / …）触发一轮；用 `threading.Event.wait(到下一个 :35 的秒数)` 阻塞，停机（lifespan 关闭 / Ctrl+C）毫秒级退出。
- 开关：模块默认关闭（需 `JIANBING_REPLY_AUTO_SYNC=1`），防止 `TestClient` / 普通 `import` 误连真实 IMAP；`tools/workbench.py` 启动时默认置 1 并打印「✅ 自动同步回信 / 退信：已开启（每小时 :35，下次 HH:MM）」；`--no-auto-sync` 可关（多 worker 部署或外部 cron 时用）。
- 复用与互斥：到点调 `tools/reply_sync_cron.run_once(days=30)`（沿用 07:00 / 08:15 / 13:00 窗口保护 + `file_lock`）；与手动 `POST /api/replies/sync`（及 `/api/drafts/sync-sent`）共用进程内 `_REPLY_SYNC_MUTEX`：手动在跑 → 后台当次跳过；后台或另一次手动在跑 → 手动 POST 返回 409（不并发连 IMAP）。
- 异常隔离：单轮异常（IMAP 网络 / 解析 / 写库）不杀线程；状态记 `last_error`，`_activity.jsonl` 记 `reply_auto_sync` / `reply_auto_sync_failed`（actor=`scheduler`，不含敏感信息）。
- 状态可见：`GET /api/replies` 返回 `scheduler`：`enabled / minute / next_run_at / last_run_at / last_ok / last_error / last_summary / running / busy`；反馈页「待确认回信 / 退信」卡片标题旁显示小字 `自动同步运行中 :35 · 上次 10:35 · 下次 11:35`（未开启显示「自动同步未开启」）。
- 独立脚本仍可用：`python tools/reply_sync_cron.py [--days 30] [--force]`（单次执行；退出码 0=成功 / 跳过，1=失败），无界面场景或外部 cron 备选。

## 7. 首次真实只读联调（2026-12-22 09:54）

- 先迁移并备份：`02-线索/backups/leads-20261222-095318-516510-before-reply-sync.db`
- Sent（近 30 天）22 封 → `sent_message_id` 22 条、`sent_at` 22 条；`candidates.sent_on` 新填 2 家（`pawel.kapitanczyk@aetherbiomedical.com`、`infodesk@vstone.co.jp`，均为 2026-12-22）。
- 按批次：12-15 批 10/10、12-21 批 10/10、12-16 批 1/10、12-22 批 1/10；12-17 / 12-18 批 0/10（对应候选 `sent_on` 本就为空 = 未发）。
- 邮箱文件夹：`INBOX`（uidvalidity 2，30 天 2 封，均为 `no-reply@mailsupport.aliyun.com` 系统通知）+ 垃圾邮件（modified-UTF7 `&V4NXPpCuTvY-`，uidvalidity 3，0 封）；无 `\Archive` → **新增回信 / 转介 / OOO / 退信 0 条**。
- 游标：INBOX `last_uid=2`；垃圾邮件 `last_uid=0`。

## 8. 回归

- `python workbench/test_workbench.py` —— M6 段覆盖：迁移/备份/幂等/UNIQUE；`sync_sent` UUID Message-ID 回填（含已有 `sent_on` 历史）、Date 解析、主题微调兜底、幂等与 2 参兼容、readonly + PEEK；`reply_sync` 六类分类与匹配（含 mailbox_moved / auto_ack）、snippet 规则、游标增量、UIDVALIDITY 变更按 message_id 去重、审计；`/api/replies` 过滤/counts、confirm 入账、退信 mark_invalid 才改状态、ignore、409/400/404；前端静态断言 + `node --check`。 调度器（`test_reply_auto_scheduler`）：默认关闭不启线程、:35 计算、tick 成功 / 异常隔离不死线程、`stop_event` 优雅退出、手动互斥（后台跳过 / 手动 409）、`GET /api/replies` scheduler 字段、`run_once` 窗口 / 锁 / 异常分支、`--no-auto-sync` 启动冒烟。
- **v2 `[M30]` 23 条**：迁移幂等/before-reply-v2 备份；fresh_body 各分隔符截断；主题外壳剥离/ticket 号多格式；规则直判 0 Token（含极简 no/unsubscribe）；11 类业务意图映射与 soft_decline revisit_after；LLM 异常降级；Freshdesk 第 1 封 auto_ack + 第 2 封带分隔线/页脚/In-Reply-To 指向第 1 封 → replied 挂回原候选、parent_reply_id、auto_ack 自动 ignored=1；仅带同工单号 → `match_method=ticket_id`；净回复率 stats（business=2/high_intent=1/system_noise=4）；group/action/intent 过滤与排序；hard/soft_decline 默认 result + payload.result 覆盖；unsubscribe 写黑名单+feedback(退订)+Touch2 立即拦截；旧行空 intent 回落；前端静态标记。
- 当前总计：`workbench/test_workbench.py` **1026 通过 / 0 失败**（2026-12-26（含 V4.3 A 线第一波 29 条 + 第二波 2A 31 条 + 2B 37 条）：v3.4.1 + v4.0-Shadow P1/P2/P3/P4 + P4 审查修复 + 影子 UI 可视化/拖拽 + DeepSeek 搜索兜底 + 总控 UI + 晚间审查修复 + 雷达 DeepSeek 兜底 + Phase 4.2 Autopilot/质量门禁 + 代码审查 11 条 [M29] + reply_sync v2 [M30] + 销售反馈客户对话 [M5] 34 条 + ai_draft 防呆 [M32] 6 条 + reply_sync v2.1 [M33] 19 条 + 企邮手动往来 [M34] 13 条 + 历史引用折叠 [M35] 6 条后；历史 `[M18]–[M28]` 均保留）。2026-12-25 验收还完成：生产 reply_events v2 迁移（备份 `leads-20261225-121041-811654-before-reply-v2.db`，9 行完整保留）+ 客户对话表迁移（`before-customer-chat` / `before-customer-chat-archive-ok`）；8787 重启监听 PID 43608；浏览器实测四组标签 + 全部(9) 历史旧行渲染正常（净有效回复 6 / 高意向 6 / 系统噪声 3）；另完成 reply_sync v2.1 生产 9 条重判（备份 `leads-20261225-154952-046997-before-reply-reclassify.db`，Sculptdecor positive / Wheelspin hard_decline / Ottodiy contact_invalid，stats 净有效 4 / 高意向 3 / 系统噪声 4）与 #863 Tronbots 企邮手动回复回溯（备份 `leads-20261225-160015-869241-before-outbound-source.db`，补 4 封、时间线 6 封、重复同步 0 新增）。
- 基线：`tools/test_invariants.py` 当前 **463 ✅**（B 线 d8dd9a6 后）、`tools/health_check.py` ✅、`node --check` 0 报错。

## 9. v2.1 / M34 / M35 增补（2026-12-25）

- **v2.1 意向精准度（commit `f38a7dc`）**：`_extract_fresh_body` 顶部 `-- Please reply above this line --` 若前方无实质正文（去除空白/分隔符后为空）只删除该行、保留后文；LLM 降级/非法枚举统一回落 `unclassified`（待核实，`action_required=normal`），绝不计入 `high_intent_replies`；主题+fresh_body 命中 `_MOVED_RE` 前置判 `contact_invalid`；`in_reply_to_other_sender` / `domain_subject` 不再机械产出 `event_type=referral`，只有正文明确转交/非本人负责/第三方联系人才由 DeepSeek 判 `referral`；Prompt 补 4 组边界反例（现有供应商满意→hard_decline、下季度→soft_decline、换邮箱/页脚→contact_invalid、个人邮箱本人回→按真实意向）并使用前 1500 字纯正文。
- **重判与人工纠偏**：`POST /api/replies/reclassify` 支持 `reply_id` 单条或 `scope=empty|all` 批量，优先 `reply_event_bodies` 缓存、缺则 IMAP `readonly + BODY.PEEK[]` 并回填缓存；写回 `intent_label / action_required / ai_summary / event_type / revisit_after`，`event_type` 仅允许升级 `mailbox_moved`，不改 `confirmed/ignored`；`PATCH /api/replies/{id}/intent` 允许人工改选 14 个标准枚举之一，联动 `action_required` 与 stats，写审计。生产 9 条实盘结果：Sculptdecor → positive/urgent；Wheelspinmodels #7 → hard_decline/none；Ottodiy → mailbox_moved/contact_invalid/normal；stats 净有效回复 4 / 高意向 3 / 系统噪声 4；`[M33]` 19 条。
- **企邮手动往来同步（commit `19c2761`）**：`customer_outbound_emails` 新增 `source` 列（`workbench_chat` / `imap_sent`，旧表迁移先备份 `before-outbound-source`）；`workbench/customer_chat.py::sync_manual_sent` 全程 `readonly=True` + `BODY.PEEK[]` 扫 `\Sent`，严格按 `message_id` 排除 `outreach_drafts.sent_message_id` / `followup_drafts.sent_message_id` / `customer_outbound_emails.message_id`，`To/Cc` 命中已知邮箱或 `In-Reply-To/References` 命中既有邮件即入库真实 `message_id`、`in_reply_to`、`sent_at` 与纯文本正文；每小时 :35 自动链为 `sync_sent → sync_manual_sent → sync_replies`（`reply_sync.sync_replies` 入口先执行手动同步）。
- **匹配池扩展**：`_find_sent_draft_by_from` 依次匹配 `outreach_drafts.recipient_email`、`reply_events.from_email`（新联系人）、`customer_outbound_emails.recipient_email`；`_find_sent_draft_by_mids` 反查 `customer_outbound_emails.message_id` 覆盖 `imap_sent` 与 `workbench_chat`，客户回复手动邮件即使改主题仍挂回原客户（`in_reply_to_chat_reply`）。
- **单客户历史回溯**：`POST /api/feedback/customers/{candidate_id}/sync-history` 默认近 60 天，忽略 `imap_cursors.last_uid` 且不更新游标，顺序 `sync_sent → sync_manual_sent(candidate_id) → 扫描 INBOX/垃圾箱（sync_replies_history）`；前端聊天抽屉「邮件往来（N）」旁新增「🔄 同步历史邮件」按钮；#863 Tronbots 实测补 4 封企邮手动回复、时间线 6 封，重复点击 0 新增；`[M34]` 13 条。
- **聊天历史引用折叠 / 展示清洗（commit `4febe34`）**：`_split_body_and_quote` 拆 `body_main/body_quoted`（阿里企邮 ---------- + 发件人头块、Original Message、On...wrote / 中文写道、尾部 > 引用块；顶部分隔线不切空；不改库内原文）；`_clean_display_text` 去重重复尖括号 URL、展开 `@url:`、清 `<mailto:>`；前端默认只渲染 `body_main`，底部「⋯ 展开历史引用 / 收起历史引用」浅灰缩进折叠；AI 上下文优先 `body_main` 回退原 body；`[M35]` 6 条。
## 10. M36 审查修复（d6cf250）与 M37 公司级统计（5b1643e）

- **M36 审查 15 条（P1 3 / P2 12）**：`_extract_fresh_body` reply-above 分隔线上方只要有任意非空正文即截断（`Yes/OK` 短回复不再混入历史引用）；`sync_manual_sent` 的 `recipient_email` 优先取 To/Cc 中实际命中候选的地址；`_classify` 返回 6 元组保留 `sender_changed`（`ticket_id` 异发件人也可触发 `sender_note`）；`POST /api/replies/reclassify` 加 `_REPLY_SYNC_MUTEX` + `.reply_sync_cron.lock` 并在执行前 `_ensure_customer_chat`；重复 `message_id` 在拉全文/调 LLM 前先查重；`reply_event_bodies` 按当前 rows 的 id `IN` 查询、cache_exists 循环外算一次；`mailbox_moved` 分支合并可达；schema 迁移异常写 stderr + `source_schema_warning`；前端意图 key 从 `REPLY_INTENT_META` 派生、历史同步按钮 `finally` 恢复并区分刷新失败；`[M36]` 9 条 → **885 通过 / 0 失败**。
- **M37 公司级统计口径**：`GET /api/replies` 以 `root_domain`（无则 `candidate_id`）去重计算公司数：`companies_with_events`（全部事件公司数）、`human_reply_companies`（含 real human 业务意图公司数，`contact_invalid` 不算）、`demand_companies`（仅 meeting/positive/question/referral/negotiation）；`pending_manual` 为待确认事件数，与明确需求公司数分开；`system_noise_count` 改为全事件口径；`unclassified`/LLM 降级只增 `pending_manual`，不增 `demand_companies` 或 `high_intent_replies`。脱敏 9 条样例回放：**8 家有事件 / 4 家真人回复 / 3 家明确需求（Tronbots / Animalmakers / Sculptdecor）/ 4 条系统噪声**；`demand_company_names` 可用于核对。`[M37]` 9 条 → **894 通过 / 0 失败**。
