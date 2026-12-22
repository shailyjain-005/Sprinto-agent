"""The agent finds leads by itself, in two parts.

  scout()   in the background, no AI: funding news -> company websites -> certified ones are rejected -> the promising
            ones wait in a pool with the pages already read
  search()  takes the best 10 from the pool and asks the AI about all of them at the same time (one question each),
            finds the contact of every good fit, and goes on until enough leads are ready
"""
from __future__ import annotations

import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
import time
from zoneinfo import ZoneInfo

from . import agent as ag
from .ai import Extractor
from .contacts import find_contact
from .fetch import Fetcher, FetchError, parse_html
from .loop import judge_pages, process_company
from .models import Company, Page, slug
from .sources import google_news_url, parse_rss, resolve_domain, round_from_news

log = logging.getLogger("scraper.auto")
CHECKED = "certificate found"        # in the reason of every fit judged by the current rules
CLEAR = re.compile("already certified|sprinto customer")      # the only two things decided without AI
HIDDEN = "May already be certified"       # its trust page cannot be read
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


def _count(con, key: str, n: int) -> None:
    if n:
        ag.set_setting(con, key, f"{_ai_day()} {ai_calls(con, key) + n}")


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
    queries = [f'"Series {r}" {t} software raises' for t in cfg["topics"] for r in "ABC"]
    out: dict[str, dict] = {}
    with ThreadPoolExecutor(8) as pool:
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


# ── the pool: promising companies whose pages were already read ─────────────
POOL_LOCK, SCOUTING = threading.Lock(), threading.Lock()


def _pool_file(s) -> Path:
    return Path(s.db_path).parent / "lead_pool.json"


def load_pool(s) -> list[dict]:
    """Best first. Pages older than a week are not used."""
    try:
        items = json.loads(_pool_file(s).read_text())
    except (OSError, ValueError):
        return []
    fresh = (ag._now() - timedelta(days=7)).isoformat()
    return sorted((i for i in items if i["at"] > fresh), key=lambda i: -i["score"])


def change_pool(s, add: list[dict] = (), remove: set = frozenset()) -> None:
    with POOL_LOCK:
        new = {i["company"]["domain"]: i for i in [*load_pool(s), *add] if i["company"]["domain"] not in remove}
        tmp = _pool_file(s).with_suffix(".tmp")
        tmp.write_text(json.dumps(list(new.values())))
        tmp.replace(_pool_file(s))


def _pool_item(score: int, res) -> dict:
    return {"at": ag._now().isoformat(), "score": score, "company": vars(res.company),
            "pages": [{"url": p.url, "kind": p.kind, "title": p.title, "text": p.text[:60000], "emails": p.emails} for p in res.pages]}


def scout_due(con, s, cfg: dict) -> bool:
    if ag.get_setting(con, "auto_leads", "1") != "1" or len(load_pool(s)) >= cfg["pool"]:
        return False
    before = ag.get_setting(con, "auto_scout_at")
    return not before or ag._now() - ag._parse(before) > timedelta(hours=cfg["hours_between_scouts"])


def scout(con, db, s, emap: dict) -> int:
    """Fill the pool. Uses no AI, so it never slows down answers to customers. Returns the pool size."""
    cfg, days = emap["auto_leads"], emap["stage1"]["dedupe_window_days"]
    ag.ensure_schema(con)
    with SCOUTING:
        found = [c for c in news_companies(cfg, Fetcher(s.user_agent, delay=0.2), None) if not db.seen_recently(name=c["name"], days=days)]
        looked = json.loads(ag.get_setting(con, "auto_looked", "[]"))           # read before and not promising
        waiting = {i["company"]["domain"]: i for i in load_pool(s)}
        known = set(looked) | {slug(i["company"]["name"]) for i in waiting.values()}
        found = [c for c in found if slug(c["name"]) not in known]
        log.info("Funding news: %d new companies with a Series A-C round", len(found))
        run_id = None
        for i in range(0, len(found), cfg["batch"]):
            batch, add = found[i:i + cfg["batch"]], []
            with ThreadPoolExecutor(8) as pool:
                for c, got in zip(batch, pool.map(lambda c: quick_look(c, s, emap), batch)):
                    dropped = got and got[1].decision.status == "drop"
                    clear = dropped and CLEAR.search(got[1].decision.reason)
                    new = got and got[1].company.domain not in waiting and not db.seen_recently(domain=got[1].company.domain, days=days)
                    if new and (clear or HIDDEN in got[1].decision.reason):          # certified, a Sprinto customer, or not readable: clear without AI
                        run_id = run_id or db.start_run("auto")
                        db.save_result(run_id, got[1])
                    elif new and (dropped or got[0] >= 25):
                        add.append(_pool_item(got[0], got[1]))
                        waiting[got[1].company.domain] = add[-1]
                        continue
                    looked.append(slug(c["name"]))
            change_pool(s, add=add)
            ag.set_setting(con, "auto_looked", json.dumps(looked[-3000:]))
            if len(load_pool(s)) >= cfg["pool"]:
                break
        if run_id:
            db.finish_run(run_id)
        ag.set_setting(con, "auto_scout_at", ag._now().isoformat())
        log.info("%d promising companies are waiting", len(load_pool(s)))
        return len(load_pool(s))


