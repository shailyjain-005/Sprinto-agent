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
EMAP["auto_leads"].update(seconds_between_ai=0, ready=2, ai_busy_waits=[0, 0])
CFG = EMAP["auto_leads"]
FIT = "Fit (score 85/50): b2b software; series a; no SOC 2 or ISO 27001 certificate found"


class Settings:
    user_agent, gemini_api_key, gemini_model = "t", "", "m"


def result(domain, status="fit", reason=FIT, name=""):
    return Result(company=Company(domain=domain, name=name or domain.split(".")[0], url=f"https://{domain}"),
                  decision=Decision(status, 85, reason), pages=[Page("u", "homepage", "T", "x")])


class Auto(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = Path(self.dir.name) / "t.db"
        self.db, self.con = DB(path), connect(path)
        self.con.row_factory = sqlite3.Row
        ag.ensure_schema(self.con)

    def tearDown(self):
        self.con.close(); self.db.conn.close(); self.dir.cleanup()

    def add(self, domain, reason=FIT, contact=True):
        r = result(domain, reason=reason)
        r.contact = {"name": "Asha", "title": "CTO", "email": f"cto@{domain}"} if contact else None
        return self.db.save_result(self.db.start_run("t"), r)

    def search(self, looks, full, **kw):
        """looks: quick look per name; full: function(company, ai) -> Result. Returns the companies the AI read."""
        read = []
        def process(company, fetcher, ai, emap, find_round=None):
            read.append(company.domain)
            return full(company, ai)
        def contact(res, hunter, emap):
            res.contact = {"name": "Asha", "title": "CTO", "email": f"cto@{res.company.domain}"}
        with mock.patch.object(auto, "news_companies", lambda *a: [{"name": n} for n in looks]), \
             mock.patch.object(auto, "quick_look", lambda c, s, e: looks[c["name"]]), \
             mock.patch.object(auto, "process_company", process), mock.patch.object(auto, "find_contact", contact):
            self.ready = auto.search(self.con, self.db, Settings, EMAP, None, **kw)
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
        self.assertEqual((read, self.ready), (["best.example", "good.example"], 2))
        self.assertEqual(self.con.execute("SELECT status FROM companies WHERE domain='cert.example'").fetchone()[0], "drop")
        self.assertIsNone(self.con.execute("SELECT 1 FROM companies WHERE domain='unsure.example'").fetchone())

    def test_moves_on_to_the_next_companies(self):
        with mock.patch.dict(CFG, batch=2):
            looks = {"x": None, "y": (10, result("y.example", "flag", "nothing yet")), "z": (70, result("z.example")), "w": (70, result("w.example"))}
            self.assertEqual(self.search(looks, lambda c, ai: result(c.domain, "flag", "unsure")), ["z.example", "w.example"])
        seen = []
        class Look(dict):
            def __getitem__(self, k): seen.append(k); return None
        self.search(Look(x=0, y=0, new=0), lambda c, ai: None)
        self.assertEqual(seen, ["new"])                          # x and y are not read a second time

    def test_old_fits_are_judged_again_first(self):
        self.add("old.example", reason="Fit (score 80/50): b2b software")
        read = self.search({}, lambda c, ai: result(c.domain, "drop", "Not a fit: already certified"))
        self.assertEqual(read, ["old.example"])
        self.assertEqual(self.con.execute("SELECT status FROM companies").fetchone()[0], "drop")

    def test_stops_without_ai_and_tries_again_after_an_hour(self):
        def no_ai(company, ai):
            ai.failed = True
            return result(company.domain)
        read = self.search({"a": (90, result("a.example")), "b": (80, result("b.example"))}, no_ai)
        self.assertEqual((read, self.ready), (["a.example"] * 3, 0))                                     # nothing saved on keywords alone
        self.assertTrue(auto.why_not(self.con, CFG, ag._now()))
        self.assertEqual(auto.why_not(self.con, CFG, ag._now() + timedelta(minutes=61)), "")

    def test_keeps_ai_for_customers(self):
        with mock.patch.dict(CFG, ai_calls_per_day=2):
            def reads(company, ai):
                ai.inner = mock.Mock(extract=lambda c, p: {"mode": "gemini"})
                ai.extract(company, [])
                return result(company.domain, "flag", "x")
            looks = {n: (90, result(f"{n}.example")) for n in "abcd"}
            self.assertEqual(len(self.search(looks, reads)), 2)
            self.assertIn("enough for today", auto.why_not(self.con, CFG, ag._now() + timedelta(hours=9)))
            with mock.patch.object(auto, "_ai_day", lambda: "2030-01-01"):
                self.assertEqual(auto.ai_calls(self.con), 0)          # a new day
        from scraper import ai as aimod
        ex = aimod.Extractor("k", "main", EMAP)
        paced, asked = auto.Paced(ex, 0, self.con, backup_limit=1), []
        def post(url, **kw):
            asked.append(url)
            return mock.Mock(status_code=429, raise_for_status=mock.Mock(side_effect=RuntimeError))
        with mock.patch.object(aimod.requests, "post", post), mock.patch.object(aimod.time, "sleep"):
            paced.extract(Company("a.example"), [Page("u", "homepage", "T", "x")])
            self.assertTrue(any("/main:" not in u for u in asked))             # its small share of the backup
            self.assertEqual(auto.ai_calls(self.con, "auto_backup_calls"), 1)
            asked.clear()
            paced.extract(Company("a.example"), [Page("u", "homepage", "T", "x")])
        self.assertTrue(asked and all("/main:" in u for u in asked))           # share used up: the backup is left for customers

    def test_a_short_ai_outage_does_not_end_the_search(self):
        tries = []
        def busy_once(company, ai):
            tries.append(1)
            ai.failed = len(tries) == 1
            return result(company.domain)
        self.assertEqual(self.search({"a": (90, result("a.example")), "b": (80, result("b.example"))}, busy_once), ["a.example", "a.example", "b.example"])
        self.assertEqual(self.ready, 2)

    def test_stops_when_a_customer_writes(self):
        def customer(company, ai):
            with mock.patch.object(ag, "_now", lambda n=ag._now(): n + timedelta(seconds=5)):
                ag.event(self.con, 1, "reply_in", "hi")
            return result(company.domain, "flag", "x")
        self.assertEqual(self.search({"a": (90, result("a.example")), "b": (80, result("b.example"))}, customer), ["a.example"])

    def test_same_name_other_company(self):
        head = "Linq raises $20M Series A to bring AI assistants into text messaging"
        self.assertFalse(auto.same_company("Linq", head, "School nutrition and finance for districts"))
        self.assertTrue(auto.same_company("Linq", head, "The messaging API for assistants that live in your text threads"))
        self.assertTrue(auto.same_company("Linq", head, "We just closed our Series A"))


if __name__ == "__main__":
    unittest.main()
