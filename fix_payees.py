"""One-off fix: split merged "payee + title" in YNAB transactions imported by the old parser.

The old importer put e.g. "ZUZA KWIAS ., COFFEEDESK+YOURKAYA" (or just "BLIK P2P-WYCHODZĄCY")
into the payee and never set a memo. This script re-parses an mBank CSV export, matches each
non-reconciled YNAB transaction to its bank row (date + amount), and proposes payee/memo fixes.

Safety rules:
  * only non-reconciled, non-deleted transactions of the configured account are touched;
  * a transaction is changed only if its current payee is still exactly what the OLD parser
    produced for the matching bank row (i.e. you did not rename it by hand);
  * an existing memo is never overwritten - memo is only filled in when empty;
  * ambiguous matches (same date + amount, different bank rows) are skipped.

API usage: 1 GET for transactions + 1 PATCH per 100 updates.

Usage:
  uv run python fix_payees.py export.csv                 # dry run (default)
  uv run python fix_payees.py export.csv --interactive   # approve each change, then apply
"""

import argparse
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from dotenv import load_dotenv
from loguru import logger

from ynab.api_client import YNABApiClient
from ynab.importers import FileSource, get_transaction_lines_from_csv, iter_bank_records
from ynab.models import BankTransaction, YNABTransaction

BATCH_SIZE = 100
PAYEE_MAX, MEMO_MAX = 200, 200


def legacy_payee(record: dict, file_type: FileSource) -> str:
    """Exactly what the old importer used as payee (before the payee/title split fix)."""
    if file_type == FileSource.WEB_APP:
        return record["#Opis operacji"].split("  ")[0]
    if record["#Nadawca/Odbiorca"].strip():
        return record["#Nadawca/Odbiorca"].strip()
    return record["#Tytuł"].split("/")[0].strip()


def _norm(value: str | None) -> str:
    return (value or "").strip().casefold()


@dataclass
class Fix:
    txn: YNABTransaction
    new_payee: str | None  # None = unchanged
    new_memo: str | None  # None = unchanged

    def payload(self) -> dict:
        update: dict = {"id": self.txn.id}
        if self.new_payee is not None:
            # payee_id must be null for YNAB to resolve/create the payee from payee_name
            update |= {"payee_id": None, "payee_name": self.new_payee}
        if self.new_memo is not None:
            update["memo"] = self.new_memo
        return update

    def describe(self) -> str:
        t = self.txn
        lines = [f"{t.date}  {t.amount / 1000:>10.2f} zł  [{t.cleared}]"]
        if self.new_payee is not None:
            lines.append(f"    payee: {t.payee_name!r}  →  {self.new_payee!r}")
        if self.new_memo is not None:
            lines.append(f"    memo:  {t.memo!r}  →  {self.new_memo!r}")
        return "\n".join(lines)


def find_fixes(
    bank_rows: list[tuple[str, BankTransaction]], ynab_txns: list[YNABTransaction]
) -> tuple[list[Fix], dict[str, int]]:
    by_key: dict[tuple, list[tuple[str, BankTransaction]]] = defaultdict(list)
    for legacy, bt in bank_rows:
        by_key[(bt.date, bt.amount)].append((legacy, bt))

    fixes: list[Fix] = []
    stats: dict[str, int] = defaultdict(int)
    for t in ynab_txns:
        candidates = [
            bt for legacy, bt in by_key.get((t.date, t.amount), [])
            if _norm(legacy) == _norm(t.payee_name)
        ]
        if not candidates:
            stats["no matching bank row / payee edited manually"] += 1
            continue
        if len({(bt.payee, bt.memo) for bt in candidates}) > 1:
            stats["ambiguous (same date + amount)"] += 1
            continue

        bt = candidates[0]
        new_payee = bt.payee[:PAYEE_MAX] if _norm(bt.payee) != _norm(t.payee_name) else None
        new_memo = bt.memo[:MEMO_MAX] if bt.memo and not (t.memo or "").strip() else None
        if new_payee is None and new_memo is None:
            stats["already correct"] += 1
            continue
        fixes.append(Fix(t, new_payee, new_memo))
    return fixes, stats


def review(fixes: list[Fix]) -> list[Fix]:
    approved: list[Fix] = []
    accept_all = False
    for i, fix in enumerate(fixes, 1):
        print(f"\n[{i}/{len(fixes)}] {fix.describe()}")
        if accept_all:
            approved.append(fix)
            continue
        while True:
            answer = input("  apply? [y]es / [n]o / [a]ll remaining / [q]uit reviewing: ").strip().lower()
            if answer in {"y", "n", "a", "q"}:
                break
        if answer == "q":
            break
        if answer in {"y", "a"}:
            approved.append(fix)
        accept_all = answer == "a"
    return approved


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv", type=Path, help="mBank CSV export (web or mobile) covering the transactions to fix")
    parser.add_argument("--interactive", action="store_true", help="approve each change, then apply")
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="WARNING")
    load_dotenv()
    token, budget_id, account_id = (
        os.getenv("YNAB_ACCESS_TOKEN"), os.getenv("YNAB_BUDGET_ID"), os.getenv("YNAB_ACCOUNT_ID")
    )
    if not (token and budget_id and account_id):
        sys.exit("YNAB_ACCESS_TOKEN, YNAB_BUDGET_ID and YNAB_ACCOUNT_ID must be set")

    csv_lines, _, file_type = get_transaction_lines_from_csv(BytesIO(args.csv.read_bytes()))
    bank_rows = [(legacy_payee(rec, file_type), bt) for rec, bt in iter_bank_records(csv_lines, file_type)]
    if not bank_rows:
        sys.exit("No transactions found in the CSV")
    since = min(bt.date for _, bt in bank_rows)
    print(f"Bank CSV: {len(bank_rows)} rows ({file_type}), since {since}")

    client = YNABApiClient(auth_token=token)
    ynab_txns = [
        t for t in client.get_transactions(budget_id, account_id, since_date=since.isoformat())
        if not t.deleted and t.cleared != "reconciled"
    ]
    print(f"YNAB: {len(ynab_txns)} non-reconciled transactions since {since}")

    fixes, stats = find_fixes(bank_rows, ynab_txns)
    for reason, count in stats.items():
        print(f"  skipped – {reason}: {count}")
    print(f"  to fix: {len(fixes)}")
    if not fixes:
        return 0

    if not args.interactive:
        for fix in fixes:
            print("\n" + fix.describe())
        print("\nDry run – nothing changed. Re-run with --interactive to apply.")
        return 0

    approved = review(fixes)
    if not approved:
        print("\nNothing approved.")
        return 0
    if input(f"\nApply {len(approved)} update(s) to YNAB? [y/N]: ").strip().lower() != "y":
        print("Aborted – nothing changed.")
        return 0

    updated = 0
    for start in range(0, len(approved), BATCH_SIZE):
        batch = approved[start : start + BATCH_SIZE]
        try:
            updated += len(client.update_transactions(budget_id, [f.payload() for f in batch]))
        except Exception as e:
            print(f"Batch {start // BATCH_SIZE + 1} failed: {e} ({updated} updated before the failure)")
            return 1
    print(f"Done – {updated} transaction(s) updated.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
