"""Stage 1: TechCrunch + Google News RSS -> funding news -> Series A-C B2B software -> shortlist.

Also loads a ready-made list (the "Monday list", or a Dealroom export) with --input.
"""
from __future__ import annotations

import csv
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from .fetch import FetchError, Fetcher, parse_html
from .models import Company, domain_of, slug

log = logging.getLogger("scraper.sources")

NEWS_DOMAINS = {"techcrunch.com", "news.google.com", "google.com", "crunchbase.com", "linkedin.com",
                "twitter.com", "x.com", "dealroom.co", "prnewswire.com", "businesswire.com"}


def google_news_url(query: str, days: int) -> str:
    return (f"https://news.google.com/rss/search?q={quote_plus(f'{query} when:{days}d')}"
            "&hl=en-US&gl=US&ceid=US:en")


def parse_rss(content: bytes, source: str) -> list[dict]:
    items = []
    root = ET.fromstring(content)
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        if "news.google.com" in source and " - " in title:
            title = title.rsplit(" - ", 1)[0]           # drop " - Publisher"
        summary = BeautifulSoup(it.findtext("description") or "", "html.parser").get_text(" ", strip=True)
        try:
            published = parsedate_to_datetime(it.findtext("pubDate") or "")
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            published = None
        items.append({"title": title, "link": (it.findtext("link") or "").strip(),
                      "summary": summary, "published": published, "source": source})
    return items


def gather_news(stage1: dict, fetcher: Fetcher) -> list[dict]:
    days = stage1.get("news_days", 7)
    feeds = list(stage1.get("rss_feeds") or [])
    feeds += [google_news_url(q, days) for q in stage1.get("google_news_queries") or []]
    items: list[dict] = []
    for url in feeds:
        try:
            r = fetcher.get(url, check_robots=False, accept="application/rss+xml, application/xml, text/xml")
            got = parse_rss(r.content, url)
            log.info("  feed %s: %d items", url[:70], len(got))
            items += got
        except (FetchError, ET.ParseError) as e:
            log.warning("  feed failed %s: %s", url[:70], e)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    seen, fresh = set(), []
    for it in sorted(items, key=lambda x: x["published"] or cutoff, reverse=True):
        key = slug(it["title"])
        if key in seen or (it["published"] and it["published"] < cutoff):
            continue
        seen.add(key)
        fresh.append(it)
    return fresh


def resolve_domain(name: str, guess: str, fetcher: Fetcher, hunter) -> tuple[str | None, str]:
    """Find the company's website and confirm its name appears on the homepage. Returns (domain, how)."""
    key = slug(name)
    cands = [(domain_of(guess), "named in the news")] if guess else []
    if hunter:
        try:
            d = hunter.company_domain(name)
            if d:
                cands.append((domain_of(d), "Hunter.io company lookup"))
        except Exception as e:
            log.debug("Hunter company lookup failed for %s: %s", name, e)
    if key:
        cands += [(f"{key}.{tld}", "guessed from the name") for tld in ("com", "io", "ai", "co")]
    for d, how in dict.fromkeys(cands):
        if not d or d in NEWS_DOMAINS:
            continue
        try:
            r = fetcher.get(f"https://{d}")
        except FetchError:
            continue
        page = parse_html(r.text, r.url, "homepage")
        if key and key in slug(page.title + " " + page.text[:3000]):
            return domain_of(r.url), how
    return None, ""



