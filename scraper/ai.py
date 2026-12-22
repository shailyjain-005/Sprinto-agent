"""The AI step: Gemini reads pages and returns evidence; quotes are then checked against the pages.

Without GEMINI_API_KEY (or with --no-ai) the same output is produced by keyword rules from the
Evidence Map, so the pipeline always runs. Gemini only finds evidence; the keep / drop decision
is made by plain rules in qualify.py.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

import requests

from .models import Company, Page

log = logging.getLogger("scraper.ai")

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
STAGES = {"pre_seed", "seed", "series_a", "series_b", "series_c", "series_d_plus", "public", "unknown"}
BACKUP_MODEL = os.environ.get("AGENT_BACKUP_MODEL", "gemini-3.1-flash-lite")      # when the main model is busy or over its limit
PAGE_CHARS = 7000
TOTAL_CHARS = 30000


CERT_RX = re.compile(r"soc[ -]?2|iso(/iec)? ?27001", re.I)


class Extractor:
    def __init__(self, api_key: str, model: str, emap: dict, enabled: bool = True):
        self.api_key = api_key
        self.model = model
        self.emap = emap
        self.enabled = bool(api_key) and enabled
        self.use_backup = True          # the automatic lead search switches this off once its small share is used: replies need it
        self.used_backup = False
        self.timeout = 45

    @property
    def mode_label(self) -> str:
        return f"Gemini ({self.model})" if self.enabled else "keyword rules (no Gemini)"

    # ── Gemini transport ────────────────────────────────────────────────────
    def _gemini(self, prompt: str) -> dict:
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
        }
        model = self.model
        for attempt in range(3):
            try:
                r = requests.post(
                    GEMINI_URL.format(model=model),
                    headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                    json=body, timeout=self.timeout,
                )
            except requests.RequestException:          # the connection dropped: wait a moment and ask again
                if attempt == 2:
                    raise
                if self.use_backup and BACKUP_MODEL:         # no answer: the other model may be faster
                    model, self.used_backup = BACKUP_MODEL, True
                else:
                    time.sleep(4)
                continue
            if r.status_code in (429, 500, 503) and attempt < 2:
                if self.use_backup and BACKUP_MODEL and model != BACKUP_MODEL:
                    model, self.used_backup = BACKUP_MODEL, True
                    time.sleep(1)
                else:
                    time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text)
        raise RuntimeError("Gemini: retries exhausted")

    # ── Stage 2: evidence from a company's pages ────────────────────────────
    def extract(self, company: Company, pages: list[Page]) -> dict:
        raw, mode = None, "keywords"
        if self.enabled:
            try:
                raw, mode = self._gemini(self._evidence_prompt(company, pages)), "gemini"
            except Exception as e:  # network, quota, bad JSON: fall back, never crash the run
                log.warning("Gemini extraction failed for %s (%s); using keyword rules", company.domain, e)
        if raw is None:
            raw = heuristic_extract(pages, self.emap)
        ev = verify(raw, pages, self.emap)
        ev["mode"] = mode
        return ev

    def _evidence_prompt(self, company: Company, pages: list[Page]) -> str:
        def lines(group):
            return "\n".join(f"- {n}: {s['description']}" for n, s in self.emap[group].items())

        budget, chunks = TOTAL_CHARS, []
        for p in pages:
            t = p.text[: min(PAGE_CHARS, budget)]
            budget -= len(t)
            # a long page is cut, but never the part that names a certificate
            t += "".join(f" ... {_snippet(p.text, m)}" for m in list(CERT_RX.finditer(p.text, len(t)))[:4])
            chunks.append(f"=== URL: {p.url} (page kind: {p.kind}) ===\n{t}")
            if budget <= 0:
                break
        return f"""You are a careful B2B research analyst for Sprinto, which sells compliance automation
(SOC 2, ISO 27001, GDPR) to SaaS companies. Read the web pages of {company.name or company.domain} below
and report evidence for each signal.

Rules:
- Use ONLY the page text below. No outside knowledge.
- present=true only if a page clearly says it. Missing information means present=false.
- For each present=true, copy an exact quote of 5 to 40 words from the page text, verbatim, and the URL of
  that page. Quotes are checked automatically; a quote that is not on the page is thrown away.
- employee_count is how many people work at the company, only if a page states it (never the number of customers or users).
  Quote the sentence. Use null when it is not stated.
- funding_stage is one of: {", ".join(sorted(STAGES))}. Use unknown unless a page states it, and quote it.

