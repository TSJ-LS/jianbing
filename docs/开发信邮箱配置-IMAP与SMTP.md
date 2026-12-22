# 开发信邮箱配置与使用说明：IMAP / SMTP

> 适用项目：外贸获客系统（尖兵）  
> 文档日期：2026-12-22  
> 发信邮箱：`Suzhi Ou <suzhi@robotreal.cn>`  
> 当前模式：**IMAP 写草稿箱，销售审核后手动发送；SMTP 自动发送暂未启用**

---

## 一、先看结论

| 协议 | 作用 | 当前状态 |
|---|---|---|
| **IMAP** | 读写邮箱文件夹：把开发信放进草稿箱，读取已发送回填 `sent_on` | ✅ 已启用 |
| **SMTP** | 真正把邮件投递到客户收件服务器 | ❌ 暂未启用 |

**当前不是自动群发系统，而是「半自动草稿系统」：**

1. 系统生成开发信并通过硬质质检；
2. 写入客户卡 Excel 的「首封开发信」Sheet；
3. 通过 IMAP 把邮件 `APPEND` 到 `suzhi@robotreal.cn` 的草稿箱；
4. 销售登录企业邮箱，审核内容后手动点击发送；
5. 销售发完后，系统可通过 IMAP 扫 `Sent` 回填发送记录。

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

## 三、SMTP 配置（自动发送，当前未启用）

### 3.1 SMTP 的职责

IMAP 只管「邮箱文件夹读写」，不负责把邮件送到客户那里。  
SMTP 才是真正的发信协议：连接发信服务器 → 登录 → 提交发件人 / 收件人 / 邮件内容 → 对方服务器接收。

当前项目属于**有意不启用 SMTP**：

- `.env` 只配置了 IMAP，没有 SMTP 配置；
- 代码里没有 `smtplib` 自动发送逻辑；
- 每封客户信都必须由销售在企邮草稿箱审核后手动发出。

### 3.2 阿里企业邮 SMTP 参考配置

| 配置项 | 值 |
|---|---|
| SMTP 服务器 | `smtp.qiye.aliyun.com`（以企业邮箱后台实际显示为准） |
| SSL 端口 | `465` |
| STARTTLS 端口 | `587` |
| 账号 | `suzhi@robotreal.cn` |
| 密码 | 同一个**三方客户端安全密码** |
| 发件人 | `Suzhi Ou <suzhi@robotreal.cn>` |

> 说明：当前尚未在项目 `.env` 中配置这些项，也不是现网生效配置。

### 3.3 如果启用自动发送：`.env` 需新增

```env
MAIL_SMTP_HOST=smtp.qiye.aliyun.com
MAIL_SMTP_PORT=465
MAIL_SMTP_USER=suzhi@robotreal.cn
MAIL_SMTP_PASS=***
MAIL_SMTP_FROM=suzhi@robotreal.cn
MAIL_SMTP_FROM_NAME=Suzhi Ou
```

### 3.4 建议的 SMTP 发送代码（未启用，仅供评审）

以下代码是将来新增独立发送命令时的参考实现，**不要直接接到当前流程里**：

```python
import smtplib
import ssl

def smtp_send(env, to_addr, subject, body):
    """通过 SMTP 真正投递一封邮件；返回 raw bytes 供 IMAP 归档到 Sent。"""
    raw = build_msg(env, to_addr, subject, body)   # 复用现有构造逻辑
    host = env["MAIL_SMTP_HOST"]
    port = int(env.get("MAIL_SMTP_PORT", "465"))
    user = env.get("MAIL_SMTP_USER") or env["MAIL_USER"]
    pwd = env.get("MAIL_SMTP_PASS") or env["MAIL_PASS"]

    ctx = ssl.create_default_context()

    if port == 465:
        # 465：SMTP over SSL
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as S:
            S.login(user, pwd)
            S.sendmail(env["MAIL_USER"], [to_addr], raw)
    else:
        # 587：STARTTLS
        with smtplib.SMTP(host, port, timeout=30) as S:
            S.starttls(context=ctx)
            S.login(user, pwd)
            S.sendmail(env["MAIL_USER"], [to_addr], raw)

    return raw
```

