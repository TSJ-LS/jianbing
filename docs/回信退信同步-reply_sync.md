# 回信 / 退信只读同步（reply_sync）

> 2026-12-22 上线 · A 线（工作台）· 配套 `tools/outreach_push.py` 的 `sync_sent` 升级
> 2026-12-23 v3.4.1 增补：`mailbox_moved / auto_ack` 分类、`POST /api/replies/{id}/migrate`、`action=mark_auto_ack`、`FB_RESULTS 旧箱迁移`
> 代码：`tools/reply_sync.py`、`tools/reply_sync_cron.py`、`tools/touch2.py`、`workbench/db.py`（`migrate_reply_sync`）、`workbench/app.py`、`workbench/static/index.html`

## 1. 红线（硬约束）

- 所有文件夹扫描（INBOX / 垃圾箱 / Archive / 已发送）一律 `M.select(..., readonly=True)` + `BODY.PEEK[...]`（UID SEARCH / UID FETCH），**绝不改变邮箱未读态**、绝不 STORE / EXPUNGE / COPY。
- **绝不自动改 `candidates.status` / `verify_status`**；回信 / 退信只写 `reply_events(confirmed=0, ignored=0)`，必须经操作员在工作台「销售反馈回填 → 待确认回信 / 退信」卡片确认后才入账 `feedback`；退信只有在人工**显式勾选** `mark_invalid` 时才把候选标 `verify_status='invalid'`（`verify_note` 追加 `[bounce YYYY-MM-DD]`）。
- **mailbox_moved / auto_ack 不入有效回信**：不能通过 `confirm` 写入「有回复」`feedback`；`mailbox_moved` 必须人工「确认迁移并排期重抓」（`POST /api/replies/{id}/migrate`）或忽略，`auto_ack` 仅忽略或「标为工单回执」（`mark_auto_ack`）；`auto_ack` 不锁 Touch 2。
- `02-线索/_activity.jsonl` 只记摘要（≤80 字），不写邮件正文 / snippet / 密钥。
- 未命中候选的无关邮件（系统通知、广告等）直接跳过，不存库。

## 2. 数据库增量（`workbench.db.migrate_reply_sync`，幂等）

- `outreach_drafts` 增补列：`sent_message_id TEXT`、`sent_at TEXT`
- 新建 `reply_events`：`id, folder, uidvalidity, uid, event_type(replied|referral|ooo|bounced|mailbox_moved|auto_ack), message_id, in_reply_to, from_email, subject, snippet(≤200 字，mailbox_moved 首部可带 `[迁移目标: ...]`), received_at, candidate_id, draft_id, match_method, confirmed(0), ignored(0), created_at`，`UNIQUE(folder, uidvalidity, uid)`
- v3.4.1 无需新增表/列：`event_type` 与 `snippet` 仅语义扩展，旧库天然兼容；`migration_target` 由 `/api/replies` 从 snippet 头部解析返回。
- 新建 `imap_cursors`：`folder PRIMARY KEY, uidvalidity, last_uid, updated_at`
- 缺列 / 缺表时先 `backup_db("before-reply-sync")`（落 `02-线索/backups/`）；第二次调用无变更、无新备份。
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
- 分类与匹配顺序（先排干扰，再认回复；命中候选后拉正文做二次分类，优先级 `bounced > mailbox_moved > auto_ack > ooo > replied/referral`）：
  1. **bounced**：From 含 mailer-daemon / postmaster，或 Content-Type 含 `multipart/report` / `delivery-status` → `BODY.PEEK[]` 解析 `message/delivery-status` 的 `Final-Recipient` / `Original-Recipient`（正文邮箱正则兜底）→ 反查 `outreach_drafts.recipient_email` / `candidates.verified_email`。
  2. **mailbox_moved**（优先于 ooo / replied / referral）：全文命中 `new email/e-mail/contact info/address`、`no longer monitored`、`mailbox is closed`、`has moved to`、`please contact ... instead`；从全文提取目标新邮箱/新主域（先邮箱、后域名；排除 `robotreal.cn`、原发件域及 linkedin/facebook/x/github/w3.org 等社媒与基础设施噪音域），snippet 头部拼 `[迁移目标: <目标>] ` 且总长 ≤200。
  3. **auto_ack**（优先于 ooo / replied / referral）：全文命中高置信工单特征 —— `ticket ... received`、`ticket/case number|id|no.|# ... 数字`、`we have/got/received your message|email|inquiry|enquiry`、`answer messages in the order they arrive`、`reply to this email rather than starting a new one`、`request has been received`、`hubspot-inbox / zendesk / freshdesk / intercom`；实测 Wheelspin 回执命中，Animal Makers / Tronbots 类真人询盘不误伤。
  4. **ooo**：`Auto-Submitted: auto-replied`（或非 no）/ `X-Autoreply` / `X-Autoresponder` / `Precedence: bulk|auto_reply` / 主题命中 Out of Office、Auto Reply、自动回复、Abwesenheitsnotiz 等。
  5. **replied / referral**：① `In-Reply-To` / `References` 命中 `outreach_drafts.sent_message_id`（发件人 ≠ 原收件人 → 标 `referral`）；② 发件人邮箱精确命中已发草稿的 `recipient_email`；③ 发件人主域命中已发客户 `root_domain` 且剥掉 `Re:/AW:/SV:/VS:/Fwd:/回复:/转发:` 等前缀后主题吻合 → `referral`。
