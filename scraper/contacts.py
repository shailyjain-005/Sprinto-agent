"""Find the point of contact: Hunter.io domain search + the POC role hierarchy.

Fallback when Hunter finds nobody: email addresses printed on the company's own pages
(e.g. security@, compliance@), ranked so security/compliance inboxes come first.
"""
from __future__ import annotations

import logging
import re

import requests

log = logging.getLogger("scraper.contacts")

HUNTER = "https://api.hunter.io/v2"
DEPARTMENTS = "executive,it,legal,management"


class HunterError(Exception):
    pass


class Hunter:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def _get(self, path: str, params: dict) -> dict:
        try:
            r = requests.get(f"{HUNTER}/{path}", params=params,
                             headers={"X-API-KEY": self.api_key}, timeout=20)
        except requests.RequestException as e:
            raise HunterError(str(e)) from e
        if r.status_code == 429:
            raise HunterError("rate limit or monthly quota reached")
        if r.status_code >= 400:
            try:
                detail = r.json()["errors"][0]["details"]
            except Exception:
                detail = f"HTTP {r.status_code}"
            raise HunterError(detail)
        return r.json().get("data") or {}

    def domain_search(self, domain: str, department: str | None = None, limit: int = 10) -> list[dict]:
        params = {"domain": domain, "limit": limit}
        if department:
            params["department"] = department
        return self._get("domain-search", params).get("emails") or []

    def company_domain(self, company_name: str) -> str | None:
        return self._get("domain-search", {"company": company_name, "limit": 1}).get("domain")


def pick_poc(emails: list[dict], hierarchy: list[dict]) -> dict | None:
    """Best person by role tier, then by Hunter's confidence score."""
    for tier in hierarchy:
        rxs = [re.compile(t, re.I) for t in tier["titles"]]
        matches = [e for e in emails if e.get("position") and any(rx.search(e["position"]) for rx in rxs)]
        if matches:
            best = max(matches, key=lambda e: e.get("confidence") or 0)
            name = " ".join(x for x in (best.get("first_name"), best.get("last_name")) if x)
            return {"name": name, "title": best.get("position") or "", "email": best.get("value"),
                    "confidence": best.get("confidence"), "tier": tier["tier"], "source": "hunter.io",
                    "verification": (best.get("verification") or {}).get("status")}
    return None


ROLE_INBOX_RANK = [r"security|trust|compliance|privacy|dpo|gdpr", r"cto|engineering|tech",
                   r"ceo|founder", r"sales|hello|contact|info|team"]


def rank_site_emails(emails: list[str], domain: str) -> list[str]:
    """Emails seen on the company's own site, on its domain, best role inbox first."""
    own = [e for e in emails if e.split("@")[-1].endswith(domain.split(":")[0])] or emails

    def rank(e: str) -> int:
        local = e.split("@")[0]
        for i, rx in enumerate(ROLE_INBOX_RANK):
            if re.search(rx, local):
                return i
        return len(ROLE_INBOX_RANK)

    return sorted(dict.fromkeys(own), key=rank)


def find_contact(result, hunter: Hunter | None, emap: dict) -> None:
    """Fill result.contact (best POC) and result.other_emails. Never raises."""
    domain = result.company.domain
    site_emails = rank_site_emails([e for p in result.pages for e in p.emails], domain)
    result.other_emails = site_emails

    if hunter:
        try:
            emails = hunter.domain_search(domain, department=DEPARTMENTS)
            if not emails:
                emails = hunter.domain_search(domain)
            poc = pick_poc(emails, emap["poc_hierarchy"])
            if poc:
                result.contact = poc
                return
            result.notes.append(f"Hunter.io returned {len(emails)} emails; none matched the POC role hierarchy.")
        except HunterError as e:
            result.notes.append(f"Hunter.io error: {e}")
    else:
        result.notes.append("Hunter.io skipped: HUNTER_API_KEY is not set.")

    if site_emails:
        result.contact = {"name": "", "title": "role inbox found on website", "email": site_emails[0],
                          "confidence": None, "tier": "fallback - website", "source": "website",
                          "verification": None}
