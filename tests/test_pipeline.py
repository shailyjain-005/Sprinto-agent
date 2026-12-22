"""Offline tests: local fixture websites, keyword-rule extraction, a fake Hunter.io.

Run:  python -m unittest discover -s tests -v
"""
import functools
import tempfile
import threading
import unittest
from unittest import mock
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from scraper.ai import Extractor, heuristic_companies, verify
from scraper.config import load_evidence_map
from scraper.contacts import find_contact, pick_poc
from scraper.db import DB
from scraper.fetch import Fetcher, parse_html
from scraper.loop import process_company
from scraper.models import Company, Page
from scraper.report import write_daily_record
from scraper.sources import load_input

FIX = Path(__file__).parent / "fixtures"
EMAP = load_evidence_map()


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def serve(folder):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(FIX / folder)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"127.0.0.1:{srv.server_address[1]}"


class FakeHunter:
    def __init__(self, emails):
        self.emails = emails

    def domain_search(self, domain, department=None, limit=10):
        return self.emails


class PipelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.servers = {name: serve(name) for name in ("fitco", "thinco", "consumerco")}
        cls.fetcher = Fetcher("test-bot", delay=0)
        cls.ex = Extractor("", "none", EMAP, enabled=False)

    @classmethod
    def tearDownClass(cls):
        for srv, _ in cls.servers.values():
            srv.shutdown()

    def company(self, name, funding="series_b"):
        host = self.servers[name][1]
        return Company(domain=host, url=f"http://{host}/", funding_round=funding)

    def test_fit_company_loops_to_trust_page_and_finds_poc(self):
        res = process_company(self.company("fitco"), self.fetcher, self.ex, EMAP)
        self.assertEqual(res.decision.status, "fit", res.decision.reason)
        kinds = [p.kind for p in res.pages]
        self.assertEqual(kinds[0], "homepage")
        self.assertIn("trust", kinds)                       # went looking for the compliance gap
        self.assertLessEqual(len(kinds) - 1, EMAP["loop"]["max_extra_pages"])
        self.assertTrue(res.evidence["signals"]["compliance_gap"]["present"])
        self.assertGreater(len(res.iterations), 1)

        find_contact(res, FakeHunter([
            {"first_name": "Ana", "last_name": "Ruiz", "position": "Chief Executive Officer", "value": "ana@x", "confidence": 99},
            {"first_name": "Raj", "last_name": "Iyer", "position": "Head of Security", "value": "raj@x", "confidence": 80},
        ]), EMAP)
        self.assertEqual(res.contact["email"], "raj@x")     # tier 1 beats CEO
        self.assertEqual(res.other_emails[0], "security@ledgerly.test")   # security inbox ranked first

    def test_unknown_funding_is_looked_up_once_or_flagged(self):
        asked = []
        def news(found):
            return lambda name, f: asked.append(name) or found
        go = lambda look: process_company(self.company("fitco", None), self.fetcher, self.ex, EMAP, look)
        res = go(None)
        self.assertEqual(res.decision.status, "flag"); self.assertIn("funding stage not confirmed", res.decision.reason)
        self.assertEqual(go(news(None)).decision.status, "flag"); self.assertEqual(len(asked), 1)
        res = go(news({"round": "series_a", "title": "Ledgerly raises $9M Series A", "link": "https://news.example/a"}))
        self.assertEqual((res.decision.status, res.company.source_url), ("fit", "https://news.example/a"))
        self.assertEqual(go(news({"round": "series_d_plus", "title": "t", "link": "l"})).decision.status, "drop")

    def test_without_hunter_falls_back_to_website_email(self):
        res = process_company(self.company("fitco"), self.fetcher, self.ex, EMAP)
        find_contact(res, None, EMAP)
        self.assertEqual(res.contact["email"], "security@ledgerly.test")
        self.assertEqual(res.contact["source"], "website")

    def test_thin_site_hits_limit_and_is_flagged(self):
        res = process_company(self.company("thinco"), self.fetcher, self.ex, EMAP)
        self.assertEqual(res.decision.status, "flag", res.decision.reason)
        self.assertTrue(any("JavaScript" in n for n in res.notes))

    def test_hidden_trust_center_is_not_called_a_fit(self):
        from scraper.fetch import parse_html
        import scraper.loop as loop
        real = loop.parse_html
        shell = "<title>Trust Center</title><script>vanta</script>"
        hide = lambda html, url, kind: parse_html(shell, "https://trust.x.example/", "trust") if kind != "homepage" else real(html, url, kind)
        with mock.patch.object(loop, "parse_html", hide), mock.patch.dict(EMAP["decision"], fit_score=10, min_signals=1):
            res = process_company(self.company("fitco"), self.fetcher, self.ex, EMAP)
        self.assertFalse(res.evidence["signals"]["compliance_gap"]["present"])
        self.assertEqual(res.decision.status, "flag"); self.assertIn("run by Vanta", res.decision.reason)

    def test_our_own_note_is_not_proof(self):
        said = lambda q: verify({"signals": {"compliance_gap": {"present": True, "quote": q}}}, [Page("u", "homepage", "T", q)], EMAP)["signals"]["compliance_gap"]["present"]
        self.assertFalse(said("Use our services when product security work needs evidence your team can carry into reviews"))
        self.assertTrue(said("We are undergoing a SOC 2 Type II audit"))
        q = "Evaluated by independent auditors: annual SOC-2 certification audits"
        from scraper.ai import heuristic_extract
        self.assertTrue(heuristic_extract([Page("u", "security", "T", q)], EMAP)["disqualifiers"]["already_certified"]["present"])      # without AI too
        self.assertTrue(verify({"disqualifiers": {"already_certified": {"present": True, "quote": q}}}, [Page("u", "security", "T", q)], EMAP)["disqualifiers"]["already_certified"]["present"])
        q = "Trust Center [trust center run by Vanta]"
        ev = verify({"disqualifiers": {"compliance_vendor": {"present": True, "quote": q}}}, [Page("u", "trust", "T", q)], EMAP)
        self.assertFalse(ev["disqualifiers"]["compliance_vendor"]["present"])

    def test_public_company_is_dropped(self):
        res = process_company(self.company("consumerco"), self.fetcher, self.ex, EMAP)
        self.assertEqual(res.decision.status, "drop")
        self.assertIn("too large", res.decision.reason)

    def test_db_and_report(self):
        res = process_company(self.company("fitco"), self.fetcher, self.ex, EMAP)
        find_contact(res, None, EMAP)
        with tempfile.TemporaryDirectory() as d:
            db = DB(Path(d) / "t.db")
            run = db.start_run("test")
            db.save_result(run, res)
            self.assertTrue(db.seen_recently(domain=res.company.domain))
            html, csv_path = write_daily_record([res], Path(d), "2026-12-17")
            self.assertIn("security@ledgerly.test", csv_path.read_text())
            self.assertIn("fit", html.read_text())


