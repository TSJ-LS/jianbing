# 开发信邮箱配置与使用说明：IMAP / SMTP

> 适用项目：外贸获客系统（尖兵）  
> 文档日期：2026-12-25
> 发信邮箱：`Suzhi Ou <suzhi@robotreal.cn>`  
> 当前模式：**冷开发首封 / Touch 2 仍只写草稿箱（IMAP），由销售审核后手动发送；仅工作台「销售反馈回填」的 1 对 1 客户对话经人工确认后启用 SMTP 单封回复**

---

## 一、先看结论

| 协议 | 作用 | 当前状态 |
|---|---|---|
| **IMAP** | 读写邮箱文件夹：把开发信放进草稿箱，读取已发送回填 `sent_on` | ✅ 已启用 |
| **SMTP** | 真正把邮件投递到客户收件服务器 | ⚠️ 限定启用：仅工作台客户对话人工确认后单封回复（冷开发 / Touch 2 / 影子轨仍严禁直发） |

**当前不是自动群发系统，而是「半自动草稿系统」：**

1. 系统生成开发信并通过硬质质检；
2. 写入客户卡 Excel 的「首封开发信」Sheet；
3. 通过 IMAP 把邮件 `APPEND` 到 `suzhi@robotreal.cn` 的草稿箱；
4. 销售登录企业邮箱，审核内容后手动点击发送；
5. 销售发完后，系统可通过 IMAP 扫 `Sent` 回填发送记录。

> 2026-12-25 起新增：销售反馈页 1 对 1 客户对话可在工作台内由 AI 生成或手工编辑回复，经操作员二次确认后由 SMTP 单封发送并归档 `\Sent`；**冷开发首封 / Touch 2 / 影子轨任何自动化仍严禁 SMTP 直发**。

这样设计的目的：每封对外邮件都经过人工审核，避免自动发送造成错发、群发或口径事故。

---

## 二、IMAP 配置（已启用）

### 2.1 账号与服务器

| 配置项 | 值 |
|---|---|
| 邮箱账号 | `suzhi@robotreal.cn` |
| 发件人显示名 | `Suzhi Ou` |
| IMAP 服务器 | `imap.qiye.aliyun.com` |
| IMAP 端口 | `993` |
| 加密方式 | SSL/TLS |
| 密码 | 三方客户端安全密码（不是网页登录密码） |

### 2.2 企业邮箱后台设置

1. 登录阿里企业邮箱管理后台；
2. 为 `suzhi@robotreal.cn` 开启 **IMAP/SMTP 服务**；
3. 生成 **三方客户端安全密码**；
4. 将安全密码写入项目 `.env` 的 `MAIL_PASS`，不要在代码和文档里保存明文密码。

### 2.3 `.env` 配置

```env
MAIL_IMAP_HOST=imap.qiye.aliyun.com
MAIL_IMAP_PORT=993
MAIL_USER=suzhi@robotreal.cn
MAIL_PASS=***
MAIL_SENDER_NAME=Suzhi Ou
```

### 2.4 当前 IMAP 实际流程

```text
读候选 / 路由 → 生成开发信 → 硬质质检 → 写 Excel Sheet
                                      ↓
                         IMAP 连接 imap.qiye.aliyun.com:993
                                      ↓
                         查找 \Drafts 草稿箱文件夹
                                      ↓
                       检查主题是否已存在（幂等）
                                      ↓
                       IMAP APPEND 写入草稿箱
                                      ↓
                    销售在企邮草稿箱审核后手动发送
                                      ↓
                  IMAP 扫 \Sent（近 7 天）回填 sent_on
```

### 2.5 相关代码：加载配置

文件：`tools/outreach_push.py`

```python
def load_env():
    env = {}
    for line in ENV.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip()
    return env
```

### 2.6 相关代码：IMAP 连接

文件：`tools/outreach_push.py`

```python
def imap_connect(env):
    M = imaplib.IMAP4_SSL(env["MAIL_IMAP_HOST"], int(env.get("MAIL_IMAP_PORT", "993")),
                          ssl_context=ssl.create_default_context(), timeout=30)
    M.login(env["MAIL_USER"], env["MAIL_PASS"])
    return M
```

要点：

- 使用 `IMAP4_SSL`，默认端口 `993`；
- `timeout=30`，避免网络异常时无限等待；
- 账号密码来自 `.env`，不在代码里写死。

