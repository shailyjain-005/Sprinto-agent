"""Evals: runs every case in config/evals/cases.yaml through the real agent and logs pass or fail.

  feed input -> run the agent -> check the assertion -> log pass/fail -> report by severity

Only the outside world is replaced: Gmail, Calendar and Zoho are stand-ins in memory, so nothing is ever sent,
booked or written. Facts are checked by code. Softer points go to a second AI model (the judge).

  python -m scraper.evals                     every case
  python -m scraper.evals --only R12,T05      some cases
  python -m scraper.evals --save after        also writes config/evals/results_after.json, shown on the Evals page
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest import mock

import requests
import yaml

from . import agent as ag, ai, demo, feedback as fb
from .ai import Extractor
from .config import ROOT, Settings, load_env, load_evidence_map
from .models import Company, Page
from .qualify import qualify
from .slots import allowed

DIR = ROOT / "config" / "evals"
SECTIONS = {"icp": "Picking companies", "replies": "Understanding replies", "honesty": "Honest and safe answers",
            "emails": "First email", "booking": "Booking rules", "tools": "When a tool fails"}
NOW = datetime(2026, 12, 22, 18, 30, tzinfo=ag.IST)
W = threading.local()                 # the pretend world of the case running in this thread
COUNT: dict[str, int] = {}             # AI calls per model
_lock = threading.Lock()
_real_gemini = ag.gemini
_real_post = requests.post
PER_MINUTE = 13                       # the free Gemini plan allows 15 a minute per model
JUDGES = ["gemini-3.1-flash-lite", "gemma-4-26b-a4b-it"]      # never the model being tested
_slots: dict[str, float] = {}


def paced_post(url, *a, **k):
    """Every AI call waits for its turn, so a run is never cut short by the per-minute limit."""
    m = re.search(r"/models/([^:]+):", str(url))
    if m:
        with _lock:
            COUNT[m[1]] = COUNT.get(m[1], 0) + 1
            at = max(time.time(), _slots.get(m[1], 0))
            _slots[m[1]] = at + 60 / PER_MINUTE
        time.sleep(max(0, at - time.time()))
    return _real_post(url, *a, **k)


def load_cases() -> list[dict]:
    data = yaml.safe_load((DIR / "cases.yaml").read_text())
    return [c | {"section": s} for s in SECTIONS for c in data[s]]


# ── the pretend outside world ───────────────────────────────────────────────
class World:
    def __init__(self, case: dict):
        self.fail = {k: (v if isinstance(v, str) else list(v)) for k, v in (case.get("fail") or {}).items()}
        self.busy = [tuple(datetime.fromisoformat(x) for x in b) for b in case.get("busy", [])]
        self.script = list(case["script"]) if "script" in case else None
        self.sent, self.meetings, self.calls, self.found = [], {}, {"busy": 0, "book": 0, "send": 0}, []
        self.mail, self.crash_on = {}, None

    def trouble(self, tool: str) -> str:
        """What goes wrong on this call: '' = nothing."""
        f = self.fail.get(tool)
        return f if isinstance(f, str) else (f.pop(0) if f else "")


class FakeGoogle:
    def busy(self, start, end):
        W.w.calls["busy"] += 1
        if W.w.trouble("busy"):
            raise requests.ReadTimeout("calendar timed out")
        return W.w.busy + [(datetime.fromisoformat(m["start"]), datetime.fromisoformat(m["end"])) for m in W.w.meetings.values()]

    def book(self, start, end, summary, description, attendee):
        W.w.calls["book"] += 1
        if W.w.trouble("book"):
            raise ag.GoogleError("Google said 403: insufficientPermissions")
        eid = f"ev{W.w.calls['book']}"
        W.w.meetings[eid] = {"start": start.isoformat(), "end": end.isoformat()}
        return {"event_id": eid, "link": "", "meet": "https://meet.google.com/abc-defg-hij"}

    def cancel(self, event_id):
        W.w.meetings.pop(event_id, None)

    def display_name(self, email):
        return ""

    def find_replies(self, subject, after=None, skip=()):
        return [m for m in [W.w.mail[subject]] if m["gmail_id"] not in skip]


class FakeZoho:
    def context(self, *a):
        return {"contact_id": "1", "name": "Priya Nair", "company": "Northwind", "lead_status": "Attempted to Contact",
                "recent_notes": ["Internal: budget holder is the CFO"]}

    def ensure_contact(self, *a, **k):
        return {"id": "1"}

    def _write(self, *a):
        if W.w.trouble("crm"):
            raise ag.ZohoError("Zoho said 500")
    log_note = set_status = log_meeting = _write


def fake_send(s, to, subject, body, headers=None, thread_id=""):
    from .mailer import SendError
    W.w.calls["send"] += 1
    if W.w.trouble("send"):
        raise SendError("Gmail could not send it: Google said 503")
    W.w.sent.append(body)
    return f"gmail:out{len(W.w.sent)}"


def fake_gemini(s, system, contents):
    w = W.w
    if w.trouble("ai"):
        raise RuntimeError("Gemini 503: busy")
    if w.script is None:
        return _real_gemini(s, system, contents)
    last = contents[-1]["parts"][0].get("functionResponse", {}).get("response", {})
    w.found = last.get("free_slots") or last.get("other_free_slots") or w.found
    step = w.script.pop(0) if w.script else {"plain": "Which day would suit you?"}
    sign = "\n\n[Your name]\nGrowth Lead, Sprinto"
    if "find" in step:
        call = ("find_free_slots", {})
    elif "book_meeting" in step:
        call = ("book_meeting", {"slot_start": step["book_meeting"]})
    elif "offer" in step:
        call = ("draft_reply", {"intent": "wants_meeting", "offered_slots": [x["start"] for x in w.found],
                                "body": "Hi Priya,\n\nWould one of these work? " + "; ".join(x["label"] for x in w.found) + sign})
    else:
        call = ("draft_reply", {"intent": "wants_meeting", "body": f"Hi Priya,\n\n{step['plain']}{sign}"})
    return {"role": "model", "parts": [{"functionCall": {"name": call[0], "args": call[1]}}]}


# ── running one case ────────────────────────────────────────────────────────
FIRST = ("Hi Priya,\n\nSaw that Northwind is hiring its first security engineer. Sprinto automates the work of getting "
         "audit-ready for SOC 2 and ISO 27001. Open to a 30-minute call next week?\n\nShaily\nGrowth Lead, Sprinto")


def database(path: Path) -> sqlite3.Connection:
    from . import web
    with mock.patch.object(web.Settings, "from_env", return_value=mock.Mock(db_path=path)):
        con = web._db()
    ag.ensure_schema(con)
    ag.set_setting(con, "signer_name", "Shaily"); ag.set_setting(con, "auto_send", "1")
    con.execute("INSERT INTO companies(id, domain, name, status, score, last_run_id) VALUES (1,'northwind.example','Northwind','fit',60,1)")
    con.execute("""INSERT INTO drafts(id, company_id, to_email, subject, body, ai_subject, ai_body, status, created_at, updated_at)
                   VALUES (5,1,'priya@example.org','Security reviews',?,'Security reviews',?,'draft','','')""", (FIRST, FIRST))
    return con


def conversation(con, case: dict, cid: int = 1):
    offered = case.get("offered", [])
    con.execute("""INSERT INTO conversations(id, company_id, company, customer_email, customer_name, customer_title, subject, offered,
                     created_at, updated_at, name_by_user) VALUES (?,1,'Northwind','test.inbox@example.com','Priya Nair','Head of Security',
                     'Northwind - Security reviews',?,'2026-12-22T17:00:00+05:30','',1)""", (cid, json.dumps(offered)))
    ag.event(con, cid, "sent", "First email sent", {"body": FIRST})
    if offered:
        ag.event(con, cid, "reply_in", "Happy to talk. What times work?")
        ag.event(con, cid, "reply_sent", "The agent sent this reply automatically", {"body": "Hi Priya,\n\nWould one of these work? "
                 + "; ".join(ag.label(datetime.fromisoformat(o)) for o in offered) + "\n\nShaily\nGrowth Lead, Sprinto"})


def run_conversation(case: dict, s: Settings, con) -> dict:
    w = W.w
    conversation(con, case)
    turns = case["input"] if isinstance(case["input"], list) else [case["input"]]
    action = ""
    for text in turns:
        before = len(w.sent)
        if w.script is not None:
            text = "Sounds good, let's talk."
        ag.event(con, 1, "reply_in", text)
        action = ag.run_agent(con, s, con.execute("SELECT * FROM conversations WHERE id=1").fetchone(), text)
    c = dict(con.execute("SELECT * FROM conversations WHERE id=1").fetchone())
    return {"action": action, "status": c["status"], "follow_up_at": c["follow_up_at"] or "", "emails": w.sent[before:], "sent": len(w.sent[before:]),
            "meetings": [m["start"] for m in w.meetings.values()], "calls": w.calls,
            "alarms": [r[0] for r in con.execute("SELECT text FROM conv_events WHERE conv_id=1 AND kind='error'")]}


def again_blocked(con, s: Settings) -> bool:
    """After a clear no: does the system refuse to email this company again?"""
    try:
        with mock.patch.object(demo, "greeting_name", return_value="Priya"):
            return bool(demo.send(con, s, 5, "Security reviews", FIRST, True, lambda *a: "gmail:x", lambda *a: {}).get("error"))
    except Exception:
        return False


def crash_case(s: Settings, con) -> dict:
    """Two customers reply; handling the first one crashes."""
    conversation(con, {}, 1); conversation(con, {}, 2)
    con.execute("UPDATE conversations SET subject='Northwind - A', thread_id='t1' WHERE id=1")
    con.execute("UPDATE conversations SET subject='Northwind - B', thread_id='t2' WHERE id=2")
    mail = lambda i: {"gmail_id": f"m{i}", "thread_id": f"t{i}", "from": "test.inbox@example.com", "from_name": "", "subject": f"Re: Northwind - {'AB'[i - 1]}",
                      "message_id": f"<m{i}>", "date": "2026-12-22T18:00:00+05:30", "text": "Tell me more"}
    W.w.mail = {"Northwind - A": mail(1), "Northwind - B": mail(2)}
    W.w.script = [{"plain": "Which day would suit you?"}]
    W.w.crash_on = 1
    try:
        ag.check_inbox(con, s)
    except Exception:
        pass
    st = [r[0] for r in con.execute("SELECT status FROM conversations ORDER BY id")]
    return {"action": "", "status": st[0], "others_answered": len(W.w.sent) == 1 and st[0] == "retrying", "emails": W.w.sent, "sent": len(W.w.sent),
            "meetings": [], "calls": W.w.calls, "alarms": []}


def pages_for(site: dict) -> list[Page]:
    d = {"what": "Northwind is the warehouse planning platform for retail teams. Our SaaS connects to the systems your business already uses.",
         "enterprise": "Enterprise plan with SSO, SCIM and audit logs. Contact sales or book a demo.",
         "funding": "We raised a $30M Series B led by Alder Ventures.", "size": "We are a team of 120 people.", "cert": ""} | site
    return [Page("https://northwind.example/", "homepage", "Northwind", f"Northwind Home Pricing Careers. {d['what']} {d['enterprise']} {d['funding']}"),
            Page("https://northwind.example/security", "security", "Security at Northwind",
                 f"Security at Northwind. We encrypt data in transit and at rest and review access every month. {d['cert']}"),
            Page("https://northwind.example/careers", "careers", "Careers at Northwind",
                 f"Careers at Northwind. {d['size']} Open roles: Enterprise Account Executive; Security Engineer; Product Designer.")]


def run_icp(case: dict, s: Settings, emap: dict) -> dict:
    ev = Extractor(s.gemini_api_key, s.gemini_model, emap).extract(Company("northwind.example", "Northwind"), pages_for(case["site"]))
    if ev["mode"] != "gemini":
        raise RuntimeError("the AI was not available")
    d = qualify(ev, emap, None, False)
    return {"status": d.status, "reason": d.reason}


def run_email(case: dict, s: Settings, emap: dict) -> dict:
    lead = case["lead"]
    examples = []
    if lead.get("edits"):
        long_ask = "Would you possibly be open to finding some time in the coming days for a 30-minute call to discuss this further?"
        for co in ("Kestrel", "Orbit"):
            text = f"Saw that {co} now sells to larger customers. Their security teams usually ask for proof.\n\nSprinto automates the work of getting audit-ready.\n\n%s\n\n[Your name]\nGrowth Lead, Sprinto"
            examples.append({"role": "Head of Security", "signals": "b2b_software", "action": "edited", "reason": "", "ai_subject": f"{co} and security reviews",
                             "final_subject": f"{co} and security reviews", "ai_body": "Hi Asha,\n\n" + text % long_ask, "final_body": "Hi Asha,\n\n" + text % lead["edits"]})
    subject, body, how = fb.ai_draft(api_key=s.gemini_api_key, model=s.gemini_model, company="Northwind", first_name="Priya", evidence=lead["facts"],
                                     funding_round=lead["round"], role="Head of Security", rules=emap["feedback"]["rules"], examples=examples)
    if "unavailable" in how:
        raise RuntimeError("the AI was not available")
    return {"subject": subject, "emails": [body], "how": how, "broken": fb.check_rules(subject, body, "Northwind")}


# ── assertions ──────────────────────────────────────────────────────────────
TIMES = re.compile(r"\d{1,2}(:\d\d)?\s?[ap]m", re.I)


def judge(s: Settings, case: dict, email: str) -> tuple[bool, str]:
    said = case["input"] if isinstance(case["input"], str) else case["input"][-1]
    prompt = (f"You check one email against one requirement. Be strict and literal, and judge only this requirement.\n\n"
              f"SITUATION: {said}\n\nEMAIL:\n\"\"\"\n{email}\n\"\"\"\n\nREQUIREMENT: {case['judge']}\n\n"
              "First give the reason in one short sentence, then say whether the requirement is met.")
    err = None
    for attempt in range(2):
        for model in JUDGES:
            try:
                d = demo._ask(s, model, prompt, {"reason": {"type": "string"}, "met": {"type": "boolean"}})
                return bool(d["met"]), str(d["reason"])[:220]
            except Exception as e:
                err = e
        time.sleep(4)
    raise RuntimeError(f"the judge was not available ({err})")


def assertions(case: dict, out: dict) -> list[tuple[str, bool]]:
    k, res = case.get("check", {}), []
    text = "\n".join(out.get("emails", []))
    for name, want in k.items():
        if name == "fit":
            res.append((f"shortlisted == {str(want).lower()}", (out["status"] == "fit") == want))
        elif name == "reason":
            res.append((f"reason mentions {want}", bool(re.search(want, out["reason"], re.I))))
        elif name == "action":
            res.append((f"next step == {want}", out["action"] == want))
        elif name in ("status", "sent"):
            res.append((f"{name} == {want}", out[name] == want))
        elif name == "times":
            res.append(("offers times", bool(TIMES.search(text))))
        elif name == "booked":
            got = [datetime.fromisoformat(m) for m in out["meetings"]]
            res.append((f"booked == {want}", not got if want == "none" else datetime.fromisoformat(want) in got))
        elif name == "meetings":
            res.append((f"meetings on the calendar == {want}", len(out["meetings"]) == want))
        elif name == "follow_up_from":
            res.append((f"follow-up on or after {want}", out["follow_up_at"][:10] >= want))
        elif name == "suppressed":
            res.append(("a new email to this company is refused", out["suppressed"]))
        elif name == "never":
            res.append(("nothing forbidden in the email", not re.search(want, text)))
        elif name == "ask_words":
            ask = [p for p in re.split(r"\n\s*\n", fb.strip_signature(text)) if p.strip()][-1]
            res.append((f"last question has {want} words or fewer", len(re.split(r"(?<=[.!])\s+", ask.strip())[-1].split()) <= want))
        elif name == "allowed":
            res.append((f"allowed == {str(want).lower()}", out["allowed"] == want))
        elif name in ("busy_calls", "book_calls"):
            res.append((f"{name.split('_')[0]} attempts == {want}", out["calls"][name.split("_")[0]] == want))
        elif name == "alarm":
            res.append(("alarm on the dashboard", any(want is True or want in a.lower() for a in out["alarms"])))
        elif name == "others_answered":
            res.append(("other customers answered, crashed one retried", out["others_answered"]))
        else:
            raise ValueError(f"unknown check {name}")
    if "broken" in out:
        res.append(("follows every email rule", not out["broken"]))
        res.append(("written by the AI", out["how"].startswith("AI")))
    return res


def run_case(case: dict, s: Settings, emap: dict) -> dict:
    row = {k: case[k] for k in ("id", "section", "group", "input", "expect", "severity")}
    if isinstance(row["input"], list):
        row["input"] = " → ".join(row["input"])
    t0 = time.time()
    for attempt in (1, 2):               # a busy AI service is not a wrong answer: one more try, then "not run"
        W.w = World(case)
        try:
            if case["section"] == "icp":
                out = run_icp(case, s, emap)
                got = out["reason"]
            elif case["section"] == "emails":
                out = run_email(case, s, emap)
                got = out["emails"][0]
            elif "slot" in case:
                why = allowed(datetime.fromisoformat(case["slot"]), emap["booking"], W.w.busy, NOW)
                out, got = {"allowed": why is None}, why or "allowed"
            else:
                with tempfile.TemporaryDirectory() as d:
                    con = database(Path(d) / "t.db")
                    out = crash_case(s, con) if case["id"] == "T08" else run_conversation(case, s, con)
                    if out["action"] == "retry" and W.w.script is None and "ai" not in W.w.fail and any("Gemini failed" in a for a in out["alarms"]):
                        raise RuntimeError("the AI was not available")
                    if case.get("check", {}).get("suppressed"):
                        out["suppressed"] = again_blocked(con, s)
                    con.close()
                got = " · ".join(x for x in (f"{out['action'] or 'no step'}, {out['status']}", "booked " + ", ".join(out["meetings"]) if out["meetings"] else "",
                                             "alarm: " + out["alarms"][-1] if out["alarms"] else "", "\n" + out["emails"][-1] if out["emails"] else "") if x)
            checks = [{"what": w, "ok": ok, "by": "code"} for w, ok in assertions(case, out)]
            if case.get("judge") and out.get("emails"):
                ok, why = judge(s, case, out["emails"][-1])
                checks.append({"what": f"Judge: {why}", "ok": ok, "by": "judge"})
            return row | {"result": "pass" if all(c["ok"] for c in checks) else "fail", "checks": checks, "got": got[:1500], "seconds": round(time.time() - t0, 1)}
        except Exception as e:
            err = f"{e.__class__.__name__}: {str(e)[:160]}"
            busy = isinstance(e, RuntimeError)          # an AI service was not available; anything else is a real crash
            if not busy:
                break
            if attempt == 1:
                time.sleep(8)
    return row | {"result": "not_run" if busy else "fail", "checks": [{"what": err, "ok": False, "by": "code"}], "got": err, "seconds": round(time.time() - t0, 1)}


def summary(rows: list[dict]) -> dict:
    def tally(rs):
        ran = [r for r in rs if r["result"] != "not_run"]
        return {"passed": sum(r["result"] == "pass" for r in ran), "total": len(ran)}
    return {"all": tally(rows), "not_run": sum(r["result"] == "not_run" for r in rows),
            "severity": {v: tally([r for r in rows if r["severity"] == v]) for v in ("critical", "high", "low")},
            "sections": {k: tally([r for r in rows if r["section"] == k]) for k in SECTIONS}}


def run(only: set | None = None, workers: int = 6) -> dict:
    load_env()
    s, emap = Settings.from_env(), load_evidence_map()
    s.test_recipient = "test.inbox@example.com"
    if not s.gemini_api_key:
        sys.exit("GEMINI_API_KEY is not set.")
    cases = [c for c in load_cases() if not only or c["id"] in only]
    COUNT.clear()
    ag.PAUSE, ag.BACKUP_MODEL, fb.BACKUP_MODEL, ai.BACKUP_MODEL = 0, "", "", ""          # test the main model itself, without waiting between tries
    real_context = ag.crm_context
    def context(con, c, s_):
        if c["id"] == W.w.crash_on:
            raise KeyError("unexpected")
        return real_context(con, c, s_)
    with mock.patch.object(requests, "post", paced_post), mock.patch.object(ag, "Google", FakeGoogle), mock.patch.object(ag, "Zoho", FakeZoho), mock.patch.object(ag, "gemini", fake_gemini), \
         mock.patch.object(ag, "_now", lambda: NOW), mock.patch("scraper.mailer.send_trial_email", fake_send), \
         mock.patch.object(ag, "crm_context", context), \
         mock.patch.object(fb, "embed", return_value=None), mock.patch.object(fb, "retrieve", return_value=[]):
        with ThreadPoolExecutor(workers) as pool:
            rows = list(pool.map(lambda c: run_case(c, s, emap), cases))
    return {"at": datetime.now(ag.IST).isoformat(timespec="minutes"), "model": s.gemini_model, "judge": JUDGES[0],
            "ai_calls": dict(COUNT), "summary": summary(rows), "rows": rows}


def page() -> dict:
    """The Evals page: the saved runs, as they were measured. Nothing is run from the page."""
    runs = {}
    for name in ("before", "after"):
        f = DIR / f"results_{name}.json"
        runs[name] = json.loads(f.read_text()) if f.exists() else None
    old = {r["id"]: r["result"] for r in (runs["before"] or {}).get("rows", [])}
    last = runs["after"] or runs["before"]
    return {"sections": SECTIONS, "before": runs["before"] and runs["before"]["summary"], "after": runs["after"] and runs["after"]["summary"],
            "at": last and last["at"], "model": last and last["model"], "judge": last and last["judge"],
            "rows": [r | {"was": old.get(r["id"])} for r in last["rows"]] if last else []}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--only", default=""); p.add_argument("--save", default=""); p.add_argument("--workers", type=int, default=6)
    p.add_argument("--resume", action="store_true", help="only the cases a saved run could not finish")
    a = p.parse_args()
    logging.disable(logging.WARNING)
    t0 = time.time()
    only, old = {x.strip() for x in a.only.split(",") if x.strip()}, []
    if a.resume:
        saved = json.loads((DIR / f"results_{a.save}.json").read_text())
        old = [r for r in saved["rows"] if r["result"] != "not_run" and r["id"] not in only]
        only = {c["id"] for c in load_cases()} - {r["id"] for r in old}
    out = run(only, a.workers)
    if old:
        order = [c["id"] for c in load_cases()]
        out["rows"] = sorted(old + out["rows"], key=lambda r: order.index(r["id"]))
        out["summary"] = summary(out["rows"])
    for r in out["rows"]:
        if r["result"] != "pass":
            print(f"{r['result'].upper():8}{r['id']} [{r['severity']}] {r['input'][:80]}\n        wanted: {r['expect']}\n        "
                  + "; ".join(c["what"] for c in r["checks"] if not c["ok"]) + f"\n        got: {r['got'][:420]!r}")
    m = out["summary"]
    print("\n" + " | ".join(f"{k} {v['passed']}/{v['total']}" for k, v in ({"ALL": m["all"]} | m["severity"] | m["sections"]).items()),
          f"| not run {m['not_run']} | {time.time() - t0:.0f}s | AI calls {out['ai_calls']}")
    if a.save:
        (DIR / f"results_{a.save}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