class UnitTest(unittest.TestCase):
    def test_round_comes_from_the_newest_headline_about_this_company(self):
        from scraper.sources import round_from_news
        def item(title, day): return f"<item><title>{title} - Pub</title><link>https://n.example/{day}</link><pubDate>Mon, {day} Dec 2025 10:00:00 GMT</pubDate></item>"
        def look(name, *items):
            r = mock.Mock(content=f"<rss><channel>{''.join(items)}</channel></rss>".encode())
            return round_from_news(name, mock.Mock(get=mock.Mock(return_value=r)))
        got = look("Acme", item("Acme raises $5M Series A", "01"), item("Acme lands $30M Series B", "15"))
        self.assertEqual((got["round"], got["link"]), ("series_b", "https://n.example/15"))
        for other in ("Acme Robotics-X raises $5M in debt", "Investor Acme backs Zeta, which raises Series B", "Acme.ai raises $9M Series A", "SuperAcme raises $9M Series A", "Acme Robotics raises $9M Series A"):
            self.assertIsNone(look("Acme", item(other, "02")), other)

    def test_certificate_and_size_need_proof(self):
        text = "We are hosted on AWS. We are a team of 60 people. Trusted by 900 companies. We are ISO 27001 certified."
        page = Page("u", "homepage", "Acme", text)
        def read(**raw): return verify({"disqualifiers": {}, "signals": {}} | raw, [page], EMAP)
        cert = lambda q: read(disqualifiers={"already_certified": {"present": True, "quote": q}})["disqualifiers"]["already_certified"]["present"]
        self.assertTrue(cert("We are ISO 27001 certified")); self.assertFalse(cert("We are hosted on AWS")); self.assertFalse(cert("We are SOC 2 certified"))
        ex = Extractor("", "none", EMAP, enabled=False)
        self.assertIn("is SOC 2 certified", ex._evidence_prompt(Company("a.example"), [Page("u", "trust", "T", "word " * 3000 + "Acme is SOC 2 certified.")]))   # far down the page
        self.assertEqual(read(funding_stage="seed", funding_quote="We are a team of 60 people")["funding_stage"], "unknown")      # names no round
        big = lambda q: verify({"signals": {}, "disqualifiers": {"too_large": {"present": True, "quote": q}}}, [Page("u", "homepage", "A", q)], EMAP)["disqualifiers"]["too_large"]["present"]
        self.assertFalse(big("Acme raises $100M at a $1.35B valuation")); self.assertTrue(big("Acme has 4,000 employees worldwide"))
        self.assertEqual(read(employee_count=60, employee_quote="We are a team of 60 people")["employees"], 60)
        self.assertIsNone(read(employee_count=70, employee_quote="We are a team of 60 people")["employees"])

    def test_invented_quote_is_rejected(self):
        page = Page(url="u", kind="homepage", title="", text="We sell payroll software to businesses.")
        raw = {"signals": {"compliance_gap": {"present": True, "quote": "We are pursuing SOC 2 this year", "url": "u"},
                           "b2b_software": {"present": True, "quote": "payroll software to businesses", "url": "u"}}}
        ev = verify(raw, [page], EMAP)
        self.assertFalse(ev["signals"]["compliance_gap"]["present"])
        self.assertTrue(ev["signals"]["b2b_software"]["present"])
        self.assertIn("compliance_gap", ev["rejected"])

    def test_headline_parsing(self):
        got = heuristic_companies([
            {"title": "Fintech startup Acme raises $20M Series B to automate payroll", "summary": "SaaS"},
            {"title": "London-based Nimbus Labs lands $5M seed", "summary": ""},
        ])
        self.assertEqual((got[0]["name"], got[0]["funding_round"]), ("Acme", "series_b"))
        self.assertEqual((got[1]["name"], got[1]["funding_round"]), ("Nimbus Labs", "seed"))

    def test_poc_hierarchy_word_boundaries(self):
        # "Director" contains "cto" but must not count as CTO
        got = pick_poc([{"position": "Director of Marketing", "value": "a@x", "confidence": 90},
                        {"position": "CTO", "value": "b@x", "confidence": 50}], EMAP["poc_hierarchy"])
        self.assertEqual(got["email"], "b@x")

    def test_emails_found_in_mailto_and_text(self):
        p = parse_html('<a href="mailto:Sales@Acme.io?subject=hi">x</a> reach security@acme.io or logo@2x.png', "http://a", "homepage")
        self.assertEqual(p.emails, ["sales@acme.io", "security@acme.io"])

    def test_load_input_txt_and_csv(self):
        with tempfile.TemporaryDirectory() as d:
            t = Path(d) / "m.txt"
            t.write_text("https://www.acme.com/about\nbeta.io\n# comment\n")
            self.assertEqual([c.domain for c in load_input(str(t))], ["acme.com", "beta.io"])
            c = Path(d) / "m.csv"
            c.write_text("Name,Website,Funding Round\nAcme,acme.com,Series B\n")
            got = load_input(str(c))[0]
            self.assertEqual((got.name, got.domain, got.funding_round), ("Acme", "acme.com", "series_b"))


