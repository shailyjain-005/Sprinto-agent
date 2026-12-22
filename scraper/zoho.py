"""Zoho CRM connector (Leads, Notes, Meetings).

Before the agent replies:  find the lead by email (create it if new): status, last notes.
After each step:           add a note, set Lead Status, add the booked meeting to Meetings.

One-time setup (Zoho "Self Client"): put ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET and a fresh
ZOHO_GRANT_CODE in .env, then run:   .venv/bin/python -m scraper.zoho connect
That swaps the 10-minute code for a long-lived refresh token in secrets/zoho_token.json.
Scope for the code: ZohoCRM.modules.leads.ALL,ZohoCRM.modules.notes.ALL,ZohoCRM.modules.events.ALL
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime

import requests

from .config import ROOT

TOKEN_FILE = ROOT / "secrets" / "zoho_token.json"
ACCOUNTS = ["https://accounts.zoho.in", "https://accounts.zoho.com", "https://accounts.zoho.eu",
            "https://accounts.zoho.com.au", "https://accounts.zoho.jp", "https://accounts.zohocloud.ca"]
# Zoho's standard Lead Status picklist values
LEAD_STATUS = {"replied": "Contacted", "handed_over": "Contacted", "meeting_booked": "Pre-Qualified",
               "not_now": "Contact in Future", "not_interested": "Not Qualified"}


class ZohoError(Exception):
    pass


def status() -> dict:
    return {"connected": TOKEN_FILE.exists()}


def connect() -> str:
    """Swap the one-time grant code for a refresh token. Tries each Zoho data centre."""
    cid, secret, code = (os.environ.get(k, "").strip() for k in ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_GRANT_CODE"))
    if not (cid and secret and code):
        raise ZohoError("Fill ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET and ZOHO_GRANT_CODE in the settings file first.")
    last = ""
    for acc in ACCOUNTS:
        r = requests.post(f"{acc}/oauth/v2/token", timeout=30, data={
            "grant_type": "authorization_code", "client_id": cid, "client_secret": secret, "code": code})
        j = r.json() if r.text else {}
        if j.get("refresh_token"):
            TOKEN_FILE.parent.mkdir(exist_ok=True)
            TOKEN_FILE.write_text(json.dumps({"refresh_token": j["refresh_token"], "accounts": acc,
                                              "api_domain": j.get("api_domain", acc.replace("accounts", "www.zohoapis")),
                                              "client_id": cid, "client_secret": secret}))
            TOKEN_FILE.chmod(0o600)
            return acc
        last = j.get("error", r.text[:120])
    raise ZohoError(f"Zoho did not accept the code ({last}). Codes expire after a few minutes: make a new one.")


class Zoho:
    _cache: dict = {}

    def __init__(self):
        if not TOKEN_FILE.exists():
            raise ZohoError("Zoho CRM is not connected yet.")
        self.cfg = json.loads(TOKEN_FILE.read_text())
        self.api = self.cfg["api_domain"].rstrip("/") + "/crm/v7"

    def _token(self) -> str:
        c = Zoho._cache
        if c.get("token") and c.get("exp", 0) > time.time() + 60:
            return c["token"]
        r = requests.post(f"{self.cfg['accounts']}/oauth/v2/token", timeout=30, data={
            "grant_type": "refresh_token", "refresh_token": self.cfg["refresh_token"],
            "client_id": self.cfg["client_id"], "client_secret": self.cfg["client_secret"]})
        j = r.json()
        if "access_token" not in j:
            raise ZohoError(f"Zoho sign-in failed: {j.get('error', r.text[:120])}")
        c.update(token=j["access_token"], exp=time.time() + int(j.get("expires_in", 3600)))
        return c["token"]

    def _req(self, method, path, body=None, params=None):
        r = requests.request(method, self.api + path, json=body, params=params, timeout=30,
                             headers={"Authorization": f"Zoho-oauthtoken {self._token()}"})
        if r.status_code == 204:
            return {}
        j = r.json() if r.text else {}
        if r.status_code >= 400:
            raise ZohoError(f"Zoho said {r.status_code}: {json.dumps(j)[:200]}")
        for row in j.get("data", []) if isinstance(j.get("data"), list) else []:
            if isinstance(row, dict) and row.get("status") == "error":
                raise ZohoError(f"Zoho refused: {row.get('message')} {json.dumps(row.get('details'))[:150]}")
        return j

    def check(self) -> str:
        self._req("GET", "/Leads", params={"fields": "Email", "per_page": 1})
        return "ok"

    # ── read ────────────────────────────────────────────────────────────────
    def find_lead(self, email: str) -> dict | None:
        j = self._req("GET", "/Leads/search", params={"email": email})
        return (j.get("data") or [None])[0]

    def ensure_contact(self, email: str, first: str = "", last: str = "", company: str = "", title: str = "") -> dict:
        lead = self.find_lead(email)
        if lead:
            return lead
        rec = {"Email": email, "Last_Name": last or first or email.split("@")[0], "Company": company or "Unknown",
               "Lead_Source": "Cold Call", "Lead_Status": "Attempted to Contact"}
        if first and last:
            rec["First_Name"] = first
        if title:
            rec["Designation"] = title
        j = self._req("POST", "/Leads", {"data": [rec]})
        return {"id": j["data"][0]["details"]["id"], **rec}

    def notes_for(self, lead_id: str, n: int = 3) -> list[str]:
        j = self._req("GET", f"/Leads/{lead_id}/Notes", params={"fields": "Note_Title,Note_Content", "per_page": n})
        return [(x.get("Note_Content") or "")[:300] for x in j.get("data", [])]

    def context(self, email: str, first: str = "", last: str = "", company: str = "", title: str = "") -> dict:
        """What the agent sees from Zoho before deciding (step 4 on the map)."""
        lead = self.ensure_contact(email, first, last, company, title)
        return {"contact_id": lead["id"],
                "name": " ".join(x for x in (lead.get("First_Name"), lead.get("Last_Name")) if x),
                "title": lead.get("Designation") or title, "company": lead.get("Company") or company,
                "lead_status": lead.get("Lead_Status") or "", "recent_notes": self.notes_for(lead["id"])}

    # ── write ───────────────────────────────────────────────────────────────
    def log_note(self, lead_id: str, text: str, title: str = "Sprinto agent") -> None:
        self._req("POST", f"/Leads/{lead_id}/Notes", {"data": [{"Note_Title": title, "Note_Content": text}]})

    def set_status(self, lead_id: str, key: str) -> None:
        if key in LEAD_STATUS:
            self._req("PUT", f"/Leads/{lead_id}", {"data": [{"Lead_Status": LEAD_STATUS[key]}]})

    def log_meeting(self, lead_id: str, start: datetime, end: datetime, title: str, meet_link: str = "") -> str:
        j = self._req("POST", "/Events", {"data": [{
            "Event_Title": title, "Start_DateTime": start.isoformat(timespec="seconds"),
            "End_DateTime": end.isoformat(timespec="seconds"), "What_Id": {"id": lead_id}, "$se_module": "Leads",
            "Description": f"Booked by the Sprinto assistant. {meet_link}".strip()}]})
        return j["data"][0]["details"]["id"]


if __name__ == "__main__":
    from .config import load_env
    load_env()
    if sys.argv[1:] == ["connect"]:
        print("Connected to Zoho via", connect())
        print("Check:", Zoho().check())
    else:
        print("usage: python -m scraper.zoho connect")
