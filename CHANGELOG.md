# Changelog

All notable changes to this project are documented here.
Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- **Delete transactions from YNAB.** `YNABApiClient.delete_transaction()` / `delete_transactions()`
  (YNAB has no bulk delete - one request per transaction; failures are collected per id).
- **Preview of transactions to delete** in the sync step: an expandable table (date, amount,
  payee, category, memo, cleared status) and an opt-in "Also delete …" checkbox.
- **Memo from the bank transfer title.** The importer now parses counterparty, title and
  operation type from both mBank export formats (web and mobile); the counterparty becomes the
  YNAB payee and the title the memo. BLIK operations without a title get the memo `BLIK`.
- **`fix_payees.py`** - one-off script that repairs non-reconciled YNAB transactions imported
  by older versions, using an mBank CSV export:
  - splits merged "payee + title" payees into payee and memo,
  - corrects amounts truncated by 1 milliunit (e.g. −32.049 → −32.05 zł),
  - dry run by default; `--interactive` approves each change, then applies them in bulk
    (1 GET + 1 PATCH per 100 updates, to stay within YNAB rate limits),
  - never overwrites existing memos or payees renamed by hand.
- `YNABApiClient.update_transactions()` - bulk update via `PATCH /transactions`.
- **Calculated bank balance.** The expected mBank balance (YNAB balance − to delete + to add)
  is calculated and shown; no more typing the balance by hand.
- **Balance confirmation dialog.** For exports without a balance (web export), "Run sync" opens
  a dialog asking to confirm the calculated balance matches the mBank account before syncing.
  Mobile exports that include a balance are still checked automatically.

### Changed
- Bank balance input removed from the upload form; the form button is now "Compare with YNAB".
- `BankTransaction.description` renamed to `payee`; new optional `memo` and `operation_type`
  fields.
- Matching between bank and YNAB transactions compares amounts to the grosz, so transactions
  imported with truncated amounts are kept instead of being deleted and re-added.

### Fixed
- Web exports with the `BLIK P2P-…  NAME  BLIK P2P-…` layout produced the payee
  `BLIK P2P-WYCHODZĄCY` instead of the recipient name.
- Payee and transfer title were merged into one payee (e.g. `ZUZA KWIAS ., COFFEEDESK+YOURKAYA`).
- Amounts were converted to milliunits with `int()`, which truncated float errors
  (≈1% of amounts, e.g. 32.05 zł → 32.049 zł); now `round()`.
- The balance check accepted any negative difference (`delta < 10`); now `abs(delta) < 10`.
- "Run sync" reported success even when YNAB rejected the new transactions.

## [0.1.0] - 2025-11-02

### Added
- Minimal Streamlit app: fetch YNAB transactions, upload an mBank CSV export, reconcile, and
  add missing transactions to YNAB.
- Support for both mBank web-app (UTF-8) and mobile-app (CP1250) CSV exports.
- Dockerfile and uv-based project setup.
