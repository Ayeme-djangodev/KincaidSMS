import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import models, schemas
from app.wallet_guard import change_balance, close_once
from app.config import settings
from app.database import get_db
from app.deps import get_current_user
from app.fx import get_usd_to_ngn_rate, naira_to_usd_cents, usd_cents_to_naira
from app.bloomsms_client import (
    get_activation_status,
    update_activation_status,
    BloomSMSError,
)
from app import herosms_client as hero
from app.herosms_client import HeroSMSError
from app.sms_activate import SupplierError
from app.tigersms_client import client as tiger
from app.darasms_client import client as dara

router = APIRouter(prefix="/activations", tags=["activations"])
logger = logging.getLogger("uvicorn.error")

MARKUP = settings.MARKUP_PERCENT


def _to_cents(value) -> int:
    return round(float(value) * 100)


# New purchases come from HeroSMS. Their activation ids are stored in the
# existing `bloomsms_id` column with this prefix, so no migration is needed
# and rows bought from BloomSMS before the switch (no prefix) keep working:
# poll / cancel / complete dispatch on the prefix.
HERO_PREFIX = "hero:"


# daraSMS and Tiger SMS activations are stored the same way, under a prefix
# named after the offer route so the supplier is not exposed to customers:
#   s3 -> HeroSMS     s4 -> daraSMS (US only)     s5 -> Tiger SMS
DARA_PREFIX = "s4:"
TIGER_PREFIX = "s5:"
_SUPPLIERS = {DARA_PREFIX: dara, TIGER_PREFIX: tiger}
ROUTES = ("s3", "s4", "s5")


def _is_hero(a: models.Activation) -> bool:
    return bool(a.bloomsms_id and a.bloomsms_id.startswith(HERO_PREFIX))


def _hero_id(a: models.Activation) -> str:
    return a.bloomsms_id[len(HERO_PREFIX):]


def _supplier(a: models.Activation):
    """(client, supplier's activation id) for Tiger SMS / daraSMS rows, else (None, None)."""
    for prefix, client in _SUPPLIERS.items():
        if a.bloomsms_id and a.bloomsms_id.startswith(prefix):
            return client, a.bloomsms_id[len(prefix):]
    return None, None


def _buy(route: str, service: str, country: str, max_price: float) -> tuple[str, dict]:
    """Buys from the supplier behind `route`. Returns (id prefix, number data)."""
    if route == "s4":
        return DARA_PREFIX, dara.get_number(service=service, max_price=max_price)
    if route == "s5":
        return TIGER_PREFIX, tiger.get_number(service=service, country=country, max_price=max_price)
    return HERO_PREFIX, hero.get_number(service=service, country=country, max_price=max_price)


def _hand_back(prefix: str, supplier_id: str) -> None:
    """Best-effort cancel of a number we can't keep."""
    try:
        if prefix == HERO_PREFIX:
            hero.set_status(supplier_id, 8)
        else:
            _SUPPLIERS[prefix].cancel(supplier_id)
    except (HeroSMSError, SupplierError):
        pass


def _http_status(e) -> int:
    return e.status_code if e.status_code < 500 else 502


def _get_owned_activation(db: Session, activation_id: int, user: models.User) -> models.Activation:
    a = (
        db.query(models.Activation)
        .filter(models.Activation.id == activation_id)
        .first()
    )
    if not a or a.user_id != user.id:
        raise HTTPException(status_code=404, detail="Activation not found")
    return a


def _resolve_customer_max_cents(max_price_cents, max_price_naira, fallback_cents) -> int:
    if max_price_cents is not None:
        return max_price_cents
    if max_price_naira is not None:
        return naira_to_usd_cents(max_price_naira)
    return fallback_cents


def _attach_naira(a: models.Activation, rate=None) -> models.Activation:
    if rate is None:
        rate = get_usd_to_ngn_rate()
    a.cost_naira = usd_cents_to_naira(a.cost_cents, rate=rate)
    a.charged_naira = usd_cents_to_naira(a.charged_cents, rate=rate)
    return a


