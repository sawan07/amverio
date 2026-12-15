"""
Facebook Messenger integration via Meta's Messenger Platform (graph.facebook.com).

Customers message the business's Facebook Page; Meta posts each message to
/webhooks/meta/messenger; an Amverio agent (BookPulse by default) writes the
reply; we send it back through the Send API.

What lives here
- Webhook helpers: the GET verification handshake, the HMAC-SHA256 signature
  check (X-Hub-Signature-256, signed with the Meta App Secret), and a parser that
  turns Meta's webhook JSON (object "page") into a flat list of inbound messages.
- Outbound client: send_text() / send_reply() call
  POST https://graph.facebook.com/{version}/me/messages and enforce Messenger's
  24-hour standard messaging window:
    * within 24h of the customer's last message -> any reply (messaging_type RESPONSE)
    * outside it -> only with an approved message tag (e.g. CONFIRMED_EVENT_UPDATE)
- send_action(): typing indicator / "seen", so customers see the agent working.
- setup_profile(): sets the Page's Get Started button and greeting text.
  Run once:  python messenger.py setup-profile

Configuration (environment variables, read at call time):
    META_MESSENGER_PAGE_ACCESS_TOKEN  Page access token for the Facebook Page (long-lived)
    META_MESSENGER_VERIFY_TOKEN       any secret string you also type into Meta's webhook setup
    META_MESSENGER_APP_SECRET         optional; App Secret if Messenger runs in a different Meta app
                                      (falls back to META_APP_SECRET, shared with WhatsApp)
    META_MESSENGER_DOMAIN             optional; which agent answers (domain id), default "salon" (BookPulse)
    META_MESSENGER_GREETING           optional; greeting shown before a customer's first message
    META_GRAPH_API_VERSION            optional, default v23.0 (shared with WhatsApp)

Conversations and the 24-hour window are keyed "messenger:<PSID>" (the
page-scoped ID Meta gives each customer), so they never collide with WhatsApp.
"""

import hashlib
import hmac
import logging
import os
import re
import sys
import time
from typing import Any, Optional

import httpx

import db

log = logging.getLogger("amverio.messenger")

DEFAULT_GRAPH_API_VERSION = "v23.0"
DEFAULT_DOMAIN = "salon"
DEFAULT_GREETING = "Hi {{user_first_name}}! Message us to book an appointment, any time."
GET_STARTED_PAYLOAD = "GET_STARTED"
REQUEST_TIMEOUT_SECONDS = 15
MAX_CHUNK_CHARS = 1900          # Messenger's hard limit is 2000 characters per text message
WINDOW_SECONDS = 24 * 3600
SESSION_PREFIX = "messenger:"

# Tags that allow a message outside the 24-hour window. Meta changes this list from
# time to time: check developers.facebook.com/docs/messenger-platform before relying on one.
MESSAGE_TAGS = {"CONFIRMED_EVENT_UPDATE", "POST_PURCHASE_UPDATE", "ACCOUNT_UPDATE", "HUMAN_AGENT"}


class MessengerError(Exception):
    """Base class for Messenger failures."""


class MessengerDeliveryError(MessengerError):
    """The Send API could not be reached, or refused the message."""


class MessengerWindowError(MessengerError):
    """A message outside the 24-hour window without a valid message tag."""


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def graph_base_url() -> str:
    return f"https://graph.facebook.com/{_env('META_GRAPH_API_VERSION') or DEFAULT_GRAPH_API_VERSION}"


def is_configured() -> bool:
    """True when the credentials needed to SEND messages are present."""
    return bool(_env("META_MESSENGER_PAGE_ACCESS_TOKEN"))


def agent_domain() -> str:
    """Domain id of the agent that answers on Messenger."""
    return (_env("META_MESSENGER_DOMAIN") or DEFAULT_DOMAIN).lower()


def session_key(psid: str) -> str:
    return f"{SESSION_PREFIX}{str(psid).strip()}"


# ---------------------------------------------------------------------------
# Webhook helpers
# ---------------------------------------------------------------------------

def verify_webhook_challenge(mode: Optional[str], token: Optional[str], challenge: Optional[str]) -> Optional[str]:
    """Meta's GET handshake. Returns the challenge to echo back, or None to refuse."""
    expected = _env("META_MESSENGER_VERIFY_TOKEN")
    if not expected:
        log.warning("Rejecting Messenger webhook handshake: META_MESSENGER_VERIFY_TOKEN is not configured.")
        return None
    if mode != "subscribe" or not token or challenge is None:
        return None
    if hmac.compare_digest(token.encode(), expected.encode()):
        return challenge
    log.warning("Rejecting Messenger webhook handshake: verify token mismatch.")
    return None