### 2.7 相关代码：查找草稿箱 / 已发送文件夹

阿里企业邮箱的文件夹名是 **modified UTF-7**（例如草稿箱 `&g0l6Pw-`），不能写死中文名，要按 IMAP 标志或名称查找。

```python
def find_folder(M, flag, hint_words=()):
    """按 IMAP 标志（\\Drafts / \\Sent）或名字找文件夹，返回 modified-UTF7 原始名"""
    typ, data = M.list()
    for raw in data or []:
        line = raw.decode(errors="ignore")
        m = re.match(r'\((?P<flags>[^)]*)\)\s+\"?[^\"]*\"?\s+\"?(?P<name>.+?)\"?\s*$', line)
        if not m:
            continue
        flags, name = m.group("flags"), m.group("name")
        if flag.lower() in flags.lower():
            return name
    for raw in data or []:
        line = raw.decode(errors="ignore")
        if any(w in line.lower() for w in hint_words):
            m = re.search(r'"([^"]+)"\s*$', line)
            if m:
                return m.group(1)
    return None
```

调用方式：

```python
folder = find_folder(M, "\\Drafts", ("drafts",))   # 草稿箱
sent = find_folder(M, "\\Sent", ("sent",))         # 已发送
```

### 2.8 相关代码：构造邮件

```python
def build_msg(env, to_addr, subject, body):
    msg = MIMEText(body, "plain", "utf-8")
    from_email = env["MAIL_USER"]
    sender_name = env.get("MAIL_SENDER_NAME") or "BianJie"
    msg["From"] = formataddr((str(Header(sender_name, "utf-8")), from_email))
    msg["To"] = to_addr
    msg["Subject"] = Header(subject, "utf-8")
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=from_email.split("@")[-1])
    msg["MIME-Version"] = "1.0"
    return msg.as_bytes()
```

生成的发件人：

```text
From: Suzhi Ou <suzhi@robotreal.cn>
```

### 2.9 相关代码：写入草稿箱

```python
def append_draft(M, folder, raw):
    typ, data = M.append('"' + folder + '"', "\\Draft",
                         imaplib.Time2Internaldate(time.time()), raw)
    return typ
```

判断推送成功：

```python
raw = build_msg(env, d["recipient_email"], d["subject"], d["body"])
typ = append_draft(M, folder, raw)
if typ == "OK":
    # 记录已推草稿箱时间，后续重跑会幂等跳过
    ...
```

### 2.10 相关代码：按主题判重（幂等）

阿里云 IMAP 的 `SEARCH HEADER` 对非 ASCII 主题会返回 `BAD`，所以代码把草稿箱主题头拉到本地解码比较。

```python
def find_existing(M, folder, needle):
    """草稿箱里是否已有同一主题"""
    import email as _email
    from email.header import decode_header, make_header

    M.select('"' + folder + '"', readonly=True)
    typ, data = M.search(None, "ALL")
    if typ != "OK" or not data or not data[0]:
        return []
    hits = []
    for mid in data[0].split():
        t, msg = M.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
        if t != "OK" or not msg or not msg[0]:
            continue
        h = _email.message_from_bytes(msg[0][1])
        try:
            subj = str(make_header(decode_header(h.get("Subject", ""))))
        except Exception:
            subj = str(h.get("Subject", ""))
        if needle.strip().lower() in subj.strip().lower():
            hits.append(mid)
    return hits
```

### 2.11 相关代码：扫描已发送回填 `sent_on` / `sent_message_id`（2026-12-22 升级）

`tools/outreach_push.sync_sent(con, env, days=30)`（原 2 参调用兼容）：

- 用 `email.message_from_bytes` + `decode_header` 解析 `TO / DATE / SUBJECT / MESSAGE-ID`（多行折叠头 / 编码主题都正确）；
- **解耦回填**：即使 `candidates.sent_on` 已有值，只要匹配草稿的 `outreach_drafts.sent_message_id` 为空，也把 Sent 里最终生成的 Message-ID 与 `sent_at` 回填（Webmail 点击发送会重新生成 Message-ID，草稿箱里的 ID 不能用于匹配回信）；
- `sent_on` 优先用邮件 `Date` 头转本地日期，解析失败回落 `date.today()`；已有 `sent_on` 不覆盖；
- 草稿匹配：① `LOWER(recipient_email)=LOWER(to_addr)` 且规范化主题一致；② 销售改过主题时，兜底同收件人 14 天内已推且 `sent_message_id` 为空的最近一行；
- 只在字段为空时写，幂等；全程 `M.select(..., readonly=True)` + `BODY.PEEK[HEADER.FIELDS (TO DATE SUBJECT MESSAGE-ID)]`；
- 会在内部幂等补列 `outreach_drafts.sent_message_id / sent_at`（迁移与备份由 `workbench.db.migrate_reply_sync` 负责）。