def _charge_wallet(db: Session, user: models.User, amount_cents: int, activation_id: int, description: str):
    change_balance(db, user, -amount_cents)
    txn = models.WalletTransaction(
        user_id=user.id,
        type=models.TransactionType.rental_charge,
        amount_cents=-amount_cents,
        balance_after_cents=user.balance_cents,
        description=description,
        activation_id=activation_id,
    )
    db.add(txn)


def _refund_wallet(db: Session, user: models.User, amount_cents: int, activation_id: int, description: str):
    if amount_cents <= 0:
        return
    change_balance(db, user, amount_cents)
    txn = models.WalletTransaction(
        user_id=user.id,
        type=models.TransactionType.rental_refund,
        amount_cents=amount_cents,
        balance_after_cents=user.balance_cents,
        description=description,
        activation_id=activation_id,
    )
    db.add(txn)


@router.post("/rent", response_model=schemas.ActivationOut, status_code=201)
def rent(
    payload: schemas.RentActivationRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    # Never let the ceiling exceed what the customer can actually pay: the
    # provider enforces max price, so this guarantees the final charge fits
    # the balance (a number can't be cancelled in its first 2 minutes, so
    # "buy, notice it is too expensive, cancel" is not an option).
    customer_max_cents = min(
        _resolve_customer_max_cents(
            payload.max_price_cents, payload.max_price_naira, current_user.balance_cents
        ),
        current_user.balance_cents,
    )
    if customer_max_cents <= 0:
        raise HTTPException(status_code=400, detail="Insufficient balance")

    route = payload.route or "s3"
    if route not in ROUTES:
        raise HTTPException(status_code=422, detail="Invalid option")

    # Convert the customer's post-markup ceiling to a base-price ceiling and
    # let the provider refuse if the real cost would exceed it.
    base_max_price = (customer_max_cents / (1 + MARKUP)) / 100

    country = payload.country or "187"
    try:
        prefix, data = _buy(route, payload.service, country, round(base_max_price, 4))
    except (HeroSMSError, SupplierError) as e:
        raise HTTPException(status_code=_http_status(e), detail=e.message)

    cost_cents = _to_cents(data["price"])
    charged_cents = round(cost_cents * (1 + MARKUP))

    if charged_cents > current_user.balance_cents:
        # Should be unreachable because of the ceiling above. If it ever
        # happens, try to hand the number back and say so loudly.
        logger.error(
            "Rent exceeded balance: user %s charged=%s balance=%s id=%s%s",
            current_user.id, charged_cents, current_user.balance_cents, prefix, data["activation_id"],
        )
        _hand_back(prefix, data["activation_id"])
        raise HTTPException(status_code=400, detail="Insufficient balance for the final price")

    activation = models.Activation(
        user_id=current_user.id,
        bloomsms_id=f"{prefix}{data['activation_id']}",
        service_api_name=payload.service,
        service_display_name=payload.service,
        number=data.get("phone_number"),
        cost_cents=cost_cents,
        charged_cents=charged_cents,
        status=models.RentalStatus.active,
        end_time=data.get("expires_at"),
    )
    db.add(activation)
    db.flush()

    _charge_wallet(
        db,
        current_user,
        charged_cents,
        activation.id,
        f"Activation of {payload.service} ({activation.number})",
    )

    db.commit()
    db.refresh(activation)
    return _attach_naira(activation)


@router.get("", response_model=list[schemas.ActivationOut])
def list_activations(
    db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)
):
    activations = (
        db.query(models.Activation)
        .filter(models.Activation.user_id == current_user.id)
        .order_by(models.Activation.created_at.desc())
        .all()
    )
    rate = get_usd_to_ngn_rate()
    return [_attach_naira(a, rate=rate) for a in activations]


