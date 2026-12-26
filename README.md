# 尖兵 · 外贸获客工作区

> **项目代号：尖兵（Jianbing）** —— 这是本项目在对话里的统一称呼，
> 说「尖兵」即指 `Desktop\外贸获客`，不需要再解释是哪条线。

> 维护：获客（1 人 + AI）｜建立：2026-11-24 ｜ 最后更新：2026-12-26
> 原则：**数据要真、要能对比、要能交接**。不存演示数据。


> **复盘节奏**：每 3 天自动出一份报告（cron `c24f01d2e7fe`，20:00 + 3 天闸门），
> 落 `04-报告/`，含采集/三桶/邮箱漏斗/验证流水/硬剔原因。

## ⛔ 每个结论出口前：先过验证纪律

**读 [00-方案/13-验证纪律.md](00-方案/13-验证纪律.md)。**

一天之内我的脚本 bug 造出过三个错误结论（"10/10 邮箱不可验证"、"11 个域无 MX"、
"扭矩上限 29 N·m 实际 98 N·m"），**三个都"看起来完全合理"**。

```
数字结论 → ①写口径 ②报解析覆盖率 ③打印极值人工看
判定脚本 → 必须先跑反例，正例通过 ≠ 可信
措辞 → 分「已验证 / 推断 / 待确认」三档，不许混
```

**「看起来合理」是最危险的状态。验证的目的不是确认我对，是主动制造能推翻我的机会。**

## ⛔ 开挖前必读：五问不答不许开工

**每一批开始前先读 [00-方案/11-开挖前的分析框架.md](00-方案/11-开挖前的分析框架.md)，逐条回答：**

```
□ 1. 这批打哪类客户？整机厂占比是否 ≥60%？
□ 2. disqualifier 是什么？排除了哪些"像但不能打"的？
□ 3. 用什么信号筛？（≥2 种交叉，不能只有"符合画像"）
□ 4. 目标国家/城市？依据哪个数字？
□ 5. 预期产出多少家、多少具名？（写死，事后对账）
```

**为什么立这条**：第二批挖了 10 家分销商，之后才查市场体量，发现比利时只有 $2.7M（德国的 1/70）。
**先挖后想，力气花在了体量最小、能力最错位的地方。**

## 当前阶段

**当前形态（2026-12-26 15:16 + A 线 run #2 收口 / 模拟卡背调待补（1029 断言）+ B 线 N1/N2 审查修复 25 条（480 断言，commit 780b820） + A 线 V4.3 第二波 2A/2B（H1 只读任务中心接线 + S2-websearch + S3/S4 单批加速 trial） + A 线 V4.3 v1.1 第一波（S0/P1/S1-A/S1-B） + 工作台 UI v1.2 视觉重做 + H1 只读任务中心数据层 + V4.3 B 线第一枪 + 商机 5 字段 + 库存口径统一 + reply_sync v2.1）**：**A 线 12-26 run #2 收口（commits 5bd861c / 2d83377）**：`shadow_boost` deep_probe 仅选非 rejected/parked_qdd/hard_reject 且无公开邮箱候选，单步最多 2 域并用 `deep_probe_done_ids` 游标分批；超时/非 0 非限流时按真实 usage 或本步预留页数保守结算 `spent`（不产生 unknown 阻塞），summary 顶层与 steps 标 `deep_probe_partial_timeout`，继续 `email_hunt→backfill→finalize` 不误标 failed；`_do_backfill` 跳过 rejected/parked_qdd/hard_reject 且优先 `status=new + bucket=unknown`；run #2 unknown=40 人工核销为 spent（保留 40 计费，备份 `leads-20261226-150501-372709-before-run2-unknown-settle.db`，审计 `boost_usage_manual_settle`，今日 unknown=0）；`shadow_cards` 放宽可见性（已抽样 `sample_rank>0` / 公开邮箱 / `bucket=terminal` 且 fetched=1 非拒）并返回 `backfill_pending`，前端标「背调待补」角标（55 控件保持），缺 f_*/f_hook/f_pain 的晋升硬门禁不变；批次 #11 对 332 experienceuk.org / 333 simtec.de / 335 xdinos.com 受限 `_shadow_backfill` 3/3 补齐（备份 `leads-20261226-151316-793853-before-batch11-manual-backfill.db`，审计 `batch11_manual_backfill`，3 次模型调用）；workbench **1029 通过 / 0 失败**（5bd861c +2、2d83377 +1）；8787 监听 PID 59936。**A 线 12-26 收口（commits 8e7601e / 53936e4 / b0fc602 + C01 同步）**：S4 基于 run #1（LW-20261226-03）修复兜底搜索——根因 Tavily 432（3 把 key 首词受限），`shadow_websearch` 增加仅海外目标市场提示 + 硬过滤 `.cn/.com.cn/.org.cn`、国内 B2B/企业库与中文标题/备案信号（记入 filtered 统计、不占首轮抽样）+ 主域剥离 `m./www./b2b 前缀`；`shadow_boost` 的 `has_form` 仅 enrich/deep_probe 检出才 true，`screened_domains` 仅计完成 enrich+classify 的样本，样本不足落 `insufficient / insufficient_screened` 不误亮 red；证据接口补 `candidate_status/bucket/location/reject_reason`，影子页新增「最近加速会话」+「加速证据」弹窗（55 静态控件保持不变）；批次 #10 重评由 `red` 变为 `insufficient`（Q4/N27/S7/R0）；A 线 N3/N4 审查 8 条全修（空 opp payload、部分更新保留字段、`OPP_LOSS_STAGES`/重复 `opp_stats` 清理、`task_center` 缺失时间与重叠序）并补 `test_task_center` 8/8 + `test_review_a_fixes` 3/3；UI 改造最终提交 `b0fc602`（影子加速证据/最近会话、商机进展卡片/审阅区收口）；C01 断言同步 B 线新口径满额 2→1 天；workbench **1029 通过 / 0 失败**；**B 线 12-26 审查修复（commit 780b820）**：N1+N2 25 条全修——P0 harvest `--usage-json` 与 `--db`/默认库/`--exclude-db` 同文件拒绝（不覆盖 SQLite）；四工具 `_resolve_scope_ids` 仅吞缺表/缺列、非法 `--only-ids` 拒绝并 CLI 非零退出；`daily_card.simulate_delivery_days` 改为常规非特效先于特效、5 天缺口 catch_all 终端优先（fixture 满额 2→1 批、五批缺 3 家不变；A 线已同步 C01 断言满额 2→1 天）；`enrich.fill_cc_tld` 严格 scope+domains 交集且 `www.` 归一；`harvest` usage-json 写失败 stderr + `on_request` 按签名（内部 TypeError 不重试）；`verify_api._gap_mode_cfg` 读取失败告警、删除死参 `key_count`、`--max-domains` 0 合法/负拒绝、`recent_no_gain` 异常告警；`plan` 缺口异常告警 + `eligible_inventory` 只扫一次；同源补齐 classify/deep_probe/email_hunt/enrich 四工具 usage-json 同文件守卫/stderr/签名；`test_invariants.py` 新增 `[39]` 17 条 → **480 ✅**；`health_check.py` ✅；`workbench/test_workbench.py` 当前 **1029 通过 / 0 失败**（含 A 线同步 C01、run #2 收口 +2、模拟卡背调待补 +1）；12-26 早班 80 新域/可出卡新非特效 0，下午班 74 新域/成品 121（47T+74C）/收工 非特效终端 8·特效 33·渠道 69·通配 47（满额 5 天缺口 0）、Reoon daily 26→0、未出卡未写草稿；**A 线 V4.3 第二波 2A/2B（commits 199f337 / fd76e0a）**：2A 设置页只读任务中心接线（`GET /api/tasks` 6 项尖兵 Hermes 任务 + 2 项内置服务 `reply_auto_sync`/`shadow_worker` 只读投影、`GET /api/tasks/{task_id}/runs` 分页/404/422/脱敏；未初始化影子库不建库不查余额；H1 整体验收通过）；2B S2-websearch 补齐 `--query-ids`/显式空集/`--strict-scope`/`--usage-json`（请求前原子记账 + 失败/重试照计 + DeepSeek 备用搜索 `search+model` 双记）/B06 路径守卫与主库查重失败即停；S3 `shadow_boost.py` 单批 trial 最小可交付（`shadow_boost_runs`/`shadow_batch_control`/`shadow_boost_hits`/`shadow_boost_usage` 4 表 + `shadow_jobs.job_key` + 活动会话唯一索引 + 建表前自动备份；既有单 Worker `boost_step` 微批 `harvest→enrich→classify→deep_probe→email_hunt→backfill→finalize`；首轮每词≤2 新主域/整批≤8 家；严格预算/时限/停止/恢复/心跳与 unknown 计费；5 条 `/api/shadow/boost/*` 路由）；S4 影子页「加速跑」入口三步抽屉 + 进度卡（普通自动 vs 加速当日用量分列、剩余时间、已判定/新主域/相关/公开邮箱/表单、证据、停止新增任务；运行 4s/空闲 30s 轮询、页面隐藏暂停、停止防连点）；默认开关 `shadow_boost_enabled=false` / `shadow_compare_enabled=false`，双批对照 S5、渠道加速、Reoon/Hunter 锁定；workbench **1016 通过 / 0 失败**（2A +31、2B +37）；**A 线 V4.3 v1.1 第一波（commits 3d161f9 / 24b13d0，当时 workbench 948 / 0）**：S0 清理僵尸任务 #9（备份+审计，批 3 原样未动不重跑）；P1 总控库存传 `inventory_pools`（生产 非特效终端 2 / 特效终端 33 / 渠道 68 / 通配候补 45，满额 2 天 / 五批缺 3 家）；S1-A M37 需求优先选样（生产 3/3 真实需求稳定进入影子 Top6 与雷达 Top5）+ 双 AI 投影 ≤12 键 / ≤120 字脱敏摘要；S1-B 影子全路径去 Reoon（定时只留雷达、旧 queued skipped、`verify-surplus` 409 `SHADOW_VERIFY_DISABLED`、status `reoon=null/main_only`）+ `exploration_v2` 五档判定（E01–E16 16/16，不依赖 `verified_ok`）+ 晋升清空正式验活标识/仅表单转表单待办，前端最小接线（动态 `contact_kind` 筛选保持 55 静态控件）；当时 workbench **948 通过 / 0 失败**；**工作台 UI v1.2 视觉重做（commit cf227d3）**：按 v1.2 原型重建 8 个页面（浅色全局壳/侧栏与页头；今日概览 4 指标卡 + 优先处理 + 3:2 报告/额度；客户线索原型列表行 + 档案抽屉；邮件审稿 revshell 双栏；客户回信「回信收件箱 / 已联系客户」+ 一客户一商机卡 5 项横向编辑；获客树主库两层业务节点、默认仅展开选中主干、方向单列扇出；影子实验室 parent_id 递归三/四层、默认仅展开选中路径 + 四入口含模拟卡 + 运行设置抽屉；数据报告/工作台设置）；保留旧版 `index.v1.html` 与 `?ui=legacy`；当时 77 API、55 静态控件 + `t2-skip-reason`、M36/M37 不变（当前 API 84，+2A 2 条 +2B 5 条）；当时 workbench **948 通过 / 0 失败**（UI v1.2 时为 919，V4.3 A 线第一波 +29）；B 线最新已提交 `bfc820b`（H1 只读任务中心数据层：新增 `workbench/task_center.py` + `workbench/test_task_center.py` — 6 个尖兵任务白名单只读 `list_tasks/list_runs`、executions mode=ro+query_only、ticker 心跳独立判读、jobs.json 半写进程内按 resolved root 隔离快照、业务状态 completed/skipped/partial/failed/unknown + 版本固定模板脱敏、URI 空路径拒绝；`python -B -m unittest workbench.test_task_center -v` **6/6 OK**；未改既有文件、未碰工作台/影子库）、`d8dd9a6`（V4.3 B 线 v1.1 第一枪：P1 `simulate_actual_batches/compare_delivery_simulation` + `plan.delivery_forecast`；P2 `verify_api.gap_verify_plan` / `--gap-suggest` observe 只读取缺口+优先候选+停止原因，不送验/不动 instant/不猜邮；S2 `harvest_tavily/enrich_candidates/classify/deep_probe/email_hunt` 批内/指定主域范围隔离 + 空集保护 + 请求计数 `--usage-json` + B06 空路径/同路径拒绝；test_invariants **463 ✅**）；2A/2B 前 A 线已提交 `24b13d0`（V4.3 v1.1 第一波 S0/P1/S1-A/S1-B，详见上方）；此前 `5b1643e` 为 A 线商机 5 字段 + 回信公司级统计 + 商机编辑条：feedback 补 `opp_stage / opp_need / next_action / next_follow_on / loss_reason`（缺列前 `before-feedback-opp` 备份）；POST 枚举/日期校验、GET 最新非空阶段与 `opp_stage` 筛选、`opp_stats` 公司去重；回信统计新增 `pending_manual / companies_with_events / human_reply_companies / demand_companies / demand_company_names`（生产 9 条事件 → **8 家有事件 / 4 家真人回复 / 3 家明确需求**）；workbench **894 通过 / 0 失败**）、`d6cf250`（A 线代码审查 15 条修复：短回复 reply-above / Cc 命中收件人 / ticket_id sender_changed / 重判双锁 / 去重前置 / 缓存过滤；[M36] 9 条 → 885/0）；B 线最新 `3908366`（B 线库存口径统一：eligible_inventory / simulate_delivery_days；常规池 非特效终端 2 / 特效终端 33 / 渠道 68｜通配候补 45；满额 2 天、5 批缺非特效 3 家；test_invariants **440 ✅**）、`0d8bc33`（B 线质量固化：orders/compras 通用前缀、防水/IP 校验、1/5 尺度与驱动路线软预警、脏邮箱过滤；test_invariants 431）、`4febe34`（M35 聊天抽屉历史引用折叠 + 展示清洗：`_split_body_and_quote` 拆 `body_main/body_quoted`、重复尖括号 URL / `@url:` / `<mailto:>` 清洗、AI 上下文优先 `body_main`；当时 876 通过 / 0 失败）、`19c2761`（M34 企邮外部手动往来：`sync_manual_sent` 扫 `\Sent` 入库 `customer_outbound_emails(source='imap_sent')`，排除首封/Touch2/已入库 Message-ID；`reply_sync` 匹配池扩展 `reply_events.from_email` / `customer_outbound_emails.recipient_email`；`POST /api/feedback/customers/{id}/sync-history` 单客户回溯近 60 天忽略游标；聊天抽屉「🔄 同步历史邮件」按钮；#863 Tronbots 补 4 封企邮手动回复、时间线 6 封）、`f38a7dc`（reply_sync v2.1：顶部 reply-above 分隔线不截空正文、LLM 降级统一 `unclassified`/normal、`_MOVED_RE` 前置 `contact_invalid`、换邮箱不机械 referral、DeepSeek 4 组边界反例 + 1500 字正文、`POST /api/replies/reclassify` 与 `PATCH /api/replies/{id}/intent`；生产 9 条回填 Sculptdecor positive / Wheelspin hard_decline / Ottodiy contact_invalid，stats 4/3/4）、`d27c6c2` + `66a76fc`（M5 客户对话/人工确认 SMTP / References 完整线程链 / 归档失败 archive_ok=0 告警不回滚 / Touch2 `customer_outbound:manual_reply`）、`c99517f`（M32 ai_draft 防呆）、`f0decee`（reply_sync v2）、`5359436`（B 线 enrich 熔断）、`4224a73`（代码审查 11 条）。17:46/17:49 8787 重启加载新代码（监听 PID **49228**）；迁移备份 `before-reply-reclassify` / `before-outbound-source` / `before-customer-chat*.db` / `before-feedback-opp`（`leads-20261225-174333-629896-before-feedback-opp.db`）；M37 已实入 #863 Tronbots（要求试样）/ #248 Animalmakers（技术验证）/ #244 Sculptdecor（要求试样）三条进展，生产回信统计 8 家有事件 / 4 家真人回复 / 3 家明确需求 / 4 条系统噪声；12-25 早班出卡 9 家；#22 Nori 改发个人邮并覆推 `\Drafts`；下午班 harvest 60 新域 / enrich 可达 32 不可达 28 / 快筛通过 4 / 验 19 家耗 23 条 / 成品 114 + 候补 29 / 待验 0 / 毛坯 0；`query_queue` pending 10（12-25 清理 4 条废词：lab-automation 2 + animatronics 2 → skipped，保留 10 条非特效终端词；备份 leads-before-queue-clean-1225.db）。B 线 4 封精修稿已重推 \Drafts：#22 Nori Hi Antonio、#712 VariZoom 改 team + 新主题、#701 Taylor RC 改切油门/刹车、#719 RC Team 去 team 重复（qa_check 0 错；备份 leads-before-4draft-refine-1225.db）；12-25 今早 12 条非特效词（id 270–281）79 个新域 → 可出卡新非特效终端 **0**（Lucen Robotics→parked_qdd，D-edition 为渠道）。⚠️ 红线：**冷开发首封 / Touch 2 / 影子轨仍严禁 SMTP 直发**；仅工作台「销售反馈回填」1 对 1 客户对话经人工二次确认后启用 SMTP 单封（`confirm=true`、已知收件人+退订黑名单、`client_token` 幂等；归档失败仍落盘 `archive_ok=0` 并前端告警，绝不回滚为未发送）。12-24 深夜 Phase 4.2 等历史见下方时间线、专题节与 `00-方案/v4_0_shadow.md`。

