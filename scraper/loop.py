"""The scraping loop, per company:

  scrape homepage -> extract data -> qualify -> (needs more info) fetch another page -> extract -> qualify ...
  until: fit (enough evidence), drop (not a fit), or flag (limit of extra pages reached).
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

from .fetch import FetchError, Fetcher, parse_html
from .models import Candidate, Company, Decision, Page, Result
from .qualify import qualify

log = logging.getLogger("scraper.loop")

ATS_PATTERNS = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)")),
    ("lever", re.compile(r"jobs\.lever\.co/([A-Za-z0-9_.-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.-]+)")),
]
SKIP_EXT = re.compile(r"\.(pdf|png|jpe?g|gif|svg|webp|zip|mp4|xml|json|css|js)$", re.I)


def _host(url: str) -> str:
    h = urlparse(url).netloc.lower()
    return h[4:] if h.startswith("www.") else h


def discover(page: Page, base_host: str, cfg: dict) -> list[Candidate]:
    """Classify links on a page into page kinds we might want to fetch next."""
    out: list[Candidate] = []
    for href, text in page.links:
        for provider, rx in ATS_PATTERNS:
            m = rx.search(href)
            if m and m.group(1).lower() not in ("embed", "v1"):
                out.append(Candidate(url=f"{provider}:{m.group(1)}", kind="jobs", ats=(provider, m.group(1))))
        if not href.startswith("http"):
            continue
        host, path = _host(href), urlparse(href).path
        same_site = host == base_host or host.endswith("." + base_host)
        trust_host = any(t in host for t in cfg["trust_hosts"])
        if not (same_site or trust_host) or SKIP_EXT.search(path) or (same_site and path.strip("/") == ""):
            continue
        if trust_host:
            out.append(Candidate(url=href, kind="trust", depth=path.count("/")))
            continue
        haystack = f"{path} {host.split('.')[0]} {text}".lower()
        for kind in cfg["page_priority"]:
            if any(pat in haystack for pat in cfg["link_patterns"].get(kind, [])):
                out.append(Candidate(url=href, kind=kind, depth=path.rstrip("/").count("/")))
                break
    return out


def guesses(home_url: str, found: list[Candidate], cfg: dict) -> list[Candidate]:
    p = urlparse(home_url)
    origin = f"{p.scheme}://{p.netloc}"
    have = {c.kind for c in found}
    return [Candidate(url=origin + path, kind=kind, guess=True, depth=9)
            for kind, paths in cfg["path_guesses"].items() if kind not in have for path in paths]


def shows_certificates(url: str) -> bool:
    """example.com/security, /trust, /trust-center or trust.example.com: not a product page that only has "security" in its name."""
    u = urlparse(url)
    return u.netloc.lower().startswith("trust.") or bool(re.search(r"(^|/)(trust|security|compliance|trust-cent(er|re)|soc-?2)/?$", u.path.lower()))


def pick_next(queue: list[Candidate], seen: set, fetched_kinds: list, missing: list, emap: dict):
    """Prefer page kinds that could show a still-missing signal, then the configured priority."""
    priority = emap["loop"]["page_priority"]
    wanted = {k for n in missing for k in emap["signals"][n].get("look_on", [])}

    def key(c: Candidate):
        return (c.kind not in wanted, c.kind in fetched_kinds,
                priority.index(c.kind) if c.kind in priority else 99, c.guess, c.depth)

    for c in sorted(queue, key=key):
        if c.url not in seen:
            return c
    return None


def fetch_ats(fetcher: Fetcher, provider: str, token: str) -> Page:
    """Public job-board APIs (no scraping needed) -> a 'jobs' page listing open role titles."""
    if provider == "greenhouse":
        data = fetcher.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", False, "application/json").json()
        titles, url = [j.get("title", "") for j in data.get("jobs", [])], f"https://boards.greenhouse.io/{token}"
    elif provider == "lever":
        data = fetcher.get(f"https://api.lever.co/v0/postings/{token}?mode=json", False, "application/json").json()
        titles, url = [j.get("text", "") for j in data], f"https://jobs.lever.co/{token}"
    else:
        data = fetcher.get(f"https://api.ashbyhq.com/posting-api/job-board/{token}", False, "application/json").json()
        titles, url = [j.get("title", "") for j in data.get("jobs", [])], f"https://jobs.ashbyhq.com/{token}"
    text = f"{len(titles)} open roles on {provider}: " + "; ".join(t for t in titles[:150] if t)
    return Page(url=url, kind="jobs", title=f"{token} jobs", text=text)


def fetch_candidate(c: Candidate, fetcher: Fetcher, home: Page) -> Page:
    if c.ats:
        return fetch_ats(fetcher, *c.ats)
    r = fetcher.get(c.url)
    if "html" not in r.headers.get("Content-Type", "html"):
        raise FetchError(f"{c.url}: not HTML")
    if c.guess and _host(r.url) == _host(home.url) and urlparse(r.url).path.strip("/") == urlparse(home.url).path.strip("/"):
        raise FetchError(f"{c.url}: redirected to homepage")   # soft 404
    page = parse_html(r.text, r.url, c.kind)
    if page.text == home.text:
        raise FetchError(f"{c.url}: same content as homepage (JavaScript shell or soft 404)")
    return page


def trust_check(res: Result) -> None:
    """A trust center that shows its text only in a browser hides the certificates from us: say so, don't guess."""
    hidden = next((p for p in res.pages if urlparse(p.url).netloc.startswith("trust.") and len(p.text) < 400), None)
    in_progress = (res.evidence.get("signals") or {}).get("compliance_gap", {}).get("present")
    if res.decision.status == "fit" and hidden and not in_progress:
        vendor = next((v for v in ("Vanta", "Drata", "SafeBase", "Secureframe") if f"run by {v}" in hidden.text), "")
        res.decision.status = "flag"
        res.decision.reason = (f"May already be certified: its trust page {hidden.url} " + (f"is run by {vendor}, a Sprinto competitor, and " if vendor else "")
                               + "can only be read in a browser")
        log.info("   %s", res.decision.reason)


