"""Entry point. Daily (cron) run:   python -m scraper.run
Monday list instead of news:       python -m scraper.run --input monday.txt
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from .ai import Extractor
from .config import Settings, load_env, load_evidence_map
from .contacts import Hunter, find_contact
from .db import DB
from .fetch import Fetcher
from .loop import process_company
from .models import Decision, Result
from .report import write_daily_record
from .sources import load_input, round_from_news, shortlist_from_news

log = logging.getLogger("scraper")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Find, qualify and get the right email for Sprinto outbound leads.")
    ap.add_argument("--input", help="txt of websites (one per line) or CSV with a domain/website column; skips news")
    ap.add_argument("--limit", type=int, help="max companies (default: shortlist_size from the Evidence Map)")
    ap.add_argument("--no-ai", action="store_true", help="use keyword rules instead of Gemini")
    ap.add_argument("--evidence-map", help="path to an alternative evidence_map.yaml")
    ap.add_argument("--db", help="SQLite path (default data/leads.db)")
    ap.add_argument("--out", help="output folder (default output/)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    load_env()
    s = Settings.from_env(db=a.db, out=a.out)
    emap = load_evidence_map(a.evidence_map)
    fetcher = Fetcher(s.user_agent, delay=s.request_delay)
    extractor = Extractor(s.gemini_api_key, s.gemini_model, emap, enabled=not a.no_ai)
    hunter = Hunter(s.hunter_api_key) if s.hunter_api_key else None
    db = DB(s.db_path)

    log.info("Extraction: %s | Contacts: %s", extractor.mode_label,
             "Hunter.io + website emails" if hunter else "website emails only (no HUNTER_API_KEY)")
    run_id = db.start_run(f"input:{a.input}" if a.input else "news")
    if a.input:
        companies = load_input(a.input)
        if a.limit:
            companies = companies[: a.limit]
    else:
        companies = shortlist_from_news(emap, fetcher, extractor, hunter, db, a.limit or emap["stage1"]["shortlist_size"])
    if not companies:
        log.warning("No companies to process.")

    results: list[Result] = []
    for i, c in enumerate(companies, 1):
        log.info("── [%d/%d] %s", i, len(companies), c.domain)
        try:
            res = process_company(c, fetcher, extractor, emap, round_from_news)
        except Exception as e:  # one bad site must not stop the run
            log.exception("   crashed on %s", c.domain)
            res = Result(company=c, decision=Decision("flag", 0, f"Scraper error: {e.__class__.__name__}: {e}"))
        if res.decision.status == "fit":
            find_contact(res, hunter, emap)
            p = res.contact or {}
            log.info("   POC: %s", f"{p.get('name') or '-'} <{p.get('email')}> [{p.get('tier')}]" if p else "none found")
        db.save_result(run_id, res)
        results.append(res)
        log.info("   → %s", res.decision.status.upper())

    db.finish_run(run_id)
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    html_path, csv_path = write_daily_record(results, s.output_dir, today)
    fit = [r for r in results if r.decision.status == "fit"]
    log.info("Done: %d fit (%d with an email), %d flagged, %d dropped", len(fit),
             sum(bool(r.contact) for r in fit), sum(r.decision.status == "flag" for r in results),
             sum(r.decision.status == "drop" for r in results))
    log.info("Daily record: %s", html_path)
    log.info("CSV:          %s", csv_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
