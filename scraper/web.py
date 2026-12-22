"""MVP web screen:  python -m scraper.web   ->  http://localhost:8765

Paste websites (or pull from funding news), press Run, and watch each company go through
scrape -> qualify -> find email, live. Uses the same pipeline as the CLI.
"""
from __future__ import annotations

import json
import os
import logging
import signal
import sqlite3
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from .ai import Extractor
from .config import ROOT, Settings, load_env, load_evidence_map
from .contacts import Hunter, find_contact
from .db import DB, SCHEMA, connect as db_connect
from .drafts import generate as generate_draft, first_name, greeting_edited, set_greeting
from . import feedback as fb
from . import agent as ag
from . import auto
from . import google as gg
from . import zoho as zz
from . import cloud
from . import demo
from . import host
from .mailer import SendError, send_trial_email
from .fetch import Fetcher
from .loop import process_company
from .models import Company, Decision, Result, domain_of
from .report import write_daily_record
from .sources import round_from_news, shortlist_from_news

PORT = int(os.environ.get("PORT") or 8765)      # Railway chooses the port
STATE = {"running": False, "stage": "idle", "log": [], "results": [], "total": 0, "current": "", "mode": ""}
LOCK = threading.Lock()


class Capture(logging.Handler):
    def emit(self, record):
        STATE["log"].append({"t": datetime.now().strftime("%H:%M:%S"), "level": record.levelname,
                             "msg": record.getMessage()})


def serialize(res: Result) -> dict:
    ev = res.evidence or {}
    evidence = [{"key": n, "signal": n.replace("_", " "), "quote": i["quote"], "url": i["url"], "bad": False}
                for n, i in ev.get("signals", {}).items() if i["present"]]
    evidence += [{"key": n, "signal": n.replace("_", " "), "quote": i["quote"], "url": i["url"], "bad": True}
                 for n, i in ev.get("disqualifiers", {}).items() if i["present"]]
    return {"name": res.company.name or res.company.domain, "domain": res.company.domain,
            "status": res.decision.status, "score": res.decision.score, "reason": res.decision.reason,
            "pages": [{"kind": p.kind, "url": p.url} for p in res.pages],
            "iterations": res.iterations, "evidence": evidence, "contact": res.contact,
            "other_emails": res.other_emails, "notes": res.notes, "headline": res.company.headline,
            "source_url": res.company.source_url}


def run_job(sites: list[str], use_news: bool, limit: int, use_ai: bool) -> None:
    try:
        s = Settings.from_env()
        emap = load_evidence_map()
        fetcher = Fetcher(s.user_agent, delay=s.request_delay)
        extractor = Extractor(s.gemini_api_key, s.gemini_model, emap, enabled=use_ai)
        hunter = Hunter(s.hunter_api_key) if s.hunter_api_key else None
        db = DB(s.db_path)
        STATE["mode"] = f"{extractor.mode_label} · " + ("Hunter.io + website emails" if hunter else "website emails (no Hunter key)")
        run_id = db.start_run("web:news" if use_news else "web:list")
        if use_news:
            STATE["stage"] = "sources"
            companies = shortlist_from_news(emap, fetcher, extractor, hunter, db, limit)
        else:
            companies = list({domain_of(x): Company(domain=domain_of(x), url=x if "://" in x else f"https://{x}",
                                                   source="input") for x in sites}.values())[:limit]
        STATE["total"] = len(companies)
        results = []
        for c in companies:
            STATE["current"], STATE["stage"] = c.domain, "loop"
            logging.getLogger("scraper").info("── %s", c.domain)
            try:
                res = process_company(c, fetcher, extractor, emap, round_from_news)
            except Exception as e:
                res = Result(company=c, decision=Decision("flag", 0, f"Scraper error: {e}"))
            if res.decision.status == "fit":
                STATE["stage"] = "email"
                find_contact(res, hunter, emap)
            db.save_result(run_id, res)
            results.append(res)
            STATE["results"].append(serialize(res))
        db.finish_run(run_id)
        STATE["stage"] = "record"
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
        html_path, _ = write_daily_record(results, s.output_dir, today)
        logging.getLogger("scraper").info("Daily record saved: %s", html_path.name)
        STATE["stage"] = "done"
    except Exception as e:
        logging.getLogger("scraper").error("Run failed: %s", e)
        STATE["stage"] = "error"
    finally:
        STATE["running"], STATE["current"] = False, ""


def auto_job(target: int = 0, quick: bool = False) -> None:
    """The agent's own search for leads (scraper/auto.py). STATE["running"] is already True."""
    con = None
    try:
        s = Settings.from_env()
        emap = load_evidence_map()
        db, con = DB(s.db_path), _db()

        def progress(stage, name="", total=0):
            STATE["stage"], STATE["current"] = stage, name
            if total:
                STATE["total"] = len(STATE["results"]) + total
        auto.search(con, db, s, emap, Hunter(s.hunter_api_key) if s.hunter_api_key else None,
                    lambda res: STATE["results"].append(serialize(res)), progress, target=target, quick=quick)
        progress("drafts")
        load_drafts()                                   # the first emails are written, ready for approval
        STATE["stage"] = "done"
    except Exception:
        logging.getLogger("scraper").exception("automatic search failed")
        STATE["stage"] = "error"
    finally:
        if con:
            con.close()
        STATE["running"], STATE["current"] = False, ""


