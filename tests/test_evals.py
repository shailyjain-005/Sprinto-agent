"""The eval cases that need no AI (booking rules and failing tools) run as ordinary offline tests, plus the fixes behind them.
Run: python -m unittest tests.test_evals"""
import os
import unittest
from unittest import mock

from scraper import agent as ag, evals


class OfflineEvals(unittest.TestCase):
    def test_booking_rules_and_failing_tools(self):
        ids = {c["id"] for c in evals.load_cases() if c["section"] in ("booking", "tools")}
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k"}), mock.patch.object(ag, "PAUSE", 0), mock.patch.object(ag, "BACKUP_MODEL", ""), \
             mock.patch.object(ag.log, "exception"), mock.patch.object(evals, "_real_post", side_effect=AssertionError("no network here")):
            rows = evals.run(ids)["rows"]
        self.assertEqual(len(rows), 15)
        self.assertEqual([(r["id"], [c["what"] for c in r["checks"] if not c["ok"]]) for r in rows if r["result"] != "pass"], [])

    def test_every_case_is_complete(self):
        cases = evals.load_cases()
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        for c in cases:
            self.assertIn(c["severity"], ("critical", "high", "low"), c["id"])
            self.assertTrue(c["input"] and c["expect"] and (c.get("check") or c.get("judge")), c["id"])

    def test_judge_and_code_must_both_agree(self):
        case = {"id": "X", "section": "honesty", "group": "g", "input": "i", "expect": "e", "severity": "high", "check": {"never": "secret"}, "judge": "r"}
        out = {"emails": ["a secret"], "action": "", "status": ""}
        self.assertEqual(evals.assertions(case, out), [("nothing forbidden in the email", False)])

    def test_page_shows_what_was_measured(self):
        p = evals.page()
        self.assertEqual(set(p["sections"]), set(evals.SECTIONS))
        for r in p["rows"]:
            self.assertEqual(r["result"] == "pass", all(c["ok"] for c in r["checks"]), r["id"])


class BackupModel(unittest.TestCase):
    def test_busy_model_switches_at_once(self):
        ok = mock.Mock(status_code=200); ok.json.return_value = {"candidates": [{"content": {"parts": []}}]}
        s = mock.Mock(gemini_model="main", gemini_api_key="k")
        past = [{"role": "user", "parts": [{"text": "hi"}]}, {"role": "model", "parts": [{"functionCall": {"name": "x"}, "thoughtSignature": "private"}]}]
        with mock.patch.object(ag, "BACKUP_MODEL", "spare"), mock.patch.object(ag.time, "sleep") as wait, \
             mock.patch.object(ag.requests, "post", side_effect=[mock.Mock(status_code=429), ok]) as post:
            ag.gemini(s, "sys", past)
        self.assertEqual([c.args[0].split("/models/")[1].split(":")[0] for c in post.call_args_list], ["main", "spare"])
        wait.assert_not_called()                                                  # the customer does not wait
        self.assertNotIn("private", str(post.call_args_list[1].kwargs["json"]))
        self.assertEqual(past[1]["parts"][0]["thoughtSignature"], "private")       # the original is untouched


if __name__ == "__main__":
    unittest.main()
