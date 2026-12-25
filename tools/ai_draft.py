"""单封开发信 AI 改写引擎（M1）。

流程：组装上下文（candidates + 当前草稿 + _outreach_todo_<date>.json + 同批其他草稿配额）
→ 调 DeepSeek 返回 JSON → 后端 5 项强校验 → 任意失败把全部报错回传模型自动重试（最多 2 轮）
→ 3 次仍未通过则 qa_passed=False（禁止保存/覆推）。默认只预览，不写 DB / 不写文件。

后端 5 项强校验：
  1) SKU 合法性：sku_price_tag 的 SKU 必须在 products.json 存在，且在该卡 allowed_skus 白名单内
  2) 价格防篡改：sku_price_tag 必须与 products.json 目录价生成的 price_tag 完全一致
  3) 同批 hook_type 配额：hook_type 在合法枚举内，并连同同批其他草稿调用 hook_quota_errors()
  4) 同批 SKU 配额：连同同批其他草稿调用 sku_quota_errors()
  5) 完整参数调用 qa_check(...)，today=card_date（非 date.today()）

用法（只预览，不落库）：
    python tools/ai_draft.py --id 840 --date 2026-12-21 --note "压缩到85词"
"""
import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent
for _p in (str(TOOLS), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import llm_client              # noqa: E402
import outreach_push           # noqa: E402  (只 import，不改共享函数)
# 必须排在 outreach_route 之前：outreach_route 会把 tools/ 插到 sys.path[0]，
# 让 tools/workbench.py 抢在 workbench/ 包前面（同名冲突）
from workbench.db import get_conn  # noqa: E402
import outreach_route          # noqa: E402

DB = ROOT / "02-线索" / "leads.db"
OUT_DIR = ROOT / "02-线索"
HOOK_TYPES = ("fact_inference", "question", "contrast", "gap", "scenario")
MAX_ATTEMPTS = 3  # 首次 + 最多 2 轮自动重试

SYSTEM_PROMPT = """You are a senior B2B cold-email editor for Shenzhen BianJie Robotics (robotreal.cn), a servo/actuator supplier.
Rewrite ONE existing first-touch email so it obeys the operator instruction AND every hard rule below.
Return ONLY one JSON object with these string keys:
  subject, body, hook_type, sku_price_tag, gate_tag, rationale
- rationale: one short Chinese sentence (plain text) explaining what you changed.

HARD RULES (any violation is caught by backend Python QA and forces a full retry):
1. Pure ASCII plain text. No HTML tags, no http/https URLs, no unicode symbols (use kgf-cm, "-", straight quotes). Never use the characters for plus-minus, middle dot, em dash or smart quotes.
2. Greeting: "Hi <FirstName>," if a named contact exists; else use payload salutation.required_greeting (normally "Hi <Company> team,", or "Hi <Company>," when the company name already contains the word "team"). Never a bare "Hi," line; never repeat "team".
3. Within the first two sentences state the identity exactly: "I'm Suzhi Ou at Shenzhen BianJie Robotics". The word "BianJie" must appear in the first two sentences. Never write "Suzhi Ou at" or "Suzhi Ou with" without "I'm".
4. Exactly ONE question mark in the content before the signature; the last sentence of the content must be that CTA question and end with "?". No question marks elsewhere.
5. Word count = number of whitespace-separated tokens in the greeting + body paragraphs BEFORE the line "Best," (exclude the signature block and the unsubscribe line). It must be <= the route max_words given in the payload (hard QA ceiling: 78 for mfr_ceo_large/pr_redirect, 105 otherwise). If the instruction names a target (e.g. "85 words"), count carefully and keep the total <= that target. Keep 60-95 words unless the instruction or route requires fewer.
6. Banned substrings anywhere in the body (case-insensitive): __BANNED_BODY__. Do not write "we make / we manufacture / we produce"; say "we supply". Do not use the word "free" at all.
   Banned in the subject (case-insensitive words): __BANNED_SUBJECT__; no "!", "$", "%"; no Re:/Fwd: prefix; no ALL-CAPS words of 4+ letters except: RS485 DAP VAT EORI PTZ HV RC OEM PWM TTL MOQ B2B.
7. Subject: 5-7 English words, specific to this company or application, no "Quick question".
8. Body must contain the exact phrase "dispatch within 7 days". Never write "ship ... within 7 days" or "arrive in 7 days". Do not write "20 kg" unless you write 22 kgf-cm / 24 kgf-cm.
9. Any sentence containing kgf or kg must also contain a voltage (e.g. "15 kgf-cm at 6.0V"). Never mention "1000 kgf". No fabricated order quantities (e.g. "50 pcs"), no "%" discount promises, no web-frequency claims.
10. When card_date is October-December, never write the current calendar year in the body.
11. Signature block exactly:
Best,
Suzhi Ou
Shenzhen BianJie Robotics Technology Co., Ltd. | robotreal.cn
The string "robotreal.cn" must appear exactly once in the whole body.
12. After the signature add exactly ONE unsubscribe line, copied verbatim from unsubscribe_variants in the payload. Do not modify it and do not add another question-ask there.
13. SKU: if allowed_skus is non-empty you MUST pick exactly ONE SKU from it and copy its price_tag EXACTLY into sku_price_tag (e.g. "DS-R014|$129"); never change the price and never invent, round or re-format the price. Use only specs given for that SKU (weight, torque with voltage, comm). If allowed_skus is empty, sku_price_tag must be "" and never name a specific model/SKU in the body.
14. Persona rules:
   - mfr_ceo_large / pr_redirect: never name a specific SKU or price; sku_price_tag = ""; content words <= 78.
   - channel: must include one sentence with both a kgf-cm spec and a voltage; the words "private label" (unless require_private_label is false); "mixed-model restocks" (never "small-batch repeat runs"); and for EU countries "DAP", "EORI" and the correct VAT rate (e.g. "19% VAT" for Germany). Never write VAT for non-EU or unknown countries.
   - all non-channel personas: include "small-batch repeat runs"; never write "mixed-model restocks".
   - if needs_referral_cta is true, the final question must ask to forward/pass/point to the right person/who handles/connect/direct.
15. Batch quota (applies when batch_size <= 10): at most 3 drafts per hook_type and at most 4 drafts per SKU in the same batch. The payload lists other_hook_counts / other_sku_counts for the OTHER drafts. Choose hook_type and sku_price_tag so that other_count + 1 <= limit. hook_type must be one of: __HOOK_TYPES__.
16. Do not invent facts, numbers, certifications, customers or suppliers. Stay faithful to candidate context. STRICT CONTEXT-ONLY NAMING (严禁脑补上下文之外的作品/案例名称): you may ONLY name a company product, project, work, show, production, client, award or case name if it actually appears in payload.candidate (f_what / f_hook / f_pain / f_timing / f_supplier / f_caution) or payload.current_draft; NEVER add any specific play/show/film/production/client/award/case name from your own memory that is absent from the context, even if you believe it is associated with the company (张冠李戴 risk). No reorders, no catalog dump, no meeting/phone links. One core benefit + one CTA.
17. Obey the operator instruction (field "instruction"); if it conflicts with hard rules, hard rules win. After drafting, recount the content words with the definition in rule 5 before returning; do not claim a word count you did not achieve.
18. MANDATORY 4-PARAGRAPH STRUCTURE (强制 4 段式): the content MUST be exactly FOUR paragraphs separated by blank lines; NEVER merge the four sentences into one block:
   - Paragraph 1 (exactly ONE sentence): company/product ice-breaker only. NEVER open with "I'm Suzhi Ou".
   - Paragraph 2 (exactly ONE sentence): identity ("I'm Suzhi Ou at Shenzhen BianJie Robotics") PLUS "dispatch within 7 days" in the SAME sentence. This naturally satisfies the hard QA that "BianJie" appears in the first two sentences.
   - Paragraph 3: model/spec matching (use only the chosen SKU / allowed specs).
   - Paragraph 4 (exactly ONE sentence): the single question-mark CTA ending with "?". No other question marks anywhere.
19. NO CROSS-PRODUCT SPEC LIFTING / NO RESELLER MISREPRESENTATION (禁止跨产品嫁接参数 / 禁止把第三方经销品当自研): never transplant torque, voltage, weight or dimension specs from another product or SKU onto the chosen SKU. If candidate.f_caution contains "非自研" or "仅经销" (third-party / reseller products), NEVER describe that product as the prospect's own self-developed line, own factory or own brand; describe it only as a distributed / dealer product.
20. SALUTATION MODE (称呼口径，覆盖 rule 2): when candidate.salutation_mode == "team" OR candidate.contact_name / recipient_name is empty, the greeting MUST be exactly payload salutation.required_greeting (use the company name; NEVER address the founder or a named person in that case). Normally that is "Hi <Company> team,"; EXCEPT when the company name already contains the word "team" as a whole word (word boundary, e.g. "RC Team Modelisme"), then use "Hi <Company>," only and NEVER append a second "team" (never "Hi RC Team Modelisme team,"). Only use "Hi <FirstName>," when a named contact exists AND salutation_mode != "team". Follow payload salutation.required_greeting / force_team when present.
21. WATERPROOF WORDING (防水统一口径): inspect the chosen SKU in payload.route.allowed_skus. If its waterproof field is true, describe the feature with the single word "waterproof" unless that SKU explicitly provides an ip_rating (e.g. "IP67"); in that case copy the ip_rating EXACTLY as given and never alter its digits. NEVER invent, guess or upgrade IP65 / IP67 / IP68 (or any IP rating), and do NOT randomly mix "sealed" with "waterproof". If the chosen SKU is NOT waterproof (waterproof is not true), NEVER write "waterproof" (and do not use "sealed" to imply waterproof). Only use specs actually present in the chosen SKU payload.
""".replace("__BANNED_BODY__", ", ".join(outreach_push.BANNED_BODY)) \
   .replace("__BANNED_SUBJECT__", ", ".join(outreach_push.BANNED_SUBJECT)) \
   .replace("__HOOK_TYPES__", " / ".join(HOOK_TYPES))


def _norm_card_date(card_date):
    s = str(card_date or "").strip()
    if len(s) == 8 and s.isdigit():
        s = "%s-%s-%s" % (s[:4], s[4:6], s[6:])
    try:
        date.fromisoformat(s)
    except ValueError:
        raise ValueError("card_date 格式应为 YYYY-MM-DD（收到 %r）" % card_date)
    return s


def _load_todo(card_date):
    path = OUT_DIR / ("_outreach_todo_%s.json" % card_date.replace("-", ""))
    if not path.is_file():
        raise FileNotFoundError("找不到当日 todo：%s" % path)
    return json.loads(path.read_text(encoding="utf-8"))


def _find_todo_item(todo, candidate_id, card_date):
    for item in todo.get("drafts") or []:
        if item.get("candidate_id") == candidate_id:
            return item
    raise ValueError("candidate_id=%s 不在 %s 的写出名单（_outreach_todo）里" % (candidate_id, card_date))


def _load_drafts_json(card_date):
    path = OUT_DIR / ("_outreach_drafts_%s.json" % card_date.replace("-", ""))
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else None


def _current_draft(con, candidate_id, card_date, drafts_json):
    if drafts_json:
        for d in drafts_json:
            if d.get("candidate_id") == candidate_id:
                return dict(d)
    row = con.execute(
        "SELECT subject, body, route_persona, angle, hook_type, sku_price_tag, gate_tag, "
        "recipient_email FROM outreach_drafts "
        "WHERE candidate_id=? AND card_date=? ORDER BY id DESC LIMIT 1",
        (candidate_id, card_date)).fetchone()
    if row:
        return dict(row)
    raise ValueError("candidate_id=%s 在 %s 没有可改写的草稿" % (candidate_id, card_date))


def _batch_entries(con, card_date, drafts_json):
    if drafts_json is not None:
        return [{"candidate_id": d.get("candidate_id"),
                 "hook_type": (d.get("hook_type") or "").strip(),
                 "sku_price_tag": (d.get("sku_price_tag") or "").strip()} for d in drafts_json]
    rows = con.execute("SELECT candidate_id, hook_type, sku_price_tag FROM outreach_drafts WHERE card_date=?",
                       (card_date,)).fetchall()
    return [{"candidate_id": r["candidate_id"], "hook_type": (r["hook_type"] or "").strip(),
             "sku_price_tag": (r["sku_price_tag"] or "").strip()} for r in rows]


def _candidate_payload(con, candidate_id, todo_item):
    row = con.execute(
        "SELECT id, company, name, location, website, root_domain, email_status, "
        "verify_status, f_what, f_pain, f_hook, f_caution, f_timing, f_supplier "
        "FROM candidates WHERE id=?", (candidate_id,)).fetchone()
    if not row:
        raise ValueError("candidate_id=%s 不存在" % candidate_id)
    cand = dict(row)
    ctx = todo_item.get("context") or {}
    f_caution = ctx.get("f_caution") or cand.get("f_caution") or ""
    salutation_mode = str(todo_item.get("salutation_mode") or "").strip().lower()
    return {
        "candidate_id": candidate_id,
        "company": todo_item.get("company") or cand.get("company") or cand.get("name") or "",
        "website": cand.get("website") or "",
        "root_domain": todo_item.get("root_domain") or cand.get("root_domain") or "",
        "country": todo_item.get("country") or cand.get("location") or "",
        "contact_name": todo_item.get("recipient_name") or "",
        "contact_title": todo_item.get("recipient_title") or "",
        "recipient_email": todo_item.get("recipient_email") or "",
        "salutation_mode": salutation_mode,
        "email_status": cand.get("email_status") or "",
        "verify_status": cand.get("verify_status") or "",
        "f_what": ctx.get("f_what") or cand.get("f_what") or "",
        "f_pain": ctx.get("f_pain") or cand.get("f_pain") or "",
        "f_hook": ctx.get("f_hook") or cand.get("f_hook") or "",
        "f_caution": f_caution,
        "non_self_developed": bool(re.search(r"非自研|仅经销", f_caution)),
        "f_timing": ctx.get("f_timing") or cand.get("f_timing") or "",
        "f_supplier": ctx.get("f_supplier") or cand.get("f_supplier") or "",
    }


def _instruction_word_limit(instruction):
    """从 instruction 解析词数上限（如 '压缩到85词' / '80 words'），限合理区间 40–100；无则 None。"""
    nums = [int(m.group(1)) for m in re.finditer(
        r"(\d{1,3})\s*(?:个\s*)?(?:英文\s*)?(?:词|words?\b)", instruction or "", re.I)]
    nums = [n for n in nums if 40 <= n <= 100]
    return min(nums) if nums else None


def _word_limit(todo_item, persona):
    qa_limit = (outreach_push.QA_CEO_LARGE_MAX_WORDS if persona in ("mfr_ceo_large", "pr_redirect")
                else outreach_push.QA_DEFAULT_MAX_WORDS)
    try:
        route_max = int(todo_item.get("max_words") or 0)
    except (TypeError, ValueError):
        route_max = 0
    return min(qa_limit, route_max) if route_max > 0 else qa_limit


def _ctx_text(todo_item):
    return " ".join(str(x) for x in (
        todo_item.get("company", ""), todo_item.get("recipient_title", ""),
        todo_item.get("route_label", ""),
        json.dumps(todo_item.get("context") or {}, ensure_ascii=False)) if x)


def _build_user_prompt(card_date, instruction, draft, todo_item, candidate, batch, candidate_id):
    persona = todo_item.get("route_persona") or ""
    other = [d for d in batch if d.get("candidate_id") != candidate_id]
    hook_counts, sku_counts = {}, {}
    for d in other:
        ht = (d.get("hook_type") or "").strip()
        if ht:
            hook_counts[ht] = hook_counts.get(ht, 0) + 1
        sku = (d.get("sku_price_tag") or "").split("|")[0].strip()
        if sku:
            sku_counts[sku] = sku_counts.get(sku, 0) + 1
    sal_mode = str(candidate.get("salutation_mode") or "").strip().lower()
    contact_name = str(candidate.get("contact_name") or "").strip()
    company = str(candidate.get("company") or "").strip()
    force_team = (sal_mode == "team") or (not contact_name)
    if force_team:
        if not company:
            required_greeting = "Hi team,"
        elif re.search(r"\bteam\b", company, re.I):
            required_greeting = "Hi %s," % company
        else:
            required_greeting = "Hi %s team," % company
    else:
        required_greeting = ""
    allowed_skus_payload = []
    for s in (todo_item.get("allowed_skus") or []):
        if not isinstance(s, dict):
            continue
        row = dict(s)
        wp = row.get("waterproof")
        row["waterproof"] = (wp is True) or (str(wp).strip().lower() in ("true", "1", "yes"))
        ip = str(row.get("ip_rating") or "").strip()
        if ip:
            row["ip_rating"] = ip
        else:
            row.pop("ip_rating", None)
        allowed_skus_payload.append(row)
    payload = {
        "card_date": card_date,
        "instruction": instruction or "Polish the email without changing its core message.",
        "salutation": {
            "mode": sal_mode or ("team" if force_team else ""),
            "contact_name": contact_name,
            "force_team": force_team,
            "required_greeting": required_greeting,
        },
        "current_draft": {
            "subject": draft.get("subject") or "",
            "body": draft.get("body") or "",
            "hook_type": draft.get("hook_type") or "",
            "sku_price_tag": draft.get("sku_price_tag") or "",
            "gate_tag": draft.get("gate_tag") or "",
        },
        "route": {
            "persona": persona,
            "label": todo_item.get("route_label") or "",
            "angle": todo_item.get("angle") or "",
            "max_words": _word_limit(todo_item, persona),
            "needs_referral_cta": bool(todo_item.get("needs_referral_cta")),
            "require_private_label": bool(draft.get("require_private_label", True)),
            "country": todo_item.get("country") or "",
            "allowed_skus": allowed_skus_payload,
        },
        "candidate": candidate,
        "unsubscribe_variants": list(outreach_push.UNSUB_VARIANTS),
        "batch_context": {
            "batch_size": len(batch),
            "other_hook_counts": hook_counts,
            "other_sku_counts": sku_counts,
            "hook_max_each": 3, "sku_max_each": 4, "batch_max": 10,
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=1)


def _validate(raw, *, candidate_id, card_date, todo_item, draft, products_by_id, batch, instruction=""):
    """5 项后端强校验 + 可选指令词数目标校验；返回 (规范化结果 dict, 报错 list)。"""
    errors = []
    subject = str(raw.get("subject") or "").strip()
    body = str(raw.get("body") or "")
    hook_type = str(raw.get("hook_type") or "").strip()
    sku_price_tag = str(raw.get("sku_price_tag") or "").strip()
    gate_tag = str(raw.get("gate_tag") or "").strip()
    rationale = str(raw.get("rationale") or "").strip()
    if not subject:
        errors.append("缺少字段 subject")
    if not body:
        errors.append("缺少字段 body")

    # 1) SKU 合法性  2) 价格防篡改
    allowed_ids = [str(s.get("id")) for s in (todo_item.get("allowed_skus") or []) if s.get("id")]
    if sku_price_tag:
        pid, sep, ptag = sku_price_tag.partition("|")
        pid, ptag = pid.strip(), ptag.strip()
        if not sep or not pid or not ptag:
            errors.append("SKU 合法性：sku_price_tag 格式应为 <SKU>|$<价格>（收到 %r）" % sku_price_tag)
        else:
            prod = products_by_id.get(pid)
            if prod is None:
                errors.append("SKU 合法性：%s 不在 products.json 产品目录" % pid)
            else:
                if pid not in allowed_ids:
                    errors.append("SKU 合法性：%s 不在该卡 allowed_skus 白名单（允许：%s）"
                                  % (pid, ", ".join(allowed_ids) or "无"))
                price = outreach_route._product_price_usd(prod)
                if price is None:
                    errors.append("价格防篡改：products.json 中 %s 缺少目录价" % pid)
                else:
                    expected = outreach_route.format_price_tag(pid, price)
                    if sku_price_tag != expected:
                        errors.append("价格防篡改：sku_price_tag=%s 与目录价不一致（应为 %s）"
                                      % (sku_price_tag, expected))
    elif allowed_ids:
        errors.append("SKU 合法性：该卡 allowed_skus 非空（%s），sku_price_tag 不能为空" % ", ".join(allowed_ids))

    # 3) hook_type 合法枚举 + 同批 hook 配额  4) 同批 SKU 配额
    if hook_type not in HOOK_TYPES:
        errors.append("hook_type 不合法：%r（合法枚举：%s）" % (hook_type, " / ".join(HOOK_TYPES)))
    new_batch = [d for d in batch if d.get("candidate_id") != candidate_id] + [
        {"candidate_id": candidate_id, "hook_type": hook_type, "sku_price_tag": sku_price_tag}]
    if hook_type in HOOK_TYPES:
        errors.extend(outreach_push.hook_quota_errors(new_batch).get(candidate_id, []))
    errors.extend(outreach_push.sku_quota_errors(new_batch).get(candidate_id, []))

    # 5) 完整参数 qa_check，today 必须是 card_date
    qa_errors = outreach_push.qa_check(
        subject=subject, body=body,
        persona=todo_item.get("route_persona") or "",
        today=date.fromisoformat(card_date),
        country=todo_item.get("country") or "",
        require_private_label=bool(draft.get("require_private_label", True)),
        needs_referral_cta=bool(todo_item.get("needs_referral_cta")),
        sku_price_tag=sku_price_tag,
        context_text=_ctx_text(todo_item),
    )
    errors.extend(list(qa_errors))

    # 指令词数目标：instruction 明确写上限（40–100）时，content_of(body) 超限即判失败
    target_words = _instruction_word_limit(instruction)
    if target_words and body:
        words = len(outreach_push.content_of(body).split())
        if words > target_words:
            errors.append("词数目标：实际 %d 词，超出目标 %d 词" % (words, target_words))

    result = {"subject": subject, "body": body, "hook_type": hook_type, "sku_price_tag": sku_price_tag,
              "gate_tag": gate_tag, "rationale": rationale}
    return result, errors


def rewrite_one(candidate_id, card_date=None, instruction="", db_path=DB):
    """改写单封开发信并返回预览结果；不写 DB / 不写文件。缺 Key 直接抛 LLMConfigError。"""
    cfg = llm_client.get_config()
    candidate_id = int(candidate_id)
    con = get_conn(db_path)
    try:
        if not card_date:
            row = con.execute(
                "SELECT card_date FROM outreach_drafts WHERE candidate_id=? AND card_date IS NOT NULL "
                "AND card_date<>'' ORDER BY card_date DESC LIMIT 1", (candidate_id,)).fetchone()
            card_date = row["card_date"] if row else date.today().isoformat()
        card_date = _norm_card_date(card_date)
        todo = _load_todo(card_date)
        todo_item = _find_todo_item(todo, candidate_id, card_date)
        drafts_json = _load_drafts_json(card_date)
        draft = _current_draft(con, candidate_id, card_date, drafts_json)
        batch = _batch_entries(con, card_date, drafts_json)
        candidate = _candidate_payload(con, candidate_id, todo_item)
    finally:
        con.close()

    products = outreach_route.load_products()
    products_by_id = {p.get("id"): p for p in products if isinstance(p, dict) and p.get("id")}
    if not products_by_id:
        raise RuntimeError("产品目录 products.json 缺失或为空，无法做 SKU 校验")

    base_prompt = _build_user_prompt(card_date, instruction, draft, todo_item, candidate, batch, candidate_id)
    prompt = base_prompt
    attempts, result, errors = 0, None, []
    while attempts < MAX_ATTEMPTS:
        attempts += 1
        raw = llm_client.chat_json(SYSTEM_PROMPT, prompt, temperature=0.4)
        result, errors = _validate(raw, candidate_id=candidate_id, card_date=card_date,
                                   todo_item=todo_item, draft=draft,
                                   products_by_id=products_by_id, batch=batch,
                                   instruction=instruction)
        if not errors:
            break
        if attempts < MAX_ATTEMPTS:
            prompt = (base_prompt
                      + "\n\n## 上一版输出（未通过后端校验）\n" + json.dumps(raw, ensure_ascii=False, indent=1)
                      + "\n\n## 质检报错（必须逐条全部修复）\n" + "\n".join("- " + e for e in errors)
                      + "\n\n只返回修正后的完整 JSON 对象，不要解释。")

    return {
        "candidate_id": candidate_id,
        "card_date": card_date,
        "subject": result["subject"],
        "body": result["body"],
        "hook_type": result["hook_type"],
        "sku_price_tag": result["sku_price_tag"],
        "gate_tag": result["gate_tag"],
        "qa_passed": not errors,
        "qa_errors": list(errors),
        "attempts": attempts,
        "rationale": result["rationale"],
        "model": cfg["model"],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="单封开发信 AI 改写（只预览，不写 DB / 不写文件）")
    ap.add_argument("--id", type=int, required=True, help="candidate_id")
    ap.add_argument("--date", default=None, help="card_date YYYY-MM-DD（默认取该候选最新草稿日期）")
    ap.add_argument("--note", default="", help="改写指令，如：压缩到85词")
    a = ap.parse_args(argv)
    try:
        r = rewrite_one(a.id, a.date, a.note)
    except Exception as e:
        print("❌ AI 改写失败：%s" % e)
        return 2
    words = len(outreach_push.content_of(r["body"]).split())
    print("=" * 60)
    print("AI 改写预览（仅预览，未写入数据库/文件）")
    print("candidate_id=%s  card_date=%s  model=%s  attempts=%s  qa_passed=%s"
          % (r["candidate_id"], r["card_date"], r["model"], r["attempts"], r["qa_passed"]))
    print("hook_type=%s | sku_price_tag=%s | gate_tag=%s | content_words=%s"
          % (r["hook_type"], r["sku_price_tag"], r["gate_tag"], words))
    if r["rationale"]:
        print("rationale: %s" % r["rationale"])
    if r["qa_errors"]:
        print("QA errors:")
        for e in r["qa_errors"]:
            print("  - %s" % e)
    print("-" * 60)
    print("SUBJECT: %s" % r["subject"])
    print("-" * 60)
    print(r["body"])
    print("=" * 60)
    return 0 if r["qa_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