def round_from_news(name: str, fetcher: Fetcher) -> dict | None:
    """The newest funding round a news headline gives for this company: {round, title, link}. None = nothing found.
    Most company websites do not state their round, so this is where it is confirmed."""
    from .ai import round_from_text
    if len(slug(name)) < 3:
        return None
    url = f"https://news.google.com/rss/search?q={quote_plus(chr(34) + name + chr(34) + ' raises series funding')}&hl=en-US&gl=US&ceid=US:en"
    try:
        items = parse_rss(fetcher.get(url, check_robots=False, accept="application/rss+xml, application/xml, text/xml").content, url)
    except (FetchError, ET.ParseError) as e:
        log.info("  funding news for %s not available: %s", name, e)
        return None
    # the company has to be the one raising: "<Name> raises/lands/... Series B", not an investor or a neighbour in the list
    rx = re.compile(rf"(^|[^\w.-]){re.escape(name)}(,[^.;]{{1,60}},|\s\([^)]*\))?\s+(raises|raised|lands|secures|closes|bags|nabs|gets|snags|announces)\b", re.I)
    hits = [i for i in items if i["published"] and rx.search(i["title"]) and round_from_text(i["title"]) != "unknown"]
    if not hits:
        return None
    best = max(hits, key=lambda i: i["published"])
    return {"round": round_from_text(best["title"]), "title": best["title"], "link": best["link"]}


def shortlist_from_news(emap: dict, fetcher: Fetcher, extractor, hunter, db, limit: int) -> list[Company]:
    s1 = emap["stage1"]
    log.info("Stage 1: reading funding news")
    items = gather_news(s1, fetcher)
    found = extractor.companies_from_news(items)
    log.info("Stage 1: %d fresh news items, %d companies named", len(items), len(found))
    allowed = set(s1["funding_rounds_allowed"])
    window = s1.get("dedupe_window_days", 60)
    out: list[Company] = []
    seen: set[str] = set()
    for f in found:
        name = (f.get("name") or "").strip()
        key = slug(name)
        if not key or key in seen:
            continue
        seen.add(key)
        rnd = f.get("funding_round") or "unknown"
        if rnd not in allowed:
            log.info("  skip %s: round %s is outside %s", name, rnd, sorted(allowed))
            continue
        if f.get("is_b2b_software") is False:
            log.info("  skip %s: not B2B software", name)
            continue
        if db.seen_recently(name=name, days=window):
            log.info("  skip %s: already checked in the last %d days", name, window)
            continue
        domain, how = resolve_domain(name, f.get("domain_guess") or "", fetcher, hunter)
        if not domain:
            log.info("  skip %s: could not find its website", name)
            continue
        if domain in {c.domain for c in out} or db.seen_recently(domain=domain, days=window):
            continue
        item = items[f["item"]] if isinstance(f.get("item"), int) and f["item"] < len(items) else {}
        out.append(Company(domain=domain, name=name, url=f"https://{domain}", source="news",
                           source_url=item.get("link", ""), headline=item.get("title", ""), funding_round=rnd,
                           domain_note="" if how != "guessed from the name" else
                           f"Website {domain} was guessed from the name '{name}': check it is the company in the news."))
        log.info("  shortlisted %s (%s, %s)", name, domain, rnd)
        if len(out) >= limit:
            break
    return out


def load_input(path: str) -> list[Company]:
    """A .txt of websites (one per line) or a CSV with a domain/website/url column
    (optional name and funding_round columns), e.g. a Dealroom export."""
    text = Path(path).read_text()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    companies: list[Company] = []
    header = [h.strip().lower() for h in lines[0].split(",")] if lines else []
    col = next((h for h in ("domain", "website", "url") if h in header), None)
    if col:
        for row in csv.DictReader(lines):
            row = {re.sub(r"\s+", "_", k.strip().lower()): (v or "").strip() for k, v in row.items() if k}
            if not row.get(col):
                continue
            d = domain_of(row[col])
            rnd = re.sub(r"[\s-]+", "_", row.get("funding_round", "").lower()) or None
            companies.append(Company(domain=d, name=row.get("name", ""), url=f"https://{d}",
                                     source="input", funding_round=rnd))
    else:
        for ln in lines:
            url = ln if "://" in ln else f"https://{ln}"
            companies.append(Company(domain=domain_of(ln), url=url, source="input"))
    unique = {c.domain: c for c in companies}
    return list(unique.values())
