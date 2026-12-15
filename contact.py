"""
Website forms: deliver each enquiry from /contact and each free trial
application from /trial to the Amverio inbox.

Uses the same Brevo credentials as the order emails (SMTP first, then the
Brevo REST API). The recipient defaults to hello@amverio.co.uk and can be
changed with the CONTACT_TO_EMAIL environment variable. The visitor's address
is set as Reply-To, so replying from the inbox goes straight to them.
"""

import json
import logging
import os
import smtplib
import urllib.request
from email.mime.text import MIMEText
from email.utils import formataddr

log = logging.getLogger("amverio.contact")

DEFAULT_TO = "hello@amverio.co.uk"


def _clean(value: str) -> str:
    # Header values must not contain line breaks (header injection).
    return " ".join((value or "").split())


def send_to_team(subject: str, body: str, reply_name: str, reply_email: str, sender_name: str = "Amverio website") -> bool:
    """Emails a website submission to the Amverio inbox. Returns True if handed to Brevo."""
    to_email = os.environ.get("CONTACT_TO_EMAIL", "").strip() or DEFAULT_TO
    smtp_host = os.environ.get("SMTP_HOST", "smtp-relay.brevo.com").strip()
    try:
        smtp_port = int(os.environ.get("SMTP_PORT", "587").strip())
    except ValueError:
        smtp_port = 587
    smtp_user = os.environ.get("SMTP_USER", "").strip() or os.environ.get("BREVO_SENDER_EMAIL", "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip() or os.environ.get("BREVO_API_KEY", "").strip()
    sender_email = os.environ.get("BREVO_SENDER_EMAIL", "").strip() or smtp_user or "orders@amverio.co.uk"
    subject = _clean(subject)[:200]
    reply_name, reply_email = _clean(reply_name), _clean(reply_email)

    if smtp_user and smtp_pass:
        try:
            msg = MIMEText(body, "plain", "utf-8")
            msg["Subject"] = subject
            msg["From"] = formataddr((sender_name, sender_email))
            msg["To"] = to_email
            msg["Reply-To"] = formataddr((reply_name, reply_email))
            if smtp_port == 465:
                server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10)
            else:
                server = smtplib.SMTP(smtp_host, smtp_port, timeout=10)
                server.ehlo()
                server.starttls()
                server.ehlo()
            server.login(smtp_user, smtp_pass)
            server.sendmail(sender_email, [to_email], msg.as_string())
            server.quit()
            log.info("Website submission sent via SMTP: %s", subject)
            return True
        except Exception as e:
            log.warning("Website submission SMTP error: %s", e)

    api_key = os.environ.get("BREVO_API_KEY", "").strip()
    if api_key.startswith("xkeysib"):
        try:
            payload = {
                "sender": {"name": sender_name, "email": sender_email},
                "to": [{"email": to_email}],
                "replyTo": {"email": reply_email, "name": reply_name},
                "subject": subject,
                "textContent": body,
            }
            req = urllib.request.Request(
                "https://api.brevo.com/v3/smtp/email",
                data=json.dumps(payload).encode("utf-8"),
                headers={"api-key": api_key, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10):
                log.info("Website submission sent via Brevo API: %s", subject)
                return True
        except Exception as e:
            log.warning("Website submission Brevo API error: %s", e)

    log.error("Website submission could not be delivered (no working email credentials): %s", subject)
    return False


def send_contact_message(name: str, email: str, phone: str, company: str, interest: str, message: str) -> bool:
    """Contact form (/contact). Returns True if the enquiry was handed to Brevo."""
    name, email, phone, company, interest = map(_clean, (name, email, phone, company, interest))
    subject = f"Website enquiry: {interest or 'General'} – {name}"
    body = (
        "New enquiry from the amverio.co.uk contact form\n\n"
        f"Name: {name}\n"
        f"Email: {email}\n"
        f"Phone: {phone or '-'}\n"
        f"Business: {company or '-'}\n"
        f"Interested in: {interest or '-'}\n\n"
        f"Message:\n{message}\n"
    )
    return send_to_team(subject, body, name, email)


def send_trial_request(fields: list, business_name: str, agent: str, name: str, email: str) -> bool:
    """Free trial form (/trial). fields is a list of (label, value) in form order."""
    lines = ["New free trial application from amverio.co.uk/trial", ""]
    for label, value in fields:
        value = (value or "-").strip()
        if "\n" in value:
            lines += [f"{label}:", value, ""]
        else:
            lines.append(f"{label}: {value}")
    body = "\n".join(lines) + "\n"
    subject = f"Free trial: {_clean(business_name)} ({_clean(agent) or 'agent not chosen'})"
    return send_to_team(subject, body, name, email, sender_name="Amverio free trial")
