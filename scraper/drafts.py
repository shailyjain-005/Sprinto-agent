"""First-email drafts for good-fit leads, written from the verified website evidence.

Plain, short and accurate: Sprinto automates the work to get and stay certified;
auditors issue the certificate. Nothing here sends email.
"""
from __future__ import annotations

import re

FRAMEWORKS = [("SOC 2 Type II", r"soc ?2 type (ii|2)\b"), ("SOC 2", r"soc ?2"), ("ISO 27001", r"iso[ /-]?27001"),
              ("GDPR", r"\bgdpr\b"), ("HIPAA", r"\bhipaa\b")]
ROUND = {"series_a": "Series A", "series_b": "Series B", "series_c": "Series C"}
SIGNATURE = "[Your name]\nGrowth Lead, Sprinto"


def frameworks_in(text: str) -> list[str]:
    out: list[str] = []
    for name, rx in FRAMEWORKS:
        if re.search(rx, text, re.I) and not (name == "SOC 2" and "SOC 2 Type II" in out):
            out.append(name)
    return out


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def generate(company: str, first_name: str, evidence: dict[str, str], funding_round: str | None) -> tuple[str, str]:
    """evidence: signal name -> verified quote. Returns (subject, body)."""
    co = company
    fw = frameworks_in(" ".join(q for k, q in evidence.items()
                                if k in ("compliance_gap", "compliance_mentioned", "trust_page")))
    gap = "compliance_gap" in evidence

    opening = f"Congratulations on the {ROUND[funding_round]} round. " if funding_round in ROUND else ""
    if gap:
        opening += f"I saw that {co} is working towards {_join(fw) if fw else 'SOC 2'}."
    elif fw:
        opening += f"I saw on {co}'s website that you already have {_join(fw)} in place."
    elif "security_hiring" in evidence:
        opening += f"I saw that {co} is hiring for security."
    elif "enterprise_motion" in evidence or "enterprise_sales_hiring" in evidence:
        opening += f"I came across {co} and saw that you sell to larger companies."
    else:                       # nothing more is known, so claim nothing more
        opening += f"I came across {co} while reading about growing software companies."
    if "enterprise_sales_hiring" in evidence:
        opening += " You're also growing your enterprise sales team."
    elif "enterprise_motion" in evidence and (gap or fw):
        opening += " You also sell to larger teams, with features like SSO."

    if gap:
        problem = "Getting certified usually means months of writing policies and collecting proof for the auditor."
        pitch = ("Sprinto does most of that work for you. It connects to your tools, gathers the proof auditors "
                 "need, and helps you get certified faster and stay certified.")
        subject = f"Getting {co} audit-ready faster"
    elif fw:
        problem = ("Keeping that up every year takes real work: collecting proof, checking controls, "
                   "and getting ready for the next audit.")
        pitch = ("Sprinto does most of that automatically. It connects to your tools, gathers the proof auditors "
                 "need, and warns you when something slips, so you stay ready all year.")
        subject = f"Staying audit-ready at {co}"
    else:
        problem = ("Bigger customers usually ask for SOC 2 or ISO 27001 before they sign, "
                   "and getting there by hand takes months.")
        pitch = ("Sprinto does most of that work for you. It connects to your tools, gathers the proof auditors "
                 "need, and helps you get certified faster.")
        subject = f"SOC 2 for {co}'s bigger deals"

    hello = f"Hi {first_name}," if first_name else "Hi there,"
    body = "\n\n".join([hello, opening, problem, pitch, "Open to a quick 30-minute call next week?", SIGNATURE])
    return subject, body


# ── greeting: "Hi <first name>," in every email ─────────────────────────────
import re as _re

# shared inboxes have no person behind them, so they get "Hi there,"
_GENERIC = {"info", "hello", "hi", "contact", "sales", "admin", "team", "support", "help", "mail", "office",
            "security", "founders", "founder", "ceo", "cto", "hr", "jobs", "careers", "press", "privacy",
            "legal", "billing", "accounts", "noreply", "no", "reply", "dev", "ops", "marketing", "partners",
            "sprinto"}            # our own sender name, never the customer's


def first_name_from_email(email: str) -> str:
    """rahul.sharma@x.com -> Rahul, priya_k@x.com -> Priya, info@x.com -> "" (no person)."""
    local = (email or "").split("@")[0].lower()
    parts = [x for x in _re.split(r"[._\-+]+", _re.sub(r"\d+", " ", local).replace(" ", ".")) if x]
    if not parts or parts[0] in _GENERIC or len(parts[0]) < 2:
        return ""
    if len(parts) == 1 and len(parts[0]) > 10:
        return ""          # e.g. two names run together; cannot tell where the first name ends
    return parts[0].capitalize()


def first_name(name: str = "", email: str = "") -> str:
    """The person's first name: from their real name when known, else from their email address."""
    n = (name or "").strip().split()
    n = n[0].strip(",.") if n else ""
    if n and n.lower() not in _GENERIC and n.replace("-", "").replace("'", "").isalpha():
        return n[:1].upper() + n[1:]
    return first_name_from_email(email)


def greeting_name(body: str) -> str:
    """'Hi Neha,' -> Neha. "" when the email greets nobody by name."""
    first = (body or "").lstrip().partition("\n")[0].strip()
    m = _re.match(r"(?:hi|hello|hey|dear)\s+([^,!.:]{1,40})[,!.:]?$", first, _re.I)
    name = m[1].strip() if m else ""
    return "" if name.lower() in ("", "there", "all", "team", "everyone") else name


def greeting_edited(body: str, ai_body: str) -> bool:
    """Did she change the greeting the agent wrote? Then her version is kept as it is."""
    if not ai_body:
        return False
    def line(b): return (b or "").lstrip().partition("\n")[0].strip()
    return line(body) != line(ai_body)


def set_greeting(body: str, name: str) -> str:
    """Make the first line 'Hi <name>,' (or 'Hi there,' when no name is known)."""
    hello = f"Hi {name}," if name else "Hi there,"
    body = (body or "").lstrip()
    first, sep, rest = body.partition("\n")
    if _re.match(r"\s*(hi|hello|hey|dear|good (morning|afternoon|evening))\b", first, _re.I) and len(first) < 60:
        return hello + sep + rest
    return hello + "\n\n" + body
