"""Email sending, locked to the allow list (TEST_RECIPIENT + ALLOWED_RECIPIENTS): anything else is refused.

Order: your Gmail (when Google is connected with send permission), then Resend, then SMTP."""
from __future__ import annotations

import smtplib
import ssl

import requests
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from .config import Settings


class SendError(Exception):
    pass


def send_trial_email(s: Settings, to: str, subject: str, body: str, headers: dict | None = None,
                     thread_id: str = "") -> str:
    if not to or to.strip().lower() not in s.allowed():
        raise SendError("Blocked: this address is not on the allow list (TEST_RECIPIENT / ALLOWED_RECIPIENTS).")
    if "[your name]" in body.lower():
        raise SendError('Add your name first: the email still says "[Your name]".')
    from . import google as gg
    if gg.can_send():
        try:
            return "gmail:" + gg.Google().send(to.strip(), subject, body, s.sender_name, headers, thread_id)
        except gg.GoogleError as e:
            raise SendError(f"Gmail could not send it: {e}") from None
        except Exception as e:      # connection lost half-way: it may have gone out, so this is never sent again by itself
            raise SendError(f"Gmail did not answer ({e.__class__.__name__}). Check your Sent folder before sending it again.") from None
    if s.resend_api_key:
        return _send_resend(s, to, subject, body, headers)
    if not s.sender_email:
        raise SendError("SENDER_EMAIL is not set in the settings file.")
    if not s.smtp_password:
        raise SendError("The email password is not set yet. Add SMTP_PASSWORD (an App Password) to the settings file.")
    if "[your name]" in body.lower():
        raise SendError('Add your name first: the email still says "[Your name]".')
    msg = EmailMessage()
    msg["From"] = formataddr((s.sender_name, s.sender_email))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=s.sender_email.split("@")[-1])
    msg.set_content(body)
    try:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(s.sender_email, s.smtp_password)
            smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise SendError("Login failed. Check the App Password in the settings file "
                        "(a normal password will not work).") from None
    except (smtplib.SMTPException, OSError) as e:
        raise SendError(f"Could not send: {e.__class__.__name__}: {e}") from None


def _send_resend(s: Settings, to: str, subject: str, body: str, headers: dict | None = None) -> str:
    """Resend API. Without a verified domain, Resend only allows from onboarding@resend.dev
    and only to the address the Resend account was created with."""
    payload = {"from": formataddr((s.sender_name, s.resend_from)), "to": [to], "subject": subject, "text": body}
    if s.sender_email:
        payload["reply_to"] = s.sender_email
    if headers:                       # In-Reply-To / References keep the reply in the same thread
        payload["headers"] = {k: v for k, v in headers.items() if v}
    try:
        r = requests.post("https://api.resend.com/emails", json=payload, timeout=30,
                          headers={"Authorization": f"Bearer {s.resend_api_key}"})
    except requests.RequestException as e:
        raise SendError(f"Could not reach Resend: {e.__class__.__name__}") from None
    if r.status_code >= 400:
        try:
            detail = r.json().get("message") or r.text
        except ValueError:
            detail = r.text
        hint = " To send to other people, click Connect Google in Settings and allow sending." if r.status_code == 403 else ""
        raise SendError(f"Resend refused it (HTTP {r.status_code}): {detail[:300]}{hint}")
    try:
        return r.json().get("id", "")
    except ValueError:
        return ""