```python
def sync_sent(con, env, days=30):
    """扫 Sent 近 days 天：回填 candidates.sent_on 与 outreach_drafts.sent_message_id / sent_at（幂等）。"""
    _ensure_sent_cols(con)
    M = imap_connect(env)
    try:
        sent = find_folder(M, "\\Sent", ("sent",))
        M.select('"' + sent + '"', readonly=True)
        since = (date.today() - timedelta(days=max(1, int(days or 30)))).strftime("%d-%b-%Y")
        typ, data = M.search(None, "SINCE", since)
        for i in (data[0].split() if typ == "OK" and data and data[0] else []):
            typ, msg = M.fetch(i, "(BODY.PEEK[HEADER.FIELDS (TO DATE SUBJECT MESSAGE-ID)])")
            m = message_from_bytes(msg[0][1])
            mid = _hdr(m, "Message-ID").strip()
            sent_day, sent_dt = _parse_mail_date_local(_hdr(m, "Date"))
            for a in [a for _, a in getaddresses([_hdr(m, "To")]) if a]:
                d = _match_sent_draft(con, a, _hdr(m, "Subject"), sent_day)   # 主题一致 → 14 天兜底
                if not d:
                    continue
                if mid and not d["sent_message_id"]:
                    con.execute("UPDATE outreach_drafts SET sent_message_id=?, status='sent' "
                                "WHERE id=? AND COALESCE(sent_message_id,'')=''", (mid, d["id"]))
                if sent_dt and not d["sent_at"]:
                    con.execute("UPDATE outreach_drafts SET sent_at=? WHERE id=? AND COALESCE(sent_at,'')=''",
                                (sent_dt, d["id"]))
                con.execute("UPDATE candidates SET sent_on=? WHERE id=? AND COALESCE(sent_on,'')=''",
                            (sent_day or date.today().isoformat(), d["candidate_id"]))
        con.commit()
        return 0
    finally:
        M.logout()
```

> 完整实现与 `_match_sent_draft` 等辅助函数见 `tools/outreach_push.py`；回信 / 退信只读同步见 2.14 与 `docs/回信退信同步-reply_sync.md`。

### 2.12 使用命令

```bash
# 推草稿箱（默认今天）
python tools/outreach_push.py --date 2026-12-21

# 只质检 + 写客户卡 Excel，不推草稿箱
python tools/outreach_push.py --date 2026-12-21 --dry-run

# 推一封测试稿到指定邮箱（验证 IMAP 配置）
python tools/outreach_push.py --push-test your-address@example.com

# 扫描已发送回填 sent_on（旧 CLI，等价 sync_sent(days=30)；现在还会补 sent_message_id / sent_at）
python tools/outreach_push.py --sync-sent

# 只读扫描回信 / 退信（INBOX + 垃圾邮件 + Archive；readonly + BODY.PEEK）
python tools/reply_sync.py --days 30

# 单次执行（sync_sent → reply_sync；07:00/08:15/13:00 窗口保护 + 文件锁；工作台后台定时器复用同一个 run_once）
python tools/reply_sync_cron.py
```

### 2.13 当前草稿状态

- 12-15 ~ 12-22 累计 **60 封**开发信草稿曾推入 `suzhi@robotreal.cn` 草稿箱（12-22 新增 10 封）；
- **12-21 批次 10 封已发送**（Sent 10，`sent_on=2026-12-21`）；**12-22 批次 10 封已推入草稿箱待发**；当前草稿箱实测 **39 封**（含历史旧稿，销售可能已处理部分）；
- 发件人显示名：`Suzhi Ou`；
- 草稿状态：**当前 39 封待销售审核后手动发送**。
- **12-22 09:54 首次只读同步**：Sent 近 30 天 22 封 → 回填 `sent_message_id` 22 条 / `sent_at` 22 条（12-15 批 10/10、12-21 批 10/10、12-16 批 1/10、12-22 批 1/10；12-17 / 12-18 批未发）；INBOX 30 天 2 封均为阿里系统通知、垃圾邮件 0 封 → 新增回信 / 退信 0 条（详见 `docs/回信退信同步-reply_sync.md`）。