def verify_signature(raw_body: bytes, signature_header: Optional[str]) -> bool:
    """X-Hub-Signature-256 = "sha256=" + HMAC-SHA256(app_secret, exact raw body)."""
    secret = _env("META_MESSENGER_APP_SECRET") or _env("META_APP_SECRET")
    if not secret:
        log.warning("Rejecting Messenger webhook: no App Secret configured (META_MESSENGER_APP_SECRET or META_APP_SECRET).")
        return False
    if not signature_header or not signature_header.startswith("sha256="):
        log.warning("Rejecting Messenger webhook: missing or malformed X-Hub-Signature-256 header.")
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    supplied = signature_header[len("sha256="):].strip().lower()
    if hmac.compare_digest(expected.encode(), supplied.encode("utf-8", "ignore")):
        return True
    log.warning("Rejecting Messenger webhook: signature mismatch.")
    return False


def parse_inbound(payload: dict) -> list:
    """
    Flattens Meta's webhook JSON (object "page", entry[].messaging[]) into a list of:
        {"message_id", "psid", "page_id", "type", "text", "timestamp"}
    type is "text", "quick_reply", "postback" or "attachment". text is "" for
    attachments (photos, stickers, voice notes). Echoes of our own messages,
    delivery and read receipts carry nothing to answer and are skipped.
    """
    inbound = []
    if (payload or {}).get("object") not in (None, "page"):
        return inbound
    for entry in (payload or {}).get("entry") or []:
        for ev in entry.get("messaging") or []:
            psid = (ev.get("sender") or {}).get("id", "")
            page_id = (ev.get("recipient") or {}).get("id", "") or entry.get("id", "")
            try:
                ts = float(ev["timestamp"]) / 1000.0 if ev.get("timestamp") else None
            except (TypeError, ValueError):
                ts = None
            msg, postback = ev.get("message"), ev.get("postback")
            if msg is not None:
                if msg.get("is_echo"):
                    continue
                if msg.get("quick_reply"):
                    mtype, text = "quick_reply", msg.get("text", "")
                elif msg.get("text"):
                    mtype, text = "text", msg.get("text", "")
                else:
                    mtype, text = "attachment", ""
                message_id = msg.get("mid", "")
            elif postback is not None:
                mtype = "postback"
                # The Get Started button arrives as a postback; treat it as a hello.
                text = "Hi" if postback.get("payload") == GET_STARTED_PAYLOAD else (postback.get("title") or postback.get("payload") or "")
                message_id = postback.get("mid", "") or f"postback:{psid}:{ev.get('timestamp', '')}"
            else:
                continue  # delivery / read / reaction events
            if not psid:
                continue
            inbound.append({
                "message_id": message_id,
                "psid": psid,
                "page_id": page_id,
                "type": mtype,
                "text": (text or "").strip(),
                "timestamp": ts,
            })
    return inbound


def inbound_timestamp(msg_ts: Optional[float]) -> float:
    """Message time from Meta, but never in the future (clock skew would break the 24h check)."""
    now = time.time()
    return min(msg_ts, now) if msg_ts else now


def record_inbound(psid: str, text: str, timestamp: Optional[float] = None) -> None:
    """Remembers when the customer last wrote (opens the 24-hour window)."""
    db.record_whatsapp_inbound(session_key(psid), text, timestamp=timestamp)


