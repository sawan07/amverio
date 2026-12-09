"""
Website contact form: delivers each enquiry from /contact to the Amverio inbox.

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


def send_contact_message(name: str, email: str, phone: str, company: str, interest: str, message: str) -> bool:
    """Returns True if the enquiry was handed to Brevo, False otherwise."""
    to_email = os.environ.get("CONTACT_TO_EMAIL", "").strip() or DEFAULT_TO
    smtp_host = os.environ.get("SMTP_HOST", "smtp-relay.brevo.com").strip()
    try:
        smtp_port = int(os.environ.get("SMTP_PORT", "587").strip())
    except ValueError:
        smtp_port = 587
    smtp_user = os.environ.get("SMTP_USER", "").strip() or os.environ.get("BREVO_SENDER_EMAIL", "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip() or os.environ.get("BREVO_API_KEY", "").strip()
    sender_email = os.environ.get("BREVO_SENDER_EMAIL", "").strip() or smtp_user or "orders@amverio.co.uk"
    sender_name = "Amverio website"

    name, email, phone, company, interest = map(_clean, (name, email, phone, company, interest))
    subject = f"Website enquiry: {interest or 'General'} – {name}"[:200]
    body = (
        "New enquiry from the amverio.co.uk contact form\n\n"
        f"Name: {name}\n"
        f"Email: {email}\n"
        f"Phone: {phone or '-'}\n"
        f"Business: {company or '-'}\n"
        f"Interested in: {interest or '-'}\n\n"
        f"Message:\n{message}\n"
    )

    if smtp_user and smtp_pass:
        try:
            msg = MIMEText(body, "plain", "utf-8")
            msg["Subject"] = subject
            msg["From"] = formataddr((sender_name, sender_email))
            msg["To"] = to_email
            msg["Reply-To"] = formataddr((name, email))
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
            log.info("Contact enquiry sent via SMTP")
            return True
        except Exception as e:
            log.warning("Contact enquiry SMTP error: %s", e)

    api_key = os.environ.get("BREVO_API_KEY", "").strip()
    if api_key.startswith("xkeysib"):
        try:
            payload = {
                "sender": {"name": sender_name, "email": sender_email},
                "to": [{"email": to_email}],
                "replyTo": {"email": email, "name": name},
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
                log.info("Contact enquiry sent via Brevo API")
                return True
        except Exception as e:
            log.warning("Contact enquiry Brevo API error: %s", e)

    log.error("Contact enquiry could not be delivered (no working email credentials)")
    return False