def search(con, db, s, emap: dict, hunter, on_result=lambda res: None, progress=lambda stage, name="", total=0: None, extractor=None, target: int = 0, quick: bool = False) -> int:
    """One whole search, until `target` leads are ready. Returns how many are ready afterwards.
    quick: someone pressed the button and is watching, so stop at the first group that contains a good fit."""
    cfg, days = emap["auto_leads"], emap["stage1"]["dedupe_window_days"]
    ag.ensure_schema(con)
    target, began = target or cfg["ready"], ag._now()
    # a search that is cut short (restart, AI over its limit, a customer writes) is tried again after an hour
    ag.set_setting(con, "auto_leads_at", (began - timedelta(hours=cfg["hours_between"] - 1)).isoformat())
    make = extractor or (lambda: Extractor(s.gemini_api_key, s.gemini_model, emap))
    run_id, starts = db.start_run("auto"), []

    def read(task):
        """In its own thread: no database here."""
        ai, company, pages = task
        res = (judge_pages(company, pages, ai, emap) if pages is not None
               else process_company(company, Fetcher(s.user_agent, delay=0.3), ai, emap, round_from_news))
        if res.evidence and res.evidence.get("mode") != "gemini":
            return None                                   # the AI was not available: nothing is decided on keywords alone
        if res.decision.status == "fit":
            find_contact(res, hunter, emap)
        return res

    def check(tasks) -> list:
        """Ask the AI about all of them at the same time. Returns the ones the AI could not answer."""
        failed = []
        starts[:] = [t for t in starts if time.time() - t < 60]
        if len(starts) + len(tasks) > cfg["together"] and starts:
            time.sleep(max(0, starts[-1] + 60 - time.time()))              # the free plan allows 15 questions a minute
        ais = []
        for company, pages in tasks:
            ai = make()
            ai.use_backup, ai.used_backup = ai_calls(con, "auto_backup_calls") + len(ais) < cfg["backup_ai_calls_per_day"], False
            ai.timeout = 12                                                 # most answers take 3 to 6 seconds
            ais.append(ai)
            starts.append(time.time())
        _count(con, "auto_ai_calls", len(tasks))
        with ThreadPoolExecutor(max(1, len(tasks))) as pool:
            jobs = {pool.submit(read, (ai, c, p)): (c, p) for ai, (c, p) in zip(ais, tasks)}
            for job in as_completed(jobs):
                try:
                    res = job.result()
                except Exception as e:
                    log.info("   %s skipped: %s", jobs[job][0].domain, e.__class__.__name__)
                    change_pool(s, remove={jobs[job][0].domain})
                    continue
                if res is None:
                    failed.append(jobs[job])
                    continue
                db.save_result(run_id, res)
                change_pool(s, remove={res.company.domain})
                on_result(res)
        _count(con, "auto_backup_calls", sum(ai.used_backup is True for ai in ais))
        return failed

    def check_all(tasks) -> bool:
        for wait in (*cfg["ai_busy_waits"], None):
            tasks = check(tasks)
            if not tasks:
                return True
            if wait is None or (last_customer(con) or began) > began:
                break
            log.info("   the AI is busy, trying %d companies again in %d seconds", len(tasks), wait)
            time.sleep(wait)
        log.warning("   the AI is not available, the search continues later")
        return False

    try:
        old = con.execute("SELECT domain, name, funding_round, source_url, headline FROM companies WHERE status='fit' AND reason NOT LIKE ?", (f"%{CHECKED}%",)).fetchall()
        progress("loop", total=len(old))
        for r in old:                        # judged by older rules: look again
            known = r["funding_round"] if r["funding_round"] not in (None, "", "unknown") else None
            if not check_all([(Company(domain=r["domain"], name=r["name"] or "", url=f"https://{r['domain']}", source="recheck",
                                       source_url=r["source_url"] or "", headline=r["headline"] or "", funding_round=known), None)]):
                return ready(con)
        left, scouted = cfg["max_ai_checks"], False
        while ready(con) < target and left > 0:
            if (last_customer(con) or began) > began:
                log.info("A customer is active: the search stops here")
                return ready(con)
            if ai_calls(con) >= cfg["ai_calls_per_day"]:
                log.info("The search used its share of today's AI, the rest is for customers")
                return ready(con)
            waiting = [i for i in load_pool(s) if not db.seen_recently(domain=i["company"]["domain"], days=days)]
            if not waiting:
                if SCOUTING.locked():          # the background reading is busy: take its first companies as soon as they are there
                    progress("sources")
                    time.sleep(1)
                    continue
                if scouted:
                    break
                progress("sources")
                scout(con, db, s, emap)
                scouted = True
                continue
            had = ready(con)
            now = waiting[:min(cfg["together"], left)]
            left -= len(now)
            progress("loop", ", ".join(i["company"]["name"] for i in now[:3]) + (f" and {len(now) - 3} more" if len(now) > 3 else ""), total=len(now))
            if not check_all([(Company(**i["company"]), [Page(**p) for p in i["pages"]]) for i in now]):
                return ready(con)
            if quick and ready(con) > had:
                break
        ag.set_setting(con, "auto_leads_at", began.isoformat())
        return ready(con)
    finally:
        db.finish_run(run_id)
        log.info("Search finished: %d leads ready", ready(con))
