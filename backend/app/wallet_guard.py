"""
app/wallet_guard.py

Two small guards that keep wallet money right when requests overlap.

The buy page polls an open number every few seconds. If the customer presses
Cancel while a poll is running, both requests can see the number as "active",
both hear "cancelled" from the provider, and both refund. A double click on
Cancel does the same. Reading the row, checking it in Python and saving it
later cannot stop that: the second request read the row before the first one
saved.

1. close_once(): moves a number from "active" to its final status with ONE
   conditional UPDATE ("... WHERE id = ? AND status = 'active'"). The database
   lets exactly one request win; the loser gets 0 rows and must not refund.
   On PostgreSQL the second UPDATE waits for the first to commit and then
   finds the row no longer active; SQLite serialises writes, same result.

2. change_balance(): adds to the balance inside the database
   ("balance_cents = balance_cents + ?") instead of read-add-save in Python,
   so a refund and a charge that overlap can't overwrite each other.

3. complete_deposit_once(): the same idea as close_once() for deposits. The
   /wallet/deposit/verify call and the TransactPay webhook usually arrive
   right after a payment, often at the same moment; only one may credit.
"""

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app import models


def close_once(db: Session, row, new_status: models.RentalStatus) -> bool:
    """
    Returns True if THIS request closed the row (it may refund), False if
    another request already did (do not refund). On False the session is
    rolled back and `row` reloaded, so the caller can return its real state.
    """
    model = type(row)
    result = db.execute(
        update(model)
        .where(model.id == row.id, model.status == models.RentalStatus.active)
        .values(status=new_status)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        db.refresh(row)
        return False
    set_committed_value(row, "status", new_status)
    return True


def complete_deposit_once(db: Session, intent: models.DepositIntent) -> bool:
    """
    Marks a deposit completed with one conditional UPDATE. Returns True if
    THIS request did it (it may credit), False if another request already
    did (do not credit). On False the session is rolled back and `intent`
    reloaded.
    """
    result = db.execute(
        update(models.DepositIntent)
        .where(
            models.DepositIntent.id == intent.id,
            models.DepositIntent.status != models.DepositStatus.completed,
        )
        .values(status=models.DepositStatus.completed)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        db.refresh(intent)
        return False
    set_committed_value(intent, "status", models.DepositStatus.completed)
    return True


def change_balance(db: Session, user: models.User, delta_cents: int) -> int:
    """Adds delta_cents (negative to charge) in the database; returns the new balance."""
    db.execute(
        update(models.User)
        .where(models.User.id == user.id)
        .values(balance_cents=models.User.balance_cents + delta_cents)
        .execution_options(synchronize_session=False)
    )
    new_balance = db.execute(
        select(models.User.balance_cents).where(models.User.id == user.id)
    ).scalar_one()
    set_committed_value(user, "balance_cents", new_balance)
    return new_balance
