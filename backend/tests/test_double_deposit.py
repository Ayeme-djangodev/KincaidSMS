"""
Tests for crediting a TransactPay deposit at most once, even when the
/wallet/deposit/verify call and the webhook confirm it at the same moment.

Each overlap test loads the same deposit in two database sessions BEFORE
either request credits, which is exactly what overlapping requests do.
Uses a throwaway SQLite file; TransactPay is replaced by a stub.

Run from the backend folder:   python -m pytest tests -q
"""
from __future__ import annotations

import os
import sys

for _k in ("GETATEXT_API_KEY", "FETCHSMS_API_KEY", "JWT_SECRET",
           "TRANSACTPAY_PUBLIC_KEY", "TRANSACTPAY_SECRET_KEY", "TRANSACTPAY_ENCRYPTION_KEY"):
    os.environ.setdefault(_k, "test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import wallet  # noqa: E402

START_BALANCE = 1000
DEPOSIT = 2500


@pytest.fixture
def sessions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'wallet.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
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
def paid(monkeypatch):
    """TransactPay says the order was paid."""
    monkeypatch.setattr(wallet, "verify_order", lambda _ref: {"status": "successful"})
    monkeypatch.setattr(wallet, "is_order_successful", lambda _payload: True)


def make_deposit(db) -> tuple[int, int]:
    user = models.User(email="c@example.com", hashed_password="x", balance_cents=START_BALANCE)
    db.add(user)
    db.commit()
    intent = models.DepositIntent(
        user_id=user.id, reference="KSMS-TEST-1", amount_naira=40000.0,
        amount_cents=DEPOSIT, fx_rate_used=1600.0,
    )
    db.add(intent)
    db.commit()
    return user.id, intent.id


def deposits(db, user_id) -> int:
    return db.query(models.WalletTransaction).filter(
        models.WalletTransaction.user_id == user_id,
        models.WalletTransaction.type == models.TransactionType.deposit,
    ).count()


def balance(db, user_id) -> int:
    db.expire_all()
    return db.get(models.User, user_id).balance_cents


def test_verify_and_webhook_overlapping_credit_once(sessions, paid):
    setup = sessions()
    uid, iid = make_deposit(setup)

    db_verify, db_webhook = sessions(), sessions()
    intent_verify = db_verify.get(models.DepositIntent, iid)      # both read it as pending
    intent_webhook = db_webhook.get(models.DepositIntent, iid)

    first = wallet._credit_deposit_if_successful(db_verify, intent_verify)
    second = wallet._credit_deposit_if_successful(db_webhook, intent_webhook)

    assert deposits(setup, uid) == 1
    assert balance(setup, uid) == START_BALANCE + DEPOSIT
    assert first.status == second.status == "completed"
    assert second.balance_cents == START_BALANCE + DEPOSIT
    assert second.transaction is not None


def test_verify_twice_in_a_row_credits_once(sessions, paid):
    setup = sessions()
    uid, iid = make_deposit(setup)

    db = sessions()
    wallet._credit_deposit_if_successful(db, db.get(models.DepositIntent, iid))
    again = wallet._credit_deposit_if_successful(db, db.get(models.DepositIntent, iid))

    assert again.status == "completed"
    assert deposits(setup, uid) == 1
    assert balance(setup, uid) == START_BALANCE + DEPOSIT


def test_deposit_and_purchase_overlapping_both_count(sessions, paid):
    """A purchase charged while the deposit is being credited is not lost."""
    from app.wallet_guard import change_balance

    setup = sessions()
    uid, iid = make_deposit(setup)

    db_deposit, db_buy = sessions(), sessions()
    intent = db_deposit.get(models.DepositIntent, iid)
    depositor = db_deposit.get(models.User, uid)         # deposit read 1000
    buyer = db_buy.get(models.User, uid)                 # purchase read 1000 too

    change_balance(db_buy, buyer, -300)
    db_buy.commit()
    wallet._credit_deposit_if_successful(db_deposit, intent)
    assert depositor.balance_cents == START_BALANCE - 300 + DEPOSIT

    assert balance(setup, uid) == START_BALANCE - 300 + DEPOSIT


def test_unpaid_order_credits_nothing(sessions, monkeypatch):
    monkeypatch.setattr(wallet, "verify_order", lambda _ref: {"status": "pending"})
    monkeypatch.setattr(wallet, "is_order_successful", lambda _payload: False)
    setup = sessions()
    uid, iid = make_deposit(setup)

    db = sessions()
    out = wallet._credit_deposit_if_successful(db, db.get(models.DepositIntent, iid))

    assert out.status == "pending"
    assert deposits(setup, uid) == 0
    assert balance(setup, uid) == START_BALANCE
