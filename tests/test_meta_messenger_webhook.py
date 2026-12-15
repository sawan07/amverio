"""
Tests for the Facebook Messenger integration (messenger.py + the
/webhooks/meta/messenger routes in app.py).

Everything runs against fixtures: Meta's Send API is replaced by a fake, and the LLM is mocked.

Covers:
1. GET handshake (hub.mode / hub.verify_token / hub.challenge).
2. POST HMAC-SHA256 signature verification, incl. META_MESSENGER_APP_SECRET override.
3. Inbound parsing: text, quick replies, Get Started postback, attachments, echoes, receipts.
4. Inbound flow: agent called with the right session and domain, dedupe, 24h window, typing indicator.
5. Outbound: payload, page token, 24-hour window rule and message tags, errors, splitting, formatting.
6. Messenger Profile setup (Get Started button + greeting).
"""

import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
import messenger

APP_SECRET = "test_meta_app_secret_123"
VERIFY_TOKEN = "test_messenger_verify_token"
PAGE_TOKEN = "EAApage_access_token"
PAGE_ID = "105550009999"
ENV = {
    "META_APP_SECRET": APP_SECRET,
    "META_MESSENGER_VERIFY_TOKEN": VERIFY_TOKEN,
    "META_MESSENGER_PAGE_ACCESS_TOKEN": PAGE_TOKEN,
}
ENV_KEYS = list(ENV) + ["META_MESSENGER_APP_SECRET", "META_MESSENGER_DOMAIN", "META_MESSENGER_GREETING", "META_GRAPH_API_VERSION"]


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {"recipient_id": "x", "message_id": "m_FAKE123"}

    def json(self):
        return self._body


class FakeHTTP:
    """Records every POST that would have gone to graph.facebook.com."""

    def __init__(self, response=None):
        self.calls = []
        self.response = response or FakeResponse()

    def post(self, url, params=None, json=None, timeout=None):
        self.calls.append({"url": url, "params": params, "json": json, "timeout": timeout})
        return self.response

    def messages(self):
        return [c for c in self.calls if "message" in (c["json"] or {})]

    def actions(self):
        return [c["json"]["sender_action"] for c in self.calls if "sender_action" in (c["json"] or {})]


def sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def event(psid="PSID_201", text="Can I book a colour on Friday?", mid="m_IN001", ts_ms=None, **override):
    ev = {
        "sender": {"id": psid},
        "recipient": {"id": PAGE_ID},
        "timestamp": ts_ms or int(time.time() * 1000),
        "message": {"mid": mid, "text": text},
    }
    ev.update(override)
    return ev


def payload(*events):
    return {"object": "page", "entry": [{"id": PAGE_ID, "time": int(time.time() * 1000), "messaging": list(events)}]}


