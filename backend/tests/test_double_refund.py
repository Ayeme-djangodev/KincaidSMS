"""
Tests for app/wallet_guard.py: a number is refunded at most once, even when
two requests overlap (Cancel pressed while the page is polling, or Cancel
double-clicked).

Each test loads the same row in two database sessions BEFORE either request
acts, which is exactly what overlapping requests do. Uses a throwaway SQLite
file; no network.

Run from the backend folder:   python -m pytest tests -q
"""
from __future__ import annotations

import os
import sys

for _k in ("GETATEXT_API_KEY", "FETCHSMS_API_KEY", "JWT_SECRET",
           "TRANSACTPAY_PUBLIC_KEY", "TRANSACTPAY_SECRET_KEY"):
    os.environ.setdefault(_k, "test")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import activations, rentals, verifications  # noqa: E402
from app.wallet_guard import change_balance, close_once  # noqa: E402

CHARGED = 500
START_BALANCE = 1000


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'wallet.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    for mod in (activations, rentals, verifications):
        monkeypatch.setattr(mod, "get_usd_to_ngn_rate", lambda: 1500.0)
    made = []

    def new():
        s = Session()
        made.append(s)
        return s

    yield new
    for s in made:
        s.close()
    engine.dispose()


def make_user(db) -> int:
    u = models.User(email="c@example.com", hashed_password="x", balance_cents=START_BALANCE)
    db.add(u)
    db.commit()
    return u.id


def make_row(db, model, user_id, **extra) -> int:
    row = model(user_id=user_id, service_api_name="wa", number="+15550001111",
                cost_cents=400, charged_cents=CHARGED, status=models.RentalStatus.active, **extra)
    db.add(row)
    db.commit()
    return row.id


def refunds(db, user_id) -> int:
    return db.query(models.WalletTransaction).filter(
        models.WalletTransaction.user_id == user_id,
        models.WalletTransaction.type == models.TransactionType.rental_refund,
    ).count()


def balance(db, user_id) -> int:
    db.expire_all()
    return db.get(models.User, user_id).balance_cents


def load(db, model, row_id, user_id):
    return db.get(model, row_id), db.get(models.User, user_id)


# ---- the guard itself ------------------------------------------------------

def test_only_one_of_two_overlapping_closes_wins(sessions):
    setup = sessions()
    uid = make_user(setup)
    aid = make_row(setup, models.Activation, uid, bloomsms_id="hero:1")

    db1, db2 = sessions(), sessions()
    a1, _ = load(db1, models.Activation, aid, uid)
    a2, _ = load(db2, models.Activation, aid, uid)     # both see "active"

    assert close_once(db1, a1, models.RentalStatus.cancelled) is True
    db1.commit()
    assert close_once(db2, a2, models.RentalStatus.cancelled) is False
    assert a2.status == models.RentalStatus.cancelled  # reloaded to the real state


def test_balance_changes_from_two_sessions_both_count(sessions):
    setup = sessions()
    uid = make_user(setup)
    db1, db2 = sessions(), sessions()
    u1, u2 = db1.get(models.User, uid), db2.get(models.User, uid)   # both read 1000

    change_balance(db1, u1, 300)
    db1.commit()
    assert change_balance(db2, u2, -200) == START_BALANCE + 300 - 200
    db2.commit()
    assert balance(setup, uid) == 1100


# ---- activations: cancel while polling, and double click ---------------------

def test_activation_cancel_and_poll_overlapping_refund_once(sessions, monkeypatch):
    setup = sessions()
    uid = make_user(setup)
    aid = make_row(setup, models.Activation, uid, bloomsms_id="hero:77")
    monkeypatch.setattr(activations.hero, "set_status", lambda *_a, **_k: "ACCESS_CANCEL")
    monkeypatch.setattr(activations.hero, "get_status", lambda *_a, **_k: {"state": "cancelled", "code": None})

    db_poll = sessions()
    a_poll, u_poll = load(db_poll, models.Activation, aid, uid)    # poll read it as active

    db_cancel = sessions()
    activations.cancel(aid, db=db_cancel, current_user=db_cancel.get(models.User, uid))
    activations._poll_sms_activate(db_poll, a_poll, u_poll, activations.hero.get_status, "77")  # finishes second

    assert refunds(setup, uid) == 1
    assert balance(setup, uid) == START_BALANCE + CHARGED


