from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse


@dataclass
class Company:
    domain: str
    name: str = ""
    url: str = ""
    source: str = "manual"
    source_url: str = ""
    headline: str = ""
    funding_round: str | None = None
    domain_note: str = ""


@dataclass
class Page:
    url: str
    kind: str
    title: str
    text: str
    links: list = field(default_factory=list)    # (absolute_url, anchor_text)
    emails: list = field(default_factory=list)   # addresses printed on the page


@dataclass
class Candidate:
    url: str
    kind: str
    guess: bool = False
    ats: tuple | None = None   # (provider, board token) for job-board APIs
    depth: int = 0


@dataclass
class Decision:
    status: str                 # fit | drop | needs_more_info | flag
    score: int
    reason: str
    present: list = field(default_factory=list)
    missing: list = field(default_factory=list)


@dataclass
class Result:
    company: Company
    pages: list = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    decision: Decision | None = None
    iterations: list = field(default_factory=list)
    contact: dict | None = None
    other_emails: list = field(default_factory=list)
    notes: list = field(default_factory=list)


def domain_of(url_or_domain: str) -> str:
    s = url_or_domain.strip()
    if "://" not in s:
        s = "https://" + s
    host = urlparse(s).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())