Signals (evidence the company is a good fit):
{lines("signals")}

Disqualifiers (evidence the company is not a fit):
{lines("disqualifiers")}

Return JSON in exactly this shape, with one entry per signal and disqualifier name above:
{{"company_name": "", "one_liner": "what they sell, max 20 words", "funding_stage": "unknown", "funding_quote": "",
 "employee_count": null, "employee_quote": "",
 "signals": {{"<name>": {{"present": false, "quote": "", "url": ""}}}},
 "disqualifiers": {{"<name>": {{"present": false, "quote": "", "url": ""}}}}}}

PAGES
{chr(10).join(chunks)}"""

    # ── Stage 1: companies from funding news ────────────────────────────────
    def companies_from_news(self, items: list[dict]) -> list[dict]:
        if self.enabled:
            try:
                out = []
                for start in range(0, len(items), 50):
                    chunk = items[start:start + 50]
                    listing = "\n".join(
                        f"[{i}] {it['title']} | {it['summary'][:300]}" for i, it in enumerate(chunk)
                    )
                    data = self._gemini(f"""Below are funding news items. For each item that announces a specific
company raising money, return that company (not its investors).
is_b2b_software is true only if the text says they sell software to businesses; false if clearly not; null if unclear.
funding_round is one of: {", ".join(sorted(STAGES))}.
domain_guess is the company's website domain if the text shows it, else "".
Return JSON: {{"companies": [{{"item": 0, "name": "", "funding_round": "unknown", "is_b2b_software": null, "domain_guess": ""}}]}}

