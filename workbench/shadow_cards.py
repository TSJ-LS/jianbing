"""v4.0-Shadow Phase 4：虚拟模拟卡池 + 人工晋升主库引擎（A 线）。

边界：
- 只读影子库 shadow_leads.db 与主库 leads.db（主库只读比对走 shadow_db.get_main_ro_conn）；
- 唯一受控回流通道 promote_shadow_card_to_main：必须人工 confirm=true；主库 BEGIN IMMEDIATE + 文件锁；
  二次查重 candidates/leads 主域，重复直接 409；仅白名单字段插入，固定 source='shadow_promoted'、
  handle='shadow:'+root_domain、status='enriched'、delivered_on/sent_on=NULL（交由 Hermes 正常排卡）；
- 绝不写 xlsx / 草稿箱 / 任何发信接口；审计只写独立 _shadow_activity.jsonl，不写生产 _activity.jsonl。
"""
import json
import re
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
for _p in (str(ROOT), str(TOOLS)):
    while _p in sys.path:
        sys.path.remove(_p)
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT))

import country_norm  # noqa: E402
from workbench import activity as wb_activity  # noqa: E402
from workbench import db as wdb  # noqa: E402
from workbench import shadow_db as sdb  # noqa: E402
from workbench import shadow_trees as shadow_trees  # noqa: E402

MAIN_DB = sdb.MAIN_DB
SHADOW_DB = sdb.SHADOW_DB
SHADOW_ACTIVITY_FILE = ROOT / "02-线索" / "_shadow_activity.jsonl"

VALID_VERIFY_STATUSES = ("safe", "valid", "role_account")
PROMOTED_FILTERS = ("all", "unpromoted", "promoted")
CONTACT_KINDS = ("any", "email", "form", "none")

# 白名单：只复制正式客户卡/后续排卡需要的分析字段；id/source/handle/status/
# delivered_on/sent_on/note 由晋升引擎固定写入，绝不照抄影子侧状态。
# v4.3：正式验证成功标识/时间不再复制；地址合并进 emails 后由主轨重新验活。
PROMOTE_FIELDS = (
    "name", "repo", "domain", "website", "company", "location", "gh_email", "bio", "stars",
    "title", "summary", "servo_hits", "suppliers", "emails", "score", "enriched_on",
    "f_what", "f_pain", "f_supplier", "f_hook", "f_caution", "f_contact", "f_contact_title",
    "email_status", "email_type", "contact_url", "email_format", "tree_node_id", "bucket",
    "f_timing", "hunter_email", "hunter_position", "hunter_conf", "hunter_on",
    "hunter_total", "hunter_personal", "hunter_generic", "hunter_counted_on",
    "hunter_name", "prio_override", "parent_co", "parent_evidence", "ownership_checked_on",
    "hunter_email2", "hunter_name2", "hunter_position2",
    "company_size", "employees_count", "founded_year", "industry_tags", "info_checked_on",
    "email_context", "inferred_dm", "found_on",
)

# FEETECH 欧洲存量经销商 / 敏感军用无人机的正例信号；命中「非 / not」前缀视为否定句不算。
_FEETECH_PATTERNS = (
    r"(?:feetech|飞特)[^。；;\n]{0,45}(?:欧洲|eu|europe|德国|法国|英国|意大利|西班牙|荷兰|波兰|捷克)"
    r"[^。；;\n]{0,35}(?:经销商|代理商|代理|授权|分销|总代|distributor|dealer|reseller)",
    r"(?:欧洲|eu|europe)[^。；;\n]{0,35}(?:feetech|飞特)[^。；;\n]{0,35}"
    r"(?:经销商|代理商|代理|授权|分销|总代|distributor|dealer|reseller)",
    r"(?:feetech|飞特)[^。；;\n]{0,35}(?:授权代理|官方代理|独家代理|欧洲总代|"
    r"official\s+distributor|authorized\s+(?:distributor|dealer)|exclusive\s+distributor)",
    r"(?:军用无人机|军事无人机|军用级无人机|敏感无人机|"
    r"military[ -]?grade[ -]?drone|military[ -]?drone|armed[ -]?drone|"
    r"weaponized[ -]?drone|defense[ -]?drone|defence[ -]?drone)",
)
_NEGATION_RE = re.compile(
    r"(?:并非|不是|没有|不碰|不做|不代理|不经销|不销售|不开发|不主动开发|不涉及|不生产|不制造|不提供|"
    r"非(?![常标洲线])|无(?![刷锡线法人尘磁])|"
    r"(?<![a-z])(?:not|no(?!\.)|never|without|doesn't|don't|does\s+not|do\s+not|is\s+not|are\s+not|"
    r"won't|will\s+not)(?![a-z]))", re.I)
