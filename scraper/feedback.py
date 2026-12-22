"""Feedback loop on the first-email drafts. See FEEDBACK_LOOP.md for the filled-in table.

Act      the AI drafts a first email for each good-fit lead, for the Growth Lead to review.
Signal   she approves it untouched, edits then approves it, or rejects it with a reason.
Capture  what the AI wrote, what she changed it to (or why she rejected it), and the context:
         contact role, company signals, funding round.
Store    the `feedback` table in the same SQLite database (data/leads.db).
Retrieve the K most similar past records, matching on meaning (Gemini embeddings) and on
         exact words (role, signals, word overlap).
Apply    they go into the drafting instructions after the fixed rules and the lead's facts,
         as "her past edits", so the next draft starts closer to what she wants.
Measure  one disagreement score per contact role per week: untouched 0, edited = % of text
         changed, rejected 100; the average, shown from N outputs, flagged above a level.
Rules    fixed rules from config/evidence_map.yaml; never learned from past records and
         checked in code after every AI draft.
"""
from __future__ import annotations

import difflib
import json
import logging
import math
import re
import time
import os
from datetime import datetime

import requests

BACKUP_MODEL = os.environ.get("AGENT_BACKUP_MODEL", "gemini-3.1-flash-lite")

from .drafts import generate as template_draft

log = logging.getLogger("scraper.feedback")

EMBED_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent"
EMBED_MODEL = "gemini-embedding-001"
GEN_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

FEEDBACK_SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY, draft_id INTEGER, company_id INTEGER, company TEXT,
  role TEXT, signals TEXT, funding_round TEXT,
  ai_subject TEXT, ai_body TEXT, final_subject TEXT, final_body TEXT,
  action TEXT, reason TEXT, disagreement INTEGER, week TEXT, created_at TEXT,
  context TEXT, embedding TEXT, version INTEGER DEFAULT 1, kind TEXT DEFAULT 'first_email');
"""


# ── Signal / Measure: one number per reviewed output ────────────────────────
def strip_signature(text: str) -> str:
    """Drop the sign-off so typing her own name is not counted as an edit."""
    lines = text.strip().splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if re.search(r"growth lead", lines[i], re.I):
            return "\n".join(lines[:max(i - 1, 0)]).strip()
    return "\n".join(lines).strip()


def share_changed(ai_subject: str, ai_body: str, subject: str, body: str) -> int:
    """Percent of words changed between the AI's version and hers (0 = same, 100 = all new)."""
    a = f"{ai_subject}\n{strip_signature(ai_body)}".split()
    b = f"{subject}\n{strip_signature(body)}".split()
    if a == b:
        return 0
    return max(1, round(100 * (1 - difflib.SequenceMatcher(None, a, b, autojunk=False).ratio())))


def role_label(tier: str | None) -> str:
    t = re.sub(r"^\d+\s*-\s*", "", tier or "").strip()
    return "Role inbox (website)" if not t or t.startswith("fallback") else t


def iso_week(ts: str) -> str:
    y, w, _ = datetime.fromisoformat(ts).isocalendar()
    return f"{y}-W{w:02d}"


# ── Retrieve: meaning + exact words ─────────────────────────────────────────
def embed(text: str, api_key: str) -> list[float] | None:
    if not api_key:
        return None
    try:
        r = requests.post(EMBED_URL.format(model=EMBED_MODEL), timeout=30,
                          headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                          json={"content": {"parts": [{"text": text[:4000]}]}})
        r.raise_for_status()
        return r.json()["embedding"]["values"]
    except Exception as e:   # learning still works on exact words without embeddings
        log.warning("embedding failed (%s); using word matching only", e.__class__.__name__)
        return None


