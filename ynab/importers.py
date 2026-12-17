import csv
import re
from datetime import datetime
from enum import StrEnum, auto
from collections.abc import Iterator
from io import BytesIO

from loguru import logger

from .models import BankTransaction


def _get_date_from_title_field(field: str) -> datetime | None:
    match = re.search(r"DATA\s+TRANSAKCJI:\s*(\d{4}-\d{2}-\d{2})", field)
    if match:
        date_str = match.group(1)
        transaction_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        return transaction_date

    return None


class FileSource(StrEnum):
    WEB_APP = auto()
    MOBILE_APP = auto()


def get_transaction_lines_from_csv(file: BytesIO) -> tuple[list[str], str, FileSource]:
    """Get transaction lines from file.

    This method anticipates 2 types of files:
    * UTF-8 encoded which was generated in MBank web application
    * CP1250 encoded which was generated in the mobile app
    """
    try:
        all_csv_lines = file.getvalue().decode("utf-8")
        file_type = FileSource.WEB_APP
    except UnicodeDecodeError:
        logger.info(
            "Failed to read file contents with UTF-8 encoding assumption - trying cp1250 encoding instead"
        )
        all_csv_lines = file.getvalue().decode("cp1250")
        file_type = FileSource.MOBILE_APP

    # Skip all unnecessary lines at the beginning
    csv_lines_filtered = []
    header_seen = False
    skipped_lines = 0
    final_saldo_line = None
    for idx, line in enumerate(all_csv_lines.split("\n")):
        if "#Data operacji" in line:
            csv_lines_filtered.append(line)
            header_seen = True
            continue

        if "#Saldo końcowe" in line:
            final_saldo_line = line
            break

        if header_seen:
            csv_lines_filtered.append(line)
        else:
            skipped_lines += 1

    logger.debug(
        f"Loaded lines from file: {len(csv_lines_filtered)} lines loaded, {skipped_lines} skipped. File type: {file_type}, has saldo line: {final_saldo_line is not None}."
    )
    if file_type == FileSource.WEB_APP:
        if skipped_lines == 37:
            file_type = FileSource.MOBILE_APP
    return csv_lines_filtered, final_saldo_line, file_type


def _parse_money_value_cell(cell: str) -> int:
    return float(cell.removesuffix(" PLN").replace(",", ".").replace(" ", ""))


_FIELD_SEP = re.compile(r"\s{2,}")
_ACCOUNT_NUMBER = re.compile(r"^\d{26}$")


def _is_transfer(operation_type: str) -> bool:
    """Transfers (incl. BLIK P2P) carry a counterparty + title; purchases carry only a merchant."""
    return operation_type.startswith(("PRZELEW", "BLIK P2P"))


def _first_field(value: str) -> str:
    """Counterparty cells are padded with spaces and followed by an address - keep the name only."""
    return _FIELD_SEP.split(value.strip())[0].strip() if value.strip() else ""


def _parse_mobile_record(record: dict) -> tuple[str, str | None, str]:
    """Return (payee, memo, operation_type) for a mobile app export row.

    Mobile export has separate columns: operation type, title, counterparty (+ address).
    """
    operation_type = record["#Opis operacji"].strip()
    title = record["#Tytuł"].strip()
    counterparty = _first_field(record["#Nadawca/Odbiorca"])

    if counterparty:
        return counterparty, title or None, operation_type
    # No counterparty (BLIK purchases, card payments, BLIK P2P): the title is the best name we have.
    # Card payments look like "MERCHANT /City   DATA TRANSAKCJI: ..." - keep the merchant only.
    payee = _first_field(title.split("/")[0]) or operation_type
    return payee, None, operation_type


def _parse_webapp_record(record: dict) -> tuple[str, str | None, str]:
    """Return (payee, memo, operation_type) for a web app export row.

    "#Opis operacji" is a space-padded, fixed-width-ish string. Observed layouts:
      "<CP>, <TITLE>  [address  ][postcode city  ]<TYPE>  <ACCOUNT>"   transfers
      "<CP> ., <TITLE>  .  BLIK P2P-...  <ACCOUNT>"                     BLIK P2P with title
      "BLIK P2P-...  <CP>  BLIK P2P-...  <ACCOUNT>"                      BLIK P2P without title
      "mTransfer  <CP>  [address  ]<TYPE>  <ACCOUNT>"                    mTransfer
      "<MERCHANT>  [<SHOP>  ]<TYPE>"                                     card / BLIK purchase
    """
    parts = [p for p in _FIELD_SEP.split(record["#Opis operacji"].strip()) if p]
    if parts and _ACCOUNT_NUMBER.match(parts[-1]):
        parts = parts[:-1]
    if not parts:
        return "", None, ""
    operation_type = parts[-1]
    head = parts[0]

    if len(parts) > 2 and head in (operation_type, "mTransfer"):
        return parts[1], None, operation_type

    if _is_transfer(operation_type):
        for sep in (" ., ", ", "):
            if sep in head:
                counterparty, title = head.split(sep, 1)
                return counterparty.strip(), title.strip() or None, operation_type
    return head, None, operation_type


def iter_bank_records(
    csv_lines: list[str], file_type: FileSource
) -> Iterator[tuple[dict, BankTransaction]]:
    """Yield (raw CSV record, parsed transaction) pairs."""
    for parsed_line in csv.DictReader(csv_lines, delimiter=";"):
        if parsed_line["#Kwota"] == "":
            logger.debug("Skiping empty amount line...")
            continue

        payee, memo, operation_type = (
            _parse_webapp_record(parsed_line)
            if file_type == FileSource.WEB_APP
            else _parse_mobile_record(parsed_line)
        )
        if not memo and operation_type.startswith("BLIK"):
            # mBank exports often have no title for BLIK operations - at least mark them as BLIK
            memo = "BLIK"
        clean_amount = _parse_money_value_cell(parsed_line["#Kwota"])

        date = None
        if file_type == FileSource.MOBILE_APP:
            date = _get_date_from_title_field(parsed_line["#Tytuł"])

        if date is None:
            date = datetime.strptime(parsed_line["#Data operacji"], "%Y-%m-%d")

        transaction = {
            "date": date,
            "amount": round(clean_amount * 1000),  # YNAB milliunits; round() - int() truncates float error
            "payee": payee,
            "memo": memo,
            "operation_type": operation_type,
        }
        yield parsed_line, BankTransaction(**transaction)


def load_bank_transactions_from_file(
    file: BytesIO,
) -> tuple[list[BankTransaction], int | None]:
    """Load transactions from MBank csv format."""

    csv_lines, saldo_line, file_type = get_transaction_lines_from_csv(file)
    out = [tx for _, tx in iter_bank_records(csv_lines, file_type)]
    logger.info(f"Loaded {len(out)} lines from file. File type decetcted: {file_type}")
    if saldo_line:
        try:
            final_money_on_account = _parse_money_value_cell(
                saldo_line.removesuffix(";").rstrip("\r").split(";")[-1]
            )
        except ValueError:
            final_money_on_account = _parse_money_value_cell(
                saldo_line.removesuffix(";").rstrip("\r").split(";")[-2]
            )
        logger.info("Also decected final account saldo!")
        return out, final_money_on_account
    return out, None
