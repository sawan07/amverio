"""Stripe webhook: only correctly signed events may mark orders as PAID."""

import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app

SECRET = "whsec_test_secret"


def _sign(body: bytes, secret: str = SECRET, ts: int | None = None) -> str:
    ts = int(time.time()) if ts is None else ts
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def _event(order_id="ORD-1"):
    return json.dumps({"type": "checkout.session.completed",
                       "data": {"object": {"metadata": {"order_id": order_id}}}}).encode()


class StripeWebhookTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app.app)

    def post(self, body, sig=None, path="/api/stripe/webhook"):
        headers = {"Content-Type": "application/json"}
        if sig is not None:
            headers["Stripe-Signature"] = sig
        return self.client.post(path, content=body, headers=headers)

    def test_refused_when_secret_not_set(self):
        with patch.dict(os.environ, {}, clear=False), patch("app.db.update_order_status") as upd:
            os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
            r = self.post(_event(), _sign(_event()))
        self.assertEqual(r.status_code, 503)
        upd.assert_not_called()

    def test_valid_signature_marks_paid(self):
        body = _event("ORD-42")
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": SECRET}), patch("app.db.update_order_status") as upd:
            for path in ("/api/stripe/webhook", "/webhook/stripe"):
                r = self.post(body, _sign(body), path)
                self.assertEqual(r.status_code, 200)
        upd.assert_called_with("ORD-42", "PAID")

    def test_rejects_missing_wrong_tampered_and_old(self):
        body = _event()
        bad = [None, "", _sign(body, "whsec_other"), _sign(_event("ORD-999")),
               _sign(body, ts=int(time.time()) - 3600), "t=abc,v1=00"]
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": SECRET}), patch("app.db.update_order_status") as upd:
            for sig in bad:
                self.assertEqual(self.post(body, sig).status_code, 400, sig)
        upd.assert_not_called()

    def test_accepts_any_of_several_v1_signatures(self):
        body = _event()
        good = _sign(body)
        ts, v1 = good.split(",")
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": SECRET}), patch("app.db.update_order_status"):
            r = self.post(body, f"{ts},v1=deadbeef,{v1}")
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