def _claim_run(mode: str = "") -> bool:
    """Only one search at a time."""
    with LOCK:
        if STATE["running"]:
            return False
        STATE.update(running=True, stage="start", log=[], results=[], total=0, current="", mode=mode)
        return True


def scouter():
    """In the background, without AI: keep promising companies waiting, so a search takes seconds."""
    import time
    while True:
        time.sleep(20)
        con = db = None
        try:
            s = Settings.from_env()
            if not host.may_work():
                continue
            emap, con = load_evidence_map(), _db()
            ag.ensure_schema(con)
            if auto.scout_due(con, s, emap["auto_leads"]):
                db = DB(s.db_path)
                auto.scout(con, db, s, emap)
        except Exception:
            logging.getLogger("scraper").exception("reading funding news failed")
            time.sleep(600)
        finally:
            if con:
                con.close()
            if db:
                db.conn.close()


def auto_finder():
    """Every minute: are enough good leads ready? If not, search."""
    import time
    while True:
        time.sleep(60)
        try:
            if not host.may_work() or not Settings.from_env().gemini_api_key:
                continue
            con = _db()
            wait = auto.why_not(con, load_evidence_map()["auto_leads"], ag._now()) or auto.SCOUTING.locked()       # first let the pool fill
            con.close()
            if not wait and _claim_run("auto"):
                auto_job()
        except Exception:
            logging.getLogger("scraper").exception("automatic search failed")


def load_leads() -> list[dict]:
    """Every company ever checked, with its latest status, contact and quoted evidence."""
    path = Settings.from_env().db_path
    if not Path(path).exists():
        return []
    con = db_connect(path)
    con.row_factory = sqlite3.Row
    leads = []
    for c in con.execute("SELECT * FROM companies ORDER BY updated_at DESC"):
        contact = con.execute("SELECT * FROM contacts WHERE company_id=? AND run_id=? ORDER BY id DESC LIMIT 1",
                              (c["id"], c["last_run_id"])).fetchone()
        ev = con.execute("SELECT kind, signal, quote, url FROM evidence WHERE company_id=? AND run_id=?",
                         (c["id"], c["last_run_id"])).fetchall()
        pages = con.execute("SELECT kind FROM pages WHERE company_id=? AND run_id=? ORDER BY id",
                            (c["id"], c["last_run_id"])).fetchall()
        leads.append({
            "name": c["name"] or c["domain"], "domain": c["domain"], "status": c["status"], "score": c["score"],
            "reason": c["reason"], "checked": (c["updated_at"] or "")[:10], "source": c["source"],
            "headline": c["headline"], "source_url": c["source_url"], "funding_round": c["funding_round"],
            "email": contact["email"] if contact else None,
            "contact_name": contact["name"] if contact else None,
            "contact_title": contact["title"] if contact else None,
            "contact_source": contact["source"] if contact else None,
            "confidence": contact["confidence"] if contact else None,
            "verification": contact["verification"] if contact else None,
            "other_emails": [e for e in ((contact["other_emails"] or "").split(", ") if contact else []) if e],
            "evidence": [{"key": e["signal"], "bad": e["kind"] == "disqualifiers", "quote": e["quote"], "url": e["url"]}
                         for e in ev if e["kind"] != "funding"],
            "pages": [r["kind"] for r in pages],
        })
    con.close()
    return leads