def test_activation_cancel_double_click_refunds_once(sessions, monkeypatch):
    setup = sessions()
    uid = make_user(setup)
    aid = make_row(setup, models.Activation, uid, bloomsms_id="hero:78")
    monkeypatch.setattr(activations.hero, "set_status", lambda *_a, **_k: "ACCESS_CANCEL")

    db1, db2 = sessions(), sessions()
    stale = {id(db1): load(db1, models.Activation, aid, uid)[0], id(db2): load(db2, models.Activation, aid, uid)[0]}
    monkeypatch.setattr(activations, "_get_owned_activation", lambda db, _i, _u: stale[id(db)])

    activations.cancel(aid, db=db1, current_user=db1.get(models.User, uid))
    activations.cancel(aid, db=db2, current_user=db2.get(models.User, uid))

    assert refunds(setup, uid) == 1
    assert balance(setup, uid) == START_BALANCE + CHARGED


def test_poll_after_cancel_does_not_refund_when_supplier_says_cancelled(sessions, monkeypatch):
    """The normal, non-overlapping case still refunds exactly once."""
    setup = sessions()
    uid = make_user(setup)
    aid = make_row(setup, models.Activation, uid, bloomsms_id="hero:79")
    monkeypatch.setattr(activations.hero, "get_status", lambda *_a, **_k: {"state": "cancelled", "code": None})

    db = sessions()
    activations.poll_activation_status(aid, db=db, current_user=db.get(models.User, uid))
    activations.poll_activation_status(aid, db=db, current_user=db.get(models.User, uid))

    assert refunds(setup, uid) == 1


# ---- rentals and verifications: double click ----------------------------------

def test_rental_cancel_double_click_refunds_once(sessions, monkeypatch):
    setup = sessions()
    uid = make_user(setup)
    rid = make_row(setup, models.Rental, uid, getatext_id=5)
    monkeypatch.setattr(rentals, "cancel_rental", lambda *_a, **_k: {"cost": 0})

    db1, db2 = sessions(), sessions()
    stale = {id(db1): load(db1, models.Rental, rid, uid)[0], id(db2): load(db2, models.Rental, rid, uid)[0]}
    monkeypatch.setattr(rentals, "_get_owned_rental", lambda db, _i, _u: stale[id(db)])

    rentals.cancel(rid, db=db1, current_user=db1.get(models.User, uid))
    rentals.cancel(rid, db=db2, current_user=db2.get(models.User, uid))

    assert refunds(setup, uid) == 1
    assert balance(setup, uid) == START_BALANCE + CHARGED


def test_verification_cancel_double_click_refunds_once(sessions, monkeypatch):
    setup = sessions()
    uid = make_user(setup)
    vid = make_row(setup, models.Verification, uid, fetchsms_id="f-1")
    monkeypatch.setattr(verifications, "cancel_verification", lambda *_a, **_k: {})

    db1, db2 = sessions(), sessions()
    stale = {id(db1): load(db1, models.Verification, vid, uid)[0], id(db2): load(db2, models.Verification, vid, uid)[0]}
    monkeypatch.setattr(verifications, "_get_owned_verification", lambda db, _i, _u: stale[id(db)])

    verifications.cancel(vid, db=db1, current_user=db1.get(models.User, uid))
    verifications.cancel(vid, db=db2, current_user=db2.get(models.User, uid))

    assert refunds(setup, uid) == 1
    assert balance(setup, uid) == START_BALANCE + CHARGED