### 2.14 回信 / 退信只读同步（reply_sync，2026-12-22 新增）

- **只读纪律**：INBOX / 垃圾邮件（`\Junk`，modified-UTF7 名 `&V4NXPpCuTvY-`）/ `\Archive` 全部 `select(..., readonly=True)` + `BODY.PEEK[...]`，不改未读态、不 STORE / EXPUNGE；**不自动改 `candidates.status / verify_status`**。
- **增量游标**：`imap_cursors(folder, uidvalidity, last_uid)`；首次或 UIDVALIDITY 变更按 `SINCE` 回看 30 天；之后 `UID <last_uid+1>:*` 增量；另按 `message_id` 去重。
- **分类**：bounced（DSN `Final-Recipient` / `Original-Recipient`）→ ooo（Auto-Submitted 等）→ replied / referral（`In-Reply-To` 命中 `outreach_drafts.sent_message_id` → 发件人邮箱 → 同主域 + 剥前缀主题）。
- **落库**：`reply_events(confirmed=0)` 待人工确认（工作台「销售反馈回填 → 待确认回信 / 退信」）；确认才写 `feedback`；退信只有显式勾选 `mark_invalid` 才标 `verify_status='invalid'`。
- **文件夹（阿里企业邮实测名称）**：`INBOX`（uidvalidity 2）、`垃圾邮件`（uidvalidity 3，0 封）、`已发送`、`草稿`、`已删除邮件`；无 `\Archive`。
- **后台自动同步（工作台内置，不注册 Hermes cron）**：`python tools/workbench.py` 启动时默认开启（FastAPI lifespan 守护线程，每小时第 35 分调 `reply_sync_cron.run_once`；`--no-auto-sync` 可关）；模块默认关闭（`JIANBING_REPLY_AUTO_SYNC=1` 才启）；与手动「同步已发与回信」共用进程内互斥（不并发连 IMAP）；`GET /api/replies` 带 `scheduler` 状态，反馈页「待确认回信 / 退信」卡片标题旁显示 `自动同步运行中 :35 · 上次 · 下次`。
- **完整手册**：`docs/回信退信同步-reply_sync.md`。

---

## 三、SMTP 配置（仅工作台 1 对 1 客户对话人工确认后启用）

### 3.1 职责与红线

IMAP 只管「邮箱文件夹读写」，不负责把邮件送到客户那里；SMTP 才是把邮件投递到客户收件服务器的协议。

**当前边界（2026-12-25 起）：**

- **冷开发首封**（`tools/outreach_push.py` 推草稿）、**Touch 2 跟进**（`tools/touch2.py`）、**影子实验室 / 影子 Worker 任何步骤**：仍**严禁** SMTP 直发，只允许 IMAP 写 `\Drafts` 由销售人工发送；
- **仅** `workbench/customer_chat.py::send_chat_email()` 在销售反馈页「客户对话」抽屉里，由操作员对单封回复点「发送邮件」并在弹窗二次确认（后端 `confirm === true`）后启用 SMTP；单封发送、不做批量/自动群发；
- 发送前硬校验：收件人必须属于该客户已知邮箱列表、命中 `unsubscribe_blacklist`（邮箱/域名）直接 409、`client_token` 幂等防双击/重试重发；
- 审计只记 `reply_customer_email_sent` / `reply_customer_email_failed` 摘要（收件人 + 主题截断），绝不写正文或密钥。

### 3.2 阿里企业邮配置

| 配置项 | 值 |
|---|---|
| SMTP 服务器 | `smtp.qiye.aliyun.com`（以企业邮箱后台实际显示为准；`customer_chat` 未配 `MAIL_SMTP_HOST` 时会由 `MAIL_IMAP_HOST=imap.qiye.aliyun.com` 推导 `smtp.`） |
| SSL 端口 | `465`（默认；也可用 587 STARTTLS） |
| 账号 | `MAIL_SMTP_USER` 或回退 `MAIL_USER`（`suzhi@robotreal.cn`） |
| 密码 | `MAIL_SMTP_PASS` 或回退 `MAIL_PASS`（同一个三方客户端安全密码） |
| 发件人 | `MAIL_SMTP_FROM` 或 `MAIL_USER`；显示名 `MAIL_SMTP_FROM_NAME` 或 `MAIL_SENDER_NAME`（`Suzhi Ou`） |

