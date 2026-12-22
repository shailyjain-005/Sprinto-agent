"""Book Meeting agent (steps 1-16 on docs/agent_component_map.html).

For each customer reply, Gemini decides the next step by calling one of these tools:
  find_free_slots   Google Calendar free/busy + the booking rules (code)        -> free times
  draft_reply       a reply; sent automatically when auto-send is on and every check passes,
                    otherwise kept for the Growth Lead to approve
  book_meeting      books a time the customer picked from times she already approved
  schedule_follow_up  "not now" / no answer: nudge again later
  close_lead        clearly not interested
Questions about Sprinto are answered from config/sprinto_facts.yaml; nothing is handed over.
If the AI is unavailable, the agent tries again by itself.
Code checks every tool call (rules, calendar, approvals) before anything happens.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from . import feedback as fb
from .config import Settings, load_evidence_map, load_facts
from .google import Google, GoogleError
from .zoho import Zoho, ZohoError
from .slots import allowed, find_slots, label
from .drafts import first_name, first_name_from_email, greeting_edited, greeting_name, set_greeting

log = logging.getLogger("scraper.agent")
IST = ZoneInfo("Asia/Kolkata")
GEN_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_TURNS = 6
BACKUP_MODEL = os.environ.get("AGENT_BACKUP_MODEL", "gemini-3.1-flash-lite")      # answers when the main model is busy or over its limit
PAUSE = 1.0              # seconds before a failed tool is tried again

AGENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
  id INTEGER PRIMARY KEY, draft_id INTEGER UNIQUE, company_id INTEGER, company TEXT, customer_email TEXT,
  customer_name TEXT, customer_title TEXT, subject TEXT, status TEXT DEFAULT 'waiting_reply',
  offered TEXT DEFAULT '[]', follow_up_at TEXT, hubspot_contact_id TEXT, last_message_id TEXT,
  booked_at TEXT, meeting TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS conv_events (
  id INTEGER PRIMARY KEY, conv_id INTEGER, at TEXT, kind TEXT, text TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS agent_settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS reply_drafts (
  id INTEGER PRIMARY KEY, conv_id INTEGER, intent TEXT, subject TEXT, body TEXT, ai_body TEXT,
  offered TEXT DEFAULT '[]', book_slot TEXT, in_reply_to TEXT, status TEXT DEFAULT 'draft',
  created_at TEXT, sent_at TEXT, reject_reason TEXT);
CREATE TABLE IF NOT EXISTS processed_messages (gmail_id TEXT PRIMARY KEY, conv_id INTEGER, at TEXT);
"""

