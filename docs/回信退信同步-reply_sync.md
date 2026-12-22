# 回信 / 退信只读同步（reply_sync）

> 2026-12-22 上线 · A 线（工作台）· 配套 `tools/outreach_push.py` 的 `sync_sent` 升级
> 代码：`tools/reply_sync.py`、`tools/reply_sync_cron.py`、`workbench/db.py`（`migrate_reply_sync`）、`workbench/app.py`、`workbench/static/index.html`

## 1. 红线（硬约束）

- 所有文件夹扫描（INBOX / 垃圾箱 / Archive / 已发送）一律 `M.select(..., readonly=True)` + `BODY.PEEK[...]`（UID SEARCH / UID FETCH），**绝不改变邮箱未读态**、绝不 STORE / EXPUNGE / COPY。
- **绝不自动改 `candidates.status` / `verify_status`**；回信 / 退信只写 `reply_events(confirmed=0, ignored=0)`，必须经操作员在工作台「销售反馈回填 → 待确认回信 / 退信」卡片确认后才入账 `feedback`；退信只有在人工**显式勾选** `mark_invalid` 时才把候选标 `verify_status='invalid'`（`verify_note` 追加 `[bounce YYYY-MM-DD]`）。
- `02-线索/_activity.jsonl` 只记摘要（≤80 字），不写邮件正文 / snippet / 密钥。
- 未命中候选的无关邮件（系统通知、广告等）直接跳过，不存库。

## 2. 数据库增量（`workbench.db.migrate_reply_sync`，幂等）

- `outreach_drafts` 增补列：`sent_message_id TEXT`、`sent_at TEXT`
- 新建 `reply_events`：`id, folder, uidvalidity, uid, event_type(replied|referral|ooo|bounced), message_id, in_reply_to, from_email, subject, snippet(≤200 字), received_at, candidate_id, draft_id, match_method, confirmed(0), ignored(0), created_at`，`UNIQUE(folder, uidvalidity, uid)`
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
- 分类与匹配顺序（先排干扰，再认回复）：
  1. **bounced**：From 含 mailer-daemon / postmaster，或 Content-Type 含 `multipart/report` / `delivery-status` → `BODY.PEEK[]` 解析 `message/delivery-status` 的 `Final-Recipient` / `Original-Recipient`（正文邮箱正则兜底）→ 反查 `outreach_drafts.recipient_email` / `candidates.verified_email`。
  2. **ooo**：`Auto-Submitted: auto-replied`（或非 no）/ `X-Autoreply` / `X-Autoresponder` / `Precedence: bulk|auto_reply` / 主题命中 Out of Office、Auto Reply、自动回复、Abwesenheitsnotiz 等。
  3. **replied / referral**：① `In-Reply-To` / `References` 命中 `outreach_drafts.sent_message_id`（发件人 ≠ 原收件人 → 标 `referral`）；② 发件人邮箱精确命中已发草稿的 `recipient_email`；③ 发件人主域命中已发客户 `root_domain` 且剥掉 `Re:/AW:/SV:/VS:/Fwd:/回复:/转发:` 等前缀后主题吻合 → `referral`。
- 仅命中候选的邮件才 `BODY.PEEK[]` 拉纯文本正文生成 `snippet`（前 200 字：折叠空白、跳 `>` 引用行、脱敏 `sk-*`/赋值类密钥）。
- 新事件写 `reply_events` + `log_activity`（`reply_replied / reply_referral / reply_ooo / reply_bounced`）。
- CLI：`python tools/reply_sync.py --days 30 [--json] [--db PATH]`

## 5. 工作台接口与页面