`.env` 可显式配置（当前生产已用 IMAP 配置 + 推导 host + 回退账号/密码验证通过，可选补这些覆盖项）：

```env
MAIL_SMTP_HOST=smtp.qiye.aliyun.com
MAIL_SMTP_PORT=465
MAIL_SMTP_USER=suzhi@robotreal.cn
MAIL_SMTP_PASS=***
MAIL_SMTP_FROM=suzhi@robotreal.cn
MAIL_SMTP_FROM_NAME=Suzhi Ou
```

> 不在文档/日志/接口里返回明文密码；接口只返回发件邮箱地址（`mailbox.from_email`）。

### 3.3 工作台客户对话回复发送链路（已实现）

入口：`POST /api/feedback/customers/{candidate_id}/mail-reply`，body `{to, subject, body, confirm: true, client_token?, reply_to_event_id?}`。

1. **人工确认**：前端 `confirmDialog` 展示收件人/主题/字数 + 「经企业邮箱 SMTP 真实发送并归档到已发送，发出后无法撤回」；后端拒绝 `confirm !== true`。
2. **线程头**：`build_raw_reply()` 写 `From / To / Subject / Date / Message-ID`；若该客户有历史来信，自动 `In-Reply-To: <最近来信 Message-ID>`、`References: <前序 In-Reply-To> <最近来信 Message-ID>`（保持原线程不断链）；无来信时回退最近已发首封 `sent_message_id`。
3. **投递**：`smtp_send_default()` 465 SSL（或 587 STARTTLS）登录并 `sendmail()`，拒收返回 502。
4. **归档**：成功后 `archive_sent_default()` 通过 IMAP `APPEND "\Sent"` 加 `\Seen` 留档。
5. **落盘（半成功不回滚）**：SMTP 成功后落 `customer_outbound_emails`（含 `message_id / in_reply_to / sent_at / archived_sent / archive_ok / archive_error / client_token`）；即使 `\Sent` 归档失败，行仍保留 `archive_ok=0` + `archive_error`，接口返回 200 + `archive_ok=false`，前端弹出 `warn` 警告并在消息上标「已发送但归档失败」——**绝不回滚为未发送、不诱导重复点击**；同一 `client_token` 重试返回 `duplicate=true` 不再发 SMTP。
6. **联动**：首次给未发候选发信会补 `candidates.sent_on`；`reply_sync._find_sent_draft_by_mids()` 末级反查 `customer_outbound_emails.message_id`，客户回信自动挂回原候选（`match_method='in_reply_to_chat_reply'`）；`touch2._check_locks()` 见该候选有人工回复记录即加 `customer_outbound:manual_reply` 免打扰锁。

实测（2026-12-25）：向 `suzhi@robotreal.cn` 本人发送自检邮件，SMTP 成功、INBOX 收到、`\Sent` 归档确认（测试邮件留在邮箱）。

回归：`python workbench/test_workbench.py` 当前 **1029 通过 / 0 失败**（含客户对话 `[M5]` 34 条：筛选/搜索、原文缓存、AI 注入与缺 Key、confirm/白名单/黑名单、完整 In-Reply-To/References、归档失败半成功与幂等、Touch 2 锁；以及 reply_sync v2.1 `[M33]` 19 条、企邮手动回复/历史回溯 `[M34]` 13 条、历史引用折叠/展示清洗 `[M35]` 6 条、代码审查 15 条修复 `[M36]` 9 条、商机 5 字段/回信公司级统计 `[M37]` 9 条；V4.3 A 线第一波 A01–A14/C01 29 条；V4.3 第二波 2A H1 任务中心 31 条 + 2B 单批加速 37 条）。

### 3.4 企邮外部手动回复同步与单客户历史回溯（M34 / M35）