TOOLS = [{"functionDeclarations": [
    {"name": "find_free_slots",
     "description": "Find free meeting times in the Growth Lead's Google Calendar that follow the booking rules. "
                    "The customer named one time ('Thursday 3 PM', 'tomorrow at 4'): pass it as exact_time. "
                    "They named a day or a range ('Thursday afternoon'): pass windows. Neither: leave both empty "
                    "to get the next free options. Write every time as the customer's own local time, without Z or an "
                    "offset, and give customer_timezone; the code converts it.",
     "parameters": {"type": "object", "properties": {
         "exact_time": {"type": "string", "description": "Local time in customer_timezone, e.g. 2026-12-24T15:00"},
         "windows": {"type": "array", "items": {"type": "object", "properties": {
             "start": {"type": "string"}, "end": {"type": "string"}}, "required": ["start", "end"]}},
         "customer_timezone": {"type": "string", "description": "IANA zone, e.g. America/New_York. Asia/Kolkata if unknown."}}}},
    {"name": "draft_reply",
     "description": "Write the reply email. It waits for the Growth Lead's approval. Use exact times returned by "
                    "find_free_slots. If the customer proposed one specific free time, set book_slot to it: "
                    "it is booked when she approves the reply.",
     "parameters": {"type": "object", "properties": {
         "intent": {"type": "string", "enum": ["wants_meeting", "picked_time", "question", "not_now", "follow_up"]},
         "body": {"type": "string", "description": "Plain text, starts with 'Hi <first name>,', ends with the signature."},
         "offered_slots": {"type": "array", "items": {"type": "string"}, "description": "ISO start times offered."},
         "book_slot": {"type": "string", "description": "ISO start time to book once she approves (optional)."}},
         "required": ["intent", "body"]}},
    {"name": "book_meeting",
     "description": "Book the meeting now. Only works for a time the customer picked from times already offered "
                    "in an approved, sent reply. Otherwise use draft_reply with book_slot.",
     "parameters": {"type": "object", "properties": {"slot_start": {"type": "string"}}, "required": ["slot_start"]}},
    {"name": "schedule_follow_up",
     "description": "The customer said 'not now' / later, or there is nothing to answer yet: follow up after N days.",
     "parameters": {"type": "object", "properties": {"days": {"type": "integer"}, "reason": {"type": "string"}},
                    "required": ["days", "reason"]}},
    {"name": "close_lead",
     "description": "The customer clearly said they are not interested or asked not to be contacted. "
                    "The code then sends a short, polite thank-you note; do not write one yourself.",
     "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
]}]
FINAL = {"draft_reply", "book_meeting", "schedule_follow_up", "close_lead"}


def _now() -> datetime:
    return datetime.now(IST)


def ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript(AGENT_SCHEMA)
    have = [r[1] for r in con.execute("PRAGMA table_info(conversations)")]
    for col, typ in (("name_by_user", "INTEGER DEFAULT 0"),      # 1 = she typed the name herself
                     ("thread_id", "TEXT"), ("greet_as", "TEXT"),              # the name in her first email's greeting; "" = she used none; NULL = not changed
                     ("retry_at", "TEXT"), ("retry_text", "TEXT"), ("tries", "INTEGER DEFAULT 0")):                     # the Gmail thread this conversation lives in
        if col not in have:
            con.execute(f"ALTER TABLE conversations ADD COLUMN {col} {typ}")
            con.commit()


def get_setting(con, key: str, default: str = "") -> str:
    r = con.execute("SELECT value FROM agent_settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(con, key: str, value: str) -> None:
    con.execute("INSERT INTO agent_settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value))
    con.commit()


def auto_send_on(con) -> bool:
    return get_setting(con, "auto_send", "1") == "1"


def event(con, conv_id: int, kind: str, text: str, data: dict | None = None) -> None:
    con.execute("INSERT INTO conv_events(conv_id, at, kind, text, data) VALUES (?,?,?,?,?)",
                (conv_id, _now().isoformat(timespec="seconds"), kind, text, json.dumps(data or {})))
    con.commit()          # visible on the dashboard right away


def _parse(ts: str) -> datetime:
    d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=IST)


# ── conversations come from sent emails ─────────────────────────────────────
def sync_conversations(con, s: Settings) -> None:
    """Every email that was really sent (today: the trial email) gets a conversation to watch."""
    for d in con.execute("SELECT * FROM drafts WHERE status='sent' AND sent_at IS NOT NULL"):
        if con.execute("SELECT 1 FROM conversations WHERE draft_id=?", (d["id"],)).fetchone():
            continue
        based_on = d["to_email"] if d["company_id"] == 0 else ""
        c = con.execute("SELECT * FROM companies WHERE id=? OR name=? OR domain=?",
                        (d["company_id"], based_on, based_on)).fetchone()
        k = con.execute("SELECT * FROM contacts WHERE company_id=? AND run_id=? AND email IS NOT NULL",
                        (c["id"], c["last_run_id"])).fetchone() if c else None
        to = s.test_recipient if d["company_id"] == 0 else (k["email"] if k else "")
        who = (k["name"] if k else "") or ""
        if d["company_id"] == 0:          # trial: the person is the test recipient, not the lead it was copied from
            who = _name_for(to)
        typed = greeting_name(d["body"]) if greeting_edited(d["body"], d["ai_body"]) else ""
        if typed and typed != first_name(who, to):
            who = typed                   # she corrected the greeting: every later reply uses her version
        con.execute("""INSERT INTO conversations(draft_id, company_id, company, customer_email, customer_name,
                         customer_title, subject, created_at, updated_at, name_by_user, thread_id, greet_as) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (d["id"], c["id"] if c else 0, (c["name"] or c["domain"]) if c else "Trial", to,
                     who, (k["title"] if k else "") or "", d["subject"],
                     d["sent_at"], d["sent_at"], int(bool(typed)), (d["thread_id"] if "thread_id" in d.keys() else "") or "",
                     typed if greeting_edited(d["body"], d["ai_body"]) else None))
        cid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        event(con, cid, "sent", f"First email sent: \"{d['subject']}\"", {"body": d["body"]})
    con.commit()


# ── step 1-3: check Gmail for replies ───────────────────────────────────────
def conversation_for(convs, m: dict):
    """Which conversation does this email belong to? Several can share a subject and a customer, so:
    1. the one living in the same Gmail thread (if that one was deleted: nobody's, it is ignored)
    2. otherwise the newest one that had already started when the email was written."""
    same = [c for c in convs if (c["subject"] or "").strip().lower() in m["subject"].lower()
            and (not c["customer_email"] or c["customer_email"].lower() == m["from"].lower())]
    here = [c for c in same if c["thread_id"] and c["thread_id"] == m.get("thread_id")]
    if here:
        best = max(here, key=lambda c: c["id"])
        return None if best["status"] == "deleted" else best
    def started(c):
        try:
            return not m.get("date") or datetime.fromisoformat(c["created_at"]) <= datetime.fromisoformat(m["date"]) + timedelta(minutes=1)
        except (TypeError, ValueError):
            return True
    return max((c for c in same if c["status"] != "deleted" and started(c)), key=lambda c: c["id"], default=None)


def check_inbox(con, s: Settings) -> dict:
    ensure_schema(con)
    sync_conversations(con, s)
    everyone = con.execute("SELECT * FROM conversations").fetchall()
    subjects = {c["subject"].strip().lower(): c["subject"] for c in everyone if c["status"] != "deleted"}
    if not subjects:
        return {"new_replies": 0, "note": "No sent emails to watch yet."}
    g = Google()
    new = 0
    done = {r[0] for r in con.execute("SELECT gmail_id FROM processed_messages")}
    for subject in subjects.values():
        for m in g.find_replies(subject, skip=done):
            if con.execute("SELECT 1 FROM processed_messages WHERE gmail_id=?", (m["gmail_id"],)).fetchone():
                continue
            c = conversation_for(everyone, m)
            if c is None:
                continue
            con.execute("INSERT INTO processed_messages VALUES (?,?,?)", (m["gmail_id"], c["id"], _now().isoformat()))
            if not c["name_by_user"] and first_name(m.get("from_name") or ""):   # the name they sign their emails with
                con.execute("UPDATE conversations SET customer_name=? WHERE id=?", (m["from_name"], c["id"]))
            con.execute("UPDATE conversations SET last_message_id=?, thread_id=?, updated_at=? WHERE id=?",
                        (m["message_id"], m.get("thread_id") or c["thread_id"], _now().isoformat(), c["id"]))
            event(con, c["id"], "reply_in", m["text"] or "(empty reply)", {"from": m["from"], "date": m["date"]})
            con.commit()
            new += 1
            _answer(con, s, c["id"], m["text"])
    # answers that did not work the first time
    for c in con.execute("SELECT * FROM conversations WHERE status='retrying' AND retry_at <= ?",
                         (_now().isoformat(),)).fetchall():
        _answer(con, s, c["id"], c["retry_text"] or "")
    # 8·b: follow-ups that are due
    for c in con.execute("SELECT * FROM conversations WHERE status='follow_up' AND follow_up_at <= ?",
                         (_now().isoformat(),)).fetchall():
        event(con, c["id"], "note", "Follow-up is due: no new reply.")
        _answer(con, s, c["id"], "(No reply from the customer since our last email. Write a short, friendly follow-up.)")
    con.commit()
    return {"new_replies": new}


def _answer(con, s: Settings, conv_id: int, text: str) -> str:
    """Answer one customer. If it crashes, this one is tried again later and the other customers are still answered."""
    c = con.execute("SELECT * FROM conversations WHERE id=?", (conv_id,)).fetchone()
    try:
        return run_agent(con, s, c, text)
    except Exception as e:
        log.exception("answering conversation %s failed", conv_id)
        now = con.execute("SELECT status FROM conversations WHERE id=?", (conv_id,)).fetchone()[0]
        if now != c["status"] and now in ("booked", "closed", "follow_up", "waiting_reply"):       # already answered: do not answer twice
            event(con, conv_id, "error", f"The customer was answered, but a later step failed ({e.__class__.__name__}).")
            return "done"
        return _try_later(con, c, text, f"something broke: {e.__class__.__name__}")


def delete_conversation(con, conv_id: int) -> dict:
    """Hide a conversation and stop watching it. Kept in the database (status 'deleted'), so the sent
    email does not come back as a new conversation. Calendar events and Zoho CRM records are not touched."""
    c = con.execute("SELECT * FROM conversations WHERE id=?", (conv_id,)).fetchone()
    if not c:
        return {"error": "Conversation not found."}
    con.execute("UPDATE conversations SET status='deleted', updated_at=? WHERE id=?", (_now().isoformat(), conv_id))
    con.execute("UPDATE reply_drafts SET status='rejected' WHERE conv_id=? AND status='draft'", (conv_id,))
    event(con, conv_id, "note", "You deleted this conversation")
    con.commit()
    return {"ok": True}


def simulate_reply(con, s: Settings, conv_id: int, text: str) -> None:
    """Testing aid: run the agent on a typed reply as if it came from Gmail."""
    c = con.execute("SELECT * FROM conversations WHERE id=?", (conv_id,)).fetchone()
    event(con, conv_id, "reply_in", text, {"from": c["customer_email"], "simulated": True})
    con.commit()
    run_agent(con, s, c, text)


# ── step 4-7: context + agent loop ──────────────────────────────────────────
def crm_context(con, c, s: Settings) -> dict:
    try:
        hs = Zoho()
        first, _, last = (c["customer_name"] or "").partition(" ")
        ctx = hs.context(c["customer_email"], first, last, c["company"], c["customer_title"])
        con.execute("UPDATE conversations SET hubspot_contact_id=? WHERE id=?", (ctx["contact_id"], c["id"]))
        return ctx
    except ZohoError as e:
        return {"error": str(e)}


def history(con, conv_id: int) -> str:
    lines = []
    for e in con.execute("SELECT * FROM conv_events WHERE conv_id=? AND kind IN ('sent','reply_in','reply_sent','booked') ORDER BY id",
                         (conv_id,)):
        d = json.loads(e["data"] or "{}")
        who = {"sent": "WE SENT", "reply_in": "CUSTOMER", "reply_sent": "WE SENT", "booked": "BOOKED"}[e["kind"]]
        lines.append(f"[{e['at'][:16]}] {who}: {d.get('body') or e['text']}")
    return "\n\n".join(lines)


def build_prompt(c, hs: dict, offered: list[str], examples: list[dict], rules: dict, fixed_rules: list[str]) -> str:
    now = _now()
    offered_txt = "\n".join(f"- {o} ({label(_parse(o))})" for o in offered) or "(none yet)"
    past = "\n".join(_example(r) for r in examples) or "(none yet)"
    return f"""You are Sprinto's meeting-booking assistant, working for the Growth Lead. Sprinto automates the work of
getting and staying audit-ready (SOC 2, ISO 27001, GDPR). You handle the whole conversation yourself: answer
the customer's questions from SPRINTO FACTS and turn their interest into a booked 30-minute call.
Nobody else will answer this customer, so every question gets a reply from you.

Now: {now.strftime('%A %d %B %Y, %H:%M')} IST (Asia/Kolkata).

BOOKING RULES (code enforces them; always get times from find_free_slots, never invent times):
- {rules['meeting_minutes']}-minute calls, {', '.join(rules['days'])}, {rules['day_start']}-{rules['day_end']} IST, never back to back.

REPLY RULES (fixed):
{chr(10).join('- ' + r for r in fixed_rules)}

SPRINTO FACTS (from sprinto.com; the only things you may say about Sprinto):
{load_facts()}

HOW TO DECIDE:
- Names one time for a call -> find_free_slots with exact_time. Free: draft_reply with book_slot. Not free: say it does not
  work and offer the other times.
- Wants a call and names a day or a range -> find_free_slots with those windows -> draft_reply offering 2-3 times.
- Picks one of the times already offered (listed below) -> book_meeting with that exact time.
- Wants a call, no time -> find_free_slots with no windows -> draft_reply offering 2-3 times.
- Any question (product, comparison, price, timeline, security, legal), or an objection with a question in it ->
  find_free_slots with no windows, then draft_reply with intent "question": answer first, using the 2-3 facts that
  fit best, then offer a call with 2 times. Never close a lead that asked a question.
- The facts do not answer it -> say plainly that you do not have that detail to hand and it can be covered on the
  call, answer whatever part you can, and offer 2 times. Do not guess.
- Asks for customer names, references or an industry -> say you do not have names to share by email and it can be covered on
  the call. Never say which kinds of companies or industries use Sprinto, except what the facts say.
- Several questions in one email -> address every one. Name the part you do not have the detail for; never skip it silently.
- Price quotes, discounts, refunds, contract terms -> say these are worked out on the call, and do not explain or hint at them. Never say yes or no to a discount or
  a contract term, and never say whether discounts exist.
- Not the right person, or points to a colleague -> draft_reply: thank them, then ask if they could introduce you to that
  colleague or share their email. Offer no times: this person will not join a call.
- Already has a booked call and just confirms or says thanks -> draft_reply with one short, friendly line. Offer no times.
- Has a booked call and wants another time -> find_free_slots for the new time -> draft_reply with book_slot. The code moves the call.
- Unclear or empty message -> draft_reply with one short, friendly question about what they need.
- Unhappy customer -> draft_reply: apologise once, briefly, and answer or fix what they raised.
- When you offer times, use the first ones from find_free_slots (they already mix morning and afternoon). A line inviting
  the customer to suggest another time is added for you, so do not write one.
- No free times or the calendar fails -> still draft_reply, and ask which day and time suits them.
- "Not now", "next quarter", out of office -> schedule_follow_up (no email needed now).
- Clearly not interested (no thanks, not a priority, already have a tool, stop emailing) -> close_lead.
  A short thank-you note is sent for you, so do not draft one.
Finish with exactly one of: draft_reply, book_meeting, schedule_follow_up, close_lead.

CUSTOMER: {c['customer_name'] or 'unknown'} ({c['customer_title'] or 'role unknown'}) at {c['company']}, email {c['customer_email']}
ZOHO CRM: {json.dumps(hs)[:800]}
TIMES ALREADY OFFERED IN APPROVED, SENT REPLIES:
{offered_txt}

CONVERSATION SO FAR:
{{history_placeholder}}

HOW THE GROWTH LEAD CORRECTED SIMILAR REPLIES BEFORE (follow her style; the rules above still win):
{past}"""


def _example(r: dict) -> str:
    if r["action"] == "rejected":
        return f"- [{r['role']}] She REJECTED: {r['reason'] or 'no reason'}. Draft was:\n{fb._indent(r['ai_body'])}"
    if r["action"] == "approved":
        return f"- [{r['role']}] She approved as written:\n{fb._indent(r['ai_body'])}"
    return f"- [{r['role']}] AI wrote:\n{fb._indent(fb.strip_signature(r['ai_body']))}\n  She changed it to:\n{fb._indent(fb.strip_signature(r['final_body']))}"


def _portable(content: dict) -> dict:
    """One model cannot read another model's private thinking marks: replace them with Google's documented placeholder."""
    return content | {"parts": [p | {"thoughtSignature": "skip_thought_signature_validator"} if "functionCall" in p else
                                {k: v for k, v in p.items() if k != "thoughtSignature"} for p in content.get("parts", [])]}


def gemini(s: Settings, system: str, contents: list) -> dict:
    model = s.gemini_model
    for attempt in range(4):
        r = requests.post(GEN_URL.format(model=model), timeout=90,
                          headers={"x-goog-api-key": s.gemini_api_key, "Content-Type": "application/json"},
                          json={"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
                                "tools": TOOLS, "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
                                "generationConfig": {"temperature": 0.2}})
        if r.status_code in (429, 500, 503) and attempt < 3:
            if BACKUP_MODEL and model != BACKUP_MODEL:
                model = BACKUP_MODEL           # it has its own limit, so the customer does not have to wait
                log.info("The AI model is busy (%s), using %s", r.status_code, model)
                contents = [_portable(c) for c in contents]
            else:
                time.sleep(3 * (attempt + 1))  # busy model: wait and try again
            continue
        break
    if r.status_code >= 400:
        raise RuntimeError(f"Gemini {r.status_code}: {r.text[:200]}")
    return r.json()["candidates"][0]["content"]


def run_agent(con, s: Settings, c, reply_text: str) -> str:
    """Steps 4-10 (+8a/8b, 13): returns the final tool the agent chose."""
    em = load_evidence_map()
    rules, fixed = em["booking"], em["booking"]["reply_rules"]
    hs = crm_context(con, c, s)
    event(con, c["id"], "tool", "Looked up the customer in Zoho CRM" if "error" not in hs else f"Zoho CRM skipped: {hs['error']}", hs)
    _crm(c, lambda h, cid: h.log_note(cid, f"Reply received from {c['customer_email']}:\n{reply_text[:1500]}"))
    offered = json.loads(c["offered"] or "[]")
    q = {"role": "Reply", "signals": [], "embedding": None, "context": f"Customer reply: {reply_text[:500]}"}
    q["embedding"] = fb.embed(q["context"], s.gemini_api_key)
    examples = fb.retrieve(con, q, em["feedback"]["retrieve_k"], kind="reply")
    if examples:
        event(con, c["id"], "tool", f"Used {len(examples)} past correction(s) from you",
              {"from": [f"{e['company']}: {e['action']}" for e in examples]})
    system = build_prompt(c, hs, offered, examples, rules, fixed).replace("{history_placeholder}", history(con, c["id"]))
    contents = [{"role": "user", "parts": [{"text": f"New customer reply:\n\"\"\"\n{reply_text}\n\"\"\"\nDecide the next step."}]}]
    state = {"found": []}
    con.execute("UPDATE conversations SET retry_at=NULL WHERE id=?", (c["id"],))
    if not s.gemini_api_key:
        return _try_later(con, c, reply_text, "the Gemini key is missing")
    for _ in range(MAX_TURNS):
        try:
            content = gemini(s, system, contents)
        except Exception as e:
            event(con, c["id"], "error", f"Gemini failed: {e}")
            return _try_later(con, c, reply_text, "the AI was not available")
        contents.append(content)
        calls = [p["functionCall"] for p in content.get("parts", []) if "functionCall" in p]
        if not calls:
            contents.append({"role": "user", "parts": [{"text": "Call one of the tools."}]})
            continue
        responses = []
        for call in calls:
            name, args = call["name"], call.get("args", {}) or {}
            if name == "find_free_slots":
                res = _tool_find(con, c, args, state, rules)
            elif name in FINAL:
                res = _final(con, c, name, args, state, s, rules)
                if res.get("done"):
                    con.execute("UPDATE conversations SET retry_text=NULL, tries=0 WHERE id=?", (c["id"],))
                    con.commit()
                    return name
            else:
                res = {"error": f"unknown tool {name}"}
            responses.append({"functionResponse": {"name": name, "response": res}})
        contents.append({"role": "user", "parts": responses})
    return _try_later(con, c, reply_text, "no answer passed every check")


def _try_later(con, c, reply_text: str, why: str) -> str:
    """The agent could not answer now: it tries again by itself after 2, 4, 8 ... up to 60 minutes."""
    tries = (con.execute("SELECT tries FROM conversations WHERE id=?", (c["id"],)).fetchone()[0] or 0) + 1
    wait = min(2 ** tries, 60)
    con.execute("UPDATE conversations SET status='retrying', retry_at=?, retry_text=?, tries=?, updated_at=? WHERE id=?",
                ((_now() + timedelta(minutes=wait)).isoformat(), reply_text, tries, _now().isoformat(), c["id"]))
    event(con, c["id"], "error", f"Could not answer yet ({why}). The agent tries again in {wait} minutes.")
    con.commit()
    return "retry"


# ── tools (code checks every call) ──────────────────────────────────────────
def _busy(rules) -> list:
    now, error = _now(), None
    for attempt in range(2):                       # a timeout is often gone a second later
        try:
            return Google().busy(now, now + timedelta(days=rules["look_ahead_days"] + 1))
        except Exception as e:
            error = e
            if _no_permission(e):
                break
            if attempt == 0:
                time.sleep(PAUSE)
    raise error if isinstance(error, GoogleError) else GoogleError(f"the calendar did not answer ({error.__class__.__name__})")


def _no_permission(e: Exception) -> bool:
    """Trying again cannot help: the sign-in expired or the permission was taken away."""
    return bool(re.search(r"Google said 40[13]|sign-in expired|not connected", str(e)))


def _local(ts: str, tz: str) -> datetime:
    """The customer's local time. The AI sometimes adds a wrong 'Z' to it, so only the time zone it names counts."""
    d = datetime.fromisoformat(ts.strip().replace("Z", "").removesuffix("+00:00"))
    if d.tzinfo:
        return d
    try:
        return d.replace(tzinfo=ZoneInfo(tz or "Asia/Kolkata"))
    except Exception:
        return d.replace(tzinfo=IST)


def _tool_find(con, c, args, state, rules) -> dict:
    try:
        busy = _busy(rules)
    except GoogleError as e:
        event(con, c["id"], "error", f"Calendar check failed: {e}")
        return {"error": str(e)}
    windows, tz = [], args.get("customer_timezone") or ""
    try:
        exact = _local(args["exact_time"], tz) if args.get("exact_time") else None
    except ValueError:
        exact = None
    if exact and exact < _now() + timedelta(days=60) and allowed(exact, rules, busy, _now()) is None:
        state["found"].append(exact.isoformat())
        event(con, c["id"], "tool", f"Checked Google Calendar: {label(exact, tz)} is free", {"slots": [label(exact, tz)]})
        return {"asked_time_is_free": True, "start": exact.isoformat(), "label": label(exact, tz),
                "next_step": "They already chose this time: call draft_reply with book_slot set to this start. Do not offer other times."}
    if exact:
        windows.append((exact, exact + timedelta(minutes=rules["meeting_minutes"])))
    for w in args.get("windows") or []:
        try:
            start, end = _local(w["start"], tz), _local(w["end"], tz)
            windows.append((start, max(end, start + timedelta(minutes=rules["meeting_minutes"]))))     # "at 4" = the call that starts at 4
        except Exception:
            pass
    slots = find_slots(rules, busy, _now(), windows=windows or None)
    if windows and not slots:
        alt = find_slots(rules, busy, _now())
        state["found"] += [x.isoformat() for x in alt]
        event(con, c["id"], "tool", "Checked Google Calendar: asked-for time not free; found other options",
              {"slots": [label(x, args.get("customer_timezone")) for x in alt]})
        return {"requested_times_free": False, "other_free_slots": [{"start": x.isoformat(), "label": label(x, args.get("customer_timezone"))} for x in alt]}
    state["found"] += [x.isoformat() for x in slots]
    event(con, c["id"], "tool", f"Checked Google Calendar: {len(slots)} free slot(s) that follow the rules",
          {"slots": [label(x, args.get("customer_timezone")) for x in slots]})
    return {"free_slots": [{"start": x.isoformat(), "label": label(x, args.get("customer_timezone"))} for x in slots]}


def _same(a: str, b: str) -> bool:
    try:
        return _parse(a) == _parse(b)
    except Exception:
        return False


def _final(con, c, name, args, state, s: Settings, rules) -> dict:
    cid = c["id"]
    if name == "draft_reply":
        body = (args.get("body") or "").strip()
        offered = [o for o in (args.get("offered_slots") or [])]
        bad = [o for o in offered + ([args["book_slot"]] if args.get("book_slot") else [])
               if not any(_same(o, f) for f in state["found"])]
        if bad:
            return {"error": "Use only exact start times returned by find_free_slots.", "not_found": bad}
        body = set_greeting(body, greet_name(c))
        intent = args.get("intent", "")
        if args.get("book_slot"):
            body = confirmation_body(c, _parse(args["book_slot"]), rules["meeting_minutes"],
                                     get_setting(con, "signer_name").strip())
            intent = "confirm"
        problems = reply_rule_problems(body, 110 if intent == "question" else 80)
        if intent != "confirm":
            problems += invented_claims(body, load_facts() + "\n" + history(con, cid))
        if problems:
            return {"error": "Fix these rules: " + "; ".join(problems)}
        if intent != "confirm" and (offered or re.search(r"\bIST\b", body)):
            body = invite_other_times(body, rules)
        subject = c["subject"] if c["subject"].lower().startswith("re:") else f"Re: {c['subject']}"
        signer = get_setting(con, "signer_name").strip()
        auto = auto_send_on(con) and bool(signer)
        if auto:
            body = re.sub(r"(\bthe )?\[your name\]", _nice_name(signer), body, flags=re.I)
        cur = con.execute("""INSERT INTO reply_drafts(conv_id, intent, subject, body, ai_body, offered, book_slot,
                         in_reply_to, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (cid, intent, subject, body, body, json.dumps(offered),
                     args.get("book_slot") or None, c["last_message_id"] or "", _now().isoformat()))
        con.execute("UPDATE conversations SET status='waiting_you', updated_at=? WHERE id=?", (_now().isoformat(), cid))
        _crm(c, lambda h, hid: h.set_status(hid, "replied"))
        if auto:
            event(con, cid, "decision", "Wrote a reply; every check passed, so it is sent automatically", {"intent": args.get("intent")})
            res = send_reply(con, s, cur.lastrowid, subject, body, by="agent")
            if res.get("error"):     # could not send: leave it for her to approve
                con.execute("UPDATE conversations SET status='waiting_you', updated_at=? WHERE id=?", (_now().isoformat(), cid))
                event(con, cid, "error", f"Automatic send failed, so it waits for you: {res['error']}")
            return {"done": True, "tool": name}
        event(con, cid, "decision", ("Drafted a reply for your approval" if not auto_send_on(con)
                                     else "Drafted a reply; not sent automatically because your name is not set on the dashboard")
              + (f" (will book {label(_parse(args['book_slot']))} when you send it)" if args.get("book_slot") else ""),
              {"intent": args.get("intent")})
        return {"done": True, "tool": name}
    if name == "book_meeting":
        slot = args.get("slot_start", "")
        offered = json.loads(c["offered"] or "[]")
        if not any(_same(slot, o) for o in offered):
            return {"error": "That time was not offered in an approved reply. Use find_free_slots and draft_reply with book_slot."}
        res = book(con, s, c, _parse(slot), rules, how="automatically (customer picked an approved time)")
        if res.get("stop"):          # trying again cannot help: keep the confirmation ready, tell her, send nothing
            signer = get_setting(con, "signer_name").strip()
            body = confirmation_body(c, _parse(slot), rules["meeting_minutes"], signer)
            con.execute("""INSERT INTO reply_drafts(conv_id, intent, subject, body, ai_body, offered, book_slot, in_reply_to, created_at)
                           VALUES (?,?,?,?,?,?,?,?,?)""", (cid, "confirm", c["subject"] if c["subject"].lower().startswith("re:") else f"Re: {c['subject']}",
                                                           body, body, "[]", slot, c["last_message_id"] or "", _now().isoformat()))
            con.execute("UPDATE conversations SET status='waiting_you', updated_at=? WHERE id=?", (_now().isoformat(), cid))
            event(con, cid, "error", "Not booked: Google Calendar refused, and trying again will not help. Reconnect Google, "
                                     "then press Send reply to book it. Nothing was sent to the customer.")
            return {"done": True, "tool": name}
        if not res.get("ok"):
            return {"error": res["error"]}
        _send_confirmation(con, s, con.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone(),
                           _parse(slot), rules)
        return {"done": True, "tool": name}
    if name == "schedule_follow_up":
        days = max(1, min(int(args.get("days") or rules["follow_up_after_days"]), 120))
        when = (_now() + timedelta(days=days)).replace(hour=11, minute=0, second=0, microsecond=0)
        while when.weekday() >= 5:          # follow-ups go out on weekdays
            when += timedelta(days=1)
        con.execute("UPDATE conversations SET status='follow_up', follow_up_at=?, updated_at=? WHERE id=?",
                    (when.isoformat(), _now().isoformat(), cid))
        event(con, cid, "decision", f"Will follow up on {when.strftime('%a %d %b')}: {args.get('reason', '')}")
        _crm(c, lambda h, hid: (h.set_status(hid, "not_now"),
                                     h.log_note(hid, f"Agent: follow up on {when.date()}. {args.get('reason', '')}")))
        return {"done": True, "tool": name}
    if name == "close_lead":
        already = con.execute("SELECT 1 FROM reply_drafts WHERE conv_id=? AND intent='goodbye' AND status='sent'",
                              (cid,)).fetchone()
        con.execute("UPDATE conversations SET status='closed', updated_at=? WHERE id=?", (_now().isoformat(), cid))
        event(con, cid, "decision", f"Not interested, so the lead is closed: {args.get('reason', '')}")
        _crm(c, lambda h, hid: (h.set_status(hid, "not_interested"), h.log_note(hid, f"Agent closed the lead: {args.get('reason', '')}")))
        if not already:          # one thank-you note per conversation, never more
            _send_goodbye(con, s, c)
        return {"done": True, "tool": name}
    return {"error": "unknown"}


def _name_for(email: str) -> str:
    """Full name seen in your Gmail for this address, else the first name from the address itself."""
    try:
        return Google().display_name(email) or first_name_from_email(email)
    except Exception:
        return first_name_from_email(email)


def greet_name(c) -> str:
    """The name every reply opens with: the one in her first email, so all emails in a conversation match."""
    used = c["greet_as"] if "greet_as" in c.keys() else None
    return used if used is not None else first_name(c["customer_name"], c["customer_email"])


def goodbye_body(c, signer: str) -> str:
    """The polite note sent when a customer is not interested. Written by code, so it is always the same tone."""
    company = c["company"] if c["company"] and c["company"] != "Trial" else ""
    return set_greeting("\n\n".join([
        "Hi,",
        "Thank you for taking the time to reply, I really appreciate it.",
        "No worries at all. Whenever the timing feels right, just reply to this email and we can pick it up from there.",
        f"Wishing you and the {company} team all the best!" if company else "Wishing you all the best!",
        f"{_nice_name(signer) or '[Your name]'}\nGrowth Lead, Sprinto",
    ]), greet_name(c))


def _long_time(dt: datetime) -> str:
    """'Wednesday, 30 December at 10:00 AM IST'."""
    ist = dt.astimezone(ZoneInfo("Asia/Kolkata"))
    return ist.strftime("%A, %-d %B at %-I:%M %p IST")


_INVITE_LINE = ("You'll get a Google Calendar invite with the Google Meet link in a moment. If the time stops working "
                "for you, just reply to this email and I'll find another slot.")


def with_meet_link(body: str, meet: str) -> str:
    """Put the Meet link in the email itself, so the customer has it even if Google's invite is filtered."""
    if not meet or meet in body:
        return body
    return body.replace(_INVITE_LINE, f"Google Meet link: {meet}\n\nA Google Calendar invite is on its way too. "
                        "If the time stops working for you, just reply to this email and I'll find another slot.")


def confirmation_body(c, start: datetime, minutes: int, signer: str, meet: str = "") -> str:
    """Sent right after the agent books the time the customer picked. Written by code, so the time
    in the email is always exactly the time in the calendar."""
    body = set_greeting("\n\n".join([
        "Hi,",
        f"Sure! Your meeting is booked for {_long_time(start)} ({minutes} minutes).",
        _INVITE_LINE,
        "Looking forward to speaking with you!",
        f"{_nice_name(signer) or '[Your name]'}\nGrowth Lead, Sprinto",
    ]), greet_name(c))
    return with_meet_link(body, meet)


def _send_confirmation(con, s: Settings, c, start: datetime, rules: dict) -> None:
    """Confirmation email: sent automatically when auto-send is on and your name is set, otherwise left for you."""
    cid = c["id"]
    signer = get_setting(con, "signer_name").strip()
    meet = (json.loads(c["meeting"]) if c["meeting"] else {}).get("meet", "")
    body = confirmation_body(c, start, rules["meeting_minutes"], signer, meet)
    subject = c["subject"] if c["subject"].lower().startswith("re:") else f"Re: {c['subject']}"
    cur = con.execute("""INSERT INTO reply_drafts(conv_id, intent, subject, body, ai_body, offered, in_reply_to, created_at)
                         VALUES (?,?,?,?,?,?,?,?)""", (cid, "confirm", subject, body, body, "[]",
                                                       c["last_message_id"] or "", _now().isoformat()))
    con.commit()
    if auto_send_on(con) and signer:
        res = send_reply(con, s, cur.lastrowid, subject, body, by="agent")
        if res.get("error"):
            event(con, cid, "error", f"Could not send the booking confirmation, so it waits for you: {res['error']}")
    else:
        event(con, cid, "decision", "Wrote a booking confirmation for you to send"
              + ("" if auto_send_on(con) else " (auto-send is off)"))


def _nice_name(name: str) -> str:
    """'shaily jain' -> 'Shaily Jain' for the signature."""
    return " ".join(w[:1].upper() + w[1:] for w in (name or "").split())


def _send_goodbye(con, s: Settings, c) -> None:
    """Thank-you note: sent automatically when auto-send is on and your name is set, otherwise left for you."""
    cid = c["id"]
    signer = get_setting(con, "signer_name").strip()
    body = goodbye_body(c, signer)
    subject = c["subject"] if c["subject"].lower().startswith("re:") else f"Re: {c['subject']}"
    cur = con.execute("""INSERT INTO reply_drafts(conv_id, intent, subject, body, ai_body, offered, in_reply_to, created_at)
                         VALUES (?,?,?,?,?,?,?,?)""", (cid, "goodbye", subject, body, body, "[]",
                                                       c["last_message_id"] or "", _now().isoformat()))
    if auto_send_on(con) and signer:
        res = send_reply(con, s, cur.lastrowid, subject, body, by="agent")
        if res.get("error"):
            event(con, cid, "error", f"Could not send the thank-you note, so it waits for you: {res['error']}")
    else:
        event(con, cid, "decision", "Wrote a short thank-you note for you to send"
              + ("" if auto_send_on(con) else " (auto-send is off)"))
    con.commit()


def invite_other_times(body: str, rules: dict) -> str:
    """Add 'If none of these work, tell me a time that suits you' just above the sign-off."""
    def clock(t): return datetime.strptime(t, "%H:%M").strftime("%-I:%M %p").replace(":00", "")
    days = "weekdays" if rules["days"] == ["Mon", "Tue", "Wed", "Thu", "Fri"] else ", ".join(rules["days"])
    line = f"If none of these work, just tell me a time that suits you, {days} {clock(rules['day_start'])} to {clock(rules['day_end'])} IST."
    if line in body:
        return body
    m = re.search(r"\n\s*((best|thanks|thank you|regards|cheers|kind regards|best regards|warm regards),?\s*\n\s*)?[^\n]+\n\s*growth lead, sprinto\s*$", body, re.I)
    return f"{body[:m.start()].rstrip()}\n\n{line}\n\n{body[m.start():].strip()}" if m else body


_AMOUNT = re.compile(r"(\d[\d,.]*)(?:\s*(?:-|–|to)\s*(\d[\d,.]*))?\s*-?\s*(?:%|\+|percent|times|x\b|weeks?|months?|days?|hours?|years?|"
                     r"customers|companies|countries|frameworks|integrations|tools|auditors)", re.I)


def invented_claims(body: str, known: str) -> list[str]:
    """Prices, and numbers about Sprinto that are neither in the facts file nor in the conversation."""
    out = []
    if re.search(r"[$₹€£]\s?\d|\b\d[\d,.]*\s?(usd|inr|eur|gbp|dollars|rupees|lakhs?)\b", body, re.I):
        out.append("do not state any price or amount of money")
    have = {n.rstrip(".,").replace(",", "") for n in re.findall(r"\d[\d,.]*", known)}
    bad = [n for m in _AMOUNT.finditer(body) for n in m.groups() if n and n.rstrip(".,").replace(",", "") not in have]
    if bad:
        out.append(f"these numbers are not in SPRINTO FACTS, remove them: {', '.join(bad)}")
    return out


def reply_rule_problems(body: str, limit: int = 80) -> list[str]:
    out = []
    if not re.match(r"(hi|hello|dear|hey)\b", body, re.I):
        out.append("start with 'Hi <name>,'")
    if len(fb.strip_signature(body).split()) > limit:
        out.append(f"at most {limit - 10} words")
    if not re.search(r"growth lead, sprinto\s*$", body.strip(), re.I):
        out.append('end with the signature "[Your name]" / "Growth Lead, Sprinto"')
    if re.search(r"\b(sprinto|we)\b[^.?!]{0,30}\b(issue|grant|award|give you)\w*\b[^.?!]{0,30}(certif|soc ?2|iso)", body, re.I):
        out.append("never say Sprinto issues certificates")
    return out


# ── step 13-14: book + update Zoho CRM ───────────────────────────────────────
def book(con, s: Settings, c, start: datetime, rules: dict, how: str) -> dict:
    end = start + timedelta(minutes=rules["meeting_minutes"])
    old = json.loads(c["meeting"]) if c["meeting"] else {}          # already has a call: this moves it
    try:
        busy = _busy(rules)
    except GoogleError as e:
        return {"error": f"Calendar check failed: {e}", "stop": _no_permission(e)}
    if old.get("start"):
        o0 = _parse(old["start"])
        busy = [b for b in busy if (b[0], b[1]) != (o0, o0 + timedelta(minutes=rules["meeting_minutes"]))]
    why = allowed(start, rules, busy, _now())        # re-check right before booking
    if why:
        event(con, c["id"], "error", f"Could not book {label(start)}: {why}")
        return {"error": f"That time can no longer be booked: {why}. Offer new times."}
    try:
        ev = Google().book(start, end, f"Sprinto <> {c['company']}: 30-min intro",
                           f"Intro call with {c['customer_name'] or c['customer_email']} ({c['company']}).\nBooked by the Sprinto assistant.",
                           c["customer_email"])
    except Exception as e:
        return {"error": str(e) or e.__class__.__name__, "stop": _no_permission(e)}
    if old.get("event_id"):
        try:
            Google().cancel(old["event_id"])
            event(con, c["id"], "tool", f"Cancelled the earlier call ({label(_parse(old['start']))}), because it moved")
        except Exception as e:
            event(con, c["id"], "error", f"The call moved, but the old one is still in your calendar: please delete {label(_parse(old['start']))}. ({str(e)[:80]})")
    con.execute("UPDATE conversations SET status='booked', booked_at=?, meeting=?, updated_at=? WHERE id=?",
                (start.isoformat(), json.dumps(ev | {"start": start.isoformat()}), _now().isoformat(), c["id"]))
    event(con, c["id"], "booked", f"Meeting booked {how}: {label(start)}", ev | {"body": f"Meeting booked for {label(start)}"})
    known = _crm(c, lambda h, hid: (h.set_status(hid, "meeting_booked"),
                            h.log_meeting(hid, start, end, f"Sprinto <> {c['company']}: 30-min intro", ev.get("meet", "")),
                                h.log_note(hid, f"Meeting booked: {label(start)}. Meet: {ev.get('meet', '')}")))
    if not known:
        event(con, c["id"], "error", f"The call is booked, but Zoho CRM could not be updated. Please set {c['company']} to \"meeting booked\" there.")
    con.commit()
    return {"ok": True, "event": ev}


def _crm(c, fn) -> bool:
    """Best effort: the agent keeps working if Zoho CRM is not connected. False = it was not updated."""
    try:
        h = Zoho()
        cid = c["hubspot_contact_id"] if "hubspot_contact_id" in c.keys() and c["hubspot_contact_id"] else \
            h.ensure_contact(c["customer_email"], company=c["company"])["id"]
        fn(h, cid)
        return True
    except (ZohoError, Exception) as e:   # never block a reply on the CRM
        log.warning("Zoho CRM step skipped: %s", e)
        return False


# ── step 11-12: the Growth Lead approves, edits or rejects a reply ──────────
def approve_reply(con, s: Settings, draft_id: int, subject: str, body: str) -> dict:
    return send_reply(con, s, draft_id, subject, body, by="you")


def send_reply(con, s: Settings, draft_id: int, subject: str, body: str, by: str = "you") -> dict:
    """Send a reply draft. by='you': she pressed Send (counts as feedback). by='agent': auto-send."""
    from .mailer import SendError, send_trial_email
    d = con.execute("SELECT * FROM reply_drafts WHERE id=?", (draft_id,)).fetchone()
    if not d or d["status"] != "draft":
        return {"error": "This reply is not waiting for approval."}
    c = con.execute("SELECT * FROM conversations WHERE id=?", (d["conv_id"],)).fetchone()
    con.execute("UPDATE reply_drafts SET subject=?, body=? WHERE id=?", (subject, body, draft_id))
    booked = None
    if d["book_slot"]:   # book first: the email never says "booked" unless it really is
        booked = book(con, s, c, _parse(d["book_slot"]), load_evidence_map()["booking"],
                      how="automatically" if by == "agent" else "after your approval")
        if booked.get("error"):
            con.commit()
            return {"error": f"Could not book that time, so nothing was sent: {booked['error']}"}
        c = con.execute("SELECT * FROM conversations WHERE id=?", (c["id"],)).fetchone()
        body = with_meet_link(body, (booked.get("event") or {}).get("meet", ""))
        con.execute("UPDATE reply_drafts SET body=? WHERE id=?", (body, draft_id))
    try:      # locked to the allow list inside send_trial_email
        for attempt in range(2):
            try:
                sent_id = send_trial_email(s, c["customer_email"], subject, body,
                                           {"In-Reply-To": d["in_reply_to"], "References": d["in_reply_to"]},
                                           thread_id=c["thread_id"] or "") or ""
                break
            except SendError as e:            # Gmail refused it because it was busy, so it did not go out: try once more
                if attempt or not re.search(r"Google said (429|503)", str(e)):
                    raise
                time.sleep(PAUSE)
    except SendError as e:
        return {"error": str(e)}
    if sent_id.startswith("gmail:"):   # our own reply sits in the same Gmail: never treat it as the customer's
        con.execute("INSERT OR IGNORE INTO processed_messages VALUES (?,?,?)",
                    (sent_id[6:], c["id"], _now().isoformat()))
    offered = json.loads(c["offered"] or "[]") + json.loads(d["offered"] or "[]")
    con.execute("UPDATE reply_drafts SET status='sent', sent_at=? WHERE id=?", (_now().isoformat(), draft_id))
    con.execute("UPDATE conversations SET status='waiting_reply', offered=?, updated_at=? WHERE id=?",
                (json.dumps(offered), _now().isoformat(), c["id"]))
    if d["intent"] == "goodbye":
        con.execute("UPDATE conversations SET status='closed', updated_at=? WHERE id=?", (_now().isoformat(), c["id"]))
    upcoming = json.loads(c["meeting"]).get("start") if c["meeting"] else None
    if d["intent"] == "confirm" or booked or (d["intent"] != "goodbye" and upcoming and _parse(upcoming) > _now()):   # the meeting is booked: nothing more to wait for
        con.execute("UPDATE conversations SET status='booked', updated_at=? WHERE id=?", (_now().isoformat(), c["id"]))
    if by == "agent":
        event(con, c["id"], "reply_sent", {"goodbye": "The agent sent a thank-you note automatically",
                                           "confirm": "The agent sent the booking confirmation automatically"}
              .get(d["intent"], "The agent sent this reply automatically"), {"body": body})
        res = {}
    else:
        event(con, c["id"], "reply_sent", "You approved and sent the reply", {"body": body})
        res = _capture(con, s, d, c, subject, body, "approved")
    _crm(c, lambda h, hid: h.log_note(hid, f"Reply sent:\n{body[:1500]}"))
    if booked:
        res["booking"] = "booked"
    con.commit()
    return {"ok": True} | res


def reject_reply(con, s: Settings, draft_id: int, reason: str) -> dict:
    d = con.execute("SELECT * FROM reply_drafts WHERE id=?", (draft_id,)).fetchone()
    if not d or d["status"] != "draft":
        return {"error": "This reply is not waiting for approval."}
    c = con.execute("SELECT * FROM conversations WHERE id=?", (d["conv_id"],)).fetchone()
    con.execute("UPDATE reply_drafts SET status='rejected', reject_reason=? WHERE id=?", (reason, draft_id))
    con.execute("UPDATE conversations SET status='handed_to_you', updated_at=? WHERE id=?", (_now().isoformat(), c["id"]))
    event(con, c["id"], "decision", f"You rejected the agent's reply: {reason or 'no reason'}")
    res = _capture(con, s, d, c, d["subject"], d["body"], "rejected", reason)
    con.commit()
    return {"ok": True} | res


def redraft(con, s: Settings, conv_id: int) -> str:
    """Run the agent again on the latest customer reply (after a rejection)."""
    c = con.execute("SELECT * FROM conversations WHERE id=?", (conv_id,)).fetchone()
    last = con.execute("SELECT text FROM conv_events WHERE conv_id=? AND kind='reply_in' ORDER BY id DESC LIMIT 1",
                       (conv_id,)).fetchone()
    con.execute("UPDATE reply_drafts SET status='replaced' WHERE conv_id=? AND status='draft'", (conv_id,))
    return run_agent(con, s, c, last["text"] if last else "(no reply text)")


def _capture(con, s, d, c, subject, body, action, reason="") -> dict:
    """Feedback loop step 15: what the agent wrote vs what she sent (or why she rejected it)."""
    last = con.execute("SELECT text FROM conv_events WHERE conv_id=? AND kind='reply_in' ORDER BY id DESC LIMIT 1",
                       (c["id"],)).fetchone()
    ctx = {"company": c["company"], "role": "Reply · " + (d["intent"] or "other").replace("_", " "),
           "signals": [], "funding_round": None}
    rec = fb.record(con, draft={"id": d["id"], "company_id": c["company_id"], "ai_subject": d["subject"],
                                "ai_body": d["ai_body"], "subject": subject, "body": body},
                    ctx=ctx, action=action, reason=reason, api_key=s.gemini_api_key,
                    now=_now().isoformat(timespec="seconds"), kind="reply")
    # retrieval for replies matches on the customer's words
    text = f"Customer reply: {(last['text'] if last else '')[:500]}"
    vec = fb.embed(text, s.gemini_api_key)
    con.execute("UPDATE feedback SET context=?, embedding=? WHERE kind='reply' AND draft_id=?",
                (text, json.dumps(vec) if vec else None, d["id"]))
    return rec