def _cos(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def _words(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", t.lower()) if len(w) > 2}


def _jac(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def context_text(company: str, role: str, signals: list[str], funding_round: str | None, opening: str) -> str:
    return (f"Contact role: {role}. Signals: {', '.join(sorted(signals)) or 'none'}. "
            f"Funding: {funding_round or 'unknown'}. Opening: {opening}").replace(company, "the company")


def similarity(q: dict, rec: dict) -> float:
    """0..1. 40% meaning (embeddings), 30% shared words, 20% same role, 10% shared signals."""
    meaning = _cos(q.get("embedding"), rec.get("embedding"))
    words = _jac(_words(q["context"]), _words(rec["context"] or ""))
    if meaning == 0.0:          # no embeddings: let exact words carry the meaning share too
        meaning = words
    role = 1.0 if q["role"] == rec["role"] else 0.0
    sig = _jac(set(q["signals"]), set((rec["signals"] or "").split(",")) - {""})
    return 0.4 * meaning + 0.3 * words + 0.2 * role + 0.1 * sig


def retrieve(con, q: dict, k: int, exclude_company: int | None = None, kind: str = "first_email") -> list[dict]:
    rows = [dict(r) for r in con.execute("SELECT * FROM feedback WHERE kind=? ORDER BY id DESC LIMIT 500", (kind,))]
    seen, out = set(), []
    for r in rows:
        r["embedding"] = json.loads(r["embedding"]) if r["embedding"] else None
        r["similarity"] = similarity(q, r)
    for r in sorted(rows, key=lambda r: (-(r["similarity"] + (0.05 if r["action"] != "approved" else 0)), -r["id"])):
        if r["company_id"] == exclude_company or r["draft_id"] in seen:
            continue      # don't learn from the same draft twice, or from the lead being redrafted
        seen.add(r["draft_id"])
        out.append(r)
        if len(out) == k:
            break
    return out


# ── Capture / Store ─────────────────────────────────────────────────────────
def record(con, *, draft: dict, ctx: dict, action: str, reason: str, api_key: str, now: str, version: int = 1,
           kind: str = "first_email") -> dict:
    """draft: id, company_id, ai_subject, ai_body, subject, body. ctx: company, role, signals, funding_round."""
    if action == "rejected":
        score = 100
    else:
        score = share_changed(draft["ai_subject"], draft["ai_body"], draft["subject"], draft["body"])
        action = "approved" if score == 0 else "edited"
    opening = _opening(draft["ai_body"])
    context = context_text(ctx["company"], ctx["role"], ctx["signals"], ctx["funding_round"], opening)
    vec = embed(context, api_key)
    con.execute("DELETE FROM feedback WHERE draft_id=? AND version=? AND kind=?", (draft["id"], version, kind))  # one per draft version
    con.execute("""INSERT INTO feedback(draft_id, company_id, company, role, signals, funding_round,
                     ai_subject, ai_body, final_subject, final_body, action, reason, disagreement,
                     week, created_at, context, embedding, version, kind)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (draft["id"], draft["company_id"], ctx["company"], ctx["role"], ",".join(ctx["signals"]),
                 ctx["funding_round"], draft["ai_subject"], draft["ai_body"],
                 None if action == "rejected" else draft["subject"],
                 None if action == "rejected" else draft["body"],
                 action, reason or None, score, iso_week(now), now, context, json.dumps(vec) if vec else None, version, kind))
    return {"action": action, "disagreement": score}


def _opening(body: str) -> str:
    paras = [p.strip() for p in re.split(r"\n\s*\n", body.strip()) if p.strip()]
    start = 1 if paras and re.match(r"(hi|hello|dear|hey)\b", paras[0], re.I) else 0
    return paras[start] if len(paras) > start else ""


# ── Measure ─────────────────────────────────────────────────────────────────
def weekly_scores(con, min_outputs: int, flag_above: int) -> list[dict]:
    rows = con.execute("""SELECT week, role, COUNT(*) n, AVG(disagreement) avg,
                                 SUM(action='approved') untouched, SUM(action='edited') edited,
                                 SUM(action='rejected') rejected
                          FROM feedback GROUP BY week, role ORDER BY week DESC, role""").fetchall()
    out = []
    for r in rows:
        shown = r["n"] >= min_outputs
        score = round(r["avg"]) if shown else None
        out.append({"week": r["week"], "role": r["role"], "n": r["n"], "score": score,
                    "untouched": r["untouched"], "edited": r["edited"], "rejected": r["rejected"],
                    "needed": max(0, min_outputs - r["n"]),
                    "flag": shown and score > flag_above})
    return out


# ── Apply + Rules ───────────────────────────────────────────────────────────
def check_rules(subject: str, body: str, company: str) -> list[str]:
    """Fixed rules checked in code. Returns what is broken (empty = all good)."""
    broken = []
    paras = [p.strip() for p in re.split(r"\n\s*\n", body.strip()) if p.strip()]
    if not paras or not re.match(r"(hi|hello|dear|hey)\b", paras[0], re.I):
        broken.append("must start with a greeting")
    opening = _opening(body)
    if not opening or re.search(r"sprinto", opening, re.I):
        broken.append("opening must be about the company, not Sprinto")
    main = strip_signature(body)
    main_paras = [p.strip() for p in re.split(r"\n\s*\n", main) if p.strip()][1:]
    if len(" ".join(main_paras).split()) > 120:
        broken.append("longer than 120 words")
    if not main_paras or "?" not in main_paras[-1] or len(main_paras[-1].split()) > 30:
        broken.append("must end with one short question")
    if re.search(r"\b(sprinto|we)\b[^.?!]{0,30}\b(issue|grant|award|give you)\w*\b[^.?!]{0,30}(certif|soc ?2|iso)", body, re.I) \
            or re.search(r"make[s]?\s+you\s+compliant", body, re.I):
        broken.append("claims Sprinto issues certificates")
    if not re.search(r"\[your name\]\s*\n\s*growth lead, sprinto\s*$", body.strip(), re.I):
        broken.append('must sign off "[Your name]" / "Growth Lead, Sprinto"')
    if len(subject.split()) > 8 or not subject.strip():
        broken.append("subject must be 1-8 words")
    if company.lower() not in opening.lower():
        broken.append("opening must name the company")
    return broken


def _example(r: dict) -> str:
    head = f"- {r['role']} at a company with signals [{r['signals'] or 'none'}]:"
    if r["action"] == "rejected":
        return f"{head}\n  She REJECTED this draft. Reason: {r['reason'] or 'not given'}.\n  Draft she rejected:\n{_indent(r['ai_body'])}"
    if r["action"] == "approved":
        return f"{head}\n  She APPROVED this draft without changes:\n{_indent(r['ai_body'])}"
    return (f"{head}\n  The AI wrote:\n{_indent(r['ai_subject'] + chr(10) + strip_signature(r['ai_body']))}\n"
            f"  She changed it to:\n{_indent(r['final_subject'] + chr(10) + strip_signature(r['final_body']))}")


def _indent(t: str) -> str:
    return "\n".join("    " + line for line in t.strip().splitlines())


def build_prompt(company: str, first_name: str, evidence: dict[str, str], funding_round: str | None,
                 role: str, rules: list[str], examples: list[dict]) -> str:
    facts = "\n".join(f"- {k}: \"{v}\"" for k, v in evidence.items()) or "- (no verified quotes)"
    past = "\n".join(_example(r) for r in examples) or "(none yet)"
    return f"""You write the first outreach email from Sprinto's Growth Lead to a possible customer.
Sprinto automates the work of getting and staying audit-ready for SOC 2, ISO 27001, GDPR and similar:
it connects to a company's tools, collects the proof auditors need and warns when something slips.
Auditors issue the certificates, not Sprinto.

FIXED RULES (always follow; they win over anything below):
{chr(10).join(f"{i}. {r}" for i, r in enumerate(rules, 1))}

THE LEAD:
- Company: {company}
- Person: {first_name or "unknown first name (greet with 'Hi there,')"}, role: {role}
- Funding round: {funding_round or "unknown"}
- Verified facts from their website (use only these):
{facts}

HER PAST EDITS ON SIMILAR LEADS (learn her style from these: what she cuts, adds, rewrites or rejects.
Copy her style, not the other companies' facts):
{past}

Write the email for {company}. Reply as JSON: {{"subject": "...", "body": "..."}}.
The body starts with "Hi {first_name or 'there'}," and paragraphs are separated by a blank line."""


def ai_draft(*, api_key: str, model: str, company: str, first_name: str, evidence: dict[str, str],
             funding_round: str | None, role: str, rules: list[str], examples: list[dict]) -> tuple[str, str, str]:
    """Returns (subject, body, how). Falls back to the plain template if Gemini is off or breaks a rule."""
    if not api_key:
        s, b = template_draft(company, first_name, evidence, funding_round)
        return s, b, "template (no Gemini key)"
    prompt = build_prompt(company, first_name, evidence, funding_round, role, rules, examples)
    last_broken: list[str] = []
    for _ in range(2):
        try:
            for use in (model, BACKUP_MODEL or model, model):      # busy or over its limit: the spare model, then once more
                r = requests.post(GEN_URL.format(model=use), timeout=90,
                                  headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                                  json={"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                                        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3}})
                if r.status_code not in (429, 500, 503):
                    break
                time.sleep(1)
            r.raise_for_status()
            out = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
            subject, body = str(out["subject"]).strip(), str(out["body"]).strip()
        except Exception as e:
            log.warning("AI draft failed (%s)", e.__class__.__name__)
            break
        last_broken = check_rules(subject, body, company)
        if not last_broken:
            return subject, body, f"AI, learned from {len(examples)} past edit{'s' * (len(examples) != 1)}"
        prompt += f"\n\nYour last answer broke these rules: {'; '.join(last_broken)}. Fix them."
    s, b = template_draft(company, first_name, evidence, funding_round)
    why = f"broke rules: {'; '.join(last_broken)}" if last_broken else "Gemini unavailable"
    return s, b, f"template (AI draft {why})"