- **数据来源区分**：`customer_outbound_emails` 新增 `source` 列：`workbench_chat` = 工作台人工确认 SMTP 发送；`imap_sent` = 销售在阿里企邮网页/客户端手动发出后被只读回溯入库。旧表补列先备份 `before-outbound-source`（本次生产备份 `leads-20261225-160015-869241-before-outbound-source.db`）。
- **`sync_manual_sent(con, env, days=30)`**：全程 `M.select(readonly=True)` + `BODY.PEEK[]` 扫 `\Sent`；按 `message_id` 严格去重（排除 `outreach_drafts.sent_message_id`、`followup_drafts.sent_message_id`、`customer_outbound_emails.message_id`）；`To/Cc` 命中已交付/已发客户已知邮箱（`verified_email / emails / hunter_email / hunter_email2`、`outreach_drafts.recipient_email`、`reply_events.from_email`、`customer_outbound_emails.recipient_email`；单客户回溯额外按该客户 `root_domain`）或 `In-Reply-To / References` 命中该客户既有邮件 Message-ID 即入库真实 `message_id / in_reply_to / sent_at` 与纯文本正文；审计只记收件人+主题，不记正文。
- **自动同步顺序**：每小时 `:35` 为 `sync_sent → sync_manual_sent → sync_replies`；`reply_sync.sync_replies()` 入口先执行 `sync_manual_sent`，保证手动回复 Message-ID 先入库、紧随其后的回信扫描能立即通过 `customer_outbound_emails.message_id`（`in_reply_to_chat_reply`）挂回原客户。
- **匹配池扩展**：`reply_sync._find_sent_draft_by_from` 依次匹配 `outreach_drafts.recipient_email`、`reply_events.from_email`（新联系人如 `shannan@tronbots.co.nz`）、`customer_outbound_emails.recipient_email`；`_find_sent_draft_by_mids` 反查 `customer_outbound_emails.message_id` 覆盖两种 source。
- **单客户历史回溯**：`POST /api/feedback/customers/{candidate_id}/sync-history`（body `{days?:60}`，1–365），不受 `imap_cursors.last_uid` 限制且不更新游标；先 `sync_sent` 识别首封、再 `sync_manual_sent(candidate_id)` 补企邮手动回复、再扫描 `INBOX`/垃圾箱补漏抓来信（`sync_replies_history`，仅该客户、幂等、走 v2.1 意向分级）；前端聊天抽屉「邮件往来（N）」旁有「🔄 同步历史邮件」按钮。实测 #863 Tronbots 补 4 封企邮手动回复，时间线 6 封（首封 + shannan@ 首回 + 4 封手动回复），重复点击 0 新增。
- **M35 展示层**：对话返回额外附 `body_main / body_quoted`（不改库内 `body`）：阿里企邮 `----------` + 发件人头块、`On...wrote` / 中文「写道」、尾部 `>` 引用块自动折叠；展示清洗去掉重复尖括号 URL / `@url:` / `<mailto:>` 冗余；前端气泡默认只显示 `body_main`，底部「⋯ 展开历史引用」展开浅灰缩进引用；DeepSeek 生成回复上下文优先 `body_main` 回退原 `body`。回归 `[M34]` 13 条、`[M35]` 6 条。


### 3.5 冷开发 / Touch 2 / 影子轨为何仍禁用 SMTP

冷开发信是批量外发，一旦没有核验/限频/停发开关，容易把行业判断错误、SKU 错误、称呼错误或不符合客户语气的信直接发给客户；Touch 2 与影子轨同属自动链路，继续坚持 IMAP 草稿箱 + 人工发送。后续若要放开批量自动发送，需要独立 SMTP 通道与人工审核开关、限频、失败停发、退信回流，当前不在本轮范围。

---

## 四、IMAP 与 SMTP 流程对比

### 冷开发 / Touch 2 / 影子轨（仅 IMAP）

```text
系统写稿 → 质检通过 → IMAP APPEND \Drafts → 销售审核 → 销售手动点发送 → IMAP 扫 \Sent 回填
```

### 工作台 1 对 1 客户对话回复（人工确认 SMTP）

```text
反馈页点客户 → 看邮件往来 + 背调 → AI 生成回复 或 手工输入
             → 操作员点「发送邮件」+ confirmDialog 二次确认
             → SMTP 单封发送 → IMAP APPEND \Sent 归档
             → customer_outbound_emails 落盘（archive_ok / archive_error）
             → 回信自动挂回客户 + Touch 2 锁（customer_outbound:manual_reply）
```

---

## 五、常见问题

### Q1：为什么不能只用 IMAP？

IMAP 是邮箱读写协议，只能管理草稿、收件箱、已发送等文件夹；它不能把邮件投递给客户。  
投递必须走 SMTP（或网页邮箱手动点击发送）。

### Q2：为什么冷开发 / Touch 2 仍不自动发送？

