"""Demo Day Dashboard: sending stays locked to the test inbox, and every number comes from the records.
Run: python -m unittest tests.test_demo"""
import json
import os
import tempfile
import unittest
from unittest import mock

from scraper import agent as ag, demo, web

INBOX = "test.inbox@example.com"


class DemoTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DB_PATH": self.dir.name + "/t.db", "TEST_RECIPIENT": INBOX, "ALLOWED_RECIPIENTS": "", "GEMINI_API_KEY": "k"})
        self.env.start()
        self.con = web._db(); ag.ensure_schema(self.con)
        self.con.execute("INSERT INTO companies(id, domain, name, status, score, last_run_id) VALUES (1,'orbit.example','Orbit','fit',50,1)")
        self.con.execute("INSERT INTO contacts(company_id, run_id, name, title, email) VALUES (1,1,'Sana Iyer','CTO','sana@example.org')")
        self.con.execute("""INSERT INTO drafts(id, company_id, to_email, subject, body, ai_subject, ai_body, status, created_at, updated_at)
                            VALUES (5,1,'sana@example.org','Easier audits','Hi Sana,\n\nBody\n\n[Your name]\nGrowth Lead, Sprinto','Easier audits','Hi Sana,','draft','','')""")
        ag.set_setting(self.con, "signer_name", "Shaily"); self.con.commit()
        self.s = web.Settings.from_env(); self.out = []

    def tearDown(self):
        self.con.close(); self.env.stop(); self.dir.cleanup()

    def send(self, again=False, **k):
        x = demo.dashboard(self.con, self.s, {})["companies"][0]["draft"]
        return demo.send(self.con, self.s, 5, k.get("subject", x["subject"]), k.get("body", x["body"]), again,
                         lambda s, to, subj, body: self.out.append((to, subj, body)) or "gmail:1", lambda *a: {})

    def test_send_only_reaches_the_test_inbox(self):
        self.assertTrue(self.send()["ok"])
        to, subject, body = self.out[0]
        self.assertEqual((to, subject), (INBOX, "Orbit - Easier audits"))         # never the lead's own address
        self.assertIn("\nShaily\n", body)
        self.assertIn("already sent", self.send()["error"]); self.assertEqual(len(self.out), 1)      # a second click sends nothing
        self.assertTrue(self.send(again=True)["ok"]); self.assertEqual(len(self.out), 2)
        c = self.con.execute("SELECT * FROM conversations ORDER BY id").fetchall()
        self.assertEqual((c[0]["customer_email"], c[0]["customer_name"], c[0]["company"]), (INBOX, "Sana Iyer", "Orbit"))
        ag.sync_conversations(self.con, self.s)                                    # the approved draft adds no extra conversation
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM conversations").fetchone()[0], 2)
        self.assertEqual(self.con.execute("SELECT status, subject FROM drafts").fetchone()[:], ("approved", "Easier audits"))

    def test_a_company_that_said_no_is_not_emailed_again(self):
        cid = self.send()["conversation"]
        self.con.execute("UPDATE conversations SET status='closed' WHERE id=?", (cid,))
        self.assertIn("said no", self.send(again=True)["error"]); self.assertEqual(len(self.out), 1)
        ag.delete_conversation(self.con, cid)                                      # a practice run, deleted: allowed again
        self.assertTrue(self.send(again=True)["ok"])

    def test_send_refuses(self):
        self.assertIn("name", self.send(body="Hi\n[Your name]")["error"])
        self.assertIn("empty", self.send(subject=" ")["error"])
        self.con.execute("UPDATE drafts SET status='rejected'")
        self.assertIn("not open", demo.send(self.con, self.s, 5, "S", "B", False, None, None)["error"])
        self.assertEqual(self.out, [])

    def test_numbers_come_from_the_records(self):
        cid = self.send()["conversation"]
        def ev(at, kind, text, data=None):
            self.con.execute("INSERT INTO conv_events(conv_id, at, kind, text, data) VALUES (?,?,?,?,?)", (cid, f"2026-12-22T14:0{at}+05:30", kind, text, json.dumps(data or {})))
        ev("2:19", "reply_in", "How are you different?"); ev("2:25", "reply_sent", "The agent sent this reply automatically", {"body": "Fair question."})
        ev("3:00", "reply_in", "ok"); ev("3:50", "reply_sent", "You approved and sent the reply", {"body": "Mine"})
        ev("4:00", "reply_in", "No thanks"); ev("4:03", "decision", "Not interested, so the lead is closed: no")
        ids = [r[0] for r in self.con.execute("SELECT id FROM conv_events WHERE kind='reply_in' ORDER BY id")]
        with mock.patch.object(demo, "_agent_reading", lambda s, chat, t: {"label": "not_interested" if "No" in t else "hesitant", "reason": "r", "quote": ""}), \
             mock.patch.object(demo, "_second_score", lambda s, chat, t: (0.9 if t == "ok" else 0.0, "m")):
            self.assertEqual(demo.read_replies(self.con, self.s, limit=5), 3)
            self.assertEqual(demo.read_replies(self.con, self.s), 0)               # each reply is read once
        d = demo.dashboard(self.con, self.s, {})
        self.assertEqual(d["counters"], {"sent": 1, "replies": 3, "meetings": 0, "reply_seconds": 6})       # your own answer is not counted
        self.assertEqual([(p["event"], p["value"]) for p in d["score"]["points"]], list(zip(ids, (0.33, 0.57, 0.0))))
        self.assertEqual(d["score"]["average"], 0.3)
        self.assertEqual(d["conversations"][0]["reading"]["label"], "not_interested")
        self.assertEqual([a["text"] for a in d["log"] if a["strong"]], [" to Orbit (clear no)"])
        ag.delete_conversation(self.con, cid)
        self.assertEqual(demo.dashboard(self.con, self.s, {})["counters"]["sent"], 0)

    def test_quote_must_be_in_the_reply_and_failures_retry(self):
        self.assertEqual(demo.exact_quote('"we’ve looked at  a few tools"', "Hi, We've looked at a few tools."), "we’ve looked at  a few tools")
        self.assertEqual(demo.exact_quote("very interested", "We looked at tools"), "")
        cid = self.send()["conversation"]; ag.event(self.con, cid, "reply_in", "Hm")
        with mock.patch.object(demo, "_agent_reading", return_value={"label": "hesitant", "reason": "r", "quote": "Hm"}), \
             mock.patch.object(demo, "_second_score", side_effect=[RuntimeError("busy"), (0.4, "m")]):
            demo.read_replies(self.con, self.s)
            self.assertIsNone(demo.dashboard(self.con, self.s, {})["score"]["average"])     # no invented score
            self.assertEqual(demo.read_replies(self.con, self.s), 0)                        # it pauses first
            demo._pause_until = 0; demo.read_replies(self.con, self.s)
        self.assertEqual(demo.dashboard(self.con, self.s, {})["score"]["average"], 0.07)

    def test_page_and_send_as_the_server_calls_them(self):
        with mock.patch.object(web, "trial_info", return_value={"from_email": "me@example.com", "ready": True}), \
             mock.patch.object(web, "send_trial_email", lambda s, to, subj, b: self.out.append(to) or "gmail:1"), \
             mock.patch.object(web.fb, "embed", return_value=None):
            json.dumps(web.demo_page())
            self.assertTrue(web.demo_send({"id": 5, "subject": "Orbit", "body": "Hi Sana,\n\nBody"})["ok"])
            self.assertEqual((self.out, web.demo_page()["counters"]["sent"]), ([INBOX], 1))
            self.assertIn("error", web.demo_send({"id": 99, "subject": "x", "body": "y"}))

    def test_replies_greet_like_the_first_email(self):
        text = "\n\nBody\n\nShaily\nGrowth Lead, Sprinto"
        from datetime import datetime
        for first, later in (("Hi Sana,", "Hi Sana,"), ("Hi Shaily,", "Hi Shaily,"), ("Hi,", "Hi there,"), ("Hi there,", "Hi there,")):
            cid = self.send(again=True, body=first + text)["conversation"]
            self.assertTrue(self.out[-1][2].startswith(first))
            c = self.con.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
            self.assertEqual(c["customer_name"], "Sana Iyer")                      # the contact itself does not change
            self.assertTrue(ag.goodbye_body(c, "Shaily").startswith(later), first)
            self.assertTrue(ag.confirmation_body(c, datetime(2026, 12, 25, 12, tzinfo=ag.IST), 30, "Shaily").startswith(later), first)
            body = {"intent": "question", "body": "Hi Sana,\n\nIt connects to 300+ integrations.\n\n[Your name]\nGrowth Lead, Sprinto"}
            with mock.patch.object(ag, "_crm"), mock.patch.object(ag, "auto_send_on", return_value=False):
                self.assertTrue(ag._final(self.con, c, "draft_reply", body, {"found": []}, self.s, {"meeting_minutes": 30}).get("done"))
            self.assertTrue(self.con.execute("SELECT body FROM reply_drafts ORDER BY id DESC").fetchone()[0].startswith(later), first)

    def test_backup_model_steps_in(self):
        asked = []
        def ask(s, model, prompt, props):
            asked.append(model)
            if len(asked) == 1: raise RuntimeError("busy")
            return {"score": 140}
        with mock.patch.object(demo, "_ask", ask):
            score, model = demo._second_score(self.s, "", "Yes")
        self.assertEqual((score, model), (1.0, demo.second_models()[1]))
        self.assertNotIn(self.s.gemini_model, asked)                               # never the agent's own model


if __name__ == "__main__":
    unittest.main()