### 3.5 自动发送后，补写已发送文件夹

SMTP 发送成功不等于邮箱的 `\Sent` 里一定有副本，建议发送成功后通过 IMAP `APPEND` 归档：

```python
def append_sent(M, folder, raw):
    typ, data = M.append('"' + folder + '"', "\\Seen",
                         imaplib.Time2Internaldate(time.time()), raw)
    return typ
```

调用示例：

```python
raw = smtp_send(env, to_addr, subject, body)

M = imap_connect(env)
sent_folder = find_folder(M, "\\Sent", ("sent",))
if sent_folder:
    append_sent(M, sent_folder, raw)
M.logout()
```

### 3.6 启用自动发送前必须补齐的控制

1. **人工审核开关**：默认只写草稿；自动发送必须显式开启。
2. **先测本人**：`--test-to` 发给自己，确认发件人、正文、附件、SPF/DKIM 正常。
3. **单封/小批量**：先 1 封，再 5–10 封，不直接批量。
4. **发送限频**：控制单账号频率和每日上限，防止企业邮被风控。
5. **失败处理**：记录失败数量、错误码，失败时非零退出并停止批量。
6. **退信回流**：对接退信，不把硬退地址继续发送。
7. **退订处理**：退订请求即时写入黑名单。
8. **审计留痕**：发送时间、收件人、主题、Message-ID、发送结果均落库。
9. **立即停发开关**：出现异常时能一键暂停 SMTP 发送，不影响 IMAP 草稿。

---

## 四、IMAP 与 SMTP 流程对比

### 当前流程（仅 IMAP）

```text
系统写稿 → 质检通过 → IMAP APPEND \Drafts → 销售审核 → 销售手动点发送
```

### 将来流程（IMAP + SMTP）

```text
系统写稿 → 质检通过 → 人工审核确认
                           ↓
                    SMTP 发送给客户
                           ↓
               IMAP APPEND \Sent 留档
                           ↓
                回填 sent_on + 发送结果
```

---

## 五、常见问题

### Q1：为什么不能只用 IMAP？

IMAP 是邮箱读写协议，只能管理草稿、收件箱、已发送等文件夹；它不能把邮件投递给客户。  
投递必须走 SMTP（或网页邮箱手动点击发送）。

### Q2：为什么现在不自动发送？

当前业务要求「每封信人工审核」。自动发送一旦没有审核，容易把行业判断错误、SKU 错误、称呼错误或不符合客户语气的信直接发给客户，风险高于节省的人力。  
先跑通 IMAP 草稿 + 人工发送，确认转化和话术后，再评估是否增加 SMTP 自动发送。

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

### SMTP 自动发送前检查

- [ ] 确认企业邮箱 SMTP 地址与端口（465 / 587）
- [ ] 配置 SMTP 账号与三方客户端安全密码
- [ ] 新增独立 SMTP 发送脚本与 `--dry-run` / `--test-to`
- [ ] 增加人工审核开关、发送限频、停发开关
- [ ] 增加已发送归档、退信回流、退订黑名单
- [ ] 先发测试信验证 SPF/DKIM/显示名，再小批量放量

---

## 七、文件与代码位置

| 内容 | 位置 |
|---|---|
| IMAP 连接 / 草稿推送 / 已发送回填（sent_on + sent_message_id） | `tools/outreach_push.py` |
| 回信 / 退信只读同步（INBOX + 垃圾邮件 + Archive） | `tools/reply_sync.py`（单次脚本 `tools/reply_sync_cron.py`；工作台内置后台定时器见 `workbench/app.py`；手册 `docs/回信退信同步-reply_sync.md`） |
| 邮件配置项 | `.env`（不入文档、不截图、不转发） |
| 开发信草稿引擎说明 | `00-方案/17-开发信草稿引擎.md` |
| 日更管线说明 | `00-方案/14-日更管线.md` |

---

**一句话总结：**  
当前系统用 **IMAP 把开发信写入企业邮箱草稿箱**，销售审核后手动发送；**SMTP 自动发送尚未启用**，如后续要启用，需要新增独立 SMTP 通道并保留人工审核、限频和停发开关。
