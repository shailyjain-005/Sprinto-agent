"""The agent finds leads by itself.

  enough unused leads ready?  yes -> do nothing
  no -> re-check good fits judged by older rules -> read funding news in many software areas
     -> quick look without AI (drops certified companies) -> full AI check, best first -> contact + first email
     -> stop as soon as enough are ready
"""
from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import time
from zoneinfo import ZoneInfo

from . import agent as ag
from .ai import Extractor
from .contacts import find_contact
from .fetch import Fetcher, FetchError, parse_html
from .loop import process_company
from .models import Company, slug
from .sources import google_news_url, parse_rss, resolve_domain, round_from_news

log = logging.getLogger("scraper.auto")
CHECKED = "certificate found"        # in the reason of every fit judged by the current rules
CLEAR = re.compile("already certified|sprinto customer")      # the only two things decided without AI
COMMON = set("""raises raised raise secures lands closes bags nabs gets snags announces series funding round million billion led with from into
 the and for its that this new more than over expand expands expansion scale scaling scales grow growth accelerate accelerates build building builds
 platform platforms software saas enterprise enterprises startup company companies technology leading based global capital ventures partners
 investors valuation market north america europe india across help helps operations solution solutions powered agents agent agentic""".split())


def _ai_day() -> str:
    """Google counts its daily limit in California time."""
    return ag._now().astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat()


def ai_calls(con, key: str = "auto_ai_calls") -> int:
    """AI calls the automatic search made today."""
    day, _, n = ag.get_setting(con, key, "").partition(" ")
    return int(n) if day == _ai_day() else 0


class Paced:
    """The normal extractor, but never faster than one AI call every few seconds."""
    def __init__(self, inner, gap: float, con, backup_limit: int = 0):
        self.inner, self.gap, self.con, self.backup_limit, self.last, self.failed = inner, gap, con, backup_limit, 0.0, False

    def extract(self, company, pages):
        time.sleep(max(0, self.last + self.gap - time.time()))
        self.last = time.time()
        ag.set_setting(self.con, "auto_ai_calls", f"{_ai_day()} {ai_calls(self.con) + 1}")
        self.inner.use_backup = ai_calls(self.con, "auto_backup_calls") < self.backup_limit
        self.inner.used_backup = False
        ev = self.inner.extract(company, pages)
        if self.inner.used_backup is True:
            ag.set_setting(self.con, "auto_backup_calls", f"{_ai_day()} {ai_calls(self.con, 'auto_backup_calls') + 1}")
        self.failed = self.failed or ev.get("mode") != "gemini"
        return ev


def ready(con) -> int:
    """Good fits by the current rules, with a contact, not emailed yet."""
    ag.ensure_schema(con)
    return con.execute("""SELECT COUNT(DISTINCT c.id) FROM companies c JOIN contacts k ON k.company_id=c.id AND k.run_id=c.last_run_id
                          LEFT JOIN drafts d ON d.company_id=c.id
                          WHERE c.status='fit' AND c.reason LIKE ? AND k.email IS NOT NULL AND COALESCE(d.status,'draft')='draft'
                            AND NOT EXISTS (SELECT 1 FROM conversations v WHERE v.company_id=c.id)""", (f"%{CHECKED}%",)).fetchone()[0]


def last_customer(con) -> datetime | None:
    """When an email last went out or a reply last came in."""
    times = [ag._parse(r[0]) for r in con.execute("SELECT at FROM conv_events WHERE kind IN ('sent','reply_in','reply_sent')") if r[0]]
    return max(times, default=None)