if __name__ == "__main__":
    unittest.main()


class TrialSendLockTest(unittest.TestCase):
    def test_refuses_anyone_but_the_trial_inbox(self):
        from scraper.config import Settings
        from scraper.mailer import SendError, send_trial_email
        s = Settings(gemini_api_key="", gemini_model="", hunter_api_key="", db_path=Path("x"), output_dir=Path("x"),
                     user_agent="t", request_delay=0, sender_email="sender@example.com", smtp_password="secret",
                     test_recipient="trial@example.com")
        with self.assertRaisesRegex(SendError, "Blocked"):
            send_trial_email(s, "real.lead@example.com", "hi", "Hi\n\nJane")
        s.smtp_password = ""
        from unittest import mock
        from scraper import google as gg
        with mock.patch.object(gg, "can_send", return_value=False), self.assertRaisesRegex(SendError, "password"):
            send_trial_email(s, "trial@example.com", "hi", "Hi\n\nJane")


class FeedbackLoopTest(unittest.TestCase):
    def setUp(self):
        import sqlite3
        from scraper import feedback as fb
        self.fb = fb
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self.con.executescript(fb.FEEDBACK_SCHEMA)
        self.ctx = {"company": "Acme", "role": "CTO", "signals": ["trust_page"], "funding_round": "series_a"}
        self.ai = "Hi Sam,\n\nI saw Acme has SOC 2.\n\nSprinto helps.\n\nOpen to a call?\n\n[Your name]\nGrowth Lead, Sprinto"

    def rec(self, did, body, action="approved", reason=""):
        d = {"id": did, "company_id": did, "ai_subject": "Hi", "ai_body": self.ai, "subject": "Hi", "body": body}
        return self.fb.record(self.con, draft=d, ctx=self.ctx, action=action, reason=reason,
                              api_key="", now="2026-12-20T10:00:00+05:30")

    def test_scores(self):
        # only her name added in the signature: counts as untouched
        self.assertEqual(self.rec(1, self.ai.replace("[Your name]", "Shaily"))["disagreement"], 0)
        r = self.rec(2, self.ai.replace("Sprinto helps.", "How long does audit prep take your team?"))
        self.assertEqual(r["action"], "edited")
        self.assertTrue(0 < r["disagreement"] < 100)
        self.assertEqual(self.rec(3, self.ai, "rejected", "Ask too long")["disagreement"], 100)

    def test_measure_waits_for_n_and_flags(self):
        for i in range(4):
            self.rec(i, self.ai, "rejected")
        w = self.fb.weekly_scores(self.con, min_outputs=5, flag_above=30)[0]
        self.assertIsNone(w["score"]); self.assertEqual(w["needed"], 1)
        self.rec(9, self.ai)
        w = self.fb.weekly_scores(self.con, min_outputs=5, flag_above=30)[0]
        self.assertEqual(w["score"], 80); self.assertTrue(w["flag"])

    def test_retrieve_prefers_same_role(self):
        self.rec(1, self.ai, "rejected", "Pitch comes too early")
        self.ctx = {"company": "Other", "role": "CEO / founder", "signals": [], "funding_round": None}
        self.rec(2, self.ai, "rejected", "Wrong tone")
        q = {"role": "CTO", "signals": ["trust_page"], "embedding": None,
             "context": self.fb.context_text("New", "CTO", ["trust_page"], "series_a", "")}
        got = self.fb.retrieve(self.con, q, k=1)
        self.assertEqual(got[0]["reason"], "Pitch comes too early")

    def test_rules_are_fixed(self):
        from scraper.drafts import generate
        s, b = generate("Acme", "Sam", {"trust_page": "SOC 2 Type II report"}, "series_a")
        self.assertEqual(self.fb.check_rules(s, b, "Acme"), [])
        bad = b.replace("Open to a quick 30-minute call next week?", "Sprinto will issue your SOC 2 certificate.")
        self.assertIn("must end with one short question", self.fb.check_rules(s, bad, "Acme"))
        self.assertIn("claims Sprinto issues certificates", self.fb.check_rules(s, bad, "Acme"))