_CLAUSE_SPLIT_RE = re.compile(r"[。；;！!？?\n\r，,]|但是|不过|但|\b(?:but|however)\b", re.I)


class CardError(ValueError):
    """影子模拟卡 / 晋升业务错误（带 HTTP 语义状态码与可选主库 ID）。"""

    def __init__(self, message, status_code=400, reason="", main_candidate_id=None):
        super().__init__(message)
        self.status_code = int(status_code)
        self.reason = reason or ""
        self.main_candidate_id = main_candidate_id


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _clean(value, max_len=2000):
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    return s[:max_len]


def _norm_domain(value):
    """域名归一化：小写、去协议/路径/端口/前导 www./尾点。"""
    s = str(value or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        try:
            s = urlsplit(s).hostname or ""
        except ValueError:
            s = s.split("://", 1)[-1].split("/", 1)[0]
    else:
        s = s.split("/", 1)[0]
    s = s.split("@")[-1].split(":", 1)[0].strip().strip(".")
    if s.startswith("www."):
        s = s[4:]
    return s


def _missing_required(card):
    missing = []
    if not _norm_domain(card.get("root_domain")):
        missing.append("root_domain")
    for key in ("f_what", "f_hook", "f_pain"):
        if not _clean(card.get(key)):
            missing.append(key)
    return missing


def _feetech_redline(text):
    """返回 FEETECH 禁入 / 敏感军用无人机红线原因；否定句「非 FEETECH 代理」不误伤。"""
    raw = str(text or "")
    if not raw.strip():
        return ""
    low = raw.lower()
    for pat in _FEETECH_PATTERNS:
        for m in re.finditer(pat, low, flags=re.I):
            prefix = low[max(0, m.start() - 40):m.start()]
            clause = _CLAUSE_SPLIT_RE.split(prefix)[-1]
            if _NEGATION_RE.search(clause):
                continue
            return "命中飞特/敏感军用无人机红线：%s" % m.group(0)[:60]
    return ""


def _forbidden_reason(card):
    loc = str(card.get("location") or "").strip()
    if loc and country_norm.is_banned_location(loc):
        return "命中禁区地区：%s" % loc
    root = _norm_domain(card.get("root_domain") or card.get("domain"))
    if root:
        tld = "." + root.rsplit(".", 1)[-1] if "." in root else ""
        if tld in (".cn", ".ru", ".ir", ".kp"):
            return "命中禁区地区域名后缀：%s" % tld
    text = "\n".join(str(card.get(k) or "") for k in (
        "f_what", "f_hook", "f_pain", "f_caution", "f_supplier", "f_timing",
        "company", "name", "note", "summary", "bio", "title"))
    red = _feetech_redline(text)
    if red:
        return red
    noise = shadow_trees._shadow_noise_reason(card)
    if noise:
        return "影子噪音过滤（同行/门户/空壳）：%s" % noise
    return ""


def _load_tree_labels(shadow_con):
    if "tree_nodes" not in _tables(shadow_con):
        return {}
    out = {}
    for r in shadow_con.execute("SELECT id, trunk, parent_id, level, label, status FROM tree_nodes"):
        d = dict(r)
        tid = str(d.get("id") or "")
        out[tid] = d
    return out


def _read_main_domain_maps(main_db_path, roots=None):
    """只读读取主库 candidates/leads 的主域 → ID 映射（归一化小写去 www）。

    roots 给定时只保留本次返回卡片的域名，避免为大表里无关域名建映射。
    """
    cand_map, lead_map = {}, {}
    wanted = None
    if roots is not None:
        wanted = {_norm_domain(x) for x in roots if _norm_domain(x)}
        if not wanted:
            return cand_map, lead_map
    con = sdb.get_main_ro_conn(main_db_path)
    try:
        tabs = _tables(con)
        if "candidates" in tabs:
            for r in con.execute("SELECT id, COALESCE(root_domain,'') AS rd, COALESCE(domain,'') AS d "
                                 "FROM candidates ORDER BY id"):
                dom = _norm_domain(r["rd"]) or _norm_domain(r["d"])
                if dom and (wanted is None or dom in wanted) and dom not in cand_map:
                    cand_map[dom] = int(r["id"])
        if "leads" in tabs:
            for r in con.execute("SELECT id, COALESCE(domain,'') AS d FROM leads ORDER BY id"):
                dom = _norm_domain(r["d"])
                if dom and (wanted is None or dom in wanted) and dom not in lead_map:
                    lead_map[dom] = int(r["id"])
    finally:
        con.close()
    return cand_map, lead_map


def _parse_public_emails(value):
    raw = str(value or "").strip()
    if not raw:
        return []
    out = []
    for part in re.split(r"[,;\s]+", raw):
        em = part.strip().strip("<>").lower()
        if em and "@" in em and em not in out:
            out.append(em)
    return out


def list_shadow_cards(shadow_con, main_db_path=MAIN_DB, tree_node_id=None, verified_only=False,
                      promoted="all", bucket=None, limit=100, contact_kind=None):
    """只读列出影子候选模拟卡（不做任何写入；主库只读比对 already_in_main）。

    v4.3：verified_only 保留历史含义；新增 contact_kind=email/form/none/any（按联系路径）。
    排序不再依赖 Reoon 验活状态。
    """
    promoted = str(promoted or "all").strip().lower()
    if promoted not in PROMOTED_FILTERS:
        raise CardError("promoted 只允许 all / unpromoted / promoted", 400, "bad_promoted_filter")
    ckind_filter = str(contact_kind or "any").strip().lower()
    if ckind_filter not in CONTACT_KINDS:
        raise CardError("contact_kind 只允许 any / email / form / none", 400, "bad_contact_kind")
    lim = max(1, min(int(limit or 100), 500))
    tabs = _tables(shadow_con)
    if "candidates" not in tabs:
        return []
    has_promos = "shadow_promotions" in tabs
    if promoted == "promoted" and not has_promos:
        return []
    has_boost_hits = "shadow_boost_hits" in tabs
    visible_conds = ["TRIM(COALESCE(f_what,''))<>''"]
    if has_boost_hits:
        visible_conds.append(
            "EXISTS (SELECT 1 FROM shadow_boost_hits sbh WHERE sbh.candidate_id=candidates.id "
            "AND COALESCE(sbh.sample_rank,0)>0)")
    visible_conds += [
        "TRIM(COALESCE(emails,''))<>''",
        "TRIM(COALESCE(verified_email,''))<>''",
        "LOWER(COALESCE(bucket,''))='terminal'",
    ]
    where = ["COALESCE(fetched,0)=1",
             "COALESCE(status,'') NOT IN ('rejected','parked_qdd')",
             "(" + " OR ".join(visible_conds) + ")"]
    args = []
    if verified_only:
        where.append("LOWER(COALESCE(verify_status,'')) IN (%s)" %
                     ",".join("?" for _ in VALID_VERIFY_STATUSES))
        args.extend(VALID_VERIFY_STATUSES)
    if bucket:
        where.append("COALESCE(bucket,'')=?")
        args.append(str(bucket))
    if tree_node_id:
        tid = str(tree_node_id)
        if "candidate_nodes" in tabs:
            where.append(
                "(COALESCE(tree_node_id,'')=? OR COALESCE(tree_node_id,'') LIKE ? "
                "OR EXISTS (SELECT 1 FROM candidate_nodes cn WHERE cn.candidate_id=candidates.id "
                "AND (cn.tree_node_id=? OR cn.tree_node_id LIKE ?)))")
            args += [tid, tid + "/%", tid, tid + "/%"]
        else:
            where.append("(COALESCE(tree_node_id,'')=? OR COALESCE(tree_node_id,'') LIKE ?)")
            args += [tid, tid + "/%"]
    if promoted == "promoted":
        where.append("EXISTS (SELECT 1 FROM shadow_promotions sp WHERE sp.shadow_candidate_id=candidates.id)")
    elif promoted == "unpromoted" and has_promos:
        where.append("NOT EXISTS (SELECT 1 FROM shadow_promotions sp WHERE sp.shadow_candidate_id=candidates.id)")
    def _match_ck(r):
        em = _parse_public_emails(r.get("emails"))
        ve = str(r.get("verified_email") or "").strip().lower()
        if ve and ve not in em:
            em.insert(0, ve)
        has_em = bool(em)
        has_fm = shadow_trees._row_has_form(r)
        ck = "email" if has_em else ("form" if has_fm else "none")
        if ckind_filter == "email":
            return has_em
        if ckind_filter == "form":
            return has_fm and not has_em
        return ck == "none"

    select_sql = "SELECT * FROM candidates WHERE " + " AND ".join(where)
    if ckind_filter == "any":
        # 既有口径：先取 score 前排窗口，再按 contact_kind 分组排序
        fetch_lim = min(max(lim * 4, lim + 80), 1500)
        rows = [dict(r) for r in shadow_con.execute(
            select_sql + " ORDER BY COALESCE(score,0) DESC, id DESC LIMIT ?",
            tuple(args) + (fetch_lim,)).fetchall()]
        rows = [r for r in rows if not shadow_trees._shadow_noise_reason(r)]
    else:
        # contact_kind 过滤需覆盖 SQL LIMIT 之外的数据：分页扫描直至凑足 lim 个匹配项，
        # 避免 form/none 等小类被前排分数窗口截断（原实现在 LIMIT 后再 Python 过滤）。
        fetch_size = min(max(lim * 4, lim + 80), 1500)
        rows, offset = [], 0
        while len(rows) < lim:
            batch = [dict(r) for r in shadow_con.execute(
                select_sql + " ORDER BY COALESCE(score,0) DESC, id DESC LIMIT ? OFFSET ?",
                tuple(args) + (fetch_size, offset)).fetchall()]
            if not batch:
                break
            for r in batch:
                if shadow_trees._shadow_noise_reason(r):
                    continue
                if not _match_ck(r):
                    continue
                rows.append(r)
                if len(rows) >= lim:
                    break
            if len(batch) < fetch_size:
                break
            offset += fetch_size
        rows = rows[:lim]
    if not rows:
        return []
    ids = [int(r.get("id") or 0) for r in rows]
    placeholders = ",".join("?" for _ in ids)

    # shadow_promotions：只取本次返回候选的晋升追踪
    promos = {}
    if has_promos:
        for r in shadow_con.execute(
                "SELECT * FROM shadow_promotions WHERE shadow_candidate_id IN (%s)" % placeholders, tuple(ids)):
            d = dict(r)
            promos[int(d["shadow_candidate_id"])] = d

    # candidate_nodes：只取本次返回候选的节点血缘（候选主列 tree_node_id 为空时兜底）
    node_map = {}
    if "candidate_nodes" in tabs:
        for r in shadow_con.execute(
                "SELECT candidate_id, tree_node_id FROM candidate_nodes WHERE candidate_id IN (%s) "
                "ORDER BY candidate_id" % placeholders, tuple(ids)):
            node_map.setdefault(int(r[0]), []).append(str(r[1] or ""))

    labels = _load_tree_labels(shadow_con)
    roots = [_norm_domain(r.get("root_domain")) for r in rows]
    cand_map, lead_map = _read_main_domain_maps(main_db_path, roots=roots)

    out = []
    for row in rows:
        cid = int(row.get("id") or 0)
        root = _norm_domain(row.get("root_domain"))
        node_ids = [str(row.get("tree_node_id") or "")] + node_map.get(cid, [])
        node_ids = [x for i, x in enumerate(node_ids) if x and x not in node_ids[:i]]
        tree_nid = node_ids[0] if node_ids else ""
        node_info = labels.get(tree_nid) or {}
        trunk_slug = str(node_info.get("trunk") or (tree_nid.split("/", 1)[0] if "/" in tree_nid else ""))
        trunk_info = labels.get(trunk_slug) or {}
        promo = promos.get(cid)
        main_cid = int(promo["main_candidate_id"]) if promo else None
        main_cand = cand_map.get(root) if root else None
        main_lead = lead_map.get(root) if root else None
        already = bool(main_cand is not None or main_lead is not None)
        if main_cid is None and main_cand is not None:
            main_cid = main_cand
        missing = _missing_required(row)
        backfill_pending = any(not _clean(row.get(k)) for k in ("f_what", "f_hook", "f_pain"))
        block_reason = _forbidden_reason(row)
        if not block_reason and missing:
            block_reason = "缺少必填字段：" + ", ".join(missing)
        # promoted 过滤已在 SQL 完成（EXISTS/NOT EXISTS shadow_promotions）。
        emails = _parse_public_emails(row.get("emails"))
        verified_email = str(row.get("verified_email") or "").strip()
        if verified_email and verified_email.lower() not in emails:
            emails.insert(0, verified_email.lower())
        has_form = shadow_trees._row_has_form(row)
        has_credible_email = shadow_trees._row_credible_email(row)
        contact_kind = "email" if emails else ("form" if has_form else "none")
        try:
            _card_v2 = shadow_trees.evaluate_exploration_verdict(
                {"Q": 1, "N": 1, "S": 1,
                 "R": 1 if shadow_trees._row_relevant(row) else 0,
                 "E": 1 if has_credible_email else 0, "F": 1 if has_form else 0, "U": 0},
                phase="complete",
                bucket=("channel" if str(row.get("bucket") or "").lower() == "channel_parked" else "terminal"))
        except Exception:  # noqa: BLE001
            _card_v2 = {"verdict": "insufficient", "rule_version": "exploration_v2"}
        d = {
            "id": cid,
            "shadow_candidate_id": cid,
            "source": str(row.get("source") or ""),
            "handle": str(row.get("handle") or ""),
            "name": str(row.get("name") or ""),
            "company": str(row.get("company") or ""),
            "domain": str(row.get("domain") or root),
            "root_domain": root,
            "website": str(row.get("website") or ""),
            "location": str(row.get("location") or ""),
            "country": country_norm.normalize_country(row.get("location")) or str(row.get("location") or ""),
            "tree_node_id": tree_nid,
            "tree_node_ids": node_ids,
            "tree_label": str(node_info.get("label") or tree_nid),
            "trunk_label": str(trunk_info.get("label") or trunk_slug),
            "trunk": trunk_slug,
            "bucket": str(row.get("bucket") or ""),
            "status": str(row.get("status") or ""),
            "score": int(row.get("score") or 0),
            "found_on": str(row.get("found_on") or ""),
            "enriched_on": str(row.get("enriched_on") or ""),
            "f_what": str(row.get("f_what") or ""),
            "f_hook": str(row.get("f_hook") or ""),
            "f_pain": str(row.get("f_pain") or ""),
            "f_caution": str(row.get("f_caution") or ""),
            "f_supplier": str(row.get("f_supplier") or ""),
            "f_timing": str(row.get("f_timing") or ""),
            "f_contact": str(row.get("f_contact") or ""),
            "f_contact_title": str(row.get("f_contact_title") or ""),
            "contact_name": str(row.get("f_contact") or ""),
            "contact_title": str(row.get("f_contact_title") or ""),
            "contact_email": (str(row.get("verified_email") or "").strip()
                              or (_parse_public_emails(row.get("emails"))[0] if _parse_public_emails(row.get("emails")) else "")),
            "emails": str(row.get("emails") or ""),
            "public_emails": emails,
            "public_email": emails[0] if emails else "",
            "verify_status": str(row.get("verify_status") or ""),
            "verified_email": verified_email,
            "verify_note": str(row.get("verify_note") or ""),
            "verified_on": str(row.get("verified_on") or ""),
            "contact_kind": contact_kind,
            "contact_kinds": (["email"] if emails else []) + (["form"] if has_form else []),
            "has_credible_email": bool(has_credible_email),
            "has_form": bool(has_form),
            "requires_main_verify": bool(emails),
            "verification_policy": "main_only",
            "verification_applicable": False,
            "rule_version": shadow_trees.EXPLORATION_RULE_VERSION,
            "verdict": _card_v2.get("verdict") or "insufficient",
            "email_status": str(row.get("email_status") or ""),
            "email_type": str(row.get("email_type") or ""),
            "email_format": str(row.get("email_format") or ""),
            "contact_url": str(row.get("contact_url") or ""),
            "company_size": str(row.get("company_size") or ""),
            "employees_count": row.get("employees_count"),
            "founded_year": row.get("founded_year"),
            "industry_tags": str(row.get("industry_tags") or ""),
            "info_checked_on": str(row.get("info_checked_on") or ""),
            "note": str(row.get("note") or ""),
            "already_in_main": already,
            "promoted": bool(promo),
            "main_candidate_id": main_cid,
            "main_lead_id": main_lead,
            "promoted_at": str(promo.get("promoted_at") or "") if promo else "",
            "promotion_note": str(promo.get("note") or "") if promo else "",
            "missing_fields": missing,
            "backfill_pending": bool(backfill_pending),
            "block_reason": block_reason,
            "promotable": bool(not missing and not block_reason and not already and not promo),
        }
        out.append(d)

    _order = {"email": 0, "form": 1, "none": 2}
    out.sort(key=lambda x: (_order.get(str(x.get("contact_kind") or "none"), 2),
                            -int(x.get("score") or 0), -int(x.get("id") or 0)))
    return out[:lim]


def _main_duplicate_id(con, root):
    """主库 candidates(root_domain/domain) 与 leads(domain) 二次查重，返回已有 candidate id。"""
    root = _norm_domain(root)
    if not root:
        return None
    try:
        crows = con.execute("SELECT id, COALESCE(root_domain,'') AS rd, COALESCE(domain,'') AS d "
                            "FROM candidates ORDER BY id").fetchall()
    except sqlite3.Error:
        crows = []
    for r in crows:
        if _norm_domain(r["rd"]) == root or _norm_domain(r["d"]) == root:
            return int(r["id"])
    try:
        lrows = con.execute("SELECT id, COALESCE(domain,'') AS d FROM leads ORDER BY id").fetchall()
    except sqlite3.Error:
        lrows = []
    for r in lrows:
        if _norm_domain(r["d"]) == root:
            return int(r["id"])
    return None


def _shadow_promotion_row(shadow_con, cid):
    if "shadow_promotions" not in _tables(shadow_con):
        return None
    row = shadow_con.execute("SELECT * FROM shadow_promotions WHERE shadow_candidate_id=?",
                             (int(cid),)).fetchone()
    return dict(row) if row else None


def promote_shadow_card_to_main(shadow_cid, main_db_path=MAIN_DB, shadow_db_path=SHADOW_DB,
                                activity_path=SHADOW_ACTIVITY_FILE, note="", actor="user"):
    """唯一受控回流通道：把单张影子模拟卡人工晋升为主库 candidates 记录。

    - API 层必须先校验 payload.get("confirm") is True；
    - 主库写：workbench.db.file_lock + BEGIN IMMEDIATE；先二次查重主域，重复 409；
    - 白名单字段落 candidates，固定 source='shadow_promoted' / handle='shadow:'+root_domain /
      status='enriched' / delivered_on=sent_on=NULL；并同步 candidate_nodes；
    - 主库提交成功后写 shadow_promotions 与独立 _shadow_activity.jsonl。
    """
    try:
        cid = int(shadow_cid)
    except (TypeError, ValueError):
        raise CardError("shadow_cid 必须是正整数", 400, "bad_shadow_cid")
    if cid <= 0:
        raise CardError("shadow_cid 必须是正整数", 400, "bad_shadow_cid")

    shadow_path = Path(shadow_db_path)
    main_path = Path(main_db_path)
    act_path = Path(activity_path) if activity_path else SHADOW_ACTIVITY_FILE

    # ── 1) 读影子候选 + 校验硬门禁（全程只读影子） ──
    scon = wdb.get_conn(shadow_path)
    try:
        tabs = _tables(scon)
        if "candidates" not in tabs:
            raise CardError("影子库缺少 candidates 表", 500, "no_shadow_candidates")
        row = scon.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
        if not row:
            raise CardError("影子候选不存在：id=%s" % cid, 404, "candidate_not_found")
        card = dict(row)
        if str(card.get("status") or "").strip().lower() in ("rejected", "parked_qdd"):
            raise CardError("影子候选已拒绝/搁置，不能晋升：status=%s" % card.get("status"),
                            400, "candidate_rejected")
        root = _norm_domain(card.get("root_domain"))
        if not root:
            raise CardError("影子候选 root_domain 为空，不能晋升", 400, "missing_root_domain")
        missing = [k for k in ("f_what", "f_hook", "f_pain") if not _clean(card.get(k))]
        if missing:
            raise CardError("影子候选必填背调字段缺失：%s" % ", ".join(missing),
                            400, "incomplete_card")
        forbidden = _forbidden_reason(card)
        if forbidden:
            raise CardError("影子候选不可晋升：%s" % forbidden, 400, "forbidden_card")
        existing_promo = _shadow_promotion_row(scon, cid)
        if existing_promo:
            raise CardError("该影子候选已晋升（main_candidate_id=%s）" % existing_promo.get("main_candidate_id"),
                            409, "already_promoted", main_candidate_id=existing_promo.get("main_candidate_id"))
        # 影子侧节点血缘（用于主库 candidate_nodes；query_id 不跨库搬运）
        node_rows = []
        if "candidate_nodes" in tabs:
            for nr in scon.execute("SELECT tree_node_id, hit_on FROM candidate_nodes WHERE candidate_id=? "
                                   "ORDER BY tree_node_id", (cid,)).fetchall():
                node_rows.append({"tree_node_id": str(nr[0] or ""), "hit_on": str(nr[1] or "")})
        if not node_rows and str(card.get("tree_node_id") or "").strip():
            node_rows = [{"tree_node_id": str(card.get("tree_node_id")).strip(), "hit_on": ""}]
        if str(card.get("tree_node_id") or "").strip() and not any(
                x["tree_node_id"] == str(card.get("tree_node_id")).strip() for x in node_rows):
            node_rows.append({"tree_node_id": str(card.get("tree_node_id")).strip(), "hit_on": ""})
        title_note = _clean(note, 300)
        card_note = _clean(card.get("note"), 200)
        node_for_note = str(card.get("tree_node_id") or (node_rows[0]["tree_node_id"] if node_rows else ""))
        marker = "[shadow_promoted sid=%s node=%s]" % (cid, node_for_note)
        note_parts = [marker]
        if title_note:
            note_parts.append(title_note)
        if card_note and card_note not in title_note:
            note_parts.append(card_note)
        promo_note = _clean(" ".join(note_parts), 500)
    finally:
        scon.close()

    # ── 2) 主库原子安全写入（file_lock + BEGIN IMMEDIATE + 二次查重） ──
    main_id = None
    promo_id = None
    now = _now()
    card_emails = []
    for _ek in ("emails", "verified_email", "hunter_email", "hunter_email2"):
        for _em in _parse_public_emails(card.get(_ek)):
            if _em and _em not in card_emails:
                card_emails.append(_em)
    card_has_form = bool(shadow_trees._row_has_form(card))
    card_form_only = bool(not card_emails and card_has_form)
    if card_form_only:
        promo_note = _clean((promo_note + " form_only=1").strip(), 500)
    lock_path = Path(str(main_path) + ".shadow_promote.lock")
    with wdb.file_lock(lock_path, timeout=15.0):
        mcon = wdb.get_conn(main_path)
        try:
            if mcon.in_transaction:
                mcon.rollback()
            mcon.execute("BEGIN IMMEDIATE")
            dup_id = _main_duplicate_id(mcon, root)
            if dup_id is not None:
                raise CardError("主库已存在该主域 %s（main_candidate_id=%s），拒绝覆盖" % (root, dup_id),
                                409, "already_in_main", main_candidate_id=dup_id)
            main_cols = {r[1] for r in mcon.execute("PRAGMA table_info(candidates)")}
            payload = {}
            for col in PROMOTE_FIELDS:
                if col in main_cols and col in card:
                    payload[col] = card.get(col)
            payload["source"] = "shadow_promoted"
            payload["handle"] = "shadow:" + root
            payload["domain"] = payload.get("domain") or root
            payload["root_domain"] = root
            payload["website"] = payload.get("website") or ("https://" + root)
            payload["company"] = payload.get("company") or payload.get("name") or root
            payload["name"] = payload.get("name") or payload.get("company") or root
            payload["fetched"] = 1
            payload["status"] = "enriched"
            payload["delivered_on"] = None
            payload["sent_on"] = None
            payload["note"] = promo_note
            # v4.3 晋升边界：仅复制来源证据与候选地址；清空正式验证成功标识/时间，由主轨验活。
            payload["emails"] = ", ".join(card_emails)
            for _vk in ("verified_email", "verify_status", "verify_note", "verified_on",
                        "email_status", "hunter_verify", "hunter_verify2"):
                if _vk in main_cols:
                    payload[_vk] = ""
            if card_form_only:
                payload["emails"] = ""
            if "found_on" in main_cols and not payload.get("found_on"):
                payload["found_on"] = date.today().isoformat()
            if "enriched_on" in main_cols and not payload.get("enriched_on"):
                payload["enriched_on"] = now
            cols = [c for c in payload.keys() if c in main_cols]
            sql = "INSERT INTO candidates (%s) VALUES (%s)" % (
                ", ".join(cols), ", ".join("?" for _ in cols))
            cur = mcon.execute(sql, tuple(payload[c] for c in cols))
            main_id = int(cur.lastrowid)
            if "candidate_nodes" in _tables(mcon):
                for nr in node_rows:
                    tid = str(nr.get("tree_node_id") or "").strip()
                    if not tid:
                        continue
                    hit_on = nr.get("hit_on") or date.today().isoformat()
                    mcon.execute(
                        "INSERT OR IGNORE INTO candidate_nodes (candidate_id, tree_node_id, query_id, hit_on) "
                        "VALUES (?,?,?,?)", (main_id, tid, None, hit_on))
            mcon.commit()
        except CardError:
            try:
                mcon.rollback()
            except sqlite3.Error:
                pass
            raise
        except sqlite3.IntegrityError as e:
            try:
                mcon.rollback()
            except sqlite3.Error:
                pass
            dup_id = None
            try:
                mcon.execute("BEGIN IMMEDIATE")
                dup_id = _main_duplicate_id(mcon, root)
                mcon.rollback()
            except sqlite3.Error:
                pass
            if dup_id is not None:
                raise CardError("主库已存在该主域 %s（main_candidate_id=%s），拒绝覆盖" % (root, dup_id),
                                409, "already_in_main", main_candidate_id=dup_id)
            raise CardError("主库写入失败（约束冲突）：%s" % e, 409, "main_write_conflict")
        except Exception:
            try:
                mcon.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            mcon.close()

    # ── 3) 主库 commit 成功后：写 shadow_promotions + 审计（独立影子日志） ──
    if main_id is None:
        raise CardError("主库晋升未返回 candidate_id", 500, "missing_main_id")
    sc2 = wdb.get_conn(shadow_path)
    try:
        if "shadow_promotions" not in _tables(sc2):
            sc2.execute(sdb.SHADOW_PROMOTIONS_DDL)
            sc2.commit()
        if sc2.in_transaction:
            sc2.rollback()
        sc2.execute("BEGIN IMMEDIATE")
        cur2 = sc2.execute(
            "INSERT INTO shadow_promotions (shadow_candidate_id, main_candidate_id, root_domain, "
            "tree_node_id, note, promoted_by, promoted_at) VALUES (?,?,?,?,?,?,?)",
            (cid, main_id, root, node_for_note, promo_note, str(actor or "user"), now))
        promo_id = int(cur2.lastrowid)
        sc2.commit()
    except Exception as e:  # main 已提交，不能假装成功；明确抛错让人工可追溯
        try:
            sc2.rollback()
        except sqlite3.Error:
            pass
        raise CardError("主库已晋升（main_candidate_id=%s），但影子晋升追踪落库失败：%s"
                        % (main_id, e), 500, "shadow_promotion_track_failed")
    finally:
        sc2.close()
    try:
        wb_activity.log_activity(
            "shadow", cid, "card_promoted",
            company=str(card.get("company") or card.get("name") or root),
            field="main_candidate_id", old_val="shadow_cid=%s" % cid,
            new_val="main_candidate_id=%s node=%s" % (main_id, node_for_note),
            actor=str(actor or "user"), path=act_path)
    except Exception:  # 审计失败不静默：主库/追踪已落，返回明确 warning 由调用方透出
        return {"ok": True, "shadow_candidate_id": cid, "main_candidate_id": main_id,
                "root_domain": root, "tree_node_id": node_for_note, "promoted_at": now,
                "promotion_id": promo_id, "verification_policy": "main_only",
                "verification_reset": True, "requires_main_verify": bool(card_emails),
                "contact_kind": ("email" if card_emails else ("form" if card_has_form else "none")),
                "form_only": card_form_only, "warning": "审计日志写入失败"}
    return {"ok": True, "shadow_candidate_id": cid, "main_candidate_id": main_id,
            "root_domain": root, "tree_node_id": node_for_note, "promoted_at": now,
            "promotion_id": promo_id, "verification_policy": "main_only",
            "verification_reset": True, "requires_main_verify": bool(card_emails),
            "contact_kind": ("email" if card_emails else ("form" if card_has_form else "none")),
            "form_only": card_form_only}


def read_shadow_activity(activity_path=SHADOW_ACTIVITY_FILE, limit=50):
    """读取 _shadow_activity.jsonl 最近 N 条（文件不存在/空安全返回 []；最新在前）。"""
    path = Path(activity_path) if activity_path else SHADOW_ACTIVITY_FILE
    if not path.is_file():
        return []
    lim = max(1, min(int(limit or 50), 200))
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return list(reversed(out[-lim:]))