def _db() -> sqlite3.Connection:
    con = db_connect(Settings.from_env().db_path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    con.executescript(fb.FEEDBACK_SCHEMA)
    cols = [r[1] for r in con.execute("PRAGMA table_info(drafts)")]
    for col, typ in (("sent_at", "TEXT"), ("ai_subject", "TEXT"), ("ai_body", "TEXT"), ("how", "TEXT"),
                     ("version", "INTEGER DEFAULT 1"), ("reject_reason", "TEXT"), ("thread_id", "TEXT")):
        if col not in cols:
            con.execute(f"ALTER TABLE drafts ADD COLUMN {col} {typ}")
    # drafts written before the feedback loop: their current text is the AI's version
    if con.execute("SELECT 1 FROM drafts WHERE ai_body IS NULL LIMIT 1").fetchone():   # write only when needed
        con.execute("UPDATE drafts SET ai_subject=subject, ai_body=body, how=COALESCE(how,'template') WHERE ai_body IS NULL")
    fcols = [r[1] for r in con.execute("PRAGMA table_info(feedback)")]
    if "version" not in fcols:
        con.execute("ALTER TABLE feedback ADD COLUMN version INTEGER DEFAULT 1")
    if "kind" not in fcols:
        con.execute("ALTER TABLE feedback ADD COLUMN kind TEXT DEFAULT 'first_email'")
    con.commit()
    return con


def lead_context(con, company_id: int, based_on: str = "") -> dict:
    """What the loop knows about a lead: role of the contact, verified signals, funding round."""
    c = con.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone() if company_id else \
        con.execute("SELECT * FROM companies WHERE name=? OR domain=?", (based_on, based_on)).fetchone()
    if c is None:
        return {"company": based_on or "Trial", "role": "Role inbox (website)", "signals": [], "funding_round": None,
                "evidence": {}, "first_name": "", "company_id": company_id}
    k = con.execute("SELECT * FROM contacts WHERE company_id=? AND run_id=? AND email IS NOT NULL",
                    (c["id"], c["last_run_id"])).fetchone()
    ev = {e["signal"]: e["quote"] for e in con.execute(
        "SELECT signal, quote FROM evidence WHERE company_id=? AND run_id=? AND kind='signals'", (c["id"], c["last_run_id"]))}
    return {"company": c["name"] or c["domain"], "role": fb.role_label(k["tier"] if k else None),
            "signals": sorted(ev), "funding_round": c["funding_round"], "evidence": ev,
            "first_name": first_name(k["name"], k["email"]) if k else "", "company_id": c["id"]}


def write_draft(con, ctx: dict, exclude_company: int | None) -> tuple[str, str, str, list[dict]]:
    """Apply: pull similar past edits and draft with them. Plain template while there is nothing to learn from."""
    s, em = Settings.from_env(), load_evidence_map()
    cfg = em["feedback"]
    q = {"role": ctx["role"], "signals": ctx["signals"], "embedding": None,
         "context": fb.context_text(ctx["company"], ctx["role"], ctx["signals"], ctx["funding_round"], "")}
    has_history = con.execute("SELECT COUNT(*) FROM feedback WHERE kind='first_email'").fetchone()[0] > 0
    if not has_history:
        subject, body = generate_draft(ctx["company"], ctx["first_name"], ctx["evidence"], ctx["funding_round"])
        return subject, body, "template (no past edits yet)", []
    q["embedding"] = fb.embed(q["context"], s.gemini_api_key)
    examples = fb.retrieve(con, q, cfg["retrieve_k"], exclude_company=exclude_company)
    subject, body, how = fb.ai_draft(api_key=s.gemini_api_key, model=s.gemini_model, company=ctx["company"],
                                     first_name=ctx["first_name"], evidence=ctx["evidence"],
                                     funding_round=ctx["funding_round"], role=ctx["role"],
                                     rules=cfg["rules"], examples=examples)
    return subject, body, how, examples


TRIAL_ID = 0   # drafts.company_id used for the trial email


def trial_info() -> dict:
    s = Settings.from_env()
    if gg.can_send():
        missing = [] if s.test_recipient else ["TEST_RECIPIENT"]
        from_email, via = AGENT_STATE.get("google_account") or s.sender_email, "Gmail"
    elif s.resend_api_key:
        missing = [] if s.test_recipient else ["TEST_RECIPIENT"]
        from_email, via = s.resend_from, "Resend"
    else:
        missing = [n for n, v in (("RESEND_API_KEY", s.resend_api_key), ("TEST_RECIPIENT", s.test_recipient)) if not v]
        from_email, via = s.sender_email or s.resend_from, ""
    return {"from_email": from_email, "from_name": s.sender_name, "reply_to": s.sender_email if via == "Resend" else "",
            "via": via, "to_email": s.test_recipient, "missing": missing, "ready": not missing}


def trial_draft(con) -> dict | None:
    """The one draft that can really be sent: a copy of a real lead's email, addressed to the test inbox."""
    info = trial_info()
    if not info["to_email"]:
        return None
    d = con.execute("SELECT * FROM drafts WHERE company_id=?", (TRIAL_ID,)).fetchone()
    if d is None:
        src = con.execute("""SELECT d.subject, d.body, c.name FROM drafts d JOIN companies c ON c.id = d.company_id
                             WHERE c.domain='posthog.com'""").fetchone() or \
              con.execute("""SELECT d.subject, d.body, c.name FROM drafts d JOIN companies c ON c.id = d.company_id
                             WHERE d.company_id > 0 ORDER BY d.id LIMIT 1""").fetchone()
        subject, body, based_on = (src["subject"], src["body"], src["name"]) if src else (
            "Staying audit-ready", "Hi there,\n\nThis is a trial email from the Lead Dashboard.\n\n[Your name]\nGrowth Lead, Sprinto", "")
        con.execute("""INSERT INTO drafts(company_id, to_email, subject, body, status, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 'draft', ?, ?)""", (TRIAL_ID, based_on, subject, body, _now(), _now()))
        con.commit()
        d = con.execute("SELECT * FROM drafts WHERE company_id=?", (TRIAL_ID,)).fetchone()
    d = _fix_greeting(con, d, _recipient_name(info["to_email"]))
    return {"id": d["id"], "trial": True, "company": "Trial", "based_on": d["to_email"], "domain": "",
            "to_email": info["to_email"], "to_name": "Test client", "to_title": "", "from_email": info["from_email"], "reply_to": info["reply_to"], "via": info["via"],
            "from_name": info["from_name"], "confidence": None, "verification": "valid", "source": "trial",
            "fit_score": None, "subject": d["subject"], "body": d["body"], "status": d["status"],
            "approved_at": d["approved_at"], "sent_at": d["sent_at"]} | review_info(con, d)


_NAMES: dict[str, str] = {}


def _recipient_name(email: str) -> str:
    """First name for an address: the name it uses in your Gmail, else from the address itself."""
    if email not in _NAMES:
        full = ""
        if gg.status()["connected"]:
            try:
                full = gg.Google().display_name(email)
            except Exception:
                full = ""
        _NAMES[email] = first_name(full, email)
    return _NAMES[email]


def _fix_greeting(con, d, name: str):
    """Drafts not yet sent always open with 'Hi <first name>,'. The AI copy gets the same fix,
    so the feedback loop does not count it as your edit."""
    if d is None or d["status"] != "draft" or greeting_edited(d["body"], d["ai_body"]):
        return d                    # her own greeting always wins
    body = set_greeting(d["body"], name)
    if body != d["body"]:
        ai = set_greeting(d["ai_body"], name) if d["ai_body"] else d["ai_body"]
        con.execute("UPDATE drafts SET body=?, ai_body=? WHERE id=?", (body, ai, d["id"]))
        con.commit()
        d = con.execute("SELECT * FROM drafts WHERE id=?", (d["id"],)).fetchone()
    return d


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_drafts() -> list[dict]:
    """One draft per good-fit lead that has an email. Missing drafts are written from the evidence.
    Nothing is ever sent."""
    if not Path(Settings.from_env().db_path).exists():
        return []
    con = _db()
    out = []
    t = trial_draft(con)
    if t:
        out.append(t)
    rows = con.execute("""SELECT c.id, c.name, c.domain, c.score, c.funding_round, c.last_run_id,
                                 k.name AS to_name, k.title, k.email, k.confidence, k.verification, k.source
                          FROM companies c JOIN contacts k ON k.company_id = c.id AND k.run_id = c.last_run_id
                          WHERE c.status = 'fit' AND k.email IS NOT NULL
                          ORDER BY c.updated_at DESC""").fetchall()
    for r in rows:
        d = con.execute("SELECT * FROM drafts WHERE company_id=?", (r["id"],)).fetchone()
        if d is None or (d["to_email"] != r["email"] and d["status"] != "approved"):
            subject, body, how, _ = write_draft(con, lead_context(con, r["id"]), exclude_company=r["id"])
            con.execute("""INSERT INTO drafts(company_id, to_email, subject, body, ai_subject, ai_body, how,
                                              status, created_at, updated_at)
                           VALUES (?,?,?,?,?,?,?, 'draft', ?, ?)
                           ON CONFLICT(company_id) DO UPDATE SET to_email=excluded.to_email,
                             subject=excluded.subject, body=excluded.body, ai_subject=excluded.ai_subject,
                             ai_body=excluded.ai_body, how=excluded.how, version=version+1,
                             status='draft', updated_at=excluded.updated_at""",
                        (r["id"], r["email"], subject, body, subject, body, how, _now(), _now()))
            con.commit()
            d = con.execute("SELECT * FROM drafts WHERE company_id=?", (r["id"],)).fetchone()
        d = _fix_greeting(con, d, first_name(r["to_name"], r["email"]))
        out.append({"id": d["id"], "company": r["name"] or r["domain"], "domain": r["domain"],
                    "to_email": d["to_email"], "to_name": r["to_name"], "to_title": r["title"],
                    "confidence": r["confidence"], "verification": r["verification"], "source": r["source"],
                    "fit_score": r["score"], "subject": d["subject"], "body": d["body"],
                    "status": d["status"], "approved_at": d["approved_at"]} | review_info(con, d))
    con.close()
    return out


def review_info(con, d) -> dict:
    """What the loop recorded for this version of the draft, plus how it was written."""
    f = con.execute("SELECT action, disagreement, reason FROM feedback WHERE draft_id=? AND version=?",
                    (d["id"], d["version"])).fetchone()
    return {"how": d["how"], "reject_reason": d["reject_reason"],
            "review": dict(f) if f else None}


def capture(con, row, action: str, reason: str = "") -> dict:
    """Capture + Store: what the AI wrote, what she made of it, and the lead's context."""
    ctx = lead_context(con, row["company_id"], based_on=row["to_email"] if row["company_id"] == TRIAL_ID else "")
    draft = {"id": row["id"], "company_id": ctx["company_id"], "ai_subject": row["ai_subject"] or row["subject"],
             "ai_body": row["ai_body"] or row["body"], "subject": row["subject"], "body": row["body"]}
    res = fb.record(con, draft=draft, ctx=ctx, action=action, reason=reason,
                    api_key=Settings.from_env().gemini_api_key, now=_now(), version=row["version"] or 1)
    return res


# ── Book Meeting agent ────────────────────────────────────────────────────
AGENT_STATE = {"last_check": None, "last_result": None, "checking": False, "google_account": None, "connecting": False}


def agent_status() -> dict:
    s = Settings.from_env()
    g = gg.status()
    if g["connected"] and not AGENT_STATE["google_account"]:
        try:
            AGENT_STATE["google_account"] = gg.Google().account_email()
        except Exception as e:
            g["error"] = str(e)[:200]
    return {"google": g | {"account": AGENT_STATE["google_account"], "connecting": AGENT_STATE["connecting"]},
            "crm": {"connected": zz.status()["connected"]},
            "cloud": {"enabled": cloud.enabled(), "last_sync": cloud.STATE["last_sync"], "error": cloud.STATE["error"]},
            "gemini": bool(s.gemini_api_key), "trial_ready": bool(s.test_recipient),
            "last_check": AGENT_STATE["last_check"], "poll_seconds": POLL_SECONDS, "last_result": AGENT_STATE["last_result"],
            "checking": AGENT_STATE["checking"], "login": host.needs_login(), **_agent_prefs()}


def _agent_prefs() -> dict:
    try:
        con = _db(); ag.ensure_schema(con)
        out = {"auto_send": ag.auto_send_on(con), "signer_name": ag.get_setting(con, "signer_name"),
               "auto_leads": ag.get_setting(con, "auto_leads", "1") == "1", "leads_ready": auto.ready(con), "leads_waiting": len(auto.load_pool(Settings.from_env())),
               "leads_wanted": (cfg := load_evidence_map()["auto_leads"])["ready"],
               "leads_note": "Searching now." if STATE["running"] else auto.why_not(con, cfg, ag._now()) or "The next search starts within a minute."}
        con.close()
        return out
    except Exception:
        return {"auto_send": True, "signer_name": ""}


def load_conversations() -> list[dict]:
    if not Path(Settings.from_env().db_path).exists():
        return []
    con = _db()
    ag.ensure_schema(con)
    ag.sync_conversations(con, Settings.from_env())
    out = []
    for c in con.execute("SELECT * FROM conversations WHERE status != 'deleted' ORDER BY updated_at DESC"):
        ev = [dict(e) | {"data": json.loads(e["data"] or "{}")}
              for e in con.execute("SELECT * FROM conv_events WHERE conv_id=? ORDER BY id", (c["id"],))]
        d = con.execute("SELECT * FROM reply_drafts WHERE conv_id=? AND status='draft' ORDER BY id DESC LIMIT 1",
                        (c["id"],)).fetchone()
        out.append(dict(c) | {"events": ev, "draft": dict(d) if d else None,
                              "meeting": json.loads(c["meeting"]) if c["meeting"] else None})
    con.close()
    return out


_CHECK_LOCK = threading.Lock()
POLL_SECONDS = 10      # how often Gmail is checked for customer replies


def agent_check() -> dict:
    if not host.may_work():
        return {"error": "Not sure yet which copy of the agent is active. Try again in a minute."}
    if not _CHECK_LOCK.acquire(blocking=False):
        return {"error": "Already checking."}
    AGENT_STATE["checking"] = True
    try:
        con = _db()
        ag.ensure_schema(con)
        res = ag.check_inbox(con, Settings.from_env())
        con.close()
    except gg.GoogleError as e:
        res = {"error": str(e)}
    except Exception as e:
        logging.getLogger("scraper").exception("inbox check failed")
        res = {"error": f"Inbox check failed: {e.__class__.__name__}: {str(e)[:200]}"}
    finally:
        AGENT_STATE["checking"] = False
        _CHECK_LOCK.release()
    AGENT_STATE["last_check"] = _now()
    AGENT_STATE["last_result"] = res
    return res


def agent_action(action: str, body: dict) -> dict:
    con = _db()
    ag.ensure_schema(con)
    s = Settings.from_env()
    try:
        if action == "send":
            return ag.approve_reply(con, s, int(body["id"]), str(body.get("subject", "")), str(body.get("body", "")))
        if action == "save":
            con.execute("UPDATE reply_drafts SET subject=?, body=? WHERE id=? AND status='draft'",
                        (str(body.get("subject", "")), str(body.get("body", "")), int(body["id"])))
            con.commit()
            return {"ok": True}
        if action == "reject":
            return ag.reject_reply(con, s, int(body["id"]), str(body.get("reason", ""))[:200])
        if action == "redraft":
            return {"ok": True, "decision": ag.redraft(con, s, int(body["conv_id"]))}
        if action == "delete_conv":
            return ag.delete_conversation(con, int(body["conv_id"]))
        if action == "simulate":
            text = str(body.get("text", "")).strip()
            if not text:
                return {"error": "Type a reply first."}
            ag.simulate_reply(con, s, int(body["conv_id"]), text[:3000])
            return {"ok": True}
        if action == "prefs":
            if "auto_send" in body:
                ag.set_setting(con, "auto_send", "1" if body["auto_send"] else "0")
            if "auto_leads" in body:
                ag.set_setting(con, "auto_leads", "1" if body["auto_leads"] else "0")
            if "signer_name" in body:
                ag.set_setting(con, "signer_name", str(body["signer_name"]).strip()[:80])
            return {"ok": True} | _agent_prefs()
        if action == "connect_zoho":
            if host.hosted():
                return {"error": "Connect Zoho on your computer, then update ZOHO_TOKEN_B64 in Railway."}
            load_env()
            try:
                return {"ok": True, "note": f"Connected to Zoho ({zz.connect()}): {zz.Zoho().check()}"}
            except zz.ZohoError as e:
                return {"error": str(e)}
        if action == "connect_google":
            if host.hosted():
                return {"error": "Connect Google on your computer, then update GOOGLE_TOKEN_B64 in Railway."}
            if not gg.CLIENT_FILE.exists():
                return {"error": "Add secrets/google_client.json first (see the setup steps)."}
            if AGENT_STATE["connecting"]:
                return {"ok": True}
            def go():
                AGENT_STATE["connecting"] = True
                try:
                    AGENT_STATE["google_account"] = gg.connect()
                except Exception as e:
                    AGENT_STATE["last_result"] = {"error": f"Google sign-in failed: {e}"}
                finally:
                    AGENT_STATE["connecting"] = False
            threading.Thread(target=go, daemon=True).start()
            return {"ok": True, "note": "A Google sign-in page opened in your browser."}
        return {"error": "unknown action"}
    finally:
        con.close()


def inbox_poller():
    """Step 2: check Gmail every POLL_SECONDS while the dashboard is running,
    as long as some conversation is still open (nothing to watch = no Gmail calls)."""
    import time
    while True:
        time.sleep(POLL_SECONDS)
        try:
            if not host.may_work() or not gg.status()["connected"]:
                continue
            con = _db()
            ag.ensure_schema(con)
            ag.sync_conversations(con, Settings.from_env())
            open_ = con.execute("SELECT COUNT(*) FROM conversations WHERE status != 'deleted'").fetchone()[0]
            con.close()
            if open_:
                res = agent_check()
                if res.get("new_replies"):
                    logging.getLogger("scraper").info("Inbox: %s new reply(s) handled", res["new_replies"])
                read_new_replies()
        except Exception:
            logging.getLogger("scraper").exception("background inbox check failed")


def read_new_replies() -> None:
    """Label new replies for the Demo Day Dashboard, in its own thread so answering is never delayed."""
    def go():
        con = _db()
        try:
            ag.ensure_schema(con)
            demo.read_replies(con, Settings.from_env())
        except Exception:
            logging.getLogger("scraper").exception("reading replies failed")
        finally:
            con.close()
    threading.Thread(target=go, daemon=True).start()


def demo_page() -> dict:
    con = _db()
    try:
        return demo.dashboard(con, Settings.from_env(), trial_info())
    finally:
        con.close()


def demo_send(body: dict) -> dict:
    con = _db()
    try:
        return demo.send(con, Settings.from_env(), int(body.get("id") or 0), str(body.get("subject", "")), str(body.get("body", "")),
                         bool(body.get("again")), send_trial_email, capture)
    finally:
        con.close()


def feedback_summary() -> dict:
    cfg = load_evidence_map()["feedback"]
    if not Path(Settings.from_env().db_path).exists():
        return {"weeks": [], "recent": [], "config": cfg}
    con = _db()
    weeks = fb.weekly_scores(con, cfg["min_outputs"], cfg["flag_above"])
    recent = [dict(r) for r in con.execute(
        """SELECT company, role, action, reason, disagreement, created_at, kind FROM feedback ORDER BY id DESC LIMIT 12""")]
    total = con.execute("SELECT COUNT(*) FROM feedback").fetchone()[0]
    con.close()
    return {"weeks": weeks, "recent": recent, "total": total, "config": cfg}


def update_draft(action: str, body: dict) -> dict:
    con = _db()
    did = int(body.get("id", 0))
    if not con.execute("SELECT 1 FROM drafts WHERE id=?", (did,)).fetchone():
        return {"error": "draft not found"}
    row = con.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
    if action == "reject":
        if row["status"] != "draft":
            con.close()
            return {"error": "Only a draft that is not approved yet can be rejected."}
        reason = str(body.get("reason", "")).strip()[:200]
        con.execute("UPDATE drafts SET subject=?, body=? WHERE id=?",
                    (str(body.get("subject", row["subject"])), str(body.get("body", row["body"])), did))
        row = con.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
        res = capture(con, row, "rejected", reason)
        con.execute("UPDATE drafts SET status='rejected', reject_reason=?, updated_at=? WHERE id=?", (reason, _now(), did))
        con.commit(); con.close()
        return {"ok": True} | res
    if action == "redraft":
        if row["status"] in ("approved", "sent"):
            con.close()
            return {"error": "Undo the approval first."}
        ctx = lead_context(con, row["company_id"], based_on=row["to_email"] if row["company_id"] == TRIAL_ID else "")
        if row["company_id"] == TRIAL_ID:
            ctx["first_name"] = _recipient_name(Settings.from_env().test_recipient)
        subject, text, how, examples = write_draft(con, ctx, exclude_company=None if row["company_id"] == TRIAL_ID
                                                   else ctx["company_id"])
        text = set_greeting(text, ctx["first_name"])
        con.execute("""UPDATE drafts SET subject=?, body=?, ai_subject=?, ai_body=?, how=?, status='draft',
                         reject_reason=NULL, approved_at=NULL, sent_at=NULL, version=COALESCE(version,1)+1, updated_at=?
                       WHERE id=?""", (subject, text, subject, text, how, _now(), did))
        con.commit(); con.close()
        return {"ok": True, "subject": subject, "body": text, "how": how,
                "learned_from": [{"company": e["company"], "action": e["action"], "reason": e["reason"],
                                  "similarity": round(e["similarity"] * 100)} for e in examples]}
    if action in ("save", "send"):
        con.execute("UPDATE drafts SET subject=?, body=?, updated_at=? WHERE id=? AND status='draft'",
                    (str(body.get("subject", "")), str(body.get("body", "")), _now(), did))
    row = con.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
    if action == "send" and row["company_id"] == TRIAL_ID:
        # the only real send: locked to TEST_RECIPIENT inside send_trial_email
        if row["status"] == "sent":
            con.close()
            return {"error": "Already sent. Press Reset to send it again."}
        s = Settings.from_env()
        try:
            sent_id = send_trial_email(s, s.test_recipient, row["subject"], row["body"]) or ""
        except SendError as e:
            con.close()
            return {"error": str(e)}
        # a new trial send starts a new conversation; the old one keeps its history
        try:
            con.execute("UPDATE conversations SET draft_id = -id WHERE draft_id=?", (did,))
        except sqlite3.OperationalError:
            pass   # no conversations table yet
        con.execute("UPDATE drafts SET status='sent', sent_at=?, thread_id=? WHERE id=?",
                    (_now(), gg.THREADS.get(sent_id.removeprefix("gmail:"), ""), did))
        res = capture(con, row, "approved")
        con.commit()
        con.close()
        return {"ok": True, "sent": True} | res
    if action == "send":   # real leads: sending is switched off, only mark as approved
        if row["status"] != "draft":
            con.close()
            return {"error": "This draft is not open for approval."}
        con.execute("UPDATE drafts SET status='approved', approved_at=? WHERE id=?", (_now(), did))
        res = capture(con, row, "approved")
        con.commit(); con.close()
        return {"ok": True} | res
    if action == "undo":
        con.execute("DELETE FROM feedback WHERE draft_id=? AND version=?", (did, row["version"] or 1))
        con.execute("UPDATE drafts SET status='draft', approved_at=NULL, sent_at=NULL, reject_reason=NULL WHERE id=?", (did,))
    con.commit()
    con.close()
    return {"ok": True}


class Handler(BaseHTTPRequestHandler):
    timeout = 60                # a stuck connection can't hold a thread forever

    def log_message(self, *a):
        pass

    def _gate(self) -> bool:
        """True when the request may go on. Otherwise the answer (login page, 401 …) has been sent."""
        api = self.path.startswith("/api/")
        page = "text/html; charset=utf-8"
        if host.standby():
            self._send(409, {"error": "The agent runs online now. Open the online dashboard."}) if api \
                else self._send(200, host.standby_page(), page)
            return False
        if not host.needs_login():
            return True
        if host.misconfigured():
            self._send(503, {"error": "APP_PASSWORD is not set"}) if api else self._send(503, host.setup_page(), page)
            return False
        if host.logged_in(self.headers.get("Cookie", "")):
            return True
        self._send(401, {"error": "Please log in."}) if api else self._send(200, host.login_page(), page)
        return False

    def _go_home(self, cookie: str):
        self.send_response(303)
        self.send_header("Location", "/")
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")      # keep it out of search engines
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True})
        if not self._gate():
            return
        if self.path == "/login":
            return self._go_home("seen=1; Path=/; Max-Age=0")
        if self.path == "/" or self.path.startswith("/?"):
            return self._send(200, (Path(__file__).parent / "web.html").read_bytes(), "text/html; charset=utf-8")
        if self.path.startswith("/api/agent"):
            return self._send(200, {"status": agent_status(), "conversations": load_conversations()})
        if self.path.startswith("/api/demo"):
            return self._send(200, demo_page())
        if self.path.startswith("/api/evals"):
            from .evals import page as evals_page
            return self._send(200, evals_page())
        if self.path.startswith("/api/feedback"):
            return self._send(200, feedback_summary())
        if self.path.startswith("/api/drafts"):
            return self._send(200, {"drafts": load_drafts(), "trial": trial_info()})
        if self.path.startswith("/api/leads"):
            return self._send(200, {"leads": load_leads()})
        if self.path.startswith("/api/state"):
            since = int(self.path.split("since=")[-1]) if "since=" in self.path else 0
            return self._send(200, {k: v for k, v in STATE.items() if k != "log"} |
                              {"log": STATE["log"][since:], "log_len": len(STATE["log"])})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        size = self.headers.get("Content-Length") or "0"
        if not size.isdigit() or int(size) > 1_000_000:
            self.close_connection = True
            return self._send(413, {"error": "too large"})
        raw = self.rfile.read(int(size))
        if self.path == "/login" and host.needs_login() and not host.misconfigured() and not host.standby():
            given = parse_qs(raw.decode("utf-8", "replace")).get("password", [""])[0]
            wrong = host.try_password(given, self.headers.get("X-Real-IP") or self.client_address[0])
            if wrong:
                return self._send(401, host.login_page(wrong), "text/html; charset=utf-8")
            return self._go_home(host.new_cookie())
        if not self._gate():
            return
        if self.path == "/logout":
            return self._go_home(f"{host.COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad request"})
        if self.path == "/api/agent/check":
            res = agent_check()
            return self._send(200 if "error" not in res else 400, res)
        if self.path == "/api/demo/send":
            res = demo_send(body)
            return self._send(200 if "error" not in res else 400, res)
        if self.path.startswith("/api/agent/"):
            res = agent_action(self.path.rsplit("/", 1)[-1], body)
            return self._send(200 if "error" not in res else 400, res)
        if self.path in ("/api/drafts/save", "/api/drafts/send", "/api/drafts/undo", "/api/drafts/reject", "/api/drafts/redraft"):
            res = update_draft(self.path.rsplit("/", 1)[-1], body)
            code = 200 if "error" not in res else (404 if res["error"] == "draft not found" else 400)
            return self._send(code, res)
        if self.path != "/api/run":
            return self._send(404, {"error": "not found"})
        if body.get("auto"):
            if not host.may_work():
                return self._send(409, {"error": "The online copy is the active one. Start the search there."})
            if not _claim_run("auto"):
                return self._send(409, {"error": "a search is already going"})
            con = _db()
            target = max(auto.ready(con) + 3, load_evidence_map()["auto_leads"]["ready"])
            con.close()
            threading.Thread(target=auto_job, args=(target, True), daemon=True).start()
            return self._send(200, {"ok": True})
        with LOCK:
            if STATE["running"]:
                return self._send(409, {"error": "a run is already going"})
            sites = [x.strip() for x in body.get("sites", []) if x.strip() and not x.strip().startswith("#")]
            use_news = bool(body.get("news"))
            if not use_news and not sites:
                return self._send(400, {"error": "add at least one website"})
            STATE.update(running=True, stage="start", log=[], results=[], total=0, current="", mode="")
        threading.Thread(target=run_job, args=(sites, use_news, int(body.get("limit") or 10),
                                               body.get("ai", True)), daemon=True).start()
        self._send(200, {"ok": True})