{listing}""")
                    for c in data.get("companies", []):
                        if isinstance(c.get("item"), int) and 0 <= c["item"] < len(chunk):
                            c["item"] += start
                            out.append(c)
                return out
            except Exception as e:
                log.warning("Gemini news parsing failed (%s); using headline rules", e)
        return heuristic_companies(items)


# ── Keyword fallback ────────────────────────────────────────────────────────
def _snippet(text: str, m: re.Match) -> str:
    """The match with ~80 characters either side, cut at word boundaries."""
    start, end = max(0, m.start() - 80), min(len(text), m.end() + 80)
    if start > 0:
        sp = text.find(" ", start, m.start())
        start = sp + 1 if sp != -1 else m.start()
    if end < len(text):
        sp = text.rfind(" ", m.end(), end)
        end = sp if sp != -1 else m.end()
    return text[start:end].strip()


def heuristic_extract(pages: list[Page], emap: dict) -> dict:
    title = pages[0].title if pages else ""
    res = {"company_name": re.split(r"\s[|\-–—:]\s", title)[0].strip(), "one_liner": "",
           "funding_stage": "unknown", "funding_quote": "", "signals": {}, "disqualifiers": {}}
    for group in ("signals", "disqualifiers"):
        for name, spec in emap[group].items():
            item = {"present": False, "quote": "", "url": ""}
            kinds = spec.get("look_on")
            for p in pages:
                if kinds and p.kind not in kinds:
                    continue
                for kw in spec.get("keywords") or []:
                    m = re.search(kw, p.text, re.I)
                    if m:
                        item = {"present": True, "quote": _snippet(p.text, m), "url": p.url}
                        break
                if item["present"]:
                    break
            res[group][name] = item
    for p in pages:
        m = re.search(r"(rais\w*|funding|led by|backed)[^.]{0,80}\bseries ([a-h])\b"
                      r"|\bseries ([a-h])\b[^.]{0,60}(round|funding|raise)", p.text, re.I)
        if m:
            letter = (m.group(2) or m.group(3)).lower()
            res["funding_stage"] = f"series_{letter}" if letter in "abc" else "series_d_plus"
            res["funding_quote"] = _snippet(p.text, m)
            break
    for p in pages:
        m = re.search(r"\b(?:team of|we are|we're)\s+(?:over |about |around )?(\d[\d,]*)\s+(?:people|employees|strong)|\b(\d[\d,]*)\+? employees", p.text, re.I)
        if m:
            res["employee_count"], res["employee_quote"] = int((m.group(1) or m.group(2)).replace(",", "")), _snippet(p.text, m)
            break
    return res


HEADLINE_RX = re.compile(
    r"^(?P<name>.+?)\s+(?:raises|lands|secures|closes|bags|nabs|gets|snags|banks|scores|announces)\b", re.I)
ROUND_RX = re.compile(r"\b(pre-?seed|seed|series\s+([a-h]))\b", re.I)
SOFTWARE_RX = re.compile(r"\b(saas|b2b|software|platform|enterprise|api|devops|cloud|security|data)\b", re.I)


def round_from_text(text: str) -> str:
    if re.search(r"\bpre-?\s?series\s+a\b", text, re.I):       # "pre-Series A" comes before Series A
        return "seed"
    m = ROUND_RX.search(text)
    if not m:
        return "unknown"
    if m.group(2):
        letter = m.group(2).lower()
        return f"series_{letter}" if letter in "abc" else "series_d_plus"
    return "pre_seed" if "pre" in m.group(1).lower() else "seed"


def clean_company_name(raw: str) -> str:
    raw = raw.split(":")[-1].strip()          # "Exclusive: Acme" -> "Acme"
    tokens = raw.split()
    keep: list[str] = []
    for tok in reversed(tokens):              # trailing run of capitalised words
        if tok[:1].isupper() or tok[:1].isdigit():
            if tok.lower().endswith("-based"):
                break
            keep.insert(0, tok)
        else:
            break
    return " ".join(keep).strip(" ,'\"")


def heuristic_companies(items: list[dict]) -> list[dict]:
    out = []
    for i, it in enumerate(items):
        m = HEADLINE_RX.search(it["title"])
        if not m:
            continue
        name = clean_company_name(m.group("name"))
        if not name:
            continue
        blob = f"{it['title']} {it['summary']}"
        out.append({"item": i, "name": name, "funding_round": round_from_text(blob),
                    "is_b2b_software": True if SOFTWARE_RX.search(blob) else None, "domain_guess": ""})
    return out


# ── Quote verification (stops invented evidence) ───────────────────────────
def _norm(s: str) -> str:
    s = (s or "").lower().replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", s).strip()


def find_quote(quote: str, pages: list[Page], prefer_url: str = "") -> str | None:
    parts = [p.strip() for p in re.split(r"\.\.\.|…", _norm(quote)) if len(p.strip()) >= 12]
    if not parts:
        return None
    for p in sorted(pages, key=lambda pg: pg.url != prefer_url):
        text = _norm(p.text)
        if all(part in text for part in parts):
            return p.url
    return None


def verify(raw: dict, pages: list[Page], emap: dict) -> dict:
    out = {"company_name": str(raw.get("company_name") or ""), "one_liner": str(raw.get("one_liner") or ""),
           "funding_stage": "unknown", "funding_quote": "", "employees": None, "employee_quote": "",
           "signals": {}, "disqualifiers": {}, "rejected": []}
    for group in ("signals", "disqualifiers"):
        given = dict(raw.get(group) or {})
        for name, spec in emap[group].items():
            hit = next(((p, m) for p in pages for kw in spec.get("keywords") or [] if (m := re.search(kw, p.text, re.I))), None) if spec.get("always_check") else None
            if hit:
                given[name] = {"present": True, "quote": _snippet(hit[0].text, hit[1]), "url": hit[0].url}
        for name in emap[group]:
            item = given.get(name) or {}
            if item.get("present"):
                url = find_quote(str(item.get("quote") or ""), pages, str(item.get("url") or ""))
                need = emap[group][name].get("must_mention")
                ours = "trust center run by" in str(item.get("quote"))        # our own note about the page, not the company's words
                if url and not ours and (not need or re.search(need, str(item.get("quote")), re.I)):
                    out[group][name] = {"present": True, "quote": str(item["quote"]).strip()[:300], "url": url}
                    continue
                out["rejected"].append(name)
            out[group][name] = {"present": False, "quote": "", "url": ""}
    stage = re.sub(r"[\s-]+", "_", str(raw.get("funding_stage") or "unknown").lower())
    said = str(raw.get("funding_quote") or "")
    names_it = round_from_text(said) == stage or (stage == "public" and re.search(r"nasdaq|nyse|listed|public|ipo", said, re.I))   # "$10M raised" names no round
    if stage in STAGES and stage != "unknown" and names_it and find_quote(said, pages):
        out["funding_stage"], out["funding_quote"] = stage, str(raw["funding_quote"]).strip()[:300]
    quote = str(raw.get("employee_quote") or "")
    try:
        n = int(raw.get("employee_count") or 0)
    except (TypeError, ValueError):
        n = 0
    if n > 0 and str(n) in quote.replace(",", "") and find_quote(quote, pages):      # the number has to be in the quote
        out["employees"], out["employee_quote"] = n, quote.strip()[:300]
    return out