def why_not(con, cfg: dict, now: datetime) -> str:
    """'' = search now; otherwise the reason to wait, in plain words."""
    ag.ensure_schema(con)
    if ag.get_setting(con, "auto_leads", "1") != "1":
        return "Switched off."
    n = ready(con)
    if n >= cfg["ready"]:
        return f"Enough leads are ready ({n})."
    last = last_customer(con)
    if last and now - last < timedelta(minutes=cfg["quiet_minutes"]):
        return "Waiting: customers come first. It searches once the inbox has been quiet for an hour."
    if ai_calls(con) >= cfg["ai_calls_per_day"]:
        return "Searched enough for today; the rest of the free AI is kept for customers."
    before = ag.get_setting(con, "auto_leads_at")
    if before and now - ag._parse(before) < timedelta(hours=cfg["hours_between"]):
        return f"Next search after {(ag._parse(before) + timedelta(hours=cfg['hours_between'])).astimezone(ag.IST).strftime('%a %-I:%M %p')} IST."
    return ""


def same_company(name: str, headline: str, text: str) -> bool:
    """Is this website the company in the news, and not another one with the same name?
    Yes when the site mentions its round, or at least half of what the headline says the company does."""
    if re.search(r"\bseries [abc]\b", text, re.I):
        return True
    words = {w for w in re.findall(r"[a-z]{4,}", headline.lower()) if w not in COMMON and w not in name.lower()}
    low = text.lower()
    hits = sum(w[:6] in low for w in words)
    return hits >= 2 and hits * 2 >= len(words)


def news_companies(cfg: dict, fetcher: Fetcher, extractor) -> list[dict]:
    """Companies with a Series A-C round in recent funding news, newest first, each with its headline."""
    from .ai import heuristic_companies
    def read(q):
        try:
            return parse_rss(fetcher.get(google_news_url(q, cfg["news_days"]), False, "application/rss+xml, application/xml, text/xml").content, "news.google.com")
        except (FetchError, SyntaxError):
            return []
    queries = [f'"Series {r}" {t} software raises' for t in cfg["topics"] for r in "AB"]
    out: dict[str, dict] = {}
    with ThreadPoolExecutor(6) as pool:
        for items in pool.map(read, queries):
            for c in heuristic_companies(items):
                it = items[c["item"]]
                if c["funding_round"] in ("series_a", "series_b", "series_c") and len(c["name"].split()) <= 3 and it["published"]:
                    old = out.get(slug(c["name"]))
                    if not old or it["published"] > old["published"]:
                        out[slug(c["name"])] = {"name": c["name"].strip("()"), "round": c["funding_round"], "headline": it["title"], "link": it["link"],
                                                "published": it["published"]}
    return sorted(out.values(), key=lambda c: c["published"], reverse=True)


def quick_look(c: dict, s, emap: dict):
    """Read the site without AI. Returns (keyword score, result) or None when there is no matching website."""
    fetcher = Fetcher(s.user_agent, timeout=8, delay=0.3)
    try:
        domain, _ = resolve_domain(c["name"], c["name"] if re.search(r"\w\.\w", c["name"]) else "", fetcher, None)
        if not domain:
            return None
        company = Company(domain=domain, name=c["name"], url=f"https://{domain}", source="news", source_url=c["link"], headline=c["headline"], funding_round=c["round"])
        res = process_company(company, fetcher, Extractor("", "", emap, enabled=False), emap)
        text = " ".join(p.text for p in res.pages)
        return (res.decision.score, res) if res.pages and same_company(c["name"], c["headline"], text) else None
    except Exception as e:
        log.info("  %s could not be read: %s", c["name"], e.__class__.__name__)
        return None


