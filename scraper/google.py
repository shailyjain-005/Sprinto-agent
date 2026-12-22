"""Google connector: read customer replies from Gmail, check free/busy, book meetings.

One-time sign-in (you do it in your browser):   .venv/bin/python -m scraper.google connect
Needs secrets/google_client.json (OAuth "Desktop app" client from Google Cloud Console).
The sign-in token is saved in secrets/google_token.json. Both files stay on this computer.

Gmail: read replies and send emails (only to the allow list, checked in mailer.py).
Calendar access covers free/busy and creating events.
"""
from __future__ import annotations

import base64
import re
import sys
import uuid
from datetime import datetime
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

from .config import ROOT

SECRETS = ROOT / "secrets"
CLIENT_FILE = SECRETS / "google_client.json"
TOKEN_FILE = SECRETS / "google_token.json"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.freebusy",
]
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
CAL = "https://www.googleapis.com/calendar/v3"


class GoogleError(Exception):
    pass


THREADS: dict[str, str] = {}        # id of an email we sent -> its Gmail thread
_SUBJECTS: dict[str, str] = {}      # gmail message id -> subject, so other mail is never downloaded twice


SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"


def can_send() -> bool:
    """True when the saved sign-in includes permission to send email."""
    import json
    try:
        return SEND_SCOPE in (json.loads(TOKEN_FILE.read_text()).get("scopes") or [])
    except (OSError, ValueError):
        return False


def status() -> dict:
    return {"client_file": CLIENT_FILE.exists(), "connected": TOKEN_FILE.exists(), "can_send": can_send()}