class SlotFinderTest(unittest.TestCase):
    def setUp(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from scraper.config import load_evidence_map
        self.rules = load_evidence_map()["booking"]
        self.tz = ZoneInfo("Asia/Kolkata")
        self.now = datetime(2026, 12, 21, 9, 0, tzinfo=self.tz)        # Monday 9am IST
        self.dt = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=self.tz)

    def test_rules(self):
        from scraper.slots import allowed
        self.assertIsNone(allowed(self.dt(22, 15), self.rules, [], self.now))              # Tue 3pm
        self.assertEqual(allowed(self.dt(26, 15), self.rules, [], self.now), "not a weekday")   # Sat
        self.assertIn("outside", allowed(self.dt(22, 17, 45), self.rules, [], self.now))   # ends 6:15pm
        self.assertIn("outside", allowed(self.dt(22, 9, 30), self.rules, [], self.now))
        self.assertEqual(allowed(self.dt(21, 11), self.rules, [], self.now), "too soon")

    def test_never_back_to_back(self):
        from scraper.slots import allowed
        busy = [(self.dt(22, 14), self.dt(22, 15))]
        self.assertIsNotNone(allowed(self.dt(22, 15), self.rules, busy, self.now))       # right after
        self.assertIsNotNone(allowed(self.dt(22, 13, 30), self.rules, busy, self.now))   # right before
        self.assertIsNone(allowed(self.dt(22, 15, 30), self.rules, busy, self.now))

    def test_find_in_customer_window(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        from scraper.slots import find_slots
        la = ZoneInfo("America/Los_Angeles")      # "Tuesday 1-4am PST" = Tue 2:30-5:30pm IST
        w = [(datetime(2026, 12, 22, 1, 0, tzinfo=la), datetime(2026, 12, 22, 4, 0, tzinfo=la))]
        got = find_slots(self.rules, [], self.now, windows=w)
        self.assertTrue(got)
        for s in got:
            self.assertTrue(w[0][0] <= s and s + timedelta(minutes=30) <= w[0][1])
        self.assertEqual(len(find_slots(self.rules, [], self.now)), 3)


class AllowListGmailTest(unittest.TestCase):
    def _s(self, **kw):
        from scraper.config import Settings
        return Settings(gemini_api_key="", gemini_model="", hunter_api_key="", db_path=Path("x"), output_dir=Path("x"),
                        user_agent="t", request_delay=0, test_recipient="trial@example.com", **kw)

    def test_gmail_sends_only_to_the_allow_list(self):
        from unittest import mock
        from scraper import google as gg
        from scraper.mailer import SendError, send_trial_email
        sent = []
        fake = mock.Mock(); fake.send.side_effect = lambda to, *a, **k: sent.append(to) or "abc123"
        s = self._s(allowed_recipients=("friend@example.org",))
        with mock.patch.object(gg, "can_send", return_value=True), mock.patch.object(gg, "Google", return_value=fake):
            self.assertEqual(send_trial_email(s, "Friend@Example.org", "hi", "Hi\n\nJane"), "gmail:abc123")
            self.assertEqual(send_trial_email(s, "trial@example.com", "hi", "Hi\n\nJane"), "gmail:abc123")
            with self.assertRaisesRegex(SendError, "allow list"):
                send_trial_email(s, "real.lead@example.com", "hi", "Hi\n\nJane")
        self.assertEqual(sent, ["Friend@Example.org", "trial@example.com"])

    def test_empty_allow_list_blocks_everyone(self):
        from scraper.mailer import SendError, send_trial_email
        s = self._s(); s.test_recipient = ""
        with self.assertRaisesRegex(SendError, "allow list"):
            send_trial_email(s, "", "hi", "Hi\n\nJane")


class GreetingTest(unittest.TestCase):
    def test_first_name_from_email_and_greeting(self):
        from scraper.drafts import first_name, first_name_from_email, set_greeting
        self.assertEqual(first_name_from_email("rahul.sharma@x.com"), "Rahul")
        self.assertEqual(first_name_from_email("amit99@example.com"), "Amit")
        self.assertEqual(first_name_from_email("info@x.com"), "")          # shared inbox: "Hi there,"
        self.assertEqual(first_name("Neha Verma", "nv@x.com"), "Neha")      # a real name wins over the address
        self.assertEqual(set_greeting("Hi Thomas,\n\nBody", "Neha"), "Hi Neha,\n\nBody")
        self.assertEqual(set_greeting("Hello,\n\nBody", ""), "Hi there,\n\nBody")
        self.assertEqual(set_greeting("Thanks!\n\nBody", "Neha"), "Hi Neha,\n\nThanks!\n\nBody")

    def test_reads_the_greeting(self):
        from scraper.drafts import first_name, greeting_name
        for line, name in (("Hi Shaily,", "Shaily"), ("Hello Dr Rao,", "Dr Rao"), ("Hi there,", ""), ("Thanks a lot", ""), ("Hi,", "")):
            self.assertEqual(greeting_name(line + "\n\nBody"), name, line)
        self.assertEqual(first_name("Sprinto", "neha.v@x.com"), "Neha")      # our sender name is not a person

    def _send_trial(self, typed):
        """Send the trial email with this greeting; returns (email sent, the conversation it started)."""
        import os
        from unittest import mock
        from scraper import agent as ag, web
        sent = []
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.dict(os.environ, {"DB_PATH": d + "/t.db", "TEST_RECIPIENT": "neha.v@example.com"}), \
             mock.patch.object(web.gg, "status", return_value={"connected": False}), \
             mock.patch.object(ag, "Google", side_effect=ag.GoogleError("offline")), \
             mock.patch.object(web, "send_trial_email", lambda s, to, subj, body: sent.append(body) or "id"), \
             mock.patch.object(web.fb, "embed", return_value=None):
            web._NAMES.clear(); web._db().close()
            draft = web.load_drafts()[0]
            self.assertTrue(draft["body"].startswith("Hi Neha,"))
            body = draft["body"].replace("Hi Neha,", typed, 1)
            web.update_draft("save", {"id": draft["id"], "subject": "S", "body": body})
            self.assertEqual(web.load_drafts()[0]["body"], body)             # reloading the page keeps her edit
            self.assertNotIn("error", web.update_draft("send", {"id": draft["id"], "subject": "S", "body": body}))
            con = web._db(); ag.ensure_schema(con); ag.sync_conversations(con, web.Settings.from_env())
            conv = dict(con.execute("SELECT * FROM conversations").fetchone())
            goodbye = ag.goodbye_body(conv, "Shaily")
            con.close(); web._NAMES.clear()
        return sent[0], conv, goodbye

    def test_agent_never_hands_over_and_retries(self):
        import sqlite3
        from unittest import mock
        from scraper import agent as ag
        self.assertNotIn("hand_to_human", [t["name"] for t in ag.TOOLS[0]["functionDeclarations"]])
        con = sqlite3.connect(":memory:"); con.row_factory = sqlite3.Row
        ag.ensure_schema(con)
        con.execute("CREATE TABLE drafts(id INTEGER, company_id INTEGER, to_email TEXT, status TEXT, sent_at TEXT)")
        con.execute("""INSERT INTO conversations(id, draft_id, company, customer_email, customer_name, subject, created_at)
                       VALUES (1, 1, 'PostHog', 'neha@example.com', 'Neha', 'S', '2026-12-22T10:00:00+05:30')""")
        ag.set_setting(con, "signer_name", "Shaily"); ag.set_setting(con, "auto_send", "1")
        body = "Hi Neha,\n\n%s\n\nShaily\nGrowth Lead, Sprinto"
        def call(text): return {"parts": [{"functionCall": {"name": "draft_reply", "args": {"intent": "question", "body": body % text}}}]}
        s = mock.Mock(gemini_api_key="k", gemini_model="m"); sent = []
        google = mock.Mock(); google.find_replies.return_value = []
        def status(): return dict(con.execute("SELECT status, tries, retry_at FROM conversations").fetchone())
        with mock.patch.object(ag, "Google", return_value=google), mock.patch.object(ag, "crm_context", return_value={}), \
             mock.patch.object(ag, "_crm"), mock.patch.object(ag.fb, "embed", return_value=None), \
             mock.patch.object(ag.fb, "retrieve", return_value=[]), mock.patch.object(ag, "auto_send_on", return_value=True), \
             mock.patch.object(ag, "_capture", return_value={}), \
             mock.patch("scraper.mailer.send_trial_email", lambda s, to, subj, b, h=None, thread_id="": sent.append(b) or "gmail:x"), \
             mock.patch.object(ag, "gemini") as ai:
            conv = con.execute("SELECT * FROM conversations").fetchone()
            ai.side_effect = RuntimeError("busy")
            self.assertEqual(ag.run_agent(con, s, conv, "Why Sprinto?"), "retry")
            self.assertEqual((status()["status"], status()["tries"]), ("retrying", 1))
            ag.check_inbox(con, s); self.assertEqual(ai.call_count, 1)       # not due yet: it waits
            con.execute("UPDATE conversations SET retry_at='2020-01-01T00:00:00+05:30'")
            # a made-up price, then a made-up number, are refused; the honest answer goes out
            ai.side_effect = [call("It costs $5,000."), call("We have 900 integrations."), call("It connects to 300+ integrations.")]
            ag.check_inbox(con, s)
        self.assertEqual(len(sent), 1); self.assertIn("300+", sent[0])
        self.assertEqual(status(), {"status": "waiting_reply", "tries": 0, "retry_at": None})

    def test_offered_times_are_mixed(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        from scraper.config import load_evidence_map
        from scraper.slots import find_slots
        rules, tz = load_evidence_map()["booking"], ZoneInfo("Asia/Kolkata")
        at = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=tz)
        now = at(22, 18, 30)
        self.assertEqual(find_slots(rules, [], now), [at(23, 10), at(24, 15), at(25, 12)])
        got = find_slots(rules, [(at(24, 13), at(24, 18))], now)             # afternoon busy: the closest free time that day
        self.assertEqual((got[0], got[1].date()), (at(23, 10), at(24, 1).date()))
        self.assertLess(got[1] + timedelta(minutes=30), at(24, 13))
        self.assertEqual(find_slots(rules, [], now, windows=[(at(23, 16), at(23, 17))])[0], at(23, 16))   # asked-for time as before
        self.assertEqual(len(find_slots(rules, [(at(24, 0), at(31, 23)), (datetime(2026, 12, 31, tzinfo=tz), datetime(2027, 1, 20, tzinfo=tz))], now)), 3)

    def test_invites_other_times(self):
        from scraper.agent import invite_other_times
        from scraper.config import load_evidence_map
        rules = load_evidence_map()["booking"]
        line = "If none of these work, just tell me a time that suits you, weekdays 10 AM to 6 PM IST."
        for sign in ("Shaily\nGrowth Lead, Sprinto", "Best,\nShaily\nGrowth Lead, Sprinto", "Best,\n\nShaily\nGrowth Lead, Sprinto", "[Your name]\nGrowth Lead, Sprinto"):
            got = invite_other_times("Hi Neha,\n\nWed 10 AM IST?\n\n" + sign, rules)
            self.assertEqual(got, f"Hi Neha,\n\nWed 10 AM IST?\n\n{line}\n\n{sign}")
            self.assertEqual(invite_other_times(got, rules), got)            # never twice

    def test_numbers_must_come_from_the_facts(self):
        from scraper.agent import invented_claims
        from scraper.config import load_facts
        facts = load_facts()
        for ok in ("Most teams are ready in 2-4 weeks.", "4,000+ companies use it.", "A 30-minute call on 29 December at 3:30 PM?"):
            self.assertEqual(invented_claims(ok, facts), [], ok)
        for bad in ("Ready in 9 days.", "It saves 97% of the time.", "That is ₹50,000.", "About 5000 USD.", "Ready in 2 to 9 weeks."):
            self.assertTrue(invented_claims(bad, facts), bad)

    def test_reply_goes_to_the_right_conversation_and_thread(self):
        import sqlite3
        from unittest import mock
        from scraper import agent as ag
        def conv(i, thread, status="waiting_reply", hour=10):
            con.execute("""INSERT INTO conversations(id, draft_id, company_id, company, customer_email, customer_name, subject,
                             status, created_at, updated_at, thread_id) VALUES (?,?,0,'PostHog','neha@example.com','Neha',
                             'Staying audit-ready',?,?,'',?)""", (i, i, status, f"2026-12-22T{hour}:00:00+05:30", thread))
        def mail(i, thread, date="2026-12-22T15:00:00+05:30", who="neha@example.com"):
            return {"gmail_id": i, "thread_id": thread, "from": who, "from_name": "Neha", "subject": "Re: Staying audit-ready",
                    "message_id": f"<{i}>", "date": date, "text": "Not interested"}
        con = sqlite3.connect(":memory:"); con.row_factory = sqlite3.Row
        ag.ensure_schema(con)
        conv(1, "t1", hour=10); conv(2, "t2", hour=12); conv(3, "t3", "deleted", hour=13)
        rows = con.execute("SELECT * FROM conversations").fetchall()
        def to(*a, **k):
            c = ag.conversation_for(rows, mail(*a, **k)); return c and c["id"]
        self.assertEqual(to("a", "t1"), 1)                                   # same thread, even if older
        self.assertEqual(to("b", "t2"), 2)
        self.assertIsNone(to("c", "t3"))                                     # deleted: stays deleted
        self.assertEqual(to("d", "new"), 2)                                  # thread lost: the newest one
        self.assertEqual(to("e", "new", date="2026-12-22T11:00:00+05:30"), 1)  # written before no. 2 began
        self.assertIsNone(to("f", "t1", who="stranger@example.com"))
        # the whole way: reply comes in, one thank-you goes out, in the same Gmail thread
        con.execute("CREATE TABLE drafts(id INTEGER, company_id INTEGER, to_email TEXT, status TEXT, sent_at TEXT)")
        ag.set_setting(con, "signer_name", "Shaily")
        sent = []
        def send(s, to_, subject, body, headers=None, thread_id=""):
            sent.append((to_, headers["In-Reply-To"], thread_id)); return "gmail:out1"
        def decide(con_, s, c, text):
            ag._send_goodbye(con_, s, c)
        google = mock.Mock(); google.find_replies.return_value = [mail("m9", "t2")]
        with mock.patch.object(ag, "Google", return_value=google), mock.patch.object(ag, "run_agent", decide), \
             mock.patch.object(ag, "_crm"), mock.patch("scraper.mailer.send_trial_email", send):
            self.assertEqual(ag.check_inbox(con, None)["new_replies"], 1)
            self.assertEqual(ag.check_inbox(con, None)["new_replies"], 0)    # never answered twice
        self.assertEqual(sent, [("neha@example.com", "<m9>", "t2")])
        self.assertEqual([r[0] for r in con.execute("SELECT status FROM conversations ORDER BY id")], ["waiting_reply", "closed", "deleted"])

    def test_unsent_drafts_are_not_replies(self):
        import base64
        from scraper import google as gg
        def msg(i, text, labels):
            head = {"From": "Neha <neha@example.com>", "Subject": "Re: Draft test", "Date": "Tue, 22 Dec 2026 18:39:00 +0530", "Message-ID": f"<{i}>"}
            return {"id": i, "threadId": "t1", "labelIds": labels, "payload": {"mimeType": "text/plain",
                    "headers": [{"name": k, "value": v} for k, v in head.items()],
                    "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()}}}
        box = {"d1": msg("d1", "We are already us", ["DRAFT"]), "d2": msg("d2", "We are already using a", ["DRAFT"]),
               "s1": msg("s1", "We are already using a tool.", ["SENT", "INBOX"])}
        queries = []
        def get(url, **p):
            if url.endswith("/messages"):
                queries.append(p.get("q", ""))
                return {"messages": [{"id": i} for i in box]}        # even if Gmail's search lists the drafts
            return box[url.rsplit("/", 1)[1]]
        g = gg.Google.__new__(gg.Google); g._recent = None; g._get = get
        self.assertEqual([(m["gmail_id"], m["text"]) for m in g.find_replies("Draft test")], [("s1", "We are already using a tool.")])
        self.assertIn("-in:drafts", queries[0])

    def test_gmail_send_joins_the_thread(self):
        from scraper import google as gg
        g = gg.Google.__new__(gg.Google); calls = []
        g.account_email = lambda: "me@example.com"
        def post(url, body, **k):
            calls.append(body.get("threadId"))
            if body.get("threadId") == "gone": raise gg.GoogleError("Google said 404: not found")
            if body.get("threadId") == "busy": raise gg.GoogleError("Google said 500: error")
            return {"id": "x", "threadId": body.get("threadId", "fresh")}
        g._post = post
        g.send("a@example.com", "Re: S", "Body", thread_id="t1"); self.assertEqual(gg.THREADS["x"], "t1")
        g.send("a@example.com", "Re: S", "Body", thread_id="gone"); self.assertEqual(calls, ["t1", "gone", None])
        with self.assertRaises(gg.GoogleError):                              # unclear failure: never risk sending twice
            g.send("a@example.com", "Re: S", "Body", thread_id="busy")

    def test_her_greeting_is_what_gets_sent(self):
        body, conv, goodbye = self._send_trial("Hi Shaily,")
        self.assertTrue(body.startswith("Hi Shaily,"))
        self.assertEqual((conv["customer_name"], conv["name_by_user"]), ("Shaily", 1))
        self.assertTrue(goodbye.startswith("Hi Shaily,"))                    # later replies use it too
        _, _, goodbye = self._send_trial("Hi,")                              # name removed: no name later either
        self.assertTrue(goodbye.startswith("Hi there,"))
        body, conv, _ = self._send_trial("Hi Neha,")                         # untouched: works as before
        self.assertTrue(body.startswith("Hi Neha,"))
        self.assertEqual(conv["name_by_user"], 0)
