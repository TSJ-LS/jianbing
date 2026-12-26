"""A 线 N3 审查修复回归：商机部分更新保留旧字段 / 空 opp payload 不触发写入。"""
import sqlite3
import unittest

from workbench import app as wbapp
from workbench import customer_chat as wbchat


def _mk_opp_row(cid=1, company="OppFixture", domain="opp.test", **kw):
    row = {"candidate_id": cid, "company": company, "root_domain": domain, "domain": domain,
           "opp_stage": "", "opp_need": "", "next_action": "", "next_follow_on": "", "loss_reason": ""}
    row.update(kw)
    return row


class TestReviewAOppFixes(unittest.TestCase):
    def test_parse_opp_payload_requires_nonempty_value(self):
        self.assertEqual(wbapp._parse_opp_payload({"candidate_id": 1}), (False, {}))
        self.assertEqual(wbapp._parse_opp_payload({"opp_stage": "", "opp_need": " ",
                                                   "next_action": "", "loss_reason": ""}), (False, {}))
        ok, opp = wbapp._parse_opp_payload({"opp_stage": "要求试样", "opp_need": "17-3 size 50 pcs"})
        self.assertTrue(ok)
        self.assertEqual(opp["opp_stage"], "要求试样")
        self.assertEqual(opp["opp_need"], "17-3 size 50 pcs")

    def test_latest_opp_maps_merges_partial_update(self):
        rows = [
            _mk_opp_row(cid=1, opp_stage="要求试样", opp_need="17-3 size 50 pcs",
                        next_action="安排寄样", next_follow_on="2026-12-30"),
            _mk_opp_row(cid=1, opp_stage="已寄样"),
        ]
        by_cid, by_company = wbapp._latest_opp_maps(rows)
        for rec in (by_cid[1], by_company["dom:opp.test"]):
            self.assertEqual(rec["opp_stage"], "已寄样")
            self.assertEqual(rec["opp_need"], "17-3 size 50 pcs")
            self.assertEqual(rec["next_action"], "安排寄样")
            self.assertEqual(rec["next_follow_on"], "2026-12-30")
            self.assertEqual(rec["loss_reason"], "")

    def test_load_conversation_merges_partial_update(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript("""
            CREATE TABLE candidates (id INTEGER PRIMARY KEY, company TEXT, name TEXT,
                location TEXT, domain TEXT, website TEXT, tree_node_id TEXT, bucket TEXT,
                status TEXT, emails TEXT, verified_email TEXT, verify_status TEXT,
                delivered_on TEXT, sent_on TEXT, root_domain TEXT);
            CREATE TABLE outreach_drafts (id INTEGER PRIMARY KEY, candidate_id INTEGER,
                recipient_email TEXT, subject TEXT, body TEXT, card_date TEXT, sent_at TEXT,
                sent_message_id TEXT, hook_type TEXT, sku_price_tag TEXT, route_persona TEXT,
                angle TEXT, status TEXT, created_at TEXT);
            CREATE TABLE reply_events (id INTEGER PRIMARY KEY, candidate_id INTEGER,
                received_at TEXT, created_at TEXT, from_email TEXT, subject TEXT, snippet TEXT,
                intent_label TEXT, event_type TEXT, match_method TEXT, action_required TEXT,
                ai_summary TEXT, ticket_id TEXT, revisit_after TEXT,
                confirmed INTEGER, ignored INTEGER);
            CREATE TABLE feedback (id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id INTEGER,
                draft_id INTEGER, company TEXT, person TEXT, email TEXT, result TEXT, note TEXT,
                logged_at TEXT, opp_stage TEXT DEFAULT '', opp_need TEXT DEFAULT '',
                next_action TEXT DEFAULT '', next_follow_on TEXT DEFAULT '',
                loss_reason TEXT DEFAULT '');
        """)
        con.execute("INSERT INTO candidates (id, company, name, domain, root_domain) VALUES (1,'OppFixture','OppFixture','opp.test','opp.test')")
        con.executemany(
            "INSERT INTO feedback (candidate_id, company, result, logged_at, opp_stage, opp_need, "
            "next_action, next_follow_on, loss_reason) VALUES (?,?,?,?,?,?,?,?,?)",
            [(1, "OppFixture", "有回复", "2026-12-26", "要求试样", "17-3 size 50 pcs",
              "安排寄样", "2026-12-30", ""),
             (1, "OppFixture", "", "2026-12-27", "已寄样", "", "", "", "")])
        con.commit()
        conv = wbchat.load_conversation(con, 1, env=None, fetch_bodies=lambda ev: ({}, []))
        self.assertEqual(conv["opp"]["opp_stage"], "已寄样")
        self.assertEqual(conv["opp"]["opp_need"], "17-3 size 50 pcs")
        self.assertEqual(conv["opp"]["next_action"], "安排寄样")
        self.assertEqual(conv["opp"]["next_follow_on"], "2026-12-30")
        con.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