- 仅命中候选的邮件才 `BODY.PEEK[]` 拉纯文本正文（`bounced` 之外命中候选后二次分类，让 `mailbox_moved / auto_ack` 覆盖 `ooo/replied`）并生成 `snippet`（前 200 字：折叠空白、跳 `>` 引用行、脱敏 `sk-*`/赋值类密钥）。
- 新事件写 `reply_events` + `log_activity`；`mailbox_moved` 的迁移目标写进 snippet 头部，供工作台回填输入框。
- CLI：`python tools/reply_sync.py --days 30 [--json] [--db PATH]`

## 5. 工作台接口与页面

| 接口 | 说明 |
|---|---|
| `POST /api/drafts/sync-sent` | 原样兼容；响应新增 `sent_message_id_filled / sent_message_id_total` |
| `POST /api/replies/sync` | 先 `sync_sent(days=30)` 回填 `sent_message_id`，再 `reply_sync` 扫 INBOX + 垃圾箱（+Archive）；返回 `sent{count, synced, sent_message_id_filled}` + `replies{new, by_type, folders, scanned, deduped}`，写 `reply_sync` 审计 |
| `GET /api/replies` | `status=pending|confirmed|ignored|all`（默认 pending）、`event_type=bounced|ooo|replied|referral|mailbox_moved|auto_ack`、`limit≤500`；联表带出 `company / tree_node_id`；每条返回 `migration_target`（从 snippet 头部解析）；返回 `counts` + `scheduler` |
| `POST /api/replies/{id}/confirm` | `{action: "confirm"|"ignore"|"mark_auto_ack", mark_invalid?: bool, note?: str}`；`confirm` → 写 `feedback`（`replied/referral→有回复`、`ooo→OOO休假`、`bounced→退信`；带 `candidate_id / draft_id / from_email`，`logged_at` 用收到日期），`bounced` 且 `mark_invalid=true` 才标 `verify_status='invalid'`；`mailbox_moved / auto_ack` 调用 `confirm` 返回 400；`mark_auto_ack` 在 `BEGIN IMMEDIATE` 单事务改写 `event_type='auto_ack' + ignored=1`，不写 feedback、不锁 Touch 2，审计 `reply_marked_auto_ack`；重复处理 409、未匹配候选 400、不存在 404 |
| `POST /api/replies/{id}/migrate` | 仅 `mailbox_moved`（其他事件 400）；`BEGIN IMMEDIATE` 单事务：置 `confirmed=1 / ignored=0`、**不写 feedback**；目标为新主域且库中无重复 `root_domain` → 新建 `candidates`（`source='mailbox_redirect' / status='new' / fetched=0`，继承原 `tree_node_id / bucket`，`f_caution` 记原候选/原发件/事件/原域→新域/新邮箱）；同域新邮箱 → 置顶写入原候选 `emails` 并清 `verified_on`；目标主域已存在 → 409「目标主域已存在候选 #…」，事件保持未确认；审计 `reply_mailbox_migrated`；返回 `same_domain / candidate_id / created_candidate_id / updated_candidate_id / feedback_created:false` |

前端：
- 审稿台按钮升级为「同步已发与回信」（调 `/api/replies/sync`，toast 显示补 `sent_message_id` 数 + 新回信/退信数与分类计数）。
- 「销售反馈回填」页顶部新增「待确认回信 / 退信」卡片：类型徽章（回信 / 转介 / OOO / 退信 / 邮箱迁移 / 工单自动回执）、客户、发件人、主题 + 前 200 字摘要、匹配方式、时间；操作：普通 4 类「确认入账反馈」（退信项附带默认不勾选的「同时标记邮箱退信失效」复选框）/「忽略」；`replied/referral/ooo` 另有「标为工单回执」（`action=mark_auto_ack`，不写 feedback / 不锁 Touch 2）；`mailbox_moved` 卡片带可编辑 `.r-mig-target` 输入框（默认回填 `migration_target`）与「确认迁移并排期重抓」（`POST /api/replies/{id}/migrate`，不写 feedback）。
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
- 当前总计：`workbench/test_workbench.py` **767 通过 / 0 失败**（2026-12-24 深夜 v3.4.1 + v4.0-Shadow P1/P2/P3/P4 + P4 审查修复 + 影子 UI 可视化/拖拽 + DeepSeek 搜索兜底 + 总控 UI + 晚间审查修复 + 雷达 DeepSeek 兜底 + Phase 4.2 Autopilot/质量门禁后；`[M18]/[M19]/[M20]/[M21]` 覆盖 `mailbox_moved/auto_ack` 分类、Wheelspin 工单回执、`mark_auto_ack`、`/migrate`、`FB_RESULTS 旧箱迁移`、Touch 2 `mailbox_moved` 硬锁、引号安全清洗与影子库；另含 `[M22]` 影子 Phase 2、`[M23]` 影子 Phase 3 与审查修复 12 条回归、`[M24]` 影子 Phase 4 模拟卡/晋升/审查修复/UI 可视化与拖拽、`[M25]` 影子 DeepSeek 搜索兜底、`[M26]` 总控动态懒加载/3 日报告折叠对齐/实时额度与审查修复）。
- 基线：`tools/test_invariants.py` 当前 416 条（B 线并发改动中，本轮 416✅/1❌）、`tools/health_check.py` ✅、`node --check` 0 报错。