class EnvTestCase(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        os.environ.update(ENV)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class TestHandshake(EnvTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app.app)

    def test_correct_token_echoes_challenge(self):
        r = self.client.get("/webhooks/meta/messenger", params={
            "hub.mode": "subscribe", "hub.verify_token": VERIFY_TOKEN, "hub.challenge": "8812"})
        self.assertEqual((r.status_code, r.text), (200, "8812"))

    def test_wrong_token_rejected(self):
        r = self.client.get("/webhooks/meta/messenger", params={
            "hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "1"})
        self.assertEqual(r.status_code, 403)

    def test_unconfigured_token_rejects(self):
        os.environ.pop("META_MESSENGER_VERIFY_TOKEN")
        r = self.client.get("/webhooks/meta/messenger", params={
            "hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1"})
        self.assertEqual(r.status_code, 403)


class TestSignature(EnvTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app.app)

    def _post(self, body, headers=None):
        return self.client.post("/webhooks/meta/messenger", content=body,
                                headers={"Content-Type": "application/json", **(headers or {})})

    def test_missing_and_forged_signatures_rejected(self):
        body = json.dumps(payload()).encode()
        self.assertEqual(self._post(body).status_code, 403)
        self.assertEqual(self._post(body, {"X-Hub-Signature-256": sign(body, "wrong")}).status_code, 403)

    def test_valid_signature_accepted(self):
        body = json.dumps(payload()).encode()
        r = self._post(body, {"X-Hub-Signature-256": sign(body)})
        self.assertEqual((r.status_code, r.json()["accepted"]), (200, 0))

    def test_messenger_specific_app_secret_wins(self):
        os.environ["META_MESSENGER_APP_SECRET"] = "other_app_secret"
        body = json.dumps(payload()).encode()
        self.assertEqual(self._post(body, {"X-Hub-Signature-256": sign(body)}).status_code, 403)
        self.assertEqual(self._post(body, {"X-Hub-Signature-256": sign(body, "other_app_secret")}).status_code, 200)

    def test_invalid_json_is_400(self):
        body = b"not json"
        self.assertEqual(self._post(body, {"X-Hub-Signature-256": sign(body)}).status_code, 400)


class TestParseInbound(unittest.TestCase):
    def test_text(self):
        [m] = messenger.parse_inbound(payload(event(text="  Hello  ", ts_ms=1765800000000)))
        self.assertEqual((m["psid"], m["page_id"], m["type"], m["text"], m["message_id"], m["timestamp"]),
                         ("PSID_201", PAGE_ID, "text", "Hello", "m_IN001", 1765800000.0))

    def test_quick_reply_and_get_started(self):
        qr = event(mid="q", message={"mid": "q", "text": "Friday", "quick_reply": {"payload": "FRI"}})
        gs = event(mid="g", postback={"title": "Get Started", "payload": "GET_STARTED", "mid": "g"})
        gs.pop("message")
        a, b = messenger.parse_inbound(payload(qr, gs))
        self.assertEqual((a["type"], a["text"]), ("quick_reply", "Friday"))
        self.assertEqual((b["type"], b["text"]), ("postback", "Hi"))

    def test_attachment_has_no_text(self):
        [m] = messenger.parse_inbound(payload(event(message={"mid": "a", "attachments": [{"type": "image"}]})))
        self.assertEqual((m["type"], m["text"]), ("attachment", ""))

    def test_echoes_and_receipts_skipped(self):
        echo = event(message={"mid": "e", "text": "our reply", "is_echo": True})
        delivery = {"sender": {"id": "PSID_201"}, "recipient": {"id": PAGE_ID}, "timestamp": 1, "delivery": {"mids": ["x"]}}
        read = {"sender": {"id": "PSID_201"}, "recipient": {"id": PAGE_ID}, "timestamp": 1, "read": {"watermark": 1}}
        self.assertEqual(messenger.parse_inbound(payload(echo, delivery, read)), [])

    def test_other_objects_ignored(self):
        self.assertEqual(messenger.parse_inbound({"object": "instagram", "entry": [{"messaging": [event()]}]}), [])


class TestInboundFlow(EnvTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app.app)
        self.fake_http = FakeHTTP()
        patcher = patch("messenger.httpx.post", side_effect=self.fake_http.post)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _send(self, body_obj):
        body = json.dumps(body_obj).encode()
        return self.client.post("/webhooks/meta/messenger", content=body,
                                headers={"Content-Type": "application/json", "X-Hub-Signature-256": sign(body)})

    def test_message_reaches_bookpulse_and_reply_is_sent(self):
        with patch.object(app.chat_engine, "respond", return_value="Priya has **10:00** free.") as respond:
            r = self._send(payload(event(psid="PSID_301", mid="m_flow1")))
        self.assertEqual((r.status_code, r.json()["accepted"]), (200, 1))
        respond.assert_called_once_with(session_id="messenger:PSID_301",
                                        user_text="Can I book a colour on Friday?", domain_id="salon")
        [sent] = self.fake_http.messages()
        self.assertEqual(sent["json"], {"recipient": {"id": "PSID_301"}, "messaging_type": "RESPONSE",
                                        "message": {"text": "Priya has 10:00 free."}})
        self.assertEqual(sent["params"], {"access_token": PAGE_TOKEN})
        self.assertTrue(sent["url"].endswith("/me/messages"))
        self.assertEqual(self.fake_http.actions(), ["mark_seen", "typing_on"])

    def test_domain_is_configurable(self):
        os.environ["META_MESSENGER_DOMAIN"] = "restaurant"
        with patch.object(app.chat_engine, "respond", return_value="ok") as respond:
            self._send(payload(event(mid="m_dom")))
        self.assertEqual(respond.call_args.kwargs["domain_id"], "restaurant")

    def test_duplicate_delivery_answered_once(self):
        with patch.object(app.chat_engine, "respond", return_value="ok") as respond:
            self._send(payload(event(mid="m_dup")))
            r = self._send(payload(event(mid="m_dup")))
        self.assertEqual((respond.call_count, r.json()["accepted"]), (1, 0))

    def test_attachment_gets_polite_text_only_reply_without_agent(self):
        with patch.object(app.chat_engine, "respond") as respond:
            self._send(payload(event(mid="m_att", message={"mid": "m_att", "attachments": [{"type": "image"}]})))
        respond.assert_not_called()
        self.assertEqual(self.fake_http.messages()[0]["json"]["message"]["text"], app.META_UNSUPPORTED_REPLY)

    def test_agent_failure_sends_fallback(self):
        with patch.object(app.chat_engine, "respond", side_effect=RuntimeError("boom")):
            self._send(payload(event(mid="m_fail")))
        self.assertEqual(self.fake_http.messages()[0]["json"]["message"]["text"], app.MESSENGER_FALLBACK_REPLY)

    def test_long_reply_is_split_under_2000_chars(self):
        long_reply = ("Lots of detail here. " * 60 + "\n\n") * 3
        with patch.object(app.chat_engine, "respond", return_value=long_reply):
            self._send(payload(event(mid="m_long")))
        texts = [c["json"]["message"]["text"] for c in self.fake_http.messages()]
        self.assertGreater(len(texts), 1)
        self.assertTrue(all(len(t) <= 2000 for t in texts))

    def test_inbound_opens_24h_window(self):
        with patch.object(app.chat_engine, "respond", return_value="ok"):
            self._send(payload(event(psid="PSID_WIN", mid="m_win")))
        self.assertTrue(messenger.is_inside_window("PSID_WIN"))


class TestOutboundClient(EnvTestCase):
    def test_outside_window_needs_a_tag(self):
        http = FakeHTTP()
        with self.assertRaises(messenger.MessengerWindowError):
            messenger.send_text("PSID_NEVER_WROTE", "Reminder", http=http)
        self.assertEqual(http.calls, [])
        out = messenger.send_text("PSID_NEVER_WROTE", "Reminder: tomorrow at 10:00", tag="CONFIRMED_EVENT_UPDATE", http=http)
        self.assertEqual(out["status"], "sent")
        self.assertEqual((http.calls[0]["json"]["messaging_type"], http.calls[0]["json"]["tag"]), ("MESSAGE_TAG", "CONFIRMED_EVENT_UPDATE"))

    def test_unknown_tag_refused(self):
        with self.assertRaises(messenger.MessengerWindowError):
            messenger.send_text("PSID_NEVER_WROTE", "x", tag="MARKETING", http=FakeHTTP())

    def test_meta_window_error_and_other_errors(self):
        messenger.record_inbound("PSID_ERR", "hi")
        with self.assertRaises(messenger.MessengerWindowError):
            messenger.send_text("PSID_ERR", "x", http=FakeHTTP(FakeResponse(400, {"error": {"code": 10, "error_subcode": 2018278, "message": "outside"}})))
        with self.assertRaises(messenger.MessengerDeliveryError):
            messenger.send_text("PSID_ERR", "x", http=FakeHTTP(FakeResponse(400, {"error": {"code": 190, "message": "bad token"}})))

    def test_missing_token(self):
        os.environ.pop("META_MESSENGER_PAGE_ACCESS_TOKEN")
        messenger.record_inbound("PSID_TOK", "hi")
        with self.assertRaises(messenger.MessengerDeliveryError):
            messenger.send_text("PSID_TOK", "x", http=FakeHTTP())

    def test_graph_version_and_dry_run(self):
        os.environ["META_GRAPH_API_VERSION"] = "v24.0"
        messenger.record_inbound("PSID_V", "hi")
        http = FakeHTTP()
        messenger.send_text("PSID_V", "hello", http=http)
        self.assertTrue(http.calls[0]["url"].startswith("https://graph.facebook.com/v24.0/"))
        self.assertEqual(messenger.send_text("PSID_V", "hello", dry_run=True)["status"], "dry_run")

    def test_formatting_strips_markdown_and_keeps_links(self):
        out = messenger.format_for_messenger("**Booked!** Pay here: [Pay securely](https://buy.stripe.com/test_abc)")
        self.assertEqual(out, "Booked! Pay here: Pay securely: https://buy.stripe.com/test_abc")

    def test_setup_profile(self):
        os.environ["META_MESSENGER_GREETING"] = "Hi! Book with us any time."
        http = FakeHTTP(FakeResponse(200, {"result": "success"}))
        self.assertEqual(messenger.setup_profile(http=http), {"result": "success"})
        call = http.calls[0]
        self.assertTrue(call["url"].endswith("/me/messenger_profile"))
        self.assertEqual(call["json"]["get_started"], {"payload": "GET_STARTED"})
        self.assertEqual(call["json"]["greeting"][0]["text"], "Hi! Book with us any time.")


if __name__ == "__main__":
    unittest.main()