```
交付台账   三张卡共 40 家（12-04 19 家 / 12-09 11 家 / 12-14 10 家），sent_on 全部落库
           其中 25 家是 leads 时代老名单，12-14 一次性回登（source=card_import），防重发
12-15 卡   10 条（6 终端 + 4 渠道）；10 封开发信已随 30 封迁入 suzhi@robotreal.cn 草稿箱（发件人 Suzhi Ou，销售审核后自己发）
           路由：工程 2 / 务实定制 3 / 渠道 4 / 公关指路转发 1（#6 Advanced Animations）
12-16 卡   10 条（4 终端 + 6 渠道，审稿重出）；10 封开发信已推草稿箱（发信由销售在企邮点发送；#1 #2 #6 #10 准备先发）
           剔除 GSS（ITAR/陀螺稳定云台非舵机）+ BEL（印度国防国企）；Rc-diffusion/Educabot 改判渠道
           渠道三封按真实价格带换款：#5 DS-S014M 9/11 · #7 DS-S020 22/24 · #8 DS-S015M 15/18.5；#3/#4/#9 已微调
12-17 卡   终版 10 条（终端 6 + 渠道 4）；上午撤 #164 Ozobot / #145 Maverickdrone / #279 Lagotronics → 7 家，Kunkune 标渠道 P4、Educabot 补 DYNAMIXEL 口径
           下午从毛坯池新验终端补 3 家（#53 PLEN / #245 Creation Group / #474 Makermods）→ 10 家；10 封开发信终版（Suzhi Ou）已推草稿箱
           草稿 SKU 修正：PLEN→DS-R047A 微舵 / MakerMods→DS-R065A+ST-3250-C001 总线双档 / Creation→DS-S020A-C 防水 / SculptDecor→DS-S020 / Wheelspin→DS-S020 中段空档 / Kunkune 去贴牌
12-18 卡   10 条（终端 6 + 渠道 4）；10 封开发信已推草稿箱。BABSCO→DS-R065A(12V同封装) / Esperbionics→CEO 问路版 / Campustore→Reoon 验 sales@ 替换 formazione@ + DS-S006L 9g 主推 / Kitronik 归因 $2.35；EZ-Robot 不动
           12-18 代码固化：verify_api 选邮分层（HARD/SOFT_DROP+合法 local+rank_emails(named)）/ status_map 外语部门词→role / outreach_route allowed_skus+sku_source_ok+needs_referral_cta / outreach_push 4 道 QA 硬门禁 / 审查收口：unknown 3 天复验 1 次+[recheck] / phase_b 瞬时防护 / 坏 key 切换 / 推箱失败非零退出 / **mode.json 三档 + plan.py 动态算账（07:00 daily=0 待验目标不归零）+ deep_probe/email_hunt 放行 servo_hits=0** / test_invariants 280 条
12-21 卡   10 条（终端 6 + 渠道 4）；10 封草稿已推草稿箱；12-21 批次 10 封已由人工发出（Sent 10，sent_on 已回填；草稿箱剩 40 封旧批次）。覆推修复：Weiss→DS-R014 条件句（99 词）/ OnRobot→78 词极简转介版（sku_price_tag 空）；12-22 预览 6 终端全非鬼屋（鬼屋 0 席）
           12-21 代码：新终端 3 条路由缩圈 + 工业夹爪 DS-R014 / animatronics_cap=1 + daily_card --date / classify f_what 锁 / seed_queue --reset 保护 / email_hunt f.last+欧陆法定头衔+法国 API / verify_api --upgrade-role；25 条 P1–P4 新词入库
12-21 13:00 下午班  harvest +74 新域名（毛坯 32→106）；enrich 42/60（18 站点不可达）；classify --write 10；快筛 98 → 通过 9（terminal 1：pib / isento；channel 8）/ 判死 89；验活 8 家全有结果（耗 Reoon 8 条，daily 60→52，instant 197 未动）；--upgrade-role 0 命中；深背调 9 家（A 档 1：pib / isento；B 档 8）；收工成品 25 终端 / 48 渠道、待验池 0、毛坯池 5、catch_all 候补 17
12-21 B 线收口   pib f_contact 回填 + f_contact 直推 → shota.okujava@pib.rocks safe（耗 1 条，daily 52→51）；digitec.ch 标 rejected（大型综合电商）；sources/classify 域名级拦截；verify 预算语义 / 退避 / 重试队列；email_hunt 默认 limit 20 + 每家 commit；成品 25 终端 / 47 渠道
12-21 出卡分级   priority_of 重构 P0–P4；终端/ catch_all 最终排序：非 P0 鬼屋沉底 → prio_rank → 具名职位 → 区域 → score；渠道 prio_rank → 区域 → servo_hits；P0 终端强制排在普通 catch_all 前；#1100 name 改为 pib (isento GmbH)；test_invariants 338 条
12-22 卡   10 条（终端 6 + 渠道 4）；07:00 出卡 10/10（终端：Hdairstudio catch_all / pib / Vstone / Trossen / Husarion / Mo-sys；渠道：Automatedsolutions / Bastelgarage / Kostkamodelcentrum / Tronbots）；08:15 开发信 10/10 推草稿箱，QA 10/10；路由 mfr_pragmatic 6 + channel 4；自审回写 8 家（Automatedsolutions 去 DYNAMIXEL、Mo-sys/Hdairstudio 非舵机条件句、Trossen 9 舵机、Vstone V-SERVO、Husarion MG90S、Tronbots HV Servo、Bastelgarage ST3215）
12-22 评审补丁  classify 系统集成商规则 `abb` 加词边界（rabbit/abbott/abbreviation 不再误杀）；outreach_route 将 infodesk 放到 info 前，显式分支不再死代码；test_invariants 354 条
12-22 小修    #1083 Trossen 清掉 totl.workstation + invalid nupur.patre（客户卡仅 sales@ + trsupport@）；#1100 pib 清掉 11 条未验证猜想（emails 只留 shop@pib.rocks，确认主邮 shota.okujava@pib.rocks，f_caution 更新）；email_hunt 升级直推不再把候选灌进 emails；status_map/outreach_route/verify/email_hunt 新增 infodesk 通用前缀；classify 新增工业机器人系统集成商硬拦截（FANUC/ABB/KUKA…），#888 ASA 记入 note + sources global_exclude；test_invariants 350 条
12-22 回信同步  工作台 reply_sync 上线：sync_sent(30) 补 `sent_message_id/sent_at`（12-15 10/10、12-21 10/10、12-16 1/10、12-22 1/10）→ reply_sync 只读扫 INBOX + 垃圾邮件（INBOX 2 封系统通知 / 垃圾 0 → 0 回信）→ `reply_events` 待确认卡片；`/api/replies*` + 工作台内置后台定时器 `:35`（lifespan；`--no-auto-sync` 可关）；库迁移前备份 `before-reply-sync`；workbench 测试 335 条
12-22 工作台 v3.1/v3.2  Touch 2 二次轻跟进后端（followup_drafts 迁移 + 按 sent_at 算 5 工作日 + 6 重免打扰锁 + DeepSeek ≤55 词专项 QA + 同线程推草稿 + 7 条 API）+ 工作台信息减负（审稿台二级子标签 · 获客树纯 SVG 知识图谱与抽屉 · 总控 4 张行动卡 + 二级切换 · 反馈归因二级子标签）+ `/api/tree-graph` 与活水预留槽位；workbench 测试 497 条；生产 15:08 迁移完成（eligible 0 / upcoming 32 / blocked rejected 1）
12-22 工作台审查修复  cba8816：sync_sent 回填 followup 三重门禁（Sent 主题必须带回复前缀 / In-Reply-To 优先 / mid≠父子串写）+ sent_day 消歧；Touch 2 补 bucket='hard_reject' 锁（#888 delivered 也拦）；SKU 门禁并集拦小写新 SKU 不误伤 low-cost；precheck_push 补 OOO 顺延 & 30 天超窗；ensure_touch2_migration 核验 FOLLOWUP_COLUMNS 全列；前端 4 修（图谱拖拽不误开抽屉 / canGen+selected / t2Push 按钮 / 反馈备注保留）；P2 清理；_read_balance 兼容无表头 balance_log.csv；workbench 515 条；17:11 重启加载新代码
12-22 下午班  harvest_tavily 3 次 +148 新域名（pending 12 全 channel）；enrich 114/148；快筛 122 → 保留 21（终端 4 + 渠道 17）/ 判死 99 / 暂存 qdd 1 / 留 unknown 1；验活 22（safe 4 / role 6 / catch_all 8 / invalid 2 / unknown 2，耗 22 条，daily 60→38，instant 197 未动）；upgrade-role 命中 Zanus 具名 CEO mtanaskovic@zanustechnology.com safe；成品 21 终端 / 51 渠道；候选库 1423
12-22 晚补词  A 线纠偏 lab-automation 已证伪止损（6 词 54 域 0 终端存活）；按 A 线指令纯数据补 30 条终端应急词（先 backup_db("before-term-queries-1222")，仅 INSERT OR IGNORE，不动脚本/不动 12 条 channel pending/不跑 harvest_tavily）：ecosystem/kit-shop 12（id 228–239）、industry/ptz 6（240–245）、industry/hands-grippers 5（246–250）、industry/specialty-motion 5（251–255）、ecosystem/bom-docs 2（256–257）；query_queue 109→139，terminal pending 0→30，总 pending 42；备份 leads-20261222-164043-477828-before-term-queries-1222.db（integrity ok）
12-22 晚修    #888 恢复 delivered（bucket hard_reject 保留）；classify --write 保护 delivered_on/sent_on/status=delivered 不覆写 status（只更新 bucket+note）；enrich_candidates 改「先内存读列表 → HTTP 事务外 → 单家 UPDATE+commit」+ PRAGMA busy_timeout=30000；19 家波兰站全部补筛落库（8 channel：modele.sklep.pl/modelemax/modelarnia/abc-rc/sklep.mechatronik/hobbysta/smartplaneta/robotyedukacyjne；11 rejected）；3 家渠道带邮验证（mechatronik role / hobbysta safe / smartplaneta role，daily 38→35）；ERM #1338 清猜邮转 form_queue pending；test_invariants 360 条
12-22 ABB边界  classify 两处 `\babb\b` → `(?<![A-Za-z])abb(?![A-Za-z])`（中文紧邻 `ABB系统集成商` 命中、rabbit/abbott/cabbage 不误伤）；test_invariants 加 2 条 → 363 条 ✅；commit 4626a82
12-23 欧职能前缀  anfrage/pedidos/obchod/sklep/biuro/kontakt 补进 status_map.ROLE_LOCALS / outreach_route.ROLE_LOCAL / email_hunt·verify_api.GENERIC_LOCAL / check_handoff.GENERIC；当前 safe 但 email_type=personal 的 6 行校正为 role（#294/#437/#652/#927/#1060/#1415）；客户卡 12-23 第 1 表 3 行【个人邮箱】→【公司邮箱】；test_invariants [28] +24 → 387 条 ✅
12-23 阶段3配合  harvest_tavily 查询/统计前动态检测 approval_status 列，存在则只消费 COALESCE(approval_status,'approved')='approved'（未审批活水词代码级拦截，旧库无列兼容）；outreach_route is_micro 补 5–25g/micro servo/微舵/微型舵机（Ilorobot 20g 文本 → DS-S006L/DS-S006M/DS-R047A）；[29] +4 → 391 条 ✅；commit 1dec9ac + pending_approval 明确断言 41370fd
12-23 早班  harvest_tavily 3 次（新入库 49+68+59=176 域名）；enrich 3 轮（首轮 600s 超时后 --limit 30 分两批）；classify --write 4 次：终端 6 / channel 12 / rejected 142 / parked_qdd 1；新终端 craftingtable / sheen.bot / docs.phospho.ai / rt-net.jp / orcahand.com / aspirerobotics.com.au（出卡用了前 5 等）；ownership 0/10（Tavily 额度用尽+keyless exa 失败）；deep_probe 14 域拿 7 邮箱；email_hunt 0/20；infer-dm 2（rt-net 手工纠错改 sales@/shop@，orcahand remove-this 还原 sales/info/support/talent@）；verify 16（safe 具名 1 / role 4 / catch_all 7 / invalid 0 / unknown-recheck 4）；Reoon daily 35→23（instant 197 未动）；毛坯 6 / 待验 0；候选库 1599
12-23 08:15 开发信  QA 10/10 通过，正文两两最高相似度 35.6%；10/10 推草稿箱（终端 6 mfr_pragmatic + 渠道 4 channel）；自审回写 3 家（Sheen 人形实为 AgiBot X1 经销/集成、Fingertech Viper 舵机与自有 FH-5515MG/FT-25KG-9V、Hobbyteam 公司名 Es→Hobbyteam + Traxxas 西国独家分销）；草稿箱校验 10 主题各 1 封
12-23 下午班  harvest_tavily 前 2 次新域 6+5、第 3 次三把 key 432 自动停采（queue pending 2 全 channel）；快筛 16 通过 5 全渠道/判死 11（含 leggedrobotics 整机授权分销红线复核）；验证 15 家耗 16 条（safe 2 / role 8 / catch_all 5 + upgrade 1 safe，key1 20→4、instant 197 未动）；深背调 A 档 1 Aspire Robotics / B 档 14；收工成品 22 终端 / 55 渠道、待验 0 / 毛坯 0 / catch_all 候补 20；16:00 只读库候选 1610、queue pending 14（活水批次 1/2 terminal 12 + channel 2）
12-23 v3.4.1工作台  A 线 fe8c029 + c41c14d：living_water evaluate/promote 原子复查与去重口径、tree-graph 沙盒父子索引、_sheet_rows qa_warnings 透传标黄、reply_sync mailbox_moved/auto_ack 迁移闭环（工单回执正则 + mark_auto_ack + 旧箱迁移反馈）、touch2 未忽略 mailbox_moved 永久锁、ai_draft 空公司回退 Hi team,；test_invariants 411 / workbench 651
12-23 v4.0-Shadow P1  A 线 dc74feb（living_water 引号成对安全剥除 + workbench/shadow_db.py 7 兼容表/tree_nodes·intel_signals·shadow_jobs + shadow_leads.db 36 基线节点 + get_main_ro_conn 只读 + 4 汲取函数，workbench 651 条）+ B 线 9d7a24c（harvest_tavily 新增 --db / --exclude-db（只读 URI 合并 candidates+leads root_domain 去重，主库零写入）/ --batch-id（仅消费目标批次已审批 pending）；enrich_candidates/classify/deep_probe/email_hunt 全部 --db 隔离读写（含 run_infer_dm db_path）；verify_api 新增 --db / --reserve-daily 底仓熔断（effective_budget）/ --daily-only 与 --allow-instant 互斥硬锁；[32] +8 → 411 条 ✅）
12-23 v4.0-Shadow P2  A 线 526c764：新增 workbench/shadow_trees.py（动态森林/3 模板 competitor·policy_expo·spec/建树·语义分支·promote·prune·权重，全部 BEGIN IMMEDIATE 校验 slug）；影子活水 3 模式 fission / new_branch / new_tree（并行活跃沙盒 ≤2、跨库去重主库+影子 query_queue、避坑合并主库 0 产出 + 影子 pruned/stopped、Prompt 不强行引号绑死 servo motor/actuator + 商业实体锚点 + FEETECH/军用无人机红线）；原子落库/审批/止损(prune_node)/转正自动把节点与树干 sandbox→active；14 条 /api/shadow/* 路由全部自动 init_shadow_db 且不调用 daily_card/outreach_push/邮件；日志独立 _shadow_activity.jsonl；[M22] +14 → workbench 665 条；生产 leads.db/_activity.jsonl 指纹零改动
12-23 v4.0-Shadow P3  A 线 2839a51：workbench/shadow_trees.py 支持 3–4 层递归 sub_branch（industry/animatronics/de-sfx → .../sound）与按 parent_id 递归 build_forest，保留 direct_metrics + aggregate_metrics/metrics_with_children/funnel_with_children 并向父枝/trunk 递归汇总；新增 prune_type=pruned_query（仅词法避坑、不封杀赛道，可换词路重试）/ pruned_niche（赛道证伪避坑）；evaluate_batch 输出 lone_star_buds（单条 query 命中存活终端/有效邮箱）；新增 graft_bud（孤星芽嫁接 sandbox + 原赢家种子）、wake_node（休眠枝唤醒）；新增 tools/intel_radar.py（断货/政策供应链/行业展会/旧树赢家 4 路信号、Tavily ≤4、按 url 或 source_type+title 去重、dry-run 不写库、propose_from_signal 支持 new_tree/new_branch/wake_dormant 仅落 proposed+pending_approval）；新增 workbench/shadow_worker.py（独立 .shadow_worker.lock 串行消费 shadow_jobs：run_batch 5 步强制 --db shadow/--exclude-db/--batch-id + DeepSeek 背调 ≤15 + evaluate；verify_surplus 15:00–23:30 门禁 + 日额 ≤10 熔断 + --daily-only --reserve-daily 10 --budget 12；radar_scan；每日 15:30 / 周一·四 10:30 幂等入队）；app.py 新增 /api/shadow/{trees graft,wake,radar signals/scan/propose,jobs,status,verify-surplus,batches run} 并支持 approve run_now、prune_type；tools/workbench.py 新增 --no-shadow-worker；[M23] +20 → workbench 685 条；未 push、未重启 8787
12-23 P3 审查修复  A 线 186365b：OCR 分 4 组审查 14 条（无 P0）全部处理——P1 7 条（_forest_trunk main_baseline/node_count 递归含子枝、radar/scan dry_run 字符串布尔、graft source_query_id 非整数 400、run_once 早退连接关闭、new_branch 回退 slug 按 signal_id 唯一、外部情报进 Prompt 清洗+<untrusted_reference> 边界、已 proposed 信号 409 守卫前置到 LLM 之前 + intel_signals 状态更新与批次/node/query 同一事务 before_commit 不吞异常）；P2 6 条（删 by_id 死代码、去不可达 else、孤儿按 trunk 身份分别合成、runner None/returncode=None 判 -1、Tavily/主库只读异常写 warnings 数组并标 degraded、run_radar_scan 保留 llm_fn 签名补注释）；[M23] 增 12 条回归 → workbench 697/0、invariants 411 ✅、health ✅；生产 leads.db/_activity.jsonl/_shadow_activity.jsonl 指纹零改动
12-23 v4.0-Shadow P4  A 线 37bbd51：新增 workbench/shadow_cards.py（shadow_promotions 晋升追踪表；list_shadow_cards 只读模拟卡池：基础背调完成过滤、verify_status 有效优先→score 降序、主库 candidates/leads 只读比对 already_in_main/promoted、树谱血缘/桶位/f_*/联系人/公开邮箱/Reoon 验活字段；promote_shadow_card_to_main 唯一受控回流：API 层 confirm===true、影子候选/root_domain/f_what/f_hook/f_pain/禁区地区/飞特红线/敏感军用无人机硬门禁、file_lock+BEGIN IMMEDIATE 二次查重 candidates+leads 主域重复 409、白名单字段写主库固定 source=shadow_promoted/handle=shadow:domain/status=enriched/delivered_on+sent_on=NULL、同步 candidate_nodes、写入 shadow_promotions 与独立 _shadow_activity.jsonl；app.py 新增 GET /api/shadow/cards、POST /api/shadow/cards/{id}/promote、GET /api/shadow/activity；index.html 新增顶部「影子实验室（Shadow）」独立视图 + 4 大功能区（实时状态栏/动态森林与活水控制台/外部情报雷达/虚拟模拟卡池）；[M24] 22 条 → workbench 720/0；invariants 411 ✅、health ✅、node --check 0；8787 11:39 重启（PID 38288）；未 push
12-24 P4 审查修复  A 线 dbd4f79：OCR 分 3 组审查 4 文件 11 条（无 P0；test_workbench.py 被默认排除）→ P1 2 条：红线门禁扫描扩展至 f_pain/f_caution/f_supplier/f_timing/summary/bio/title、按钮失败外层 catch 恢复；P2 8 条：否定句窗口 40 字符+子句边界+不代理/do not 等词、删除 _is_verified 死代码、list_shadow_cards SQL 下推 LIMIT/verify_status 排序/promoted EXISTS+只查返回行关联、shadowNodeHtml/walk 递归深度防护、diagnostic_codes 数组防护、batch-approve/batch-promote 二次确认、activity 双形状兼容；confirm 参数加在函数签名一条按 Phase4 规格保留（API 层强制）；[M24] +2 条回归 → workbench 722/0；生产指纹零改动
12-24 Shadow UI 可视化  A 线 1e5cdb5：动态森林改 SVG 左→右递归树谱（root→trunk→branch/sub_branch/leaf，滚轮缩放/拖空白平移/点击节点右侧精简详情与操作），新增节点拖拽（连线实时重绘、重置节点布局、拖空白仍平移）；提议表单/批次详情/卡池完整字段收进折叠区精简字段；状态/模式/层级/桶位/验活/任务/信号/剪枝类型与 f_what/f_hook/f_pain 等字段统一展示「英文（中文）」；[M24-UI] 静态断言 + 修正 query_queue pending fixture → workbench 723/0；浏览器实测节点拖拽与连线更新；改 static/index.html + test_workbench.py（2 files +581/−144）；已提交；未 push
12-24 Shadow DeepSeek Search 兜底  A 线 4c902e8：新增 workbench/shadow_websearch.py（复用 harvest_tavily 取词/主域归一/过滤/写库口径，只 import 不改 B 线；搜索改走工作台同源 DeepSeek API `POST /v1/tools/search`，用 llm_client.get_config() 的 DEEPSEEK_API_KEY / LLM_BASE_URL，返回结构 title/url/snippet/summary；不依赖 Hermes web_search 工具——首版误接 Hermes web_search_tool(keyless exa rescue)，按用户指正改回 DeepSeek API）；worker harvest_tavily 返回 rc=3（Tavily 432）时自动调用 `shadow_websearch.py --db shadow --exclude-db main --batch-id N`，成功继续 enrich/classify/deep_probe/email_hunt，失败或兜底失败回写批次 status=failed（不再卡 running）；failed 批次允许重新审批重试；查询词已消费完（pending=0）重试时跳过 harvest_tavily 从 enrich 继续；enrich_candidates 超时放宽 1800s；M25 9 条回归 → workbench 733/0；实测 _deepseek_search 0.58s/5 条、临时影子库 CLI 5 新域名，批次 1/2 重跑完成 evaluated（影子候选 57 家）；commit 4c902e8；未 push
12-24 总控驾驶舱 UI  A 线 4c902e8：最新动态懒加载（首屏不请求；卡片进入视口或点「加载最近动态（20 条）」才加载，/api/activity 新增 offset 分页，每页 20 条 + 加载更多/滚动自动加载）；最新 3 日报告修复：后端归一化 \r\r\n 双换行 + 前端兼容表格行间空行，解析 separator 对齐列（`---:`→右对齐 md-right），根因修复前 105 个单行表 → 8 张完整表；报告 `##` 章节拆为 `<details class="md-sec">` 默认收起（实测 8 章节：采集/分流/邮箱漏斗/验证流水/四b Hunter/硬剔原因/结论/销售反馈），click summary 展开；余额 `_read_balance` 跳过 NA 采样点，今日图表用实时 quota 覆盖（daily/instant），刷新按钮 loading「刷新中…」+ 摘要显示今日实时值；M26 8 条回归 + 后补 2 条审查修复断言 → workbench 743/0；浏览器实测 0→20→40 条、8 章节默认 open=0、首表 18 行右对齐；未 push
12-24 晚间代码审查修复  A 线 c82832f：`ocr review -c 4c902e8` 分 3 组（Python 兜底/Worker、API/树、前端）共 13 条（0 P0 / 4 P1 / 9 P2）全部修复——P1：_read_balance 缺 key3 的旧 5 列格式按 0 保留、动态翻页失败保留已加载列表+重试按钮、滚动监听加 activityCardInView 防隐藏页触发、state.activity.failed 防失败后滚动重试风暴；P2：shadow_websearch 删未用 os、重试循环去不可达 raise、日志 % 与 or 优先级；worker 统计/失败回写 sqlite 异常写日志；app 删 _to_float 死代码；额度副标题 q.ok=false 显示查询失败/今日沿用历史值；报告空行过滤保留相邻两表边界；测试 743/0、invariants 411 ✅、health ✅、node --check 0；8787 重启 PID 38812
12-24 雷达 DeepSeek Search 兜底  A 线 47bb84c：tools/intel_radar.py 接入工作台同源 DeepSeek Search 兜底（复用 workbench.shadow_websearch._deepseek_search → POST {LLM_BASE_URL}/v1/tools/search；Tavily 全部 Key 432/失败或未配置 Key 自动降级；保留 MAX_TAVILY_CALLS=4 与 dry_run 只读；返回 search_fallback_calls；warnings 透出降级）；实测 dry-run（21:04）4 次 432 → 4 次 fallback 自动抓回 policy 8 + expo 8，`leads.db`/`shadow_leads.db` sha256 零变动；[M27] 5 条回归 → workbench 748/0；commit 47bb84c；B 线 tools/mode.json、test_invariants.py 未动
12-24 深夜 Phase 4.2 Autopilot 全自动闭环  A 线 596e8cc：新增 shadow_settings（autopilot_enabled=false / max_auto_batches_per_day=2 / max_auto_queries_per_day=8 / auto_prune_zero_live=true）；定时窗口补跑（verify 15:30–23:00、雷达 10:30 后每日一次/可配工作日，同日幂等）；Worker 轮询与任务收尾自动接力（全部 actor=autopilot，只写影子库）：radar 信号 Top1 优先 stock_out>policy/expo>winner_review → 自动起草 proposed（≤4 词，new_tree 撞已有树干自动降级 new_branch）→ 自动审批入队 run_batch（日预算/沙盒≤2 熔断）→ 评估后窗口内自动 verify_surplus（--daily-only --reserve-daily 10 --budget 12）/ 自动批次 queries_done≥3 且 live_terminal=0 自动 stop+pruned_query 写避坑词；影子质量门禁过滤同行/门户/空壳（thelewansoul/yfrobot/sinoedtech/robotspoint/ces2026 等），被拦项不计 live_terminal 且不进默认模拟卡池；evaluate_batch 绿灯收紧为 live_terminal≥2 + with_email≥1 + verified_ok≥1，否则 awaiting_verify；工作台顶部加 Autopilot 开关/今日配额进度/立即巡检并自动种树（一次性 1批/4词，不改长期开关）；POST/GET /api/shadow/autopilot + POST /api/shadow/autopilot/run；[M28] 14 条（窗口补跑/预算熔断/全链/0存活止损/噪音过滤/绿灯门槛/主库副本零改动）→ workbench 767/0；实测 21:20–22:14 第一轮：job #11 radar 新增 16 信号 → 自动起草+审批 batch4 LW-20261224-04（4 词）→ job #12 enrich 1800s 超时 failed（放宽 3600s）→ job #13 重试 done evaluate live=0 → autopilot 自动 stopped+pruned_query；22:36 开关启用后自动生成/批准 batch5 LW-20261224-05（policy_expo/eu-robotics-adoption）job #14 running；commit 596e8cc；job #9 僵尸 running 留待下一轮启动清理
12-24 B线全库搜索兜底  新增 tools/web_search_client.py：Tavily Key 池优先（401/403/429/432/433/异常/无 Key）自动降级 DeepSeek Search（POST /v1/tools/search，count 1–50、need_content=False、408/429/5xx 最多重试 3 次，归一化 title/url/content + backend）；harvest_tavily 加 --no-fallback，兜底落 source=websearch、双源失败保持原提示 return rc=3；email_hunt tv_rot 走兜底 + registry 无 Key 放行 + infer_dm_one 子页 /staff /contact /contact-us /people + hunt 新闻稿/展会词；ownership_check 跳过受限 Hunter + tavily 兜底 + 启动仅双源都缺才退；harvest_pdf 接入兜底；hunter.py/company_info.py 遇 429 restricted_account 立即熔断；[33] 4 条 → test_invariants 415 ✅；A/B 组实测完成（A 组公开邮箱/负责人、B 组 upgrade 池 0 候选、Reoon 未耗）
12-24 晚 usage_log 日账修复  verify_api.verify() 写入 usage_log 显式生成本地 ts/day（兼容 4 列老测试表，PRAGMA table_info 动态判断）；主库回填 94 条 UTC 错位流水（备份 leads-before-usage-log-dayfix.db），错位 94→0，day=12-24 13→45（含晚间 1 条）；[34] 新增显式本地 day/ts 断言 → test_invariants 416 ✅；health_check ✅；commit a46309e（verify_api.py + test_invariants.py）
12-24 B线收口提交  1a4fe79：tools/web_search_client.py + 6 个 tools/*.py + test_invariants.py（8 files +366/−69）；test_invariants [32] 捕获 run_infer_dm 无 Key 输出并断言 no_key_msg（隔离本地 .env），全量 416 ✅ / 0 ❌；A 组公开信息回填主库 4 家（#22 主邮箱 antoniositongli@norirobotics.com + Antonio Sitong Li / Founder / CTO，替换原 info@ 记录；#1020 Tom McKay / Founder；#466 Pavan Ponnaganti / Founder & CEO；#790 note 记录 jane@/sean@ 暂不换主邮箱；备份 leads-before-public-contacts-20261224-2240.db）；早班 b23aa7028c58 / 下午班 97c0d3eaa287 prompt 已暂停 hunter.py + company_info.py
12-24 深夜主库补水  query_queue 纯数据 INSERT OR IGNORE 12 条 manual/approved/terminal（kit-shop 4 / ptz 3 / hands-grippers 3 / specialty-motion 2，ids 270–281，created_on=2026-12-24）；备份 leads-before-term-queries-1224.db；pending 0→12、total 151→163；未跑 harvest_tavily、Reoon 日额未耗（daily=58/instant=197）
12-25 上午代码审查修复 11 条  A 线 4224a73：OCR 3 组 8 文件 12 条（0 P0 / 3 P1 / 9 P2），按拍板修 11 条（P2-8 fetch_lim 分批取暂缓）；P1 slug 只允许 ASCII（中文标题不再触发 bad_slug）、门户词根拆「域名全量 + 标题内容站词」（Steve Jobs Robotics / ABC Financial 不误杀、automation-list / robottoday 仍拦）、Autopilot GET 失败保留旧开关状态；P2 evaluate_batch 异常记 verify_skipped_evaluate、shadow_settings 拒 None/非整数 float/布尔整型、噪音域名单清理、门户正则单次绑定、FEETECH 红线优先、JS job_queued 重复键清理；[M29] 8 条 → workbench 775/0；py_compile/node --check/diff --check 0；8787 重启 PID 35476；commit 4224a73；未 push
12-25 上午 B 线 enrich 提速  5359436：`tools/enrich_candidates.py` 单次请求超时 10s；首页非 HTTP 网络级失败（DNS/连接/超时/SSL）立即熔断（`站点不可达`，不再拖满 11 页）；HTTPError(403/404 等) 保留继续子页；域名级并发 `workers=5`（ThreadPoolExecutor，SQLite 单行短事务只在主线程），`--workers 1` 串行退化；`tools/test_invariants.py` 补并发/串行/熔断断言 → 420 ✅；commit 5359436（仅 B 线 2 文件）
12-25 reply_sync v2 智能意图分级  A 线 f0decee：migrate_reply_sync 幂等补 6 列（intent_label/action_required/ai_summary/ticket_id/parent_reply_id/revisit_after；仅 v2 缺列先备份 before-reply-v2）；`_find_sent_draft_by_mids` 第 3 级反查 reply_events.message_id、ticket_id 30 天反查、`_strip_subject_prefix` 剥工单外壳；`_extract_fresh_body` 截断工单分隔线/On wrote/Original Message/连续头块/>引用/平台页脚，`_AUTO_ACK_RE` 去平台名只扫主题+fresh_body；同线程 auto_ack 在新真人回复落库同事务 ignored=1 + parent_reply_id；规则直判 4 类系统 + 极简退订 0 Token，其余 DeepSeek 分类（清洗包 `<untrusted_reference>`，11 业务+3 system=14 枚举，action_required + soft_decline revisit_after 60–90 天，异常/非法枚举平滑降级）；API `GET /api/replies` 四组/stats/排序，`confirm` hard/soft 默认 result + [intent] 前缀 + payload.result 覆盖 + `action=unsubscribe` 原子写 unsubscribe_blacklist + feedback(退订) + Touch2 立拦；前端四组标签+全部(9)历史渲染+意图/动作/AI 摘要/工单后续/回访日/退订并拉黑按钮；[M30] 23 条 → workbench 798/0；py_compile/node --check/diff --check 0；生产迁移备份 leads-20261225-121041-811654-before-reply-v2.db（9 行保留）；8787 重启 PID 36084；浏览器实测 4 组 + 历史 9 条正常；commit f0decee；未 push
12-25 销售反馈客户对话 M5  A 线 d27c6c2：新增 `workbench/customer_chat.py`；`GET /api/feedback` 增 `date` 出卡日期与 `q` 搜索；`customer_outbound_emails` + `reply_event_bodies` 幂等迁移（先备份 before-customer-chat）；点击客户抽屉看全部邮件（首封/Touch2/来信原文从 IMAP readonly BODY.PEEK 首拉缓存/工作台回复）+ 背调 + 反馈历史；DeepSeek `POST .../ai-reply`（清洗包 `<untrusted_reference>`）；`POST .../mail-reply` 人工 confirm=true 单封 SMTP 发送（已知收件人+退订黑名单+client_token 幂等，自动 In-Reply-To + References 线程头；SMTP 成功但归档失败仍落盘 archive_ok=0 并在前端告警，不回滚）；`reply_sync` 可按 customer_outbound_emails.message_id 挂回客户；`touch2` 新增 `customer_outbound:manual_reply` 免打扰锁；[M5] 34 条 → workbench 838/0；生产迁移备份 leads-20261225-151254-428914-before-customer-chat.db（+ archive_ok 补列备份 leads-20261225-153040-678689-before-customer-chat-archive-ok.db）；真实 SMTP 自测发给自己 INBOX/Sent 均确认；8787 PID 54168；commit d27c6c2 + 审计收口 66a76fc
12-25 ai_draft 3项防呆 M32  A 线 c99517f：`_build_user_prompt` force_team 时公司名按词边界含 team → `Hi <Company>,`（RC Team Modelisme 不再拼 team team）；SYSTEM_PROMPT 新增防水统一口径（waterproof 单词 / 仅在 SKU 明确 ip_rating 时原样使用 / 禁编造 IP65-68 / 不与 sealed 混用 / 非防水禁写）与规则 16 禁止脑补上下文外作品/项目/案例名；allowed_skus 软透传 ip_rating（缺字段安全降级）+ waterproof 归一布尔；M32 6 条 → 833/0；commit c99517f
12-25 A线审计收口  A 线 66a76fc：`customer_chat` 发送支持 In-Reply-To + References 完整线程链；归档失败落盘 archive_ok=0 并前端警告（不回滚、不重复发）；`touch2` 兼容 customer_outbound_emails 免打扰锁；树谱测试在临时库固化 lab-automation 夹具并确认生产仅因 2 条 pending 词 active（非误激活）；workbench 838/0；8787 PID 54168
12-25 reply_sync v2.1 意向精准度  A 线 f38a7dc：`_extract_fresh_body` 顶部 reply-above 分隔线仅删分隔行保留后文；LLM 降级/非法枚举统一回落 `unclassified`（待核实/normal）不再虚标 positive；主题+正文 `_MOVED_RE` 前置 `contact_invalid`；换邮箱不机械判 referral，DeepSeek 4 组边界反例 + 前 1500 字正文；`POST /api/replies/reclassify`（reply_id / scope=empty|all，优先缓存/IMAP BODY.PEEK，event_type 仅升级 mailbox_moved，不改 confirmed/ignored）+ `PATCH /api/replies/{id}/intent`；生产 9 条回填 Sculptdecor positive / Wheelspin hard_decline / Ottodiy contact_invalid（stats 4/3/4，备份 before-reply-reclassify）；[M33] 19 条 → workbench 857/0；commit f38a7dc
12-25 企邮外部手动往来 + 历史回溯  A 线 19c2761：`customer_outbound_emails` 补 `source` 列（workbench_chat / imap_sent，备份 before-outbound-source）；`customer_chat.sync_manual_sent` 只读扫 `\Sent` BODY.PEEK，严格按 message_id 去重，To/Cc 命中已知邮箱或 In-Reply-To/References 命中既有邮件即入库；接入自动链 `sync_sent → sync_manual_sent → sync_replies`；`reply_sync._find_sent_draft_by_from` 扩展 reply_events.from_email / customer_outbound_emails.recipient_email；`POST /api/feedback/customers/{id}/sync-history` 默认 60 天忽略游标，聊天抽屉新增「🔄 同步历史邮件」按钮；#863 Tronbots 补 4 封企邮手动回复（时间线 6 封），二次同步 0 新增；[M34] 13 条 → workbench 870/0；commit 19c2761
12-25 聊天抽屉折叠历史引用 + 展示清洗  A 线 4febe34：`_split_body_and_quote` 拆本封正文/历史引用（阿里企邮 ---------- + 发件人头块、Original Message、On...wrote/中文写道、尾部 > 引用块；顶部分隔线不切空），`_clean_display_text` 折叠重复尖括号 URL/@url/mailto；对话消息附 `body_main/body_quoted` 不改库内原文，AI 上下文优先 body_main；前端默认只渲染 body_main，底部「⋯ 展开历史引用 / 收起历史引用」浅灰缩进折叠；#863 12-24 手动回复主文 876 字付款链接仅 1 次、引用 1045 字折叠；[M35] 6 条 → workbench 876/0；commit 4febe34
12-25 代码审查 15 条修复  A 线 d6cf250：P1 3 / P2 12 全修——reply-above 分隔线上方任意非空正文即截断（含 Yes/OK 短回复）、手动回复 Cc 命中存实际命中收件人、`_classify` 返回 6 元组保留 `ticket_id` sender_changed、`reclassify` 加 `_REPLY_SYNC_MUTEX` + `.reply_sync_cron.lock` 并自动补 `reply_event_bodies`、重复 `message_id` 在拉全文/LLM 前去重、`reply_event_bodies` 按 id IN 过滤、schema 迁移异常记 warning、前端意图 key 派生与历史同步 finally；[M36] 9 条 → workbench 885/0；commit d6cf250
12-25 反馈商机 5 字段 + 回信公司级统计  A 线 5b1643e：`feedback` 幂等补 `opp_stage/opp_need/next_action/next_follow_on/loss_reason`（旧表先备份 `before-feedback-opp`，旧行空串）；POST 校验枚举/日期、支持不传 result 保存进展；GET 取最近非空 opp_stage + `opp_stage` 筛选 + `opp_stats` 按 candidate_id/root_domain 去重；`/api/replies` 新增 `pending_manual/companies_with_events/human_reply_companies/demand_companies/demand_company_names`（9 条脱敏回放：8 / 4 / 3，Tronbots / Animalmakers / Sculptdecor；unclassified 不增需求；system_noise 全事件口径）；反馈列表与抽屉顶部商机编辑条，暂缓/关闭才显示流失原因；[M37] 9 条 → workbench 894/0；commit 5b1643e
12-25 B线4封草稿精修+质量固化  0d8bc33：4 封终版已覆推 Drafts（#713 Nori 改 Hi Antonio；#712 VariZoom orders→Hi VariZoom team + 新主题 Actuator check for VariZoom heads；#701 Taylor RC 新主题 Throttle servos for Taylor RC 1/5 + 改切 1/5 油门/刹车位；#719 RC Team 去 team 重复；qa_check 0 错，备份 leads-before-4draft-refine-1225.db；JSON/客户卡同步），Taylor RC 按新规则软预警 1/5 尺度（非拦截）。代码固化：ROLE_LOCAL/GENERIC_LOCAL/status_map 补 orders/compras/customercare/customer.service/shop/store/help/reception/frontdesk/export 等；_sku_summary 增 ip_rating/waterproof_wording；qa_check 拦未标明 IP 等级却写 IP65/67/68/IPX*；qa_warnings 加 1/5 steering 小舵机预警 + f_caution 无刷/步进/液压无 conditions/转介预警；enrich_candidates/email_hunt 过滤 first.last/john.doe 等占位 local 及 .commost/.comresponse/.en 等脏 TLD；[36] 11 条 → 431 ✅；commit 0d8bc33
12-25 库存口径统一+交接库存预警  3908366：daily_card.eligible_inventory（复用 select/select_channel_main/select_catch_all_terminal+usable+risk_guard，排除 delivered_on）与 simulate_delivery_days（card 配额推演 full_days/non_anim_gap_5d）；plan.build_plan 第③行展示 非特效终端/特效终端/渠道/通配候补 + 按当前配额满额可出 N 天（连出 5 批缺非特效终端 M 家）；report_3d 拆历史累计产出（history_carded/history_sent）与当前实际可出卡存量；当前主库（min_score=0）：非特效终端 2 / 特效终端 33 / 渠道 68｜通配候补 45（终端 22/渠道 23），满额 2 天（5 批缺非特效 3 家），历史累计产出 139 / 已发送 107；query_queue 清 4 条废词（360/361 animatronics、364/365 lab-automation→skipped，备份 leads-before-queue-clean-1225.db，pending 10）；今早 12 条非特效词（270–281）79 域（候选 1709–1787）转化 0 家可出卡新非特效终端（76 hard_reject + 1 unknown rejected + 1 channel D-edition + 1 terminal Lucen parked_qdd）；[37] 9 条 → 440 ✅；health_check ✅；commit+push 3908366
12-25 V4.3 B线第一枪  d8dd9a6：P1 daily_card simulate_actual_batches/compare_delivery_simulation（真实选卡无写入连续取样对账；差异标估算）+ plan.delivery_forecast（保持一致时估算、不自动阻止补货）；P2 verify_api.gap_verify_plan/format_gap_hint/recent_no_gain_rounds + verify_api --gap-suggest（observe 只读，缺口/优先候选/停止原因 budget_unavailable、quota_unreadable、two_rounds_no_gain、inventory_sufficient、no_qualified_candidates；不送验、不动 instant、不猜邮、不输出 --budget 0）；S2 harvest_tavily/enrich_candidates/classify/deep_probe/email_hunt 新增 --query-ids/--only-ids/--batch-id/--query-ids/--run-id/--strict-scope/--usage-json 范围参数（默认关闭、空集绝不回退全库、fill_cc_tld/分类/补邮/写回按候选 ID 二次约束）；B04 请求发出前计数（search/page/fallback）可在失败时记账；B06 空路径/主影同路径拒绝执行零联网；[38] 23 条 → test_invariants 463 ✅；health_check ✅；commit+push d8dd9a6（仅 9 个 B 线工具文件）
12-26 A线S4试跑收口 8e7601e：基于 run #1（LW-20261226-03）修 shadow_websearch（仅海外提示 + .cn/国内B2B/中文信号硬过滤、过滤统计不占首轮抽样、主域剥离 m./www./B2B 前缀）、shadow_boost（has_form 仅 enrich/deep_probe；screened 仅 enrich+classify；样本不足落 insufficient/insufficient_screened 不误红；证据补 candidate_status/bucket/location/reject_reason）、shadow_trees 评估口径与 index.html「最近加速会话」+「加速证据」弹窗（55 控件保持）；批次 #10 重评 red→insufficient（Q4/N27/S7/R0）；1024 断言；8787 重启 PID 23824，开关 boost=true/compare=false，未开 S5。
12-26 A线N3/N4审查修复 53936e4：空 opp payload 拒绝（非空字段才通过）；部分更新保留旧字段（app._latest_opp_maps 按候选/公司合并 + customer_chat.load_conversation 逐字段取最近非空）；删 OPP_LOSS_STAGES / 重复 opp_stats；task_center 缺失时间不匹配历史报告（unknown/evidence_missing）+ overlap 不依赖行序 + 删不可达分支；test_task_center 8/8、test_review_a_fixes 3/3；C01 断言同步 B 线满额 2→1 天，workbench 1026/0。
12-26 工作台UI改造完成 b0fc602：影子加速证据/最近会话入口、已联系客户商机进展卡片独立展开编辑、审稿区可达性与今日概览/数据报告口径收口；仅 index.html + test_workbench.py；55 静态控件与旧版回退保留；最终 workbench 1026/0。
12-26 A线run#2收口 5bd861c：deep_probe 选池仅非 rejected/parked_qdd/hard_reject 且无公开邮箱；单步≤2域游标分批（deep_probe_done_ids）；超时/非0非限流按真实 usage 或预留页数保守结算 spent、summary/deep_probe_partial_timeout、继续 email_hunt→backfill→finalize 不误标 failed；backfill 跳过 rejected/parked/hard_reject 并优先 new+unknown；run #2 unknown=40 人工核销 spent（保留40计费，备份+审计 boost_usage_manual_settle，今日 unknown=0）；test_workbench 1028/0（+2）。
12-26 模拟卡背调待补 + 批次#11背调 2d83377：shadow_cards 放宽可见性（已抽样 sample_rank>0 / 公开邮箱 / bucket=terminal，fetched=1 非拒）并返回 backfill_pending；缺 f_* 卡片展示「背调待补」角标但晋升硬门禁保留；批次#11 sampled_ids [315,316,324,325,332,333,335] 对 332 experienceuk.org / 333 simtec.de / 335 xdinos.com 受限 _shadow_backfill 3/3 补齐 f_what/f_hook/f_pain（备份+审计 batch11_manual_backfill，3 次模型调用）；未补齐的 315/316/324 可见且 backfill_pending=true / promotable=false；test_workbench 1029/0；8787 PID 59936。
12-26 日更早班+下午班实盘  早班（07:00，周六跳过第5层深背调/出卡）：health_check ✅；harvest_tavily --term10 --chan2 新域 80（队列 pending 0，seed_queue --reset 属危险未动）；enrich 49 / 非公司 1 / 不可达 10；classify --write 36；终筛 70 家判死 59、terminal 通过 6（beatty-robotics / heathcote-electronics / blocksignalling / firma-staerz / fichtelbahn / micronradiocontrol）；unknown→terminal 6/channel 5/判死33；渠道队列空，unknown 快筛出 5 渠道；deep_probe 25 域 0 邮 1 表单；email_hunt 20 域 2 邮 + infer-dm 3/20 + 公开检索补 4；ownership 1/10；verify 14 家耗 14 条 → Reoon daily 40→26；未出卡（周末规则），成品 114 + catch_all 候补 29。下午班（13:00）：health_check ✅；plan 毛坯3/待验0/成品 2T·33动画·68C｜通配45，Reoon daily=26；补词 24 条（ids 426–449），harvest 新域 74（队列余 pending 14 留 12-27 07:00）；enrich 52 / classify 13 / 快筛 66 → 通过 18（terminal 9：peco-uk.com、tams-online.de、decoderwerk.com、aero-naut.de、scaleart.de、composite-rc-gliders.com、glider-it.com、robbe.com、skyformstudio.com；channel 9）；deep_probe 0 邮；email_hunt 2/20 域；verify 15 家通过 14（daily 26→11）；--upgrade-role 4 家 safe 具名替换（peco/tams/aero-naut/composite）→ daily 0；未碰 instant(197)/hunter/company_info；收工 非特效终端 8 / 特效 33 / 渠道 69｜通配候补 47（满额 5 天缺口 0）、成品 121（terminal 47/channel 74）；未出卡/未写草稿/未推 Drafts；文档已 append 9.88。
12-26 B线N1/N2审查修复 780b820：tools/* 9 文件修复 25 条（1 P0 + 10 P1 + 14 P2）——harvest usage-json 与 db/默认库/exclude 同文件拒绝（保留 SQLite）+ 写失败 stderr + on_request 签名；四工具 _resolve_scope_ids 仅吞缺表缺列/非法 --only-ids 拒绝/范围异常非零退出；daily_card simulate 常规非特效先于特效 + 5 天缺口 catch_all 终端优先（fixture 满额 2→1 批、缺 3 不变；A 线 C01 旧断言待同步）；enrich fill_cc_tld scope+domains 交集+www归一；verify_api mode 告警/删 key_count/max_domains 0与负校验/recent_no_gain 告警；plan 缺口异常告警+eligible_inventory 单次扫描；同源补齐四工具同文件守卫/stderr/签名；[39] 17 条 → test_invariants **480 ✅**；health_check ✅；workbench/test_workbench.py 1025/1（仅 C01 待同步）；commit 780b820。
12-25 H1只读任务中心数据层  bfc820b：新增 workbench/task_center.py（UnknownTaskError / list_tasks / list_runs）：仅 6 个尖兵任务 ID 白名单；scheduled_instant UTC→上海 +08:00；缺失 started_at 不借 last_run_at 不编造耗时；业务状态 completed/skipped/partial/failed/unknown（复盘跳过/孤立标记、巡检 3/5、采样 NA/缺行；12-23 区间重叠只告警 run_overlap）；delivery_outcome 独立；ticker_last_success 心跳独立判读（stale/unknown）；jobs.json 半写回退进程内快照按 resolved hermes_root 隔离（不落盘缓存）；executions.db URI mode=ro + PRAGMA query_only=ON + 1s 超时，缺库/缺列降级 history_unavailable；summary 全本地模板，不透传 prompt/命令/密钥/邮箱/原始错误；新增 workbench/test_task_center.py（标准库 unittest + 临时目录 + 固定时钟，H1-01..H1-05 共 6 tests OK；零副作用/脱敏断言）；未改既有文件、未碰 app.py/index.html/test_workbench.py/tools/* 及 Hermes 任务；commit+push bfc820b（仅 2 个新文件）
12-25 工作台 UI v1.2 视觉重做  A 线（commit cf227d3）：按 v1.2 原型（sha256 c2ccde1b…）重建 8 个页面——全局浅色壳/侧栏与大标题页头；今日概览 4 彩色图标指标卡 + 优先处理分段列表 + 3:2 近期报告/验证额度（真实 overview/replies/drafts/followups 数据，不造假趋势）；客户线索原型列表行 + 客户档案抽屉；邮件审稿 revshell 左队列 + 右客户上下文/型号胶囊/5 检查胶囊/三列配置/主题正文/操作条；客户回信「回信收件箱 / 已联系客户」+ 一客户一商机卡与横向 5 项编辑（M37 商机/回信统计分开）；获客树主库两层业务节点（虚拟汇总→主干→方向）、默认只展开选中主干、方向单列扇出、节点索引/详情；影子实验室 4 额度卡→影子树（左活水来源、按 parent_id 递归 01–04、默认仅展开选中路径、三层/四层切换）→底部四入口（试验批次/模拟卡/情报雷达/任务日志）+ 运行设置抽屉；数据报告三卡片与设置四组；保留 `index.v1.html` 旧版回退与 `?ui=legacy`；77 API / 55 静态控件 + `t2-skip-reason` / M36/M37 不变；基线脚本 PASS、全量 **919 通过 / 0 失败**、无后端/DB/tools 改动
12-25 A 线 V4.3 v1.1 第一波  commits 3d161f9 + 24b13d0：S0 只读诊断+备份 shadow DB（20261225-232956-before-s0-cleanup，integrity ok/18 jobs）→ 清理僵尸任务 #9（failed/stale_orphaned_running，批 3 stopped 未动不重跑，审计 job_reconciled）；P1 api_overview 传 inventory_pools（生产 非特效 2 / 特效 33 / 渠道 68 / 通配 45，满额 2 天 / 缺 3 家，保留旧 pools 字段 + 增 inventory/delivery_simulation）；S1-A read_winner_candidates 需求优先（M37 最新非空 opp_stage、terminal/channel_parked 各保席位、关闭/暂缓/拒绝/禁区/hard_reject 排除、降级告警）+ shadow_trees/intel_radar 投影透传号/摘要（雷达单条 ≤12 键）；S1-B 影子全路径去 Reoon + exploration_v2 五档判定（E01–E16 16/16、绿灯不依赖 verified_ok、未完成不剪枝、渠道独立判定） + 晋升清空验活标识/仅表单 form_only + 前端最小接线（动态 contact_kind、移除手动抽验/Reoon 余量）；workbench **948 通过 / 0 失败**；`核对基线.py` PASS（77 API + 55 静态控件 + `t2-skip-reason`）；8787 重启（当前监听 PID 51128）
12-25 A 线 V4.3 第二波 2A  commit 199f337：H1 只读任务中心接线——GET /api/tasks（服务端注入 Hermes 根/项目根/上海时区；6 项尖兵任务 + 2 内置服务 reply_auto_sync/shadow_worker 只读投影，未初始化影子库不建库/不查余额）、GET /api/tasks/{task_id}/runs（limit 1–50/offset≥0，404/422，脱敏字段）；设置页只读任务中心两栏（Hermes 6 项 + 内置服务 2 项，行字段任务名/执行器/计划/最近执行区间/调度状态/业务结果/通知结果/下次执行，展开历史/分页/刷新，无调度操作按钮）；workbench **979 通过 / 0 失败**；核对基线旧脚本仅因 API 77→79 差异失败（按增量核对，不删路由）。
12-25/26 A 线 V4.3 第二波 2B  commit fd76e0a：S2 websearch 支持 --query-ids/--only-query-ids/显式空集/--strict-scope/--usage-json 请求发出前原子记账/B06 空路径与同路径守卫/主库查重失败立即暂停；S3 单批 trial 引擎（4 张 boost 表 + shadow_jobs.job_key + 活动会话部分唯一索引 + 建表前自动备份；单 Worker boost_step 微批 harvest→enrich→classify→deep_probe→email_hunt→backfill→finalize；首轮每词≤2 新主域、整批≤8 家快筛；预算/时限/停止/恢复/心跳/unknown 计费；5 条 /api/shadow/boost/* 路由）；S4 加速跑入口/三步抽屉/进度卡；默认 shadow_boost_enabled=false / shadow_compare_enabled=false，对照 S5/渠道/Reoon/Hunter 锁定；workbench **1016 通过 / 0 失败**（2A +31、2B +37）；API 84、55 静态控件 + t2-skip-reason 基线保持；8787 重启 PID 20388。
12-25 B线Nori邮箱收尾  #22 Nori Robotics：verified_email 由 info@ 同步为 antoniositongli@norirobotics.com（emails 早已同步；verify_status 保持 catch_all，verify_note 追加 [public_personal_override 2026-12-25]；备份 leads-before-nori-email-sync-1225.db）；核查 12-25 草稿 #713 sent_at/sent_message_id 空、candidate sent_on 空、Sent 无 Nori 记录 → 未发送；Drafts 找到旧 uid14 info@ 草稿，追加新草稿 antoniositongli@norirobotics.com 后删除旧稿并 EXPUNGE，回读仅剩 1 封个人邮；outreach_drafts #713 recipient_email + imap_pushed_on 14:08:08 + status=pushed 更新（备份 leads-before-nori-draft-repush-1225.db）；_outreach_drafts/todo_20261225.json 与客户卡「首封开发信」邮箱/质检状态同步（xlsx 备份 in backups）
12-25 早班+下午班实盘  早班出卡 9 家（终端 5：Varizoom/P1、Nori/P1 catch_all、Millennium-fx/P3、Plastikart/P3、Creatime/P3；渠道 4：Modellbau-berlinski/Flashrc/Rcteam/Schiffsmodelle-shop；客户卡-2026-12-25.xlsx）；开发信 9/9 过质检推 Drafts（Nori 后续改个人邮覆推）。下午班：health_check ✅、plan 毛坯1/待验0/成品39T+48C；harvest 24 新词（kit-shop/companion/ptz/specialty-motion/hands-grippers/animatronics/bionics/lab-automation）→ 新域 60 入库、队列剩 pending 14；enrich 60 → 可达32/不可达28；classify --write 17；快筛57 通过4（terminal artec-kk/koibot，channel d-edition/tomson）/判死52/暂存 pal-robotics/unknown→terminal 2、unknown→channel 1、location 补4；email_hunt 18 域有邮（清 3 示例占位）、infer-dm 0/8；verify 19 家耗23（daily 60→37 key1 0/key2 17/key3 20；通过18：safe3/role11/catch_all4；instant 197 未动）；upgrade-role 2 家命中1（koibot 4 邮全 invalid→替换0，标 [upgrade]）；A档 4 家深挖（Artec ✅、KOIBOT ✅、Nissin/J.MORITA 气动判死）；B档13+历史15渠道补 hook；收工成品 114（terminal41/channel73）+ catch_all 候补29、待验0/毛坯0、只缺深背调2家（sklep.mechatronik.pl/hobbysta.pl）；红线未出卡/未写草稿/未调 hunter/company_info、未碰 instant
12-23 v3.4.1收口  联合审查 P1-7（extract_registry_emails 改严格同域/合法子域/root_domain 相等，拒公共后缀父域污染）/ P2-11（Excel qa_status 保留具体错配短语）/ P2-12（BRAND_SUBDOMAIN_PREFIXES 补 www2/www3/it/jp）/ P2-13（merge_infer_targets 为 registry 预留配额+交替合并，防 regular≥limit 饿死）/ P2-14（github_dm 空 bucket 直接返回）；mailbox_redirect 全链路最高优先插队（enrich/company_info/deep_probe/email_hunt/verify_api/daily_card，SQL 动态兼容旧库无 source 列）；[31] +6 → 403 条 ✅
12-23 v3.4提质  salutation_mode/known_dm_name（通用箱 team 不直呼原联系人）；专业终端默认 SKU 提档 DS-S020→DS-S015M→DS-S014M；qa_warnings 错配自述软提醒 + Excel 标黄（不改 qa_check 签名）；doms.clean_brand_name + 存量 44 行脏名清洗（Docs→Phospho 等，backup leads-20261223-100958-831088-before-v34-nameclean.db）；email_hunt 新增 registry 旁证 hunt_registry_emails（source_proof=app_store_registry）+ github_dm 放宽到 contact_url/f_what/bio 链接；[30] +6 → 397 条 ✅
12-23 活水v3.3  dafb020：新建 living_water_batches / living_water_events（不可变节点级审计）并给 query_queue 补 batch_id / origin / approval_status（默认 manual / approved），迁移前备份 before-living-water；新增 tools/living_water.py（fission/sandbox 受控补词硬上限 6 条 · 沙盒硬锚点 + 排除词 · 精确+高相似去重 · stopped/零产出避坑注入 · 并行 sandbox≤2 409）；新词一律 pending_approval，人工 approve/改词/删词/止损/转正；evaluate_batch 6 段漏斗 + 5 类诊断（too_broad_zero_live / form_heavy_no_email / duplicate_overlap / stop_recommended / healthy_ready_promote）；7 条 /api/living-water/* API；/api/tree-graph 填充节点 living_water 并把新沙盒节点挂 parent 树干（待审批琥珀虚线 / sandbox 琥珀实线 / stopped 灰）；活水控制台抽屉 + 节点溯源结构化血缘 + 线索抽屉真实 query_id/LW- 批次号；Touch 2 补 ignored=0 过滤 + 欧洲职能前缀同步（含 objednavky）；workbench 582 条（提交时）
12-23 v3.4工作台  011a35b：ai_draft.SYSTEM_PROMPT 固化 3 条硬规（强制 4 段式：P1 破冰禁 I'm Suzhi Ou / P2 身份+dispatch within 7 days / P3 型号对位 / P4 单句 ? CTA；反跨产品嫁接参数与 f_caution 含 非自研/仅经销 禁写成自研；salutation_mode=team 或 recipient_name 空强制 Hi <Company> team,）；prompt payload 增 salutation{force_team,required_greeting} + candidate.non_self_developed；qa/ai-rewrite 响应透传 outreach_push.qa_warnings（getattr 软兼容，缺失/异常 → []）；审稿台 QA 状态区新增琥珀色「人工复核提示（N）」胶囊 + #qa-warnings 明细（不阻断保存）；[M17] 回归；workbench 596 条（B 线 9bc2126 已合入 qa_warnings，实测真实存在+模拟缺失两态）
12-23 Ilorobot刷新  09:23 备份 _archive/_outreach_todo_20261223.json.bak → 重跑 outreach_route --date 2026-12-23（exit 0，10/0）：仅 Ilorobot 白名单 DS-S014M/DS-S015M/DS-S020 → DS-S006L/DS-S006M/DS-R047A，其余 9 家不变；09:41 Ilorobot 草稿重写重推 DS-R047A|$3.48（subject 11g 7.4V micro servo for ilo accessories），DB #672 imap_pushed_on 09:41:57，drafts JSON/客户卡同步
12-22 早班    harvest_tavily +80 新域名（队列剩 38；Tavily 用尽后 web_search 接力）；enrich 93；classify --write 7；快筛通过 4（terminal forgemotionlabs / channel 3）/ 判死 72；渠道固定名额 3 通过 1 剔；ownership 0/10（网络失败）；email_hunt 3 域命中 + forgemotionlabs info@；verify 4（role 2 / catch_all 2，耗 6 条，daily 51→45）；apply_daily_fill 4；候选库 1275；成品 65（terminal 20 / channel 45）
自动化     cron 7:00 出卡（宁缺毋滥；开工先跑 plan.py，按 mode.json/水位/实时额度执行）→ 独立 cron 8:15（ac4229ead977）二阶段：outreach_route（产出 allowed_skus / sku_source_ok / needs_referral_cta）→ 写信（优先用 allowed_skus.price_tag；needs_referral_cta=true 必用转介问句；自述统一 I'm Suzhi Ou at / Suzhi Ou here at；主题 5–7 词 + 2 专属特征）→ 反向挑刺自审（改事实必须同步回写 leads.db + 客户卡 Sheet1，列清单）→ outreach_push（代码硬门禁：SO-101 12V/TTL、CEO/pr 禁推型号、转介 CTA、自述语病 + hook≤3/单 SKU≤4）推 suzhi@robotreal.cn 草稿箱；Prompt 3993 字；13:00 班 A/B 分档背调 + 有 Reoon 盈余时跑 email_hunt --upgrade-role + verify_api --upgrade-role
下午班     13:00「下午加工蓄水班」（97c0d3eaa287, agent）：先跑 plan.py → enrich → 快筛（3 条一票否决）→ deep_probe --write / email_hunt / --infer-dm → verify_api（按实时额度循环到 ≤ target_remaining）→ 有盈余则 email_hunt --upgrade-role + verify_api --upgrade-role → 深背调 A/B 分档（A 档 5–6 家真深挖）；给次日 07:00 攒成品库存（默认不跑 harvest_tavily）
日更链路   体检 → 采集 → 快筛 → 归属 → 公司信息 → 挖邮箱 → 决策人 → 验证 → 深背调 → 出卡
三棵树     候选库 1599 家（status：rejected 1240 / enriched 130 / channel_parked 116 / delivered 78 / parked_qdd 24 / new 11；bucket：hard_reject 562 / unknown 485 / terminal 308 / channel_parked 244）；12-23 新增域名 176；pending 6（terminal 0 / channel 6）
库存       12-23 实际出卡 10 家（终端 6 + 渠道 4），开发信 10 封已推草稿箱（Ilorobot 09:41 覆推修正为 DS-R047A|$3.48）；成品现货 18 终端 / 47 渠道；待验池 0 / 毛坯池 6 / catch_all 候补 20；12-23 新增域名 176
额度       Reoon 3 把 key（key1/key2/key3，**共 60 条/天**；⚠ 纯后台 cron 不触发免费额度重置，**每天 09:00 前人工用无痕/两套浏览器各点开刷新一次**是解锁 40/60 条的唯一前提）：12-17 晚 key1 0 / key2 0 / key3 0（全天 60 条免费额度用完，其中晚间续跑约 36 条：38 家细筛 + 顺延渠道 + Kamami）；instant 5 / 95 / 100 未动（key3 20 条专门撬高价值终端具名决策人，Step B 无样本可试最多 3 种格式）；12-22 早班收工 key1 5/2、key2 20/95、key3 20/100（daily/instant）；12-23 早班收工 key1 0/2、key2 3/95、key3 20/100（daily 23 / instant 197，早班耗 12 条）；09:55 plan 实测 daily 40 / instant 197；balance_log.sh 已补 key3 列；**Hunter 两把 key 均 restricted_account（companies/find 429）** → company_info 暂停；Tavily 3 把 key 轮换
唯一断点   销售反馈没给公司名 → 算不出「哪条枝产出」，暂时不能按来源剪枝
```

下面是 2026-12-08 的历史基线，留着做对比：

```
优先级    P1 3 家 ｜ P2 3 家 ｜ P3 4 家 ｜ P4 9 家
体检      达标 14 家 ｜ 受限 5 家（结构性限制，照常交付）｜ 待补 0 家
联系人    58 人 ｜ 有邮箱 47 个 ｜ 已验证可送达 29 个
现有供应商 19 家里 **16 家查到了具体供应商**（初期几乎全是「未公开」）
方法库    33 章 / 69 条（发现30 补全15 判断12 验证6 反馈6）
```

我们**不发信、不写开发信**——只交付"邮箱 + 客户背景 + 痛点 + 切入点"，
销售拿去联系。所以我们的 KPI 是**有效线索率**，不是成单。

尚未闭合的前置项：
- **付款条件**（预付比例 / 能否给账期）—— 领导未定，卡住所有报价
- 技术对位表（我们型号 ↔ 客户现用规格）—— 待做
- 采购量 / 采购周期 —— 欧洲数据源拿不到，**靠销售问**
- ~~现用供应商~~ → **已解决**：19 家里 16 家拿到具体供应商（BOM 反查 + 货架扫描）

## 目录

```
00-方案\
  01-公司认知基线.md              ★★★ 我们是谁/卖什么/USP/红线 —— 唯一权威，冲突以此为准
  00-获客方案-可行性分析-v1.md         商业模式、渠道成本、漏斗
  02-汇报版-获客方案.md                给领导讲逻辑
  03-开发信-三套.md                    四类客户 × 模板（当前不发信，留档）
  04-执行版-渠道与规划.md              五渠道、90 天排期
  05-画册结构-三层.md
  06-客户类型与开发方法矩阵.md    ★★   打法矩阵 v2（五层：自研判断→类型→规模→痛点→交付）
  07-开会待确认清单.md                 三个卡点（认证已关闭）
  08-定位确认-提交领导.md              给领导确认定位用
  09-背调六维-能查的与只能问的.md  ★    哪些维度挖得到、哪些只能问、要不要买数据
  10-方法与渠道手册.md           ★★   33 章 / 69 条方法（发现30 补全15 判断12 验证6 反馈6）
  v4_0_shadow.md                       v4.0-Shadow 双轨实时获客与动态种树执行计划（Phase 1–4 + UI 可视化/拖拽 + DeepSeek Search 兜底 + 雷达兜底 + Phase 4.2 Autopilot/质量门禁，A/B 线交接用）
  尖兵V4.3-H1双线派工单.md              H1 只读任务中心 A/B 线分工与 v1 接口约定
  尖兵V4.3-H1任务盘点复核与只读接入.md    H1 六任务证据判读 + H1-01..05 验收口径
  *.pdf                                汇报版 / 执行版 / 定位确认

01-市场情报\
  手册.md                        ★    W1 市场优先级已定，W2/W3/W4 部分填充
  数据源实测清单.md                    哪些渠道能用、哪些被墙
  raw\  analysis\                      原始快照 + 加工结果

02-线索\
  线索台账.xlsx                  ★    唯一主表（23 列 / 11 组下拉 / 5 个 sheet）
  客户卡-v24.xlsx               ★    第一批交付（19 家 / 13 列，已发销售，不再改动）
  交销售-客户卡-第二批-*.xlsx    ★    第二批（按批导出，文件名带日期）
  线索台账.xlsx                       旧台账，保留作历史，不再手工维护
  背调-德国第一批-6家.md
  背调-P1P2-全维-Robitronic-Graupner.md
  背调-第二批全维-NEURA-MYBOTSHOP-GenRobots-Humanoid.md
  海关数据查询清单.md
  raw\  归档\

03-邮件\          发信模板（当前不发信，空）
04-竞品\          竞品观察.xlsx
05-复盘\          ★ 2026-11-25-第一批线索结构复盘.md（含 CH-A3 受阻记录）
```

## 打法速查（完整版见 06-矩阵 v2）

```
(1) 他会不会买？   → SIC 代码 / 整机价格 / 融资规模 / 官网措辞
                     越有钱越自研，越穷越外购。我们打的是「融 100 万–1000 万美元、正在出货」这段
(2) 他是谁？       → A 终端(主力) / B 分销(填货架) / C 小分销 / D RC(备用) / E 竞品(不做)
(3) 他多大？       → <10 找创始人(2-4周) / 10-50 找技术负责人 / 50+ 走采购流程(2-4月)
(4) 第一句说什么？ → 采购窗口讲时机 / 品类缺口讲空档 / 供应商单一讲第二源 / 毛利被压算账
(5) 交付给谁？     → 销售。我们只对线索质量负责，不对成单负责
```

## 线索台账结构（23 列，改前先读）

```
lead_id | company | domain | country | industry | role | priority | pain_tag | value_pref
| doc_status | source | first_touch_date | owner | contact_name | contact_email
| email_status | stage | handoff_date | next_action | next_date | fail_reason | notes
| company_size
```

**前 11 列是分类维度，可以直接做统计；后面是流水。**

## 对口口径：双关并列（技术准入关 + 商业合规红线，2026-12-17 校准）

**不按「教育 / 玩具 / 工业」这类行业标签一棍子打死**。按 `ds-servo-site/data/products.json`（242 SKU / 21 系列）反推产品谱系：
- 产品范围：PWM 132 / TTL 59 / RS485 29 / CAN 7 / 控板 1；扭矩 0.35–1000 kgf·cm（中位 22）；重量 2.2g–1050g；首档 USD $2.1–$1423（中位 $30）；定制：线长 / 输出轴 / 齿轮 / 防水 / 高低温 / 协议 / logo / 包装

**两道关都过才算对口（并列，不叫「唯一准入」）**：

1. **技术准入关**：有可查证据表明对方**自研整机 / 套件配套 / 零配件分销会采购舵机**（非轮驱、非纯软件、非压电/直驱/AC 伺服）
   - 证据：官网产品页、BOM、招聘、新闻、datasheet 里的 servo / 舵机 / 关节 / 总线舵机
   - 轮驱小车（如 Ozobot）、纯软件 / 课程、压电 / 直驱力矩 / 工业 AC 伺服 → 不算
2. **商业与合规红线（原有全部保留，硬踢）**：整机授权分销（Maverickdrone、RoboStore 等）、同行 / 竞品、飞特 FEETECH 欧洲代理、ITAR / 军警 / 防务、中 / 伊 / 朝 / 俄

**产品线 → 对应客户**（07:00 / 13:00 快筛 Prompt 同步此表）：

| 产品线 | 对应客户 |
|---|---|
| PWM 微型/标准（S/H/F/M/FT 走量款） | RC 车/航模/船模品牌与渠道、STEAM 积木套件（E 系列）、桌面/AI 陪伴机器人（S009K/R047 微舵）、创客套件 |
| TTL / CAN / RS485 总线（ST/SCF/HD/HL/SM/R/W） | 机器人关节、机械臂、四足/人形、仿生展具、AGV/物流、工业检测、摄影云台、水下 ROV |
| W/B 大扭矩、IPX7、-40℃ | 无人机舵面、工业自动化、水下机器人、户外/冷链 |
| 起落架/舵面（H016/H020A/U006） | 航模 / 无人机 |
| 贴牌 + 线长/轴/齿轮/防水定制 | 有量产 / OEM 需求的品牌与集成商 |

- **暂不主动开发**：智能马桶 / 智能门锁这类**超低价大厂智能家居**（2026-12-17 拍板）
- **不放宽 `classify.py`**：机械初筛继续严挡硬噪音；技术准入关在 07:00 / 13:00 快筛 Prompt 里判，不给 classify 加「确认不用舵机才判死」的宽松规则
- **报价带随客户**：走量模型店推 ≤$15 的 S/H/F 系 PWM 款；机器人/工业推 TTL/RS485/CAN 总线款；大扭矩/防水推 W/B 系 → 写进 8:15 的 SKU 对位关

**数据清洗 / 硬拦截（2026-12-17 落库）**：
- **国家名归一化**：`tools/country_norm.py`（`normalize_country`）—— company_info / apply_daily_fill 写 location 时统一成中文标准国名；库内历史 50 条已洗齐（USA→美国、Shenzhen, China→中国、台湾→中国台湾…）
- **硬拦截（classify.py 自动踢）**：location / 域名后缀 / 正文命中**中国（含港澳台同行）、伊朗、朝鲜、俄罗斯**，或判为 hard_reject 的 → `--write` 时强制同步 `status='rejected'`（不留漏网行）；**印度不硬封**，印度低价零售/军工国企在快筛阶段剔，优质硬件终端照常保留、验活队列排欧美日澳之后
- **`parked_qdd` 隔离区**（#35 OpenARM、#150 Eyoubot「待关节电机/达妙上线」）：status=`parked_qdd`，不参与 classify 硬拦截、不进 verify / daily_card
- **verify_api 验前硬门禁**（2026-12-18 代码固化）：只验 `bucket IN (terminal, channel_parked)`、location 非空且非硬拦截国、status 非 rejected/parked_qdd；区域排序 欧美日澳英加瑞 > 其余 > 印度；选邮分层：`HARD_DROP`（press/media/pr/hr/careers/jobs/noreply/processing/legal/privacy）一律丢，`SOFT_DROP`（support/marketing/formazione/formation/formacion/training/buchhaltung/facturation/...）有更好地址时剔除、唯一时保留供转介；**先过合法 local 语法**（拒绝 `-smith@`）；`rank_emails(addrs, named=())` 优先级：`0 named/合法点或下划线个人邮 → 1 BUYER_FUNC → 2 sales/info/contact → 3 未知纯字母 → 4 SOFT_DROP`；**每家只验最优 1 邮**（第 1 个 invalid 才顺延第 2 个），phase_b 盲猜默认关闭（仅 `--guess`）；`status_map` 的 `safe/valid` 对 ROLE_LOCALS（含外语部门词）→ role
- **本轮清理**：#396 Cubemars / #397 Siggear / #443 ACEBOTT / #450 WowRobo / #71 SunFounder / #316 Pishrobot / #314 Zbotic / #445 Robocraze / #164 Ozobot / #145 Maverickdrone → rejected；#410 Kunkune → channel_parked

## 五条硬规矩

### 1. 三列联动，缺一不发信

| 列 | 决定什么 |
|---|---|
| `role`（品牌方/分销商/整机厂/零售电商/方案商） | **卖什么** |
| `pain_tag`（毛利被压/供应商单一/品类缺口/库存资金/认证合规/采购窗口） | **第一句说什么** |
| `value_pref`（成本型/技术型/交付型/合规型/关系型） | **用什么证明** |

`pain_tag = 暂无` 或 `doc_status = 未做` → 不进交付队列。

### 2. 背调未完成不交付

| doc_status | 能做什么 |
|---|---|
| 未做 | 不交付 |
| 基础（身份 + 需求 + 价值偏好） | 可交付，但只能给通用背景 |
| 全维（6 维度） | 可给完整客户卡 |

### 3. `source` 只能是渠道名，且必须来自「获客渠道」表

| 概念 | 例子 | 进不进 `source` |
|---|---|---|
| 发现渠道 | 行业品牌搜索、竞品分销页、融资新闻、展会名录 | 进 |
| **补全方法** | Impressum 提取、企业登记核查、**Git 提交找邮箱**、产品目录分析 | **不进** |

加新渠道的顺序：**先在「获客渠道」表加一行 → 再改 `source` 下拉**。

### 4. 三条存储纪律

1. **原始快照永不覆盖**——带日期的独立文件
2. **新增列只往后加**——不改列名、不删列
3. **不删除，只归档**——成交/失败移到归档目录

### 5. 枚举全部走下拉，自由文本只放 notes

`industry` / `role` / `priority` / `pain_tag` / `value_pref` / `doc_status` / `source` /
`email_status` / `stage` / `fail_reason` / `company_size` —— 11 组下拉。

**没挖到的标「未知」，不要编。** 编出来的采购量会导致报错价、备错货。

## 批次准入线：什么样的批才准交销售

**标准只管三件事：每条线索够不够格、这批够不够销售跑一轮、客户值不值得开发。**
**不规定整机厂 / 分销商的比例**——类型只决定「要补到哪一层细节」：
整机厂要三段岗位化破冰句，分销商单段即可（他们的 `sales@` 就是入口）。
一条背调扎实、邮箱可发、切入点具体的分销商，和一条同样扎实的整机厂价值一样。

| # | 指标 | 准入线 | 为什么 |
|---|---|---|---|
| 1 | 家数 | **≥ 15** | 少于 15 家，销售一轮就发完，反馈样本不够判断方法对错 |
| 2 | **每条都有可发邮箱** | **100%** | 没有地址的线索对销售等于零 |
| 3 | **有具名收件人的公司** | **≥ 5 家** | 知道这封邮件写给谁。注意：SMTP「验没验过」受对方邮件设施限制（欧洲分销商 10/10 拦探测），不能当质量指标 |
| 4 | 查到具体供应商 | **≥ 60%** | 「现有供应商」是最强的破冰素材，查不到就写不出有信息量的第一段 |
| 5 | **每条都有切入点** | **100%** | 破冰句是交付物的核心价值，没有它卡片就退化成名单 |
| 6 | 整机厂/品牌的三段破冰句 | **100%**（分销商单段即可） | 整机厂内部有分工，不按岗位写就等于找错人 |
| 7 | **官网有公开产品目录/报价** | **≥ 80%** | 「真在做生意」的硬证据。**不用员工数当代理**——它惩罚小而真实的公司，且规模数据拿不到可信来源 |

```bash
python tools/batch_audit.py 第二批     # 不达标返回退出码 1，可当门禁
```

**校准记录**：第一批（已交付）**7/7 达标**；第二批目前 **4/7**（缺家数、缺验证邮箱、缺中大型公司）。

## 批次制：每批独立成卡，已交付的版本不再动

客户卡**按批次交付**，不累加。第一批已经发给销售，第二批另起一张新卡——
把新客户塞进老卡会让销售手里的版本和我们手里的对不上。

```bash
python tools/leaddb.py export --batch 第二批 --out 02-线索/交销售-客户卡-第二批-2026-12-08.xlsx
python tools/export_final.py 第二批      # 推荐：文件名自动带日期，不会覆盖历史版本
python tools/check_handoff.py --card 02-线索/交销售-客户卡-第二批-2026-12-08.xlsx
```

- `leads.batch` 字段记批次（第一批 / 第二批 …）
- `check_handoff` **按批次比对**，不再拿全库对照——否则会把别的批次报成「缺失」
- 批次可从文件名自动识别（`第X批`），也可 `--batch 第一批` 显式指定

| 批次 | 家数 | 状态 |
|---|---:|---|
| 第一批 | 19 | 已交付销售（`客户卡-v24.xlsx`） |
| 第二批 | 6 | 待交付（`交销售-客户卡-第二批-2026-12-08.xlsx`） |

## 数据架构：SQLite 是唯一系统记录

```
02-线索/leads.db        ★ 客户的唯一系统记录（SQLite）
04-报告/                三日复盘报告（report_3d 自动生成，每 3 天）
   ├ leads          线索主表（含 stage / completeness / missing）
   ├ contacts       一个公司多个联系人
   ├ deliveries     交付记录（谁、哪天、哪一版）
   └ search_log     查过但没入库/不符合的（防重复搜索）
      视图：v_ready（可交付）/ v_gaps（待补）

02-线索/线索台账.xlsx    旧的台账（保留作历史，不再手工维护）
02-线索/交销售-客户卡-*.xlsx   交付物，从数据库生成
```

> ⚠ **CRM 单一事实源（2026-12-16 晚定）**：所有活跃交付、去重、KPI 与回复归因一律以 **`candidates` + `outreach_drafts`** 为唯一主账；上面列的旧 `leads` / `deliveries`（含 `contacts` / `search_log` / `v_ready` / `v_gaps`）**封存为历史只读表**，不再维护、不混算。

### 三张「设计好但没跑」的表，现已真实接入（2026-12-09）

| 表 | 原来 | 现在 | 怎么自动写 |
|---|---|---|---|
| `deliveries` | **0 行** | 11 行 | `export_final.py` 导出即写交付快照（批次/日期/文件名），成为防重发的底线 |
| `search_log` | **0 行** | 13 行 | 荷兰/捷克信号扫描排除的 10 家 + 待定 3 家已入库，下次不会重复踩 |
| `feedback` | 0 行 | 0 行 | ⏳ **等销售真实数据**，不伪造。表结构与 `feedback.py` 已就绪 |

**为什么强调这个**：表结构建好但一行不写，等于没有这套机制。
「防止重复搜索」和「防止重复交付」过去全靠人眼，现在才是真的自动。

### 为什么不用 xlsx 当数据库

| 需求 | xlsx | SQLite |
|---|---|---|
| 防止重复搜索同一家 | ❌ 靠人眼 | ✅ `search_log` 留痕 + `check` |
| 防止重复交给销售 | ❌ 无记录 | ✅ `deliveries` 表 |
| 缺的资料后续补 | ❌ 没有待补队列 | ✅ `missing` 字段 + `v_gaps` |
| 同一公司多个联系人 | ❌ 挤在一格 | ✅ `contacts` 表 |
| 去重 | ❌ | ✅ `domain` 唯一约束 |

### 完整工作流

```bash
# 1. 查重（写库前必跑）
python tools/leaddb.py check --domain example.com

# 2. 入库（资料不全也能存，但 stage=draft，不进交付池）
python tools/leaddb.py add --company "X Robotics" --domain x.com --country 德国 \
       --contact-email info@x.com --background "做什么" --pain-tag 品类缺口 ...

# 3. 补资料
python tools/leaddb.py gaps                    # 看谁缺什么

# 4. 出客户卡（从数据库生成，不要手改卡）
python tools/leaddb.py export --out 02-线索/交销售-客户卡-v5.xlsx

# 5. 复核（必跑）
python tools/check_handoff.py --card 02-线索/交销售-客户卡-v5.xlsx

# 6. 交付后记一笔（防止重复交付）
python tools/leaddb.py deliver --id 26 27 --to 销售A --version v5

# 7. 查过但不符合的，也要记（否则下次又会去搜）
python tools/leaddb.py log --company "某公司" --domain x.com --outcome rejected --reason "不是目标客户"
```

### 交付门槛（硬规则）

按完整度评分，**< 85 或必填项缺失 → stage=draft → 不进客户卡**：

```
必填：company / domain / country / background / pain_tag / contact_email / existing_supplier
加分：contact_name（10 分）

company 10 · domain 10 · country 10 · background 20 · pain_tag 10
contact_email 20 · contact_name 10 · existing_supplier 10
```

> **`existing_supplier` 必须显式写**：要么写供应商名字，要么写「未公开（已检索）」。
> **不许空着**——空着等于没人查过，写"未公开"才说明查过了。

### 网站年龄与活跃度（archive.org 时光机）

```bash
python tools/wayback_audit.py     # 19 家一次跑完，写进 leads.web_*
```

用 CDX API 一次拿三样：**首档**（网站上线时间）、**末档**（是否停更）、**月档数**（活跃度）。
结果并进客户卡的「这家公司是做什么的」列末尾：

```
【网站】首档 2013-09｜末档 2026-10｜139 个月档｜活跃
```

**末档比首档有用**：最后快照距今 >12 个月 = 网站停更 = 大概率公司也停了（配合 V-4 全域 550 判死）。

⚠️ **首档不等于公司成立时间**——域名可能被前主人用过（`feather.dev` 首档 2021，公司 2025 才成立）。

⚠️ **必须先确认 `domain` 字段填的是主站不是邮箱域**。踩过：Wandercraft 填了
`wandercraft.health`（邮件域），显示"停更 17 个月、归档稀疏"，差点误判一家 D+ 轮公司要死——
实际主站是 `wandercraft.eu`，139 个月档一直活跃。**一个字段填错会误杀好客户。**

### 交付标准：整机厂和分销商分别卡

`python tools/qa_audit.py` 一键体检。**两种客户类型标准不同**，别用一把尺子：

| 类型 | 必须满足 |
|---|---|
| **整机厂 / 品牌** | 可发邮箱 + 痛点 + **具名决策人** + **个人邮箱** + **岗位化切入点（三段）** |
| **分销商 / 零售** | 可发邮箱 + 痛点 + 切入点（单段即可，**不要求具名**——他们的 sales@ 就是入口） |

结果分三档：

- **达标** — 直接交付
- **受限** — 只差「通配域验不出个人邮箱」或「对方服务器拒我们探测」这类**结构性限制**，改不了，照常交付（卡里带说明）
- **待补** — 痛点/切入点/背景空白，**不许交付**

⚠️ 曾经有 7 家 P4 的切入点写着「（背调未找到明确痛点，建议先问需求再推）」——
这种半成品交给销售等于让他自己从零开始，已全部重写。

### 邮箱验证：三个必须做对的细节

**① 判 catch-all 必须用随机串做对照**

```python
rnd = "".join(random.choices(string.ascii_lowercase + string.digits, k=14)) + f"@{domain}"
RCPT(rnd) == 250  → 真 catch-all，真名结果全部作废
RCPT(rnd) == 550  → 不是 catch-all，真名的 250 就是真存在
```

只用真名测出 250 就判 catch-all 是不严谨的——也可能是那个名字真的存在。

**② 信封发件域必须是我们自己真实拥有的域名**

踩过：拿 `bianjie-robotics.com` 当 `MAIL FROM`——那是我们不控制的域名，
对方做 sender 校验会直接拒。换成 `robotreal.cn`（SPF 已配）后，Tribotix 立刻通了。

**③ 结论：三个"被拒"里有一个是误判**

| 域名 | 误判 | 真相 | 处置 |
|---|---|---|---|
| tribotix.com | blocked | **RCPT 250 Accepted**（服务器对连续连接会静默丢弃，需间隔重试） | 改判 valid |
| mgsl.in | blocked | 仍 554——Zoho 按**我方 IP 信誉**拦，换发件域/HELO 都无效 | 销售用自己邮箱发 |
| idminer.com.tw | blocked | **无 MX 记录**，A 记录直连也无 banner | 改走网站表单 |

> ⚠️ 撤回一条旧结论：曾怀疑 Clash TUN 劫持 25 端口导致验证结果不可信。
> 实测 `1.1.1.1:25` 连接被拒、`203.0.113.7:25` 连上但无 SMTP banner →
> **25 端口没有被劫持，验证结果可信。**

**④ 每次换工具/改探测逻辑后，先拿一个「已知答案」的地址校准**

用一个自己的真实邮箱 + 一个编造的地址各打一发：

```
真实地址 → 应为 250
编造地址 → 应为 550
```

两者都对，工具才算可信。**这一步救过一次大错**：曾把「参数含 @ 就当完整地址」的 bug
（`info@` → `RCPT TO:<info@>` / `info@@域名`）当成「对方按 IP 拦我们」，
据此写了一整章错误结论、还改了批次标准。校准一次就暴露了。

**判据**：`501 malformed` = 我报文写错了；`550 spam / Access denied` = 对方不让我进。
两者意义完全不同。

### 现有供应商怎么查（这轮最大的升级）

初期 19 家里几乎全是「未公开（已检索）」，现在 **16 家查到了具体供应商**。两条路：

**整机厂 → 查公开文档里的 BOM**

按命中率排：官方文档站 > Datasheet PDF > 用户手册/IFU > GitHub/CAD。

```
Pollen   Orbita 3D = Maxon ECXT22L + GPX22C(1:28)，EtherCAT/FOC
         Orbita 2D = Maxon EC45 Flat + GPX32UP
         夹爪      = ROBOTIS DYNAMIXEL XM430-W210-R   ← 只有这块是我们的生态位
Feather  臂 = EZMotion + CAN（SDK 文档里写了驱动协议）
         手 = RealHand O6，6 关节，CAN 仲裁 ID 0x27/0x28，带温度/电流/故障码遥测
```

**核心洞察：不找"需要舵机的关节"，找"已经用了舵机的部位"。**
一家公司关节用 Maxon + EtherCAT，说明供应商已锁死、我们撬不动；
但同一台机器的夹爪用 DYNAMIXEL，说明他们**接受在低成本部位用舵机**——那才是切入点。

**分销商 → 抓货架全量**

他们不造机器人，BOM 法不适用。查两件事：**品牌集中度** + **价位段覆盖**。

```
Génération Robots：Dynamixel 类目，XC430→XW540 全部 ROBOTIS，€101–€331
                 → 一家占满，€10–100 整层空缺
MYBOTSHOP：        没有舵机类目，只有 Brushless Actuator €137–€857
                 → €10–100 整层空缺
RobotSavy：        £10.69–£278，主力 £10–21
                 → 价位已覆盖，是竞品密集区，不能讲"空档"
```

⚠️ **对外报数字前必须核我们自己的数据**。写切入点时报了"批量价能压到 €10 以内"，
停下来跑了一遍站点 242 个在架型号：最低 ¥12（$1.76）、**67 款低于 €10**、中位 ¥198。
结论成立，但改成报精确数字——销售照着念也不会被问倒。

### 反馈回路：销售发完要回填

客户卡发出去之后不是结束。**退信、回复、转介绍必须回流数据库**，否则我们永远不知道自己给的对不对。

```bash
python tools/feedback.py template                    # 生成回填表（03-反馈/回填表-日期.xlsx）
python tools/feedback.py import 回填表.xlsx           # 销售填完发回，导入
python tools/feedback.py import x.xlsx --dry-run      # 只看会改什么，不落库
python tools/feedback.py report                      # 退信率 / 回复率
```

回填后数据库会发生什么：

| 销售填的 | 系统做什么 |
|---|---|
| **退信** | 该地址标 `bounce` + 计数；卡里带警告；确认失效的剔除 |
| **回复-有兴趣** | 该公司**自动升 P1**，回复要点写进「触达进展」列，下一版卡片直接可见 |
| **回复-暂不需要** | 记录原因，优先级不动 |
| **转介绍** | 新联系人入库（`source=销售转介绍`）；若这个人已存在则标记而非重复添加；公司升 P1 |
| **明确拒绝** | 该公司移出客户卡（stage=rejected） |
| **停止联系** | 该地址标 `dnc`，不再发 |

**为什么值得做**：退信是最便宜的真值标注（比 SMTP 验证还准，那是真实投递结果）；
转介绍是质量最高的线索（对方主动给的）。这两样以前全在浪费。

### 客户卡里不放电话

**销售只用邮箱开发，电话不入卡。** 数据库 `phone` 字段照常记录（内部备查、来源可溯），
但 `export` 生成的客户卡不含这一列——卡里出现电话会让销售分心去打冷电话。

### 收件人列只放「能发信的对象」

**收件人列里每一行都必须带邮箱**，没有邮箱的人一律不进这一列。

| 情况 | 写法 | 例子 |
|---|---|---|
| 公司邮箱（info@ / sales@ / hello@） | **只写邮箱** | `info@mybotshop.de` |
| 有个人邮箱 | `（职位）姓名：邮箱` | `（工程师）Fabien Danieau：fabien.danieau@pollen-robotics.com` |
| **没有邮箱的决策人** | **不进收件人列**，放「这家公司是做什么的」列末尾 | 见下 |

「这家公司是做什么的」列末尾会多一段：

```
关键人员（无公开邮箱，需 LinkedIn / 电话找）：
Nicolas Simon（联合创始人）
Matthieu Masselin（联合创始人）
Erwan Jagueneau（供应链副总裁 VP Supply Chain）
```

**为什么这么分**：收件人是「动手发信」用的，掺进没地址的人名会让销售以为漏填；
而决策人信息本身有价值（知道该找谁），放公司背景里正好——销售读完背景就知道绕开谁去找谁。

⚠️ 背景里已经写过的人不会在「关键人员」里重复列（去重过，MYBOTSHOP 的总经理撞过）。

**「关键人员」行会带领英触达路径**（销售拿不到邮箱时靠这个找人）：

```
Jens Fabrowsky（COO 首席运营官）
    领英档案：linkedin.com/in/jens-knut-fabrowsky-8b269452
David Reger（创始人 / CEO）
    领英搜索：David Reger NEURA Robotics
```

- **领英档案** = 实测进过的真实 URL
- **领英搜索** = 预置搜索链接，点开就是那个人（零风控风险，人人都有）
- ⚠️ 领英**取不到邮箱**（3 度+ 的联系方式弹窗只给档案链接），别指望用它补邮箱

`check_handoff.py` 的对应门禁：**收件人列出现没有邮箱的行 → P0 拦截**；
另外核对人名与邮箱是否对得上（含重音归一化 `Clément`↔`clement`）、
有没有把人名配给 `info@` 这类通用邮箱。

### 推断邮箱：普通域名不进卡，通配域例外（2026-11-27 定，12-04 修订）

**分两档，区别在于"发出去会不会退信"**：

| 情况 | 进不进卡 | 理由 |
|---|---|---|
| **普通域名**上格式推断、无法验证 | ❌ 不进 | 猜错会**退信**。退信多了伤发件域名信誉，以后正常邮件也进垃圾箱 |
| **通配域（catch-all）**上格式推断 | ✅ 进，但必须标 `⚠️通配域·能送达但不保证本人收` | 服务器收下所有地址，**不会退信**；风险是石沉大海，不是伤信誉 |

**有出处的地址（git 提交 / 论文通讯作者 / 官网明文）照常直接进卡。**

被剔除的地址在库里留痕（`verified='推断·不入卡'`），不是删记录——
将来有付费验证工具时可以直接捞出来批量核，核过的再进卡。

⚠️ **判断是不是通配域，必须用随机串做对照**（见下节），不能只看"真名能验通"。

### 邮箱必须说清"写给谁"

一个邮箱只对应**一个收件人**。其他人放「其他已知联系人」，不绑邮箱。

| 邮箱类型 | 含义 | 收件人怎么写 |
|---|---|---|
| **个人** | `vorname.nachname@` | 写这个人姓名，且必须与邮箱前缀对得上 |
| **职能** | `sales@` / `info@` / `press@` / `investors@` | 写「（职能邮箱：Sales）」这类说明 |
| **通用** | `hello@` / `contact@` / `admin@` | 写「（通用邮箱：无具名收件人）」 |

**为什么这么拆**：之前 5 家出现「写了 2–4 个人名但只有 1 个邮箱」，销售不知道写给谁。
现在收件人一栏只放一个明确的收件对象，其他人名挪到「其他已知联系人」当背景。

⚠️ **职能/通用邮箱命中率低**。如果行里写着「（通用邮箱）」，说明决策人还没找到，
之后用 git 提交 / 论文通讯作者 / 企业登记 等方法补个人邮箱。

### 三道闸门

```
① stage=draft（资料不全）      → 不进客户卡
② check_handoff 有 P0          → 不通过，禁止交付
③ deliver 记录交付历史         → 同一家不会被重复交付
```

## 名单质量五条标准（2026-12-09 确立）

唐先生定的职责边界：**我们只负责背调与名单，商务（报价/MOQ/打样/交期）归销售。**
所以我们的 KPI 不是家数，是这五条：

| # | 标准 | 达标判据 |
|---|---|---|
| 1 | **精准** | 能说清他在用哪套方案，具体到型号或供应商名（不能只写「他是某某的经销商」）|
| 2 | **具体** | 痛点是有出处的可验证事实，不是「可能缺」|
| 3 | **可复制** | 破冰句能直接粘进邮件第一段（实测合格长度 96–119 字）|
| 4 | **可触达** | 有能发出去的邮箱（`sales@` 也算）|
| 5 | **有时机** | 知道他现在**为什么**是时候（融资 / 招聘 / 新品 / 参展）|

```bash
python tools/quality_score.py 第二批     # 逐家打分 + 缺口排序
```

**当前实测（2026-12-09）**：

| 批次 | 1精准 | 2具体 | 3可复制 | 4可触达 | 5时机 | 五条全过 |
|---|---|---|---|---|---|---|
| **第二批（主发 11 家）** | 11/11 | 11/11 | 11/11 | 11/11 | **8/11** | **8/11** |
| 第一批 19 家（已交付） | 8/19 | 15/19 | 8/19 | 19/19 | 1/19 | 0/19 |

**第二批分区（2026-12-09）**：主发 11 家 + 「待补渠道」4 家（Lextronic / MCHobby /
Robot Italy / Watterott，全邮箱不可直发，单列一张表，**不得混进群发批次**）。

主发里 3 家「时机弱」（Robonine / BerryBase / LET，已标 `【时机弱】`）。

**红线自动检查已上线**：`check_handoff` 的 P0 会拦「上游品牌名 + 代理类用语」同时出现的
任何单元格——这条是踩出来的：8 家破冰句写了「我们代理飞特」，
违反 `01-公司认知基线 §3 红线 1`，客户会绕过我们直接找厂。

**「时机」这一维最值钱**：行业数据显示触发事件后 2 周内接触胜率高 74%、
第一个触达的销售赢率是别人的 5 倍。第二批已补上 11 家，
其中最强的是 **Robot Italy（Dynamixel 全线 Sold out）** 和
**Eckstein（正在工程化 OpenArm 套件）**——断货和打样期就是切入窗口。

## 交付前必做：跑复核脚本

**出客户卡之前必须跑，不做就是凭记性——而记性会错。**

```bash
python tools/check_handoff.py                          # 自动找最新一版客户卡
python tools/check_handoff.py --card 02-线索/交销售-客户卡-v4.xlsx
```

检查项：

| 级别 | 查什么 | 后果 |
|---|---|---|
| **P0** | 卡与台账公司不对应、邮箱格式错、邮箱重复、**背景/切入点为空**、**出现「待查/待挖/暂无」等占位词** | 不通过，禁止交付 |
| **P1** | **邮箱域名 ≠ 网站域名** | 逐条人工确认；确认后写进脚本的 `DOMAIN_EXCEPTIONS` 留痕 |
| P2 | 免费邮箱、背调未完成、规模未知、无邮箱 | 可接受，但要知道 |

**这条规则是踩出来的**：2026-11-25 第一版客户卡里有 **3 个域名填错**
（Generative Bionics 应是 gbionics.ai、Jamara 应是 jamara.com、RobotSavy 邮箱在 robosavvy.com），
而且 v4 重建时**漏了 9 家的背景文案**——后面这 10 个空字段全是脚本抓出来的，肉眼没看出来。

退出码：有 P0 返回 1，可直接挂在流程里当门禁。

## 交付物禁用占位词（2026-12-09 立规）

**「待查」在销售眼里不是"查过没查到"，是"这人还没干活"。** 一个词就能让整张卡贬值。

占位词只有两种合法终态：

| 状态 | 该写成 | 例子 |
|---|---|---|
| 查实了 | 直接写结论 | `StepperOnline（步进电机 + 驱动，官网 logo + 产品图确证）` |
| 查了没找到 | **「已查、未见」+ 说清查了哪里** | `已查、未查到明确舵机型号：官网写 500Hz CAN，GitHub SDK 写 CAN motor interface` |

**禁止出现**：待查 / 待挖 / 待补 / 暂无 / 需核实 / TODO / 待定 / TBD
**唯一允许的「未知」是规模列**——结构化字段，拿不到时「未知」本身即准确信息。

导出后必须扫一遍：

```python
PAT = ("待查","待挖","待补","暂无","待确认","需核实","TODO","待定","TBD")
for row in ws.iter_rows(min_row=5, values_only=True):
    for v in row:
        if isinstance(v, str) and any(p in v for p in PAT):
            print("命中:", v[:60])
```

**实测**：第二批曾残留 5 处，其中 Almond 的「决策人待挖」是**真忘了改**——
决策人（Saba Khalilnaji / Shawn Patel）早就在联系人表里。所以必须自动扫，靠记性必漏。

## 信息天花板：客户类型决定能挖到多少（别把它当执行问题）

| 客户类型 | 官网有什么 | 能挖到 | 拿不到 |
|---|---|---|---|
| **整机厂 / 创业公司** | Team / About / Careers | 具名决策人、岗位、个人邮箱格式 | — |
| **分销商 / 小店主** | 只有商品页 + Impressum | 法人姓名（登记系统）、职能邮箱 | **个人邮箱、团队构成、采购量** |

整机厂要融资要招人，所以公开团队；分销商靠卖货，不需要公开组织。**不是没查到，是互联网上没有。**

由此三条执行规则：

1. **分销商不追个人邮箱**——`sales@` / `info@` / `sav@`（售后）/ `ordini@`（订单）就是正确入口。
   1–2 人的小店，`info@` 直接进老板收件箱的概率**大于**你猜的三个格式。
2. **分销商的价值在「痛点 + 切入点」，不在「人」**——写清"你在卖 X 品牌、货架缺 Y 品类"比写对老板名字有用。
3. **判断一批线索的期望值，先看类型构成**。第一批大量整机厂 → 23 人有个人邮箱；
   第二批 10 家分销商 → 只有 5 人（还全是格式推断）。这是结构差异，不是质量差异。

## 免费官方登记：查「规模 + 法人姓名」速查

| 国家 | 入口 | 给什么 | 状态 |
|---|---|---|---|
| **法国** | `recherche-entreprises.api.gouv.fr/search?q=<名称或SIREN>` | `dirigeants`（姓名+职务）+ 员工区间代码 | ✅ 免费无 key |
| **比利时** | `kbopub.economie.fgov.be/kbopub/toonondernemingps.html?ondernemingsnummer=<VAT去BE去点>` | **Zaakvoerder**（董事姓名+起始日期） | ✅ 免费 |
| 德国 | northdata.de | 需付费 | ❌ 付费墙 |
| 法国 | pappers.fr | 需付费 | ❌ 付费墙 |
| 丹麦 | datacvr.virk.dk | CVR 数据 | ❌ Cloudflare |
| 丹麦 | cvrapi.dk | — | ❌ HTTP 403 |
| 意大利/波兰 | 工商登记 | — | ❌ 需付费 |

法国员工区间是**代码不是数字**：`01`=1–2 人、`11`=10–19 人、`12`=20–39 人、`22`=50–99 人。
⚠️ SAS 类型的 président **姓名可能不返回**（实测 A4 只有职务无姓名）。

**关键区分：登记给姓名，从不给邮箱。** 正确卡面形态：

```
info@company.com 【公司邮箱】
注意事项：Attn: Mr Braun（Gérant，法国 SIRENE 官方登记）
```

德国法律**不要求公开员工数**（Handelsregister 只有注册资本和法人）——所以德国公司规模标「未知」是正确做法，不是偷懒。

## 导出文件按日期命名：跨天会偷偷多一个

`export_final.py` 输出 `交销售-客户卡-<批次>-<日期>.xlsx`。晚上导出一版、第二天再导，
会生成**新日期文件**而旧文件还在。

**踩过的坑**：验收脚本扫的是前一天的旧文件，看到「我的修改完全没生效」，实际是扫错了文件。

```python
# 验收一律按 glob 取最新，不写死日期
import glob
f = sorted(glob.glob("02-线索/交销售-客户卡-第二批-*.xlsx"))[-1]
```

**未交付的旧版要删**（已交付给销售的历史版本不能动）。

## 数据源会突然挂掉：必须多源兜底

已经踩了三次：

| 场景 | 挂的原因 | 兜底 |
|---|---|---|
| DoH 解析 MX | `dns.google` SSL 超时、`cloudflare-dns` UNEXPECTED_EOF（境内阻断） | **`dns.alidns.com` 可用** |
| 网络搜索 | Tavily + Exa 同时 SSL 失败 | 无兜底，等恢复 |
| Google 全系 | `curl maps.google.com` → 000 | **云端浏览器**可达 |

规则：**失败和「没有」必须分开返回**。`无 MX` 是数据结论，`解析失败` 是工具故障——
混在一起会浪费一整轮（实测「11 个域全无 MX」就是这么来的）。

## 每周 5 分钟体检

- [ ] 邮箱为空的行
- [ ] `next_date` 为空的行（= 没人管）
- [ ] 重复 `domain`
- [ ] **`industry` 分布：是不是又只在一个行业里挖**
- [ ] **`source` 分布：是不是 80% 来自一个渠道**

> **S0 越堆越多说明缺的不是名单，是跟进能力；行业越集中说明缺的不是勤奋，是渠道宽度。**

## 对外材料（docs/）

| 文件 | 用途 |
|---|---|
| `docs/尖兵蓝图-v2.4.html` | 当前总图（v2.4，2026-12-16 用户更新）；对领导/销售汇报用的系统蓝图，离线单文件可打印 |

> 蓝图里的数字以 `02-线索/leads.db` 为准；改数据后要同步改蓝图，否则对外口径会漂。
> 2026-12-14 已核对一轮：转化率分母改成前两批 30 家（2/30≈6.7%）、提货 6:4、Reoon 20 条/天。

## 工具索引

**日常主线**：`harvest_daily` `harvest_tavily` `enrich_candidates` `classify`
`deep_probe` `email_hunt` `verify_api` `apply_daily_fill` `daily_card`

**2026-12 新增**：

| 工具 | 作用 |
|---|---|
| `channel_queue` | **渠道轻量快筛队列**（geo/* 专线，每天 4–5 家，`--apply` 写 f_what，`--feetech` 剔除飞特代理） |
| `channel_probe` | 渠道客观取证：抓首页统计品牌词 / 飞特命中，不靠人眼 |
| `hunter` | 决策人补全（`count` 免费预检 / `fill` 主次双联系人；`verify` 只给 fill 自带验活 —— 普通验证不走 Hunter 兜底，2026-12-16 晚定；`fill --dry-run` 只列候选不扣积分；2026-12-16 放宽终端准入 + WRONG_WORDS 拦公关岗） |
| `ownership_check` | 归属核查：被收购 / 国有控股 → 压 P3 |
| `company_info` | Hunter 公司信息（0 额度）：规模 / 国家（归一化）/ 母公司 |
| `country_norm` | 国家名归一化（USA→美国、Shenzhen, China→中国…）+ 硬拦截国判定（中国含港澳台/伊朗/朝鲜/俄罗斯） |
| `mode.json` | **唯一策略真相**（tools/mode.json）：active_mode + fill/steady/scale 三档，含 card（terminal/channel_cap/catch_all_cap/cap）、harvest（term/chan/low_watermark）、watermarks（raw_low/high/verify 系数）、verify（target_remaining/min_loop_trigger）；sources.json 的 ratio 已迁出 |
| `plan.py` | **当日行动计划（极薄算账口）**：`python tools/plan.py` 读 mode.json + candidates 水位 + verify_api.quota() 实时余额；待验目标按「len(KEYS)×20×系数」算（07:00 daily=0 不归零），追验按实时 daily_left ≥ min_loop_trigger 判断；输出 6 行 |
| `health_check` | 体检：0x08 退格符 + 编译 + 关键规则自检（cron 第 0 步） |
| `test_invariants` | **480 条**回归断言（选人优先级 / 额度熔断 / 归属解析 / 出卡门禁 / unknown·location 硬门禁 / 二阶段路由与质检 / 公关邮箱防线 / 渠道规格 / 结尾问号门禁 / 风险词·ccTLD·转写·插队·hook≤3·SKU≤4 / 渠道区域优先 / harvest_daily 403 快速退出 / **[17] 选邮分层·status_map 部门词·suggest_skus·4 道 QA 硬门禁** / **[18] unknown 3 天复验 1 次·坏 key 切换·推箱失败退出码** / **[19] mode.json 切档·plan.py 早班不归零·捞邮池 servo_hits=0 放行** / **[20] score=NULL·域精确匹配·SSRF 拦截·版本号邮箱·连续失败熔断** / **[21] animatronics_cap·新赛道路由·f.last 推导·欧陆头衔·upgrade-role 闭环** / **[22] 审查 P1+P2** / **[23] 大电商拦截·f_contact 直推·预算语义·退避** / **[24] P0–P4 分级·P0 插队·鬼屋沉底** / **[25] person P1·Dr.-Ing.·Budget 收尾·hunter 直推·网络熔断** / **[26] infodesk 通用前缀·工业系统集成商硬拦截（ABB ASCII 前后瞻）·直推候选不灌 emails** / **[27] 已交付单保护·enrich 逐行提交+busy_timeout** / ABB中文紧邻+rabbit反例 / **[28] 欧洲职能前缀 anfrage/pedidos/obchod/sklep/biuro/kontakt** / **[29] approval_status 拦截·微舵 5–25g·Ilorobot 白名单·前缀汇总** / **[30] v3.4 salutation_mode·专业终端 SKU·qa_warnings·clean_brand_name·registry 旁证** / **[31] v3.4.1 公共后缀拦截·qa明细·子域前缀·registry配额·空bucket·mailbox_redirect插队** / **[32] v4.0-Shadow P1 --db·--exclude-db·--batch-id·--reserve-daily·--daily-only** / **[33] 全库 DeepSeek 兜底·harvest 双源失败 rc=3·Hunter restricted_account 熔断** / **[34] usage_log 显式本地 day/ts** / **12-25 [35] enrich 并发熔断/串行退化** / **[36] 通用前缀·IP校验·尺度/驱动预警·脏邮箱过滤** / **[37] 库存口径统一·可交付天数预警·历史产出拆分** / **12-25 [38] V4.3-P1/C04 库存推演对账·P2 缺口 observe 建议·S2 范围隔离/空集/B04 计数/B06 路径守卫** / **12-26 [39] N1/N2 审查修复 25 条：usage-json 同文件守卫·scope 异常收窄·simulate 顺序·catch_all 分配·fill_cc_tld 交集·callback 签名·max_domains/告警（480）**） |
| `harvest_daily` | 每日 GitHub 生态源：读 `GITHUB_TOKEN`（环境变量 / `.env` 自动附带 `Authorization: Bearer`，未配静默匿名）；`X-RateLimit-Remaining=0` / `Retry-After` / 403·429 含 rate limit → 立即抛 `RateLimited`、保存已入库结果并打印 reset 优雅退出（不再 sleep 60s×3；实测 token 下 core.limit=5000） |
| `report_3d` | 三日报告（含销售反馈闭环板块） |
| `outreach_route` | **二阶段 · 开发信 5 级硬路由**：当日卡 → `_outreach_todo_YYYYMMDD.json`（drafts 全部出信、通常 10 家；宁缺毋滥时按实数；含 `pr_redirect` 78 词）；**2026-12-18 起**每条输出 `allowed_skus`（1–3 款带 weight/voltage/torque/comm/price_usd/price_tag/waterproof；CEO/pr=[]；SO-101/STS3215/TTL→12V TTL、微舵≤15g/两档配对、防水优先）/ `sku_source_ok`（目录缺失 false）/ `needs_referral_cta`（marketing/press/pr/formazione 等） |
| `outreach_push` | 开发信硬质检（dispatch 统一 / 结尾问号 / 渠道三件套；`require_private_label` 可按草稿豁免）→ **2026-12-18 加 4 道硬门禁**（SO-101/STS3215 上下文 SKU 必须 TTL+12V；mfr_ceo_large/pr_redirect 正文+tag 禁具体型号；needs_referral_cta 缺转介问句拦；Suzhi Ou at/with 自述语病拦）→ 同批硬锁 hook_type≤3 + **单 SKU≤4** → 写 Sheet → IMAP 推 `suzhi@robotreal.cn` 草稿箱；出口归因 3 标签入 DB + Sheet |

| `reply_sync` | **2026-12-22 回信 / 退信只读同步（v3.4.1 扩展）**：IMAP `readonly` + `BODY.PEEK` 扫 INBOX / 垃圾箱（/Archive），UIDVALIDITY + last_uid 增量；`bounced / ooo / replied / referral / mailbox_moved / auto_ack` 匹配 `outreach_drafts.sent_message_id`（正文二次分类，优先级 `bounced > mailbox_moved > auto_ack > ooo > replied/referral`；`mailbox_moved` snippet 带 `[迁移目标: ...]`；`auto_ack` 不写有效回信、不锁 Touch 2）；只写 `reply_events` 待人工确认（工作台反馈页 / `GET /api/replies`；`POST /api/replies/{id}/confirm` 支持 `mark_auto_ack`；`POST /api/replies/{id}/migrate` 确认迁移并排期重抓）；工作台内置后台定时器每小时 `:35`（复用 `reply_sync_cron.run_once`；`--no-auto-sync` 可关）。见 `docs/回信退信同步-reply_sync.md`; **12-25 v2（f0decee）**：工单二封防断链（`reply_events.message_id` 第 3 级反查 / `ticket_id` 30 天反查 / `parent_reply_id` / `_strip_subject_prefix` 剥工单外壳）+ `_extract_fresh_body` 截断历史引用与平台页脚 + `_AUTO_ACK_RE` 去平台名仅扫主题+fresh_body；双层意图 11 业务+3 system（规则直判 0 Token；其余 DeepSeek `<untrusted_reference>` 防注入、异常降级）；`GET /api/replies` 四组/`action_required`/`intent_label`/`stats`；`confirm` hard/soft 默认 result、`payload.result` 覆盖、`action=unsubscribe` 原子退订拉黑 + Touch2 立即拦截；前端四组筛选与全部历史只读渲染。 |；**12-25 v2.1（f38a7dc）+ M34（19c2761）**：顶部 reply-above 分隔线不截空正文、LLM 降级统一 unclassified/normal、LLM 4 组边界反例（现供应商/下季度/换邮箱/个人邮箱不判 referral）、`POST /api/replies/reclassify` 与 `PATCH /api/replies/{id}/intent`；`sync_manual_sent` 扫 `\Sent` 入库 `source=imap_sent`、排除已入库 Message-ID、匹配池扩展 `reply_events.from_email` / `customer_outbound_emails.recipient_email`；单客户 `sync-history` 近 60 天回溯；每小时 :35 自动链 `sync_sent → sync_manual_sent → sync_replies`。
| `customer_chat` | **2026-12-25 销售反馈客户对话（A 线，commit d27c6c2）**：`workbench/customer_chat.py` — 组装客户全部邮件往来与背调（首封/跟进/`reply_events` 来信原文经 IMAP `readonly + BODY.PEEK[]` 拉取并缓存 `reply_event_bodies`/工作台回复）；`generate_ai_reply`（DeepSeek，外部正文 `<untrusted_reference>` 防注入）；`send_chat_email`（人工 `confirm=true` 单封 SMTP，收件人白名单+`unsubscribe_blacklist` 校验、`client_token` 幂等、`In-Reply-To/References` 线程头、归档 `\Sent`；归档失败仍落盘 `archive_ok=0` 并告警不回滚）。**红线：仅工作台 1 对 1 客户对话人工确认后启用；冷开发首封 / Touch 2 / 影子轨严禁 SMTP 直发** |
| `touch2` | **2026-12-22 Touch 2 二次轻跟进**：从已发首封（`sent_message_id` + `sent_at` 非空）出发，按 `sent_at` 本地日期算 5 个工作日 + 7 重免打扰硬锁（6 重基础锁 + 2026-12-25 新增 `customer_outbound:manual_reply`：工作台客户对话已有工作台人工回复记录即锁；回信/转介/退信/未忽略 mailbox_moved、OOO 顺延、feedback、退订、判死、已有跟进；auto_ack 不锁）+ 5 类新筹码（3D STEP 图纸 / 线长端子定制 / 样机实测 / 轻转介 / 渠道 7 天混批）；`qa_check_touch2` 硬门禁（去签名 ≤55 词、禁空话、禁新 SKU / 改价、纯 ASCII、无外链、≤1 个结尾问号、署名 Suzhi Ou）；生成只落 draft，推箱走同线程 IMAP（二次复查 6 锁 + QA + OOO 顺延 / 30 天超窗 + bucket `hard_reject`；读回确认，绝不自动发信）；`sync_sent` 回填 Touch 2 已发 ID 时 Sent 主题必须带回复前缀 + In-Reply-To 优先 + 待写 mid≠父子串写。见 `docs/Touch2二次跟进-工作台.md` |
| `living_water` | **2026-12-23 活水 v3.3 阶段 3**：受控补词上游供血器 — fission（赢家多语种/型号裂变）/ sandbox（新垂类 6 词沙盒）；每批硬上限 6 条、沙盒带舵机/执行器锚点 + `-blog -news -amazon -aliexpress`、精确+高相似去重、stopped/0 产出节点避坑注入、并行 sandbox（approved/running）≤2 409；新词默认 `pending_approval`（B 线 harvest_tavily 只消费 approved）；人工 approve/edit/delete/stop/promote；`evaluate_batch` 沿 batch→query_queue→candidate_nodes.query_id→candidates→outreach_drafts/feedback 算 6 段漏斗 + 5 类诊断；CLI 只读 `python tools/living_water.py --list / --batch ID`；引号安全清洗 `_strip_wrapping_quotes()` 仅首尾同型完整成对且内部平衡时剥最外层（修 v4.0-Shadow P1 单边削左引号）。详见下方「活水模块 v3.3 阶段 3」小节 |
| `shadow_db` | **2026-12-23 v4.0-Shadow Phase 1 影子库地基（A 线，commit dc74feb）**：`workbench/shadow_db.py`；独立 `02-线索/shadow_leads.db`（`.gitignore` 排除，不入 git）；`init_shadow_db()` 幂等建 7 张兼容基础表（`candidates / candidate_nodes / leads / query_queue` 含活水 3 列 `/ living_water_batches / living_water_events / usage_log`，字段与索引同主库）+ `tree_nodes / intel_signals / shadow_jobs / shadow_promotions`；从主库只读与 `tools/sources.json` 同步 industry/ecosystem/geo 3 树干 + 33 叶 = **36 基线节点**（`INSERT OR IGNORE` 幂等、不覆盖 `origin='user'` 新树）；`get_main_ro_conn()`（SQLite URI `mode=ro` + `PRAGMA query_only=ON`）+ `read_winner_candidates()` / `read_feedback_node_attribution()` / `read_stock_out_signals()` / `read_known_root_domains()`；生产实测主库零改动。; **12-24 深夜 Phase 4.2（596e8cc）**：新增 `shadow_settings` 轻量键值表 + `get_shadow_settings/set_shadow_settings`（默认 `autopilot_enabled=false` / `max_auto_batches_per_day=2` / `max_auto_queries_per_day=8` / `auto_prune_zero_live=true`，带类型与范围校验；仅影子库，不改主库）。 | **2026-12-25 V4.3 S1-A/S1-B（A 线 3d161f9/24b13d0）**：`read_winner_candidates` 需求优先（M37 最新非空 `opp_stage`、`terminal`/`channel_parked` 真实分桶、两类均有且 `limit>=2` 各保 1 席、按公司去重、关闭/暂缓/拒绝/禁区/`hard_reject` 排除、缺表/缺列/读取异常告警）；`sanitize_need_summary` 去邮箱/URL/控制字符/ANSI 残片（≤120 字）；A09 主域/跨批历史重复域排重明细（main_duplicate / historical_repeat / overlap_batches / delta）。；**2026-12-26 V4.3 第二波 2B**：增量 4 表 `shadow_boost_runs`/`shadow_batch_control`/`shadow_boost_hits`/`shadow_boost_usage` + `shadow_jobs.job_key` 可空唯一列 + 活动会话部分唯一索引（`queued/running/waiting/stopping/interrupted` 最多一场）+ 建表/加列前自动备份（生产 `leads-20261226-004508-962077-before-boost-schema.db`）；独立开关 `shadow_boost_enabled`/`shadow_compare_enabled` 默认 false（不并入 autopilot 设置 shape）。
| `shadow_trees` | **2026-12-23 v4.0-Shadow Phase 2/3（A 线，commit 526c764 / 2839a51 / 186365b）**：`workbench/shadow_trees.py` — 动态树谱（`tree_nodes` 全量读、模板 `competitor/policy_expo/spec`、`create_trunk/create_branch/promote_node/prune_node/update_node_weight/update_node`，全部 `BEGIN IMMEDIATE` + slug 校验）；影子活水三模式 `fission/new_branch/new_tree`（活跃沙盒 `approved/running` ≤2、跨库去重/避坑/赢家+feedback 上下文、Prompt 禁硬绑 servo motor/actuator 并内置 FEETECH/军用无人机红线）；原子联动落 `tree_nodes + living_water_batches + query_queue + living_water_events`，转正自动把节点/树干 `sandbox→active`，`stop(prune_node=True)` 标 `pruned` 写避坑；森林含 6 段漏斗/健康分/权重建议/主库只读基线；`/api/shadow/*` 14 路由，独立 `_shadow_activity.jsonl`。详见下方「v4.0-Shadow Phase 2/3」小节；**Phase 3 增补**：3–4 层递归 `sub_branch`（`parent_id` 可为 branch/sub_branch/leaf，生成 `industry/animatronics/de-sfx`）、`build_forest` 按 parent_id 递归并按子树汇总（`direct_metrics` + `aggregate_metrics`/`metrics_with_children`/`funnel_with_children`）、`prune_type=pruned_query|pruned_niche`（词法避坑 vs 赛道避坑）、`lone_star_buds` 孤星芽识别、`graft_bud` 嫁接、`wake_node` 唤醒；审查修复：递归 main_baseline/node_count、孤儿按 trunk 身份分别合成、no-job 路径关闭连接等; **12-24 深夜 Phase 4.2（596e8cc）**：影子侧只读噪音过滤 `_shadow_noise_reason()`（同行原厂/门户/空壳，被拦不计 live_terminal）；`evaluate_batch` 绿灯收紧为 `live_terminal>=2 + with_email>=1 + verified_ok>=1`，未验活输出 `ready_state=awaiting_verify` / `green_light=false`；`shadow_approve_batch` 支持传入 `now` 供预算日口径。 | **2026-12-25 V4.3 S1-A/S1-B**：`_main_winners` 投影 `sample_kind/bucket/opp_stage/≤120 字脱敏 need_summary`（不含邮箱/联系人/原信/计划）；`exploration_v2` 五档纯函数（E01–E16 16/16，R≥2+E≥1 即绿、不依赖 `verified_ok`，红灯仅完整终态 Q≥3/S≥12/覆盖≥80%/R=0；未完成/渠道不误剪）；`_health_score` 移除 Reoon/草稿/回复奖惩；批次评估输出 `counts/coverage/evidence_refs/reason_codes/domain_dedupe`；森林/批次详情/单词/卡池共用同一口径。；**2026-12-26 V4.3 第二波 2B**：加速保留批次护栏——`shadow_approve_batch`/`edit_query`/`delete_query`/`shadow_promote_batch` 对 `shadow_batch_control` 保留批次 409 `batch_reserved`；旧 stop 入口统一委托加速取消流程（`prune_node=False`）。
| `intel_radar` | **2026-12-23 v4.0-Shadow Phase 3（A 线，commit 2839a51 / 186365b）**：`tools/intel_radar.py` — 4 路外部信号（`stock_out` 主库断货只读 / `policy` 欧美关税·补贴·产业链 / `expo` 专业展与新锐厂商 / `winner_review` 旧树赢家+feedback 复盘），Tavily 硬上限 4 次、按 `url` 或 `source_type+title` 去重、`dry_run` 不写影子库；`propose_from_signal` 结合旧树经验+避坑生成 `new_tree/new_branch/wake_dormant` 提案（附原文链接、五问假设、6 条去重词），仅落 `proposed` + `pending_approval`；已 `proposed` 信号 409 守卫生效在调 LLM 之前，状态更新与批次落库同事务；外部内容进 Prompt 前清洗并包 `<untrusted_reference>`；Tavily/主库只读失败写 `warnings` 并标 `degraded`。; **12-24 晚增补（47bb84c）**：Tavily 全部 Key 432/失败或未配置 Key 自动降级工作台同源 DeepSeek Search（复用 `workbench.shadow_websearch._deepseek_search`，`POST {LLM_BASE_URL}/v1/tools/search`，`served_by=deepseek_search`）；保留 `MAX_TAVILY_CALLS=4` 与 `dry_run` 只读；返回 `search_fallback_calls`；降级成功写 warning（`degraded=true`），DeepSeek 也失败返回空不崩；实测 dry-run 4 次 432 自动抓回 policy 8 + expo 8；`[M27]` 5 条断言。 | **2026-12-25 V4.3 S1-A**：`winner_review` 与 `_proposal_prompt` 使用需求优先投影（≤5 条、单条 ≤12 键，经 `_sanitize_for_llm` 仍保留 `sample_kind/bucket/opp_stage/need_summary`；`raw` 只存安全投影、不含邮箱/原信/控制字符）。
| `shadow_worker` | **2026-12-23 v4.0-Shadow Phase 3（A 线，commit 2839a51 / 186365b）**：`workbench/shadow_worker.py` + `tools/workbench.py --no-shadow-worker` — 8787 lifespan 内置守护线程（默认开启），独立 `02-线索/.shadow_worker.lock` 单任务串行消费 `shadow_jobs`（queued→running→done/failed，日志/耗时写 `log_text/result_json`，审计 `_shadow_activity.jsonl`）；`run_batch` 串行 `harvest_tavily --db shadow --exclude-db leads.db --batch-id N` → `enrich --limit 60` → `classify --write` → `deep_probe --write` → `email_hunt --limit 30` → 影子 DeepSeek 背调 ≤15 家 → `evaluate_batch`；`verify_surplus` 15:00–23:30 门禁 + 日额 ≤10 熔断 + `verify_api --phase a --daily-only --reserve-daily 10 --budget 12`（不动 instant/Hunter）；`radar_scan`；每日 15:30 / 周一·四 10:30 幂等入队；`GET /api/shadow/status` 返回 Worker/队列/Reoon 3 key 日额与底仓线。**12-24 晚增补（commit 4c902e8）**：`harvest_tavily` 返回 rc=3（Tavily 432）时自动跑 `shadow_websearch.py --db/--exclude-db/--batch-id`（DeepSeek Search API），成功继续后续 4 步；兜底/步骤失败批次回写 `status='failed'`（不再卡 running），`pending=0` 重试跳过 harvest 从 enrich 继续，enrich 超时 1800s，`failed` 批次可重新审批重试；sqlite 统计/回写异常写 job 日志。; **12-24 深夜 Phase 4.2（596e8cc）**：定时窗口补跑（verify 15:30–23:00、radar 10:30 后每日一次/`JIANBING_RADAR_WEEKDAYS` 可配，同日幂等）；`autopilot_tick` 4 段自动闭环（见 Phase 4.2 节），日预算按 `living_water_events.actor='autopilot'` approve 统计；`autopilot_payload` 给 API 配额；手动一次性链用 payload `autopilot_once/autopilot_budget` 接力；`enrich_candidates` 超时 1800→3600s；自动起草 new_tree 撞已有树干自动降级 new_branch、撞分支名自动后缀重试；不自动晋升。 | **2026-12-25 V4.3 S1-B**：`maybe_enqueue_scheduled_jobs` 只保留 `radar_scan`；`autopilot_tick` 移除 `_autopilot_verify_after_batch`；旧 queued `verify_surplus` 兼容处理器记 `skipped(reason=policy_disabled)` 零外部调用；`status_payload` 不查 Reoon（`reoon=null`/`main_only`/`verify_surplus_can_run=false`）；`_autopilot_prune_zero_live` 仅 `exploration_v2` 完整终态 + `terminal` + `red` 才止损。；**2026-12-26 V4.3 第二波 2B**：新增 `boost_step` job 类型 + `enqueue_job_tx` 事务内入队（不提交）供 start 原子批准+首步入队；`_shadow_backfill(strict_scope/candidate_ids/on_call)` 严格空集不回退全库；加速会话运行中暂停普通自动新提案/新批准与定时雷达；`run_batch_job`/旧批入口受 `batch_locked` 保护；`run_once` 对 boost_step 不连带触发 autopilot；Worker 空闲 tick 对账心跳/租约与 waiting 重排；保留单 Worker、不提高 MAX_ACTIVE_SANDBOX=2。
| `shadow_cards` | **2026-12-24 v4.0-Shadow Phase 4（A 线，commit 37bbd51 / dbd4f79）**：`workbench/shadow_cards.py` — `shadow_promotions` 晋升追踪表（幂等建表）；`list_shadow_cards()` 只读虚拟模拟卡池：仅取 `fetched=1` + 非 rejected/parked_qdd + `f_what` 非空，verified_only 过滤 `safe/valid/role_account`，SQL 层 `LIMIT` + `verify_status` 有效优先→score 降序 + promoted `EXISTS/NOT EXISTS`，主库 `get_main_ro_conn()` 只读比对 candidates/leads 打 `already_in_main / promoted / main_candidate_id / promoted_at`，输出公司/域名/国家/树谱血缘/桶位/f_* /联系人/公开邮箱/Reoon 验活；`promote_shadow_card_to_main()` 唯一受控写入主库：API 层 `confirm===true`、硬门禁（非 rejected/parked_qdd、root_domain 非空、f_what/f_hook/f_pain 齐全、禁区地区、飞特欧洲经销商/敏感军用无人机红线含否定句处理与全内容字段扫描）、`file_lock + BEGIN IMMEDIATE` 二次查重 candidates+leads 主域重复 409、白名单字段写 candidates（固定 `source='shadow_promoted'`、`handle='shadow:'+root_domain`、`fetched=1`、`status='enriched'`、`delivered_on=sent_on=NULL`、note 带 `[shadow_promoted sid=... node=...]`）、同步 candidate_nodes（query_id 不跨库搬运）、主库提交成功后写 shadow_promotions + 独立 `_shadow_activity.jsonl`；`read_shadow_activity()` 最近 50 条；`app.py` 新增 `GET /api/shadow/cards`、`POST /api/shadow/cards/{id}/promote`、`GET /api/shadow/activity`；`index.html` 新增「影子实验室（Shadow）」视图：SVG 递归树谱（缩放/平移/节点拖拽/点击节点右侧详情）、提议表单/批次/卡池折叠精简、统一「英文（中文）」翻译、模拟卡晋升二次确认与禁用态。; **12-24 深夜 Phase 4.2（596e8cc）**：`list_shadow_cards` 默认卡池过滤同行/门户/空壳噪音；`_forbidden_reason` 同步拦截噪音卡晋升。 | **2026-12-25 V4.3 S1-B**：`list_shadow_cards` 新增 `contact_kind=email/form/none/any`，排序改为联系路径优先（不再依赖验活状态），`verified_only` 保留历史含义；`PROMOTE_FIELDS` 不复制正式验证成功字段，晋升合并地址进 `emails` 并清空 `verified_email/verify_status/verified_on/verify_note/email_status/hunter_verify*`；仅表单 `form_only` 落主轨表单待办，无假邮箱。
| `shadow_websearch` | **2026-12-24 晚 v4.0-Shadow 联网兜底（A 线，commit 4c902e8）**：`workbench/shadow_websearch.py` — 复用 `harvest_tavily` 的 take / 主域归一 / 过滤 / 写库字段口径（只 import 只读工具，不改 B 线）；默认调用工作台同源 DeepSeek API `POST {LLM_BASE_URL}/v1/tools/search`（`llm_client.get_config()`，DEEPSEEK_API_KEY，count≤50，`served_by=deepseek_search`，408/429/5xx 重试 1s/3s）；`source='websearch'` 写影子库 candidates + candidate_nodes，`--exclude-db` 只读主库并入 known 去重；成功 query 标 done/used_on/found_cnt，失败保持 pending 返回非 0；日志透出命中/拦截/旧域名/新域名；只写影子库、绝不写主库；M25 覆盖过滤/分页/失败保留/Worker 自动兜底/失败回写/重试跳过 harvest。 |；**2026-12-26 V4.3 第二波 2B（S2）**：支持 `--query-ids/--only-query-ids`、显式空集 `empty_scope`、`--batch-id` 空集保护、`--strict-scope`、`--usage-json`（每次真实请求发出前原子写；失败/超时/重试照计；DeepSeek 备用搜索同时记 search+model）；B06 空 `--db`/空 `--exclude-db`/同文件立即拒绝、主库查重失败立即暂停不忽略去重。
| `shadow_boost` | **2026-12-26 V4.3 第二波 2B（S3）**：新增 `workbench/shadow_boost.py` — 单批 trial 最小可交付：只读 `preview`（零副作用 blocker/预算/限制/manifest_version）、`start`（confirm=true + manifest_version 复核 + request_id 幂等 + 同键异参 409 + 活动唯一 + 事务内批准/冻结/预留/首步 `boost_step` 原子入队）、`runs` 列表、`runs/{id}` 详情（批次/词/进度/证据/用量/remaining/allowed_actions）、`control`（stop/resume，`expected_version` 乐观锁，终态 stop 幂等只读）；状态机 `queued/running/waiting/stopping/interrupted/completed/partial/cancelled/failed`；15s 心跳 + 90s 租约对账；保护窗口/限流进入 waiting；unknown 用量保守占预算；停止/中断不触发 `prune_node`；双批对照/渠道/Reoon/Hunter/新建提案预留锁定。 |
| `task_center` | **2026-12-25 H1 数据层（B 线 bfc820b）+ 2026-12-25 23:58 2A 接线（A 线 199f337）**：`workbench/task_center.py` 只读解析本机 Hermes `cron/jobs.json`、`executions.db`(mode=ro+query_only)、`ticker_last_success` 与项目固定业务证据；仅 6 个尖兵任务 ID 白名单，输出 `list_tasks/list_runs`（脱敏模板、降级警告、业务状态 completed/skipped/partial/failed/unknown、分页/404/422）；`workbench/app.py` 暴露 `GET /api/tasks`（附加 `services[]`：回信自动同步只读投影 + 影子 Worker 内存/未初始化快照，零建库/零余额/零外部请求）与 `GET /api/tasks/{task_id}/runs`；设置页只读任务中心。 |
| `web_search_client` | **2026-12-24 晚 B 线统一搜索兜底**：`tools/web_search_client.py` — Tavily Key 池优先，全部 401/403/429/432/433/异常/无 Key 自动降级 DeepSeek Search（`POST {LLM_BASE_URL}/v1/tools/search`，count 1–50、`need_content=False`、408/429/5xx 最多重试 3 次），返回 `[{"title","url","content"}]` + backend（tavily / deepseek_search）；`harvest_tavily --no-fallback`、`email_hunt`、`ownership_check`、`harvest_pdf` 共用；`hunter.py` / `company_info.py` 遇 429 `restricted_account` 立即熔断。 |
**2026-12-21 升级**：`daily_card` 加 `animatronics_cap` / `--date`；`verify_api` 加 `--upgrade-role` + `phase_a_key` 鬼屋后置；`email_hunt` 加 `f.last/flast` / 欧陆法定头衔 / 法国政府 API / `--upgrade-role`；`classify` 加工业夹爪防撞词；`seed_queue` 默认不 DELETE（仅 `--reset`）；`outreach_route` 加工业夹爪/陪伴/农业/实验室缩圈。

**队列与交付**：`seed_queue`（灌查询）`mark_sent`（登记真实交付）`pack`（安全打包）；**历史零引用脚本已归档 `tools/_archive/`（11 个：probe_* / daily_run 等）**，`tools/status_map.py` 仍被 `verify_api.py` 调用，**严禁归档**

**开发信（二阶段）**：`outreach_route`（路由）→ Agent 写 `02-线索/_outreach_drafts_YYYYMMDD.json` → `outreach_push`（质检 / Excel / 草稿箱）。详见 `00-方案/17-开发信草稿引擎.md`

**门禁与质检**：`check_handoff`（P0/P1/P2 + 红线）`quality_score` `batch_audit` `audit_review`
`gap_report` `status_map` `verify_v2` `audit_catchall`

**导出**：`export_final` `leaddb`

**缺货雷达**：`stock_watch`

**一次性/诊断（`probe_*` / `_*`）**：历史脚本，依赖当时页面结构，多半跑不通；
要复现某个检查按思路重写，别改旧的。

## 渠道与方法

**完整版见 `00-方案/10-方法与渠道手册.md`，权威数据在 `leads.db` 的 `channels` 表（69 条）。**

```bash
python tools/leaddb.py channels -v      # 看全部渠道/方法/坑
```

### 竞品缺货监控（时机雷达）

```bash
python tools/stock_watch.py            # 巡检 5 家分销商/竞品站，落库
python tools/stock_watch.py --report   # 只看本次新增缺货（可直接给销售）
python tools/stock_watch.py --status   # 覆盖情况 + 历史
```

只在「上次有 → 这次没有」时报警；首轮只建基线。详见手册第 34 章。

### 日更线索管线（每天 07:00 自动跑）

```bash
# —— 每天（工作日全流程 / 周末只跑 ①–⑦ 蓄水）——
python tools/harvest_daily.py            # ① GitHub 生态源
python tools/plan.py                       # ② 先算账：按 ① 毛坯池提示决定是否 harvest_tavily（默认参数读 mode.json）
python tools/enrich_candidates.py --limit 60       # ③ 首页取证
python tools/company_info.py --limit 30 --commit   # ③b 0 积分补国家/规模/母公司（免费补空前置）
python tools/classify.py --write         # ④ 三桶分流（硬拦截国 / hard_reject 自动同步 status='rejected'）
python tools/deep_probe.py               # ⑤ L2 深度子页挖邮箱
python tools/email_hunt.py               # ⑥ L3 搜索旁证挖邮箱
python tools/verify_api.py               # ⑦ 双 key 轮换验证（验前硬门禁 / 区域优先 / 每家只验最优 1 邮）

# —— 仅工作日 ——
python tools/apply_daily_fill.py <json>  # ⑨ 合并 agent 背调结果
python tools/daily_card.py --commit      # ⑩ 出销售卡：**只含可直发**；配比/渠道与 catch_all 上限/总封顶按 mode.json + plan.py ⑤
                                         #    走表单/待核实的进 form_queue，不进卡

# —— 仅工作日 · 二阶段（2026-12-16 晚拆成独立 cron「尖兵开发信草稿」ac4229ead977，工作日 08:15）——
python tools/outreach_route.py           # ⑪ 5 级硬路由（N/N 全出信、通常 10 家，含 pr_redirect）→ _outreach_todo_*.json
#     agent 按 00-方案/17-开发信草稿引擎.md 写 _outreach_drafts_YYYYMMDD.json
python tools/outreach_push.py --dry-run  # ⑫ 硬质检（必须 N/N 全过）+ 写 Excel「首封开发信」Sheet
python tools/outreach_push.py            # ⑬ 推 suzhi@robotreal.cn 草稿箱（发件人 Suzhi Ou；幂等，不自动发）

# —— 辅助 ——
# ⚠ 禁跑 seed_queue.py（会 DELETE 清空历史 done）；补词一律 INSERT OR IGNORE
python tools/harvest_tavily.py --queue-status   # 看队列水位
python tools/mark_sent.py <卡.xlsx>      # 确认已发给销售（跨天去重靠它）
python tools/pack.py                     # 安全打包（自动排除 .env / *.db / 客户卡）
python tools/report_3d.py --days 3 --write  # 三日复盘报告 → 04-报告/（采集/命中/漏斗/剔除原因）
python tools/hunter.py count --limit 40 # Hunter 免费预检（0 积分）：哪些域有决策人
python tools/hunter.py fill  --limit 3  # 决策人补全（先预检，personal=0 不花积分）
python tools/ownership_check.py --limit 10   # 归属核查：是否被收购/国有控股
python tools/company_info.py  --limit 30 --commit  # Hunter 公司信息（0 额度）：规模/国家（归一化）/母公司
python tools/health_check.py                 # 上线前体检：0x08 + 编译 + 规则自检
python tools/daily_card.py --with-forms  # 内部工作台：额外列出走表单/待核实的（不给销售）
```

**分两层**：脚本做机械取证（可复现、零 LLM），agent 读官网做背调并写 JSON，
脚本再合并出卡——agent 绝不直接写 Excel，每步都能 diff。

**实测良率**：GitHub 4%（主源）、PDF 反查 1.5%（周一补充）、众筹走一次性「第三批专项」。
目标 **5–8 条/工作日**，达不到如实报缺口，**不降门槛凑数**。详见 `00-方案/15-日更10条-设计方案.md`。

**邮箱验证三铁律**：① 必须 `mode=power`（quick 模式随机串也返 valid）；
② catch-all 用**随机串对照**判定，不要拿 `info@` 当探针；③ `role_account` 记 `email_type=role`，
破冰句按「问路/转交」写。映射表见 `tools/status_map.py`。

三类要分清：

| 类别 | 数量 | 干什么 | 已验证 |
|---|---:|---|---|
| **发现渠道** CH-* | 30 | 找到**公司** | 竞品反查 12 家、融资新闻 10 家、行业搜索 8 家为最高产出 |
| **补全方法** M-* | 15 | 补齐**人/邮箱/规格** | Impressum、Git 提交、论文通讯作者、隐私政策、**公开文档 BOM**、Google 指令组 |
| **判断方法** J-* | 12 | 决定**打不打** | SIC 代码、合作新闻、价格倒推、**岗位权重**、**公司存续核查** |
| **验证方法** V-* | 6 | 验证**邮箱与存活** | SMTP 握手、**随机串判通配**、**archive.org 末档判停更**、退信回流 |
| **反馈方法** F-* | 6 | 把结果**回流** | 退信、回复、转介绍 |

合计 **69 条**。`python tools/leaddb.py channels -v` 看全部。

**当前主力**：CH-B1 竞品客户反查 + CH-B3 融资新闻，都是零成本、已验证。
**已排除**：CH-A3 展会名录（JS 反爬 + 会员用工业伺服，行业错配）、CH-C1 提单数据（欧盟无统一进口商库，客户走空运抓不到）。

## 尖兵工作台 v1（本地单操作员工位，2026-12-21 上线）

> 薄壳套旧核：只 import / 调用 `tools/*.py` 的既有函数与校验，不改旧业务逻辑、不动 11 个 Hermes 定时任务。
> 单操作员本地工位，无鉴权；**只监听 `127.0.0.1:8787`**，不提供 `0.0.0.0`。

```powershell
cd C:\Users\Administrator\Desktop\外贸获客
python tools/workbench.py                  # http://127.0.0.1:8787/（--port 8788 可改端口；默认开启后台自动同步）
python tools/workbench.py --no-auto-sync   # 关闭内置后台回信/退信自动同步（多 worker / 外部 cron 时用）
```

启动时会先做只读体检（DB 存在 / WAL / 只读查询 / feedback 迁移就位 / DeepSeek Key 尾号）、打印内置后台同步开关与下次运行时间（默认开启，每小时第 35 分；`--no-auto-sync` 可关）并打印访问地址；`GET /` 即单页工作台（`workbench/static/index.html`，零外链、零构建）。

**8 个页面（UI v1.2 视觉重做）**

| 页面 | 能做什么 | 对应后端 |
|---|---|---|
| 今日概览 | 4 张彩色图标指标卡（真实 `overview` 计数：待审首封 / 待跟进 Touch 2 / 待确认回信 / 非鬼屋终端现货，点卡跳页）+「优先处理」分段 Tab（待回信/待审稿/待跟进，真实 `replies`/`drafts`/`followups` 计数与行数据；空组如实空态）+ 底部 3:2「近期报告 / 验证额度」卡（真实 `overview.report`、`balance.days` 余额进度条，不造假趋势）；`plan` 明细折叠保留 | `GET /api/overview` · `GET /api/activity` · `GET /api/preview-card` · `GET /api/replies` · `GET /api/drafts` · `GET /api/followups/eligible` |
| 客户线索 | 原型式列表卡：顶部阶段分段（全部/终端现货/渠道现货/待筛毛坯/关节电机储备/已发信）+ 常驻搜索 + 按需筛选（节点/国家/验证）；行展示公司/国家、tree_node_id、类型/阶段、邮箱/优先级/已发；点行开右侧 560px 档案抽屉（14 字段 PATCH 仅发改动字段，排除/转储备二次确认，来源血缘/来源词/活水批次/历史草稿保留） | `GET /api/candidates` · `GET/PATCH /api/candidates/{id}` · `GET /api/tree-and-sources` |
| 邮件审稿 | 顶部「首封审稿｜Touch 2 跟进」分段；首封 = 左 `revlist` 队列（公司/国家/开场/型号/SKU/主题/状态）+ 右客户上下文（背调事实、仅 `allowed_skus` 型号胶囊、客户档案入口）+ 编辑卡（5 项检查胶囊、开场/型号报价/行业门槛三列、主题/正文、词数、AI 重写对比）+ 独立操作条（保存草稿/推箱或覆推确认/同步已发）；Touch 2 待跟进/已生成/冷却/免打扰与 55 词/禁改价/SKU 校验保留 | `GET/PUT /api/drafts` · `POST /api/drafts/{id}/qa\|ai-rewrite\|save-and-repush` · `POST /api/drafts/sync-sent` · `POST /api/replies/sync` · `/api/followups/*` |
| 客户回信 | 顶部「回信收件箱 / 已联系客户」切换 + 内联回信口径统计（与商机口径分开）；回信收件箱 = 队列 + 阅读区（`body_main` 展示、`body_quoted` 默认折叠，确认/忽略/迁移/退订拉黑/标工单回执/查看往来）；已联系客户 = 一客户一商机卡片（头像/公司/国家、查看进展、结果标签、备注、保存反馈、横向 5 项：阶段/需求/下一步/日期/保存进展，暂缓/关闭才显示流失原因）；保留 M34/M35 同步历史、AI 回复、人工确认 SMTP 单封发送 | `GET/POST /api/feedback` · `GET /api/feedback/customers/{id}/conversation` · `POST .../sync-history\|ai-reply\|mail-reply` · `GET/POST /api/replies*` |
| 获客树 | 主库**两层业务节点**：虚拟汇总 → 主干（7）→ 方向（35）；列标题 `01 汇总视图 / 02 主干 / 03 方向 · N/M`，默认只展开选中主干，方向单列纵向扇出，选中路径高亮；工具栏查询词明细/缩放/节点索引；顶部 `活水待审批 N / 词库 / 来源台账 / 主轨补词`；节点详情五分组与全部筛选/节点动作保留；不造第三/四层业务节点、不改归因 | `GET /api/tree-graph` · `GET /api/tree-and-sources` · `GET/PUT /api/mode` · `GET/POST/DELETE /api/queue` · `/api/living-water/*` |
| 影子实验室 | 独立影子库标识 + 「+ 新建提案」；4 张真实额度卡（今日批次 / 查询额度 / 活跃沙盒 / 探索判定）；主画布 = 左侧活水来源（情报雷达/赢家裂变/断货信号，只读降级）+ 右侧真实 `parent_id` 递归树（列标题 01 主干/02 方向/03 子枝/04 深层子枝；默认只展开选中主干与选中路径/兄弟，其余折叠；三层/四层只改显示；节点索引可达 47 节点）；图谱下方四入口 `试验批次/模拟卡/情报雷达/任务日志` + `运行设置` 抽屉（Autopilot/Worker/队列/探索判定/告警）；模拟卡筛选 `contact_kind=email/form/none/any`（动态控件，`verified_only` 保留历史语义）；审批/晋升/嫁接/唤醒/配额/409 防重/模拟卡全部保留；v4.3 起移除手动抽验按钮与 Reoon 余量展示，影子不查 Reoon 余额 | `GET /api/tree-graph` · `GET /api/tree-and-sources` · `GET/POST /api/shadow/*` · `/api/living-water/*` |；2026-12-26 2B 新增「加速跑」入口（默认禁用 + 开关状态提示）+ 三步抽屉（选既有 proposed 终端批次 → 只读预算/限制预览 → 确认运行）+ 运行进度卡（普通自动 vs 加速当日用量分列、剩余时间、已判定/新主域/相关/公开邮箱/表单、查看证据、停止新增任务）；运行 4s / 空闲 30s 轮询、页面隐藏暂停并清定时器、停止中防连点、失败保留 selection/request_id 不自动换键重试；双批对照 S5、渠道、Reoon/Hunter、新建提案预留锁定
| 数据报告 | 三卡片：最近 3 日报告（真实 `overview.report`，安全 Markdown 清洗/折叠）、回信与商机口径摘要（回信公司级与商机当前阶段分开去重）、库存与余额原始口径（`pools` 快照 + `balance.days` 真实历史，缺失序列不画曲线）；保留来源/开场方式对比原始口径 | `GET /api/overview` · `GET /api/replies` · `GET /api/feedback` |
| 工作台设置 | 四组：外观与操作（舒适/紧凑、`?ui=legacy` 旧版回退）、运行与配额（日更策略真实摘要 + 原 42 字段抽屉、影子运行只读摘要）、邮箱验证（API Key 尾号只读）、高级参数折叠；不新增输入控件 | `GET /api/mode` · `GET /api/shadow/autopilot` · `GET /api/overview` |；2026-12-26 2A 新增只读「任务中心」区块：「Hermes 生产任务（6 项）」与「工作台内置服务（2 项）」两栏（内置服务随工作台进程启停）；任务行依次展示任务名/执行器/计划/最近执行区间（可读耗时、缺开始时间不编造）/调度状态/业务结果/通知结果/下次执行；支持展开历史（分页 20）、手动刷新、告警/降级原因；不提供启动/暂停/重跑/修改调度按钮；内置服务与告警只读快照，不建库不查余额 | `GET /api/tasks` · `GET /api/tasks/{task_id}/runs`

**安全边界（v1 红线）**

- **冷开发 / Touch 2 / 影子轨只推草稿箱，不代发邮件**：没有 `/api/drafts/{id}/send`、这些链路没有 SMTP 发送；冷开发信最终发送仍由人工在企业邮箱客户端确认。覆推走「校验（含同批配额）→ `backup_db("before-repush")` + 记旧 UID/Message-ID → 推新并按 Message-ID 读回 → 原子写 JSON / xlsx / DB → 删旧 → 写审计」6 步，任一步失败都不删旧草稿。
- **SMTP 仅限工作台 1 对 1 客户对话人工确认后单封回复**：`POST /api/feedback/customers/{id}/mail-reply` 必须 `confirm: true` + 操作员二次确认；收件人须为该客户已知邮箱、退订黑名单拦截、`client_token` 幂等防重复；自动写 `In-Reply-To` / `References` 保持线程；发送成功但归档 `\Sent` 失败仍落盘 `archive_ok=0` 并前端警告（不回滚为未发送）；绝不自动批量发送；任何脚本 / 定时任务不得绕过该路由。
- **无鉴权 → 仅本机**：默认只绑 `127.0.0.1:8787`；多销售登录 / RBAC、云部署归 v2，v1 不支持也不声称支持。
- **密钥不外泄**：任何接口不返回 `.env` 明文密钥（只回尾号与配置状态）；写操作审计落 `02-线索/_activity.jsonl`（字段值截断 ≤80 字、脱敏、绝不记正文与密钥）。
- **数据不进 Git**：`.env`、`config.yaml`、`02-线索/`、`03-反馈/`、`01-市场情报/`、`04-报告/`、`04-竞品/`、`05-复盘/`、`*客户卡*.xlsx`、`*_outreach_*.json`、`_activity.jsonl`、`*.db*`、`*.pdf`、`00-方案/01-线索名单-P0-v1.csv` 均被 `.gitignore` 屏蔽。
- **库结构只做增量迁移**：`feedback` 表加 `candidate_id` / `draft_id`；reply_sync 给 `outreach_drafts` 加 `sent_message_id` / `sent_at` 并新建 `reply_events` / `imap_cursors`；Touch 2 新建独立表 `followup_drafts`（`UNIQUE(parent_draft_id, touch_no)`，不动 `outreach_drafts` 的 `UNIQUE(candidate_id, recipient_email)`）；v3.3 活水新建 `living_water_batches` / `living_water_events` 并给 `query_queue` 补 `batch_id` / `origin`（default manual）/ `approval_status`（default approved），迁移前 `backup_db("before-living-water")`；每次变更前 `backup_db(...)` 落 `02-线索/backups/`，当前均已迁移；2026-12-25 M37：`feedback` 再补 `opp_stage / opp_need / next_action / next_follow_on / loss_reason` 5 列（缺列前 `backup_db("before-feedback-opp")`，旧行默认空串，不改 `feedback_attribution` 旧字段）；工作日写操作请**避开 07:00 / 08:15 / 13:00 定时任务窗口**（写前做 mtime 乐观校验，文件被旧定时任务改过会 409 拒写）。
- **AI 改写不走后门**：缺 `DEEPSEEK_API_KEY` 明确报错不静默降级；模型返回必须过后端 5 项强校验（SKU 目录与 `allowed_skus` 白名单、价格防篡改、同批 `hook_type` 配额、同批 SKU 配额、`qa_check` 全参数且 `today=card_date`），任一失败把全部报错回传重试最多 2 轮，仍不过标 `qa_passed=False` 禁止保存 / 覆推。

**实现与测试**：`workbench/`（`app.py` / `db.py` / `activity.py` / `mailbox.py` / `customer_chat.py` / `shadow_db.py` / `shadow_trees.py` / `shadow_worker.py` / `shadow_cards.py` / `shadow_websearch.py` / `shadow_boost.py` / `task_center.py` / `static/index.html`）+ `tools/intel_radar.py` + `tools/workbench.py`（启动）+ `tools/llm_client.py` + `tools/ai_draft.py` + `tools/touch2.py`（Touch 2 资格 / 7 重免打扰锁（含 candidate bucket `hard_reject` 与 `customer_outbound:manual_reply`）/ 生成与 QA / precheck 推箱复查 / 同线程推箱 / 欧洲职能前缀 `_GENERIC_LOCAL_RE` 含 `objednavky`）+ `tools/living_water.py`（活水受控补词 / 6 词沙盒 / 审批止损转正 / 6 段漏斗评估 / 引号安全清洗）；回归 `python workbench/test_workbench.py`（临时库 + Mock IMAP / LLM，当前 **1029 通过 / 0 失败**；含 12-25 代码审查修复 `[M29]` 8 条、reply_sync v2 `[M30]` 23 条、销售反馈客户对话 `[M5]` 34 条（归档失败半成功 / 完整 References 线程头 / Touch 2 人工回复锁）、ai_draft 防呆 `[M32]` 6 条、reply_sync v2.1 `[M33]` 19 条、企邮手动往来/历史回溯 `[M34]` 13 条、历史引用折叠/清洗 `[M35]` 6 条、代码审查 15 条修复 `[M36]` 9 条、商机 5 字段/回信公司级统计 `[M37]` 9 条、UI v1.2 视觉重做静态回归 A/B/C/C2/C3 共 +25 条、V4.3 A 线第一波 A01–A14/C01 `test_v43_s1_acceptance` 29 条、A 线 V4.3 第二波 2A H1 任务中心接地 `test_v43_2a_h1_task_center` 31 条、2B 单批加速 `test_v43_2b_boost` 37 条（2A/2B 时 1016；A 线 S4 试跑收口 + N3/N4 审查修复 + UI 改造完成 + C01 同步后 1026；run #2 deep_probe 收口 +2 → 1028；模拟卡背调待补 +1 → **1029**）；H1 只读任务中心数据层 `workbench/test_task_center.py` **8 tests OK**（原 6 + overlap 行序 / 缺失时间 2 条）；A 线 N3/N4 审查回归 `workbench/test_review_a_fixes.py` **3 tests OK**（空 opp payload / 部分更新保留字段 / 抽屉读取合并）（H1-01 范围 / H1-02 时间 / H1-03 业务状态 / H1-04 降级 / H1-05 零副作用）；A 线 v3.4.1 + v4.0-Shadow P1/P2/P3/P4、审查修复、UI 可视化/DeepSeek 搜索兜底、雷达兜底、Phase 4.2 Autopilot 验收记录见 `00-方案/v4_0_shadow.md`）。旧基线 `tools/test_invariants.py`（**480 ✅**）、`tools/health_check.py` 保持全绿；A 线 `workbench/test_workbench.py` 当前 **1029 通过 / 0 失败**（C01 已同步 B 线满额 1 天口径；run #2 收口与背调待补回归已入）。

### 回信 / 退信只读同步（reply_sync，2026-12-22 上线）

- **链路**：已发箱只读（`sync_sent(days=30)`，`readonly + BODY.PEEK`）→ 回填 `outreach_drafts.sent_message_id / sent_at`（Sent 最终 Message-ID；Date 头转本地日期，失败回落 today；**`candidates.sent_on` 已有值也照样补 Message-ID**）→ `tools/reply_sync.py` 只读扫 INBOX + 垃圾箱（`\\Junk` / modified-UTF7「垃圾邮件」）+ `\\Archive`，按 UIDVALIDITY + last_uid 增量 → 分类优先级 `bounced > mailbox_moved > auto_ack > ooo > replied/referral`（命中候选后做正文二次分类），写入 `reply_events(confirmed=0)`；`mailbox_moved` snippet 首部带 `[迁移目标: ...]` → 工作台人工处理：普通 4 类确认入账 `feedback`（退信可选显式勾选才标 `verify_status='invalid'`）、`mailbox_moved` 确认迁移并排期重抓、`auto_ack` 忽略/标为工单回执（均不写有效回信）。
- **接口**：`POST /api/replies/sync`（先补已发 Message-ID 再拉回信 / 退信）· `GET /api/replies?status=pending|confirmed|ignored|all&event_type=bounced|ooo|replied|referral|mailbox_moved|auto_ack` · `POST /api/replies/{id}/confirm`（`action=confirm|ignore|mark_auto_ack`、`mark_invalid`；`mark_auto_ack` 单事务改写 `auto_ack + ignored=1`，不写 feedback / 不锁 Touch 2，审计 `reply_marked_auto_ack`）· `POST /api/replies/{id}/migrate`（仅 `mailbox_moved`；`BEGIN IMMEDIATE` 单事务确认 + 不写 feedback；新主域无重复则建 `source='mailbox_redirect' / status='new' / fetched=0` 候选继承 `tree_node_id / bucket`，`f_caution` 记迁移上下文；同域新邮箱置顶 `emails` 并清 `verified_on`；重复主域 409；审计 `reply_mailbox_migrated`）；`POST /api/drafts/sync-sent` 保持兼容并返回 `sent_message_id_filled`。；v2.1 新增 `POST /api/replies/reclassify`（reply_id 或 scope=empty/all，优先 reply_event_bodies 缓存或 IMAP readonly BODY.PEEK）与 `PATCH /api/replies/{reply_id}/intent`（人工改选 14 标准枚举之一，同步 action_required 与 stats）；M34 新增 `POST /api/feedback/customers/{candidate_id}/sync-history`。
- **红线**：邮箱只 readonly + BODY.PEEK，不改未读态；不自动改 `candidates.status / verify_status`；`_activity.jsonl` 不记正文；`mailbox_moved / auto_ack` 不能 confirm 写入有效回信（`mailbox_moved` 请走 `/migrate`，`auto_ack` 请忽略或 `mark_auto_ack`），且 `auto_ack` 不锁 Touch 2。
- **后台自动同步（方案 2，不注册 Hermes cron）**：工作台启动后由 FastAPI `lifespan` 起守护线程 `reply-auto-sync`，每小时第 35 分跑一轮 `sync_sent(30) → sync_manual_sent(30) → reply_sync(30)`（手动回复 Message-ID 先入库再扫回信）（复用 `tools/reply_sync_cron.run_once`，沿用 07:00 / 08:15 / 13:00 窗口保护 + 文件锁）；`tools/workbench.py` 默认开启、`--no-auto-sync` 可关；模块默认关闭（需 `JIANBING_REPLY_AUTO_SYNC=1`，防 `TestClient` / 普通 import 误连真实 IMAP）；`threading.Event.wait(到下一个 :35 的秒数)` 停机毫秒级退出；与手动「同步已发与回信」共用进程内互斥（手动在跑 → 后台当次跳过；后台占用 → 手动 409），不并发连 IMAP；单轮异常只记 `scheduler.last_error` 与 `_activity.jsonl`（`reply_auto_sync_failed`），不杀线程；`GET /api/replies` 附带 `scheduler` 状态（enabled / minute / next_run_at / last_run_at / last_ok / last_error / last_summary），反馈页「待确认回信 / 退信」卡片标题旁显示 `自动同步运行中 :35 · 上次 10:35 · 下次 11:35`。
- **首次真扫（2026-12-22 09:54，已先备份 `leads-20261222-095318-516510-before-reply-sync.db`）**：Sent 22 封全量回填（12-15 10/10、12-21 10/10、12-16 1/10、12-22 1/10），`sent_on` 新填 2 家；INBOX 30 天 2 封均为阿里系统通知、垃圾邮件 0 封 → 回信 / 转介 / OOO / 退信 0 条。
- **reply_sync v2（2026-12-25，commit f0decee）**：
  - **数据**：`reply_events` 幂等补 6 列 `intent_label / action_required / ai_summary / ticket_id / parent_reply_id / revisit_after`；仅 v2 缺列先备份 `before-reply-v2`；生产备份 `leads-20261225-121041-811654-before-reply-v2.db`，9 行历史完整保留。
  - **防断链**：Message-ID 未命中已发/跟进草稿时反查 `reply_events.message_id`；`_extract_ticket_id` 从 Ticket/Case/`[Ticket #...]`/`[#...]` 提取工单号，按 30 天内 `ticket_id` 反查回原候选/draft（`match_method='ticket_id'`）；`_strip_subject_prefix` 剥 `[Ticket #...]`、`[#12345]`、`Your ticket '...' has been received`；`_extract_fresh_body` 截断 `-- Please reply above this line --` / `##- Please type your reply above this line -##` / `On ... wrote:` / `-----Original Message-----` / 连续头块 / `>` 引用 / 平台页脚；`_AUTO_ACK_RE` 去平台名并仅匹配「主题 + fresh_body」。同线程未确认 `auto_ack` 遇新真人回复：`parent_reply_id` 指向它、同事务 `ignored=1`（保留溯源）、`ticket_id` 继承。
  - **意图**：规则直判 `bounced→system_bounce/none`、`ooo→system_ooo/none`、`auto_ack→system_auto_ack/none`、`mailbox_moved→contact_invalid/normal`；极简 `no`/`no thanks`/明确 `unsubscribe`/`remove me`/`stop emailing`/spam complaint → `risk_unsub/urgent`（0 Token）；其余 `replied/referral` 调 DeepSeek（清洗正文包 `<untrusted_reference>` 防注入），严格输出 11 类业务意图 `meeting / positive / question / referral / negotiation / catalog_only / soft_decline / hard_decline / contact_invalid / risk_unsub / risk_alert` + 3 类 `system_*`（共 14），`action_required` 固定映射，`soft_decline` 生成 60–90 天后 `revisit_after`；LLM 异常/非法枚举回落 `unclassified/normal`（v2.1 起，不再虚标 positive/referral）。
  - **API/前端**：`GET /api/replies` 增 `action_required` / `intent_label` / `group`（urgent / nurture / risk / system / all）、排序 meeting→urgent→risk_unsub→normal→none、`stats`（business_replies / high_intent_replies / system_noise_count / counts_by_group）；`_reply_dict` 透传 6 列 + `is_ticket_followup`，旧行空值按 event_type 回落；`confirm` 新增 `action=unsubscribe`（原子写 `unsubscribe_blacklist` + `feedback(退订)` + `confirmed=1`，Touch2 立即拦截），`hard_decline→无需求`、`soft_decline→时机未到`（note 带 `建议回访=`）、`payload.result` 可覆盖、真人业务 note 前置 `[intent_label]`；前端四组标签 + 全部（`status=all` 核验历史 9 条只读渲染）、意图/动作/AI 摘要/工单后续/回访日展示、`risk_unsub`「退订并拉黑」二次确认。
  - **验收**：`[M30]` 23 条 → workbench **798 通过 / 0 失败**；生产迁移备份上述、9 行保留；8787 重启 PID **36084**；浏览器实测四组标签 + 全部(9)（净有效回复 6 / 高意向 6 / 系统噪声 3）；提交 `f0decee`（5 A 线文件 +1010/−89；未 push）。
- **reply_sync v2.1 / M34 / M35（2026-12-25，f38a7dc / 19c2761 / 4febe34）**：
  - v2.1：顶部 reply-above 分隔线若前无实质正文只删分隔行；LLM 失败/非法枚举统一 `unclassified/normal`；`_MOVED_RE` 前置 `contact_invalid`；发件人不同不再机械判 referral，DeepSeek 提示补 4 组边界反例并用前 1500 字纯正文；`POST /api/replies/reclassify`（单条 / empty / all）与 `PATCH /api/replies/{id}/intent`；生产 9 条回填 Sculptdecor positive、Wheelspin hard_decline、Ottodiy contact_invalid（stats 净有效 4 / 高意向 3 / 系统噪声 4），`reclassify` 不改 `confirmed/ignored`。
  - M34：`sync_manual_sent` 只读扫 `\Sent` + `BODY.PEEK`，按 `message_id` 排除 `outreach_drafts.sent_message_id` / `followup_drafts.sent_message_id` / `customer_outbound_emails.message_id`，匹配已知邮箱或既有 Message-ID 后写入 `source='imap_sent'`；`_find_sent_draft_by_from` 扩匹配 `reply_events.from_email` / `customer_outbound_emails.recipient_email`；`POST /api/feedback/customers/{id}/sync-history` 默认 60 天忽略游标，回填企邮手动回复与漏抓来信；#863 Tronbots 补 4 封手动回复、时间线 6 封，重复点击 0 新增。
  - M35：对话消息附 `body_main/body_quoted`（原 `body` 不变），默认只渲染 `body_main`，历史引用折叠为「⋯ 展开历史引用」；`_clean_display_text` 去重重复尖括号 URL、展开 `@url:`、清 `<mailto:>`；AI 上下文优先 `body_main` 回退原 body。
- **M36 / M37（2026-12-25，d6cf250 / 5b1643e）**：
  - M36：审查 15 条（P1 3 / P2 12）全修，重点为 reply-above 分隔线上方任意非空正文即截断（含 `Yes/OK` 短回复）、手动回复 Cc 命中存实际地址、`_classify` 保留 `sender_changed`（ticket_id 异发件人）、`reclassify` 双锁 + 自动建 `reply_event_bodies`、重复 message_id 在拉全文/LLM 前去重；`[M36]` 9 条 → 885/0。
  - M37：`feedback` 新增 5 商机字段（`opp_stage/opp_need/next_action/next_follow_on/loss_reason`，缺列前 `backup_db("before-feedback-opp")`，旧行空串）；POST/GET 枚举与日期校验、最新非空阶段与 `opp_stage` 筛选；`opp_stats` 与 `/api/replies` 按 candidate_id/root_domain 去重，`pending_manual` 与 `demand_companies` 分开；`system_noise_count` 全事件口径；脱敏 9 条回放 = 8 家有事件 / 4 家真人回复 / 3 家明确需求（Tronbots / Animalmakers / Sculptdecor）；列表与抽屉商机编辑条、暂缓/关闭条件显示流失原因；`[M37]` 9 条 → 894/0。
- 完整手册见 `docs/回信退信同步-reply_sync.md`。

### Touch 2 二次轻跟进 + v3.2 工作台改版（SVG 知识图谱 / 行动卡 / 抽屉，2026-12-22 上线）

- **Touch 2 准入（v3.1 后端）**：只跟进 `outreach_drafts` 里 `sent_message_id` 与 `sent_at` 均非空的首封；按 `sent_at` 转本地日期算工作日（周一至周五，默认 `min_biz_days=5`，上限 30 自然日超窗排除），**不回落 `candidates.sent_on` / `card_date`**；7 重免打扰硬锁（任一命中即拦；2026-12-25 新增 `customer_outbound_emails` 存在工作台人工回复记录 → `customer_outbound:manual_reply`）：`reply_events` 未忽略的 replied / referral / bounced / mailbox_moved（`mailbox_moved` 永久锁、`auto_ack` 不锁；OOO 额外 +7 自然日顺延并带 `had_ooo`）、`feedback` 已有该候选 / 邮箱记录（含 `FB_RESULTS` 新增「旧箱迁移」登记的 feedback）、`unsubscribe_blacklist` 命中邮箱或 root_domain、`candidates.verify_status in (invalid, spamtrap)` 或 `status in (rejected, parked_qdd)`、已有 `followup_drafts.status in (pushed, sent, skipped)`；**另拦 `LOWER(COALESCE(bucket,''))='hard_reject'`（B 线 27bc524：已发单保留 `status='delivered'` 只改 bucket 的如 #888 也必须拦，返回 `candidate_bucket:hard_reject`）**；推箱前再实时复查（见下）。
- **生成与 QA**：复用 `tools/llm_client.py`；5 类角度 `step_cad` / `wire_custom` / `sample_spec` / `referral_nudge` / `moq_restock`；主题默认 `Re: <去前缀首封主题>`；硬门禁 `qa_check_touch2`：去签名 ≤55 词、空话黑名单、严禁首封未出现的新 SKU / 改价（SKU 识别 = 原大写严格式 ∪ 大小写无关且必含数字式：小写新 SKU `ds-r099x` 也拦，不误伤 `low-cost` / `high-torque` / `re-check`）、纯 ASCII、无外链、至多 1 个 `?` 且落结尾、保留 `Suzhi Ou` 署名；生成最多自动打回重试 2 轮，**只落 `draft` 预览，绝不自动推草稿箱**。
- **推箱与联动**：`POST /api/followups/{id}/push` 先 `precheck_push` 走 `_evaluate(today)` 二次复查（6 锁 + `ooo_pending` → `ooo_gate` + 30 天超窗 → `out_of_window`）+ QA → `backup_db("before-touch2-push")` → 同线程 APPEND（`In-Reply-To` / `References` 锚定首封 `sent_message_id`）→ 按新 Message-ID 读回确认 → 只删同收件人同 `Re:` 主题旧草稿（绝不误删首封）→ 写 `_activity.jsonl`；与 `_REPLY_SYNC_MUTEX` 互斥；`outreach_push.sync_sent` 兼容回填 `followup_drafts.sent_message_id / sent_at / status='sent'`（**三重防父子串写**：Sent 主题必须带回复前缀 `Re:/AW:/SV:/回复:` 才走 `_base` 匹配；头有 `In-Reply-To` 优先按 `in_reply_to_message_id` 校验；待写 mid 与 parent `sent_message_id` 归一化相等拒写；多行同收件人同 `Re:` 主题按 `imap_pushed_on` 为空或 `<= sent_day` 的最近一行消歧；外层 `has_fu` 传入）；`tools/reply_sync` 同时查 `followup_drafts.sent_message_id` 把 Touch 2 回信归回原 `candidate_id` / `parent_draft_id`。
- **REST API**：`GET /api/followups/eligible`（`eligible` / `upcoming` / `upcoming_items` / `blocked_summary`）· `GET /api/followups?status=` · `POST /api/followups/generate` · `PUT /api/followups/{id}` · `POST /api/followups/{id}/qa`（支持未保存的覆盖 `{subject, body}` 实时校验，`persisted=false` 不写库）· `POST /api/followups/{id}/push` · `POST /api/followups/{id}/skip`；`workbench/activity.py` 新增 `followup` 分组（`followup_generated` / `followup_pushed` / `followup_skipped` 等）；CLI `python tools/touch2.py --eligible [--db PATH] [--today YYYY-MM-DD]`（只读打印 eligible / upcoming / blocked，不传 `--eligible` 直接报 usage 错误）。
- **知识图谱 `GET /api/tree-graph`**：三层 `root → trunks → leaves`（当前 33 叶：`core` 高良率主力 / `active` 活跃现货 / `stopped` 已跑词 0 产出止损，另有预留 `sandbox` / `pending_approval` 可由 `sources.json` 声明后自动点亮）；每叶含漏斗字段（total / live / in_stock / delivered / sent / replied / pending_queries / done_queries / yield_rate）+ 下属 `queries[]`（含 `found_cnt`）+ `living_water: {status:"reserved", batches:[], events:[]}` 预留槽位（顶层同结构）；`/api/tree-and-sources` 原样保留。
- **生产迁移与运行现状（12-22 15:08 迁移 · 17:11 重启加载审查修复版 · 12-23 09:05 实测）**：`before-touch2` 备份 `02-线索/backups/leads-20261222-150839-025608-before-touch2.db`；`followup_drafts` 已就位；`/api/overview` → touch2 eligible 0 · upcoming 36 · replies_pending 0 · non_anim_terminal_stock 0 · drafts_pending_review 30（balance days 151）；`/api/followups/eligible` → eligible 0 / upcoming 36 / blocked `reply_event:referral` 3 + `feedback` 3 + `candidate_bucket:hard_reject` 1；`/api/tree-graph` → 33 叶（core 18 / active 9 / stopped 6）。首封最早 12-21 发出，5 个工作日未满前暂无 eligible（预期）。
- **v3.2 验收**：`workbench/test_workbench.py` **515 通过 / 0 失败**（v3.2 阶段 2 + 审查修复 `[M9]` 18 条：首封无 Re: 不命中 followup、父子同 Message-ID 拒写、多 parent 按 `imap_pushed_on <= sent_day` 消歧、`bucket='hard_reject'` 仍被 Touch 2 拦、小写新 SKU 拦且 `low-cost` 不误伤、`precheck_push` 拦 OOO 顺延与 30 天超窗、`ensure_touch2_migration` 缺列补修、前端 4 项静态断言）；`node --check` 0 报错；`test_invariants` 363 ✅；`health_check` ✅；8788 端到端冒烟 5 页 console 0 报错（首封审稿零回归；Touch 2 冷却中 32 + 拦截摘要；图谱 33 叶 / 6 干 + ptz 溯源抽屉；线索池 6 列 + 来源血缘；反馈子标签）。详细手册见 `docs/Touch2二次跟进-工作台.md`。

### 活水模块 v3.3 阶段 3（受控补词 + 6 词沙盒 + 全链路节点血缘溯源，2026-12-23 上线，commit dafb020）

- **迁移（幂等，缺表/缺列先 `backup_db("before-living-water")`）**：新建 `living_water_batches`（code / trigger_type / mode / target_tree_node_id / parent_tree_node_id / bucket_hint / seed_candidate_ids / hypothesis / status / decision_note / 时间戳）与不可变 `living_water_events`（batch_id / tree_node_id / query_id / stage / metric_json / note / actor / created_at）；`query_queue` 补 `batch_id`、`origin DEFAULT 'manual'`、`approval_status DEFAULT 'approved'`（旧行默认 approved，100% 向下兼容 B 线）；`tools/workbench.py` 接入 `ensure_living_water_migration()` + 启动体检「✅ 活水表就位」。
- **生成（`tools/living_water.py`）**：`propose_batch()` 两模式 — `fission`（高良率枝 kit-shop / ptz / hands-grippers / specialty-motion 的多语种/真实型号裂变，读取 P1/P2 非鬼屋终端赢家 f_what / suppliers / domain / location 或指定 seed_candidate_ids）与 `sandbox`（新垂类 6 词沙盒，必须带舵机/执行器硬锚点 + `-blog -news -amazon -aliexpress`，缺则自动补护栏）；每批 1–6 条硬上限 6；与 query_queue 精确 + 高相似（Jaccard ≥0.88 或字符相似 ≥0.90）去重；把 stopped 批次方向/词 + `agri-automation / lab-automation / fixture` 作为负向避坑注入；并行 sandbox（approved/running）≥2 时 propose / approve 返回 409 `sandbox_limit`。
- **审批与止损**：新词 `status='pending'` + `approval_status='pending_approval'` + `origin='lw_fission|lw_sandbox'` + `batch_id`（B 线 harvest_tavily 只消费 approved，代码级拦截未批词）；`approve_batch` 转 approved + 事件 approve；`edit_query` / `delete_query` 仅 proposed 批次 pending_approval 词可改删（记 `edit_query`）；`stop_batch` 把同批 pending 置 `skipped` + `approval_status='rejected'`（done 词不动），批次 stopped 并永久进入避坑黑名单；`promote_batch` 转 promoted；全程写 `living_water_events` 与 `_activity.jsonl`（`living_water` 分组）。
- **评估**：`evaluate_batch()` 沿 `batches.id → query_queue.batch_id → candidate_nodes.query_id → candidates → outreach_drafts / feedback` 精确汇总 6 段漏斗（已跑词/总词 → 抓回新域 → 快筛存活终端/存活率 → 有效邮箱 → 验活通过 → 出卡/回信）并做单 query_id 级归因；5 类诊断 `too_broad_zero_live`（≥10 域存活 0）/ `form_heavy_no_email`（存活率 ≥0.25 且有效邮 <30%）/ `duplicate_overlap`（已跑但新域 0）/ `stop_recommended`（≥4 词存活 0 或 ≥6 词存活 <2）/ `healthy_ready_promote`（非鬼屋存活终端 ≥3）；手动 `POST .../evaluate` 写 evaluate 快照事件。
- **API / 图谱 / 前端**：`GET /api/living-water/batches`（status/tree_node_id 过滤，附实时评估）、`GET /api/living-water/batches/{id}`（参考赢家 + 单条词漏斗 + 事件时间线）、`POST /api/living-water/propose`（先关 DB 连接再调 DeepSeek）、`PATCH/DELETE /api/living-water/queries/{qid}`、`POST .../approve|stop|promote|evaluate`；`/api/tree-graph` 填充真实 `living_water {status,batches,events}` 并把 proposed/approved/running/stopped 新沙盒节点挂到 `parent_tree_node_id` 树干（pending_approval=琥珀虚线、sandbox=琥珀实线、stopped=灰色）；顶部 `#living-water-badge` 为可点击按钮打开「活水控制台抽屉」；节点溯源 `#node-living` 结构化渲染；线索抽屉来源血缘显示真实 `query_id` + `LW-...`；动态筛选新增「活水补词」。
- **Touch 2 同提交小修**：`_check_locks` 查 reply_events 增加 `AND COALESCE(ignored,0)=0`（人工忽略工单不再误拦）；`_GENERIC_LOCAL_RE` 同步欧洲职能前缀 6 个 + `objednavky`（#646 Peckamodel）。
- **验收**：生产 12-23 09:57 启动迁移（备份 `02-线索/backups/leads-20261223-095734-518145-before-living-water.db`，PID 39788），8787 实测空态 / 8788 临时副本造批次走查图谱琥珀节点、控制台审批、节点溯源与线索 lineage 无异常；提交时 workbench 582/0（后 v3.4 增至 596）、test_invariants 391（B 线合并后 397）、health_check ✅。

### v3.4 写信防返工补丁（4 段式 / 反串味 / 称呼口径 + qa_warnings 透传，2026-12-23 上线，commit 011a35b）

- **Prompt 硬规（`tools/ai_draft.py` `SYSTEM_PROMPT` 第 18–20 条）**：① 强制 4 段式（P1 仅 1 句公司/产品破冰，禁止以 `I'm Suzhi Ou` 开篇；P2 仅 1 句身份 `I'm Suzhi Ou at Shenzhen BianJie Robotics` + `dispatch within 7 days` 同句；P3 型号/规格对位；P4 仅 1 句 `?` 结尾 CTA，段落空行分隔）；② 禁止跨产品嫁接扭矩/电压/重量/尺寸参数；`f_caution` 含 `非自研`/`仅经销` 时禁止把第三方经销品写成对方自研产线/工厂/品牌；③ 称呼口径：`salutation_mode == "team"` 或 `contact_name`/`recipient_name` 为空时必须 `Hi <Company> team,`，绝不直呼创始人/具名联系人。
- **上下文透传**：`_candidate_payload()` 增加 `salutation_mode`、`non_self_developed`；`_build_user_prompt()` payload 增加 `salutation {mode, contact_name, force_team, required_greeting}`（team 模式 `required_greeting="Hi <Company> team,"`）。
- **错配预警软兼容（`workbench/app.py`）**：`_draft_qa_warnings()` 通过 `getattr(outreach_push, "qa_warnings", None)` 调用；`POST /api/drafts/{id}/qa` 与 `/ai-rewrite` 响应新增 `warnings` 数组；B 线未合入 / 返回 None / 抛异常均返回 `[]`，不改变 `qa_passed` / `qa_errors`（B 线 9bc2126 合入 `outreach_push.qa_warnings(subject, body)` 后自动生效）。
- **前端（`workbench/static/index.html`）**：审稿台 QA 状态区新增 `#qa-warnings` 琥珀色 `.qa-warnings` 样式；`renderQA` 收到非空 warnings 时在状态徽章旁显示「人工复核提示（N）」胶囊并展示明细（不阻断保存，不再悄悄纯绿）；`renderRewrite` 预览同样显示提示；切换草稿/校验失败清空。
- **回归**：`[M17]` 10 条（Prompt 4 段式/反串味/称呼规则存在性、`_candidate_payload` 标记、team 覆盖具名联系人、空联系人强制 team、qa_warnings 存在/缺失/异常三态在 QA + ai-rewrite 响应、前端静态）；`py_compile` ✅ / `node --check` 0 报错；当时 workbench **596 通过 / 0 失败**、test_invariants **397 ✅**（后续累计：workbench 743/0、invariants 411 ✅）、health_check ✅；8787 已重启加载新代码（PID 41424），`POST /api/drafts/583/qa` 实测含 `warnings: []`。

### v3.4.1 A 线审查修复与回信迁移闭环（2026-12-23，commit fe8c029 / c41c14d）

- **审查 P1 全量收口（fe8c029）**：
  - `living_water.evaluate_batch`：`with_email` 仅在 `live_rows`（存活 terminal）统计，`live_rate` 按去重 `root_domain` 计算（与分母 `live_terminal` 对齐，避免同域多候选超 100%）；`promote_batch` 仅允许 `status in ('approved','running','evaluated')` 转正，拒绝 `proposed / stopped`。
  - `save_proposed_batch` / `approve_batch` 将并行 sandbox `≤2` 与 `LW-YYYYMMDD-NN` 重编放进 `BEGIN IMMEDIATE` 事务内原子复查（并发 409 `sandbox_limit`，异常回滚）；`str(q or "").strip()` 防 `"None"` 落库；`_log_activity` 透传真实 actor。
  - `tools/workbench.py`：`ensure_living_water_migration()` / `startup_health()` 校验 `living_water_batches / living_water_events / query_queue` 全列，缺列先备份再补迁移。
  - `workbench/app.py`：`/api/tree-graph` 的 `lw_by_tid` 同时索引 `target_tree_node_id` 与 `parent_tree_node_id`（去重）；`_sheet_rows()` 经 `_draft_qa_warnings()` 透传 `qa_warning / qa_status`，Excel 保持第 8 列标黄 `FFF2CC`。
  - `tools/ai_draft.py`：空公司 `force_team` 称呼回退 `Hi team,`（消除 `Hi team team,`）。
- **回信细分与旧箱迁移闭环（fe8c029 + c41c14d）**：
  - `tools/reply_sync.py`：`mailbox_moved / auto_ack` 优先级 `bounced > mailbox_moved > auto_ack > ooo > replied/referral`（命中候选后正文二次分类）；`mailbox_moved` 从全文提取新邮箱/新主域（排除 `robotreal.cn`、原发件域与社媒噪音域），snippet 头部拼 `[迁移目标: ...]`（总长 ≤200）；`_AUTO_ACK_RE` 补 5 类高置信工单特征（`ticket/case` 编号、`we have your message/email/inquiry`、按序答复、勿开新邮等；实测 Wheelspin 回执命中，Animal Makers / Tronbots 真人询盘不误伤）。
  - **接口**：`POST /api/replies/{reply_id}/confirm` 新增 `action=mark_auto_ack`（单事务改写 `event_type='auto_ack' + ignored=1`，不写 feedback、不锁 Touch 2，审计 `reply_marked_auto_ack`）；新增 `POST /api/replies/{reply_id}/migrate`（仅 `mailbox_moved`，`BEGIN IMMEDIATE` 单事务确认且不写 feedback；目标新主域无重复 → 新建 `source='mailbox_redirect' / status='new' / fetched=0` 候选并继承原 `tree_node_id / bucket`，`f_caution` 记原候选/原发件/事件/原域→新域/新邮箱；同域新邮箱则置顶 `emails` 并清 `verified_on`；目标主域已存在 409；审计 `reply_mailbox_migrated`）；`confirm` 对 `mailbox_moved / auto_ack` 拒绝入账有效回信。
  - `tools/touch2.py`：`_check_locks` 将未忽略的 `mailbox_moved` 纳入永久硬锁（同 bounced；`ignored=1` 不拦），`auto_ack` 不锁。
  - **前端**：`REPLY_TYPE_META / TYPE_LABELS` 增「邮箱迁移」「工单自动回执」；`mailbox_moved` 卡片带可编辑 `.r-mig-target` 输入框 + 「确认迁移并排期重抓」；`replied/referral/ooo` 卡片增「标为工单回执」；`FB_RESULTS` 增「旧箱迁移」（不含「回复」字样、不计有效回信率，但保存 feedback 触发 Touch 2 `feedback` 硬锁）。
  - **测试**：`[M18] / [M19] / [M20]`；`[M18]` 全部 `lw.*` 写调用补传临时 `activity_path`，清理生产 `_activity.jsonl` 15 条测试假动态（60→45 行，备份 `scratch/_activity.before-cleanup.jsonl`），并建立指纹基线 `scratch/activity_baseline.json`。
- **验收**：`fe8c029` 630/0 → `c41c14d` 638/0 → `dc74feb` **651/0**；`test_invariants 411 ✅`、`health_check ✅`、`node --check` 0 报错；生产 `02-线索/leads.db` 与 `_activity.jsonl` 整轮测试/建库前后 hash、mtime、行数零变动（基线 `scratch/activity_baseline.json` / `scratch/v40_phase1_baseline.json`）。

### v4.0-Shadow Phase 1 影子库地基 + 活水引号修复（2026-12-23，commit dc74feb）

- **活水引号安全清洗（`tools/living_water.py`）**：新增 `_quotes_balanced_for_strip()` / `_strip_wrapping_quotes()`，仅当整条词首尾被同类型引号完整成对包裹且剥离后内部引号仍平衡（短语引号落在空白边界）时才剥最外层；单边/布尔短语/不平衡原样保留：`"patient simulator" OR "medical simulation manikin" manufacturer -aliexpress`、`"a" OR "b"`、`"foo "bar baz"` 原样保留；`""a" OR "b""` → `"a" OR "b"`、`"foo "bar" baz"` → `foo "bar" baz`、`"single wrapped query"` → `single wrapped query`、`“Chinese wrapped query”` → `Chinese wrapped query`。`generate_propose_queries()` 不再使用 `.strip('"')` 单边清洗。
- **独立影子库（新建 `workbench/shadow_db.py`）**：`SHADOW_DB = 02-线索/shadow_leads.db`（`02-线索/` 已被 `.gitignore` 排除，不入 git）；`init_shadow_db(db_path=SHADOW_DB, main_db_path=MAIN_DB, sources_path=SOURCES_FILE)` 幂等建 7 张兼容基础表（`candidates / candidate_nodes / leads / query_queue` 含活水 3 列 `batch_id / origin / approval_status` `/ living_water_batches / living_water_events / usage_log`，字段与主库一致、带 `idx_candidates_root_domain` 等索引）+ 3 张 v4.0 表（`tree_nodes`、`intel_signals`、`shadow_jobs`）；从主库只读与 `tools/sources.json` 同步 `industry / ecosystem / geo` 老树基线：3 树干 + 33 叶 = **36 个 `tree_nodes`**（`INSERT OR IGNORE`，二次 init 幂等且不覆盖 `origin='user'` 新树节点）。
- **强制只读汲取**：`get_main_ro_conn()` 以 SQLite URI `mode=ro` + `PRAGMA query_only=ON` 连接主库；封装 `read_winner_candidates()`（limit=5 实测返回 5 条）、`read_feedback_node_attribution()`（7 条）、`read_stock_out_signals()`（当前主库 `stock_events` 空 → []）、`read_known_root_domains()`（1572 个 root_domain）；写入测试均抛 `OperationalError: attempt to write a readonly database`。
- **生产初始化**：已建 `02-线索/shadow_leads.db`（102400 B，11 张表含 `sqlite_sequence`，36 基线节点）；Phase 1 前后主库 `leads.db`（2232320 B）与 `_activity.jsonl` 零改动。
- **验收**：`[M21]` 覆盖引号清洗 9 例、`generate_propose_queries` 实跑、影子库字段/索引/幂等/user 树保护/只读异常/4 汲取函数；workbench **651 通过 / 0 失败**、`test_invariants 411 ✅`、`health_check ✅`、`py_compile` OK。影子库仅在 A 线地基就位，B 线脚本已支持 `--db` 隔离；Phase 2/3 已按 526c764 / 2839a51 落地（见下节）。

### v4.0-Shadow Phase 2 动态森林 + 影子活水三模式（2026-12-23，commit 526c764）

- **动态森林与树谱（新建 `workbench/shadow_trees.py`）**：
  - 彻底移除 3 棵树硬编码：`build_forest()` 从 `shadow_leads.db.tree_nodes` 动态读取全部 `level='trunk'` 树干与分支，按树干组装 `branches/leaves`；每个节点带影子库 6 段漏斗（queries → domains → live_terminal → with_email → verified_ok → drafted/replied）、`health_score` / `suggested_weight` / `weight_delta`，并只读挂载主库老节点 `delivered/sent/replied` 参考基线。
  - 预置 3 个可一键创建模板：`competitor`（竞品替代树）、`policy_expo`（政策与展会机遇树）、`spec`（特种规格需求树）；`create_tree_template()` 一次建「树干 + 首枝」。
  - 树谱管理：`create_trunk` / `create_branch`（`level='branch'`）/ `promote_node`（`sandbox→active`，所属树干仍为 sandbox 时同步升 active）/ `prune_node`（`pruned` + 原因写入 `hypothesis`）/ `update_node_weight`（0.1–3.0）/ `update_node`（改名/权重）；全部 `BEGIN IMMEDIATE` + slug `[a-z0-9][a-z0-9_-]*` 校验，重名 409。
- **影子活水三模式闭环**：
  - `fission`（老枝/已转正枝裂变）/ `new_branch`（现有树干开语义新枝）/ `new_tree`（新树干 + 首个验证枝）；并行活跃沙盒（`new_branch/new_tree/sandbox` 且 `approved/running`）上限 2（prepare / save / approve 三处校验）。
  - 跨库上下文：主库赢家 + 真实 feedback + 影子库已验证赢家；既有词去重合并主库 `query_queue` + 影子 `query_queue`；避坑合并主库 0 产出节点 + 影子 `pruned` 节点与 `stopped` 批次。
  - Prompt 升级：不强行用引号绑死 `"servo motor"` / `"actuator"` 等内部零件词，优先行业产品词 + 商业实体锚点（manufacturer / OEM / studio / Hersteller / fabricant）；内置红线（不碰 FEETECH 欧洲存量经销商、不主动开发敏感军用无人机）；复用 `living_water` 的 `_strip_wrapping_quotes` 与去重工具。
  - 原子联动：`shadow_save_proposed_batch` 在 `BEGIN IMMEDIATE` 内同写树节点（新树/新枝 `status='sandbox'`）+ 批次 proposed + `query_queue` pending_approval + `living_water_events`；`shadow_promote_batch` 仅 `approved/running/evaluated`，同事务转正批次并把目标节点/树干升 active；`shadow_stop_batch(prune_node=True)` 同事务止损并剪枝。影子活动只写独立 `02-线索/_shadow_activity.jsonl`。
- **工作台影子 API（`workbench/app.py`，全部自动 `shadow_db.init_shadow_db()` 幂等初始化）**：
  - `GET /api/shadow/forest`；`POST /api/shadow/trees`；`POST /api/shadow/trees/{node_id:path}/promote`、`.../prune`；`PATCH /api/shadow/trees/{node_id:path}`；
  - `GET /api/shadow/batches`、`GET /api/shadow/batches/{batch_id}`、`POST /api/shadow/propose`；
  - `PATCH /api/shadow/queries/{qid}`、`DELETE /api/shadow/queries/{qid}`；`POST /api/shadow/batches/{batch_id}/approve|stop|promote|evaluate`。
  - 全程不调用 `daily_card` / `outreach_push` / 任何邮件发送；现有 `/api/tree-graph` 与 `/api/living-water/*` 契约不变。
- **验收**：`[M22]` 14 条覆盖第 4 棵树 + 语义新枝 forest 动态渲染；`new_branch/new_tree` 提议→改词→批准→转正 (`sandbox→active`)；`stop(prune_node=True)` 剪枝并被下次 Prompt 避坑；主库 `query_queue` 跨库去重；生产 `leads.db` / `_activity.jsonl` 全程指纹零改动。`workbench/test_workbench.py` **665 通过 / 0 失败**、`test_invariants` **411 ✅**、`health_check` ✅、`py_compile` OK；本次 commit 3 files +1914，未 push、未重启 8787；Phase 3 见下节（2026-12-23）。

### v4.0-Shadow Phase 3 递归树谱 + 情报雷达 + 实时 Worker（2026-12-23，commit 2839a51；审查修复 186365b）

- **树谱增强（`workbench/shadow_trees.py`）**：
  - `create_branch` 支持 `parent_id` 指向已有 `branch/sub_branch/leaf`，生成 3–4 层递归 `level='sub_branch'`（如 `industry/animatronics/de-sfx → .../sound`）；`build_forest` 按 `parent_id` 递归组装，节点保留 `direct_metrics` + `aggregate_metrics`（别名 `metrics_with_children` / `metrics_including_children` 与 `funnel_with_children`），漏斗向上汇总到父枝与 trunk；孤儿按原 `trunk` 身份分别合成树干。
  - 剪枝分型：`prune_node(..., prune_type=...)` 支持 `pruned_query`（仅把失败查询词写入 `lexical_avoid_queries` 词法避坑，不封杀赛道，可换词路重试）与 `pruned_niche`（进入 `shadow_pruned_nodes` 赛道避坑，Prompt 自动规避）；`shadow_stop_batch` 同步支持 `prune_type`；`pruned_query` 不被转正/裂变硬拒，`pruned_niche` 需 `wake_node` 唤醒。
  - `evaluate_batch` 新增 `lone_star_buds`（整枝不达标但单条 query 命中 ≥1 存活终端/有效邮箱/验活，输出 query_id、查询词、candidate_ids）并写入事件；新增 `graft_bud`（孤星芽嫁接新枝/子枝 sandbox，附 `seed_candidate_ids` 与 `[graft]` 溯源）、`wake_node`（`pruned_query/pruned_niche → sandbox` + 审计，可关联 `signal_id`）。
- **外部情报雷达（新建 `tools/intel_radar.py`）**：
  - 4 路信号汇聚：断货只读（`read_stock_out_signals`）、政策供应链（Tavily 2 查）、行业展会（Tavily 2 查）、旧树赢家 + feedback 复盘；Tavily 硬上限 4 次；按 `url` 或 `source_type+title` 去重；`dry_run` 不写库；写 `intel_signals`。
  - `propose_from_signal`：结合外部信号 + 旧树赢家/feedback + 避坑/既有词，起草 `new_tree / new_branch / wake_dormant`（附原文链接、五问假设、最多 6 条去重词），仅落 `proposed` + `query_queue.pending_approval`；已 `proposed` 信号在调 LLM 前 409 拒绝；`intel_signals.status='proposed'` 与批次/节点/查询通过 `shadow_save_proposed_batch(..., before_commit=...)` 同一 `BEGIN IMMEDIATE` 事务提交，失败整体回滚。
  - 外部内容进 Prompt 前清洗控制符/伪标签/限深限量，并包进 `<untrusted_reference>`，system 显式声明只可当数据不可当指令；Tavily 失败/缺 key、主库只读异常写入返回 `warnings` 数组并标 `degraded: true`（Phase 4 状态栏可透出）；`run_radar_scan(..., llm_fn=None)` 保留签名并注释当前 scan 不调用 LLM。
- **实时 Worker（新建 `workbench/shadow_worker.py`）**：
  - `tools/workbench.py` 新增 `--no-shadow-worker`（默认 `JIANBING_SHADOW_WORKER=1`）；8787 FastAPI lifespan 挂载 `shadow-worker` 守护线程；独立锁 `02-线索/.shadow_worker.lock` 串行消费 `shadow_jobs`（`queued → running → done/failed`），分段日志/耗时写 `log_text/result_json`，审计独立 `_shadow_activity.jsonl`；无任务早退也关闭 DB 连接。
  - `run_batch`：`harvest_tavily.py --db shadow --exclude-db leads.db --batch-id N` → `enrich_candidates --db shadow --limit 60` → `classify --db shadow --write` → `deep_probe --db shadow --write` → `email_hunt --db shadow --limit 30` → 影子库 DeepSeek 轻量背调（`f_what/f_hook/f_pain`，单批 ≤15）→ `evaluate_batch`（含孤星芽诊断）；runner 返回 `None` 或 `returncode=None` 判 `rc=-1` 失败。
  - `verify_surplus`：15:00–23:30 时段门禁（10:00 拦 / 16:00 放）、实时读 3 把 Reoon Key 日额合计 `≤10` 熔断跳过、执行 `verify_api.py --db shadow --phase a --daily-only --reserve-daily 10 --budget 12`（绝不动 instant/Hunter）、完成后回刷批次漏斗；每日 15:30 幂等自动入队。
  - `radar_scan`：每周一/四 10:30 或手动入队调用 `run_radar_scan`。
- **工作台影子 API（`workbench/app.py`，全部自动 `init_shadow_db()`）**：
  - 新增 `POST /api/shadow/trees/{node_id:path}/graft|wake`、`POST /api/shadow/radar/scan`、`POST /api/shadow/radar/signals/{id}/propose`、`GET /api/shadow/radar/signals`、`POST /api/shadow/batches/{id}/run`、`GET /api/shadow/jobs` / `{job_id}`、`POST /api/shadow/verify-surplus`、`GET /api/shadow/status`。
  - `POST /api/shadow/batches/{id}/approve` 支持 `run_now`（批准后立即入队 `run_batch`）；`prune` 接收 `prune_type`；`graft` `source_query_id` 非整数返回 400；`radar/scan` 字符串布尔正确解析；不调用 `daily_card` / `outreach_push` / 发信；现有 `/api/tree-graph` 与 `/api/living-water/*` 契约不变。
- **验收（含审查修复）**：
  - Phase 3 首版 `[M23]` 20 条 → workbench **685 通过 / 0 失败**；OCR 4 组审查 14 条（无 P0）→ 修复 7 条 P1 + 6 条 P2 并新增 12 条回归断言 → **697 通过 / 0 失败**。
  - `tools/test_invariants.py` **411 ✅**、`tools/health_check.py` ✅、`py_compile` OK；生产 `leads.db` / `_activity.jsonl` / 已存在的 `_shadow_activity.jsonl` 全程指纹零改动。
  - 提交：`2839a51`（Phase 3，6 files +2491/−78）+ `186365b`（审查修复，5 files +385/−89）；未 push、未重启 8787（留待 Phase 4 视图完成后统一验收重启并推送）。

### v4.0-Shadow Phase 4 影子实验室 + 人工晋升 + 审查修复 + 可视化树谱（2026-12-23 / 12-24，commit 37bbd51 + dbd4f79 + 1e5cdb5）

- **虚拟模拟卡池与人工晋升（新增 `workbench/shadow_cards.py` + `workbench/shadow_db.py` 补表）**：
  - `shadow_promotions` 追踪表幂等建表；`list_shadow_cards()` 纯只读（`shadow_leads.db` + `get_main_ro_conn()` 主库只读比对），过滤 `fetched=1` / 非 rejected·parked_qdd / `f_what` 非空，支持 `tree_node_id / verified_only / promoted=all|unpromoted|promoted / bucket / limit`；字段含公司、域名、国家、树谱血缘、桶位、`f_what/f_hook/f_pain/f_caution`、联系人与职位、公开邮箱、Reoon 验活状态与邮箱、`already_in_main / promoted / main_candidate_id / promoted_at`。
  - `promote_shadow_card_to_main()`：API 层 `confirm === true` 强制；硬门禁（非拒绝/搁置、`root_domain` 非空、`f_what/f_hook/f_pain` 齐全、禁区地区（中/俄/伊/朝等）、飞特欧洲存量经销商/敏感军用无人机红线）；主库 `file_lock + BEGIN IMMEDIATE` 二次查重 candidates `root_domain/domain` + leads `domain`，重复返回 409 附已有 ID；白名单写入固定 `source='shadow_promoted'`、`handle='shadow:'+root_domain`、`fetched=1`、`status='enriched'`、`delivered_on/sent_on=NULL`，note 带 `[shadow_promoted sid=... node=...]`，同步 `candidate_nodes`；主库提交成功后写 `shadow_promotions` 与独立 `_shadow_activity.jsonl`。
  - API：`GET /api/shadow/cards`、`POST /api/shadow/cards/{id}/promote`、`GET /api/shadow/activity`（最近 50 条，文件缺失返回 `[]`）。
- **工作台「影子实验室（Shadow）」独立视图（`workbench/static/index.html`）**：
  - 顶部隔离横幅「影子试跑态 · 独立库 shadow_leads.db · 仅验证不出卡 · 主轨零影响」；实时状态栏（Worker/队列/Reoon 3 Key 日额 vs 底仓线/15:00–23:30 窗口/warnings）、动态森林与活水控制台、外部情报雷达、虚拟模拟卡池（晋升二次确认明确唯一写主库动作，晋升后交由 Hermes 正常排卡、不会立即发信）。
  - **2026-12-24 UI 优化（commit 1e5cdb5）**：动态森林改为 SVG 左→右递归树谱（root → trunk → branch/sub_branch/leaf，滚轮缩放 / 拖空白平移 / 点击节点右侧精简详情与操作），支持**节点拖拽**（连线实时重绘、「重置节点布局」可恢复）；提议表单 / 批次详情 / 卡片完整字段收进折叠区，默认只展示 4–5 个关键指标；状态/模式/层级/桶位/验活/任务/信号/剪枝类型与 `f_what（做什么）`、`f_hook（切入钩子）`、`f_pain（痛点）` 等统一「英文（中文）」。
- **Phase 4 审查修复（`dbd4f79`）**：OCR 分 3 组审查 4 文件 11 条（无 P0）→ 修 P1 2 条（红线扫描覆盖 f_pain 等全内容字段；按钮失败恢复可重试）+ P2 8 条（否定句窗口/子句边界/不代理·do not 等词；删 `_is_verified` 死代码；`list_shadow_cards` SQL 下推 LIMIT/排序/promoted 过滤 + 只查返回行关联；递归深度防护 2 处；`diagnostic_codes` 数组防护；`batch-approve/batch-promote` 二次确认；activity 双形状兼容）；`confirm` 加函数签名一条按 Phase4 规格保留（API 层强制）。
- **验收**：
  - `workbench/test_workbench.py`：`[M24]` 覆盖卡池过滤/主库只读比对/晋升 400·404·409/白名单字段/审计/`shadow_promotions`/生产指纹；M24-UI 覆盖 SVG 树谱、翻译、节点拖拽与前端防护 → **723 通过 / 0 失败**；`test_invariants 411 ✅`、`health_check ✅`、`py_compile` / `node --check` OK。
  - 8787 于 12-24 11:39 重启加载 Phase 4 修复代码（监听 PID `38288`）；线上 `/api/shadow/status|forest|cards|radar/signals|activity`、`/api/overview`、`/api/replies` 全 200；12-24 09:12 雷达巡检已生成首条 `proposed（待审批）` 提案 `LW-20261224-01`（new_tree（新树）竞品替代树 · 4 词，未人工批准未消耗采集额度）；浏览器实测树谱渲染 38 节点、节点拖拽连线跟随。
  - 提交：`37bbd51`（Phase 4，5 files +1715/−3）+ `dbd4f79`（审查修复，3 files +121/−49）+ `1e5cdb5`（Shadow UI 可视化/拖拽，2 files +581/−144）；未 push。

### Shadow DeepSeek Search 兜底 + 总控驾驶舱改版 + 审查修复（2026-12-24 晚，commit 4c902e8 + c82832f）

- **Shadow WebSearch 兜底（新增 `workbench/shadow_websearch.py`）**：Tavily 432 时 `harvest_tavily` 退出 rc=3，`shadow_worker.run_batch_job` 自动调用 `shadow_websearch.py --db shadow --exclude-db main --batch-id N`；兜底改走工作台同源 **DeepSeek API Search** `POST https://api.deepseek.com/v1/tools/search`（`llm_client.get_config()` 的 `DEEPSEEK_API_KEY / LLM_BASE_URL`，返回 `served_by=deepseek_search`；首版误接 Hermes `web_search_tool` 已按用户指正替换）；复用 harvest 的取词/主域/过滤/写库口径，只写影子库；失败保持 pending 并可重试；`harvest rc=3` 兜底成功后继续后续 4 步，失败批次回写 `failed`（不再卡 running），`failed` 批次允许重新审批重试，已消费完查询词（pending=0）重试跳过 harvest；`enrich_candidates` 超时放宽 1800s。实测 `_deepseek_search` 0.58s/5 条；临时影子库 CLI 造 5 新域名；批次 `LW-20261224-01/02` 重跑完成 `evaluated`（影子候选 57 家、模拟卡 14 → 当前 27 张，`LW-20261224-03` 用户新批运行中）。
- **总控驾驶舱 UI 改版**：动态懒加载（首屏不拉 `/api/activity`，进入视口或点「加载最近动态（20 条）」加载；`offset` 分页每页 20，加载更多/滚动自动加载；失败保留列表或显示重试）；3 日报告修复 `\r\r\n` 双换行（根因：后端 read_text 变成行间空行 → 105 个单行表拆坏）→ 后端归一化 + 前端解析兼容 + 表格 separator 对齐（数字右对齐 `md-right`），现 8 张完整表；报告 `##` 章节 `<details class="md-sec">` 默认折叠（8 章节点击展开）；余额跳过 NA 采样点、今日点用实时 quota（daily/instant）覆盖、刷新按钮显示「刷新中…」并更新摘要。
- **晚间 OCR 审查修复（`ocr -c 4c902e8` 分 3 组，13 条：0 P0 / 4 P1 / 9 P2，全部修复，commit c82832f）**：P1 `_read_balance` 缺 key3 旧 5 列格式按 0 保留；动态翻页失败保留列表+重试按钮；滚动监听 `activityCardInView()` 防隐藏页触发；`state.activity.failed` 防失败后滚动重试风暴；P2 `shadow_websearch` 删 `os`/去不可达 raise/日志运算符优先级；`shadow_worker` sqlite 异常写日志；`app._to_float` 死代码删除；额度副标题 `q.ok=false` 显示查询失败且标「今日沿用历史值」；报告空行不合并相邻两表。
- **验收**：`workbench/test_workbench.py` **743 通过 / 0 失败**（含 M25 9 条、M26 10 条）；`test_invariants 411 ✅`、`health_check ✅`、`py_compile` / `node --check` 0、`git diff --check` 0；8787 监听 PID **38812**（18:40 重启）；浏览器实测动态 `0→20→40`、报告 8 章节默认 `open=0`、首表 18 行数字右对齐、额度副标题 `daily=59 / instant=197`；提交 `4c902e8`（6 files +923/−74）+ `c82832f`（审查修复，5 files +83/−38）。


### 情报雷达 DeepSeek Search 兜底（2026-12-24 晚，commit 47bb84c）

- `tools/intel_radar.py` 新增 `_deepseek_search()`（复用 `workbench.shadow_websearch._deepseek_search`）并重写 `_default_tavily()`：Tavily 全部 Key 432/异常或未配置 Key 时自动降级 DeepSeek Search（`POST {LLM_BASE_URL}/v1/tools/search`），保留 `MAX_TAVILY_CALLS=4` 与 `dry_run` 只读约束；4 路信号汇总返回新增 `search_fallback_calls`；降级成功标记 `_backend=deepseek_search` 并写 warning，Tavily 正常不触发降级，DeepSeek 也失败返回空不抛异常。
- 实测 `python tools/intel_radar.py --scan --dry-run`：`tavily_calls=4 / search_fallback_calls=4 / generated=16 / inserted=0 / by_source_type={'policy':8,'expo':8}`，`leads.db`、`shadow_leads.db` sha256 前后一致；`[M27]` 5 条回归 → workbench 748/0；提交 `47bb84c`（仅 `tools/intel_radar.py` + `workbench/test_workbench.py`，B 线 `mode.json`/`test_invariants.py` 未暂存）。

### Phase 4.2 Autopilot 全自动闭环 + 定时窗口补跑 + 质量门禁（2026-12-24 深夜，commit 596e8cc）

- **定时漏跑修复**：`maybe_enqueue_scheduled_jobs` 由单分钟精确匹配改为窗口补跑——`verify_surplus` 15:30–23:00 内且当日未入队即补跑；`radar_scan` 10:30 后且当日未入队即补跑（默认每日一次，`JIANBING_RADAR_WEEKDAYS=0,3` 可配工作日）；保持同日幂等。
- **配置**：`shadow_settings`（`autopilot_enabled=false` / `max_auto_batches_per_day=2` / `max_auto_queries_per_day=8` / `auto_prune_zero_live=true`）+ `GET/POST /api/shadow/autopilot`；预算按当日 `actor='autopilot'` 的 approve 事件统计批次数/词数，熔断后不再起草或审批。
- **4 段自动接力（`autopilot_tick`，Worker 轮询与任务收尾触发，全部 `actor=autopilot`，只写影子库）**：
  1. 情报 Top1（优先级 `stock_out > policy/expo > winner_review`）→ 自动起草 proposed（单次 ≤4 词；`new_tree` 撞已有树干自动降级 `new_branch`，分支撞名自动后缀重试）；
  2. proposed → 自动审批 `shadow_approve_batch(..., actor="autopilot")` 并入队 `run_batch`（受日预算与 `MAX_ACTIVE_SANDBOX=2` 约束）；
  3. run_batch 评估后，若 `verify_surplus_gate` 放行且本批有存活终端 + 公开邮箱，自动入队一次 `verify_surplus`（严格 `--phase a --daily-only --reserve-daily 10 --budget 12`，不动 instant/Hunter）；
  4. 自动批次 `queries_done >= 3` 且 `live_terminal == 0` → 自动 `shadow_stop_batch(prune_node=True, prune_type="pruned_query", actor="autopilot")`，写入避坑词并释放槽位。
- **质量门禁**：影子评估/卡池只读过滤同行原厂（lewansoul / hiwonder / feetech / dspower / fashionstar / yfrobot / sinoedtech）、门户/展会/目录/新闻站（robotspoint / humanoidmaxalliance / ces2026 等）与空壳无标题无邮箱站；被拦项不计 `live_terminal`、不进默认模拟卡池、禁止晋升；`evaluate_batch` 绿灯门槛收紧为 `live_terminal>=2 + with_email>=1 + verified_ok>=1`，未验活输出 `ready_state=awaiting_verify` / `green_light=false`（不再凭 non_anim 数量误亮 `healthy_ready_promote`）。
- **工作台 UI**：状态栏顶部新增 Autopilot 开关、今日配额进度（已跑 X/2 批 · Y/8 词）、「立即巡检并自动种树」按钮（一次性 1 批 / 4 词，不改长期开关）；批次卡显示 `ready_state` 徽章；人工晋升唯一入口不变，无自动晋升逻辑。
- **验收**：`[M28]` 14 条（窗口补跑、配置/API、预算熔断、Top1 优先级、全链 radar→propose→approve→run_batch→verify、已有树干降级、噪音过滤、绿灯门槛、0 存活止损、主库副本 sha256 零改动）→ workbench **767 通过 / 0 失败**；`py_compile` / `node --check` / `git diff --check` 0；`test_invariants` 本轮 416✅/1❌（失败项为 B 线进行中的 DeepSeek Search 配置检查，非 A 线）；8787 重启 PID 18892。
- **实测**：21:20–22:14 第一轮 1 批小预算——`job #11 radar_scan` 新增 16 信号 → autopilot 自动起草+审批 `LW-20261224-04`（`new_branch`，4 词）→ `job #12` enrich 1800s 超时 failed（已把 enrich 超时放宽 3600s）→ `job #13` 重试成功 evaluate（queries_done=4 / live_terminal=0）→ autopilot 自动 stop + 节点 `policy_expo/expo-medsim` → `pruned_query`（decision_note 记录 4 条避坑词）；该批 0 存活未触发 verify，verify 自动链由 M28 单测覆盖。22:36 开关启用后自动生成/批准 `LW-20261224-05`（`policy_expo/eu-robotics-adoption`）job #14 running（22:41 快照：今日自动用量 2/2 批 · 8/8 词）。**遗留优化项（下一轮）**：Worker 启动初始化清理 `shadow_jobs.status='running'` 僵尸任务（如 job #9）并回退对应批次状态，释放卡槽。

### A 线代码审查修复 11 条（2026-12-25，commit 4224a73）

- 范围 `4c902e8..d64ee45`（上一批修复 + 本轮 47bb84c / 596e8cc），OCR 分 3 组审 8 个 A 线代码文件共 12 条（0 P0 / 3 P1 / 9 P2）；按拍板修 11 条，P2-8 `fetch_lim` 分批取暂缓。
- P1：`_autopilot_safe_slug` 仅允许 ASCII（中文标题不再触发 `bad_slug` 死循环）；门户词根拆分为「域名全量 + 标题内容站词」（`Steve Jobs Robotics` / `ABC Financial` 不误杀，`automation-list` / `robottoday` 仍拦）；`renderShadowAutopilot(null)` 保留旧开关/配额（GET 瞬时失败不翻回关闭）。
- P2：`evaluate_batch` 异常记 `verify_skipped_evaluate`；`shadow_settings` 拒 `None`/非整数 float/布尔整型、删不可达分支；噪音域名单去掉 peer 已覆盖 3 项；门户 regex 单次绑定 `m`；FEETECH 红线优先于噪音原因；JS 删除重复 `job_queued` 键。
- 验收：`[M29]` 8 条 → workbench **775 通过 / 0 失败**；`py_compile` / `node --check` / `git diff --check` 0；8787 重启 PID 35476（后由 reply_sync v2 重启替换为 36084）；提交 `4224a73`（6 workbench 文件 +174/−17；未 push）。

### reply_sync v2 智能意图分级 + 工单二封 + 一键退订（2026-12-25，commit f0decee）

- 详细规则见上方 `reply_sync` 小节与 `docs/回信退信同步-reply_sync.md`；验收 `[M30]` 23 条 → workbench **798 通过 / 0 失败**；生产迁移备份 `leads-20261225-121041-811654-before-reply-v2.db`（9 行保留）；8787 PID 36084；浏览器四组 + 历史 9 条实测正常。
- 提交 `f0decee`（`workbench/db.py` + `tools/reply_sync.py` + `workbench/app.py` + `workbench/static/index.html` + `workbench/test_workbench.py`，5 files +1010/−89；未带入 B 线、未 push）。
### 销售反馈客户对话 + 人工确认 SMTP 回复（M5，2026-12-25，commit d27c6c2 + 审计收口）

- **列表**：`GET /api/feedback` 增 `date=YYYY-MM-DD`（按 `delivered_on`，缺省回退 `card_date`/`sent_on`）与 `q` 搜索（公司/邮箱/域名/主题/节点/地区/hook_type），返回 `dates` / `date_counts` / `total_all` / `total_filtered`；前端出卡日期下拉（带每日数量）+ 防抖搜索框 + 重置。
- **客户会话**：`GET /api/feedback/customers/{id}/conversation` 聚合首封开发信 / Touch 2 / `reply_events` 客户来信 / 工作台人工回复 + 背调字段（`f_what / f_hook / f_pain / f_caution / f_timing / f_supplier`、联系方式、验活/归属、Hunter、Leads 线索库、销售反馈历史）；来信只存 200 字摘要，首次打开用 IMAP `readonly + BODY.PEEK[]` 拉完整原文并缓存 `reply_event_bodies`（失败降级摘要并提示）；UI 按时间线展示，长文可展开，打开自动滚到最新。
- **AI 生成回复**：`POST /api/feedback/customers/{id}/ai-reply` 调 DeepSeek，携带背调 + 最近 12 封邮件；外部正文包 `<untrusted_reference>` 并附注入禁令；只返回可编辑的 `{subject, body, rationale}`，**不自动发送**；缺 Key 400 不静默降级。
- **人工确认发送**：`POST /api/feedback/customers/{id}/mail-reply` 必须 `confirm: true`；校验收件人为已知邮箱、退订黑名单拦截、`client_token` 幂等；构造 `From/To/Subject/Date/Message-ID`，有历史来信自动写 `In-Reply-To`（最近来信）与 `References`（前序 `in_reply_to` + 最近来信），无来信回退首封已发 `sent_message_id`；SMTP 465 SSL（或 587 STARTTLS）单封发送；成功后 IMAP `APPEND \Sent` 归档。
- **半成功处理**：SMTP 已投递但 IMAP 归档失败 → 仍插入 `customer_outbound_emails`（`archived_sent=0` / **`archive_ok=0`** / `archive_error`），返回 200 + 前端 `warn` 警告与消息徽章「已发送但归档失败」；**绝不回滚为未发送**；同 `client_token` 重试返回 duplicate 且不再发 SMTP。
- **Touch 2 防撞车**：`tools/touch2.py::_check_locks` 检查 `customer_outbound_emails`（表存在且该候选有人工回复记录）→ 追加免打扰锁 `customer_outbound:manual_reply`，避免重复跟进。
- **回信闭环**：`tools/reply_sync.py::_find_sent_draft_by_mids` 末级反查 `customer_outbound_emails.message_id`，客户回复工作台邮件自动挂回原候选（`match_method='in_reply_to_chat_reply'`）。
- **迁移与验收**：`customer_outbound_emails` / `reply_event_bodies` 幂等迁移（缺表备份 `before-customer-chat`；旧表补 `archive_ok` 备份 `before-customer-chat-archive-ok`）；真实 SMTP 自检向 `suzhi@robotreal.cn` 本人发送并在 INBOX/Sent 确认（测试邮件留在邮箱）；`[M5]` 覆盖筛选/搜索、会话原文缓存、AI 提示注入与缺 Key、confirm/白名单/黑名单、线程头、归档失败半成功与幂等、Touch 2 锁；workbench 最终 **876 / 0**。
- **M34 企邮手动往来与历史回溯**：`sync_manual_sent` 扫 `\Sent` 入库 `source='imap_sent'`；`source` 列迁移先备份 `before-outbound-source`；`POST /api/feedback/customers/{id}/sync-history` 默认 60 天、忽略 `imap_cursors.last_uid`，聊天抽屉「🔄 同步历史邮件」按钮；#863 实测补 4 封企邮手动回复，时间线 6 封（首封 + shannan@ 首回 + 4 封手动回复），重复点击 0 新增。
- **M35 历史引用折叠与展示清洗**：`_split_body_and_quote` 拆 `body_main/body_quoted`（不改库内正文），`_clean_display_text` 清重复 URL/mailto；前端默认只展示 `body_main`，引用折叠在浅灰缩进区块；AI 上下文优先 `body_main`。
- **红线**：仅工作台 1 对 1 客户对话人工确认后启用 SMTP；冷开发首封 / Touch 2 / 影子轨仍严禁 SMTP 直发。

### ai_draft 3 项写作防呆（M32，2026-12-25，commit c99517f）

- 称呼：`force_team` 且公司名按词边界含 `team` 时 `Hi <Company>,`（如 `Hi RC Team Modelisme,`），不再重复追加 team；其他情况仍 `Hi <Company> team,` / 空公司 `Hi team,`。
- 防水：SYSTEM_PROMPT 新增规则 21，SKU `waterproof=true` 统一用 `waterproof`，仅 SKU 明确 `ip_rating` 时原样使用，严禁编造 IP65/67/68 或与 `sealed` 混用；非防水禁写。
- 规则 16 强化：只允许引用 `payload.candidate`（`f_what/f_hook/f_pain/f_timing/f_supplier/f_caution`）或当前草稿中实际出现的产品/项目/作品/客户/奖项名，禁止凭记忆补上下文外案例。
- prompt payload `allowed_skus` 软透传 `ip_rating`（有则 trim，缺字段安全省去）、`waterproof` 归一布尔；`[M32]` 6 条。

## 免费核查渠道（德国及部分欧盟）

| 渠道 | 能查什么 | 费用 | 本机可达 |
|---|---|---|---|
| handelsregister.de | 注册资本、董事、经营范围、破产裁定 | 完全免费（2022-08 起） | 否（超时） |
| northdata.com | 上面数据的聚合 + 关联公司 + 状态（✝︎=已注销） | 基础免费 | 是 |
| unternehmensregister.de | 年报、破产公告 | 多数免费 | 是 |
| **Companies House（英国）** | **SIC 行业代码**、董事、审计报表、股本变动 | **完全免费** | 是 |
| **GitHub API** | 开源项目 commit author 邮箱 | 免费 | 是 |

> ⚠️ **North Data 的坑**：详情页会渲染一段**图例**（列出所有可能的登记变更类型和状态词）。
> 多翻几家公司，如果这段文字完全一样，就是图例不是数据。
> **真实数据（实体清单、✝︎ 注销标记）在搜索结果列表里。**
