from collections import Counter
from datetime import date, timedelta
from typing import TypedDict

from .models import BankTransaction, YNABTransaction, YNABTransactionInput


class ReconcileTransactionResult(TypedDict):
    to_keep: set[YNABTransaction]
    to_delete: set[YNABTransaction]
    to_add: set[YNABTransactionInput]
    reconciliation_possible: bool | None  # None = no bank balance given, user must confirm
    balance_delta: int | None
    expected_bank_balance: int  # what the bank should show if YNAB == bank after sync


def to_grosz(amount_milli: int) -> int:
    """Compare amounts to the grosz: older imports truncated floats, e.g. -32.05 zł -> -32049."""
    return round(amount_milli / 10)


def reconcile_transactions(
    bank_transactions: list[BankTransaction],
    ynab_transactions: list[YNABTransaction],
    current_bank_balance: int | None,  # e.g., 1234560 (milliunits); None if unknown
    current_ynab_balance: int,  # e.g., 1234560 (milliunits)
    account_id: str,
    cutoff_days: int = 3,
) -> ReconcileTransactionResult:
    """
    Compare YNAB and bank transactions to determine:
    - Which to keep
    - Which to delete
    - Which to add
    - Whether reconciliation is possible

    Returns a dict with the reconciliation plan.
    """

    # 1. Split YNAB transactions
    reconciled = [t for t in ynab_transactions if t.cleared == "reconciled"]
    non_reconciled = [t for t in ynab_transactions if t.cleared != "reconciled"]

    print(
        f"Debug: non-reconsiled transactions in YNAB: {len(non_reconciled)}/{len(ynab_transactions)}"
    )

    # 2. Determine cutoff date
    if non_reconciled:
        min_ynab_date = min(t.date for t in non_reconciled)
    else:
        min_ynab_date = max((t.date for t in reconciled), default=date.today())
    cutoff_date = min_ynab_date - timedelta(days=cutoff_days)

    print(f"Debug: cutoff date {min_ynab_date}")

    # 3. Classify non-reconciled YNAB transactions.
    # Matching is one-to-one: each bank row accounts for a single YNAB transaction,
    # so a duplicate in YNAB ends up in to_delete. Reconciled ones claim bank rows first.
    unclaimed = Counter((bt.date, to_grosz(bt.amount)) for bt in bank_transactions)
    for t in reconciled:
        unclaimed[(t.date, to_grosz(t.amount))] -= 1

    to_keep = []
    to_delete = []

    # Among duplicates prefer the one with the exact amount, then approved, then categorized
    exact_bank = {(bt.date, bt.amount) for bt in bank_transactions}
    for yt in sorted(
        non_reconciled,
        key=lambda t: (
            (t.date, t.amount) not in exact_bank,
            not t.approved,
            t.category_name in (None, "Uncategorized"),
        ),
    ):
        key = (yt.date, to_grosz(yt.amount))
        if unclaimed[key] > 0:
            unclaimed[key] -= 1
            to_keep.append(yt)
        else:
            to_delete.append(yt)

    print(f"Debug: {len(to_keep)=} | {len(to_delete)=}")

    # 4. Detect new bank transactions not yet in YNAB
    bank_recent = [bt for bt in bank_transactions if bt.date >= cutoff_date]

    to_add = []
    for bt in bank_recent:
        key = (bt.date, to_grosz(bt.amount))
        if unclaimed[key] > 0:
            unclaimed[key] -= 1
            to_add.append(
                YNABTransactionInput(
                    account_id=account_id,
                    date=bt.date,
                    amount=bt.amount,
                    payee_name=bt.payee[:200],
                    memo=bt.memo[:200] if bt.memo else None,
                    cleared="uncleared",
                    approved=False,
                )
            )

    # 5. Calculate adjusted balance
    adjusted_balance = current_ynab_balance
    adjusted_balance -= sum(t.amount for t in to_delete)
    adjusted_balance += sum(t.amount for t in to_add)

    sum_to_delete = sum(t.amount for t in to_delete)
    sum_to_add = sum(t.amount for t in to_add)
    print(f"Debug: {adjusted_balance=} | {sum_to_delete=} | {sum_to_add=}")
    if current_bank_balance is None:
        delta = None
        reconciliation_possible = None
    else:
        delta = adjusted_balance - current_bank_balance
        reconciliation_possible = abs(delta) < 10  # tolerate < 0.01 zł

    return {
        "to_keep": to_keep,
        "to_delete": to_delete,
        "to_add": to_add,
        "reconciliation_possible": reconciliation_possible,
        "balance_delta": delta,
        "expected_bank_balance": adjusted_balance,
    }