def search(con, db, s, emap: dict, hunter, on_result=lambda res: None, progress=lambda stage, name="", total=0: None, extractor=None, target: int = 0) -> int:
    """One whole search, until `target` leads are ready. Returns how many are ready afterwards."""
    cfg = emap["auto_leads"]
    ag.ensure_schema(con)
    target, began = target or cfg["ready"], ag._now()
    # a search that is cut short (restart, AI over its limit, a customer writes) is tried again after an hour
    ag.set_setting(con, "auto_leads_at", (began - timedelta(hours=cfg["hours_between"] - 1)).isoformat())
    fetcher = Fetcher(s.user_agent, delay=0.5)
    ai = Paced(extractor or Extractor(s.gemini_api_key, s.gemini_model, emap), cfg["seconds_between_ai"], con, cfg["backup_ai_calls_per_day"])
    run_id = db.start_run("auto")

    def check(company) -> bool:
        """The full AI check. False = the AI is not available, so stop: nothing is decided on keywords alone."""
        if ai_calls(con) >= cfg["ai_calls_per_day"]:
            log.info("The search used its share of today's AI, the rest is for customers")
            return False
        progress("loop", company.domain)
        log.info("── %s", company.domain)
        for wait in (*cfg["ai_busy_waits"], None):
            ai.failed = False
            try:
                res = process_company(company, fetcher, ai, emap, round_from_news)
            except Exception as e:
                log.info("   skipped: %s", e.__class__.__name__)
                return True
            if not ai.failed or wait is None or (last_customer(con) or began) > began:
                break
            log.info("   the AI is busy, trying again in %d seconds", wait)
            time.sleep(wait)
        if ai.failed:
            log.warning("   the AI is not available, the search continues later")
            return False
        if res.decision.status == "fit":
            progress("email", company.domain)
            find_contact(res, hunter, emap)
        db.save_result(run_id, res)
        on_result(res)
        return True

    try:
        old = con.execute("SELECT domain, name, funding_round, source_url, headline FROM companies WHERE status='fit' AND reason NOT LIKE ?", (f"%{CHECKED}%",)).fetchall()
        for r in old:                        # judged by older rules: look again
            known = r["funding_round"] if r["funding_round"] not in (None, "", "unknown") else None
            if not check(Company(domain=r["domain"], name=r["name"] or "", url=f"https://{r['domain']}", source="recheck",
                                 source_url=r["source_url"] or "", headline=r["headline"] or "", funding_round=known)):
                return ready(con)
        if ready(con) >= target:
            ag.set_setting(con, "auto_leads_at", began.isoformat())
            return ready(con)
        progress("sources")
        found = [c for c in news_companies(cfg, fetcher, ai) if not db.seen_recently(name=c["name"], days=emap["stage1"]["dedupe_window_days"])]
        log.info("Funding news: %d new companies with a Series A-C round", len(found))
        looked = json.loads(ag.get_setting(con, "auto_looked", "[]"))           # read before without AI and not promising
        found = [c for c in found if slug(c["name"]) not in looked]
        seen, left = set(), cfg["max_ai_checks"]
        for i in range(0, len(found), cfg["batch"]):
            batch, best = found[i:i + cfg["batch"]], []
            progress("sources")
            with ThreadPoolExecutor(10) as pool:
                for c, got in zip(batch, pool.map(lambda c: quick_look(c, s, emap), batch)):
                    if got and got[0] >= 25 and got[1].decision.status != "drop" or got and got[1].decision.status == "drop" and not CLEAR.search(got[1].decision.reason):
                        if got[1].company.domain not in seen and not db.seen_recently(domain=got[1].company.domain, days=emap["stage1"]["dedupe_window_days"]):
                            best.append(got)
                            seen.add(got[1].company.domain)
                        continue
                    looked.append(slug(c["name"]))
                    if got and got[1].decision.status == "drop" and not db.seen_recently(domain=got[1].company.domain, days=emap["stage1"]["dedupe_window_days"]):
                        db.save_result(run_id, got[1])          # certified or a Sprinto customer: clear without AI
                        on_result(got[1])
            ag.set_setting(con, "auto_looked", json.dumps(looked[-3000:]))
            best = sorted(best, key=lambda g: -g[0])[:left]
            log.info("%d companies look promising", len(best))
            progress("loop", total=len(best))
            for _, res in best:
                if ready(con) >= target:
                    break
                if (last_customer(con) or began) > began:
                    log.info("A customer is active: the search stops here")
                    return ready(con)
                if not check(res.company):
                    return ready(con)
                left -= 1
            if ready(con) >= target or left <= 0:
                break
        ag.set_setting(con, "auto_leads_at", began.isoformat())
        return ready(con)
    finally:
        db.finish_run(run_id)
        log.info("Search finished: %d leads ready", ready(con))