CLOUD_SECONDS = 15     # how often changes are copied to Supabase


def cloud_syncer():
    """Keep Supabase up to date: every CLOUD_SECONDS, copy the tables that changed."""
    import time
    log = logging.getLogger("scraper")
    turn = 0
    while True:
        turn += 1
        if turn % 4 == 0:
            host.check_active()        # about once a minute: has the online copy taken over?
        if host.may_work() and cloud.enabled() and Path(Settings.from_env().db_path).exists():
            try:
                r = cloud.sync(Settings.from_env().db_path)
                if r.get("changed"):
                    log.info("Supabase: updated %s table(s)", r["changed"])
            except cloud.CloudError as e:
                log.warning("%s", e)
            except Exception as e:
                cloud.STATE["error"] = f"Supabase sync failed ({e.__class__.__name__})"
                log.exception("Supabase sync failed")
        time.sleep(CLOUD_SECONDS)


def _make_schema(path: Path) -> None:
    """Create every table in a new, empty database file."""
    before = os.environ.get("DB_PATH")
    os.environ["DB_PATH"] = str(path)
    try:
        DB(path).conn.close()
        con = _db()
        ag.ensure_schema(con)
        con.commit()
        con.close()
    finally:
        os.environ.pop("DB_PATH") if before is None else os.environ.update(DB_PATH=before)


