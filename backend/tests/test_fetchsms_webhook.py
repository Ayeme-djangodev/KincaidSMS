"""
Tests for app/routers/fetchsms_webhooks.py

Run from the backend folder:   python -m pytest tests -q
(needs `pip install pytest`; nothing here touches the network or a real DB)
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sys
from types import SimpleNamespace as NS

# Settings requires these at import time; dummy values are fine for tests.
for _k in ("GETATEXT_API_KEY", "FETCHSMS_API_KEY", "JWT_SECRET",
           "TRANSACTPAY_PUBLIC_KEY", "TRANSACTPAY_SECRET_KEY"):
    os.environ.setdefault(_k, "test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import HTTPException  # noqa: E402

from app import models  # noqa: E402
from app.routers import fetchsms_webhooks as wh  # noqa: E402

SECRET = "whsec_test_secret"


def sign(body: bytes, secret: str = SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class FakeDB:
    def __init__(self, *rows):
        self.rows, self.commits = list(rows), 0

    def query(self, _model):
        return self

    def filter(self, *_a):
        return self

    def first(self):
        return self._match()

    # the route filters on fetchsms_id; emulate that against the rows
    def _match(self):
        return next((r for r in self.rows if r.fetchsms_id == self.want), None)

    def add(self, _o):
        pass

    def commit(self):
        self.commits += 1


def verification(fetch_id="abc-123", status=None, code=None):
    return NS(fetchsms_id=fetch_id, status=status or models.RentalStatus.active, code=code)


class FakeRequest:
    def __init__(self, body: bytes, headers: dict):
        self._body = body
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.headers = _CI(self.headers)

    async def body(self):
        return self._body


class _CI(dict):
    def get(self, key, default=None):
        return super().get(key.lower(), default)


def call(body: dict | bytes, db, *, signature="auto", event="sms.received", secret=SECRET):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    headers = {"X-FetchSMS-Event": event}
    if signature == "auto":
        headers["X-FetchSMS-Signature"] = sign(raw)
    elif signature is not None:
        headers["X-FetchSMS-Signature"] = signature
    wh.settings = NS(FETCHSMS_WEBHOOK_SECRET=secret)
    # route looks up by verification_id, so tell the fake which one
    db.want = body.get("verification_id") if isinstance(body, dict) else None
    if db.want is not None:
        db.want = str(db.want)
    return asyncio.run(wh.receive_fetchsms_webhook(FakeRequest(raw, headers), db))


def status_of(fn):
    try:
        fn()
    except HTTPException as e:
        return e.status_code
    return None


PAYLOAD = {"event": "sms.received", "verification_id": "abc-123", "code": "482913", "received_at": "2026-12-03T19:00:00"}


# ---- signature function -------------------------------------------------
def test_signature_valid():
    body = b'{"a":1}'
    assert wh.verify_signature(body, sign(body), SECRET)


def test_signature_accepts_sha256_prefix_and_uppercase():
    body = b'{"a":1}'
    assert wh.verify_signature(body, "sha256=" + sign(body), SECRET)
    assert wh.verify_signature(body, sign(body).upper(), SECRET)


def test_signature_rejects_wrong_secret_tampered_body_missing_and_empty_secret():
    body = b'{"a":1}'
    assert not wh.verify_signature(body, sign(body, "other"), SECRET)
    assert not wh.verify_signature(b'{"a":2}', sign(body), SECRET)
    assert not wh.verify_signature(body, None, SECRET)
    assert not wh.verify_signature(body, "", SECRET)
    assert not wh.verify_signature(body, sign(body, ""), "")   # empty secret never verifies


# ---- route --------------------------------------------------------------
def test_valid_webhook_stores_code():
    v = verification()
    db = FakeDB(v)
    out = call(PAYLOAD, db)
    assert out == {"received": True, "handled": True}
    assert v.code == "482913" and db.commits == 1


def test_bad_signature_rejected_and_nothing_written():
    v = verification()
    db = FakeDB(v)
    assert status_of(lambda: call(PAYLOAD, db, signature="deadbeef")) == 401
    assert status_of(lambda: call(PAYLOAD, db, signature=None)) == 401
    assert v.code is None and db.commits == 0


def test_signature_checked_on_raw_bytes_not_reserialised_json():
    raw = b'{"event": "sms.received",  "verification_id":"abc-123", "code":"111111"}'   # odd spacing
    v = verification()
    db = FakeDB(v)
    db.want = "abc-123"
    wh.settings = NS(FETCHSMS_WEBHOOK_SECRET=SECRET)
    req = FakeRequest(raw, {"X-FetchSMS-Event": "sms.received", "X-FetchSMS-Signature": sign(raw)})
    assert asyncio.run(wh.receive_fetchsms_webhook(req, db))["handled"] is True
    assert v.code == "111111"


def test_secret_not_configured_refuses_everything():
    v = verification()
    db = FakeDB(v)
    assert status_of(lambda: call(PAYLOAD, db, secret="")) == 503
    assert v.code is None


def test_invalid_json_and_non_object_body():
    db = FakeDB(verification())
    assert status_of(lambda: call(b"not json", db)) == 400
    assert status_of(lambda: call(b"[1,2]", db)) == 400


def test_other_events_acknowledged_but_ignored():
    v = verification()
    db = FakeDB(v)
    out = call({**PAYLOAD, "event": "rental.expired"}, db, event="rental.expired")
    assert out["handled"] is False and v.code is None


def test_rental_sms_ignored_because_site_sells_verifications_only():
    v = verification()
    db = FakeDB(v)
    out = call({"event": "sms.received", "rental_id": "r-1", "code": "999999", "body": "x"}, db)
    assert out["handled"] is False and v.code is None


def test_unknown_verification_acknowledged_without_error():
    db = FakeDB(verification("someone-else"))
    out = call(PAYLOAD, db)
    assert out["received"] is True and out["handled"] is False


def test_inactive_verification_not_updated():
    for st in (models.RentalStatus.cancelled, models.RentalStatus.completed):
        v = verification(status=st)
        db = FakeDB(v)
        assert call(PAYLOAD, db)["handled"] is False and v.code is None


def test_existing_code_never_overwritten_on_duplicate_delivery():
    v = verification(code="482913")
    db = FakeDB(v)
    out = call({**PAYLOAD, "code": "000000"}, db)
    assert out["handled"] is False and v.code == "482913" and db.commits == 0


def test_missing_code_or_id_not_handled():
    db = FakeDB(verification())
    assert call({"event": "sms.received", "verification_id": "abc-123"}, db)["handled"] is False
    assert call({"event": "sms.received", "code": "123456"}, db)["handled"] is False