def connect() -> str:
    """Opens the Google sign-in page in your browser. Returns the connected account's email."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    if not CLIENT_FILE.exists():
        raise GoogleError(f"Missing {CLIENT_FILE.relative_to(ROOT)}: download it from Google Cloud Console first.")
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_FILE), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, prompt="consent",
                                  success_message="Connected. You can close this tab and go back to the dashboard.")
    SECRETS.mkdir(exist_ok=True)
    TOKEN_FILE.write_text(creds.to_json())
    TOKEN_FILE.chmod(0o600)
    return Google().account_email()


class Google:
    def __init__(self):
        from google.auth.transport.requests import AuthorizedSession, Request
        from google.oauth2.credentials import Credentials
        if not TOKEN_FILE.exists():
            raise GoogleError("Google is not connected yet.")
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE))
        if not creds.valid:
            try:
                creds.refresh(Request())
            except Exception as e:
                raise GoogleError(f"Google sign-in expired; connect again ({e.__class__.__name__}).") from None
            TOKEN_FILE.write_text(creds.to_json())
        self.http = AuthorizedSession(creds)
        self._recent = None

    def _get(self, url, **params):
        r = self.http.get(url, params=params, timeout=30)
        if r.status_code >= 400:
            raise GoogleError(f"Google said {r.status_code}: {r.text[:200]}")
        return r.json()

    def _post(self, url, body, **params):
        r = self.http.post(url, json=body, params=params, timeout=30)
        if r.status_code >= 400:
            raise GoogleError(f"Google said {r.status_code}: {r.text[:200]}")
        return r.json()

    # ── Gmail (read-only) ───────────────────────────────────────────────────
    def account_email(self) -> str:
        return self._get(f"{GMAIL}/profile")["emailAddress"]

    def send(self, to: str, subject: str, body: str, from_name: str = "", headers: dict | None = None,
             thread_id: str = "") -> str:
        """Send a plain-text email from the connected Gmail, inside thread_id when given. Returns Gmail's message id."""
        from email.message import EmailMessage
        from email.utils import formataddr
        msg = EmailMessage()
        msg["From"] = formataddr((from_name, self.account_email())) if from_name else self.account_email()
        msg["To"] = to
        msg["Subject"] = subject
        for k, v in (headers or {}).items():
            if v:
                msg[k] = v
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        try:
            sent = self._post(f"{GMAIL}/messages/send", {"raw": raw} | ({"threadId": thread_id} if thread_id else {}))
        except GoogleError as e:
            if not thread_id or not re.match(r"Google said (400|404)", str(e)):
                raise
            sent = self._post(f"{GMAIL}/messages/send", {"raw": raw})      # that thread is gone: it was refused, so send it alone
        THREADS[sent["id"]] = sent.get("threadId", "")
        return sent["id"]

    def display_name(self, email: str) -> str:
        """The name this person shows in emails already in your Gmail ("" if none)."""
        from email.utils import getaddresses
        from .drafts import first_name
        for q, field in ((f"from:{email}", "from"), (f"to:{email}", "to")):
            try:
                ids = self._get(f"{GMAIL}/messages", q=q, maxResults=6).get("messages", [])
                for x in ids:
                    m = self._get(f"{GMAIL}/messages/{x['id']}", format="metadata", metadataHeaders=field.capitalize())
                    for hd in m["payload"].get("headers", []):
                        for name, addr in getaddresses([hd["value"]]):
                            if addr.lower() == email.lower() and first_name(name.strip().strip('"')):   # not "Sprinto"
                                return name.strip().strip('"')
            except GoogleError:
                return ""
        return ""

    def _subject_of(self, mid: str) -> str:
        if mid not in _SUBJECTS:          # each message's subject is looked up once, then remembered
            m = self._get(f"{GMAIL}/messages/{mid}", format="metadata", metadataHeaders="Subject")
            _SUBJECTS[mid] = next((h["value"] for h in m["payload"].get("headers", []) if h["name"].lower() == "subject"), "")
        return _SUBJECTS[mid]

    def _newest_inbox(self) -> list[str]:
        """The 25 newest inbox messages, read straight from the inbox (no search, so no delay)."""
        if self._recent is None:
            self._recent = [m["id"] for m in self._get(f"{GMAIL}/messages", labelIds="INBOX", maxResults=25).get("messages", [])]
        return self._recent

    def find_replies(self, subject: str, after: datetime | None = None, skip: set | None = None) -> list[dict]:
        """Messages whose subject is 'Re: <subject>' (newest last), with the quoted history removed."""
        q = f'subject:"{subject}" -from:resend.dev -in:drafts newer_than:30d'
        ids = [m["id"] for m in self._get(f"{GMAIL}/messages", q=q, maxResults=20).get("messages", [])]
        want = re.sub(r"\s+", " ", subject).strip().lower()
        for mid in self._newest_inbox():
            if mid not in ids and not (skip and mid in skip) and want in re.sub(r"\s+", " ", self._subject_of(mid)).lower():
                ids.append(mid)
        out = []
        for mid in ids:
            if skip and mid in skip:
                continue          # already handled: no need to download it again
            if mid in _SUBJECTS and not re.match(r"\s*(re|aw|sv)\s*:", _SUBJECTS[mid], re.I):
                continue          # known to be our own first email, not a reply
            m = self._get(f"{GMAIL}/messages/{mid}", format="full")
            if "DRAFT" in m.get("labelIds", []):
                continue          # still being typed (Gmail saves it every few seconds): not sent, so not a reply
            h = {x["name"].lower(): x["value"] for x in m["payload"].get("headers", [])}
            subj = h.get("subject", "")
            _SUBJECTS[mid] = subj
            if not re.match(r"\s*(re|aw|sv)\s*:", subj, re.I):
                continue          # our own sent copy, not a reply
            when = parsedate_to_datetime(h["date"]) if h.get("date") else None
            if after and when and when <= after:
                continue
            out.append({"gmail_id": mid, "thread_id": m["threadId"], "from": parseaddr(h.get("from", ""))[1],
                        "from_name": parseaddr(h.get("from", ""))[0].strip().strip('"'),
                        "subject": subj, "message_id": h.get("message-id", ""), "date": when.isoformat() if when else "",
                        "text": strip_quoted(_plain_text(m["payload"]))})
        return sorted(out, key=lambda x: x["date"])

    # ── Calendar ────────────────────────────────────────────────────────────
    def busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        r = self._post(f"{CAL}/freeBusy", {"timeMin": start.isoformat(), "timeMax": end.isoformat(),
                                           "items": [{"id": "primary"}]})
        return [(datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
                 datetime.fromisoformat(b["end"].replace("Z", "+00:00")))
                for b in r["calendars"]["primary"].get("busy", [])]

    def cancel(self, event_id: str) -> None:
        """Remove a call this agent booked (it was moved to another time). Google tells the customer."""
        r = self.http.delete(f"{CAL}/calendars/primary/events/{event_id}", params={"sendUpdates": "all"}, timeout=30)
        if r.status_code >= 400 and r.status_code not in (404, 410):       # already gone is fine
            raise GoogleError(f"Google said {r.status_code}: {r.text[:200]}")

    def book(self, start: datetime, end: datetime, summary: str, description: str, attendee: str) -> dict:
        ev = self._post(f"{CAL}/calendars/primary/events", {
            "summary": summary, "description": description,
            "start": {"dateTime": start.isoformat(), "timeZone": "Asia/Kolkata"},
            "end": {"dateTime": end.isoformat(), "timeZone": "Asia/Kolkata"},
            "attendees": [{"email": attendee}],
            "conferenceData": {"createRequest": {"requestId": uuid.uuid4().hex,
                                                 "conferenceSolutionKey": {"type": "hangoutsMeet"}}},
            "reminders": {"useDefault": True},
        }, conferenceDataVersion=1, sendUpdates="all")
        return {"event_id": ev["id"], "link": ev.get("htmlLink", ""), "meet": ev.get("hangoutLink", "")}


def _plain_text(payload: dict) -> str:
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "replace")
    for part in payload.get("parts", []) or []:
        t = _plain_text(part)
        if t:
            return t
    if payload.get("mimeType") == "text/html" and payload.get("body", {}).get("data"):
        html = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", "replace")
        return re.sub(r"<[^>]+>", " ", html)
    return ""


def strip_quoted(text: str) -> str:
    """Keep only what the customer wrote: drop '> quoted' lines and everything after 'On ... wrote:'."""
    keep = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if re.match(r"\s*On .+wrote:\s*$", line) or re.match(r"\s*-{2,}\s*Original Message", line, re.I) \
                or re.match(r"\s*From:\s", line):
            break
        if line.lstrip().startswith(">"):
            continue
        keep.append(line)
    return "\n".join(keep).strip()


if __name__ == "__main__":
    if sys.argv[1:] == ["connect"]:
        print("Opening Google sign-in in your browser…")
        print("Connected:", connect())
    else:
        print("usage: python -m scraper.google connect")
