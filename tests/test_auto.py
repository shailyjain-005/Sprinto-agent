"""The agent finds leads by itself. No internet: news, websites, AI and Hunter are stand-ins."""
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from scraper import agent as ag, auto
from scraper.config import load_evidence_map
from scraper.db import DB, connect
from scraper.models import Company, Decision, Page, Result

EMAP = load_evidence_map()
EMAP["auto_leads"].update(ready=2, together=2, ai_busy_waits=[0, 0])
CFG = EMAP["auto_leads"]
FIT = "Fit (score 85/50): b2b software; series a; no SOC 2 or ISO 27001 certificate found"


def result(domain, status="fit", reason=FIT, name=""):
    return Result(company=Company(domain=domain, name=name or domain.split(".")[0], url=f"https://{domain}"),
                  decision=Decision(status, 85, reason), pages=[Page("u", "homepage", "T", "x")])


class Auto(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = Path(self.dir.name) / "t.db"
        self.db, self.con = DB(path), connect(path)
        self.s = mock.Mock(user_agent="t", gemini_api_key="", gemini_model="m", db_path=path)
        nap = mock.patch.object(auto.time, "sleep"); nap.start(); self.addCleanup(nap.stop)
        self.con.row_factory = sqlite3.Row
        ag.ensure_schema(self.con)

    def tearDown(self):
        self.con.close(); self.db.conn.close(); self.dir.cleanup()

    def add(self, domain, reason=FIT, contact=True):
        r = result(domain, reason=reason)
        r.contact = {"name": "Asha", "title": "CTO", "email": f"cto@{domain}"} if contact else None
        return self.db.save_result(self.db.start_run("t"), r)

    def scout(self, looks):
        with mock.patch.object(auto, "news_companies", lambda *a: [{"name": n} for n in looks]), \
             mock.patch.object(auto, "quick_look", lambda c, s, e: looks[c["name"]]):
            return auto.scout(self.con, self.db, self.s, EMAP)

    def search(self, looks, full, **kw):
        """looks: quick look per name; full: function(company, ai) -> Result. Returns the companies the AI read."""
        read = []
        def judge(company, pages, ai, emap):
            read.append(company.domain)
            res = full(company, ai)
            res.evidence = {"mode": "gemini"} if not res.evidence else res.evidence
            return res
        def contact(res, hunter, emap):
            res.contact = {"name": "Asha", "title": "CTO", "email": f"cto@{res.company.domain}"}
        with mock.patch.object(auto, "news_companies", lambda *a: [{"name": n} for n in looks]), \
             mock.patch.object(auto, "quick_look", lambda c, s, e: looks[c["name"]]), mock.patch.object(auto, "judge_pages", judge), \
             mock.patch.object(auto, "process_company", lambda c, f, ai, e, r=None: judge(c, [], ai, e)), mock.patch.object(auto, "find_contact", contact):
            self.ready = auto.search(self.con, self.db, self.s, EMAP, None, extractor=lambda: mock.Mock(used_backup=False), **kw)
        return read

    def test_when_it_searches(self):
        now = ag._now()
        self.assertEqual(auto.why_not(self.con, CFG, now), "")
        ag.set_setting(self.con, "auto_leads", "0")
        self.assertIn("off", auto.why_not(self.con, CFG, now))
        ag.set_setting(self.con, "auto_leads", "1")
        ag.set_setting(self.con, "auto_leads_at", now.isoformat())
        self.assertIn("Next search", auto.why_not(self.con, CFG, now + timedelta(hours=1)))
        self.assertEqual(auto.why_not(self.con, CFG, now + timedelta(hours=7)), "")
        ag.event(self.con, 1, "reply_in", "hello")
        self.assertIn("customers come first", auto.why_not(self.con, CFG, now + timedelta(minutes=5)))
        self.add("a.example"); self.add("b.example")
        self.assertIn("Enough", auto.why_not(self.con, CFG, now + timedelta(hours=7)))

    def test_only_unused_leads_with_a_contact_count(self):
        self.add("a.example")
        self.add("old.example", reason="Fit (score 80/50): b2b software")      # judged by older rules
        self.add("nobody.example", contact=False)
        used = self.add("used.example")
        self.con.execute("INSERT INTO drafts(company_id, to_email, subject, body, status, created_at, updated_at) VALUES (?,?,?,?,'sent','x','x')", (used, "e", "s", "b"))
        self.con.commit()
        self.assertEqual(auto.ready(self.con), 1)

    def test_search_checks_best_first_and_stops_when_enough(self):
        looks = {n: (score, result(f"{n}.example")) for n, score in (("low", 30), ("best", 90), ("good", 60), ("weak", 10))}
        looks["cert"] = (50, result("cert.example", "drop", "Not a fit: already certified"))
        looks["unsure"] = (50, result("unsure.example", "drop", "Not a fit: too large"))      # keywords are not enough to say so
        looks["none"] = None
        read = self.search(looks, lambda c, ai: result(c.domain))
        self.assertEqual((sorted(read), self.ready), (["best.example", "good.example"], 2))
        self.assertEqual([i["company"]["domain"] for i in auto.load_pool(self.s)], ["unsure.example", "low.example"])        # kept for the next search
        self.assertEqual(self.con.execute("SELECT status FROM companies WHERE domain='cert.example'").fetchone()[0], "drop")
        self.assertIsNone(self.con.execute("SELECT 1 FROM companies WHERE domain='unsure.example'").fetchone())

    def test_scout_reads_every_company_once(self):
        self.assertEqual(self.scout({"x": None, "y": (10, result("y.example", "flag", "nothing yet")), "z": (70, result("z.example"))}), 1)
        seen = []
        class Look(dict):
            def __getitem__(self, k): seen.append(k); return None
        self.scout(Look(x=0, y=0, z=0, new=0))
        self.assertEqual(seen, ["new"])
        self.assertFalse(auto.scout_due(self.con, self.s, CFG))
        ag.set_setting(self.con, "auto_scout_at", (ag._now() - timedelta(hours=4)).isoformat())
        self.assertTrue(auto.scout_due(self.con, self.s, CFG))

    def test_a_filled_pool_needs_no_reading(self):
        self.scout({n: (70, result(f"{n}.example")) for n in "abc"})
        with mock.patch.object(auto, "scout", side_effect=AssertionError("read the news again")):
            read = self.search({}, lambda c, ai: result(c.domain))
        self.assertEqual((len(read), self.ready, len(auto.load_pool(self.s))), (2, 2, 1))

    def test_the_button_stops_at_the_first_good_group(self):
        self.scout({n: (70, result(f"{n}.example")) for n in "abcdef"})
        fits = lambda c, ai: result(c.domain) if c.domain == "c.example" else result(c.domain, "flag", "x")
        self.assertEqual(len(self.search({}, fits, target=9, quick=True)), 4)          # nothing in the first two, one in the next two

    def test_old_fits_are_judged_again_first(self):
        self.add("old.example", reason="Fit (score 80/50): b2b software")
        read = self.search({}, lambda c, ai: result(c.domain, "drop", "Not a fit: already certified"))
        self.assertEqual(read, ["old.example"])
        self.assertEqual(self.con.execute("SELECT status FROM companies").fetchone()[0], "drop")

    def test_stops_without_ai_and_tries_again_after_an_hour(self):
        def no_ai(company, ai):
            res = result(company.domain); res.evidence = {"mode": "keywords"}
            return res
        read = self.search({"a": (90, result("a.example"))}, no_ai)
        self.assertEqual((read, self.ready), (["a.example"] * 3, 0))                                     # nothing saved on keywords alone
        self.assertEqual(len(auto.load_pool(self.s)), 1)
        self.assertTrue(auto.why_not(self.con, CFG, ag._now()))
        self.assertEqual(auto.why_not(self.con, CFG, ag._now() + timedelta(minutes=61)), "")

    def test_a_short_ai_outage_does_not_end_the_search(self):
        tries = []
        def busy_once(company, ai):
            tries.append(1)
            res = result(company.domain); res.evidence = {"mode": "keywords" if len(tries) == 1 else "gemini"}
            return res
        self.assertEqual(len(self.search({"a": (90, result("a.example")), "b": (80, result("b.example"))}, busy_once)), 3)
        self.assertEqual(self.ready, 2)

    def test_keeps_ai_for_customers(self):
        with mock.patch.dict(CFG, ai_calls_per_day=2):
            looks = {n: (90, result(f"{n}.example")) for n in "abcd"}
            self.assertEqual(len(self.search(looks, lambda c, ai: result(c.domain, "flag", "x"))), 2)
            self.assertIn("enough for today", auto.why_not(self.con, CFG, ag._now() + timedelta(hours=9)))
            with mock.patch.object(auto, "_ai_day", lambda: "2030-01-01"):
                self.assertEqual(auto.ai_calls(self.con), 0)          # a new day

    def test_backup_ai_only_up_to_its_share(self):
        allowed = []
        def uses_backup(company, ai):
            allowed.append(ai.use_backup)
            ai.used_backup = ai.use_backup
            return result(company.domain, "flag", "x")
        with mock.patch.dict(CFG, backup_ai_calls_per_day=3):
            self.search({n: (90, result(f"{n}.example")) for n in "abcdef"}, uses_backup)
        self.assertEqual((allowed.count(True), auto.ai_calls(self.con, "auto_backup_calls")), (3, 3))
        from scraper import ai as aimod
        ex, asked = aimod.Extractor("k", "main", EMAP), []
        ex.use_backup = False
        def post(url, **kw):
            asked.append(url)
            return mock.Mock(status_code=429, raise_for_status=mock.Mock(side_effect=RuntimeError))
        with mock.patch.object(aimod.requests, "post", post), self.assertRaises(RuntimeError):
            ex._gemini("x")
        self.assertTrue(all("/main:" in u for u in asked))

    def test_stops_when_a_customer_writes(self):
        def customer(company, ai):
            con = connect(self.s.db_path)
            with mock.patch.object(ag, "_now", lambda n=ag._now(): n + timedelta(seconds=5)):
                ag.event(con, 1, "reply_in", "hi")
            con.close()
            return result(company.domain, "flag", "x")
        with mock.patch.dict(CFG, together=1):
            self.assertEqual(self.search({"a": (90, result("a.example")), "b": (80, result("b.example"))}, customer), ["a.example"])

    def test_same_name_other_company(self):
        head = "Linq raises $20M Series A to bring AI assistants into text messaging"
        self.assertFalse(auto.same_company("Linq", head, "School nutrition and finance for districts"))
        self.assertTrue(auto.same_company("Linq", head, "The messaging API for assistants that live in your text threads"))
        self.assertTrue(auto.same_company("Linq", head, "We just closed our Series A"))


if __name__ == "__main__":
    unittest.main()