def is_inside_window(psid: str, now_ts: Optional[float] = None) -> bool:
    return db.is_inside_24h_window(session_key(psid), now_ts=now_ts)


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def format_for_messenger(text: str) -> str:
    """Messenger shows plain text: drop markdown emphasis, turn [label](url) into 'label: url'."""
    s = text or ""
    s = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", r"\1: \2", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
    s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", s)
    s = re.sub(r"(?m)^#{1,6}\s*", "", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    return s.strip()


def split_message(text: str, max_length: int = MAX_CHUNK_CHARS) -> list:
    """Splits on paragraph, then line, then word boundaries; never breaks a URL."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_length:
        return [text]
    chunks, current = [], ""
    for para in re.split(r"(\n\s*\n)", text):
        if len(current) + len(para) <= max_length:
            current += para
            continue
        if current.strip():
            chunks.append(current.strip())
        current = ""
        while len(para) > max_length:
            cut = para.rfind("\n", 0, max_length)
            if cut <= 0:
                cut = para.rfind(" ", 0, max_length)
            if cut <= 0:
                cut = max_length
            chunks.append(para[:cut].strip())
            para = para[cut:]
        current = para
    if current.strip():
        chunks.append(current.strip())
    return [c for c in chunks if c]


# ---------------------------------------------------------------------------
# Outbound
# ---------------------------------------------------------------------------

def _post(path: str, payload: dict, http: Optional[Any] = None) -> dict:
    token = _env("META_MESSENGER_PAGE_ACCESS_TOKEN")
    if not token:
        raise MessengerDeliveryError("Messenger credentials missing. Please set META_MESSENGER_PAGE_ACCESS_TOKEN.")
    url = f"{graph_base_url()}/{path}"
    post = http.post if http is not None else httpx.post
    try:
        resp = post(url, params={"access_token": token}, json=payload, timeout=REQUEST_TIMEOUT_SECONDS)
    except Exception as e:
        raise MessengerDeliveryError(f"Could not reach the Messenger Send API: {e}") from e
    try:
        data = resp.json()
    except Exception:
        data = {}
    if resp.status_code >= 300:
        err = (data or {}).get("error") or {}
        message = f"Messenger API error {resp.status_code} (code {err.get('code')}, subcode {err.get('error_subcode')}): {err.get('message', 'unknown error')}"
        # subcode 2018278: message sent outside the allowed window
        if err.get("error_subcode") == 2018278:
            raise MessengerWindowError(message)
        raise MessengerDeliveryError(message)
    return data or {}


def send_action(psid: str, action: str = "typing_on", http: Optional[Any] = None) -> None:
    """typing_on / typing_off / mark_seen. Best effort: never raises."""
    try:
        _post("me/messages", {"recipient": {"id": psid}, "sender_action": action}, http=http)
    except Exception as e:
        log.info("Messenger sender_action %s failed for %s: %s", action, psid, e)


def send_text(psid: str, text: str, tag: Optional[str] = None, http: Optional[Any] = None,
              now_ts: Optional[float] = None, dry_run: bool = False) -> dict:
    """
    Sends one text message (<= 2000 characters) to a customer.
    Inside the 24-hour window it goes as a RESPONSE. Outside it, a valid message
    tag is required (e.g. CONFIRMED_EVENT_UPDATE for an appointment reminder),
    otherwise MessengerWindowError is raised before calling Meta.
    """
    if not text:
        raise ValueError("text must not be empty")
    if len(text) > 2000:
        raise ValueError("Messenger text messages are limited to 2000 characters; use send_reply to split.")
    inside = is_inside_window(psid, now_ts=now_ts)
    if inside:
        payload = {"recipient": {"id": psid}, "messaging_type": "RESPONSE", "message": {"text": text}}
    else:
        if not tag or tag not in MESSAGE_TAGS:
            raise MessengerWindowError(
                f"Customer {psid} last wrote more than 24 hours ago. Messenger only allows tagged messages now "
                f"(one of {sorted(MESSAGE_TAGS)})."
            )
        payload = {"recipient": {"id": psid}, "messaging_type": "MESSAGE_TAG", "tag": tag, "message": {"text": text}}
    if dry_run:
        return {"message_id": "m_dry_run", "status": "dry_run", "payload": payload, "inside_window": inside}
    data = _post("me/messages", payload, http=http)
    mid = data.get("message_id", "")
    try:
        db.record_whatsapp_outbound(session_key(psid), timestamp=now_ts)
    except Exception as e:
        log.warning("Could not record Messenger outbound for %s: %s", psid, e)
    log.info("Messenger message sent to %s (mid: %s, inside_window=%s)", psid, mid, inside)
    return {"message_id": mid, "status": "sent", "inside_window": inside}


def send_reply(psid: str, text: str, http: Optional[Any] = None, now_ts: Optional[float] = None) -> list:
    """Formats an agent reply for Messenger, splits it if needed, sends each part."""
    chunks = split_message(format_for_messenger(text))
    return [send_text(psid, chunk, http=http, now_ts=now_ts) for chunk in chunks]


def setup_profile(greeting: Optional[str] = None, http: Optional[Any] = None) -> dict:
    """Sets the Page's Get Started button and greeting (Messenger Profile API). Run once per Page."""
    text = greeting or _env("META_MESSENGER_GREETING") or DEFAULT_GREETING
    payload = {
        "get_started": {"payload": GET_STARTED_PAYLOAD},
        "greeting": [{"locale": "default", "text": text[:160]}],
    }
    return _post("me/messenger_profile", payload, http=http)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if len(sys.argv) > 1 and sys.argv[1] == "setup-profile":
        print(setup_profile())
    else:
        print("Usage: python messenger.py setup-profile")