@router.get("/{activation_id}", response_model=schemas.ActivationOut)
def get_activation(
    activation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    a = _get_owned_activation(db, activation_id, current_user)
    return _attach_naira(a)


@router.get("/{activation_id}/poll", response_model=schemas.ActivationOut)
def poll_activation_status(
    activation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Same polling pattern as rentals.py / verifications.py."""
    a = _get_owned_activation(db, activation_id, current_user)

    if a.status != models.RentalStatus.active:
        return _attach_naira(a)

    if a.code:
        # The sms.received webhook already delivered this -- exactly the
        # "eliminates the need to constantly poll the API" case BloomSMS's
        # webhook docs describe. No need to hit BloomSMS again.
        return _attach_naira(a)

    if _is_hero(a):
        return _poll_sms_activate(db, a, current_user, hero.get_status, _hero_id(a))
    client, supplier_id = _supplier(a)
    if client:
        return _poll_sms_activate(db, a, current_user, client.get_status, supplier_id)

    try:
        data = get_activation_status(a.bloomsms_id)
    except BloomSMSError as e:
        logger.warning("Poll failed for activation %s (BloomSMS id %s): HTTP %s %s", a.id, a.bloomsms_id, e.status_code, e.message)
        raise HTTPException(status_code=e.status_code if e.status_code < 500 else 502, detail=e.message)

    sms = data.get("sms") or {}
    a.code = sms.get("code") or a.code
    if not a.code and (data.get("activation_status") == "code_received" or sms):
        # BloomSMS says an SMS arrived but we found no code in it: the
        # response shape may differ from what this parser expects. Log
        # the keys (not the message text) so it can be diagnosed.
        logger.warning(
            "Activation %s: SMS reported but no code parsed. status=%r data keys=%s sms keys=%s",
            a.id, data.get("activation_status"), sorted(data.keys()), sorted(sms.keys()) if isinstance(sms, dict) else type(sms).__name__,
        )

    bloom_status = data.get("activation_status")
    if bloom_status == "completed":
        a.status = models.RentalStatus.completed
    elif bloom_status == "cancelled":
        a.status = models.RentalStatus.cancelled
    # "waiting" / "code_received" both stay "active" -- matches Getatext's
    # poll semantics (still open, may or may not have a code yet)

    db.add(a)
    db.commit()
    db.refresh(a)
    return _attach_naira(a)


def _poll_sms_activate(db: Session, a: models.Activation, user: models.User, get_status, supplier_id: str):
    """Poll for HeroSMS, Tiger SMS and daraSMS (same protocol, same reply shape)."""
    try:
        st = get_status(supplier_id)
    except (HeroSMSError, SupplierError) as e:
        logger.warning("Poll failed for activation %s (%s): %s %s", a.id, a.bloomsms_id, e.code, e.message)
        raise HTTPException(status_code=_http_status(e), detail=e.message)

    if st["state"] == "code_received":
        if st["code"]:
            a.code = st["code"]
        else:
            logger.warning("Activation %s: provider said STATUS_OK but sent no code", a.id)
    elif st["state"] == "cancelled":
        # Cancelled/expired on the provider's side without us asking (no SMS
        # arrived in time). The provider refunds us, so refund the customer.
        # Only runs on the active -> cancelled transition, so it cannot
        # double-refund (poll returns early for non-active rows).
        if not close_once(db, a, models.RentalStatus.cancelled):
            return _attach_naira(a)   # a cancel or another poll already refunded it
        _refund_wallet(db, user, a.charged_cents, a.id, f"Refund for expired activation ({a.number})")

    db.add(a)
    db.commit()
    db.refresh(a)
    return _attach_naira(a)


@router.post("/{activation_id}/cancel", response_model=schemas.ActivationOut)
def cancel(
    activation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    a = _get_owned_activation(db, activation_id, current_user)
    if a.status != models.RentalStatus.active:
        raise HTTPException(status_code=400, detail="Only active activations can be cancelled")

    if _is_hero(a):
        try:
            hero.set_status(_hero_id(a), 8)
        except HeroSMSError as e:
            raise HTTPException(status_code=_http_status(e), detail=e.message)
        # Refund only after the provider confirmed the cancel (ACCESS_CANCEL),
        # and only if no other request (a poll, a double click) refunded first.
        if not close_once(db, a, models.RentalStatus.cancelled):
            return _attach_naira(a)
        _refund_wallet(db, current_user, a.charged_cents, a.id, f"Refund for cancelled activation ({a.number})")
        db.commit()
        db.refresh(a)
        return _attach_naira(a)

    client, supplier_id = _supplier(a)
    if client:
        return _cancel_supplier(db, a, current_user, client, supplier_id)

    try:
        data = update_activation_status(a.bloomsms_id, "cancel")
    except BloomSMSError as e:
        raise HTTPException(status_code=e.status_code if e.status_code < 500 else 502, detail=e.message)

    # UNCONFIRMED, FLAGGED (see bloomsms_client.py notes): their docs don't
    # show an example response body for cancelling a SHORT-TERM activation
    # (only long-rental cancel shows a refund_amount field). If this
    # response happens to include a usable cost/refund figure, use it;
    # otherwise fall back to refunding the full charged amount, same
    # conservative default used for TextVerified's cancel.
    refund_cents = None
    if data:
        for key in ("refund_amount", "price", "cost"):
            if data.get(key) is not None:
                refund_cents = _to_cents(data[key])
                break

    if refund_cents is None:
        refund_cents = a.charged_cents

    if not close_once(db, a, models.RentalStatus.cancelled):
        return _attach_naira(a)

    _refund_wallet(
        db,
        current_user,
        refund_cents,
        a.id,
        f"Refund for cancelled activation ({a.number})",
    )

    db.commit()
    db.refresh(a)
    return _attach_naira(a)


def _cancel_supplier(db: Session, a: models.Activation, user: models.User, client, supplier_id: str):
    try:
        result = client.cancel(supplier_id)
    except SupplierError as e:
        # No confirmation (error or timeout): the outcome is unknown, so
        # nothing is refunded. The customer can try again.
        raise HTTPException(status_code=_http_status(e), detail=e.message)

    if not result["cancelled"]:
        # The provider refused the cancel, usually because the SMS arrived
        # first. It keeps the money, so the customer is not refunded; when
        # the code came with the reply, the customer gets it right away.
        if result["code"]:
            a.code = result["code"]
            db.add(a)
            db.commit()
            raise HTTPException(status_code=409, detail="A code has already arrived for this number, so it can't be cancelled.")
        raise HTTPException(status_code=409, detail="This number can no longer be cancelled.")

    # Refund only if no other request (a poll, a double click) refunded first.
    if not close_once(db, a, models.RentalStatus.cancelled):
        return _attach_naira(a)
    _refund_wallet(db, user, a.charged_cents, a.id, f"Refund for cancelled activation ({a.number})")
    db.commit()
    db.refresh(a)
    return _attach_naira(a)


@router.post("/{activation_id}/complete", response_model=schemas.ActivationOut)
def complete(
    activation_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    a = _get_owned_activation(db, activation_id, current_user)
    if a.status != models.RentalStatus.active:
        raise HTTPException(status_code=400, detail="Only active activations can be completed")

    client, supplier_id = _supplier(a)
    if _is_hero(a):
        try:
            hero.set_status(_hero_id(a), 6)
        except HeroSMSError as e:
            raise HTTPException(status_code=_http_status(e), detail=e.message)
    elif client:
        try:
            client.finish(supplier_id)
        except SupplierError as e:
            raise HTTPException(status_code=_http_status(e), detail=e.message)
    else:
        try:
            update_activation_status(a.bloomsms_id, "complete")
        except BloomSMSError as e:
            raise HTTPException(status_code=e.status_code if e.status_code < 500 else 502, detail=e.message)

    a.status = models.RentalStatus.completed
    db.add(a)
    db.commit()
    db.refresh(a)
    return _attach_naira(a)