def _stop(*_):
    raise SystemExit(0)


def main():
    load_env()
    host.prepare()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    cap = Capture()
    cap.setLevel(logging.INFO)
    logging.getLogger("scraper").addHandler(cap)
    if host.hosted() and host.misconfigured():
        print("APP_PASSWORD is missing or too short: the dashboard stays closed and the agent does not start.")
        return ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
    if host.hosted() and cloud.enabled():
        try:
            host.claim(Settings.from_env().db_path)                                                       # from now on the laptop copy rests
            host.first_start(Settings.from_env().db_path, _make_schema)
        except cloud.CloudError as e:
            raise SystemExit(f"Not starting: {e}")                             # Railway tries again
    elif cloud.enabled():
        host.ACTIVE["known"] = False                                           # don't act until we know who is active
        host.check_active()
    signal.signal(signal.SIGTERM, _stop)
    threading.Thread(target=inbox_poller, daemon=True).start()
    threading.Thread(target=auto_finder, daemon=True).start()
    threading.Thread(target=scouter, daemon=True).start()
    threading.Thread(target=cloud_syncer, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0" if host.hosted() else "127.0.0.1", PORT), Handler)
    print("Online copy started" if host.hosted() else f"Open http://localhost:{PORT}  (project: {ROOT})", flush=True)
    try:
        srv.serve_forever()
    finally:
        if host.hosted() and cloud.enabled():        # shutting down for a new version: save the last changes
            try:
                cloud.sync(Settings.from_env().db_path)
            except cloud.CloudError as e:
                print(e, flush=True)


if __name__ == "__main__":
    main()