批量自动发送一旦没有逐封人工审核，容易把行业判断错误、SKU 错误、称呼错误或不符合客户语气的信直接发给客户，风险高于节省的人力。
2026-12-25 起仅在工作台「销售反馈回填 → 客户对话」开放 SMTP：每封回复都要求操作员二次确认、收件人白名单、退订黑名单与幂等令牌，且不做批量；冷开发首封 / Touch 2 / 影子轨仍只写草稿箱。

### Q3：为什么企业邮箱要使用三方客户端安全密码？

阿里企业邮箱网页登录密码不能直接给 IMAP/SMTP 客户端使用；需要在邮箱后台开启服务并生成「三方客户端安全密码」。  
如果报 `LOGIN failed`，优先检查：

1. 是否开启 IMAP/SMTP；
2. 是否用了网页密码而不是三方安全密码；
3. 账号是否被安全策略限制。

### Q4：为什么草稿箱文件夹叫 `&g0l6Pw-`？

IMAP 协议对非 ASCII 文件夹名使用 modified UTF-7 编码。代码通过 `find_folder()` 读取 IMAP 标志 `\\Drafts`，不写死显示名，因此能自动找到草稿箱和已发送文件夹。

### Q5：重复运行会不会重复推草稿？

不会。代码会按主题在草稿箱里查重，同一主题已存在则跳过（幂等）。

---

## 六、配置检查清单

### IMAP 已启用检查

- [x] `MAIL_IMAP_HOST=imap.qiye.aliyun.com`
- [x] `MAIL_IMAP_PORT=993`
- [x] `MAIL_USER=suzhi@robotreal.cn`
- [x] `MAIL_PASS` 为三方客户端安全密码
- [x] `MAIL_SENDER_NAME=Suzhi Ou`
- [x] 草稿箱可写入、已发送可读取
- [x] 12-22 批次 10 封已推草稿箱；12-21 批次 10 封已发送；当前草稿箱 39 封待审核

### SMTP（仅工作台客户对话人工确认回复）检查

- [x] SMTP 地址与端口（`smtp.qiye.aliyun.com:465`；可由 `MAIL_IMAP_HOST` 推导，可 `MAIL_SMTP_*` 覆盖）
- [x] 账号与三方客户端安全密码复用 `MAIL_USER` / `MAIL_PASS` 并验证登录成功
- [x] 单封发送入口仅 `POST /api/feedback/customers/{id}/mail-reply`，必须 `confirm: true` + 前端二次确认
- [x] 已实现：收件人白名单、退订黑名单拦截、`client_token` 幂等、线程头 `In-Reply-To`/`References`
- [x] 已实现：`\Sent` 归档；归档失败仍落盘 `archive_ok=0` 并前端告警，不回滚、不重复发
- [x] 已实现：发送审计（不记正文）、回信挂回原客户、Touch 2 `customer_outbound:manual_reply` 锁
- [x] 已实测：向本人发送自检邮件，INBOX 与 `\Sent` 均确认
- [ ] 批量自动发送（冷开发 / Touch 2 / 影子轨）：本轮仍禁止，未启用

---

## 七、文件与代码位置

| 内容 | 位置 |
|---|---|
| IMAP 连接 / 草稿推送 / 已发送回填（sent_on + sent_message_id） | `tools/outreach_push.py` |
| 工作台客户对话：会话/背调、DeepSeek 回复、人工确认 SMTP 单封发送与归档 | `workbench/customer_chat.py`（路由见 `workbench/app.py`） |
| 回信 / 退信只读同步（INBOX + 垃圾邮件 + Archive） | `tools/reply_sync.py`（单次脚本 `tools/reply_sync_cron.py`；工作台内置后台定时器见 `workbench/app.py`；手册 `docs/回信退信同步-reply_sync.md`） |
| 邮件配置项 | `.env`（不入文档、不截图、不转发） |
| 开发信草稿引擎说明 | `00-方案/17-开发信草稿引擎.md` |
| 日更管线说明 | `00-方案/14-日更管线.md` |

---

**一句话总结：**  
当前系统：**冷开发首封 / Touch 2 / 影子轨仍只通过 IMAP 把邮件写入企业邮箱草稿箱，销售审核后手动发送**；**仅工作台销售反馈页的 1 对 1 客户对话在人工二次确认后启用 SMTP 单封回复并归档 `\Sent`**（支持归档失败不回滚告警、幂等、退订黑名单与线程头）。批量自动发送仍禁止。
