"""
Tests for the Tiger SMS / daraSMS clients (app/sms_activate.py and the two
supplier modules) and their wallet handling in app/routers/activations.py.

Run from the backend folder:   python -m pytest tests -q
Nothing here touches the network: supplier replies come from an
httpx.MockTransport. Wallet tests use a throwaway SQLite file.
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace as NS

for _k in ("GETATEXT_API_KEY", "FETCHSMS_API_KEY", "JWT_SECRET",
           "TRANSACTPAY_PUBLIC_KEY", "TRANSACTPAY_SECRET_KEY", "TRANSACTPAY_ENCRYPTION_KEY"):
    os.environ.setdefault(_k, "test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models, schemas, sms_activate  # noqa: E402
from app.config import settings  # noqa: E402
from app.database import Base  # noqa: E402
from app.darasms_client import client as dara  # noqa: E402
from app.routers import activations  # noqa: E402
from app.sms_activate import SupplierError, parse_prices  # noqa: E402
from app.tigersms_client import client as tiger  # noqa: E402


# ---------- fake supplier ----------

class Supplier:
    """Answers each action with a queued (status, body, headers) reply and records requests."""

    def __init__(self, **replies):
        self.replies = replies
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.requests.append(params)
        reply = self.replies[params["action"]]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            reply = (200, reply, {})
        status, body, headers = reply
        return httpx.Response(status, text=body, headers=headers)


@pytest.fixture
def supplier(monkeypatch):
    monkeypatch.setattr(settings, "TIGERSMS_API_KEY", "tiger-test-key")
    monkeypatch.setattr(settings, "DARASMS_API_KEY", "dara-test-key")
    holder = {}

    def install(**replies):
        fake = Supplier(**replies)
        real_client = httpx.Client
        monkeypatch.setattr(
            sms_activate.httpx, "Client",
            lambda **kw: real_client(transport=httpx.MockTransport(fake), **kw),
        )
        holder["fake"] = fake
        return fake

    return install


# ---------- clients ----------

def test_tiger_get_number_parses_v2_reply(supplier):
    fake = supplier(getNumberV2='{"activationId": 557860099, "phoneNumber": "18734721259", '
                                '"activationCost": 0.1491, "activationEndTime": "2026-12-21 18:29:54"}')
    data = tiger.get_number("tg", "187", max_price=0.2)

    assert data == {
        "activation_id": "557860099",
        "phone_number": "+18734721259",
        "price": 0.1491,
        "expires_at": "2026-12-21 18:29:54",
    }
    sent = fake.requests[0]
    assert sent["maxPrice"] == "0.2" and sent["country"] == "187" and sent["api_key"] == "tiger-test-key"


def test_tiger_json_error_hides_account_problems(supplier):
    supplier(getNumberV2=(402, '{"title": "NO_BALANCE", "details": "Not enough funds"}', {}))
    with pytest.raises(SupplierError) as e:
        tiger.get_number("tg", "187", max_price=0.2)
    assert e.value.code == "NO_BALANCE" and e.value.status_code == 502
    assert "balance" not in e.value.message.lower()


def test_dara_get_number_uses_price_header(supplier):
    fake = supplier(getNumber=(200, "ACCESS_NUMBER:999999:13476711222", {"X-Price": "0.45"}))
    data = dara.get_number("ds", max_price=0.5)

    assert data["activation_id"] == "999999"
    assert data["phone_number"] == "+13476711222"
    assert data["price"] == 0.45
    assert fake.requests[0]["max_price"] == "0.5"
    assert "country" not in fake.requests[0]


def test_dara_missing_price_header_falls_back_to_list_price(supplier):
    supplier(
        getNumber="ACCESS_NUMBER:1:13476711222",
        getPrices='{"187": {"ds": {"cost": 0.4, "count": 100}, "go": {"cost": 0.9, "count": 5}}}',
    )
    assert dara.get_number("ds", max_price=0.5)["price"] == 0.4


def test_dara_list_price_is_capped_at_the_ceiling(supplier):
    supplier(
        getNumber="ACCESS_NUMBER:1:13476711222",
        getPrices='{"187": {"ds": {"cost": 0.7, "count": 100}}}',
    )
    assert dara.get_number("ds", max_price=0.5)["price"] == 0.5


@pytest.mark.parametrize("word, status", [
    ("MAX_PRICE_EXCEEDED", 409),
    ("NO_NUMBERS", 409),
    ("TOO_MANY_ACTIVE_RENTALS", 429),
    ("NO_MONEY", 502),
    ("BAD_KEY", 502),
    ("SOMETHING_NEW", 502),
])
def test_dara_error_words(supplier, word, status):
    supplier(getNumber=word)
    with pytest.raises(SupplierError) as e:
        dara.get_number("ds", max_price=0.5)
    assert e.value.status_code == status


def test_missing_key_never_calls_the_supplier(supplier, monkeypatch):
    fake = supplier(getNumberV2="unused")
    monkeypatch.setattr(settings, "TIGERSMS_API_KEY", "")
    with pytest.raises(SupplierError) as e:
        tiger.get_number("tg", "187", max_price=0.2)
    assert e.value.code == "NO_KEY"
    assert fake.requests == []


@pytest.mark.parametrize("reply, state, code", [
    ("STATUS_WAIT_CODE", "waiting", None),
    ("STATUS_WAIT_RETRY:1234", "waiting", None),
    ("STATUS_OK:852508", "code_received", "852508"),
    ("STATUS_CANCEL", "cancelled", None),
    ("ACCESS_CANCEL", "cancelled", None),
])
def test_get_status(supplier, reply, state, code):
    supplier(getStatus=reply)
    assert tiger.get_status("1") == {"state": state, "code": code}


def test_get_status_unknown_activation(supplier):
    supplier(getStatus="NO_ACTIVATION")
    with pytest.raises(SupplierError) as e:
        dara.get_status("1")
    assert e.value.status_code == 404


@pytest.mark.parametrize("reply, expected", [
    ("ACCESS_CANCEL", {"cancelled": True, "code": None}),
    ("STATUS_OK:852508", {"cancelled": False, "code": "852508"}),
    ("ACCESS_READY", {"cancelled": False, "code": None}),
])
def test_cancel_outcomes(supplier, reply, expected):
    fake = supplier(setStatus=reply)
    assert tiger.cancel("42") == expected
    assert fake.requests[0]["status"] == "8" and fake.requests[0]["id"] == "42"


def test_cancel_refused_too_early(supplier):
    supplier(setStatus="EARLY_CANCEL_DENIED")
    with pytest.raises(SupplierError) as e:
        tiger.cancel("42")
    assert e.value.code == "EARLY_CANCEL_DENIED" and e.value.status_code == 400


def test_cancel_timeout_is_an_error(supplier):
    supplier(setStatus=httpx.ReadTimeout("slow"))
    with pytest.raises(SupplierError) as e:
        dara.cancel("42")
    assert e.value.code == "TIMEOUT"


def test_finish(supplier):
    fake = supplier(setStatus="ACCESS_ACTIVATION")
    dara.finish("42")
    assert fake.requests[0]["status"] == "6"


def test_parse_prices_shapes():
    nested = {"187": {"tg": {"cost": "0.1491", "count": 25370}}, "6": {"wa": {"cost": 1, "count": 1}}}
    assert parse_prices(nested, "187") == [{"code": "tg", "price": 0.1491, "stock": 25370}]
    assert parse_prices({"tg": {"cost": 0.2, "count": 3}}, "187") == [{"code": "tg", "price": 0.2, "stock": 3}]
    assert {r["code"] for r in parse_prices(nested)} == {"tg", "wa"}
    assert parse_prices({"187": {"tg": {"cost": "n/a"}}}, "187") == []


def test_tiger_catalogue(supplier):
    supplier(
        getCountries='[{"id": 187, "eng": "USA", "visible": 1}, {"id": 1, "eng": "Hidden", "visible": 0}]',
        getServicesList='{"status": "success", "services": [{"code": "tg", "name": "Telegram"}]}',
    )
    assert tiger.list_countries() == [{"code": "187", "name": "USA"}]
    assert tiger.list_service_names() == {"tg": "Telegram"}


# ---------- activations router: wallet handling ----------

START_BALANCE = 1000
CHARGED = 60


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'wallet.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(activations, "get_usd_to_ngn_rate", lambda: 1600.0)
    made = []

    def new():
        s = Session()
        made.append(s)
        return s

    yield new
    for s in made:
        s.close()
    engine.dispose()


@pytest.fixture
def shop(sessions):
    """A customer with START_BALANCE and helpers to read the wallet back."""
    setup = sessions()
    customer = models.User(email="c@example.com", hashed_password="x", balance_cents=START_BALANCE)
    setup.add(customer)
    setup.commit()
    uid = customer.id

    def add_activation(supplier_id="s5:42"):
        a = models.Activation(
            user_id=uid, bloomsms_id=supplier_id, service_api_name="tg", number="+18734721259",
            cost_cents=50, charged_cents=CHARGED, status=models.RentalStatus.active,
        )
        setup.add(a)
        setup.commit()
        return a.id

    def balance():
        setup.expire_all()
        return setup.get(models.User, uid).balance_cents

    def count(kind):
        return setup.query(models.WalletTransaction).filter(
            models.WalletTransaction.user_id == uid, models.WalletTransaction.type == kind,
        ).count()

    def status(aid):
        setup.expire_all()
        return setup.get(models.Activation, aid)

    return NS(uid=uid, add_activation=add_activation, balance=balance, count=count, status=status, new=sessions)


def as_customer(shop):
    db = shop.new()
    return db, db.get(models.User, shop.uid)


def test_rent_from_tiger_charges_wallet_and_tags_row(supplier, shop):
    fake = supplier(getNumberV2='{"activationId": 42, "phoneNumber": "18734721259", "activationCost": 0.5}')
    db, customer = as_customer(shop)
    req = schemas.RentActivationRequest(service="tg", country="187", route="s5", max_price_cents=120)

    out = activations.rent(req, db=db, current_user=customer)

    assert out.bloomsms_id == "s5:42"
    assert out.cost_cents == 50 and out.charged_cents == round(50 * (1 + settings.MARKUP_PERCENT))
    assert shop.balance() == START_BALANCE - out.charged_cents
    assert shop.count(models.TransactionType.rental_charge) == 1
    assert float(fake.requests[0]["maxPrice"]) <= 1.0


def test_rent_from_dara_ignores_country(supplier, shop):
    fake = supplier(getNumber=(200, "ACCESS_NUMBER:9:13476711222", {"X-Price": "0.4"}))
    db, customer = as_customer(shop)
    req = schemas.RentActivationRequest(service="ds", country="6", route="s4", max_price_cents=60)

    out = activations.rent(req, db=db, current_user=customer)

    assert out.bloomsms_id == "s4:9"
    assert "country" not in fake.requests[0]


def test_rent_rejects_unknown_route(shop):
    db, customer = as_customer(shop)
    req = schemas.RentActivationRequest(service="tg", route="s9", max_price_cents=60)
    with pytest.raises(HTTPException) as e:
        activations.rent(req, db=db, current_user=customer)
    assert e.value.status_code == 422


def test_failed_purchase_charges_nothing(supplier, shop):
    supplier(getNumberV2="NO_NUMBERS")
    db, customer = as_customer(shop)
    req = schemas.RentActivationRequest(service="tg", country="187", route="s5", max_price_cents=60)
    with pytest.raises(HTTPException):
        activations.rent(req, db=db, current_user=customer)
    assert shop.balance() == START_BALANCE
    assert shop.count(models.TransactionType.rental_charge) == 0


def test_cancel_refunds_after_confirmation(supplier, shop):
    supplier(setStatus="ACCESS_CANCEL")
    aid = shop.add_activation()
    db, customer = as_customer(shop)

    out = activations.cancel(aid, db=db, current_user=customer)

    assert out.status == models.RentalStatus.cancelled
    assert shop.balance() == START_BALANCE + CHARGED
    assert shop.count(models.TransactionType.rental_refund) == 1


def test_cancel_without_confirmation_refunds_nothing(supplier, shop):
    supplier(setStatus=httpx.ReadTimeout("slow"))
    aid = shop.add_activation("s4:42")
    db, customer = as_customer(shop)

    with pytest.raises(HTTPException):
        activations.cancel(aid, db=db, current_user=customer)

    assert shop.status(aid).status == models.RentalStatus.active
    assert shop.balance() == START_BALANCE
    assert shop.count(models.TransactionType.rental_refund) == 0


def test_cancel_after_code_arrived_keeps_money_and_saves_code(supplier, shop):
    supplier(setStatus="STATUS_OK:852508")
    aid = shop.add_activation()
    db, customer = as_customer(shop)

    with pytest.raises(HTTPException) as e:
        activations.cancel(aid, db=db, current_user=customer)

    row = shop.status(aid)
    assert e.value.status_code == 409
    assert row.code == "852508" and row.status == models.RentalStatus.active
    assert shop.balance() == START_BALANCE
    assert shop.count(models.TransactionType.rental_refund) == 0


def test_cancel_refused_without_code_refunds_nothing(supplier, shop):
    supplier(setStatus="ACCESS_READY")
    aid = shop.add_activation("s4:42")
    db, customer = as_customer(shop)

    with pytest.raises(HTTPException) as e:
        activations.cancel(aid, db=db, current_user=customer)

    row = shop.status(aid)
    assert e.value.status_code == 409
    assert e.value.detail == "This number can no longer be cancelled."
    assert row.status == models.RentalStatus.active and row.code is None
    assert shop.balance() == START_BALANCE


def test_poll_refunds_once_when_supplier_cancels(supplier, shop):
    supplier(getStatus="STATUS_CANCEL")
    aid = shop.add_activation("s4:42")
    db, customer = as_customer(shop)

    activations.poll_activation_status(aid, db=db, current_user=customer)
    activations.poll_activation_status(aid, db=db, current_user=customer)

    assert shop.status(aid).status == models.RentalStatus.cancelled
    assert shop.balance() == START_BALANCE + CHARGED
    assert shop.count(models.TransactionType.rental_refund) == 1


@pytest.mark.parametrize("supplier_id", ["s4:42", "s5:42"])
def test_cancel_and_poll_overlapping_refund_once(supplier, shop, supplier_id):
    supplier(setStatus="ACCESS_CANCEL", getStatus="ACCESS_CANCEL")
    aid = shop.add_activation(supplier_id)

    db_poll, poll_customer = as_customer(shop)
    stale = db_poll.get(models.Activation, aid)          # the poll read it as active

    db_cancel, cancel_customer = as_customer(shop)
    activations.cancel(aid, db=db_cancel, current_user=cancel_customer)
    client, sid = activations._supplier(stale)
    activations._poll_sms_activate(db_poll, stale, poll_customer, client.get_status, sid)

    assert shop.count(models.TransactionType.rental_refund) == 1
    assert shop.balance() == START_BALANCE + CHARGED


def test_cancel_double_click_refunds_once(supplier, shop, monkeypatch):
    supplier(setStatus="ACCESS_CANCEL")
    aid = shop.add_activation()

    (db1, c1), (db2, c2) = as_customer(shop), as_customer(shop)
    stale = {id(db1): db1.get(models.Activation, aid), id(db2): db2.get(models.Activation, aid)}
    monkeypatch.setattr(activations, "_get_owned_activation", lambda db, _i, _u: stale[id(db)])

    activations.cancel(aid, db=db1, current_user=c1)
    activations.cancel(aid, db=db2, current_user=c2)

    assert shop.count(models.TransactionType.rental_refund) == 1
    assert shop.balance() == START_BALANCE + CHARGED


def test_poll_saves_code(supplier, shop):
    supplier(getStatus="STATUS_OK:852508")
    aid = shop.add_activation()
    db, customer = as_customer(shop)

    activations.poll_activation_status(aid, db=db, current_user=customer)

    row = shop.status(aid)
    assert row.code == "852508" and row.status == models.RentalStatus.active


def test_complete_marks_done_at_supplier(supplier, shop):
    fake = supplier(setStatus="ACCESS_ACTIVATION")
    aid = shop.add_activation()
    db, customer = as_customer(shop)

    out = activations.complete(aid, db=db, current_user=customer)

    assert out.status == models.RentalStatus.completed
    assert fake.requests[0]["status"] == "6"