def judge_pages(company: Company, pages: list, extractor, emap: dict) -> Result:
    """The full decision with one AI question, over pages that were already read."""
    ev = extractor.extract(company, pages)
    res = Result(company=company, pages=pages)
    res.evidence, res.decision = ev, qualify(ev, emap, company.funding_round, False)
    res.iterations.append({"iteration": 1, "status": res.decision.status, "score": res.decision.score, "reason": res.decision.reason,
                           "pages": len(pages), "mode": ev.get("mode")})
    trust_check(res)
    return res


def process_company(company: Company, fetcher: Fetcher, extractor, emap: dict, find_round=None) -> Result:
    cfg = emap["loop"]
    res = Result(company=company)
    if company.domain_note:
        res.notes.append(company.domain_note)
    home_url = company.url or f"https://{company.domain}"
    try:
        r = fetcher.get(home_url)
    except FetchError as e:
        res.decision = Decision("flag", 0, f"Homepage could not be fetched: {e}")
        return res
    home = parse_html(r.text, r.url, "homepage")
    res.pages.append(home)
    log.info("   homepage %s (%d chars)", home.url, len(home.text))
    if len(home.text) < cfg["min_homepage_chars"]:
        res.notes.append("Homepage has little text; it may be rendered by JavaScript.")

    base_host = _host(r.url)
    queue = discover(home, base_host, cfg)
    queue += guesses(r.url, queue, cfg)
    listed = {c.url.rstrip("/") for c in queue}
    queue += [Candidate(url=u, kind=k, guess=True, depth=9) for k in ("security", "trust")       # tried even when other pages mention security
              if (u := f"{urlparse(r.url).scheme}://{urlparse(r.url).netloc}/{k}") not in listed]
    if re.fullmatch(r"[a-z0-9-]+(\.[a-z]+)+", base_host):          # trust.example.com is often not linked anywhere
        queue.append(Candidate(url=f"https://trust.{base_host}/", kind="trust", guess=True, depth=8))
    seen = {home_url, home.url}
    max_extra, extra, attempts = cfg["max_extra_pages"], 0, 0
    max_attempts = max_extra * 3

    while True:
        ev = extractor.extract(company, res.pages)
        if find_round and not company.funding_round and ev["funding_stage"] == "unknown" and not any(d["present"] for d in ev["disqualifiers"].values()):
            news, find_round = find_round(company.name or ev["company_name"] or company.domain, fetcher), None      # looked up once
            if news:
                company.funding_round, company.source_url, company.headline = news["round"], news["link"], news["title"]
                log.info("   funding from the news: %s", news["title"])
        can_more = extra < max_extra and attempts < max_attempts and any(c.url not in seen for c in queue)
        dec = qualify(ev, emap, company.funding_round, can_more)
        # a certificate is usually shown on the trust or security page: never call it a fit before looking there
        proof = [c for c in queue if shows_certificates(c.url) and c.url not in seen]
        proof = [c for c in proof if c.url.startswith("https://trust.")] or proof         # the trust center says the most
        look_first = dec.status == "fit" and can_more and proof and sum(shows_certificates(p.url) for p in res.pages) < 2
        if look_first:
            dec.status, dec.reason = "needs_more_info", "Looks like a fit; checking the security page for certificates first"
        res.evidence, res.decision = ev, dec
        res.iterations.append({"iteration": len(res.iterations) + 1, "status": dec.status, "score": dec.score,
                               "reason": dec.reason, "pages": len(res.pages), "mode": ev.get("mode")})
        log.info("   iteration %d: %s", len(res.iterations), dec.reason)
        if dec.status != "needs_more_info":
            break

        page = None
        while page is None and attempts < max_attempts and extra < max_extra:
            cand = pick_next(proof if look_first else queue, seen, [p.kind for p in res.pages], dec.missing, emap)
            if cand is None:
                break
            seen.add(cand.url)
            attempts += 1
            try:
                page = fetch_candidate(cand, fetcher, home)
                log.info("   + %s page %s", cand.kind, page.url)
            except (FetchError, ValueError) as e:
                log.debug("   - %s: %s", cand.url, e)
        if page is None:
            # nothing else reachable: decide with what we have
            dec = qualify(ev, emap, company.funding_round, False)
            res.decision = dec
            res.iterations.append({"iteration": len(res.iterations) + 1, "status": dec.status, "score": dec.score,
                                   "reason": dec.reason, "pages": len(res.pages), "mode": ev.get("mode")})
            log.info("   no more pages: %s", dec.reason)
            break
        res.pages.append(page)
        extra += 1
        seen.add(page.url)
        queue += discover(page, base_host, cfg)

    trust_check(res)
    if not company.name:
        company.name = res.evidence.get("company_name") or home.title.split("|")[0].strip() or company.domain
    return res
