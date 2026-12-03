"""
app/routers/fetchsms_webhooks.py

Receives Fetch SMS webhook events (registered on the Fetch SMS dashboard,
API page). Only `sms.received` for short-term verifications is acted on:
it saves the code on the matching `models.Verification` row so the next
poll from the customer's browser returns it without calling Fetch SMS.

Polling stays in place as the fallback (webhooks can be delayed or missed).

AUTHENTICATION: every delivery carries an `X-FetchSMS-Signature` header,
the HMAC-SHA256 hex digest of the RAW request body keyed with the endpoint
secret. The signature is checked against the raw bytes BEFORE the JSON is
parsed or anything is written. If FETCHSMS_WEBHOOK_SECRET is not set, every
request is refused: an unsigned endpoint would let anyone post fake codes.

Response codes: 401 bad/missing signature, 503 secret not configured,
400 body is not a JSON object, otherwise 200 (including "nothing to do")
so Fetch SMS does not keep retrying events we cannot use.
"""

import hashlib
import hmac
import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app import models
from app.config import settings
from app.database import get_db

logger = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/webhooks/fetchsms", tags=["fetchsms-webhooks"])


def verify_signature(raw_body: bytes, header_value: Optional[str], secret: str) -> bool:
    """True only if header_value is the hex HMAC-SHA256 of raw_body under secret.

    Constant-time comparison. A leading "sha256=" is tolerated in case the
    header is sent in that common style. Empty secret or missing header
    never verifies.
    """
    if not secret or not header_value:
        return False
    given = header_value.strip()
    if given.lower().startswith("sha256="):
        given = given[7:]
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(given.lower(), expected)


def apply_sms_received(db: Session, payload: dict) -> dict:
    """Store the code on the matching ACTIVE verification. Never overwrites
    an existing code and never touches money or status."""
    verification_id = payload.get("verification_id")
    code = payload.get("code")
    if not verification_id or not code:
        return {"received": True, "handled": False, "reason": "no verification_id or code"}

    v = (
        db.query(models.Verification)
        .filter(models.Verification.fetchsms_id == str(verification_id))
        .first()
    )
    if v is None:
        logger.warning("fetchsms sms.received for unknown verification id %s", verification_id)
        return {"received": True, "handled": False, "reason": "unknown verification"}
    if v.status != models.RentalStatus.active:
        return {"received": True, "handled": False, "reason": "verification not active"}
    if v.code:
        return {"received": True, "handled": False, "reason": "code already stored"}

    v.code = str(code)
    db.add(v)
    db.commit()
    return {"received": True, "handled": True}


@router.post("")
async def receive_fetchsms_webhook(request: Request, db: Session = Depends(get_db)):
    secret = settings.FETCHSMS_WEBHOOK_SECRET
    if not secret:
        logger.error("fetchsms webhook hit but FETCHSMS_WEBHOOK_SECRET is not set; refusing")
        raise HTTPException(status_code=503, detail="Webhook not configured")

    raw = await request.body()
    if not verify_signature(raw, request.headers.get("X-FetchSMS-Signature"), secret):
        logger.warning("fetchsms webhook rejected: bad or missing signature")
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Body is not valid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")

    event = request.headers.get("X-FetchSMS-Event") or payload.get("event")
    if event != "sms.received":
        return {"received": True, "handled": False, "reason": "event ignored"}

    # Rentals also emit sms.received (with rental_id); this site only sells
    # short-term verifications, so those are acknowledged and ignored.
    return apply_sms_received(db, payload)
