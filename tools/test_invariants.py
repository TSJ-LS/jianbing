"""
业务不变量回归测试

为什么要有：今天（2026-12-14）连修了四处逻辑，全是「改对了但没东西守着」的类型 ——
下次改动很容易又退回去，而卡面上看起来只是「职位不对」，不容易第一时间发现。

这里把每条修复固化成一个断言，跑一次 3 秒：
    python tools/test_invariants.py

覆盖：
1. 选人优先级：采购/供应链 > 运营 > 高管(CEO>CTO>Director)
2. 双联系人：主=最对口，次=另一个角色族；没有合适的不硬凑
3. 邮箱格式校验：拒绝版本号串、拒绝缺 TLD
4. 额度熔断：按查询次数计，不按公司数
5. 归属解析：正例抽得出、反例抽不出
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

FAILED = []


def check(name, cond, detail=""):
    print(f"  {'✅' if cond else '❌'} {name:<44}{detail}")
    if not cond:
        FAILED.append(name)


def person(email, position, seniority="senior", conf=80, first="", last=""):
    return {"email": email, "position": position, "seniority": seniority,
            "confidence": conf, "first": first, "last": last, "type": "personal"}


def main():
    import hunter
    import daily_card as dc
    import ownership_check as oc

    # ── 1. 选人优先级 ───────────────────────────────────
    print("\n[1] 选人优先级")
    pool = [
        person("ceo@x.com", "Chief Executive Officer", "executive", 99),
        person("cro@x.com", "Chief Revenue Officer", "executive", 98),
        person("ops@x.com", "Operations Manager", "senior", 97),
        person("scm@x.com", "Supply Chain Manager", "senior", 60),
        person("hr@x.com", "Hr Manager", "senior", 99),
    ]
    primary, second = hunter.pick_two(pool)
    check("主联系人取采购/供应链（不是 CEO/HR）",
          primary and primary["email"] == "scm@x.com", primary["email"] if primary else "-")
    check("次联系人取高管（CEO 优先于 CRO）",
          second and second["email"] == "ceo@x.com", second["email"] if second else "-")
    check("HR 不进候选", all("hr@" not in (p["email"] if p else "") for p in (primary, second)))

    check("exec_rank: CEO < Director",
          hunter.exec_rank("Chief Executive Officer") < hunter.exec_rank("Director of Clinical Services"))
    check("exec_rank: CEO < 其他 Chief",
          hunter.exec_rank("Chief Executive Officer") < hunter.exec_rank("Chief Revenue Officer"))
    check("buyer_rank: Supply Chain < Operations",
          hunter.buyer_rank("Supply Chain Manager") < hunter.buyer_rank("Operations Manager"))

    # ── 2. 不硬凑第二个 ─────────────────────────────────
    print("\n[2] 不硬凑第二个联系人")
    single = [person("only@x.com", "Supply Chain Manager")]
    p1, s1 = hunter.pick_two(single)
    check("只有一个合适的人 → 次联系人为空", s1 is None, str(s1))
    only_hr = [person("hr2@x.com", "Human Resources Manager"), person("mk@x.com", "Marketing Manager")]
    p2, s2 = hunter.pick_two(only_hr)
    check("只有 HR/市场 → 不产生次联系人", s2 is None)

    # ── 3. 邮箱格式校验 ─────────────────────────────────
    print("\n[3] 邮箱格式校验")
    good = ["james.hunt@covvi.com", "a@b.co", "x.y+z@sub.example.org"]
    bad = ["intl-segmenter@11.7.10", "rspack@1.6.8", "no-at-sign.com", "a@b", "a@b.c"]
    check("合法邮箱全部通过", all(dc.is_email(x) for x in good))
    check("版本号串/缺 TLD 全部拦下", not any(dc.is_email(x) for x in bad))

    # ── 4. 额度熔断按查询次数 ───────────────────────────
    print("\n[4] 额度熔断")
    src = Path(hunter.__file__).read_text(encoding="utf-8")
    check("存在查询次数上限常量 MAX_SEARCHES", "MAX_SEARCHES" in src)
    check("按 spent 累计而非按公司数", "spent += org" in src or "spent += used" in src)
    check("domain_search 返回消耗计数", src.count("return good, [], used") == 1)

    # ── 5. 归属解析 ─────────────────────────────────────
    print("\n[5] 归属解析")
    check("正例：acquired by",
          oc.parse_parent("Inertial Labs was acquired by VIAVI Solutions.", "Inertial Labs")
          == ["VIAVI Solutions"])
    check("正例：a X Company",
          oc.parse_parent("Inertial Labs, a VIAVI Solutions Company", "Inertiallabs")
          == ["VIAVI Solutions"])
    check("反例：无关历史句",
          oc.parse_parent("In 1989, it was renamed and settled in Naples.", "Everaxis") == [])
    check("反例：本公司收购别人不算被收购",
          oc.parse_parent("Everaxis acquires 2G Engineering.", "Everaxis") == [])

    # ── 6. 门禁字段 ─────────────────────────────────────
    print("\n[6] 出卡门禁")
    cap = Path(dc.__file__).read_text(encoding="utf-8")
    check("门禁要求 f_what + f_hook + f_pain 三字段",
          "COALESCE(f_what,'')<>'' AND COALESCE(f_hook,'')<>'' AND COALESCE(f_pain,'')<>''" in cap)

    # ── 7. 2026-12-14 审查修复 ───────────────────────────
    print()
    print("[7] domain_search 不再崩 + 不对口职能剔除")
    # WRONG_WORDS 曾被引用却从未定义 → 某域返回邮箱就 NameError，
    # fill / repick / domain 三条命令全崩，py_compile 查不出来。
    _orig_fetch = hunter._fetch
    try:
        def _fake(dom, **kw):
            if kw.get("decision_maker"):
                return [person("james@x.com", "Supply Chain Manager"),
                        person("hr@x.com", "HR Manager")]
            if kw.get("department") == "procurement":
                return [person("buyer@x.com", "Purchasing Manager")]
            return []
        hunter._fetch = _fake
        _people, _gen, _used = hunter.domain_search("example.com")
        check("返回邮箱时不再 NameError", True)
        check("不对口职能(HR)被剔除",
              all("HR" not in (x.get("position") or "") for x in _people))
        check("真实查询次数被计数(应为2)", _used == 2, "used=%d" % _used)
    except Exception as _e:
        check("返回邮箱时不再 NameError", False, "%s: %s" % (type(_e).__name__, _e))
    finally:
        hunter._fetch = _orig_fetch

    print()
    print("[8] 出卡配比：渠道配额必须留得住 + 渠道单日硬上限 4")
    _r, _pt, _pc = dc.apply_ratio(list(range(8)), list(range(8)))
    check("终端8+渠道8 -> 6:4（渠道安全垫不被挤掉）",
          len(_pt) == 6 and len(_pc) == 4, "%d:%d" % (len(_pt), len(_pc)))
    _r, _pt, _pc = dc.apply_ratio(list(range(12)), list(range(8)))
    check("终端12+渠道8 -> 渠道仍留 4 个配额",
          len(_pc) == 4, "%d:%d" % (len(_pt), len(_pc)))
    # 2026-12-16 收口：渠道单日硬上限 = 4，终端不足时不再用渠道超额补满（宁缺毋滥）
    for _nt, _nc, _exp in [(3, 4, 7), (0, 8, 4), (2, 8, 6), (1, 1, 2)]:
        _r, _pt, _pc = dc.apply_ratio(list(range(_nt)), list(range(_nc)))
        check("终端%d+渠道%d 出 %d 条（渠道硬上限4）" % (_nt, _nc, _exp),
              len(_r) == _exp and len(_pc) <= 4,
              "实际 %d（终端%d+渠道%d）" % (len(_r), len(_pt), len(_pc)))

    _r, _pt, _pc = dc.apply_ratio(list(range(2)), list(range(8)))
    check("终端不足时渠道仍 ≤4（不超额补满）",
          len(_pc) == 4 and len(_pt) == 2 and len(_r) == 6,
          "%d:%d" % (len(_pt), len(_pc)))
    _r, _pt, _pc = dc.apply_ratio(list(range(12)), list(range(2)))
    check("渠道不足时终端补满 10（终端不被限额）",
          len(_r) == 10 and len(_pt) == 8 and len(_pc) == 2,
          "%d:%d" % (len(_pt), len(_pc)))


    # ── 9. 主域归一化 + 多树标签（2026-12-14）───────────────
    print()
    print("[9] 主域归一化 / 多树标签 / 唯一索引")
    import doms as _doms
    import sqlite3 as _sq

    check("www.therobotstudio.com -> therobotstudio.com",
          _doms.root_domain("www.therobotstudio.com") == "therobotstudio.com")
    check("shop.barnabasrobotics.com -> barnabasrobotics.com",
          _doms.root_domain("shop.barnabasrobotics.com") == "barnabasrobotics.com")
    check("en. + 查询串一起归一",
          _doms.root_domain("en.dh-robotics.com?p=13549") == "dh-robotics.com")
    check("公共托管保留 (alice.github.io)",
          _doms.root_domain("alice.github.io") == "alice.github.io")
    check("空值返回空串", _doms.root_domain("") == "" and _doms.root_domain(None) == "")

    _db = Path(__file__).resolve().parent.parent / "02-线索" / "leads.db"
    if _db.exists():
        _c = _sq.connect(str(_db), timeout=30)
        _tbl = _c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                          "AND name='candidate_nodes'").fetchone()[0]
        check("candidate_nodes 表存在", _tbl == 1)
        _idx = _c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='index' "
                          "AND name='idx_candidates_root_domain'").fetchone()[0]
        check("root_domain 唯一索引存在", _idx == 1)
        _n = _c.execute("SELECT COUNT(*) FROM candidates "
                        "WHERE COALESCE(domain,'')<>'' AND COALESCE(root_domain,'')=''").fetchone()[0]
        check("有 domain 的行都回填了 root_domain", _n == 0, "缺 %d 行" % _n)
        _c.close()
    else:
        check("leads.db 可读", False, "文件不存在")

    for _f in ("harvest_tavily.py", "harvest_daily.py", "harvest_pdf.py"):
        _src = (Path(__file__).resolve().parent / _f).read_text(encoding="utf-8")
        check("%s 走主域归一" % _f, "root_domain" in _src)
        check("%s 写 candidate_nodes 标签" % _f, "candidate_nodes" in _src)
        check("%s 用 INSERT OR IGNORE 防唯一索引报错" % _f,
              "INSERT OR IGNORE INTO candidates" in _src)


    # ── 10. 二阶段：开发信路由与质检门禁（2026-12-15 修订：10/10 全出信）──
    print("[10] 二阶段：开发信路由与质检门禁")
    import outreach_route as otr
    import outreach_push as oph
    from datetime import date as _date

    check("channel_parked → 渠道商（不看职位）",
          otr.route_one("channel_parked", "Purchasing Manager", "51-200")[0] == "channel")
    check("terminal + Director of Engineering → mfr_eng",
          otr.route_one("terminal", "Director of Engineering", "1-10")[0] == "mfr_eng")
    check("terminal + Purchasing Manager → mfr_buy",
          otr.route_one("terminal", "Purchasing Manager", "11-50")[0] == "mfr_buy")
    check("terminal + CEO + 51-200 → mfr_ceo_large",
          otr.route_one("terminal", "CEO", "51-200")[0] == "mfr_ceo_large")
    check("terminal + CEO + 1-10 → mfr_pragmatic（规模不足 51）",
          otr.route_one("terminal", "CEO", "1-10")[0] == "mfr_pragmatic")
    check("terminal + 无职位 + 1-10 → mfr_pragmatic",
          otr.route_one("terminal", "", "1-10")[0] == "mfr_pragmatic")
    check("terminal + HR Manager → mfr_pragmatic（不再拦截）",
          otr.route_one("terminal", "HR Manager", "11-50")[0] == "mfr_pragmatic")
    check("terminal + 无职位 + 无规模 → mfr_pragmatic",
          otr.route_one("terminal", "", "")[0] == "mfr_pragmatic")
    try:
        otr.route_one("unknown", "Engineer", "1-10")
        _unk_raised = False
    except ValueError:
        _unk_raised = True
    check("unknown 桶 → 路由报错（必须先定性）", _unk_raised)
    check("is_generic_email: info@ → True", otr.is_generic_email("info@x.com"))
    check("is_generic_email: 人名邮箱 → False", not otr.is_generic_email("brian@x.com"))
    check("is_generic_email: gmail → True", otr.is_generic_email("someone@gmail.com"))

    _today = _date(2026, 12, 15)
    _good = ("Hi Brian,\n\n"
             "Tight cavities are usually where animatronic joints strip gears first.\n\n"
             "I'm Suzhi Ou at Shenzhen BianJie Robotics. We supply compact metal-gear servos, "
             "and a sample dispatches within 7 days.\n\n"
             "Can I send a 1-page spec sheet?\n"
             "Best,\nSuzhi Ou\n"
             "Shenzhen BianJie Robotics Technology Co., Ltd. | robotreal.cn\n\n"
             'Not relevant? Reply "no" and I won\'t follow up.')
    _errs_good = oph.qa_check("Servo options", _good, "mfr_eng", _today, "美国")
    check("合规样例质检通过", _errs_good == [], str(_errs_good))
    check("主题白名单 HV 通过",
          oph.qa_check("Entry-tier HV servos", _good, "mfr_eng", _today, "德国") == [])
    _chan = _good.replace("and a sample dispatches within 7 days",
                          "and a sample dispatches within 7 days; reorders run as mixed-model restocks. "
                          "The 20 kg-class unit is 22 kgf-cm at 6.0V and 24 kgf-cm at 7.4V, private label available")
    check("渠道商写 mixed-model restocks 通过（含规格+贴牌）",
          oph.qa_check("RC servos", _chan, "channel", _today, "美国") == [])
    check("渠道商缺规格/贴牌被拦",
          len(oph.qa_check("RC servos", _good, "channel", _today, "美国")) > 0)
    _chan_it = _chan.replace("private label available",
                             "private label available; we ship DAP under your EORI and you reclaim the 22% VAT")
    check("意大利渠道 22% VAT + DAP + EORI 通过",
          oph.qa_check("RC servos", _chan_it, "channel", _today, "意大利") == [])
    check("意大利渠道写 19% VAT 被拦",
          len(oph.qa_check("RC servos", _chan_it.replace("22% VAT", "19% VAT"), "channel", _today, "意大利")) > 0)
    check("欧盟渠道缺 DAP/EORI 被拦",
          len(oph.qa_check("RC servos", _chan, "channel", _today, "意大利")) > 0)
    _chan_ttl = _chan.replace(
        "The 20 kg-class unit is 22 kgf-cm at 6.0V and 24 kgf-cm at 7.4V, private label available",
        "A TTL bus servo rated 15 kgf-cm at 7.4V, private label available")
    check("渠道商非 20kg 规格（任意 kgf-cm + V）通过",
          oph.qa_check("RC servos", _chan_ttl, "channel", _today, "美国") == [])
    _chan_ttl_no_label = (_chan_ttl.replace(", private label available", ""))
    _chan_nospec = _chan.replace(
        "The 20 kg-class unit is 22 kgf-cm at 6.0V and 24 kgf-cm at 7.4V, private label available",
        "private label available")
    check("渠道商缺任一 kgf-cm+V 规格被拦",
          len(oph.qa_check("RC servos", _chan_nospec, "channel", _today, "美国")) > 0)

    _cases = [
        ("HTML 标签", "x", _good.replace("Hi Brian,\n", "<p>x</p>\n"), "mfr_eng", "美国"),
        ("http 链接", "x", _good.replace("servos", "servos https://x.com"), "mfr_eng", "美国"),
        ("主题 rfq", "RFQ servos", _good, "mfr_eng", "美国"),
        ("主题 quote", "best quote", _good, "mfr_eng", "美国"),
        ("主题感叹号", "Servo options!", _good, "mfr_eng", "美国"),
        ("主题含 $", "Save $ on servos", _good, "mfr_eng", "美国"),
        ("主题含 %", "50% off servos", _good, "mfr_eng", "美国"),
        ("主题 Re: 前缀", "Re: servo options", _good, "mfr_eng", "美国"),
        ("主题全大写词", "SERVO options", _good, "mfr_eng", "美国"),
        ("正文 factory", "x", _good.replace("metal-gear", "factory metal-gear"), "mfr_eng", "美国"),
        ("正文 cheap", "x", _good.replace("compact", "cheap compact"), "mfr_eng", "美国"),
        ("正文 we make", "x", _good.replace("We supply", "We make"), "mfr_eng", "美国"),
        ("正文 we manufacture", "x", _good.replace("We supply", "We manufacture"), "mfr_eng", "美国"),
        ("正文 we produce", "x", _good.replace("We supply", "We produce"), "mfr_eng", "美国"),
        ("正文 whatsapp", "x", _good.replace("compact", "compact whatsapp"), "mfr_eng", "美国"),
        ("正文 free", "x", _good.replace("compact", "free compact"), "mfr_eng", "美国"),
        ("正文 discount", "x", _good.replace("compact", "discount compact"), "mfr_eng", "美国"),
        ("正文 unsubscribe", "x", _good.replace("compact", "unsubscribe compact"), "mfr_eng", "美国"),
        ("正文 click here", "x", _good.replace("compact", "compact click here"), "mfr_eng", "美国"),
        ("大货 500 pcs", "x", _good.replace("compact", "compact 500 pcs"), "mfr_eng", "美国"),
        ("10% cheaper", "x", _good.replace("compact", "compact 10% cheaper"), "mfr_eng", "美国"),
        ("± 公差", "x", _good.replace("compact", "compact ±0.5"), "mfr_eng", "美国"),
        ("1000 kgf 未确认", "x", _good.replace("compact", "1000 kgf compact"), "mfr_eng", "美国"),
        ("arrive in 7 days", "x", _good.replace("dispatches within 7 days", "arrives in 7 days"),
         "mfr_eng", "美国"),
        ("词频 250 times", "x", _good.replace("compact", "compact 250 times"), "mfr_eng", "美国"),
        ("单独的 Hi,", "x", _good.replace("Hi Brian,", "Hi,"), "mfr_eng", "美国"),
        ("问号 0 个", "x", _good.replace("Can I send a 1-page spec sheet?", "A spec sheet exists."),
         "mfr_eng", "美国"),
        ("问号 2 个", "x", _good.replace("Can I send a 1-page spec sheet?", "Can I send? ok?"),
         "mfr_eng", "美国"),
        ("I can send 两次", "x", _good.replace("Can I send a 1-page spec sheet?",
                                               "I can send now. I can send a spec sheet?"),
         "mfr_eng", "美国"),
        ("kgf 同句无 V", "x", _good.replace("compact metal-gear servos", "300 kgf-cm gear"),
         "mfr_eng", "美国"),
        ("正文出现 2026", "x", _good.replace("Tight cavities", "Tight 2026 cavities"),
         "mfr_eng", "美国"),
        ("缺退订句", "x", _good.replace('Not relevant? Reply "no" and I won\'t follow up.', "bye"),
         "mfr_eng", "美国"),
        ("缺 CTA", "x", _good.replace("Can I send a 1-page spec sheet?", "A spec sheet exists."),
         "mfr_eng", "美国"),
        ("缺落款域名", "x", _good.replace(" | robotreal.cn", ""), "mfr_eng", "美国"),
        ("域名出现 2 次", "x", _good.replace("Shenzhen BianJie Robotics.",
                                             "Shenzhen BianJie Robotics (robotreal.cn)."),
         "mfr_eng", "美国"),
        ("非 ASCII（kgf·cm）", "x", _good.replace("metal-gear", "kgf·cm metal-gear"),
         "mfr_eng", "美国"),
        ("缺发货时效", "x", _good.replace("and a sample dispatches within 7 days", ""),
         "mfr_eng", "美国"),
        ("ship 措辞不统一", "x", _good.replace("dispatches within 7 days", "ships within 7 days"),
         "mfr_eng", "美国"),
        ("渠道商写 small-batch repeat runs", "x",
         _good.replace("and a sample dispatches within 7 days",
                       "and a sample dispatches within 7 days, reorders run as small-batch repeat runs"),
         "channel", "美国"),
        ("终端写 mixed-model restocks", "x",
         _good.replace("and a sample dispatches within 7 days",
                       "and a sample dispatches within 7 days, reorders run as mixed-model restocks"),
         "mfr_eng", "美国"),
        ("非德国写 19% VAT", "x", _good.replace("servos,", "servos, 19% VAT,"), "mfr_eng", "法国"),
        ("非法国写 20% VAT", "x", _good.replace("servos,", "servos, 20% VAT,"), "mfr_eng", "德国"),
        ("超词数 (>105)", "x", _good.replace("Can I send a 1-page spec sheet?",
                                             " ".join(["filler"] * 120) + " Can I send a 1-page spec sheet?"),
         "mfr_eng", "美国"),
    ]
    for _tag, _subj, _body, _persona, _country in _cases:
        _e = oph.qa_check(_subj, _body, _persona, _today, _country)
        check("拦截：%s" % _tag, len(_e) > 0, "未拦截" if not _e else "")

    for _f in ("deep_probe.py", "email_hunt.py", "enrich_candidates.py", "harvest_pdf.py"):
        _src = (Path(__file__).resolve().parent / _f).read_text(encoding="utf-8")
        check("%s 过滤德国律所模板域" % _f,
              "it-recht-kanzlei" in _src and "haendlerbund" in _src)

    _e20 = oph.qa_check("x", _good.replace("compact", "20 kg-class 24 kgf-cm at 6.0V, 28 kgf-cm at 7.4V"),
                        "mfr_eng", _today, "美国")
    check("拦截：20kg 级写 24/28（站上 specs 是 22/24）", len(_e20) > 0, "" if _e20 else "未拦截")
    _ok20 = oph.qa_check("x", _good.replace("compact", "20 kg-class 22 kgf-cm at 6.0V, 24 kgf-cm at 7.4V"),
                         "mfr_eng", _today, "美国")
    check("20kg 级写 22/24 通过", _ok20 == [], str(_ok20))

    # 2026-12-16 晚：结尾问号焊死 —— "I can send" 不能绕过结尾问号门禁（单测断言）
    _bypass = _good.replace("Can I send a 1-page spec sheet?",
                            "Could this fit your line? I can send a 1-page spec sheet.")
    _e_bypass = oph.qa_check("Servo options", _bypass, "mfr_eng", _today, "美国")
    check("拦截：I can send 不能绕过结尾问号",
          any("CTA" in e or "结尾" in e for e in _e_bypass), str(_e_bypass))

    _dj = Path(__file__).resolve().parent.parent / "02-线索" / "_outreach_drafts_20261215.json"
    if _dj.exists():
        import json as _json
        import difflib as _dl
        _dd = _json.loads(_dj.read_text(encoding="utf-8"))
        check("当日草稿 10 封全出信", len(_dd) == 10, "实际 %d" % len(_dd))
        _mx = (0.0, 0, 0)
        for _i in range(len(_dd)):
            for _k in range(_i + 1, len(_dd)):
                _r = _dl.SequenceMatcher(
                    None, _dd[_i]["body"].split("\nBest,")[0].lower(),
                    _dd[_k]["body"].split("\nBest,")[0].lower()).ratio()
                if _r > _mx[0]:
                    _mx = (_r, _dd[_i]["candidate_id"], _dd[_k]["candidate_id"])
        check("当日草稿两两相似度 < 40%", _mx[0] < 0.40,
              "%.0f%% (%s~%s)" % (_mx[0] * 100, _mx[1], _mx[2]))
        check("当日草稿纯 ASCII", all(d["body"].isascii() and d["subject"].isascii() for d in _dd))

    _db2 = Path(__file__).resolve().parent.parent / "02-线索" / "leads.db"
    if _db2.exists():
        import sqlite3 as _sq2
        _c2 = _sq2.connect(str(_db2), timeout=30)
        _names = {r[0] for r in _c2.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        check("outreach_drafts 表存在", "outreach_drafts" in _names)
        check("unsubscribe_blacklist 表存在", "unsubscribe_blacklist" in _names)
        _sql = _c2.execute("SELECT sql FROM sqlite_master WHERE name='outreach_drafts'"
                           ).fetchone()[0]
        check("outreach_drafts 有 UNIQUE(candidate_id, recipient_email)",
              "UNIQUE(candidate_id, recipient_email)" in _sql)
        _dup = _c2.execute("""SELECT COUNT(*) FROM (
             SELECT candidate_id, recipient_email, COUNT(*) c FROM outreach_drafts
             GROUP BY candidate_id, recipient_email HAVING c > 1)""").fetchone()[0]
        check("outreach_drafts 无重复联系人", _dup == 0, "重复 %d" % _dup)
        _n8 = _c2.execute("SELECT COUNT(*) FROM outreach_drafts WHERE card_date='2026-12-15'").fetchone()[0]
        check("2026-12-15 outreach_drafts 有 10 条", _n8 == 10, "实际 %d" % _n8)
        _c2.close()

    # ── 11. 2026-12-16 解冻：公关邮箱防线 / Hunter 准入 / pr_redirect / email_context ──
    print("[11] 公关邮箱防线（WRONG_WORDS / pick_candidates / pr_redirect / email_context）")
    import hunter as _h
    import deep_probe as _dp

    for _t in ("Press Contact", "Media Contact", "Press Officer", "Media Relations Manager",
               "Public Relations Lead"):
        check("WRONG_WORDS 拦「%s」" % _t, bool(_h.WRONG_WORDS.search(_t)))
    check("WRONG_WORDS 不误伤 Director of Engineering",
          not _h.WRONG_WORDS.search("Director of Engineering"))
    check("WRONG_WORDS 不误伤 Production Manager",
          not _h.WRONG_WORDS.search("Production Manager"))

    check("route: Press Contact → pr_redirect",
          otr.route_one("terminal", "Press Contact", "11-50")[0] == "pr_redirect")
    check("route: Head of Communications → pr_redirect",
          otr.route_one("terminal", "Head of Communications", "51-200")[0] == "pr_redirect")
    check("route: PR Manager → pr_redirect",
          otr.route_one("terminal", "PR Manager", "1-10")[0] == "pr_redirect")
    check("pr_redirect 字数上限 78", otr.PERSONA["pr_redirect"][2] == 78)

    _sn = _dp.email_context("Press Contact: DIXIE BINKLEY +1(909) 799-3030 dbinkley@garnerholt.com Press release",
                            "dbinkley@garnerholt.com")
    check("email_context 带出 Press Contact", "Press Contact" in _sn and len(_sn) <= 200, _sn[:60])
    check("email_context 邮箱不存在返回空串",
          _dp.email_context("abc c@d.com", "x@y.com") == "")
    check("email_context 折行空白归一",
          "  " not in _dp.email_context("a\n\n  b c@d.com  x\ty", "c@d.com"))

    import sqlite3 as _sq3
    _m = _sq3.connect(":memory:")
    _m.row_factory = _sq3.Row
    _m.execute("""CREATE TABLE candidates (id INTEGER, name TEXT, domain TEXT, verified_email TEXT,
        verify_status TEXT, bucket TEXT, status TEXT, f_what TEXT, hunter_personal INTEGER,
        hunter_email TEXT, hunter_position TEXT, f_contact_title TEXT, root_domain TEXT,
        servo_hits INTEGER)""")
    _rows = [
        (1, "n1", "a.com", "info@a.com", "role_account", "terminal", "new", "x", 5, "", "CTO", "", "a.com", 1),
        (2, "n2", "b.com", "x@b.com", "safe", "terminal", "new", "x", 3, "", "", "", "b.com", 1),
        (3, "n3", "c.com", "j@c.com", "safe", "terminal", "delivered", "x", 2, "", "CTO", "", "c-corp.org", 1),
        (4, "n4", "d.com", "info@d.com", "safe", "terminal", "new", "x", 4, "", "CTO", "", "d.com", 1),
        (5, "n5", "e.com", "info@e.com", "role_account", "terminal", "new", "x", 0, "", "", "", "e.com", 1),
        (6, "n6", "f.com", "someone@gmail.com", "safe", "terminal", "new", "x", 6, "", "CTO", "", "f-co.com", 1),
        (7, "n7", "g.com", "info@g.com", "role_account", "channel_parked", "new", "x", 5, "", "", "", "g.com", 1),
        (8, "n8", "h.com", "info@h.com", "role_account", "terminal", "new", "", 5, "", "", "", "h.com", 1),
    ]
    for _r in _rows:
        _m.execute("INSERT INTO candidates (id,name,domain,verified_email,verify_status,bucket,status,"
                   "f_what,hunter_personal,hunter_email,hunter_position,f_contact_title,root_domain,"
                   "servo_hits) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _r)
    _ids = [r["id"] for r in _h.pick_candidates(_m, 100)]
    check("pick: role_account 终端放行", 1 in _ids, str(_ids))
    check("pick: 无职位终端放行", 2 in _ids)
    check("pick: 跨域名终端放行（含 delivered）", 3 in _ids)
    check("pick: 同域+有职位 不放行", 4 not in _ids)
    check("pick: hunter_personal=0 不放行", 5 not in _ids)
    check("pick: 免费邮箱不算跨域名", 6 not in _ids)
    check("pick: 渠道默认不放行", 7 not in _ids)
    check("pick: f_what 为空不放行（先背调门禁仍在）", 8 not in _ids)
    _m.close()

    # ── [11] 追加：2026-12-16 OCR 审查修复的边界断言 ──
    check("route: Internal Communications 不算公关",
          otr.route_one("terminal", "Internal Communications Manager", "11-50")[0] != "pr_redirect")
    check("route: Telecommunications Manager 不算公关",
          otr.route_one("terminal", "Telecommunications Manager", "51-200")[0] != "pr_redirect")
    check("route: Market Research Analyst 不算工程",
          otr.route_one("terminal", "Market Research Analyst", "11-50")[0] != "mfr_eng")
    check("route: Graphic Designer 不算工程",
          otr.route_one("terminal", "Graphic Designer", "11-50")[0] != "mfr_eng")
    check("route: CEO + 1-100 不算中大（按下限判）",
          otr.route_one("terminal", "CEO", "1-100")[0] == "mfr_pragmatic")
    check("route: CEO + 51-200 仍是中大",
          otr.route_one("terminal", "CEO", "51-200")[0] == "mfr_ceo_large")
    check("deep_probe BAD 不误杀 companydomain.com",
          not _dp.BAD.search("info@companydomain.com"))
    check("deep_probe BAD 仍拦占位域",
          bool(_dp.BAD.search("info@domain.com")) and bool(_dp.BAD.search("x@email.com")))

    from datetime import date as _d
    today_iso = _d.today().isoformat()
    # ── [11] 追加：daily_card 跨天去重（delivered_on 非今天 → 不再出卡；同日重跑可见）──
    import sqlite3 as _sq
    _mem = _sq.connect(":memory:")
    _mem.row_factory = _sq.Row
    _mem.execute("""CREATE TABLE candidates (id INTEGER PRIMARY KEY, fetched INT, status TEXT,
        domain TEXT, f_what TEXT, f_hook TEXT, f_pain TEXT, verified_email TEXT, verify_status TEXT,
        bucket TEXT, score INT, stars INT, sent_on TEXT, delivered_on TEXT, location TEXT,
        hunter_name TEXT, hunter_position TEXT, f_contact TEXT, f_contact_title TEXT, f_timing TEXT)""")
    _base = dict(fetched=1, status="new", f_what="x", f_hook="x", f_pain="x",
                 verified_email="a@b.com", verify_status="valid", bucket="terminal",
                 location="波兰",
                 score=5, stars=3, sent_on=None, hunter_name=None, hunter_position=None,
                 f_contact=None, f_contact_title=None, f_timing=None)
    for _id, _dom, _don, _bk, _loc in ((1, "yesterday.com", "2020-01-01", "terminal", "波兰"),
                                       (2, "today.com", "date_today", "terminal", "波兰"),
                                       (3, "never.com", None, "terminal", "波兰"),
                                       (4, "unknownbucket.com", None, "unknown", "波兰"),
                                       (5, "noloc.com", None, "terminal", "")):
        _row = dict(_base, id=_id, domain=_dom, bucket=_bk, location=_loc,
                    delivered_on=(today_iso if _don == "date_today" else _don))
        _mem.execute("INSERT INTO candidates (%s) VALUES (%s)" % (",".join(_row), ",".join("?" * len(_row))), list(_row.values()))
    _got = [r["domain"] for r in dc.select(_mem, 0)]
    check("daily_card: 昨天已出过卡的域名不再出卡", "yesterday.com" not in _got)
    check("daily_card: 同日重跑仍可见", "today.com" in _got)
    check("daily_card: 从没出过卡的照常选中", "never.com" in _got)
    check("daily_card: bucket=unknown 不进主表（须先判定）", "unknownbucket.com" not in _got)
    check("daily_card: location 为空不进主表", "noloc.com" not in _got)
    _gate = [r["domain"] for r in dc.gate_unqualified(_mem, 0)]
    check("daily_card 门禁: unknown 被拦出卡", "unknownbucket.com" in _gate)
    check("daily_card 门禁: location 空被拦出卡", "noloc.com" in _gate)
    check("daily_card 门禁: 正常 terminal 不误报", "never.com" not in _gate)
    _mem.close()

    # 2026-12-17 修：delivered_on 过滤必须用本地日期 —— SQLite date('now') 是 UTC，
    # 早 00:00–08:00（CST）会被当成「昨天」→ 昨天已出的卡被重新放回池子（12-17 真实复发）
    _dc_src = (Path(__file__).resolve().parent / "daily_card.py").read_text(encoding="utf-8")
    check("daily_card 日期过滤参数化（默认今天，--date 可跨日；无 UTC date('now')）",
          "date('now')" not in _dc_src and "delivered_on=?" in _dc_src
          and _dc_src.count("card_date") >= 8,
          "card_date=%d" % _dc_src.count("card_date"))

    print("\n" + ("❌ 有断言失败：" + ", ".join(FAILED) if FAILED else "✅ 全部通过"))
    # ── [12] 2026-12-17 数据清洗：国家归一化 + 验前硬门禁 ──
    print()
    print("[12] 国家归一化 / 验前硬门禁（verify_api）")
    import country_norm as _cn
    check("country_norm: United States of America → 美国", _cn.normalize_country("United States of America") == "美国")
    check("country_norm: USA (Las Vegas, NV) → 美国", _cn.normalize_country("USA (Las Vegas, NV)") == "美国")
    check("country_norm: Germany → 德国", _cn.normalize_country("Germany") == "德国")
    check("country_norm: Shenzhen, China → 中国", _cn.normalize_country("Shenzhen, China") == "中国")
    check("country_norm: 台湾 → 中国台湾", _cn.normalize_country("台湾") == "中国台湾")
    check("country_norm: 已有中文带城市保留", _cn.normalize_country("美国 (明尼苏达)") == "美国 (明尼苏达)")
    check("country_norm: India / USA 拆开归一", _cn.normalize_country("India / USA") == "印度 / 美国")
    import verify_api as _va
    check("verify_api: 硬拦截国判定 中国/伊朗/俄罗斯/朝鲜", all(_va.is_banned_location(x) for x in ("中国", "伊朗", "俄罗斯", "朝鲜")))
    check("verify_api: 美国/印度不进硬拦截", not _va.is_banned_location("美国") and not _va.is_banned_location("印度"))
    check("verify_api: 区域优先 德国(0) < 泰国(2)", _va.region_rank("德国") == 0 and _va.region_rank("泰国") == 2)
    check("verify_api: 垃圾前缀被过滤 press/hr/careers", _va.rank_emails(["press@x.com", "hr@x.com", "careers@x.com"]) == [])
    check("verify_api: 具名个人邮排最前", _va.rank_emails(["sales@x.com", "bob.smith@x.com", "info@x.com"])[0] == "bob.smith@x.com")
    check("verify_api: 采购/工程职能优先于 sales@", _va.rank_emails(["sales@x.com", "purchasing@x.com"])[0] == "purchasing@x.com")
    check("verify_api: support@ 仅唯一时保留",
          _va.rank_emails(["support@x.com"]) == ["support@x.com"] and _va.rank_emails(["support@x.com", "info@x.com"]) == ["info@x.com"])
    _va_src = (Path(__file__).resolve().parent / "verify_api.py").read_text(encoding="utf-8")
    check("verify_api phase_a 门禁只收 terminal/channel_parked",
          "COALESCE(bucket,'') IN ('terminal','channel_parked')" in _va_src)
    check("verify_api 排除了 parked_qdd", "parked_qdd" in _va_src)
    _cl_src = (Path(__file__).resolve().parent / "classify.py").read_text(encoding="utf-8")
    check("classify 未交付 hard_reject 仍强制同步 rejected（已交付行除外）",
          'if bucket == "hard_reject" and not _delivered_fact:' in _cl_src
          and 'new_status = "rejected"' in _cl_src)
    check("classify 跳过 parked_qdd 隔离区", 'parked_qdd' in _cl_src)

    # ── [13] OCR 修复回归（2026-12-17）──
    print()
    print("[13] OCR 修复回归")
    check("country_norm: 白俄罗斯不误中俄罗斯", not _cn.is_banned_location("白俄罗斯"))
    check("country_norm: 裸 Russia 也拦", _cn.is_banned_location("Russia"))
    import classify as _cl
    class _R(dict):
        def keys(self):
            return super().keys()
    _base = dict(domain="", name="", company="", title="", summary="", bio="", f_what="",
                 f_supplier="", note="", suppliers="", emails="", verified_email="")
    def _mk(**kw):
        d = dict(_base)
        d.update(kw)
        return _R(d)
    check("classify: Find a Distributor 不误判渠道",
          _cl.classify(_mk(summary="Find a Distributor for our servo motors", domain="x.com"))[0] != "channel_parked")
    check("classify: Authorized distributor 判渠道",
          _cl.classify(_mk(summary="Authorized distributor of servo motors", domain="y.com"))[0] == "channel_parked")
    check("classify: press kit/education 不误判教育套件",
          _cl.classify(_mk(summary="press kit and media kit for our education program", domain="w.com"))[0] != "terminal")
    _af_src = (Path(__file__).resolve().parent / "apply_daily_fill.py").read_text(encoding="utf-8")
    check("apply_daily_fill: channel 分支 continue（不被 enriched 覆盖）",
          "status='channel_parked', bucket='channel_parked'" in _af_src and "WHERE id=?\", (cid,))" in _af_src)
    check("apply_daily_fill: exclude 设 bucket=hard_reject", "bucket='hard_reject'" in _af_src)
    _ht_src = (Path(__file__).resolve().parent / "harvest_tavily.py").read_text(encoding="utf-8")
    check("harvest_tavily: known 合并用 root_domain", "known |= {root_domain(d) for d in found}" in _ht_src)
    check("harvest_tavily: 每个任务套 exclude_extra", 't.get("exclude_extra")' in _ht_src)
    _va_src2 = (Path(__file__).resolve().parent / "verify_api.py").read_text(encoding="utf-8")
    check("verify_api: 瞬时错误不写 verified_on", "verified=not _transient" in _va_src2)
    check("verify_api: catch_all 用标准词", '"catch_all_domain"' not in _va_src2)
    import inspect as _inspect
    import hunter as _h2
    check("hunter.domain_search 支持 max_searches 熔断",
          "max_searches" in _inspect.signature(_h2.domain_search).parameters)
    _dc_src2 = Path(dc.__file__).read_text(encoding="utf-8")
    check("daily_card email_type 兼容 personal",
          'typ in ("person", "personal")' in _dc_src2)
    check("daily_card 用 sys.exit(main()) 传回拦截码", "sys.exit(main())" in _dc_src2)
    _oc_src = Path(oc.__file__).read_text(encoding="utf-8")
    check("ownership_check 建 prio_override 列", '"prio_override"' in _oc_src)
    _so = _oc_src.split("STATE_OWNED = re.compile(")[1][:500]
    check("ownership_check STATE_OWNED 全量忽略大小写", ", re.I)" in _so)

    # ── [14] 2026-12-17 下午：风险词/ccTLD/多格式/插队/配额/dispatch ──
    print()
    print("[14] 2026-12-17 下午硬门禁与新能力")
    import risk_guard as _rg
    check("风险词：未证实命中", _rg.risk_hits({"f_caution": "舵机用量未证实"}) == ["未证实"])
    check("风险词：整机分销/不单采命中", "整机分销" in _rg.risk_hits({"note": "整机分销不单采舵机"}))
    check("风险词：正常公司无误报", _rg.risk_hits({"f_caution": "英国网店", "note": "channel_parked"}) == [])
    check("daily_card 三个选池都挂 risk_hits", _dc_src2.count("risk_hits(r)") >= 3)
    _or_src = (Path(__file__).resolve().parent / "outreach_route.py").read_text(encoding="utf-8")
    check("outreach_route 风险词阻断", "risk_hits(r)" in _or_src and "风险词拦截" in _or_src)
    import enrich_candidates as _ec
    check("ccTLD .de→德国 / .co.uk→英国 / .com→空",
          _ec.cctld_country("x.de") == "德国" and _ec.cctld_country("x.co.uk") == "英国"
          and _ec.cctld_country("x.com") == "")
    import sqlite3 as _sq14
    _m14 = _sq14.connect(":memory:"); _m14.row_factory = _sq14.Row
    _m14.execute("CREATE TABLE candidates (id INTEGER, domain TEXT, location TEXT)")
    _m14.executemany("INSERT INTO candidates VALUES (?,?,?)",
                     [(1, "a.de", ""), (2, "b.com", ""), (3, "c.fr", "加拿大"), (4, "d.jp", "")])
    _ncc = _ec.fill_cc_tld(_m14)
    check("ccTLD 只补空 location（已有值不动）",
          _ncc == 2 and _m14.execute("SELECT location FROM candidates WHERE id=1").fetchone()[0] == "德国"
          and _m14.execute("SELECT location FROM candidates WHERE id=3").fetchone()[0] == "加拿大"
          and _m14.execute("SELECT location FROM candidates WHERE id=4").fetchone()[0] == "日本")
    _m14.close()
    import email_hunt as _eh
    check("姓名转写 Paweł→pawel", _eh.translit_parts("Paweł Kowalski") == ["pawel", "kowalski"])
    check("姓名转写 François→francois / O'Brien→obrien",
          _eh.translit_parts("François O'Brien") == ["francois", "obrien"])
    check("姓名转写 Müller→mueller / Weiß→weiss",
          _eh.translit_parts("Jürgen Müller") == ["juergen", "mueller"]
          and _eh.translit_parts("Anna Weiß") == ["anna", "weiss"])
    _ge = _eh.guess_emails("Paweł Kowalski", "x.com", [], "51-200", None, allow_multi=True)
    check("无样本 4 种格式首=first.last / 含 f.last+flast",
          _ge[0] == "pawel.kowalski@x.com" and len(_ge) == 4
          and "pawel@x.com" in _ge and "p.kowalski@x.com" in _ge
          and "pkowalski@x.com" in _ge, str(_ge))
    _ge_small = _eh.guess_emails("Paweł Kowalski", "x.com", [], "1-10", None, allow_multi=True)
    check("无样本 <20 人首=first@", _ge_small[0] == "pawel@x.com", str(_ge_small))
    _ge_sample = _eh.guess_emails("Paweł Kowalski", "x.com", ["john.smith@x.com"], "51-200", None, allow_multi=True)
    check("有样本只推 1 个按样本格式", _ge_sample == ["pawel.kowalski@x.com"], str(_ge_sample))
    check("多格式默认关闭（allow_multi=False 只 1 个）",
          len(_eh.guess_emails("Paweł Kowalski", "x.com", [], "51-200", None)) == 1)

    def _ka(**kw):
        d = dict(bucket="terminal", location="美国", f_contact="", hunter_name="",
                 inferred_dm="", f_timing="")
        d.update(kw)
        return d
    check("插队：具名+明确时机 第一梯队", _va.phase_a_key(_ka(f_contact="John", f_timing="新机型发布"))[0] == 0)
    _k_named = _va.phase_a_key(_ka(inferred_dm='{"email":"a@b.com"}'))
    _k_plain = _va.phase_a_key(_ka())
    check("插队：欧美 terminal 第二梯队（具名优先于公开业务邮）",
          _k_named[0] == 1 and _k_named[1] == 0 and _k_plain[1] == 1)
    check("插队：印度 terminal 第三梯队 / 渠道沉底第四",
          _va.phase_a_key(_ka(bucket="channel_parked"))[0] == 4
          and _va.phase_a_key(_ka(location="印度"))[0] == 2)

    _m14b = _sq14.connect(":memory:"); _m14b.row_factory = _sq14.Row
    _m14b.execute("CREATE TABLE candidates (id INTEGER, inferred_dm TEXT, f_contact TEXT, f_contact_title TEXT)")
    _m14b.execute("INSERT INTO candidates VALUES (1, ?, NULL, NULL)",
                  ('{"email":"a.b@x.com","emails":["a.b@x.com","ab@x.com"],"name":"Anna Bell","title":"Purchasing Manager"}',))
    _ok_p = _va.promote_inferred_dm(_m14b, 1, "a.b@x.com", "valid")
    _fc = _m14b.execute("SELECT f_contact, f_contact_title FROM candidates WHERE id=1").fetchone()
    check("inferred_dm 命中 valid → 写 f_contact/title",
          _ok_p and _fc[0] == "Anna Bell" and _fc[1] == "Purchasing Manager")
    _m14b.execute("UPDATE candidates SET f_contact=NULL, f_contact_title=NULL WHERE id=1")
    _ok_p2 = _va.promote_inferred_dm(_m14b, 1, "sales@x.com", "valid")
    _ok_p3 = _va.promote_inferred_dm(_m14b, 1, "ab@x.com", "invalid")
    check("inferred_dm 回退公共邮/invalid 不写姓名",
          (not _ok_p2) and (not _ok_p3)
          and _m14b.execute("SELECT f_contact FROM candidates WHERE id=1").fetchone()[0] is None)
    _m14b.close()

    import outreach_push as _op2
    _drs = [{"candidate_id": i, "hook_type": "fact_inference"} for i in range(4)] + [{"candidate_id": 9, "hook_type": "gap"}]
    check("hook_type 配额：同批 4 封即拦", len(_op2.hook_quota_errors(_drs)) == 4)
    _drs2 = [{"candidate_id": i, "hook_type": "fact_inference"} for i in range(3)] + [{"candidate_id": 9, "hook_type": "gap"}]
    check("hook_type 配额：3 封通过", _op2.hook_quota_errors(_drs2) == {})
    _drs3 = [{"candidate_id": i, "hook_type": "fact_inference"} for i in range(11)]
    check("hook_type 配额：>10 封批次不触发", _op2.hook_quota_errors(_drs3) == {})
    _sd = [{"candidate_id": i, "sku_price_tag": "DS-S015M|$7"} for i in range(5)] + [
        {"candidate_id": 9, "sku_price_tag": "DS-S020|$12"}]
    check("SKU 配额：同批 5 封同型号即拦", len(_op2.sku_quota_errors(_sd)) == 5)
    _sd2 = [{"candidate_id": i, "sku_price_tag": "DS-S015M|$7"} for i in range(4)] + [
        {"candidate_id": 9, "sku_price_tag": "DS-S020|$12"}]
    check("SKU 配额：4 封通过（| 前半段比对）", _op2.sku_quota_errors(_sd2) == {})
    _sd3 = [{"candidate_id": i, "sku_price_tag": "DS-S015M|$7"} for i in range(11)]
    check("SKU 配额：>10 封批次不触发", _op2.sku_quota_errors(_sd3) == {})
    _kunk_b = _good.replace("and a sample dispatches within 7 days", "and a sample dispatches within 7 days")
    check("require_private_label=False 允许渠道不写贴牌",
          oph.qa_check("RC servos", _chan_ttl_no_label, "channel", _today, "美国",
                       require_private_label=False) == [])
    check("dispatch 统一：dispatches within 7 days 通过",
          oph.qa_check("Servo options", _good, "mfr_eng", _today, "美国") == [])

    # ── [15] 2026-12-17 晚：渠道出卡区域优先排序 ──
    import daily_card as _dc
    _m15 = _sq14.connect(":memory:"); _m15.row_factory = _sq14.Row
    _m15.execute("""CREATE TABLE candidates (id INTEGER, domain TEXT, title TEXT, summary TEXT, bio TEXT,
        bucket TEXT, status TEXT, verified_email TEXT, verify_status TEXT, location TEXT,
        f_what TEXT, f_hook TEXT, f_pain TEXT, sent_on TEXT, delivered_on TEXT,
        servo_hits INTEGER, stars INTEGER, f_caution TEXT, note TEXT)""")
    _base = dict(title="", summary="", bio="", bucket="channel_parked", status="enriched",
                 verified_email="sales@x.com", verify_status="role_account", f_what="distributor",
                 f_hook="hook", f_pain="pain", sent_on="", delivered_on="", servo_hits=1, stars=0,
                 f_caution="", note="")
    _rows = [
        dict(_base, id=1, domain="rf-distrib.fr", location="法国", servo_hits=5),
        dict(_base, id=2, domain="de-distrib.de", location="德国", servo_hits=6),
        dict(_base, id=3, domain="robosap.in", location="印度", servo_hits=30),
        dict(_base, id=4, domain="deceler.in", location="印度", servo_hits=25),
    ]
    _m15.executemany(f"INSERT INTO candidates ({','.join(_rows[0])}) VALUES ({','.join('?' * len(_rows[0]))})",
                     [list(r.values()) for r in _rows])
    _ord = [r["location"] for r in _dc.select_channel_main(_m15)]
    check("渠道出卡区域优先：德/法排在印度低价渠道之前", _ord == ["德国", "法国", "印度", "印度"], str(_ord))
    _m15.close()

    # ── [16] 2026-12-18 harvest_daily 403+Remaining:0 快速退出（不 sleep 60s）与等值重试 ──
    import harvest_daily as _hd16
    import urllib.error as _ue16
    import io as _io16
    import time as _tm16
    _gh_calls16 = {"n": 0}
    def _fake_urlopen16(req, timeout=0, context=None):
        _gh_calls16["n"] += 1
        raise _ue16.HTTPError(req.full_url, 403, "Forbidden",
                              {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1790000000"},
                              _io16.BytesIO(b'{"message":"API rate limit exceeded"}'))
    _orig16 = _hd16.urllib.request.urlopen
    _hd16.urllib.request.urlopen = _fake_urlopen16
    _t0_16 = _tm16.time(); _rl16 = False; _reset16 = ""
    try:
        try:
            _hd16.gh("https://api.github.com/users/x", retries=3)
        except _hd16.RateLimited as _e16:
            _rl16 = True; _reset16 = _e16.reset
        _dt16 = _tm16.time() - _t0_16
    finally:
        _hd16.urllib.request.urlopen = _orig16
    check("harvest_daily 403+Remaining:0 立即抛 RateLimited（只 1 次请求、不 sleep 60s）",
          _rl16 and _dt16 < 1.0 and _gh_calls16["n"] == 1 and _reset16 == "1790000000",
          f"rl={_rl16} calls={_gh_calls16['n']} dt={_dt16:.2f}s reset={_reset16}")

    # ── [17] 2026-12-18：rank_emails 分层 / status_map 角色词 / suggest_skus / 4 道硬门禁 ──
    print()
    print("[17] 2026-12-18 代码固化：选邮分层 / SKU 缩圈 / QA 硬交叉校验")
    _camp17 = ["-smith@campustore.it", "formazione@campustore.it", "info@campustore.it",
               "john@campustore.it", "lisa@campustore.it", "sales@campustore.it"]
    _r17 = _va.rank_emails(_camp17)
    check("rank_emails: 过滤 -smith@ 非法地址", "-smith@campustore.it" not in _r17, str(_r17))
    check("rank_emails: 有 sales@ 时剔除 formazione@", "formazione@campustore.it" not in _r17, str(_r17))
    check("rank_emails: sales@ 排到最前（inform/john/lisa 之后）",
          _r17[0] == "sales@campustore.it" and _r17.index("sales@campustore.it") < _r17.index("john@campustore.it"), str(_r17))
    check("rank_emails: formazione@ 唯一时保留（供转介）",
          _va.rank_emails(["formazione@x.it"]) == ["formazione@x.it"])
    check("rank_emails: marketing@ 唯一时保留",
          _va.rank_emails(["marketing@x.com"]) == ["marketing@x.com"])
    check("rank_emails: named 实名排第 0",
          _va.rank_emails(["sales@x.com", "bob@x.com"], named=["bob@x.com"])[0] == "bob@x.com")
    check("rank_emails: procurement@ 不被 pr 误杀",
          _va.rank_emails(["procurement@x.com"]) == ["procurement@x.com"])
    check("rank_emails: 点/下划线个人邮仍排 sales@ 前",
          _va.rank_emails(["sales@x.com", "bob.smith@x.com", "info@x.com"])[0] == "bob.smith@x.com")

    import status_map as _sm17
    check("status_map: safe + formazione@ → role",
          _sm17.map_status("safe", "formazione@x.it") == ("valid", "role"))
    check("status_map: safe + marketing@ → role",
          _sm17.map_status("safe", "marketing@x.com") == ("valid", "role"))
    check("status_map: safe + 普通个人名 → personal",
          _sm17.map_status("safe", "james@fashionstar.com.hk") == ("valid", "personal"))

    import outreach_route as _or17
    _prods17 = _or17.load_products()
    check("load_products: 读到站点产品目录", len(_prods17) > 100, str(len(_prods17)))
    _so17 = _or17.suggest_skus({"f_what": "SO-101 kit servos"}, "channel", _prods17)
    _so_ids17 = [x["id"] for x in _so17]
    check("suggest_skus: SO-101 → DS-R065A / ST-3250-C001（不含 8.4V DS-R003E）",
          _so_ids17[:2] == ["DS-R065A", "ST-3250-C001"] and "DS-R003E" not in _so_ids17, str(_so_ids17))
    check("suggest_skus: >$5 取整（DS-R065A|$15）", _so17 and _so17[0]["price_tag"] == "DS-R065A|$15", str(_so17[:1]))
    _mic17 = _or17.suggest_skus({"f_what": "SG90 / MG996 standard education kits"}, "mfr_pragmatic", _prods17)
    _mic_ids17 = [x["id"] for x in _mic17]
    check("suggest_skus: 微舵 + 标准两档配对（DS-S006L + DS-S014M）",
          _mic_ids17[:2] == ["DS-S006L", "DS-S014M"], str(_mic_ids17))
    check("suggest_skus: <=$5 保留两位小数（DS-S006L|$2.35）",
          _mic17 and _mic17[0]["price_tag"] == "DS-S006L|$2.35", str(_mic17[:1]))
    _micro17 = _or17.suggest_skus({"f_what": "micro:bit 9g robot kits"}, "mfr_pragmatic", _prods17)
    check("suggest_skus: 微舵 weight<=15（排除 19g DS-S009K）",
          _micro17 and all((x["weight_g"] or 99) <= 15 for x in _micro17)
          and "DS-S009K" not in [x["id"] for x in _micro17], str([x["id"] for x in _micro17]))
    _wp17 = _or17.suggest_skus({"f_what": "outdoor payload rain"}, "mfr_pragmatic", _prods17)
    check("suggest_skus: 户外/载荷/雨 → 防水优先 DS-S020A-C",
          _wp17 and _wp17[0]["id"] == "DS-S020A-C" and _wp17[0]["waterproof"], str(_wp17[:1]))
    check("suggest_skus: mfr_ceo_large / pr_redirect → allowed_skus=[]",
          _or17.suggest_skus({"f_what": "SO-101"}, "mfr_ceo_large", _prods17) == []
          and _or17.suggest_skus({"f_what": "SO-101"}, "pr_redirect", _prods17) == [])
    check("todo 字段：sku_source_ok / allowed_skus / needs_referral_cta",
          all(k in (Path(__file__).resolve().parent / "outreach_route.py").read_text(encoding="utf-8")
              for k in ('"sku_source_ok"', '"allowed_skus"', '"needs_referral_cta"')))
    check("needs_referral_cta: marketing@ true / procurement@ false",
          _or17.is_referral_email("marketing@studica.com") and not _or17.is_referral_email("procurement@x.com"))

    _err_so17 = oph.qa_check("RC servos", _good, "mfr_eng", _today, "美国",
                             sku_price_tag="DS-R003E|$15", context_text="SO-101 kit")
    check("qa_check: SO-101 上下文 + 8.4V DS-R003E 被拦",
          any("SO-101 12V/TTL" in e for e in _err_so17), str(_err_so17))
    _ok_so17 = oph.qa_check("RC servos", _good, "mfr_eng", _today, "美国",
                            sku_price_tag="DS-R065A|$15", context_text="SO-101 kit")
    check("qa_check: SO-101 上下文 + 12V DS-R065A 放行", _ok_so17 == [], str(_ok_so17))
    _err_ceo17 = oph.qa_check("x", _good.replace("metal-gear servos", "metal-gear DS-S009K servos"),
                              "mfr_ceo_large", _today, "美国")
    check("qa_check: mfr_ceo_large 正文推 DS-S009K 被拦",
          any("禁推具体型号" in e for e in _err_ceo17), str(_err_ceo17))
    _err_ceo_tag17 = oph.qa_check("x", _good, "pr_redirect", _today, "美国",
                                  sku_price_tag="DS-S009K|$16")
    check("qa_check: pr_redirect 带 sku_price_tag 被拦",
          any("禁推具体型号" in e for e in _err_ceo_tag17), str(_err_ceo_tag17))
    _err_ref17 = oph.qa_check("x", _good, "mfr_eng", _today, "美国", needs_referral_cta=True)
    check("qa_check: 非采购邮缺转介 CTA 被拦",
          any("转介 CTA" in e for e in _err_ref17), str(_err_ref17))
    _fwd17 = _good.replace("Can I send a 1-page spec sheet?",
                           "Could you forward this to the right person?")
    _ok_ref17 = oph.qa_check("x", _fwd17, "mfr_eng", _today, "美国", needs_referral_cta=True)
    check("qa_check: 非采购邮带 forward/right person 通过", _ok_ref17 == [], str(_ok_ref17))
    _err_self17a = oph.qa_check("x", _good.replace("I'm Suzhi Ou at", "Suzhi Ou at"),
                                "mfr_eng", _today, "美国")
    _err_self17b = oph.qa_check("x", _good.replace("I'm Suzhi Ou at", "Suzhi Ou with"),
                                "mfr_eng", _today, "美国")
    check("qa_check: 自述 Suzhi Ou at/with 被拦",
          any("自述语病" in e for e in _err_self17a) and any("自述语病" in e for e in _err_self17b),
          str(_err_self17a) + str(_err_self17b))
    _ok_self17 = oph.qa_check("x", _good.replace("I'm Suzhi Ou at", "Suzhi Ou here at"),
                              "mfr_eng", _today, "美国")
    check("qa_check: 自述 Suzhi Ou here at 通过", _ok_self17 == [], str(_ok_self17))

    # ── [18] 2026-12-18 审查收口：unknown 冷却复验 / phase_b 瞬时防护 / 坏 key 切换 / 推箱失败退出码 ──
    print()
    print("[18] 2026-12-18 审查收口：unknown 3天重验 / 坏 key 切换 / 推箱失败退出码")
    import sqlite3 as _sq18
    import io as _io18
    import urllib.error as _ue18
    import tempfile as _tf18
    from datetime import date as _date18

    _mem18 = _sq18.connect(":memory:")
    _mem18.row_factory = _sq18.Row
    _mem18.execute("""CREATE TABLE candidates (
        id INTEGER PRIMARY KEY, emails TEXT, f_what TEXT, verified_on TEXT,
        verify_status TEXT, verify_note TEXT, bucket TEXT, location TEXT,
        status TEXT, servo_hits INTEGER, verified_email TEXT, email_status TEXT,
        email_type TEXT, name TEXT, domain TEXT, inferred_dm TEXT)""")
    def _put18(i, vo, st, note, status="new", loc="德国"):
        _mem18.execute("""INSERT INTO candidates
            (id,emails,f_what,verified_on,verify_status,verify_note,bucket,location,status,servo_hits)
            VALUES (?,?,?,?,?,?,?,?,?,?)""", (i, "a@x.com", "x", vo, st, note, "terminal", loc, status, 1))
    _put18(1, "2026-12-14", "unknown", "a@x.com=unknown")          # 满 3 天 → 可复验
    _put18(2, "2026-12-16", "unknown", "a@x.com=unknown")          # 未满 3 天 → 不选
    _put18(3, "2026-12-10", "unknown", "a@x.com=unknown [recheck]") # 已复验 → 不选
    _put18(4, "", "", "")                                          # 未验 → 选
    _put18(5, "", "error", "a@x.com=error")                        # 瞬时错误 → 选
    _put18(6, "2026-12-01", "unknown", "a@x.com=unknown", status="rejected")  # rejected 不选
    _put18(7, "2026-12-01", "unknown", "a@x.com=unknown", status="parked_qdd")  # parked 不选
    _pool18 = _va._phase_a_pool(_mem18, today=_date18(2026, 12, 18))
    _ids18 = {r["id"] for r in _pool18}
    check("phase_a: unknown 满 3 天且未 [recheck] 才进池",
          _ids18 == {1, 4, 5}, str(sorted(_ids18)))
    _va.rec(_mem18, 1, "unknown", "", "a@x.com=unknown")
    _row1 = _mem18.execute("SELECT verify_note, verified_on FROM candidates WHERE id=1").fetchone()
    check("rec: unknown 复验落库追加 [recheck] 且保留 verified_on",
          "[recheck]" in (_row1["verify_note"] or "") and bool(_row1["verified_on"]), str(tuple(_row1)))
    _pool18b = _va._phase_a_pool(_mem18, today=_date18(2026, 12, 25))
    check("unknown 只复验 1 次（带 [recheck] 永不再进池）",
          1 not in {r["id"] for r in _pool18b}, str(sorted(r["id"] for r in _pool18b)))
    _va.rec(_mem18, 4, "unknown", "", "b@x.com=unknown")
    _row4 = _mem18.execute("SELECT verify_note, verified_on FROM candidates WHERE id=4").fetchone()
    check("rec: 首次 unknown 不追加 [recheck] 且写当日 verified_on",
          "[recheck]" not in (_row4["verify_note"] or "") and _row4["verified_on"] == _date18.today().isoformat(),
          str(tuple(_row4)))
    _va.rec(_mem18, 5, "error", "", "a@x.com=error", verified=False)
    _row5 = _mem18.execute("SELECT verified_on FROM candidates WHERE id=5").fetchone()
    check("rec: error 瞬时失败不写 verified_on", _row5["verified_on"] is None, str(tuple(_row5)))

    # phase_b：猜前缀全部瞬时 unknown → 不落 no_guess_hit / 不写 verified_on
    _pb18 = _sq18.connect(":memory:")
    _pb18.row_factory = _sq18.Row
    _pb18.execute("""CREATE TABLE candidates (
        id INTEGER PRIMARY KEY, name TEXT, domain TEXT, emails TEXT, f_what TEXT,
        verified_on TEXT, verify_status TEXT, verify_note TEXT, bucket TEXT,
        location TEXT, status TEXT, servo_hits INTEGER, verified_email TEXT,
        email_status TEXT, email_type TEXT)""")
    _pb18.execute("""INSERT INTO candidates
        (id,name,domain,emails,f_what,verified_on,bucket,location,status,servo_hits)
        VALUES (1,'Testy','testy.com','','x','','terminal','美国','new',1)""")
    _orig_verify18 = _va.verify
    _calls18 = {"n": 0}
    def _stub_verify18(addr, budget):
        _calls18["n"] += 1
        return ("invalid", {}) if _calls18["n"] == 1 else ("unknown", {})
    _va.verify = _stub_verify18
    try:
        _va.phase_b(_pb18, 99)
    finally:
        _va.verify = _orig_verify18
    _r18 = _pb18.execute("SELECT verify_status, verified_on FROM candidates WHERE id=1").fetchone()
    check("phase_b: 猜测全 unknown 不落 no_guess_hit / 不写 verified_on",
          (_r18["verify_status"] is None or _r18["verify_status"] == "") and not _r18["verified_on"],
          str(tuple(_r18)))

    # 坏 key 切换：k1 401 耗尽 → DAILY_LEFT[k1]=0，自动切 k2 成功
    _orig_keys18, _orig_dl18 = _va.KEYS, dict(_va.DAILY_LEFT)
    _orig_il18, _orig_open18, _orig_used18, _orig_db18 = dict(_va.INSTANT_LEFT), _va._open, _va.used, _va.DB
    _orig_sleep18 = _va.time.sleep
    _va.time.sleep = lambda *a: None
    _tmpd18 = _tf18.mkdtemp()
    _tmpdb18 = Path(_tmpd18) / "v.db"
    _tcon18 = _sq18.connect(str(_tmpdb18))
    _tcon18.execute("CREATE TABLE usage_log (email TEXT, domain TEXT, key_idx INTEGER, status TEXT)")
    _tcon18.commit(); _tcon18.close()
    try:
        _va.KEYS, _va.DAILY_LEFT, _va.INSTANT_LEFT, _va.used, _va.DB = ["k1", "k2"], {}, {}, 0, _tmpdb18
        class _BoomOpen18:
            def __init__(self, *a, **k): pass
            def __enter__(self): raise TimeoutError("balance down")
            def __exit__(self, *a): return False
        _va._open = lambda *a, **k: _BoomOpen18()
        _d18, _i18, _ok18 = _va.quota()
        check("quota: 余额查询失败的 key 置 0（不塞 20）",
              _d18 == 0 and _ok18 is False and _va.DAILY_LEFT == {"k1": 0, "k2": 0}, str(_va.DAILY_LEFT))
        _va.KEYS, _va.DAILY_LEFT, _va.INSTANT_LEFT, _va.used = ["k1", "k2"], {"k1": 1, "k2": 1}, {}, 0
        _va.reset_runtime_state()
        _seq18 = []
        class _Resp18:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"status": "safe"}'
        def _fake_open18(url, timeout=45):
            if "key=k1" in url:
                _seq18.append("k1")
                raise _ue18.HTTPError(url, 401, "Unauthorized", {}, _io18.BytesIO(b"{}"))
            _seq18.append("k2")
            return _Resp18()
        _va._open = _fake_open18
        _st18, _d18r = _va.verify("a@b.com", 10)
        check("verify: 坏 key 耗尽重试置 0 并自动切下一个健康 key",
              _st18 == "safe" and _seq18 == ["k1", "k2"] and _va.DAILY_LEFT.get("k1") == 0,
              f"st={_st18} seq={_seq18} dl={_va.DAILY_LEFT}")
    finally:
        _va.KEYS, _va.DAILY_LEFT, _va.INSTANT_LEFT = _orig_keys18, _orig_dl18, _orig_il18
        _va._open, _va.used, _va.DB = _orig_open18, _orig_used18, _orig_db18
        _va.time.sleep = _orig_sleep18

    # 推箱失败 / 质检失败 → main 返回非零
    import outreach_push as _op18
    _orig_argv18 = sys.argv
    _orig_connect18 = _op18.sqlite3.connect
    _orig_push18, _orig_ens18, _orig_env18 = _op18.push_all, _op18.ensure_schema, _op18.load_env
    try:
        _op18.sqlite3.connect = lambda *a, **k: _orig_connect18(":memory:")
        _op18.ensure_schema = lambda con: None
        _op18.load_env = lambda: {}
        _base_row = {"company": "X", "email": "a@b.com", "persona_label": "x",
                     "subject": "s", "body": "b", "qa_status": "ok", "attr_tags": ""}
        _op18.push_all = lambda *a, **k: [dict(_base_row, draft_status="推送失败 typ=NO")]
        sys.argv = ["outreach_push.py", "--date", "2026-12-18"]
        _rc18 = _op18.main()
        check("outreach_push: 推送失败返回非零退出码", _rc18 == 1, str(_rc18))
        _op18.push_all = lambda *a, **k: [dict(_base_row, draft_status="已推草稿箱")]
        _rc18b = _op18.main()
        check("outreach_push: 全部成功返回 0", _rc18b == 0, str(_rc18b))
        # content_of 退订句在 Best 之前也能剔除
        _co18 = _op18.content_of('Hi team,\nBody line?\n\nNot relevant? Reply "no" and I won\'t follow up.\n\nBest,\nSuzhi Ou')
        check("content_of: 退订句在 Best 前也能剔除（问号不计）",
              "Not relevant" not in _co18 and _co18.count("?") == 1, repr(_co18))
    finally:
        sys.argv = _orig_argv18
        _op18.sqlite3.connect = _orig_connect18
        _op18.push_all, _op18.ensure_schema, _op18.load_env = _orig_push18, _orig_ens18, _orig_env18

    # ── [19] 2026-12-18：mode.json 切档 / plan.py 早班不归零 / 捞邮池放行 servo_hits=0 ──
    print()
    print("[19] mode.json 切档 / plan.py 早班边界 / 捞邮池 servo_hits=0 放行")
    import json as _j19
    import plan as _pl19
    import daily_card as _dc19
    import harvest_tavily as _ht19
    import deep_probe as _dp19
    import email_hunt as _eh19
    _mode19 = _j19.loads((Path(__file__).resolve().parent / "mode.json").read_text(encoding="utf-8"))
    check("mode.json: active_mode=fill 且 3 档齐全",
          _mode19.get("active_mode") == "fill"
          and set(_mode19.get("modes", {})) == {"fill", "steady", "scale"})
    _fname19, _fcfg19 = _pl19.load_mode(active="fill")
    _sname19, _scfg19 = _pl19.load_mode(active="scale")
    _stname19, _stcfg19 = _pl19.load_mode(active="steady")
    # 12-24 晚临时止血：fill 放宽到 anim3/catch_all2（12-25 后回调 1/1）
    check("mode.json 切档：fill 6/4/2/10/anim3(临时止血)｜scale cap15 catch_all2｜steady raw 50–80 + harvest 5/1",
          _fcfg19["card"] == {"terminal": 6, "channel_cap": 4, "catch_all_cap": 2,
                              "cap": 10, "animatronics_cap": 3}
          and _scfg19["card"]["cap"] == 15 and _scfg19["card"]["catch_all_cap"] == 2
          and _stcfg19["watermarks"]["raw_low"] == 50 and _stcfg19["watermarks"]["raw_high"] == 80
          and _stcfg19["harvest"]["term"] == 5 and _stcfg19["harvest"]["chan"] == 1,
          str(_scfg19["card"]))
    check("daily_card / harvest_tavily 读同一份 mode.json",
          _dc19.load_mode(active="fill")[1]["card"]["terminal"] == 6
          and _ht19.load_mode(active="fill")[1]["harvest"]["term"] == 10)
    _src19 = _j19.loads((Path(__file__).resolve().parent / "sources.json").read_text(encoding="utf-8"))
    check("sources.json 已移除 ratio（唯一真相在 mode.json）", "ratio" not in _src19)

    _p0_19 = _pl19.build_plan("fill", _fcfg19, raw=88, verify_n=0, inv_t=9, inv_c=19,
                              ca_term=10, daily=0, instant=100, ok=True, key_count=3)
    check("plan.py: daily_left=0 时待验目标仍按理论日容 42–60（不归零）",
          any("待验池" in x and "42–60" in x for x in _p0_19), str(_p0_19))
    check("plan.py: daily_left=0 → 不追验（早班只备货）",
          any("Reoon 实时" in x and "不追验" in x for x in _p0_19), str(_p0_19))
    _p40_19 = _pl19.build_plan("fill", _fcfg19, raw=88, verify_n=0, inv_t=9, inv_c=19,
                               ca_term=10, daily=40, instant=100, ok=True, key_count=3)
    check("plan.py: daily_left=40 ≥ min_loop_trigger 10 → 继续补筛/捞邮/再验",
          any("daily_left=40" in x and "继续补筛" in x for x in _p40_19), str(_p40_19))
    _pbad_19 = _pl19.build_plan("fill", _fcfg19, raw=20, verify_n=0, inv_t=9, inv_c=19,
                                ca_term=10, daily=0, instant=100, ok=False, key_count=3)
    check("plan.py: 余额查询失败不当成 0 额度 → 仍备货不追验",
          any("待验池" in x and "42–60" in x for x in _pbad_19)
          and any("余额查询失败" in x for x in _pbad_19), str(_pbad_19))
    check("plan.py: 输出 5–6 行", len(_p0_19) == 6, str(len(_p0_19)))

    _m19 = _sq18.connect(":memory:")
    _m19.row_factory = _sq18.Row
    _m19.execute("""CREATE TABLE candidates (
        id INTEGER PRIMARY KEY, domain TEXT, company TEXT, name TEXT, status TEXT,
        emails TEXT, f_what TEXT, bucket TEXT, verified_on TEXT, servo_hits INTEGER,
        verify_status TEXT)""")
    for _i in range(101, 127):
        _m19.execute("""INSERT INTO candidates VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                     (_i, f"term{_i}.com", "", f"T{_i}", "new", "", "x", "terminal", "", 0, ""))
    _m19.execute("""INSERT INTO candidates VALUES (200,'chan.com','','C','new','','x','channel_parked','',0,'')""")
    _m19.execute("""INSERT INTO candidates VALUES (201,'hasmail.com','','H','new','a@x.com','x','terminal','',0,'')""")
    _m19.execute("""INSERT INTO candidates VALUES (202,'verified.com','','V','new','','x','terminal','2026-12-17',0,'')""")
    _m19.execute("""INSERT INTO candidates VALUES (203,'unknownb.com','','U','new','','x','unknown','',0,'')""")
    _m19.execute("""INSERT INTO candidates VALUES (204,'nofwhat.com','','N','new','','','terminal','',0,'')""")
    _m19.execute("""INSERT INTO candidates VALUES (205,'rej.com','','R','rejected','','x','terminal','',0,'')""")
    _dp_pool19 = _dp19.select_pool(_m19)
    _eh_pool19 = _eh19.select_pool(_m19)
    check("deep_probe 选池：LIMIT 25 + 放行 servo_hits=0 终端 + 排除有邮箱/已验/未定性/已拒",
          len(_dp_pool19) == 25 and all(d.startswith("term") for d in _dp_pool19)
          and "chan.com" not in _dp_pool19 and "hasmail.com" not in _dp_pool19
          and "verified.com" not in _dp_pool19 and "unknownb.com" not in _dp_pool19
          and "nofwhat.com" not in _dp_pool19 and "rej.com" not in _dp_pool19,
          f"len={len(_dp_pool19)} first={_dp_pool19[:2]}")
    check("email_hunt 选池：LIMIT 20 + 放行 servo_hits=0 终端 + 排除不该捞的",
          len(_eh_pool19) == 20 and all((r["domain"] or "").startswith("term") for r in _eh_pool19),
          f"len={len(_eh_pool19)}")
    _dp40_19 = _dp19.select_pool(_m19, limit=40)
    check("deep_probe 选池：terminal 排在 channel 前", _dp40_19.index("chan.com") == 26, str(_dp40_19[-3:]))

    # ── [20] 2026-12-18 终版收口：OCR 18 条修补的回归 ──
    print()
    print("[20] 2026-12-18 终版收口：score=NULL / 域匹配 / SSRF / 超时熔断 / 版本号邮箱")
    import deep_probe as _dp20
    import email_hunt as _eh20
    import daily_card as _dc20

    # P1-1: score=NULL 不崩
    _cz20 = _dc20.caution_of({"emails": "", "location": "", "score": None})
    check("caution_of: score=None 不崩且仍提示官网信息少",
          "官网信息较少" in _cz20, repr(_cz20))
    # daily_card 姓名/职位按主邮箱来源统一
    _base20 = {"email_type": "personal", "hunter_email2": "", "hunter_name2": "",
               "hunter_position2": "", "hunter_verify2": "", "emails": ""}
    _mail_h20 = _dc20.email_cell(dict(_base20, verified_email="mike@x.com",
        hunter_email="MIKE@x.com", hunter_name="Mike Bailey", hunter_position="CTO",
        f_contact="Mike", f_contact_title="Founder"))
    _mail_b20 = _dc20.email_cell(dict(_base20, verified_email="mike@x.com",
        hunter_email="other@x.com", hunter_name="Other Person", hunter_position="CEO",
        f_contact="Mike Smith", f_contact_title="Founder"))
    check("email_cell: 主邮箱=hunter_email → Hunter 姓名+职位",
          "Mike Bailey" in _mail_h20 and "CTO" in _mail_h20 and "Founder" not in _mail_h20,
          repr(_mail_h20))
    check("email_cell: 主邮箱≠hunter_email → 背调姓名+职位",
          "Mike Smith" in _mail_b20 and "Founder" in _mail_b20
          and "Other Person" not in _mail_b20 and "CEO" not in _mail_b20, repr(_mail_b20))

    # P1-2: alpha.com 不收 alphabet.com
    _orig_sleep20 = _eh20.time.sleep
    _orig_tv20 = getattr(_eh20, "tv_rot", None)
    try:
        _eh20.time.sleep = lambda *a: None
        _eh20.tv_rot = lambda q, keys: "john@alphabet.com sales@alpha.com"
        _found20, _fmt20 = _eh20.hunt("alpha.com", "Alpha", ["k1"])
    finally:
        _eh20.time.sleep = _orig_sleep20
        if _orig_tv20 is not None:
            _eh20.tv_rot = _orig_tv20
    check("hunt: 域后缀精确匹配，alpha.com 不收 alphabet.com",
          "sales@alpha.com" in _found20 and "john@alphabet.com" not in _found20, str(_found20))
    check("company_core: J-Systems GmbH → Systems",
          _eh20.company_core("J-Systems GmbH") == "Systems", _eh20.company_core("J-Systems GmbH"))
    check("guess_emails: 单字名不生成 first.first@",
          _eh20.guess_emails("Alice", "example.com",
                             sample_emails=["alice.last@example.com"]) == ["alice@example.com"],
          str(_eh20.guess_emails("Alice", "example.com", sample_emails=["alice.last@example.com"])))

    # P1-3: sitemap <loc> SSRF 过滤 + 表单 action + JSON-LD mailto 清洗 + 版本号邮箱
    _orig_get20 = _dp20.get
    try:
        _dp20.get = lambda url, timeout=10: (
            '<urlset><url><loc>http://127.0.0.1/contact</loc></url>'
            '<url><loc>https://169.254.169.254/contact</loc></url>'
            '<url><loc>https://evil.com/contact</loc></url>'
            '<url><loc>https://target.com/contact</loc></url></urlset>')
        _pl20 = _dp20.pagelist("target.com")
        check("deep_probe pagelist: 只留同域 http/https sitemap URL（拦 SSRF）",
              "https://target.com/contact" in _pl20
              and not any(x in _pl20 for x in ("127.0.0.1", "169.254.169.254", "evil.com")),
              str(_pl20[:5]))
        _calls20 = []
        def _stub_get20(url, timeout=10):
            _calls20.append(url)
            if "sitemap.xml" in url:
                return ""
            if url.endswith("/contact"):
                return ('<form action="/send"><input name="email"></form>'
                        '<script>{"email":"mailto:User@Acme.com?subject=hi#x"}</script>'
                        'rspack@1.6.8 contact@yourstore.com real@target.com')
            return ""
        _dp20.get = _stub_get20
        _pr20 = _dp20.probe("target.com")
        check("deep_probe probe: form action 从开标签抓到 /send",
              _pr20["form"] and _pr20["form"]["action"].endswith("/send"), str(_pr20["form"]))
        check("deep_probe probe: JSON-LD mailto 去 ?/# 后续串",
              "user@acme.com" in _pr20["emails"], str(_pr20["emails"]))
        check("deep_probe EMAIL/BAD: 拦 rspack@1.6.8 与 yourstore",
              not _dp20.EMAIL.findall("rspack@1.6.8")
              and bool(_dp20.BAD.search("contact@yourstore.com")), ",".join(_pr20["emails"]))
        # 连续 2 次网络/TLS 失败熔断（不发 0.5s 睡眠）
        _orig_sleep_dp20 = _dp20.time.sleep
        _calls20.clear()
        try:
            _dp20.time.sleep = lambda *a: None
            _dp20.get = lambda url, timeout=10: (_calls20.append(url) or None)
            _pr_fail20 = _dp20.probe("slow.com")
        finally:
            _dp20.time.sleep = _orig_sleep_dp20
        check("deep_probe: 单域连续 2 次网络/TLS 失败熔断（不跑完所有路径）",
              len(_calls20) <= 3 and _pr_fail20["pages"] == 0, f"calls={_calls20}")
        check("deep_probe get 默认超时 10s", _orig_get20.__defaults__ and _orig_get20.__defaults__[0] == 10)
    finally:
        _dp20.get = _orig_get20

    check("harvest_tavily: 新插入同步写 root2id",
          "root2id[root_domain(d)] = cur.lastrowid" in
          (Path(__file__).resolve().parent / "harvest_tavily.py").read_text(encoding="utf-8"))

    # ── [21] 2026-12-21 新终端开挖 + 鬼屋降级 + 决策人升级闭环 ──
    print()
    print("[21] 2026-12-21：animatronics_cap / 新赛道路由 / f.last 推导 / 欧陆头衔 / upgrade-role")
    import outreach_route as _or21
    import verify_api as _va21
    _prods21 = _or21.load_products()
    # 12-24 晚临时止血：仅 fill 放宽到 3，steady/scale 保持 1；12-25 后回调 fill=1
    check("mode.json: steady/scale animatronics_cap=1；fill 临时=3(止血)",
          all(_dc20.load_mode(active=m)[1].get("card", {}).get("animatronics_cap") == 1
              for m in ("steady", "scale"))
          and _dc20.load_mode(active="fill")[1].get("card", {}).get("animatronics_cap") == 3)
    check("daily_card.is_animatronics: 鬼屋/特效识别与非鬼屋区分",
          _dc20.is_animatronics({"tree_node_id": "industry/animatronics", "name": "x"})
          and _dc20.is_animatronics({"tree_node_id": "", "name": "y", "f_what": "haunted attraction props"})
          and not _dc20.is_animatronics({"tree_node_id": "ecosystem/kit-shop", "name": "Trossen", "f_what": "robot arm kits"}))
    check("daily_card: --date 2026-12-22 参数存在",
          "--date" in (Path(__file__).resolve().parent / "daily_card.py").read_text(encoding="utf-8"))
    # 新终端选型缩圈
    _r21 = lambda what: {"f_what": what, "route_label": "", "recipient_title": ""}
    _w21 = _or21.suggest_skus(_r21("德国 WEISS ROBOTICS：智能伺服电动夹爪/抓取系统制造商"), "mfr_pragmatic", _prods21)
    check("suggest_skus: 工业夹爪/EoAT → DS-R014（不再默认 $6）",
          _w21 and _w21[0]["id"] == "DS-R014", str([x["id"] for x in _w21]))
    _c21 = _or21.suggest_skus(_r21("桌面 AI 陪伴机器人 / 情感交互机器人"), "mfr_pragmatic", _prods21)
    check("suggest_skus: 陪伴/桌面机器人 → DS-S009K(TTL) + DS-R047A/DS-S006L",
          _c21 and _c21[0]["id"] == "DS-S009K" and "DS-R047A" in [x["id"] for x in _c21],
          str([x["id"] for x in _c21]))
    _a21 = _or21.suggest_skus(_r21("温室通风阀门 / 实验室自动进样设备"), "mfr_pragmatic", _prods21)
    check("suggest_skus: 温室/农业/实验室进样 → DS-S020A-C / DS-S015M / DS-R014",
          _a21 and _a21[0]["id"] == "DS-S020A-C" and "DS-R014" in [x["id"] for x in _a21],
          str([x["id"] for x in _a21]))
    # verify_api phase_a_key：鬼屋排普通终端后、渠道前
    _named21 = {"bucket": "terminal", "location": "德国", "f_contact": "X", "hunter_name": "",
                "inferred_dm": "", "f_timing": "有采购", "tree_node_id": "industry/animatronics",
                "name": "animatronic", "f_what": "animatronic", "f_hook": "", "f_pain": "", "industry_tags": ""}
    _normal21 = dict(_named21, tree_node_id="industry/hands-grippers", name="Weiss", f_what="gripper")
    _chan21 = dict(_named21, bucket="channel_parked", tree_node_id="geo/de", name="shop", f_what="shop")
    k_n, k_a, k_c = _va21.phase_a_key(_normal21), _va21.phase_a_key(_named21), _va21.phase_a_key(_chan21)
    check("verify phase_a_key: 普通终端 < 鬼屋终端 < 渠道", k_n < k_a < k_c, f"{k_n} {k_a} {k_c}")
    # email_hunt f.last / flast + 单字名
    _eh21 = _eh20
    _g21 = _eh21.guess_emails("Karsten Weiss", "weiss-robotics.com",
                              sample_emails=["c.weiss@weiss-robotics.com"], allow_multi=True)
    check("guess_emails: 样本 c.weiss@ 推 k.weiss@（f.last）",
          "k.weiss@weiss-robotics.com" in _g21, str(_g21))
    _g21b = _eh21.guess_emails("Karsten Weiss", "weiss-robotics.com", allow_multi=True)
    check("guess_emails: 无样本 allow_multi 最多 4 个含 f.last/flast",
          len(_g21b) == 4 and "k.weiss@weiss-robotics.com" in _g21b
          and "kweiss@weiss-robotics.com" in _g21b, str(_g21b))
    check("ROLE_RE/NAME_RE: 欧陆变音与法定头衔",
          bool(_eh21.ROLE_RE.search("Geschäftsführer"))
          and bool(_eh21.ROLE_RE.search("Président"))
          and bool(_eh21.ROLE_RE.search("Amministratore Delegato"))
          and bool(_eh21.NAME_RE.search("François Müller")))
    _orig_fetch21 = _eh21.fetch
    try:
        _eh21.fetch = lambda url, timeout=15: ('{"results":[{"nom":"LOXAM",'
            '"dirigeants":[{"nom":"DEPREZ","prenoms":"GERARD","qualite":"Président de SAS"}]}]}')
        _fdm21 = _eh21.french_company_dm("", "Loxam")
    finally:
        _eh21.fetch = _orig_fetch21
    check("法国政府 API: 公司名匹配后提取 dirigeants",
          _fdm21 and "DEPREZ" in _fdm21["name"] and "Président" in _fdm21["title"], str(_fdm21))
    # upgrade 选池：只收非鬼屋 role_account；排除已 [upgrade]
    _m21 = _sq18.connect(":memory:")
    _m21.row_factory = _sq18.Row
    _m21.execute("""CREATE TABLE candidates (id INTEGER PRIMARY KEY, bucket TEXT, status TEXT,
        verify_status TEXT, sent_on TEXT, delivered_on TEXT, verify_note TEXT, inferred_dm TEXT,
        emails TEXT, f_what TEXT, location TEXT, tree_node_id TEXT, name TEXT, company TEXT,
        f_hook TEXT, f_pain TEXT, industry_tags TEXT, servo_hits INTEGER)""")
    _m21.executemany("INSERT INTO candidates VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
        (1, "terminal", "enriched", "role_account", "", "", "", '{"emails":["a@x.com"]}',
         "info@x.com", "robot arm kits", "德国", "ecosystem/kit-shop", "Trossen", "", "", "", "", 5),
        (2, "terminal", "enriched", "role_account", "", "", "", '{"emails":["b@x.com"]}',
         "info@y.com", "animatronic figure", "法国", "industry/animatronics", "Animate", "", "", "", "", 5),
        (3, "terminal", "enriched", "role_account", "", "", "old [upgrade]", '{"emails":["c@x.com"]}',
         "info@z.com", "kit", "德国", "ecosystem/kit-shop", "Done", "", "", "", "", 5),
    ])
    _up21 = _va21._upgrade_pool(_m21)
    check("verify _upgrade_pool: 只收非鬼屋 role_account 且未 [upgrade]",
          [r["id"] for r in _up21] == [1], str([r["id"] for r in _up21]))
    check("classify.py: 有 f_what 的行不被覆盖（锁定条件）",
          'bool((cur["f_what"] or "").strip())' in
          (Path(__file__).resolve().parent / "classify.py").read_text(encoding="utf-8"))
    check("seed_queue.py: 默认不 DELETE，仅 --reset 清空",
          "if a.reset:" in (Path(__file__).resolve().parent / "seed_queue.py").read_text(encoding="utf-8")
          and "DELETE FROM query_queue" in
          (Path(__file__).resolve().parent / "seed_queue.py").read_text(encoding="utf-8"))
    _q21 = _sq18.connect("file:" + str(Path(__file__).resolve().parent.parent / "02-线索" / "leads.db") + "?mode=ro", uri=True)
    _qcnt = {r[0]: r[1] for r in _q21.execute(
        "SELECT tree_node_id, COUNT(*) FROM query_queue WHERE tree_node_id IN "
        "('industry/companion-robots','industry/agri-automation','industry/lab-automation') "
        "GROUP BY 1")}
    _qkit = _q21.execute(
        "SELECT COUNT(*) FROM query_queue WHERE tree_node_id='ecosystem/kit-shop' "
        "AND query LIKE '%desktop robotic arm%'").fetchone()[0]
    _q21.close()
    check("query_queue: 25 条新终端词已入库（P1-P4 节点/样本词）",
          _qcnt.get("industry/companion-robots", 0) >= 6
          and _qcnt.get("industry/agri-automation", 0) >= 6
          and _qcnt.get("industry/lab-automation", 0) >= 6 and _qkit >= 1,
          str(_qcnt) + f" kit={_qkit}")
    _rtxt21 = (Path(__file__).resolve().parent / "outreach_route.py").read_text(encoding="utf-8")
    check("outreach_route: 工业夹爪/陪伴/农业/实验室规则已入码",
          all(tok in _rtxt21 for tok in ("DS-R014", "DS-S009K", "DS-S020A-C", "伺服电动夹爪")))
    import classify as _cl21
    _cr21 = {"domain": "weiss-robotics.com", "name": "Weiss Robotics",
             "f_what": "servo-electric gripper with IO-Link and ball screw",
             "location": "德国"}
    check("classify: 工业夹爪/IO-Link/EtherCAT/ball screw 防撞词 → hard_reject",
          _cl21.classify(_cr21)[0] == "hard_reject", str(_cl21.classify(_cr21)))

    # ── [22] 2026-12-21 审查收口：P1 + 低成本 P2 ──
    print()
    print("[22] 2026-12-21 审查收口：io-link 边界 / 瞬时失败 [recheck] / 邮箱截断 / 区域词边界")
    check("classify: RadioLink 不被 io-link 词边界误杀",
          _cl21.classify({"domain": "radiolink.com", "name": "RadioLink",
                          "f_what": "RadioLink RC receiver servo", "location": "美国"})[0] != "hard_reject")
    check("classify: robot kit shop 走渠道而非终端",
          _cl21.classify({"domain": "shop.co.uk", "name": "Robot Kit Shop",
                          "f_what": "robot kit shop for STEM education", "location": "英国"})[0] == "channel_parked")
    check("classify: text_of 剥离自写「分流:」标记",
          "分流:" not in _cl21.text_of({"note": "hello | 分流:仿生展具"}))
    check("verify region_rank: Indiana, USA=0 / India=2",
          _va21.region_rank("Indiana, USA") == 0 and _va21.region_rank("India") == 2,
          f"{_va21.region_rank('Indiana, USA')}/{_va21.region_rank('India')}")
    _m22 = _sq18.connect(":memory:")
    _m22.execute("CREATE TABLE candidates (id INTEGER PRIMARY KEY, verify_status TEXT, verified_on TEXT, "
                 "verify_note TEXT, verified_email TEXT, email_status TEXT, email_type TEXT)")
    _m22.execute("INSERT INTO candidates VALUES (1,'unknown','2026-12-18','old','x@x.com',NULL,NULL)")
    _va21.rec(_m22, 1, "error", "", "transient", verified=False)
    _r22 = _m22.execute("SELECT verify_status,verified_on,verify_note FROM candidates WHERE id=1").fetchone()
    check("verify rec: 瞬时失败不写 [recheck] 也不写 verified_on",
          _r22[1] is None and "[recheck]" not in (_r22[2] or ""), str(tuple(_r22)))
    _m22.execute("UPDATE candidates SET verify_status='unknown', verified_on='2026-12-18', verify_note='old' WHERE id=1")
    _va21.rec(_m22, 1, "safe", "x@x.com", "ok", verified=True)
    _r22b = _m22.execute("SELECT verify_status,verify_note FROM candidates WHERE id=1").fetchone()
    check("verify rec: 确证结果仍写 [recheck] 封顶",
          "[recheck]" in (_r22b[1] or ""), str(tuple(_r22b)))
    _long22 = ["a" * 120 + "@x.com", "b" * 120 + "@x.com", "c@x.com"]
    _j22 = _eh21.join_emails_fit(_long22, 250)
    check("email_hunt join_emails_fit: 只留完整地址，不截断半个邮箱",
          len(_j22) <= 250 and all(p in _long22 for p in _j22.split(",") if p),
          f"len={len(_j22)} {_j22[:40]}")
    check("outreach_route RE_EXEC: Vice President / Product Owner 不误判为高管",
          not _or21.RE_EXEC.search("Vice President of Sales")
          and not _or21.RE_EXEC.search("Product Owner")
          and bool(_or21.RE_EXEC.search("President"))
          and bool(_or21.RE_EXEC.search("CEO")))
    check("seed_queue 输出区分现有/本次新增",
          "本次新增" in (Path(__file__).resolve().parent / "seed_queue.py").read_text(encoding="utf-8"))


    # ── [23] 2026-12-21 B 线：综合电商拦截 / f_contact 直推 / 预算语义 / 退避 ──
    print()
    print("[23] 2026-12-21 B 线：大型综合电商拦截 / f_contact 直推 / 预算语义")
    check("classify: digitec.ch 域名级硬拦截 → rejected",
          _cl21.classify({"domain": "digitec.ch", "name": "Digitec",
                          "f_what": "在线数码商城", "location": "瑞士"})[0] == "hard_reject")
    check("classify: 垂直机器人/RC 店不被大型综合电商规则误杀",
          _cl21.classify({"domain": "nodna.de", "name": "Nodna",
                          "f_what": "robot kit shop for STEM education", "location": "德国"})[0] != "hard_reject")
    _src23 = _j19.loads((Path(__file__).resolve().parent / "sources.json").read_text(encoding="utf-8"))
    check("sources.json global_exclude: 大型综合电商域名已入列",
          all(x in _src23["global_exclude"] for x in ("digitec", "galaxus", "bol.com", "fnac", "mediamarkt", "rakuten")))
    check("email_hunt: f_contact 多姓名/Dr. 头衔可解析",
          _eh19.extract_contact_names("Dr. Shota Okujava / Dr. Jürgen Baier")
          == ["Shota Okujava", "Jürgen Baier"])
    _row23 = {"root_domain": "pib.rocks", "domain": "shop.pib.rocks",
              "f_contact": "Dr. Shota Okujava / Dr. Jürgen Baier",
              "f_contact_title": "Co-Founder/CEO / Co-Founder",
              "emails": "shop@pib.rocks", "company_size": None, "employees_count": None}
    _dm23 = _eh19.direct_upgrade_dm(_row23, extra_domains=["isento.de"])
    check("email_hunt: f_contact 直推不靠 Tavily，2 人×2 域×4 格式",
          _dm23 and _dm23.get("source") == "f_contact"
          and "shota.okujava@pib.rocks" in _dm23["emails"]
          and "juergen.baier@isento.de" in _dm23["emails"]
          and len(_dm23["emails"]) == 16,
          str(_dm23 and _dm23.get("emails")))
    import inspect as _inspect23
    check("email_hunt: infer/upgrade 默认 limit=20，且支持 --limit 0 全量",
          _inspect23.signature(_eh19.run_infer_dm).parameters["limit"].default == 20
          and "default=20" in (Path(__file__).resolve().parent / "email_hunt.py").read_text(encoding="utf-8"))
    check("harvest_tavily: 连续失败/432 退出并提示切 web_search",
          "web_search" in (Path(__file__).resolve().parent / "harvest_tavily.py").read_text(encoding="utf-8")
          and "return 3 if aborted else 0" in (Path(__file__).resolve().parent / "harvest_tavily.py").read_text(encoding="utf-8"))

    # verify 预算：瞬时失败不扣 used/DAILY_LEFT；收到有效 JSON 才扣
    _orig23 = (_va.KEYS, dict(_va.DAILY_LEFT), dict(_va.INSTANT_LEFT), _va._open, _va.used, _va.DB, _va.time.sleep)
    _td23 = _tf18.mkdtemp()
    _db23 = Path(_td23) / "v.db"
    _c23 = _sq18.connect(str(_db23))
    _c23.execute("CREATE TABLE usage_log (email TEXT, domain TEXT, key_idx INTEGER, status TEXT)")
    _c23.commit(); _c23.close()
    try:
        _va.KEYS, _va.DAILY_LEFT, _va.INSTANT_LEFT, _va.used, _va.DB = ["k1"], {"k1": 1}, {}, 0, _db23
        _va.time.sleep = lambda *a: None
        _va.reset_runtime_state()
        class _FailOpen23:
            def __enter__(self): raise TimeoutError("net down")
            def __exit__(self, *a): return False
        _va._open = lambda *a, **k: _FailOpen23()
        _st23, _ = _va.verify("a@b.com", 5)
        check("verify: 瞬时失败不扣 used/DAILY_LEFT", _st23 == "error" and _va.used == 0 and _va.DAILY_LEFT.get("k1") == 1,
              f"{_st23} used={_va.used} dl={_va.DAILY_LEFT}")
        _va.reset_runtime_state()   # 上一步瞬时失败已把 k1 记入本轮 bad_keys；单独测有效响应
        class _OkOpen23:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"status":"safe"}'
        _va._open = lambda *a, **k: _OkOpen23()
        _st23b, _ = _va.verify("a@b.com", 5)
        check("verify: 有效响应才扣 used/DAILY_LEFT", _st23b == "safe" and _va.used == 1 and _va.DAILY_LEFT.get("k1") == 0,
              f"{_st23b} used={_va.used} dl={_va.DAILY_LEFT}")
        # quota 瞬时失败后成功（退避重试）
        _va.KEYS, _va.DAILY_LEFT, _va.INSTANT_LEFT, _va.used = ["k1"], {}, {}, 0
        _cnt23 = {"n": 0}
        class _QOk23:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"remaining_daily_credits": 7, "remaining_instant_credits": 3}'
        def _qopen23(url, timeout=25):
            _cnt23["n"] += 1
            if _cnt23["n"] < 3:
                raise TimeoutError("transient")
            return _QOk23()
        _va._open = _qopen23
        _qd23, _qi23, _qok23 = _va.quota()
        check("quota: 瞬时失败退避重试后恢复，不把余额当 0",
              _qd23 == 7 and _qi23 == 3 and _qok23 is True and _cnt23["n"] == 3,
              f"{_qd23}/{_qi23}/{_qok23} tries={_cnt23['n']}")
    finally:
        _va.KEYS, _va.DAILY_LEFT, _va.INSTANT_LEFT, _va._open, _va.used, _va.DB, _va.time.sleep = _orig23


    # ── [24] 2026-12-21 出卡优先级 P0–P4 / P0 插队 ──
    print()
    print("[24] 2026-12-21 出卡优先级：P0 插队 / P1–P4 分级 / 鬼屋沉底")
    _base24 = {"bucket": "terminal", "f_hook": "x", "hunter_name": "", "hunter_position": "",
               "f_contact": "", "f_contact_title": "", "servo_hits": 0, "location": "德国",
               "verify_status": "safe", "email_type": "generic", "prio_override": None,
               "name": "X", "company": "", "f_what": "arm", "f_pain": "p",
               "industry_tags": "", "tree_node_id": "", "score": 1, "id": 1,
               "verify_status": "safe", "stars": 0}
    _r24 = lambda **kw: dict(_base24, **kw)
    check("daily_card: prio_override P0/P1 直接覆盖",
          dc.priority_of(_r24(prio_override="P0", name="animatronic")) == "P0"
          and dc.priority_of(_r24(prio_override="P1", name="animatronic")) == "P1")
    check("daily_card: 鬼屋终端最高 P3（不抢 P1/P2）",
          dc.priority_of(_r24(name="Halloween animatronic", hunter_name="A",
                              hunter_position="CEO")) == "P3")
    check("daily_card: 非鬼屋 + 已深背调 + 具名职位 → P1",
          dc.priority_of(_r24(hunter_name="A", hunter_position="CEO")) == "P1")
    check("daily_card: 非鬼屋 + 已深背调 + personal safe/valid → P1",
          dc.priority_of(_r24(email_type="personal", verify_status="safe")) == "P1"
          and dc.priority_of(_r24(email_type="personal", verify_status="valid")) == "P1")
    check("daily_card: 核心区已深背调 / servo_hits>=5 → P2",
          dc.priority_of(_r24(location="德国")) == "P2"
          and dc.priority_of(_r24(location="中国", servo_hits=5)) == "P2")
    check("daily_card: 其余终端 → P3",
          dc.priority_of(_r24(location="中国", servo_hits=1)) == "P3")
    check("daily_card: 渠道 核心区已背调 P2 / 次核心区 P3 / 新兴市场 P4",
          dc.priority_of(_r24(bucket="channel_parked", location="德国")) == "P2"
          and dc.priority_of(_r24(bucket="channel_parked", location="中国")) == "P3"
          and dc.priority_of(_r24(bucket="channel_parked", location="印度")) == "P4")
    _p0low = _r24(id=1, prio_override="P0", score=1)
    _hi = _r24(id=2, score=99, hunter_name="A", hunter_position="CEO")
    _ca = _r24(id=3, score=99, verify_status="catch_all")
    _anim = _r24(id=4, score=99, name="Halloween animatronic")
    _sorted24 = sorted([_anim, _hi, _ca, _p0low], key=dc.terminal_sort_key)
    check("daily_card: P0 低 score 终端压过普通高分终端/catch_all，鬼屋沉底",
          _sorted24[0]["id"] == 1 and _sorted24[-1]["id"] == 4,
          str([(x["id"], dc.priority_of(x)) for x in _sorted24]))
    _merged24 = dc.merge_catch_all_seats([_p0low, _hi], [_ca])
    check("daily_card: P0 终端排在普通 catch_all 席位之前（不被挤出 6 席）",
          [x["id"] for x in _merged24] == [1, 3, 2],
          str([x["id"] for x in _merged24]))
    check("daily_card: prio_rank 映射 P0=0 … P4=4",
          [dc.prio_rank(_r24(prio_override=p)) for p in ("P0", "P1", "P2", "P3", "P4")] == [0, 1, 2, 3, 4])


    # ── [25] 2026-12-22 A 线审查修复：person P1 / Dr.-Ing. / Budget / hunter 直推 / 网络熔断 ──
    print()
    print("[25] 2026-12-22 审查修复：person P1 / Dr.-Ing. / phase_upgrade Budget / hunter 直推 / 熔断")
    _b25 = dict(_base24)
    check("daily_card: email_type=person 同样拿 P1（兼容 Hunter 标记）",
          dc.priority_of(dict(_b25, email_type="person", verify_status="safe")) == "P1")
    check("email_hunt: Dr.-Ing. / Prof. Dr.-Ing. 头衔正确剥离",
          _eh19.extract_contact_names("Dr.-Ing. Hans Mueller") == ["Hans Mueller"]
          and _eh19.extract_contact_names("Prof. Dr.-Ing. Hans Mueller") == ["Hans Mueller"])
    _hr25 = {"root_domain": "acme.com", "domain": "acme.com", "f_contact": "",
             "f_contact_title": "", "hunter_name": "Jane Doe", "hunter_position": "CTO",
             "hunter_email": "jane@acme.com", "emails": "info@acme.com",
             "company_size": None, "employees_count": None}
    _hd25 = _eh19.direct_upgrade_dm(_hr25)
    check("email_hunt: hunter_name 直接本地直推，不要求 f_contact / Tavily",
          _hd25 and _hd25.get("source") == "hunter_name"
          and _hd25.get("name") == "Jane Doe"
          and "jane.doe@acme.com" in _hd25.get("emails", []),
          str(_hd25))
    # phase_upgrade 遇 Budget 正常返回（不抛异常）
    _pg25 = _sq18.connect(":memory:")
    _pg25.row_factory = _sq18.Row
    _orig_pool25, _orig_verify25 = _va._upgrade_pool, _va.verify
    _orig_keys25, _orig_dl25 = _va.KEYS, _va.DAILY_LEFT
    try:
        _row25 = {"id": 1, "name": "TestCo", "domain": "test.com", "servo_hits": 1,
                  "bucket": "terminal", "location": "德国", "hunter_name": "",
                  "hunter_position": "", "hunter_email": "", "f_contact": "",
                  "f_contact_title": "", "f_timing": "", "industry_tags": "",
                  "f_what": "robot", "verify_note": "", "emails": "a@test.com",
                  "inferred_dm": '{"email":"a@test.com","emails":["a@test.com"],"name":"A","title":"CEO"}',
                  "verified_email": "", "verify_status": "role_account", "tree_node_id": "", "company": ""}
        _va._upgrade_pool = lambda con: [_row25]
        def _boom_budget(*a, **k): raise _va.Budget()
        _va.verify = _boom_budget
        _pg25.execute("CREATE TABLE t (x INT)")
        _va.KEYS, _va.DAILY_LEFT = ["k1"], {"k1": 1}
        _va.reset_runtime_state()
        _hit25 = {"budget": False}
        def _boom_budget2(*a, **k):
            _hit25["budget"] = True
            raise _va.Budget()
        _va.verify = _boom_budget2
        _va.phase_upgrade(_pg25, 10)
        check("verify phase_upgrade: 中途 Budget 正常收尾（不抛出）",
              _hit25["budget"] is True)
    except _va.Budget:
        check("verify phase_upgrade: 中途 Budget 正常收尾（不抛出）", False)
    except Exception as _ex25:
        check("verify phase_upgrade: 中途 Budget 正常收尾（不抛出）", False, repr(_ex25))
    finally:
        _va._upgrade_pool, _va.verify = _orig_pool25, _orig_verify25
        _va.KEYS, _va.DAILY_LEFT = _orig_keys25, _orig_dl25
        _va.reset_runtime_state()
        _pg25.close()
    # 全局网络熔断：2 条错误冷却 60s；累计第 2 次冷却后熔断
    _orig_sleep25 = _va.time.sleep
    _va.time.sleep = lambda *a: None
    try:
        _va.reset_runtime_state()
        _r25 = [_va._net_record_failure() for _ in range(4)]
        check("verify: 全局连续网络异常两轮冷却后熔断",
              _r25[:3] == [False, False, False] and _r25[3] is True
              and _va.NET_STATE.get("open") is True,
              f"{_r25} state={_va.NET_STATE}")
        _ok25, _odl25 = _va.KEYS, _va.DAILY_LEFT
        try:
            _va.KEYS, _va.DAILY_LEFT = ["k1"], {"k1": 1}
            _va.reset_runtime_state()
            _va.RUN_BAD_KEYS.add("k1")
            check("verify: RUN_BAD_KEYS 在本轮 pick_key 中跳过坏 key",
                  _va.pick_key() is None, str(_va.RUN_BAD_KEYS))
        finally:
            _va.KEYS, _va.DAILY_LEFT = _ok25, _odl25
    finally:
        _va.time.sleep = _orig_sleep25
        _va.reset_runtime_state()
    check("harvest_tavily: 未使用的 urllib.error import 已移除",
          "import urllib.error" not in (Path(__file__).resolve().parent / "harvest_tavily.py").read_text(encoding="utf-8"))


    # ── [26] 2026-12-22 小修：infodesk 通用前缀 / 系统集成商硬拦截 / 直推候选不灌 emails ──
    print()
    print("[26] 2026-12-22 小修：infodesk / 工业系统集成商 / 直推候选不灌 emails")
    import status_map as _sm26
    import outreach_route as _or26
    import classify as _cl26
    import email_hunt as _eh26
    check("status_map: safe + infodesk@ → role",
          _sm26.map_status("safe", "infodesk@acme.com") == ("valid", "role"))
    check("outreach_route: infodesk@ → generic",
          _or26.is_generic_email("infodesk@acme.com") is True)
    _row26 = {"domain": "automatedsolutions.com.au", "location": "澳大利亚",
              "name": "Automatedsolutions", "title": "Automated Solutions Australia",
              "summary": "we design, engineer and integrate systems", "bio": "",
              "f_what": "FANUC 工业/协作机器人系统集成商", "f_supplier": "核心为 FANUC 机器人",
              "note": "FANUC 机器人集成商", "suppliers": "", "emails": "sales@automatedsolutions.com.au",
              "verified_email": "sales@automatedsolutions.com.au"}
    _b26, _s26, _why26 = _cl26.classify(_row26)
    check("classify: FANUC 系统集成商 → 硬拦截，不再落渠道池",
          _b26 == "hard_reject" and _s26 == "rejected" and "集成" in _why26,
          f"{_b26}/{_s26}/{_why26}")
    for _badword in ("rabbit", "abbott", "abbreviation"):
        _rw26 = dict(_row26, name="TestCo", summary=f"{_badword} system integrator",
                     f_what="", f_supplier="", note="")
        _bw26, _sw26, _wy26 = _cl26.classify(_rw26)
        check(f"classify: {_badword} 不因 abb 子串误判系统集成商",
              _bw26 != "hard_reject", f"{_bw26}/{_sw26}/{_wy26}")
    _ra26 = dict(_row26, name="ABB Integrator", summary="ABB system integrator",
                 f_what="", f_supplier="", note="")
    _br26, _sr26, _wr26 = _cl26.classify(_ra26)
    check("classify: ABB 独立词 + system integrator → 硬拦截",
          _br26 == "hard_reject", f"{_br26}/{_sr26}/{_wr26}")
    _br26c, _sr26c, _wr26c = _cl26.classify(dict(_ra26, name="TestCo", summary="ABB系统集成商"))
    check("classify: ABB紧邻中文(ABB系统集成商)仍命中硬拦截",
          _br26c == "hard_reject", f"{_br26c}/{_sr26c}/{_wr26c}")
    _br26r, _sr26r, _wr26r = _cl26.classify(dict(_ra26, name="TestCo", summary="rabbit系统集成商"))
    check("classify: rabbit紧邻中文不被 abb 子串误伤",
          _br26r != "hard_reject", f"{_br26r}/{_sr26r}/{_wr26r}")
    check("email_hunt: f_contact/hunter_name 直推不把猜想灌进 emails",
          _eh26.merge_learned_emails("shop@pib.rocks", ["shota@pib.rocks", "s.okujava@pib.rocks"], "hunter_name") == ["shop@pib.rocks"])
    check("email_hunt: 普通 --infer-dm 仍保留候选人+原公开邮箱",
          _eh26.merge_learned_emails("info@x.com", ["jane@x.com"], "tavily") == ["jane@x.com", "info@x.com"])


    # ── [27] 2026-12-22 下午班修复：已交付单保护 / enrich 逐行提交 + busy_timeout ──
    print()
    print("[27] 2026-12-22 下午班修复：已交付单不覆写 status / enrich 逐行提交")
    import tempfile, sqlite3
    import classify as _cl27
    import enrich_candidates as _ec27
    with tempfile.TemporaryDirectory(prefix="t_", ignore_cleanup_errors=True) as _td27:
        # --- classify: 已 delivered / sent_on 行只改 bucket + note，不覆写 status ---
        _db_cl27 = Path(_td27) / "cl.db"
        _cc27 = sqlite3.connect(str(_db_cl27))
        _cc27.executescript("""
            CREATE TABLE candidates (
              id INTEGER PRIMARY KEY, name TEXT, domain TEXT, title TEXT, summary TEXT,
              bio TEXT, f_what TEXT, f_supplier TEXT, note TEXT, suppliers TEXT,
              emails TEXT, verified_email TEXT, bucket TEXT, status TEXT,
              delivered_on TEXT, sent_on TEXT, location TEXT, servo_hits INTEGER,
              company TEXT, industry_tags TEXT, tree_node_id TEXT, f_hook TEXT, f_pain TEXT
            );
            INSERT INTO candidates (id,name,domain,summary,bucket,status,delivered_on,sent_on)
              VALUES (1,'DeliveredCo','x1.test','FANUC system integrator','channel_parked','delivered','2026-12-22','');
            INSERT INTO candidates (id,name,domain,summary,bucket,status,delivered_on,sent_on)
              VALUES (2,'SentCo','x2.test','FANUC system integrator','terminal','delivered','','2026-12-21');
            INSERT INTO candidates (id,name,domain,summary,bucket,status,delivered_on,sent_on)
              VALUES (3,'NormalCo','x3.test','FANUC system integrator','channel_parked','new','','');
        """)
        _cc27.commit(); _cc27.close()
        _old_db27, _old_argv27 = _cl27.DB, sys.argv[:]
        try:
            _cl27.DB = _db_cl27
            sys.argv = ["classify.py", "--write"]
            _cl27.main()
        finally:
            _cl27.DB = _old_db27
            sys.argv = _old_argv27
        _cc27 = sqlite3.connect(str(_db_cl27))
        _r1 = _cc27.execute("select status,bucket,note from candidates where id=1").fetchone()
        _r2 = _cc27.execute("select status,bucket,note from candidates where id=2").fetchone()
        _r3 = _cc27.execute("select status,bucket from candidates where id=3").fetchone()
        _cc27.close()
        check("classify: delivered_on 行命中 hard_reject 只改 bucket/note，status 保 delivered",
              _r1[0] == "delivered" and _r1[1] == "hard_reject" and "集成" in (_r1[2] or ""), str(_r1[:2]))
        check("classify: sent_on 行同样不覆写 status",
              _r2[0] == "delivered" and _r2[1] == "hard_reject", str(_r2[:2]))
        check("classify: 未交付行仍正常判 rejected",
              _r3[0] == "rejected" and _r3[1] == "hard_reject", str(_r3))

        # --- enrich: 网络抓取在事务外，逐行 UPDATE + commit；busy_timeout=30000 ---
        _db_en27 = Path(_td27) / "enr.db"
        _ce27 = sqlite3.connect(str(_db_en27))
        _ce27.executescript("""
            CREATE TABLE candidates (
              id INTEGER PRIMARY KEY, name TEXT, domain TEXT, location TEXT, status TEXT,
              stars INTEGER DEFAULT 0, fetched INTEGER DEFAULT 0, title TEXT, summary TEXT,
              servo_hits INTEGER DEFAULT 0, suppliers TEXT, emails TEXT,
              score INTEGER DEFAULT 0, enriched_on TEXT, note TEXT
            );
            INSERT INTO candidates (id,name,domain,location,status) VALUES (1,'A','a.test','','new');
            INSERT INTO candidates (id,name,domain,location,status) VALUES (2,'B','b.test','','new');
        """)
        _ce27.commit(); _ce27.close()
        _old_db27e, _old_en27, _old_sleep27 = _ec27.DB, _ec27.enrich_one, _ec27.time.sleep
        _conc27 = []
        def _fake_enrich27(rec):
            c2 = sqlite3.connect(str(_db_en27), timeout=1)
            c2.execute("PRAGMA busy_timeout=1500")
            c2.execute("BEGIN IMMEDIATE")
            c2.execute("UPDATE candidates SET note='concurrent_ok' WHERE id=?", (rec["id"],))
            c2.commit(); c2.close()
            _conc27.append(rec["id"])
            return {"title": "T", "summary": "S", "servo_hits": 0, "suppliers": "",
                    "emails": "", "score": 1, "ok_pages": 1}
        try:
            _ec27.DB = _db_en27
            _ec27.enrich_one = _fake_enrich27
            _ec27.time.sleep = lambda *a: None
            _ec27.run(limit=2)
            _cbt27 = _ec27.connect()
            _bt27 = _cbt27.execute("PRAGMA busy_timeout").fetchone()[0]
            _cbt27.close()
            _ce27 = sqlite3.connect(str(_db_en27))
            _rows27 = _ce27.execute("select id,fetched,note from candidates order by id").fetchall()
            _ce27.close()
        finally:
            _ec27.DB, _ec27.enrich_one, _ec27.time.sleep = _old_db27e, _old_en27, _old_sleep27
        check("enrich: HTTP 期间不持写锁（并发 BEGIN IMMEDIATE 可写）",
              len(_conc27) == 2, str(_conc27))
        check("enrich: 逐行 commit（两家都落盘 fetched=1）",
              len(_rows27) == 2 and all(r[1] == 1 for r in _rows27), str(_rows27))
        check("enrich: 连接 PRAGMA busy_timeout=30000",
              _bt27 == 30000, str(_bt27))

    # ── [28] 2026-12-23 欧洲职能前缀：anfrage/pedidos/obchod/sklep/biuro/kontakt → role/generic ──
    print()
    print("[28] 欧洲职能前缀识别（anfrage/pedidos/obchod/sklep/biuro/kontakt）")
    import status_map as _sm28
    import outreach_route as _or28
    import email_hunt as _eh28
    import verify_api as _va28
    for _p28 in ("anfrage", "pedidos", "obchod", "sklep", "biuro", "kontakt"):
        check(f"status_map: safe + {_p28}@ → role",
              _sm28.map_status("safe", f"{_p28}@acme.com") == ("valid", "role"))
        check(f"outreach_route: {_p28}@ → generic",
              _or28.is_generic_email(f"{_p28}@acme.com") is True)
        check(f"email_hunt: {_p28} 在 GENERIC_LOCAL", _p28 in _eh28.GENERIC_LOCAL)
        check(f"verify_api: {_p28} 在 GENERIC_LOCAL", _p28 in _va28.GENERIC_LOCAL)

    # ── [29] 2026-12-23 阶段 3 配合：approval_status 拦截 / 5–25g 微舵 / 欧洲职能前缀 ──
    print()
    print("[29] 阶段 3 配合：approval_status 拦截 / 微舵 5–25g / 欧洲职能前缀")
    import sqlite3 as _sq29, tempfile as _tf29
    import harvest_tavily as _ht29
    import outreach_route as _or29
    import status_map as _sm29
    with _tf29.TemporaryDirectory(prefix="t29_", ignore_cleanup_errors=True) as _td29:
        _qdb29 = Path(_td29) / "q29.db"
        _q29 = _sq29.connect(str(_qdb29))
        _q29.executescript("""
            CREATE TABLE query_queue (
              id INTEGER PRIMARY KEY, tree_node_id TEXT, bucket_hint TEXT,
              query TEXT, status TEXT, approval_status TEXT);
            INSERT INTO query_queue VALUES (1,'x','terminal','q1','pending','approved');
            INSERT INTO query_queue VALUES (2,'x','terminal','q2','pending','pending_approval');
            INSERT INTO query_queue VALUES (3,'x','terminal','q3','pending',NULL);
            INSERT INTO query_queue VALUES (4,'x','channel','q4','pending','rejected');
            INSERT INTO query_queue VALUES (5,'x','channel','q5','pending','approved');
        """)
        _q29.commit()
        _q29.row_factory = _sq29.Row
        _taken29 = [r["id"] for r in _ht29.take(_q29, 10, 10)]
        _q29.close()
        check("harvest_tavily: pending_approval 词绝不被选中，approved 词正常选中",
              _taken29 == [1, 3, 5], str(_taken29))
        _qold29 = _sq29.connect(str(Path(_td29) / "qold29.db"))
        _qold29.execute("CREATE TABLE query_queue (id INTEGER PRIMARY KEY, bucket_hint TEXT, status TEXT, query TEXT)")
        check("harvest_tavily: 无 approval_status 列时不追加过滤（旧库兼容）",
              _ht29._approved_sql(_qold29) == "")
        _qold29.close()

    _prods29 = _or29.load_products()
    _iloro29 = {
        "name": "Ilorobot",
        "f_what": "教育机器人自研厂，ilo Robot 含 4 个 SmartServo 7V 智能舵机",
        "f_pain": "每台 ilo Robot 用 4 个 SmartServo 7V",
        "f_hook": "ilo Robot 每台 4 个 SmartServo 7V 智能舵机（官网 €30/个单卖，POM horn、20g）；可做同规格 7V 智能舵机备选/降本",
    }
    _sku29 = [x["id"] for x in _or29.suggest_skus(_iloro29, "mfr_pragmatic", _prods29)]
    check("suggest_skus: Ilorobot 文本（20g 智能舵机）→ 微舵白名单 DS-S006L/DS-S006M/DS-R047A",
          _sku29 == ["DS-S006L", "DS-S006M", "DS-R047A"], str(_sku29))
    _prefs29 = ("anfrage", "pedidos", "obchod", "sklep", "biuro", "kontakt")
    check("欧洲职能前缀：六个前缀 safe → role 且 outreach_route 判 generic",
          all(_sm29.map_status("safe", f"{_p}@acme.com") == ("valid", "role")
              and _or29.is_generic_email(f"{_p}@acme.com") for _p in _prefs29))

    # ── [30] 2026-12-23 v3.4：通用箱称呼解耦 / 专业终端 SKU / qa_warnings / 公司名清洗 / registry 旁证 ──
    print()
    print("[30] v3.4：salutation_mode / 专业终端 SKU / qa_warnings / clean_brand_name / registry")
    import outreach_route as _or30
    import outreach_push as _op30
    import email_hunt as _eh30
    import doms as _doms30
    _sal30 = _or30.salutation_for("contact@acme-robotics.com", "Simon")
    _sal30p = _or30.salutation_for("simon@acme-robotics.com", "Simon")
    check("v3.4: 通用箱 salutation_mode=team + recipient_name='' + known_dm_name",
          _sal30 == {"salutation_mode": "team", "recipient_name": "", "known_dm_name": "Simon"}
          and _sal30p == {"salutation_mode": "person", "recipient_name": "Simon", "known_dm_name": ""},
          str(_sal30) + " | " + str(_sal30p))

    _prods30 = _or30.load_products()
    _sku30 = _or30.suggest_skus(
        {"bucket": "terminal", "f_what": "broadcast PTZ cinema camera head and gimbal systems"},
        "mfr_pragmatic", _prods30)
    _sku30_ids = [x["id"] for x in _sku30]
    check("v3.4: 广电/云台终端默认先推 DS-S020（再 DS-S015M / DS-S014M）",
          _sku30_ids == ["DS-S020", "DS-S015M", "DS-S014M"], str(_sku30_ids))

    _warn30 = _op30.qa_warnings(
        "Servo options", "Our 52 g unit is not a 20 g drop-in for the mount; not a direct replacement either.")
    check("v3.4: qa_warnings 命中错配自述，且 qa_check 原通过逻辑不受影响",
          bool(_warn30) and any("型号错配" in w for w in _warn30)
          and _op30.qa_check("Servo options", _good, "mfr_eng", _today, "美国") == [],
          str(_warn30))

    _nm30 = _doms30.clean_brand_name("docs.phospho.ai", "docs.phospho.ai")
    check("v3.4: clean_brand_name(docs.phospho.ai) → Phospho",
          _nm30 == "Phospho" and _doms30.clean_brand_name("docs.phospho.ai", "phospho.ai") == "Phospho",
          str(_nm30))

    _orig_tv30 = _eh30.tv_rot
    _seen_q30 = []
    def _fake_tv30(q, keys, n=6):
        _seen_q30.append(q)
        return ("Google Play listing: sales@acme-robot.com (store), "
                "Alice <alice@acme-robot.com>, bob@other-vendor.com, noreply@acme-robot.com")
    try:
        _eh30.tv_rot = _fake_tv30
        _reg30 = _eh30.hunt_registry_emails("www.acme-robot.com", ["k"])
    finally:
        _eh30.tv_rot = _orig_tv30
    check("v3.4: registry 旁证提取同域个人邮并过滤通用/异域/BAD 邮箱",
          bool(_reg30) and _reg30.get("email") == "alice@acme-robot.com"
          and _reg30.get("source_proof") == "app_store_registry"
          and _reg30.get("emails") == ["alice@acme-robot.com"]
          and _seen_q30 and "site:play.google.com" in _seen_q30[0],
          str(_reg30) + " | " + str(_seen_q30)[:120])
    _gh_repo30 = _eh30._extract_github_repo(
        {"contact_url": "https://github.com/acme-robotics/robot-arm/issues"})
    _gh_none30 = _eh30._extract_github_repo({"contact_url": "https://example.com/about"})
    check("v3.4: github_dm 可从 contact_url/f_what/bio 提取 repo，无链接返回空",
          _gh_repo30 == "acme-robotics/robot-arm" and _gh_none30 == "",
          f"{_gh_repo30!r}/{_gh_none30!r}")

    # ── [31] 12-23 联合审查收口：P1-7 / P2-11 / P2-12 / P2-13 / P2-14 / mailbox_redirect ──
    print()
    print("[31] 12-23 收口：公共后缀拦截 / qa明细 / 子域前缀 / 配额 / gateway / mailbox_redirect")
    import email_hunt as _eh31
    import outreach_push as _op31
    import doms as _doms31
    import deep_probe as _dp31
    import daily_card as _dc31
    import verify_api as _va31
    import sqlite3 as _sq31

    # P1-7：公共后缀污染 / 父域不可被接受
    _ev31_bad_gh = _eh31.extract_registry_emails("John <john@github.com>", "foo.github.com")
    _ev31_bad_uk = _eh31.extract_registry_emails("john@co.uk", "acme.co.uk")
    _ev31_ok_uk = _eh31.extract_registry_emails("alice@acme.co.uk", "acme.co.uk")
    _ev31_ok_sub = _eh31.extract_registry_emails("alice@sub.acme.co.uk", "acme.co.uk")
    check("P1-7: foo.github.com 拒 github.com、acme.co.uk 拒 co.uk；同域/合法子域放行",
          not _ev31_bad_gh and not _ev31_bad_uk
          and _ev31_ok_uk == ["alice@acme.co.uk"]
          and _ev31_ok_sub == ["alice@sub.acme.co.uk"],
          f"{_ev31_bad_gh}/{_ev31_bad_uk}/{_ev31_ok_uk}/{_ev31_ok_sub}")

    # P2-12：补齐 www2/www3/it/jp
    check("P2-12: clean_brand_name 过滤 www2/www3/it/jp 前缀",
          _doms31.clean_brand_name("www2.acme.com", "www2.acme.com") == "Acme"
          and _doms31.clean_brand_name("www3.acme.com", "www3.acme.com") == "Acme"
          and _doms31.clean_brand_name("jp.acme.com", "jp.acme.com") == "Acme"
          and _doms31.clean_brand_name("it.acme.com", "it.acme.com") == "Acme",
          str([_doms31.clean_brand_name(x, x) for x in ("www2.acme.com", "www3.acme.com", "jp.acme.com", "it.acme.com")]))

    # P2-11：Excel qa_status 保留具体命中短语
    _status31 = _op31._qa_status_with_warnings("通过", ["疑似型号错配：not a drop-in"])
    check("P2-11: qa_status 保留具体错配短语（与工作台明细对齐）",
          _status31 == "通过（疑似型号错配：not a drop-in，人工复核）", _status31)

    # P2-14：github_dm 空 bucket 直接拒绝
    _gh31_empty = _eh31.github_dm({"bucket": "", "domain": "acme.com",
                                   "contact_url": "https://github.com/acme/repo"})
    _gh31_chan = _eh31.github_dm({"bucket": "channel_parked", "domain": "acme.com",
                                  "contact_url": "https://github.com/acme/repo"})
    check("P2-14: github_dm 空 bucket / 非 terminal 直接返回 None（不发网络请求）",
          _gh31_empty is None and _gh31_chan is None, f"{_gh31_empty!r}/{_gh31_chan!r}")

    # P2-13：regular >= limit 时 registry 仍拿到名额；mailbox_redirect 插队最高
    _regu31 = [{"id": i, "source": "tavily"} for i in range(10)]
    _regst31 = [{"id": 100 + i, "source": "tavily"} for i in range(5)]
    _merged31 = _eh31.merge_infer_targets(_regu31, _regst31, limit=5)
    _merged31_1 = _eh31.merge_infer_targets(_regu31, _regst31, limit=1)
    _merged31_pri = _eh31.merge_infer_targets(
        [{"id": 1, "source": "tavily"}, {"id": 2, "source": "mailbox_redirect"}],
        [{"id": 3, "source": "tavily"}], limit=2)
    check("P2-13: regular 10 + registry 5 / limit 5 不饿死 registry，limit 1 也保底",
          len(_merged31) == 5 and sum(1 for x in _merged31 if x["id"] >= 100) >= 1
          and any(x["id"] >= 100 for x in _merged31_1)
          and _merged31_pri[0]["id"] == 2,
          f"{[x['id'] for x in _merged31]} | {[x['id'] for x in _merged31_1]} | {[x['id'] for x in _merged31_pri]}")

    # mailbox_redirect 优先级：爬网 / email_hunt / 验活 / 出卡
    _m31 = _sq31.connect(":memory:"); _m31.row_factory = _sq31.Row
    _m31.execute("""CREATE TABLE candidates (
        id INTEGER PRIMARY KEY, source TEXT, domain TEXT, company TEXT, name TEXT, status TEXT,
        emails TEXT, f_what TEXT, bucket TEXT, verified_on TEXT, servo_hits INTEGER,
        verify_status TEXT, location TEXT, root_domain TEXT, inferred_dm TEXT, sent_on TEXT,
        delivered_on TEXT, f_contact TEXT, hunter_name TEXT, verify_note TEXT, fetched INT,
        score INT, prio_override TEXT)""")
    _m31.execute("""INSERT INTO candidates
        (id,source,domain,company,name,status,emails,f_what,bucket,verified_on,servo_hits,
         verify_status,location,root_domain,inferred_dm,sent_on,delivered_on,f_contact,
         hunter_name,verify_note,fetched,score,prio_override)
        VALUES (1,'tavily','normal.com','','Normal','new','','x','terminal','',99,'','美国','normal.com','','','','','','',0,0,'')""")
    _m31.execute("""INSERT INTO candidates
        (id,source,domain,company,name,status,emails,f_what,bucket,verified_on,servo_hits,
         verify_status,location,root_domain,inferred_dm,sent_on,delivered_on,f_contact,
         hunter_name,verify_note,fetched,score,prio_override)
        VALUES (2,'mailbox_redirect','redir.com','','Redir','new','','x','terminal','',0,'','美国','redir.com','','','','','','',0,0,'')""")
    _dp31_pool = _dp31.select_pool(_m31, limit=1)
    _eh31_pool = _eh31.select_pool(_m31, limit=1)
    _m31.execute("UPDATE candidates SET emails='info@'||domain, verify_status='catch_all' WHERE id IN (1,2)")
    _reg31_pool2 = _eh31.select_registry_targets(_m31, limit=1)
    _va31_pool = _va31._phase_a_pool(_m31)
    _dc31_redir = {"id": 2, "bucket": "terminal", "source": "mailbox_redirect",
                   "location": "美国", "prio_override": "", "servo_hits": 0, "score": 0}
    _dc31_norm = {"id": 1, "bucket": "terminal", "source": "tavily",
                  "location": "美国", "prio_override": "P0", "servo_hits": 99, "score": 99}
    check("mailbox_redirect 在 deep_probe/email_hunt/verify 池与出卡排序均插到最前",
          _dp31_pool == ["redir.com"]
          and _eh31_pool[0]["domain"] == "redir.com"
          and _reg31_pool2[0]["id"] == 2
          and _va31_pool[0]["id"] == 2
          and _dc31.terminal_sort_key(_dc31_redir) < _dc31.terminal_sort_key(_dc31_norm),
          f"dp={_dp31_pool} eh={[r['domain'] for r in _eh31_pool]} reg={[r['id'] for r in _reg31_pool2]} va={[r['id'] for r in _va31_pool]}")
    _m31.close()

    # ── [32] 2026-12-23 v4.0-Shadow Phase 1：--db / --exclude-db / --batch-id / --reserve-daily / --daily-only ──
    print()
    print("[32] v4.0-Shadow Phase 1：影子库隔离 / 跨库去重 / 批次词 / 日额底仓")
    import harvest_tavily as _ht32
    import enrich_candidates as _ec32
    import classify as _cl32
    import deep_probe as _dp32
    import email_hunt as _eh32
    import verify_api as _va32
    import tempfile as _tf32, subprocess as _sp32, os as _os32, shutil as _sh32
    _td32 = Path(_tf32.mkdtemp(prefix="shadow32_"))
    _ROOT32 = Path(__file__).resolve().parent.parent

    # 主库（只读参照）：candidates + leads 均有主域，mtime/bytes 零变动
    _maindb32 = _td32 / "main32.db"
    _mc32 = _sq31.connect(str(_maindb32))
    _mc32.executescript("""
        CREATE TABLE candidates (id INTEGER PRIMARY KEY, root_domain TEXT, domain TEXT);
        CREATE TABLE leads (id INTEGER PRIMARY KEY, domain TEXT);
        INSERT INTO candidates VALUES (1,'main-known.com','www.main-known.com');
        INSERT INTO leads VALUES (1,'lead-known.com');
    """)
    _mc32.commit(); _mc32.close()
    _mbytes32 = _maindb32.read_bytes(); _mmtime32 = _maindb32.stat().st_mtime_ns

    # 影子库：query_queue 两批 + 已审批/待审批混合
    _shdb32 = _td32 / "shadow32.db"
    _sc32 = _sq31.connect(str(_shdb32))
    _sc32.executescript("""
        CREATE TABLE query_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT, tree_node_id TEXT NOT NULL,
            bucket_hint TEXT NOT NULL, query TEXT NOT NULL UNIQUE,
            status TEXT DEFAULT 'pending', used_on TEXT, found_cnt INTEGER DEFAULT 0,
            created_on TEXT DEFAULT (date('now')), batch_id INTEGER,
            approval_status TEXT DEFAULT 'approved');
        CREATE TABLE candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, handle TEXT, repo TEXT,
            name TEXT, domain TEXT, website TEXT, company TEXT, location TEXT,
            gh_email TEXT, bio TEXT, stars INTEGER DEFAULT 0, status TEXT DEFAULT 'new',
            found_on TEXT, fetched INTEGER DEFAULT 0, emails TEXT, servo_hits INTEGER DEFAULT 0,
            contact_url TEXT, tree_node_id TEXT, bucket TEXT, root_domain TEXT);
        CREATE TABLE candidate_nodes (
            candidate_id INTEGER, tree_node_id TEXT, query_id INTEGER, hit_on TEXT);
        INSERT INTO query_queue (tree_node_id,bucket_hint,query,status,batch_id,approval_status) VALUES
            ('t/1','terminal','q batch1 A','pending',1,'approved'),
            ('t/2','channel','q batch1 B','pending',1,'approved'),
            ('t/3','terminal','q batch2 A','pending',2,'approved'),
            ('t/4','terminal','q batch1 unapproved','pending',1,'pending_approval');
    """)
    _sc32.commit(); _sc32.close()

    _orig32 = (_ht32.keys, _ht32.tv, _ht32.time.sleep)
    _ht32.keys = lambda: ["k32"]
    _ht32.tv = lambda q, k, n=15: [
        {"url": "https://main-known.com/a", "title": "MainKnown"},
        {"url": "https://www.lead-known.com/b", "title": "LeadKnown"},
        {"url": "https://new-shadow.com/c", "title": "NewShadow"},
    ]
    _ht32.time.sleep = lambda *a, **kw: None
    _old_argv32 = sys.argv
    try:
        sys.argv = ["harvest_tavily.py", "--db", str(_shdb32),
                    "--exclude-db", str(_maindb32), "--batch-id", "1"]
        _rc32 = _ht32.main()
    finally:
        sys.argv = _old_argv32
        _ht32.keys, _ht32.tv, _ht32.time.sleep = _orig32
    _sc32 = _sq31.connect(str(_shdb32)); _sc32.row_factory = _sq31.Row
    _newdoms32 = [r["domain"] for r in _sc32.execute("SELECT domain FROM candidates")]
    _qstat32 = {r["id"]: (r["status"], r["approval_status"]) for r in _sc32.execute("SELECT id,status,approval_status FROM query_queue")}
    _sc32.close()
    check("v4.0-P1: --exclude-db 跨库主域去重（candidates+leads）且主库 mtime/bytes 零变动",
          _rc32 == 0 and _newdoms32 == ["new-shadow.com"]
          and _maindb32.read_bytes() == _mbytes32
          and _maindb32.stat().st_mtime_ns == _mmtime32,
          f"rc={_rc32} new={_newdoms32} main_unchanged={_maindb32.read_bytes()==_mbytes32 and _maindb32.stat().st_mtime_ns==_mmtime32}")

    check("v4.0-P1: --batch-id 仅消费目标批次的 pending 且已审批词（同批待审批/他批不动）",
          _qstat32.get(1, (None,))[0] == "done" and _qstat32.get(2, (None,))[0] == "done"
          and _qstat32.get(3, (None,))[0] == "pending"
          and _qstat32.get(4, (None,))[0] == "pending",
          str(_qstat32))

    # 4 个脚本 --db 隔离读写
    # 1) enrich_candidates --cc-tld 写临时库
    _edb32 = _td32 / "enrich32.db"
    _ec32_conn = _sq31.connect(str(_edb32))
    _ec32_conn.execute("CREATE TABLE candidates (id INTEGER PRIMARY KEY, domain TEXT, location TEXT)")
    _ec32_conn.execute("INSERT INTO candidates VALUES (1,'shop.example.de','')")
    _ec32_conn.commit(); _ec32_conn.close()
    _r_ec32 = _sp32.run([sys.executable, str(_ROOT32 / "tools" / "enrich_candidates.py"),
                         "--cc-tld", "--db", str(_edb32)], capture_output=True, text=True, timeout=30)
    _ec32_conn = _sq31.connect(str(_edb32))
    _loc32 = _ec32_conn.execute("SELECT location FROM candidates WHERE id=1").fetchone()[0]
    _ec32_conn.close()
    check("v4.0-P1: enrich_candidates --db 隔离读写（ccTLD 补国落影子库）",
          _r_ec32.returncode == 0 and _loc32 == "德国",
          f"rc={_r_ec32.returncode} loc={_loc32!r}")

    # 2) classify --db 写临时库（servo 文本 → terminal）
    _cdb32 = _td32 / "classify32.db"
    _cl32_conn = _sq31.connect(str(_cdb32))
    _cl32_conn.execute("""CREATE TABLE candidates (
        id INTEGER PRIMARY KEY, domain TEXT, name TEXT, status TEXT, bucket TEXT,
        note TEXT, f_what TEXT, delivered_on TEXT, sent_on TEXT, location TEXT)""")
    _cl32_conn.execute("INSERT INTO candidates VALUES (1,'example.de','Robot arm servo','new','','','','','','')")
    _cl32_conn.commit(); _cl32_conn.close()
    _r_cl32 = _sp32.run([sys.executable, str(_ROOT32 / "tools" / "classify.py"),
                         "--write", "--db", str(_cdb32)], capture_output=True, text=True, timeout=30)
    _cl32_conn = _sq31.connect(str(_cdb32))
    _clrow32 = _cl32_conn.execute("SELECT bucket,status FROM candidates WHERE id=1").fetchone()
    _cl32_conn.close()
    check("v4.0-P1: classify --db 隔离读写（临时库落 bucket）",
          _r_cl32.returncode == 0 and _clrow32[0] == "terminal",
          f"rc={_r_cl32.returncode} row={_clrow32}")

    # 3) deep_probe --db 写临时库（mock probe，不触网）
    _ddb32 = _td32 / "deep32.db"
    _dp32_conn = _sq31.connect(str(_ddb32))
    _dp32_conn.execute("""CREATE TABLE candidates (
        id INTEGER PRIMARY KEY, domain TEXT, emails TEXT, fetched INTEGER,
        status TEXT, note TEXT, email_context TEXT)""")
    _dp32_conn.execute("INSERT INTO candidates VALUES (1,'probe.example','',0,'new','','')")
    _dp32_conn.commit(); _dp32_conn.close()
    _orig_probe32 = _dp32.probe
    _dp32.probe = lambda d: {"domain": d, "emails": {"alice@probe.example"}, "form": None,
                             "context": {"source": "mock"}, "pages": 1}
    _old_argv_dp32 = sys.argv
    try:
        sys.argv = ["deep_probe.py", "--domains", "probe.example",
                    "--write", "--db", str(_ddb32)]
        _rc_dp32 = _dp32.main()
    finally:
        sys.argv = _old_argv_dp32
        _dp32.probe = _orig_probe32
    _dp32_conn = _sq31.connect(str(_ddb32))
    _dprow32 = _dp32_conn.execute("SELECT emails,status FROM candidates WHERE id=1").fetchone()
    _dp32_conn.close()
    check("v4.0-P1: deep_probe --db 隔离读写（临时库写回邮箱）",
          _rc_dp32 == 0 and _dprow32[0] == "alice@probe.example",
          f"rc={_rc_dp32} row={_dprow32}")

    # 4) email_hunt --db：run_infer_dm 必须连传入库（且 --list 走传入库）
    _ehdb32 = _td32 / "email32.db"
    _eh32_conn = _sq31.connect(str(_ehdb32))
    _eh32_conn.executescript("""
        CREATE TABLE candidates (
            id INTEGER PRIMARY KEY, domain TEXT, root_domain TEXT, name TEXT, company TEXT,
            bucket TEXT, status TEXT, f_what TEXT, location TEXT, emails TEXT,
            f_contact TEXT, hunter_name TEXT, verify_status TEXT, verify_note TEXT,
            verified_on TEXT, sent_on TEXT, delivered_on TEXT, inferred_dm TEXT,
            servo_hits INTEGER, company_size TEXT, employees_count INTEGER);
        INSERT INTO candidates (id,domain,root_domain,name,company,bucket,status,f_what,location,
            emails,f_contact,hunter_name,verify_status,verify_note,verified_on,sent_on,
            delivered_on,inferred_dm,servo_hits,company_size,employees_count)
        VALUES (1,'mail.example','mail.example','Mail','Mail','terminal','new','x','美国',
            'info@mail.example','','','role_account','','','','','','0','','0');
    """)
    _eh32_conn.commit(); _eh32_conn.close()
    _orig_keys32 = _eh32.load_keys
    _orig_deep32 = _eh32.wsc.has_deepseek_key
    _eh32.load_keys = lambda: []
    _eh32.wsc.has_deepseek_key = lambda: False     # 隔离本地 .env 的 DEEPSEEK_API_KEY；无 key 必走早退分支
    _out32 = ""
    try:
        import io as _io32, contextlib as _ctx32
        _buf32 = _io32.StringIO()
        with _ctx32.redirect_stdout(_buf32):
            _rc_eh32 = _eh32.run_infer_dm(limit=5, db_path=_ehdb32)
        _out32 = _buf32.getvalue()
    finally:
        _eh32.load_keys = _orig_keys32
        _eh32.wsc.has_deepseek_key = _orig_deep32
    _eh32_conn = _sq31.connect(str(_ehdb32))
    _eh_cols32 = {r[1] for r in _eh32_conn.execute("PRAGMA table_info(candidates)")}
    _eh32_conn.close()
    check("v4.0-P1: email_hunt --db / run_infer_dm(db_path) 连接到传入影子库",
          _rc_eh32 == 2 and "inferred_dm" in _eh_cols32 and "没有 Tavily key" in _out32,
          f"rc={_rc_eh32} inferred_col={'inferred_dm' in _eh_cols32} no_key_msg={'没有 Tavily key' in _out32}")

    # 5) verify_api：--reserve-daily 底仓熔断 + --daily-only 互斥
    check("v4.0-P1: verify_api effective_budget 底仓熔断（=底仓/低于底仓均 0 消耗）",
          _va32.effective_budget(40, 197, False, 0, 0) == 40
          and _va32.effective_budget(40, 197, False, 15, 0) == 25
          and _va32.effective_budget(15, 197, False, 15, 0) == 0
          and _va32.effective_budget(10, 197, False, 15, 0) == 0
          and _va32.effective_budget(40, 197, False, 15, 100) == 25,
          str([_va32.effective_budget(*x) for x in [(40,197,False,0,0),(40,197,False,15,0),(15,197,False,15,0),(10,197,False,15,0),(40,197,False,15,100)]]))
    _r_va32 = _sp32.run([sys.executable, str(_ROOT32 / "tools" / "verify_api.py"),
                         "--daily-only", "--allow-instant"],
                        capture_output=True, text=True, timeout=30)
    check("v4.0-P1: verify_api --daily-only 与 --allow-instant 互斥直接报错退出",
          _r_va32.returncode != 0 and "互斥" in ((_r_va32.stdout or "") + (_r_va32.stderr or "")),
          f"rc={_r_va32.returncode} out={((_r_va32.stdout or '')+(_r_va32.stderr or ''))[:160]}")

    _sh32.rmtree(_td32, ignore_errors=True)

    # ── [33] 2026-12-24 全库 Tavily → DeepSeek Search 兜底 + Hunter restricted_account 熔断 ──
    print()
    print("[33] 12-24 web_search 兜底 / harvest 兜底落 websearch / 双源失败 rc=3 / Hunter 受限熔断")
    import web_search_client as _wsc33
    import harvest_tavily as _ht33
    import hunter as _hu33
    import company_info as _ci33
    import urllib.error as _ue33
    import io as _io33
    import contextlib as _ctx33
    import tempfile as _tf33
    import shutil as _sh33

    _td33 = Path(_tf33.mkdtemp(prefix="ws33_"))

    # 1) search_with_fallback：Tavily 全失败/无 Key → DeepSeek Search；allow_fallback=False 仍抛错
    _o_ts33, _o_ds33 = _wsc33._tavily_search, _wsc33.deepseek_search
    _seen33 = []
    try:
        def _bad_tav33(q, k, limit=10):
            _seen33.append(k)
            raise _wsc33.TavilyHTTPError(432, "quota")
        _wsc33._tavily_search = _bad_tav33
        _wsc33.deepseek_search = lambda q, limit=10: [
            {"title": "DS", "url": "https://ds.example/a", "content": "ok"}]
        _items33, _bk33 = _wsc33.search_with_fallback("q", tavily_keys=["k1", "k2"], limit=5)
        _ok33a = (_bk33 == "deepseek_search" and _seen33 == ["k1", "k2"]
                  and _items33 == [{"title": "DS", "url": "https://ds.example/a", "content": "ok"}])
        _seen33.clear()
        _items33b, _bk33b = _wsc33.search_with_fallback("q", tavily_keys=[], limit=5)
        _ok33b = _bk33b == "deepseek_search" and _items33b and _items33b[0]["url"] == "https://ds.example/a"
        _raised33 = False
        try:
            _wsc33.search_with_fallback("q", tavily_keys=[], allow_fallback=False)
        except _wsc33.WebSearchError:
            _raised33 = True
        _wsc33._tavily_search = lambda q, k, limit=10: [
            {"title": "TV", "url": "https://tv.example", "content": "tv"}]
        _items33c, _bk33c = _wsc33.search_with_fallback("q", tavily_keys=["k"], allow_fallback=False)
        _ok33c = _bk33c == "tavily" and _items33c[0]["url"] == "https://tv.example"
    finally:
        _wsc33._tavily_search, _wsc33.deepseek_search = _o_ts33, _o_ds33
    check("12-24: search_with_fallback Tavily 失败/无 Key 降级 DeepSeek，allow_fallback=False 不降级",
          _ok33a and _ok33b and _raised33 and _ok33c,
          f"a={_ok33a} b={_ok33b} raised={_raised33} c={_ok33c}")

    def _mk_htdb33(name):
        p = _td33 / name
        c = _sq31.connect(str(p))
        c.executescript("""
            CREATE TABLE query_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT, tree_node_id TEXT NOT NULL,
                bucket_hint TEXT NOT NULL, query TEXT NOT NULL UNIQUE,
                status TEXT DEFAULT 'pending', used_on TEXT, found_cnt INTEGER DEFAULT 0,
                created_on TEXT DEFAULT (date('now')), batch_id INTEGER,
                approval_status TEXT DEFAULT 'approved');
            CREATE TABLE candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, handle TEXT, repo TEXT,
                name TEXT, domain TEXT, website TEXT, company TEXT, location TEXT,
                gh_email TEXT, bio TEXT, stars INTEGER DEFAULT 0, status TEXT DEFAULT 'new',
                found_on TEXT, fetched INTEGER DEFAULT 0, emails TEXT, servo_hits INTEGER DEFAULT 0,
                contact_url TEXT, tree_node_id TEXT, bucket TEXT, root_domain TEXT);
            CREATE TABLE candidate_nodes (
                candidate_id INTEGER, tree_node_id TEXT, query_id INTEGER, hit_on TEXT);
            INSERT INTO query_queue (tree_node_id,bucket_hint,query,status,batch_id,approval_status)
                VALUES ('t/1','terminal','q fallback test','pending',1,'approved');
        """)
        c.commit(); c.close()
        return p

    # 2) harvest_tavily：Tavily 432 → DeepSeek Search 兜底落库 source=websearch
    _db33a = _mk_htdb33("ht_fallback.db")
    _o_ht33 = (_ht33.keys, _ht33.tv, _ht33.time.sleep, _wsc33.search_with_fallback)
    _old_argv33 = sys.argv
    try:
        _ht33.keys = lambda: ["k432"]
        def _tv432_33(q, k, n=15):
            raise _ue33.HTTPError("https://api.tavily.com/search", 432, "quota", {}, _io33.BytesIO(b""))
        _ht33.tv = _tv432_33
        _ht33.time.sleep = lambda *a, **k: None
        _wsc33.search_with_fallback = lambda q, tavily_keys=None, limit=10, allow_fallback=True: (
            [{"title": "Fallback", "url": "https://fallback-new.com/x", "content": "ok"}], "deepseek_search")
        sys.argv = ["harvest_tavily.py", "--db", str(_db33a), "--batch-id", "1"]
        _rc33a = _ht33.main()
    finally:
        sys.argv = _old_argv33
        _ht33.keys, _ht33.tv, _ht33.time.sleep, _wsc33.search_with_fallback = _o_ht33
    _c33a = _sq31.connect(str(_db33a)); _c33a.row_factory = _sq31.Row
    _row33a = _c33a.execute("SELECT source, domain, root_domain FROM candidates").fetchone()
    _q33a = _c33a.execute("SELECT status FROM query_queue WHERE id=1").fetchone()[0]
    _c33a.close()
    check("12-24: harvest_tavily Tavily 432 自动降级 DeepSeek 并落库 source=websearch",
          _rc33a == 0 and _row33a is not None and _row33a["source"] == "websearch"
          and _row33a["domain"] == "fallback-new.com" and _q33a == "done",
          f"rc={_rc33a} row={tuple(_row33a) if _row33a else None} q={_q33a}")

    # 3) harvest_tavily：Tavily + DeepSeek 双失败，保持原提示并返回 rc=3
    _db33b = _mk_htdb33("ht_bothfail.db")
    _o_ht33b = (_ht33.keys, _ht33.tv, _ht33.time.sleep, _wsc33.search_with_fallback)
    _buf33 = _io33.StringIO()
    _old_argv33b = sys.argv
    try:
        _ht33.keys = lambda: ["k432"]
        def _tv432_33b(q, k, n=15):
            raise _ue33.HTTPError("https://api.tavily.com/search", 432, "quota", {}, _io33.BytesIO(b""))
        _ht33.tv = _tv432_33b
        _ht33.time.sleep = lambda *a, **k: None
        def _bothfail33(*a, **k):
            raise _wsc33.WebSearchError("both failed")
        _wsc33.search_with_fallback = _bothfail33
        sys.argv = ["harvest_tavily.py", "--db", str(_db33b), "--batch-id", "1"]
        with _ctx33.redirect_stdout(_buf33):
            _rc33b = _ht33.main()
    finally:
        sys.argv = _old_argv33b
        _ht33.keys, _ht33.tv, _ht33.time.sleep, _wsc33.search_with_fallback = _o_ht33b
    _c33b = _sq31.connect(str(_db33b))
    _q33b = _c33b.execute("SELECT status FROM query_queue WHERE id=1").fetchone()[0]
    _c33b.close()
    _out33b = _buf33.getvalue()
    check("12-24: harvest_tavily 双源失败仍打印原提示并 return rc=3（队列不动）",
          _rc33b == 3 and "请切 Agent web_search 兜底补采" in _out33b and _q33b == "pending",
          f"rc={_rc33b} q={_q33b} out={_out33b[-120:]!r}")

    # 4) hunter.py / company_info.py：429 restricted_account 立刻熔断，不重试
    def _restricted_http33(url, code=429):
        body = b'{"errors":[{"id":"restricted_account","code":429}]}'
        return _ue33.HTTPError(url, code, "Too Many Requests", {}, _io33.BytesIO(body))
    _hu_calls33, _ci_calls33 = [0], [0]
    _o_open33 = _hu33.urllib.request.urlopen
    try:
        def _fake_open_hu33(*a, **k):
            _hu_calls33[0] += 1
            raise _restricted_http33("https://api.hunter.io/v2/email-count")
        _hu33.urllib.request.urlopen = _fake_open_hu33
        _err_hu33 = _io33.StringIO()
        _exit_hu33 = None
        with _ctx33.redirect_stderr(_err_hu33):
            try:
                _hu33.api("email-count", domain="norirobotics.com")
            except SystemExit as _e33:
                _exit_hu33 = _e33.code
    finally:
        _hu33.urllib.request.urlopen = _o_open33
    _o_open33b = _ci33.urllib.request.urlopen
    try:
        def _fake_open_ci33(*a, **k):
            _ci_calls33[0] += 1
            raise _restricted_http33("https://api.hunter.io/v2/companies/find")
        _ci33.urllib.request.urlopen = _fake_open_ci33
        _err_ci33 = _io33.StringIO()
        _exit_ci33 = None
        with _ctx33.redirect_stderr(_err_ci33):
            try:
                _ci33.api("companies/find", domain="norirobotics.com")
            except SystemExit as _e33:
                _exit_ci33 = _e33.code
    finally:
        _ci33.urllib.request.urlopen = _o_open33b
    check("12-24: hunter/company_info 遇 429 restricted_account 立即熔断（各只请求 1 次）",
          _exit_hu33 not in (None, 0) and _hu_calls33[0] == 1
          and "restricted_account" in _err_hu33.getvalue()
          and _exit_ci33 not in (None, 0) and _ci_calls33[0] == 1
          and "restricted_account" in _err_ci33.getvalue(),
          f"hu={_exit_hu33}/{_hu_calls33} ci={_exit_ci33}/{_ci_calls33} "
          f"errs={( _err_hu33.getvalue()+_err_ci33.getvalue() )[:160]!r}")

    # 5) usage_log 写入：显式本地 day/ts，不依赖 SQLite 默认值（UTC）
    import verify_api as _va34
    from datetime import date as _date34
    _db34 = _td33 / "usage34.db"
    _c34 = _sq31.connect(str(_db34))
    _c34.execute("""CREATE TABLE usage_log (
        ts TEXT DEFAULT '1970-01-01 00:00:00',
        day TEXT DEFAULT '1970-01-01',
        email TEXT, domain TEXT, key_idx INTEGER, status TEXT)""")
    _c34.commit(); _c34.close()
    _orig34 = (_va34.KEYS, dict(_va34.DAILY_LEFT), dict(_va34.INSTANT_LEFT),
               _va34._open, _va34.used, _va34.DB, _va34.time.sleep)
    _row34 = None
    try:
        _va34.KEYS, _va34.DAILY_LEFT, _va34.INSTANT_LEFT = ["k1"], {"k1": 5}, {}
        _va34.used, _va34.DB = 0, _db34
        _va34.time.sleep = lambda *a: None
        _va34.reset_runtime_state()
        class _OkOpen34:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"status":"safe"}'
        _va34._open = lambda *a, **k: _OkOpen34()
        _st34, _ = _va34.verify("localday@example.com", 5)
        _c34 = _sq31.connect(str(_db34))
        _row34 = _c34.execute("SELECT day, ts FROM usage_log").fetchone()
        _c34.close()
        _ok34 = (_st34 == "safe" and _row34 is not None
                 and _row34[0] == _date34.today().isoformat()
                 and str(_row34[1]).startswith(_date34.today().isoformat() + " "))
    finally:
        _va34.KEYS, _va34.DAILY_LEFT, _va34.INSTANT_LEFT, _va34._open, _va34.used, _va34.DB, _va34.time.sleep = _orig34
    check("12-24: usage_log 显式写本地 day/ts（不依赖 SQLite UTC 默认值）",
          _ok34, f"row={_row34} expected={_date34.today().isoformat()}")

    # ── [35] 2026-12-25 Phase 4.3：enrich_candidates 首页不可达熔断 + 域名级并发 + 主线程逐行落盘 ──
    print()
    print("[35] 12-25 enrich_candidates 首页不可达熔断 / HTTP403 继续 / 域名并发落盘")
    import tempfile, sqlite3, threading, time as _t35, urllib.error as _ue35
    import enrich_candidates as _ec35
    with tempfile.TemporaryDirectory(prefix="t_", ignore_cleanup_errors=True) as _td35:
        _old_fetch35 = _ec35.fetch
        # 1) 首页 TimeoutError：只调用 fetch 1 次即熔断
        _calls35 = []
        def _fake_fto35(url, timeout=None):
            _calls35.append(url)
            raise TimeoutError("timed out")
        try:
            _ec35.fetch = _fake_fto35
            _r_to35 = _ec35.enrich_one({"domain": "dead-timeout.test"})
        finally:
            _ec35.fetch = _old_fetch35
        check("12-25: enrich 首页 TimeoutError 只抓 1 次即熔断返回站点不可达",
              _r_to35 == {"error": "站点不可达"} and len(_calls35) == 1,
              f"res={_r_to35} calls={len(_calls35)}")

        # 2) 首页 URLError（非 HTTP）：同样熔断
        _calls35 = []
        def _fake_furl35(url, timeout=None):
            _calls35.append(url)
            raise _ue35.URLError("Name or service not known")
        try:
            _ec35.fetch = _fake_furl35
            _r_url35 = _ec35.enrich_one({"domain": "dead-dns.test"})
        finally:
            _ec35.fetch = _old_fetch35
        check("12-25: enrich 首页 URLError(DNS) 只抓 1 次即熔断返回站点不可达",
              _r_url35 == {"error": "站点不可达"} and len(_calls35) == 1,
              f"res={_r_url35} calls={len(_calls35)}")

        # 3) 首页 HTTP 403 不熔断：继续抓 /contact 并提取邮箱
        _calls35 = []
        _old_sleep35 = _ec35.time.sleep
        def _fake_f40335(url, timeout=None):
            _calls35.append(url)
            if url.rstrip("/") == "https://http403.test":
                raise _ue35.HTTPError(url, 403, "Forbidden", {}, None)
            if url.rstrip("/").endswith("/contact"):
                return ("<html><head><title>HTTP403 Co</title></head>"
                        "<body>servo actuator joint robot arm contact hello@http403.test</body></html>")
            raise _ue35.HTTPError(url, 404, "Not Found", {}, None)
        try:
            _ec35.fetch = _fake_f40335
            _ec35.time.sleep = lambda *a: None
            _r_40335 = _ec35.enrich_one({"domain": "http403.test"})
        finally:
            _ec35.fetch = _old_fetch35
            _ec35.time.sleep = _old_sleep35
        check("12-25: enrich 首页 HTTP403 不熔断，继续子页并提取邮箱",
              isinstance(_r_40335, dict) and not _r_40335.get("error")
              and "hello@http403.test" in (_r_40335.get("emails") or ""),
              f"res={_r_40335}")

        # 4) workers=4 并发落盘 / workers=1 串行；主线程逐行 commit
        _db35 = Path(_td35) / "enrich35.db"
        _c35 = sqlite3.connect(str(_db35))
        _c35.executescript("""
            CREATE TABLE candidates (
              id INTEGER PRIMARY KEY, name TEXT, domain TEXT, location TEXT, status TEXT,
              stars INTEGER DEFAULT 0, fetched INTEGER DEFAULT 0, title TEXT, summary TEXT,
              servo_hits INTEGER DEFAULT 0, suppliers TEXT, emails TEXT,
              score INTEGER DEFAULT 0, enriched_on TEXT, note TEXT
            );
            INSERT INTO candidates (id,name,domain,location,status) VALUES (1,'C1','c1.test','美国','new');
            INSERT INTO candidates (id,name,domain,location,status) VALUES (2,'C2','c2.test','美国','new');
            INSERT INTO candidates (id,name,domain,location,status) VALUES (3,'C3','c3.test','美国','new');
            INSERT INTO candidates (id,name,domain,location,status) VALUES (4,'C4','c4.test','美国','new');
        """)
        _c35.commit(); _c35.close()
        _old_db35, _old_en35 = _ec35.DB, _ec35.enrich_one
        _th35 = []
        _lock35 = threading.Lock()
        _act35 = [0, 0]   # [active, max_active]
        def _fake_en35(rec):
            with _lock35:
                _th35.append(threading.current_thread().name)
                _act35[0] += 1
                _act35[1] = max(_act35[1], _act35[0])
            _t35.sleep(0.08)
            with _lock35:
                _act35[0] -= 1
            return {"title": "T" + str(rec["id"]), "summary": "S", "servo_hits": 1,
                    "suppliers": "", "emails": "", "score": 2, "ok_pages": 1}
        try:
            _ec35.DB = _db35
            _ec35.enrich_one = _fake_en35
            _ec35.run(limit=4, workers=4)
            _c35 = sqlite3.connect(str(_db35))
            _rows_conc35 = _c35.execute("SELECT id,fetched FROM candidates ORDER BY id").fetchall()
            _c35.execute("UPDATE candidates SET fetched=0")
            _c35.commit(); _c35.close()
            _th_conc35 = set(_th35)
            _max_conc35 = _act35[1]
            _th35.clear(); _act35[0] = 0; _act35[1] = 0
            _ec35.run(limit=4, workers=1)
            _c35 = sqlite3.connect(str(_db35))
            _rows_ser35 = _c35.execute("SELECT id,fetched FROM candidates ORDER BY id").fetchall()
            _c35.close()
            _th_ser35 = set(_th35)
        finally:
            _ec35.DB, _ec35.enrich_one = _old_db35, _old_en35
        _conc_ok35 = (len(_rows_conc35) == 4 and all(r[1] == 1 for r in _rows_conc35)
                      and _max_conc35 >= 2 and len(_th_conc35) >= 2)
        _ser_ok35 = len(_rows_ser35) == 4 and all(r[1] == 1 for r in _rows_ser35) and len(_th_ser35) == 1
        check("12-25: enrich workers=4 并发落盘 fetched=1 / workers=1 纯串行",
              _conc_ok35 and _ser_ok35,
              f"conc={_rows_conc35} max_active={_max_conc35} threads={len(_th_conc35)} "
              f"serial={_rows_ser35} ser_threads={len(_th_ser35)}")

    # ── [36] 2026-12-25 质量调优：通用前缀/防水口径/IP/尺度/脏邮箱 ──
    print("[36] 12-25 质量调优：通用前缀 / 防水口径 / IP 校验 / 尺度与驱动路线 / 脏邮箱")
    import outreach_route as _or36
    import outreach_push as _op36
    import enrich_candidates as _ec36
    import email_hunt as _eh36
    import status_map as _sm36

    check("12-25: orders@/compras@/customer.service@ 判 team",
          _or36.is_generic_email("orders@varizoom.com")
          and _or36.is_generic_email("compras@solectroshop.com")
          and _or36.is_generic_email("customer.service@acme.com")
          and _or36.salutation_for("orders@varizoom.com", "Tom McKay")["salutation_mode"] == "team"
          and _or36.salutation_for("compras@solectroshop.com", "Juan")["salutation_mode"] == "team",
          str(_or36.salutation_for("orders@varizoom.com", "Tom McKay")))
    check("12-25: status_map 同步 orders/compras 为 role",
          _sm36.map_status("safe", "orders@varizoom.com") == ("valid", "role")
          and _sm36.map_status("safe", "compras@solectroshop.com") == ("valid", "role"),
          "%s / %s" % (_sm36.map_status("safe", "orders@varizoom.com"),
                       _sm36.map_status("safe", "compras@solectroshop.com")))

    _prods36 = _or36.load_products()
    _p36 = next((x for x in _prods36 if x.get("id") == "DS-S015M"), None)
    _s36 = _or36._sku_summary(_p36) if _p36 else {}
    check("12-25: DS-S015M 无明文 IP 等级 → ip_rating='' / waterproof_wording='waterproof'",
          _s36.get("waterproof") is True and _s36.get("ip_rating") == ""
          and _s36.get("waterproof_wording") == "waterproof",
          str(_s36))
    _fake_ip36 = {"id": "X", "desc_en": "IP67 rated waterproof housing"}
    check("12-25: 明文 IP 等级提取（IP67）",
          _or36._product_ip_rating(_fake_ip36) == "IP67", repr(_or36._product_ip_rating(_fake_ip36)))

    _body36 = _good.replace("Can I send a 1-page spec sheet?",
                            "The DS-S015M is IP67 waterproof; can I send a 1-page spec sheet?")
    _ip_err36 = _op36.qa_check("Servo options", _body36, "mfr_eng", _today, "美国",
                               sku_price_tag="DS-S015M|$7")
    check("12-25: 无 IP 等级型号写 IP67 被 qa_check 拦截",
          any("所选型号未标明该 IP 防护等级" in e for e in _ip_err36), str(_ip_err36))

    _warn36_15 = _op36.qa_warnings(
        "Throttle servos for Taylor RC 1/5",
        "A shelf built around 1/5 steering kits needs high torque. Our DS-S020 is 64 g.",
        sku_price_tag="DS-S020|$12", context_text="1/5 large scale RC")
    check("12-25: 1/5 车转向推 DS-S020 触发尺度预警",
          any("1/5 大比例车转向需巨型高扭舵机" in w for w in _warn36_15), str(_warn36_15))
    _warn36_drv = _op36.qa_warnings(
        "Actuator check", "We supply metal-gear servos for your heads.",
        context_text="先确认云台驱动用的是舵机还是无刷/步进")
    check("12-25: 驱动路线存疑且无条件句/转介问句 → 预警",
          any("驱动路线存疑，建议先核实是否使用舵机或改转介话术" in w for w in _warn36_drv),
          str(_warn36_drv))
    _warn36_drv_ok = _op36.qa_warnings(
        "Actuator check",
        "If any head, slider or lens-control axis uses a standard-format servo, we can help.",
        context_text="先确认云台驱动用的是舵机还是无刷/步进")
    check("12-25: 驱动路线存疑但正文用 if ... uses 条件句 → 不预警",
          not any("驱动路线存疑" in w for w in _warn36_drv_ok), str(_warn36_drv_ok))

    _html36 = ("<a href='mailto:first.last@petoi.com'>x</a> "
               "<a href='mailto:press@petoi.comresponse'>y</a> "
               "<a href='mailto:contact@rcteam.en'>z</a> "
               "<a href='mailto:first.last@petoi.commost'>w</a> "
               "<a href='mailto:real@acme.com'>r</a> "
               "<a href='mailto:info@acme.com'>i</a>")
    _em36 = sorted(e for e, _ in _ec36.pick_emails(_html36, _html36))
    check("12-25: enrich pick_emails 过滤占位假名与 .commost/.comresponse/.en",
          _em36 == ["info@acme.com", "real@acme.com"], str(_em36))
    check("12-25: email_hunt 脏后缀判定",
          not _eh36._email_ok("contact@rcteam.en")
          and not _eh36._email_ok("press@petoi.comresponse")
          and not _eh36._email_ok("first.last@petoi.com")
          and _eh36._email_ok("real@acme.com"))
    _orig_tv36, _orig_sleep36 = _eh36.tv_rot, _eh36.time.sleep
    try:
        _eh36.tv_rot = lambda q, keys, n=6: (
            "first.last@petoi.com john.doe@petoi.com real@petoi.com "
            "press@petoi.comresponse contact@petoi.com")
        _eh36.time.sleep = lambda *a: None
        _found36, _fmt36 = _eh36.hunt("petoi.com", "Petoi", [])
    finally:
        _eh36.tv_rot, _eh36.time.sleep = _orig_tv36, _orig_sleep36
    check("12-25: email_hunt.hunt 过滤占位假名/脏 TLD",
          _found36 == ["contact@petoi.com", "real@petoi.com"], str(_found36))

    # ── [37] 2026-12-25 库存口径统一 / 可交付天数预警 / 废词清理 / 历史产出拆分 ──
    print("[37] 12-25 库存口径统一：eligible_inventory / simulate_delivery_days / report_3d 拆分")
    import sqlite3 as _sq37, tempfile, io, contextlib
    import daily_card as _dc37, plan as _pl37, report_3d as _r337
    _db37 = _td33 / "inventory37.db"
    _src37 = _sq37.connect(str(_dc37.DB))
    _dst37 = _sq37.connect(str(_db37))
    _src37.backup(_dst37); _src37.close()
    _dst37.execute("DELETE FROM candidates")
    try:
        _dst37.execute("DELETE FROM candidate_nodes")
    except Exception:
        pass
    _dst37.commit(); _dst37.close()
    con37 = _sq37.connect(str(_db37)); con37.row_factory = _sq37.Row
    _cols37 = ("id,name,domain,handle,website,status,bucket,verify_status,verified_email,emails,"
               "f_what,f_hook,f_pain,f_caution,note,location,score,fetched,delivered_on,"
               "sent_on,tree_node_id,servo_hits,stars,source,company,title,summary,bio,verified_on")
    def _ins37(cid, name, domain, bucket, vs, email, loc, tree, delivered="", sent=""):
        con37.execute(
            "INSERT INTO candidates (%s) VALUES (%s)" % (_cols37, ",".join("?" * len(_cols37.split(",")))),
            (cid, name, domain, "h%d" % cid, "https://" + domain, "enriched", bucket, vs, email, email,
             "robot arm actuator builder", "servo joints", "backlash and noise", "", "",
             loc, 5, 1, delivered, sent, tree, 5, 10, "websearch", name, "t", "s", "", ""))
    for i, cid in enumerate((101, 102)):
        _ins37(cid, "Acme Robotics %d" % i, "acmerobotics%d.com" % i, "terminal",
               "role_account", "info@acmerobotics%d.com" % i, "德国", "ecosystem/kit-shop")
    for i in range(33):
        cid = 200 + i
        _ins37(cid, "Animatronic Studio %d" % i, "anim%d.com" % i, "terminal",
               "role_account", "info@anim%d.com" % i, "美国", "industry/animatronics")
    for i, cid in enumerate((300, 301)):
        _ins37(cid, "PTZ Camera Co %d" % i, "ptz%d.com" % i, "terminal",
               "catch_all", "info@ptz%d.com" % i, "法国", "industry/ptz")
    for i, cid in enumerate((400, 401, 402)):
        _ins37(cid, "Model Shop %d" % i, "modelshop%d.com" % i, "channel_parked",
               "role_account", "sales@modelshop%d.com" % i, "法国", "industry/ptz")
    _ins37(450, "EU Hobby Shop", "euhobby.com", "channel_parked",
           "catch_all", "info@euhobby.com", "意大利", "industry/ptz")
    con37.commit()

    _inv37 = _dc37.eligible_inventory(con37, min_score=0, card_date="2026-12-25")
    check("12-25: eligible_inventory 拆分常规非特效/特效/渠道/通配候补",
          _inv37["terminal_regular_total"] == 35
          and _inv37["terminal_non_anim"] == 2 and _inv37["terminal_anim"] == 33
          and _inv37["channel_regular"] == 3 and _inv37["channel_catch_all"] == 1
          and _inv37["terminal_catch_all"] == 2,
          str(_inv37))
    _p37_old = _pl37.pool_counts(con37)
    _p37_inv = _pl37.inventory_pools(con37)
    _r337.DB = _db37
    _r37_inv = _r337.current_inventory(con37)
    check("12-25: plan/report 与 eligible_inventory 实际库存 100% 一致",
          _p37_inv == _inv37 and _r37_inv == _inv37
          and _p37_old[2] == 35 and _p37_old[3] == 3 and _p37_old[4] == 2,
          "%s | %s | %s" % (_p37_old, _p37_inv, _r37_inv))
    _orig_db37, _orig_argv37 = _dc37.DB, sys.argv
    try:
        _dc37.DB = _db37
        sys.argv = ["daily_card.py", "--dry", "--date", "2026-12-25", "--min-score", "0"]
        _buf37 = io.StringIO()
        with contextlib.redirect_stdout(_buf37):
            _dc37.main()
        _out37 = _buf37.getvalue()
    finally:
        _dc37.DB, sys.argv = _orig_db37, _orig_argv37
    _line37 = next((x for x in _out37.splitlines() if x.startswith("实际可出卡常规池：")), "")
    check("12-25: daily_card 预览库存与 eligible_inventory 100% 一致",
          ("非特效终端 2 / 特效终端 33 / 渠道 3｜通配候补 3") in _line37, _line37)

    _cfg37 = _pl37.load_mode(active="fill")[1]
    _plan37 = _pl37.build_plan("fill", _cfg37, 100, 0, 35, 3, 2, 40, 100, True, 3, pools=_inv37)
    check("12-25: plan.py 第③行含新口径与满额天数缺口",
          "实际可出卡常规池：非特效终端 2 / 特效终端 33 / 渠道 3｜通配候补 3" in _plan37[3]
          and "按当前配额满额可出" in _plan37[3] and "连出 5 批缺非特效终端" in _plan37[3],
          _plan37[3])

    _rep37 = _r337.build(3)
    _hist37_0 = next((x for x in _rep37.splitlines() if "历史累计产出" in x), "")
    _cur37_0 = next((x for x in _rep37.splitlines() if "当前实际可出卡存量" in x), "")
    check("12-25: report_3d 历史累计产出 0 且当前存量拆出非特效/特效/渠道/通配",
          "**0**" in _hist37_0 and "非特效终端 **2**" in _cur37_0
          and "特效终端 **33**" in _cur37_0 and "渠道 **3**" in _cur37_0
          and "通配候补 **3**" in _cur37_0,
          _hist37_0 + " || " + _cur37_0)

    con37.execute("UPDATE candidates SET delivered_on='2026-12-25' WHERE id=101")
    con37.commit()
    _inv37b = _dc37.eligible_inventory(con37, min_score=0, card_date="2026-12-25")
    check("12-25: 标记 delivered_on 后仅当前存量减少（非特效 2→1）",
          _inv37b["terminal_non_anim"] == 1 and _inv37b["terminal_anim"] == 33,
          str(_inv37b))
    _rep37b = _r337.build(3)
    _hist37_1 = next((x for x in _rep37b.splitlines() if "历史累计产出" in x), "")
    check("12-25: 出卡标记 delivered_on 后历史累计产出不下降（0→1）",
          "**1**" in _hist37_1, _hist37_1)

    _sim37 = _dc37.simulate_delivery_days(
        {"terminal_non_anim": 2, "terminal_anim": 33, "terminal_catch_all": 2,
         "channel_regular": 52, "channel_catch_all": 0},
        {"terminal": 6, "channel_cap": 4, "animatronics_cap": 3,
         "catch_all_cap": 2, "cap": 10}, max_batches=5)
    check("12-25: simulate_delivery_days 第 1 批满额、第 2 批起终端缺口（常规非特效优先）",
          _sim37["full_days"] == 1
          and _sim37["batch_totals"][:2] == [10, 7]
          and all(x["shortfall"] > 0 for x in _sim37["batches"][1:]),
          str(_sim37))
    check("12-25: simulate_delivery_days 5 批非特效缺口 = 11",
          _sim37["non_anim_gap_5d"] == 11, str(_sim37))
    con37.close()

    # ── [38] 2026-12-25 V4.3 B线第一枪：P1库存/推演对账 · P2缺口建议 · S2范围隔离 · B06路径守卫 ──
    print("[38] 12-25 V4.3：P1/P2 主轨建议 + S2 批内范围隔离 + B04 请求计数 + B06 路径守卫")
    import sqlite3 as _sq38, json as _j38, io as _io38, contextlib as _ctx38
    import daily_card as _dc38, plan as _pl38, verify_api as _va38
    import harvest_tavily as _ht38, enrich_candidates as _ec38, classify as _cl38
    import deep_probe as _dp38, email_hunt as _eh38

    _v43 = _j38.loads(Path(__file__).resolve().parent.parent.joinpath(
        "00-方案", "尖兵V4.3-影子加速与任务解耦", "基线与验收样例.json").read_text(encoding="utf-8"))
    _fx38 = _v43["fixture_inventory"]
    _cfg38 = _pl38.load_mode(active=_fx38["mode"])[1]

    def _newdb38(tag):
        dstp = _td33 / ("v43_%s.db" % tag)
        s = _sq38.connect(str(_dc38.DB))
        d = _sq38.connect(str(dstp))
        try:
            s.backup(d)
            s.close()
            for t in ("candidates", "candidate_nodes", "query_queue", "usage_log"):
                try:
                    d.execute("DELETE FROM %s" % t)
                except Exception:
                    pass
            d.commit()
        finally:
            try: d.close()
            except Exception: pass
        return dstp

    _COLS38 = ("id,name,handle,domain,root_domain,website,company,status,bucket,location,"
               "f_what,f_hook,f_pain,emails,verified_email,verify_status,verified_on,"
               "sent_on,delivered_on,tree_node_id,servo_hits,stars,score,fetched,source,"
               "summary,note,company_size,employees_count")

    def _mk38(con, cid, domain, **kw):
        base = dict(id=cid, name="Co%d" % cid, handle="h%d" % cid, domain=domain,
                    root_domain=domain, website="https://" + domain, company="Co%d" % cid,
                    status="new", bucket="terminal", location="德国", f_what="robot arm builder",
                    f_hook="servo joints", f_pain="backlash", emails="",
                    verified_email="", verify_status="", verified_on="", sent_on="",
                    delivered_on="", tree_node_id="industry/robotics", servo_hits=5,
                    stars=10, score=5, fetched=0, source="websearch", summary="",
                    note="", company_size="", employees_count="")
        base.update(kw)
        vals = [base[c] for c in _COLS38.split(",")]
        con.execute("INSERT INTO candidates (%s) VALUES (%s)"
                    % (_COLS38, ",".join("?" * len(vals))), tuple(vals))

    def _link38(con, cid, qid, batch_id, tree="industry/robotics"):
        con.execute("INSERT OR IGNORE INTO query_queue (id,tree_node_id,bucket_hint,query,status,batch_id,approval_status) "
                    "VALUES (?,?,?,?,?,?,?)", (qid, tree, "terminal", "q%d" % qid, "pending", batch_id, "approved"))
        con.execute("INSERT INTO candidate_nodes (candidate_id,tree_node_id,query_id,hit_on) VALUES (?,?,?,?)",
                    (cid, tree, qid, "2026-12-25"))

    # 1) P1 fixture C01
    _sim38 = _dc38.simulate_delivery_days(_fx38["pools"], _cfg38["card"], 5)
    check("V4.3-P1: fixture_inventory 稳定输出 满额1批(常规非特效优先)/5批缺3家/非特效2/特效33/渠道68/通配45",
          _sim38["full_days"] == 1 and _sim38["non_anim_gap_5d"] == 3
          and _fx38["pools"]["terminal_non_anim"] == 2 and _fx38["pools"]["terminal_anim"] == 33
          and _fx38["pools"]["channel_regular"] == 68
          and _fx38["pools"]["terminal_catch_all"] + _fx38["pools"]["channel_catch_all"] == 45,
          str(_sim38["batch_totals"]))
    _pl38fixture = _pl38.build_plan("fill", _cfg38, 100, 0, 35, 68, 22, 40, 100, True, 3,
                                    pools=_fx38["pools"])
    check("V4.3-P1: plan.py 基线样例第③行 = 非特效2/特效33/渠道68/通配45/满额1天/缺3家",
          "实际可出卡常规池：非特效终端 2 / 特效终端 33 / 渠道 68｜通配候补 45" in _pl38fixture[3]
          and "按当前配额满额可出 1 天（连出 5 批缺非特效终端 3 家）" in _pl38fixture[3]
          and len(_pl38fixture) == 6,
          _pl38fixture[3])

    # 2) C04 汇总 vs 真实选卡无写入对账
    _db38c = _newdb38("c04")
    _c38c = _sq38.connect(str(_db38c)); _c38c.row_factory = _sq38.Row
    for _i in range(5):
        _mk38(_c38c, 900 + _i, "anim-c04-%d.com" % _i, emails="info@anim-c04-%d.com" % _i,
              verified_email="info@anim-c04-%d.com" % _i, verify_status="safe",
              fetched=1, tree_node_id="industry/animatronics", status="enriched")
    for _i in range(3):
        _mk38(_c38c, 910 + _i, "nonanim-c04-%d.com" % _i, emails="info@nonanim-c04-%d.com" % _i,
              verified_email="info@nonanim-c04-%d.com" % _i, verify_status="safe",
              fetched=1, status="enriched")
    for _i in range(4):
        _mk38(_c38c, 920 + _i, "chan-c04-%d.com" % _i, emails="sales@chan-c04-%d.com" % _i,
              verified_email="sales@chan-c04-%d.com" % _i, verify_status="safe",
              fetched=1, bucket="channel_parked", status="enriched",
              tree_node_id=("industry/animatronics" if _i == 3 else "industry/robotics"))
    _c38c.commit()
    _fc38 = _pl38.delivery_forecast(_c38c, mode_cfg=_cfg38)
    _before38 = [_c38c.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]]
    _after38 = [_c38c.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]]
    check("V4.3-P1/C04: compare_delivery_simulation 返回差异明细且标记估算",
          _fc38["is_estimate"] is True and _fc38["consistent"] is False
          and isinstance(_fc38["diffs"], list) and len(_fc38["diffs"]) > 0
          and _fc38["diffs"][0].get("field") in
              ("terminal", "terminal_anim", "terminal_non_anim", "terminal_catch_all",
               "channel", "channel_catch_all", "total", "full_days")
          and _before38 == _after38,
          str(_fc38["diffs"][:2]))
    _sim38e = dict(_fc38["simulated"]); _sim38e["is_estimate"] = True; _sim38e["diffs"] = len(_fc38["diffs"])
    _pl38est = _pl38.build_plan("fill", _cfg38, 100, 0, 35, 68, 22, 40, 100, True, 3,
                                pools=_fx38["pools"], sim=_sim38e)
    check("V4.3-P1/C04: 不一致时计划文本只标『估算』不自动阻止补货",
          "估算：与真实选卡差异" in _pl38est[3] and "不用于自动阻止补货" in _pl38est[3],
          _pl38est[3])
    _c38c.close()

    # 3) P2 主轨缺口建议（observe 只读，C02/C03）
    _db38p = _newdb38("gap")
    _c38p = _sq38.connect(str(_db38p)); _c38p.row_factory = _sq38.Row
    _mk38(_c38p, 701, "newco-robotics.com", emails="info@newco-robotics.com", f_what="robot builder")
    _mk38(_c38p, 702, "anim-robotics.com", emails="info@anim-robotics.com",
          tree_node_id="industry/animatronics", f_what="animatronic builder")
    _mk38(_c38p, 703, "catch-robotics.com", emails="info@catch-robotics.com", verify_status="catch_all")
    _mk38(_c38p, 704, "iran-robotics.com", emails="info@iran-robotics.com", location="伊朗")
    _mk38(_c38p, 705, "formonly-robotics.com", emails="", verified_email="")
    _c38p.commit()
    _orig_verify38 = _va38.verify
    _va38.verify = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("verify must not run"))
    try:
        _gap38 = _va38.gap_verify_plan(
            _c38p, mode_cfg=_cfg38, inventory=_fx38["pools"], sim=_sim38, daily=40, instant=100,
            ok=True, reserve_daily=0, max_domains=5)
        _gap38_b0 = _va38.gap_verify_plan(
            _c38p, mode_cfg=_cfg38, inventory=_fx38["pools"], sim=_sim38, daily=0, instant=100,
            ok=True, max_domains=5)
        _gap38_bad = _va38.gap_verify_plan(
            _c38p, mode_cfg=_cfg38, inventory=_fx38["pools"], sim=_sim38, daily=40,
            ok=False, max_domains=5)
        _gap38_ng = _va38.gap_verify_plan(
            _c38p, mode_cfg=_cfg38, inventory=_fx38["pools"], sim=_sim38, daily=40,
            ok=True, max_domains=5, prior_no_gain=2)
        _sim_ok = dict(_sim38); _sim_ok["non_anim_gap_5d"] = 0
        _gap38_ok = _va38.gap_verify_plan(
            _c38p, mode_cfg=_cfg38, inventory=_fx38["pools"], sim=_sim_ok, daily=40,
            ok=True, max_domains=5)
    finally:
        _va38.verify = _orig_verify38
    check("V4.3-P2/C02: observe 只读建议只选非特效终端、排重主域、不猜邮/不动 instant/不调 verify",
          _gap38["policy"] == "observe" and _gap38["auto_verify"] is False
          and _gap38["allow_instant"] is False and _gap38["allow_guess"] is False
          and _gap38["request_cap"] == 1
          and [c["candidate_id"] for c in _gap38["candidates"]] == [701]
          and _gap38["candidates"][0]["priority_email"] == "info@newco-robotics.com"
          and _gap38["stop_reason"] == "observe_only",
          str(_gap38)[:500])
    check("V4.3-P2/C02: 余额0/余额不可读/连续两轮无新增/库存已足 分别给出明确停止原因",
          _gap38_b0["stop_reason"] == "budget_unavailable"
          and _gap38_b0["request_cap"] == 0
          and _gap38_bad["stop_reason"] == "quota_unreadable"
          and _gap38_ng["stop_reason"] == "two_rounds_no_gain"
          and _gap38_ok["stop_reason"] == "inventory_sufficient"
          and _gap38_ok["request_cap"] == 0,
          "%s/%s/%s/%s" % (_gap38_b0["stop_reason"], _gap38_bad["stop_reason"],
                           _gap38_ng["stop_reason"], _gap38_ok["stop_reason"]))
    _c38p.execute("DELETE FROM candidates"); _c38p.commit()
    _gap38_none = _va38.gap_verify_plan(
        _c38p, mode_cfg=_cfg38, inventory=_fx38["pools"], sim=_sim38, daily=40, ok=True)
    check("V4.3-P2/C02: 缺口存在但无合格待验候选 → no_qualified_candidates（不发验证）",
          _gap38_none["stop_reason"] == "no_qualified_candidates"
          and _gap38_none["candidates"] == [] and _gap38_none["request_cap"] == 0,
          _gap38_none["stop_reason"])
    _c38p.close()
    # CLI --gap-suggest 只读、绝不输出 --budget 0、不调 verify
    _db38cli = _newdb38("gapcli")
    _c38cli = _sq38.connect(str(_db38cli)); _c38cli.row_factory = _sq38.Row
    _mk38(_c38cli, 801, "cli-robotics.com", emails="info@cli-robotics.com", f_what="robot builder")
    _c38cli.commit(); _c38cli.close()
    _orig_q38, _orig_v38, _orig_argv38, _orig_db38 = _va38.quota, _va38.verify, sys.argv, _va38.DB
    _called38 = [0]
    _va38.quota = lambda: (0, 100, True)
    _va38.verify = lambda *a, **k: (_called38.__setitem__(0, 1) or ("valid", {}))
    _buf38 = _io38.StringIO()
    try:
        _va38.DB = _db38cli
        sys.argv = ["verify_api.py", "--gap-suggest", "--db", str(_db38cli)]
        with _ctx38.redirect_stdout(_buf38):
            _rc38 = _va38.main()
    finally:
        _va38.quota, _va38.verify, sys.argv, _va38.DB = _orig_q38, _orig_v38, _orig_argv38, _orig_db38
    _out38 = _buf38.getvalue()
    check("V4.3-P2/C02: verify_api --gap-suggest 只读输出观察建议，不传 --budget 0 不触发验证",
          _rc38 == 0 and "observe" in _out38 and "auto_verify=False" in _out38
          and "allow_instant=False" in _out38 and "allow_guess=False" in _out38
          and "--budget 0" not in _out38 and _called38[0] == 0,
          _out38[:400])

    # 连续两轮无新增（usage_log 两日 + 仅 catch_all 无新增）→ 自动暂停；退订黑名单过滤
    _db38ng = _newdb38("nogain")
    _c38ng = _sq38.connect(str(_db38ng)); _c38ng.row_factory = _sq38.Row
    _mk38(_c38ng, 901, "unsub-robotics.com", emails="info@unsub-robotics.com", f_what="robot builder")
    _mk38(_c38ng, 902, "catch2-robotics.com", emails="info@catch2-robotics.com", verify_status="catch_all",
          verified_on="2026-12-24")
    try:
        _c38ng.execute("INSERT INTO usage_log (day) VALUES ('2026-12-24'),('2026-12-25')")
    except Exception:
        _c38ng.execute("CREATE TABLE usage_log (day TEXT)")
        _c38ng.execute("INSERT INTO usage_log (day) VALUES ('2026-12-24'),('2026-12-25')")
    _c38ng.commit()
    _gap38_ng2 = _va38.gap_verify_plan(
        _c38ng, mode_cfg=_cfg38, inventory=_fx38["pools"], sim=_sim38, daily=40, ok=True)
    check("V4.3-P2/C03: usage_log 连续两轮无新增可出卡记录（catch_all 不算新增）→ 自动暂停",
          _gap38_ng2["stop_reason"] == "two_rounds_no_gain"
          and _gap38_ng2["prior_no_gain"] == 2 and _gap38_ng2["request_cap"] == 0,
          "%s prior=%s" % (_gap38_ng2["stop_reason"], _gap38_ng2.get("prior_no_gain")))
    _c38ng.execute("CREATE TABLE IF NOT EXISTS unsubscribe_blacklist "
                   "(email TEXT, root_domain TEXT, added_on TEXT, reason TEXT)")
    _c38ng.execute("INSERT INTO unsubscribe_blacklist (email,root_domain,added_on,reason) "
                   "VALUES ('info@unsub-robotics.com','unsub-robotics.com','2026-12-25','退订')")
    _c38ng.commit()
    _gap38_unsub = _va38.gap_verify_plan(
        _c38ng, mode_cfg=_cfg38, inventory=_fx38["pools"], sim=_sim38, daily=40,
        ok=True, prior_no_gain=0)
    check("V4.3-P2/C03: 退订黑名单候选被排除，不因缺口放松门禁",
          _gap38_unsub["stop_reason"] == "no_qualified_candidates"
          and _gap38_unsub["candidates"] == [],
          _gap38_unsub["stop_reason"])
    _c38ng.close()

    # 4) B04 外部请求发出前记账（失败也计数）
    _hooks38 = []
    _usage38 = {"total": 0, "by_kind": {}}
    _orig_open38 = _ht38.urllib.request.urlopen
    def _boom38(*a, **k):
        raise RuntimeError("net down")
    _ht38.urllib.request.urlopen = _boom38
    try:
        try:
            _ht38.tv("q", "k", on_request=lambda p: _hooks38.append(p), usage=_usage38)
        except RuntimeError:
            pass
    finally:
        _ht38.urllib.request.urlopen = _orig_open38
    check("V4.3-B04: harvest_tv 请求发出前记账（网络失败仍计 1 次并回调）",
          len(_hooks38) == 1 and _hooks38[0].get("kind") == "search"
          and _usage38["by_kind"].get("search") == 1 and _usage38["total"] == 1,
          "%s %s" % (_hooks38, _usage38))
    _hooks38b = []
    _usage38b = {"total": 0, "by_kind": {}}
    _orig_swf38 = _eh38.wsc.search_with_fallback
    _eh38.wsc.search_with_fallback = _boom38
    try:
        try:
            _eh38.tv_rot("q", ["k"], on_request=lambda p: _hooks38b.append(p), usage=_usage38b)
        except RuntimeError:
            pass
    finally:
        _eh38.wsc.search_with_fallback = _orig_swf38
    check("V4.3-B04: email_hunt 备用搜索发出前记账（降级路径同样先计 1 次）",
          len(_hooks38b) == 1 and _usage38b["by_kind"].get("search") == 1,
          "%s %s" % (_hooks38b, _usage38b))
    _hooks38c = []
    _usage38c = {"total": 0, "by_kind": {}}
    _orig_open38b = _dp38.urllib.request.urlopen
    _dp38.urllib.request.urlopen = _boom38
    try:
        try:
            _dp38.get("https://x.test/", on_request=lambda p: _hooks38c.append(p), usage=_usage38c)
        except Exception:
            pass
    finally:
        _dp38.urllib.request.urlopen = _orig_open38b
    check("V4.3-B04: deep_probe 页面请求发出前记账（TLS 降级重试各计 1 次）",
          len(_hooks38c) >= 1 and _usage38c["by_kind"].get("page", 0) >= 1,
          "%s %s" % (len(_hooks38c), _usage38c))

    # 5) B05 批内隔离/空集保护 + fill_cc_tld/分类/补邮
    _db38s = _newdb38("scope")
    _c38s = _sq38.connect(str(_db38s)); _c38s.row_factory = _sq38.Row
    _mk38(_c38s, 601, "shared-robotics.de", bucket="unknown", location="", f_what="robot builder", summary="Authorized distributor of servo motors")
    _mk38(_c38s, 602, "alpha-robotics.de", bucket="unknown", location="", f_what="robot builder", summary="robot builder")
    _mk38(_c38s, 603, "bravo-robotics.de", bucket="unknown", location="", f_what="robot builder", summary="Authorized distributor of servo motors")
    _mk38(_c38s, 604, "hist-robotics.de", bucket="unknown", location="", f_what="robot builder", summary="Authorized distributor of servo motors")
    _mk38(_c38s, 605, "delta-robotics.de", bucket="unknown", location="", f_what="robot builder", summary="Authorized distributor of servo motors")
    for cid, qid, bid in ((601, 91, 1), (602, 91, 1), (603, 92, 2), (604, 93, 3), (605, 92, 2)):
        _link38(_c38s, cid, qid, bid)
    _c38s.commit()
    # enrich: 只 A 批，B/历史逐字段不变；ccTLD 补国也仅 A
    _calls38 = [0]
    def _fake_en38(rec):
        _calls38[0] += 1
        return {"title": "T", "summary": "S", "servo_hits": 1, "suppliers": "",
                "emails": "info@" + rec["domain"], "score": 2, "ok_pages": 1}
    _orig_en38 = _ec38.enrich_one
    _ec38.enrich_one = _fake_en38
    try:
        _rc38e = _ec38.run(limit=10, db_path=_db38s, workers=1, batch_id=1)
    finally:
        _ec38.enrich_one = _orig_en38
    _snap38 = {r["id"]: dict(r) for r in _c38s.execute(
        "SELECT id,domain,location,fetched,emails,summary,status FROM candidates")}
    check("V4.3-B05: enrich --batch-id 只处理 A 批（含 ccTLD 补国），B/历史零改动",
          _rc38e == 0 and _calls38[0] == 2
          and _snap38[601]["fetched"] == 1 and _snap38[602]["fetched"] == 1
          and _snap38[601]["location"] == "德国" and _snap38[602]["location"] == "德国"
          and _snap38[603]["fetched"] == 0 and _snap38[603]["emails"] == "" and _snap38[603]["location"] == ""
          and _snap38[604]["fetched"] == 0 and _snap38[605]["fetched"] == 0,
          str({k: (v["fetched"], v["location"], v["emails"]) for k, v in _snap38.items()}))
    _calls38[0] = 0
    _orig_en38 = _ec38.enrich_one
    _ec38.enrich_one = _fake_en38
    try:
        _rc38e0 = _ec38.run(limit=10, db_path=_db38s, workers=1, batch_id=999)
        _rc38e1 = _ec38.run(limit=10, db_path=_db38s, workers=1, domains=[])
    finally:
        _ec38.enrich_one = _orig_en38
    _c38s.execute("UPDATE candidates SET location='' WHERE id=605"); _c38s.commit()
    _ncc38 = _ec38.fill_cc_tld(_c38s, only_ids=[])
    check("V4.3-B05: enrich 空批/空域名/fill_cc_tld 空集均直接返回，不回退全库",
          _rc38e0 == 0 and _rc38e1 == 0 and _calls38[0] == 0 and _ncc38 == 0
          and _c38s.execute("SELECT location FROM candidates WHERE id=605").fetchone()[0] == "",
          f"rc={_rc38e0},{_rc38e1} calls={_calls38[0]} ncc={_ncc38}")
    # classify --write 只改 A 批
    _c38s.execute("UPDATE candidates SET f_what='', summary=CASE WHEN id=602 THEN 'robot arm manufacturer' ELSE 'Authorized distributor of servo motors' END")
    _c38s.commit()
    _orig_argv38 = sys.argv
    try:
        sys.argv = ["classify.py", "--write", "--db", str(_db38s), "--batch-id", "1"]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38cl = _cl38.main()
        _cl38_after = {r["id"]: r["bucket"] for r in _c38s.execute("SELECT id,bucket FROM candidates")}
        sys.argv = ["classify.py", "--write", "--db", str(_db38s), "--batch-id", "999"]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38cl0 = _cl38.main()
        sys.argv = ["classify.py", "--write", "--db", str(_db38s), "--domains", ""]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38cl1 = _cl38.main()
        _cl38_after2 = {r["id"]: r["bucket"] for r in _c38s.execute("SELECT id,bucket FROM candidates")}
    finally:
        sys.argv = _orig_argv38
    check("V4.3-B05: classify --batch-id 只改 A 批 bucket，B/历史不动；空批/空域名不回退全库",
          _rc38cl == 0 and _rc38cl0 == 0 and _rc38cl1 == 0
          and _cl38_after[601] == "channel_parked" and _cl38_after[602] != "unknown"
          and _cl38_after[603] == "unknown" and _cl38_after[604] == "unknown"
          and _cl38_after[605] == "unknown" and _cl38_after2 == _cl38_after,
          str(_cl38_after))
    # deep_probe --batch-id 只写 A 批 id（B 不被连带改写）
    _c38s.execute("UPDATE candidates SET emails='', fetched=0, status='new', f_what='robot builder' WHERE id IN (601,602,603)"); _c38s.commit()
    _probe_calls38 = []
    _orig_probe38 = _dp38.probe
    _dp38.probe = lambda d: (_probe_calls38.append(d) or {
        "domain": d, "emails": {"deep@shared-robotics.de"}, "form": None,
        "context": {}, "pages": 1})
    _orig_argv38 = sys.argv
    try:
        sys.argv = ["deep_probe.py", "--write", "--db", str(_db38s), "--batch-id", "1"]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38dp = _dp38.main()
        _dp_after = {r["id"]: (r["emails"], r["status"]) for r in
                     _c38s.execute("SELECT id,emails,status FROM candidates WHERE id IN (601,603)")}
        _probe_calls38.clear()
        sys.argv = ["deep_probe.py", "--write", "--db", str(_db38s), "--batch-id", "999"]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38dp0 = _dp38.main()
        sys.argv = ["deep_probe.py", "--write", "--db", str(_db38s), "--domains", ""]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38dp1 = _dp38.main()
    finally:
        sys.argv = _orig_argv38
        _dp38.probe = _orig_probe38
    check("V4.3-B05: deep_probe 批内写回按候选 ID 二次约束（B 不被连带改写）；空集不扫全库",
          _rc38dp == 0 and _rc38dp0 == 0 and _rc38dp1 == 0
          and _dp_after[601][0] == "deep@shared-robotics.de"
          and _dp_after[603][0] == "" and _probe_calls38 == [],
          f"{_dp_after} calls={_probe_calls38}")
    # email_hunt 补邮与 infer-dm 批内隔离
    _c38s.execute("UPDATE candidates SET emails='', inferred_dm='' WHERE id IN (601,602,603)"); _c38s.commit()
    _hunt_calls38 = []
    _orig_hunt38, _orig_keys38, _orig_inf38 = _eh38.hunt, _eh38.load_keys, _eh38.infer_dm_one
    _eh38.load_keys = lambda: ["k38"]
    _eh38.hunt = lambda dom, name, keys: (
        _hunt_calls38.append(dom) or (["found@" + dom], ""))
    _orig_argv38 = sys.argv
    try:
        sys.argv = ["email_hunt.py", "--db", str(_db38s), "--batch-id", "1"]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38eh = _eh38.main()
        _eh_after = {r["id"]: r["emails"] for r in
                     _c38s.execute("SELECT id,emails FROM candidates WHERE id IN (601,602,603)")}
        _hunt_calls38.clear()
        sys.argv = ["email_hunt.py", "--db", str(_db38s), "--batch-id", "999"]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38eh0 = _eh38.main()
        sys.argv = ["email_hunt.py", "--db", str(_db38s), "--domains", ""]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38eh1 = _eh38.main()
    finally:
        sys.argv = _orig_argv38
    check("V4.3-B05: email_hunt 补邮只处理 A 批（同域 B 不动）；空批/空域名不回退全库",
          _rc38eh == 0 and _rc38eh0 == 0 and _rc38eh1 == 0
          and _eh_after[602] == "found@alpha-robotics.de"
          and _eh_after[603] == "" and _hunt_calls38 == [],
          f"{_eh_after} calls={_hunt_calls38}")
    _inf_calls38 = []
    _c38s.execute("UPDATE candidates SET bucket='terminal', location='德国', f_what='robot builder', f_contact='', hunter_name='', verify_status='', verified_on='' WHERE id IN (601,602,603)")
    _c38s.commit()
    _eh38.infer_dm_one = lambda row, keys: (_inf_calls38.append(row["id"]) or {
        "name": "John Doe", "title": "CTO", "email": "john@" + row["domain"],
        "emails": ["john@" + row["domain"]], "source": "test"})
    try:
        _rc38inf = _eh38.run_infer_dm(limit=10, db_path=_db38s, only_ids="601")
        _rc38inf0 = _eh38.run_infer_dm(limit=10, db_path=_db38s, only_ids="")
        _rc38inf9 = _eh38.run_infer_dm(limit=10, db_path=_db38s, only_ids="999")
    finally:
        _eh38.hunt, _eh38.load_keys, _eh38.infer_dm_one = _orig_hunt38, _orig_keys38, _orig_inf38
    _inf_after = {r["id"]: bool(r["inferred_dm"]) for r in
                  _c38s.execute("SELECT id,inferred_dm FROM candidates WHERE id IN (601,602,603)")}
    check("V4.3-B05: email_hunt --infer-dm 批内隔离（仅 601）+ 空集/不存在 ID 直接返回",
          _rc38inf == 0 and _rc38inf0 == 0 and _rc38inf9 == 0
          and _inf_calls38 == [601] and _inf_after[601] is True
          and _inf_after[602] is False and _inf_after[603] is False,
          f"calls={_inf_calls38} after={_inf_after}")
    _c38s.close()

    # 6) harvest 精确 query_ids / 空批不扫全库 / usage-json
    _db38h = _newdb38("harvest")
    _c38h = _sq38.connect(str(_db38h)); _c38h.row_factory = _sq38.Row
    _c38h.execute("INSERT INTO query_queue (id,tree_node_id,bucket_hint,query,status,batch_id,approval_status) VALUES (11,'industry/robotics','terminal','qa','pending',1,'approved')")
    _c38h.execute("INSERT INTO query_queue (id,tree_node_id,bucket_hint,query,status,batch_id,approval_status) VALUES (12,'industry/robotics','terminal','qb','pending',2,'approved')")
    _c38h.execute("INSERT INTO query_queue (id,tree_node_id,bucket_hint,query,status,batch_id,approval_status) VALUES (13,'industry/robotics','terminal','qc','pending',1,'pending_approval')")
    _c38h.commit(); _c38h.close()
    _tv_calls38 = []
    _orig_keys38h, _orig_tv38h, _orig_sleep38h = _ht38.keys, _ht38.tv, _ht38.time.sleep
    _ht38.keys = lambda: ["k"]
    def _fake_tv38(q, k, n=15):
        _tv_calls38.append(q)
        _ht38._usage_tick(None, "search", "tavily")
        return [{"url": "https://new-v43.com/x", "title": "New"}]
    _ht38.tv = _fake_tv38
    _ht38.time.sleep = lambda *a: None
    _orig_argv38 = sys.argv
    _u38path = _td33 / "v43_usage.json"
    try:
        sys.argv = ["harvest_tavily.py", "--db", str(_db38h), "--batch-id", "999"]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38h0 = _ht38.main()
        _tv_calls38.clear()
        sys.argv = ["harvest_tavily.py", "--db", str(_db38h), "--query-ids", "13"]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38h1 = _ht38.main()
        sys.argv = ["harvest_tavily.py", "--db", str(_db38h), "--query-ids", "11",
                    "--usage-json", str(_u38path)]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38h2 = _ht38.main()
    finally:
        sys.argv = _orig_argv38
        _ht38.keys, _ht38.tv, _ht38.time.sleep = _orig_keys38h, _orig_tv38h, _orig_sleep38h
    _c38h = _sq38.connect(str(_db38h)); _c38h.row_factory = _sq38.Row
    _qstat38 = {r["id"]: r["status"] for r in _c38h.execute("SELECT id,status FROM query_queue")}
    _c38h.close()
    _u38 = _j38.loads(_u38path.read_text(encoding="utf-8")) if _u38path.exists() else {}
    check("V4.3-B05/B04: harvest 空批/仅待审批词零请求；--query-ids 精确只跑 11；usage-json 记账 1 次",
          _rc38h0 == 0 and _rc38h1 == 0 and _rc38h2 == 0
          and _tv_calls38 == ["qa"] and _qstat38.get(11) == "done"
          and _qstat38.get(12) == "pending" and _qstat38.get(13) == "pending"
          and _u38.get("total") == 1 and _u38.get("by_kind", {}).get("search") == 1,
          f"rc={_rc38h0},{_rc38h1},{_rc38h2} tv={_tv_calls38} q={_qstat38} usage={_u38}")

    # 7) B06 空路径/主影同路径拒绝，零写零联网
    _b38same = _newdb38("b06")
    _orig_argv38 = sys.argv
    _orig_keys38b, _orig_tv38b = _ht38.keys, _ht38.tv
    _ht38.keys = lambda: ["k"]; _ht38.tv = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("must not net"))
    try:
        sys.argv = ["harvest_tavily.py", "--db", str(_b38same), "--exclude-db", str(_b38same)]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38same = _ht38.main()
        sys.argv = ["harvest_tavily.py", "--db", ""]
        with _ctx38.redirect_stdout(_io38.StringIO()):
            _rc38empty = _ht38.main()
    finally:
        sys.argv = _orig_argv38
        _ht38.keys, _ht38.tv = _orig_keys38b, _orig_tv38b
    _rc38_ec_empty = _ec38.run(limit=5, db_path="")
    _rc38_eh_empty = _eh38.run_infer_dm(limit=5, db_path="")
    _rc38inf_strict = _eh38.run_infer_dm(limit=5, db_path=_b38same, strict_scope=True)
    check("V4.3-B06: 主影同路径/空库路径拒绝执行；strict-scope 缺范围参数报错；零联网",
          _rc38same == 2 and _rc38empty == 2 and _rc38_ec_empty == 2
          and _rc38_eh_empty == 2 and _rc38inf_strict == 2,
          f"{_rc38same},{_rc38empty},{_rc38_ec_empty},{_rc38_eh_empty},{_rc38inf_strict}")
    # 8) 旧调用零回归（新参数默认 None / 旧签名行为）
    import inspect as _ins38
    _sig38 = _ins38.signature(_ec38.run)
    check("V4.3-S2: 共享脚本新增范围参数默认均关闭（None/False），旧调用 100% 保持行为",
          _sig38.parameters["only_ids"].default is None
          and _sig38.parameters["batch_id"].default is None
          and _sig38.parameters["query_ids"].default is None
          and _sig38.parameters["strict_scope"].default is False
          and _ins38.signature(_eh38.run_infer_dm).parameters["only_ids"].default is None
          and _ins38.signature(_eh38.run_infer_dm).parameters["strict_scope"].default is False
          and _ins38.signature(_ht38.take).parameters["query_ids"].default is None
          and _ins38.signature(_dp38.select_pool).parameters["only_ids"].default is None
          and _ins38.signature(_dc38.simulate_delivery_days).parameters["max_batches"].default == 5,
          "ok")

    # ── [39] 12-26 B线审查修复 N1+N2 回归 ──
    print("[39] 12-26 B线审查修复回归（N1/N2 25 条）")
    _io39 = _io38
    # P1-2 常规非特效先于特效
    _sim39a = _dc38.simulate_delivery_days(
        {"terminal_non_anim": 4, "terminal_anim": 10, "terminal_catch_all": 0,
         "channel_regular": 10, "channel_catch_all": 0},
        {"terminal": 6, "channel_cap": 4, "animatronics_cap": 3,
         "catch_all_cap": 2, "cap": 10}, 1)
    check("N1-P1-2: simulate_delivery_days 先吃常规非特效再吃特效",
          _sim39a["batches"][0]["terminal_non_anim"] == 4
          and _sim39a["batches"][0]["terminal_anim"] == 2,
          str(_sim39a["batches"][0]))
    # P1-3 catch_all 席位终端优先
    _sim39b = _dc38.simulate_delivery_days(
        {"terminal_non_anim": 0, "terminal_anim": 0, "terminal_catch_all": 5,
         "channel_regular": 0, "channel_catch_all": 5},
        {"terminal": 6, "channel_cap": 4, "animatronics_cap": 3,
         "catch_all_cap": 2, "cap": 10}, 1)
    check("N1-P1-3: 5天缺口估算 catch_all 席位先终端后渠道",
          _sim39b["batches"][0]["terminal_catch_all"] == 2
          and _sim39b["batches"][0]["channel_catch_all"] == 0
          and _sim39b["non_anim_gap_5d"] == 8,
          str(_sim39b))
    # P0-1 / P2-12 usage-json 与 DB 同文件拒绝（含默认 DB / exclude-db）
    _db39h = _newdb38("p039h")
    _orig_argv39 = sys.argv
    _orig_keys39 = _ht38.keys
    _orig_db39 = _ht38.DB
    _ht38.keys = lambda: ["k"]
    try:
        sys.argv = ["harvest_tavily.py", "--db", str(_db39h),
                    "--usage-json", str(_db39h)]
        with _ctx38.redirect_stdout(_io39.StringIO()), \
                _ctx38.redirect_stderr(_io39.StringIO()):
            _rc39_same = _ht38.main()
        _head39 = _db39h.read_bytes()[:15]
        _ht38.DB = _db39h
        sys.argv = ["harvest_tavily.py", "--usage-json", str(_db39h)]
        with _ctx38.redirect_stdout(_io39.StringIO()), \
                _ctx38.redirect_stderr(_io39.StringIO()):
            _rc39_def = _ht38.main()
        sys.argv = ["harvest_tavily.py", "--exclude-db", str(_db39h)]
        with _ctx38.redirect_stdout(_io39.StringIO()), \
                _ctx38.redirect_stderr(_io39.StringIO()):
            _rc39_exc = _ht38.main()
    finally:
        sys.argv = _orig_argv39
        _ht38.keys = _orig_keys39
        _ht38.DB = _orig_db39
    check("N1-P0-1/P2-12: harvest --usage-json 与 db/exclude/默认DB 同文件拒绝且不覆盖 SQLite",
          _rc39_same == 2 and _rc39_def == 2 and _rc39_exc == 2
          and _head39 == b"SQLite format 3",
          f"rc={_rc39_same},{_rc39_def},{_rc39_exc} head={_head39!r}")
    # P1-5 usage-json 写失败 stderr 告警
    _err39 = _io39.StringIO()
    with _ctx38.redirect_stderr(_err39):
        _ok39 = _ht38._dump_usage(str(_td33), {"total": 0})
    check("N1-P1-5: harvest --usage-json 写失败不再静默",
          _ok39 is False and "写入失败" in _err39.getvalue(),
          _err39.getvalue()[:120])
    # P2-13 回调内部 TypeError 不被二次重试
    _cb39 = [0]
    def _bad_cb39(p):
        _cb39[0] += 1
        raise TypeError("callback bug")
    _raised39 = False
    try:
        _ht38._usage_tick(None, "search", "tavily", on_request=_bad_cb39)
    except TypeError:
        _raised39 = True
    check("N1-P2-13: on_request 按签名调用，内部 TypeError 不重试/不重复副作用",
          _raised39 and _cb39[0] == 1, f"raised={_raised39} calls={_cb39[0]}")
    # P1-1 DB 异常不被四个 _resolve_scope_ids 吞成空集
    class _BadCon39:
        def execute(self, *a, **k):
            raise _sq38.OperationalError("database is locked")
    _bad39 = _BadCon39()
    _raised39m = []
    for _m39 in (_cl38, _dp38, _eh38, _ec38):
        try:
            _m39._resolve_scope_ids(_bad39, only_ids="1")
            _raised39m.append(False)
        except _sq38.OperationalError:
            _raised39m.append(True)
    check("N1-P1-1: 四工具 _resolve_scope_ids 不再宽泛吞 DB 异常",
          _raised39m == [True, True, True, True], str(_raised39m))
    # P2-1 非法候选 ID token 拒绝
    _badargs39 = []
    for _m39 in (_cl38, _dp38, _eh38, _ec38):
        try:
            _m39._scope_ids_arg("12a")
            _badargs39.append(False)
        except ValueError:
            _badargs39.append(True)
    _db39c = _newdb38("p039cl")
    sys.argv = ["classify.py", "--db", str(_db39c), "--only-ids", "12a"]
    _err39b = _io39.StringIO()
    with _ctx38.redirect_stdout(_io39.StringIO()), _ctx38.redirect_stderr(_err39b):
        _rc39clbad = _cl38.main()
    sys.argv = _orig_argv39
    check("N1-P2-1: 四工具非法 --only-ids 拒绝并 CLI 非零退出",
          _badargs39 == [True, True, True, True] and _rc39clbad == 2
          and "范围解析失败" in _err39b.getvalue(),
          f"{_badargs39} rc={_rc39clbad} err={_err39b.getvalue()[:100]}")
    # P2-2 classify 提前返回也写 zero usage-json
    _u39a = _td33 / "cl_show_usage.json"
    _u39b = _td33 / "cl_empty_usage.json"
    sys.argv = ["classify.py", "--db", str(_db39c), "--show", "unknown",
                "--usage-json", str(_u39a)]
    with _ctx38.redirect_stdout(_io39.StringIO()):
        _rc39show = _cl38.main()
    sys.argv = ["classify.py", "--db", str(_db39c), "--domains", "",
                "--usage-json", str(_u39b)]
    with _ctx38.redirect_stdout(_io39.StringIO()):
        _rc39dom = _cl38.main()
    sys.argv = _orig_argv39
    _ju39a = _j38.loads(_u39a.read_text(encoding="utf-8")) if _u39a.exists() else {}
    _ju39b = _j38.loads(_u39b.read_text(encoding="utf-8")) if _u39b.exists() else {}
    check("N1-P2-2: classify --show / 空 domains 提前返回也写 zero usage-json",
          _rc39show == 0 and _rc39dom == 0
          and _ju39a.get("total") == 0 and _ju39b.get("total") == 0,
          f"{_ju39a} {_ju39b}")
    # P1-4/P2-5 enrich fill_cc_tld 同时传 scope_ids+domains 严格交集，www 归一
    _db39e = _newdb38("p039e")
    _c39e = _sq38.connect(str(_db39e)); _c39e.row_factory = _sq38.Row
    _mk38(_c39e, 701, "allowed.de", location="")
    _mk38(_c39e, 702, "other.de", location="")
    _mk38(_c39e, 703, "blocked.de", location="")
    _mk38(_c39e, 704, "www.allowed.de", location="")
    _c39e.commit()
    _n39e = _ec38.fill_cc_tld(_c39e, only_ids="701,702,704",
                              domains=["www.allowed.de"])
    _loc39 = {r["id"]: r["location"] for r in _c39e.execute(
        "SELECT id,location FROM candidates WHERE id IN (701,702,703,704)")}
    _c39e.close()
    check("N1-P1-4/P2-5: enrich fill_cc_tld 透传 domains 严格交集且 www 归一",
          _n39e == 2 and _loc39[701] and _loc39[704]
          and _loc39[702] == "" and _loc39[703] == "",
          str(_loc39))
    # P2-3 deep_probe only_ids+domains 不在 SQL 先 LIMIT
    _db39d = _newdb38("p039d")
    _c39d = _sq38.connect(str(_db39d)); _c39d.row_factory = _sq38.Row
    for _k39 in range(4):
        _mk38(_c39d, 711 + _k39, "other-%d.de" % _k39)
    _mk38(_c39d, 715, "target.de")
    _c39d.commit()
    _pool39 = _dp38.select_pool(_c39d, limit=1, only_ids="711,712,713,714,715",
                               domains=["target.de"])
    _c39d.close()
    check("N1-P2-3: deep_probe only_ids+domains 先过滤后 LIMIT，不漏匹配",
          _pool39 == ["target.de"], str(_pool39))
    # P2-4 email_hunt scope_ids+domains 对 www 归一
    _db39m = _newdb38("p039m")
    _c39m = _sq38.connect(str(_db39m)); _c39m.row_factory = _sq38.Row
    _mk38(_c39m, 721, "www.shared-robotics.de", bucket="terminal", emails="")
    _c39m.commit(); _c39m.close()
    _orig_hunt39 = _eh38.hunt
    _eh38.hunt = lambda dom, name, keys: (["found@shared-robotics.de"], "")
    _orig_keys39b = _eh38.load_keys
    _eh38.load_keys = lambda: ["k"]
    try:
        _out39m = _io39.StringIO()
        sys.argv = ["email_hunt.py", "--db", str(_db39m), "--only-ids", "721",
                    "--domains", "shared-robotics.de", "--dry-run"]
        with _ctx38.redirect_stdout(_out39m):
            _rc39m = _eh38.main()
    finally:
        _eh38.hunt = _orig_hunt39
        _eh38.load_keys = _orig_keys39b
        sys.argv = _orig_argv39
    check("N1-P2-4: email_hunt scope_ids+domains 匹配候选存 www. 域名",
          _rc39m == 0 and "1/1 个域挖到地址" in _out39m.getvalue(),
          f"rc={_rc39m} out={_out39m.getvalue()[:120]}")
    # P1-6 mode.json 缺失/档位缺失不静默
    _err39c = _io39.StringIO()
    with _ctx38.redirect_stderr(_err39c):
        _name39g, _cfg39g = _va38._gap_mode_cfg("__missing_mode__")
    check("N1-P1-6: _gap_mode_cfg 档位缺失打印告警不静默用默认配额",
          _cfg39g == {} and "没有档位" in _err39c.getvalue(),
          _err39c.getvalue()[:120])
    # P2-11 recent_no_gain 外层异常告警
    _c39n = _sq38.connect(":memory:"); _c39n.close()
    _err39d = _io39.StringIO()
    with _ctx38.redirect_stderr(_err39d):
        _ng39 = _va38.recent_no_gain_rounds(_c39n)
    check("N1-P2-11: recent_no_gain_rounds DB 异常打印 stderr 告警",
          _ng39 == 0 and "recent_no_gain" in _err39d.getvalue(),
          _err39d.getvalue()[:120])
    # P2-10 max_domains=0 合法、负数拒绝
    _db39p = _newdb38("p039p")
    _c39p = _sq38.connect(str(_db39p)); _c39p.row_factory = _sq38.Row
    _mk38(_c39p, 731, "md39.de", emails="info@md39.de")
    _c39p.commit()
    _neg39 = False
    try:
        _va38.gap_verify_plan(_c39p, mode_cfg=_cfg38, inventory=_fx38["pools"],
                              sim=_sim38, daily=40, max_domains=-1)
    except ValueError:
        _neg39 = True
    _g0 = _va38.gap_verify_plan(_c39p, mode_cfg=_cfg38, inventory=_fx38["pools"],
                                sim=_sim38, daily=40, max_domains=0)
    _c39p.close()
    check("N1-P2-10: max_domains 0 合法且不再变 5，负数 ValueError",
          _neg39 and _g0.get("max_domains") == 0 and _g0.get("candidates") == [],
          f"neg={_neg39} g0={( _g0.get('max_domains'), _g0.get('candidates'))}")
    # P2-9 key_count 死参数已删除
    check("N1-P2-9: gap_verify_plan 不再保留未使用的 key_count 参数",
          "key_count" not in _ins38.signature(_va38.gap_verify_plan).parameters, "ok")
    # P2-6 build_plan 格式化异常告警不静默
    _err39e = _io39.StringIO()
    with _ctx38.redirect_stderr(_err39e):
        _pl39bad = _pl38.build_plan("fill", _cfg38, 100, 0, 35, 68, 22, 40, 100,
                                    True, 3, pools=_fx38["pools"], gap_plan={"gap": "bad"})
    check("N1-P2-6: format_gap_hint 异常打印 stderr 告警",
          len(_pl39bad) == 6 and "格式化失败" in _err39e.getvalue(),
          _err39e.getvalue()[:100])
    # P1-7/P2-7 plan.main 缺口异常告警 + eligible_inventory 只扫一次
    _db39pl = _newdb38("p039pl")
    _orig_db_pl = _pl38.DB
    _orig_quota_pl = _pl38.get_quota
    _orig_gap_pl = _va38.gap_verify_plan
    _orig_inv_pl = _dc38.eligible_inventory
    _inv_calls39 = [0]
    def _count_inv39(con, *a, **k):
        _inv_calls39[0] += 1
        return _orig_inv_pl(con, *a, **k)
    _dc38.eligible_inventory = _count_inv39
    _pl38.DB = _db39pl
    _pl38.get_quota = lambda: (40, 100, True, 1)
    _va38.gap_verify_plan = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("gap boom"))
    _out39pl = _io39.StringIO(); _err39pl = _io39.StringIO()
    try:
        sys.argv = ["plan.py"]
        with _ctx38.redirect_stdout(_out39pl), _ctx38.redirect_stderr(_err39pl):
            _pl38.main()
    finally:
        sys.argv = _orig_argv39
        _pl38.DB = _orig_db_pl
        _pl38.get_quota = _orig_quota_pl
        _va38.gap_verify_plan = _orig_gap_pl
        _dc38.eligible_inventory = _orig_inv_pl
    _lines39pl = [x for x in _out39pl.getvalue().splitlines() if x.strip()]
    check("N1-P1-7/P2-7: plan 缺口异常打印 stderr 且 eligible_inventory 只扫一次",
          len(_lines39pl) == 6 and "缺口建议计算失败" in _err39pl.getvalue()
          and _inv_calls39[0] == 1,
          f"lines={len(_lines39pl)} calls={_inv_calls39[0]} err={_err39pl.getvalue()[:80]}")

    _sh33.rmtree(_td33, ignore_errors=True)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
