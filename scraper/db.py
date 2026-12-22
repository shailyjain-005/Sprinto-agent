"""SQLite store: every company checked, the pages read, the quoted evidence, each loop decision, and the POC."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import Result, slug

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, mode TEXT);
CREATE TABLE IF NOT EXISTS companies (
  id INTEGER PRIMARY KEY, domain TEXT UNIQUE, name TEXT, name_key TEXT, first_seen TEXT, updated_at TEXT,
  last_run_id INTEGER, source TEXT, source_url TEXT, headline TEXT, funding_round TEXT,
  status TEXT, score INTEGER, reason TEXT, one_liner TEXT);
CREATE TABLE IF NOT EXISTS pages (
  id INTEGER PRIMARY KEY, company_id INTEGER, run_id INTEGER, url TEXT, kind TEXT, chars INTEGER);
CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY, company_id INTEGER, run_id INTEGER, kind TEXT, signal TEXT, quote TEXT, url TEXT);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY, company_id INTEGER, run_id INTEGER, iteration INTEGER, status TEXT,
  score INTEGER, reason TEXT, pages INTEGER, mode TEXT);
CREATE TABLE IF NOT EXISTS drafts (
  id INTEGER PRIMARY KEY, company_id INTEGER UNIQUE, to_email TEXT, subject TEXT, body TEXT,
  status TEXT DEFAULT 'draft', created_at TEXT, updated_at TEXT, approved_at TEXT);
CREATE TABLE IF NOT EXISTS contacts (
  id INTEGER PRIMARY KEY, company_id INTEGER, run_id INTEGER, name TEXT, title TEXT, email TEXT,
  confidence INTEGER, tier TEXT, source TEXT, verification TEXT, other_emails TEXT);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")



def connect(path) -> sqlite3.Connection:
    """WAL mode: the dashboard can read while the agent is writing; writers wait up to 30 s instead of failing."""
    con = sqlite3.connect(path, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    return con

class DB:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = connect(path)
        self.conn.executescript(SCHEMA)

    def start_run(self, mode: str) -> int:
        cur = self.conn.execute("INSERT INTO runs(started_at, mode) VALUES (?, ?)", (_now(), mode))
        self.conn.commit()
        return cur.lastrowid

    def finish_run(self, run_id: int) -> None:
        self.conn.execute("UPDATE runs SET finished_at=? WHERE id=?", (_now(), run_id))
        self.conn.commit()

    def seen_recently(self, domain: str | None = None, name: str | None = None, days: int = 60) -> bool:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        if domain:
            row = self.conn.execute("SELECT 1 FROM companies WHERE domain=? AND updated_at>=?", (domain, since)).fetchone()
        else:
            row = self.conn.execute("SELECT 1 FROM companies WHERE name_key=? AND updated_at>=?", (slug(name), since)).fetchone()
        return row is not None

    def save_result(self, run_id: int, res: Result) -> int:
        c, d, ev, now = res.company, res.decision, res.evidence, _now()
        self.conn.execute(
            """INSERT INTO companies(domain, name, name_key, first_seen, updated_at, last_run_id, source, source_url,
                                     headline, funding_round, status, score, reason, one_liner)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(domain) DO UPDATE SET name=excluded.name, name_key=excluded.name_key,
                 updated_at=excluded.updated_at, last_run_id=excluded.last_run_id, source=excluded.source,
                 source_url=excluded.source_url, headline=excluded.headline, funding_round=excluded.funding_round,
                 status=excluded.status, score=excluded.score, reason=excluded.reason, one_liner=excluded.one_liner""",
            (c.domain, c.name, slug(c.name), now, now, run_id, c.source, c.source_url, c.headline,
             c.funding_round or ev.get("funding_stage"), d.status, d.score, d.reason, ev.get("one_liner", "")))
        cid = self.conn.execute("SELECT id FROM companies WHERE domain=?", (c.domain,)).fetchone()[0]
        self.conn.executemany("INSERT INTO pages(company_id, run_id, url, kind, chars) VALUES (?,?,?,?,?)",
                              [(cid, run_id, p.url, p.kind, len(p.text)) for p in res.pages])
        rows = [(cid, run_id, group, name, item["quote"], item["url"])
                for group in ("signals", "disqualifiers") for name, item in ev.get(group, {}).items() if item["present"]]
        if ev.get("funding_quote"):
            rows.append((cid, run_id, "funding", ev["funding_stage"], ev["funding_quote"], ""))
        self.conn.executemany("INSERT INTO evidence(company_id, run_id, kind, signal, quote, url) VALUES (?,?,?,?,?,?)", rows)
        self.conn.executemany(
            "INSERT INTO decisions(company_id, run_id, iteration, status, score, reason, pages, mode) VALUES (?,?,?,?,?,?,?,?)",
            [(cid, run_id, i["iteration"], i["status"], i["score"], i["reason"], i["pages"], i["mode"]) for i in res.iterations])
        if res.contact or res.other_emails:
            p = res.contact or {}
            self.conn.execute(
                """INSERT INTO contacts(company_id, run_id, name, title, email, confidence, tier, source, verification,
                                        other_emails) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (cid, run_id, p.get("name"), p.get("title"), p.get("email"), p.get("confidence"), p.get("tier"),
                 p.get("source"), p.get("verification"), ", ".join(res.other_emails)))
        self.conn.commit()
        return cid