| 接口 | 说明 |
|---|---|
| `POST /api/drafts/sync-sent` | 原样兼容；响应新增 `sent_message_id_filled / sent_message_id_total` |
| `POST /api/replies/sync` | 先 `sync_sent(days=30)` 回填 `sent_message_id`，再 `reply_sync` 扫 INBOX + 垃圾箱（+Archive）；返回 `sent{count, synced, sent_message_id_filled}` + `replies{new, by_type, folders, scanned, deduped}`，写 `reply_sync` 审计 |
| `GET /api/replies` | `status=pending|confirmed|ignored|all`（默认 pending）、`event_type=bounced|ooo|replied|referral`、`limit≤500`；联表带出 `company / tree_node_id`；返回 `counts` |
| `POST /api/replies/{id}/confirm` | `{action: "confirm"|"ignore", mark_invalid?: bool, note?: str}`；confirm → 写 `feedback`（`replied/referral→有回复`、`ooo→OOO休假`、`bounced→退信`；带 `candidate_id / draft_id / from_email`，`logged_at` 用收到日期）；`bounced` 且 `mark_invalid=true` 才标 `verify_status='invalid'`；重复处理 409、未匹配候选 400、不存在 404 |

前端：
- 审稿台按钮升级为「同步已发与回信」（调 `/api/replies/sync`，toast 显示补 `sent_message_id` 数 + 新回信/退信数与分类计数）。
- 「销售反馈回填」页顶部新增「待确认回信 / 退信」卡片：类型徽章（回信 / 转介 / OOO / 退信）、客户、发件人、主题 + 前 200 字摘要、匹配方式、时间；操作：**确认入账反馈**（退信项附带默认不勾选的「同时标记邮箱退信失效」复选框）、**忽略**。
- 「最近动态」新增「回信退信」筛选与 `reply_replied / reply_referral / reply_ooo / reply_bounced / reply_sync / reply_confirmed / reply_ignored` 徽章；`activity.GROUPS` 增加 `reply`。

## 6. 低频同步（脚本已就绪，cron 待确认）

- `tools/reply_sync_cron.py`：一次执行 `sync_sent(30) → reply_sync`；内置 07:00 / 08:15 / 13:00 窗口保护（±10~15 分钟）与 `.reply_sync_cron.lock` 防重入；`--force` 可跳过窗口判断。
- 建议频率：每 60 分钟、每小时第 35 分（`35 * * * *`），不做 2–5 分钟高频轮询。**目前未注册 Hermes cron**，等业主确认后接入。

## 7. 首次真实只读联调（2026-12-22 09:54）

- 先迁移并备份：`02-线索/backups/leads-20261222-095318-516510-before-reply-sync.db`
- Sent（近 30 天）22 封 → `sent_message_id` 22 条、`sent_at` 22 条；`candidates.sent_on` 新填 2 家（`pawel.kapitanczyk@aetherbiomedical.com`、`infodesk@vstone.co.jp`，均为 2026-12-22）。
- 按批次：12-15 批 10/10、12-21 批 10/10、12-16 批 1/10、12-22 批 1/10；12-17 / 12-18 批 0/10（对应候选 `sent_on` 本就为空 = 未发）。
- 邮箱文件夹：`INBOX`（uidvalidity 2，30 天 2 封，均为 `no-reply@mailsupport.aliyun.com` 系统通知）+ 垃圾邮件（modified-UTF7 `&V4NXPpCuTvY-`，uidvalidity 3，0 封）；无 `\Archive` → **新增回信 / 转介 / OOO / 退信 0 条**。
- 游标：INBOX `last_uid=2`；垃圾邮件 `last_uid=0`。

## 8. 回归

- `python workbench/test_workbench.py` —— M6 段覆盖：迁移/备份/幂等/UNIQUE；`sync_sent` UUID Message-ID 回填（含已有 `sent_on` 历史）、Date 解析、主题微调兜底、幂等与 2 参兼容、readonly + PEEK；`reply_sync` 五类分类与匹配、snippet 规则、游标增量、UIDVALIDITY 变更按 message_id 去重、审计；`/api/replies` 过滤/counts、confirm 入账、退信 mark_invalid 才改状态、ignore、409/400/404；前端静态断言 + `node --check`。
- 基线：`tools/test_invariants.py`、`tools/health_check.py` 全绿。
