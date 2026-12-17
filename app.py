import os
from datetime import datetime

import streamlit as st
from dotenv import load_dotenv
from loguru import logger
from ynab.api_client import YNABApiClient
from ynab.importers import load_bank_transactions_from_file
from ynab.models import (
    AddTransactionsResult,
    BankTransaction,
    YNABTransaction,
    YNABTransactionInput,
)
from ynab.resolver import reconcile_transactions

load_dotenv()

# Constants
BUDGET_ID = os.getenv("YNAB_BUDGET_ID")
ACCOUNT_ID = os.getenv("YNAB_ACCOUNT_ID")

if BUDGET_ID is None:
    raise ValueError("YBAB_BUDGET_ID env var has to be set")

if ACCOUNT_ID is None:
    raise ValueError("YBAB_ACCOUNT_ID env var has to be set")


def main():
    st.title("YNAB Transaction Sync")

    if "ynab_transactions" not in st.session_state:
        st.session_state.ynab_transactions = None
        st.session_state.ynab_balance = None

    if "reconciliation_success" not in st.session_state:
        st.session_state.reconciliation_success = False
        st.session_state.reconcile_result = None

    # Fetch YNAB Transactions
    if st.button("Fetch YNAB Transactions"):
        with st.spinner("Fetching YNAB data..."):
            token = os.getenv("YNAB_ACCESS_TOKEN")
            if not token:
                st.error("YNAB_ACCESS_TOKEN not found in environment!")
                return
            client = YNABApiClient(auth_token=token)
            st.session_state.client = client

            try:
                transactions = client.get_transactions(BUDGET_ID, ACCOUNT_ID)
                balance = client.get_balance(BUDGET_ID, ACCOUNT_ID)
            except Exception as e:
                logger.error(f"Error fetching data: {e}")
                st.error(f"Error fetching data: {e}")
                return

            st.session_state.ynab_transactions = transactions
            st.session_state.ynab_balance = balance

            non_reconciled = [t for t in transactions if t.cleared != "reconciled"]
            latest_date = max(t.date for t in transactions) if transactions else "N/A"

            st.success("YNAB data loaded successfully!")
            st.markdown(f"- **Total transactions:** {len(transactions)}")
            st.markdown(f"- **Non-reconciled:** {len(non_reconciled)}")
            st.markdown(f"- **Latest transaction date:** {latest_date}")
            st.markdown(f"- **YNAB account balance:** {balance / 1000:.2f} zł")

    # Upload and process bank transactions
    if st.session_state.ynab_transactions is not None:
        st.markdown("---")
        st.subheader("Upload Bank CSV")

        with st.form("bank_form"):
            csv_file = st.file_uploader("Upload bank CSV file", type=["csv"])
            submitted = st.form_submit_button("Compare with YNAB")
        if submitted:
            if csv_file is None:
                st.warning("Please upload a file.")
            else:
                with st.spinner("Processing..."):
                    try:
                        bank_transactions, bank_balance_from_file = (
                            load_bank_transactions_from_file(csv_file)
                        )
                        # Mobile exports carry the final balance; web exports don't -
                        # then the user confirms the calculated balance before syncing.
                        bank_balance_milli = (
                            round(bank_balance_from_file * 1000)
                            if bank_balance_from_file is not None
                            else None
                        )

                        result = reconcile_transactions(
                            bank_transactions=bank_transactions,
                            ynab_transactions=st.session_state.ynab_transactions,
                            current_bank_balance=bank_balance_milli,
                            current_ynab_balance=st.session_state.ynab_balance,
                            account_id=ACCOUNT_ID,
                        )

                        st.session_state.reconcile_result = result
                        # None (needs confirmation) still allows syncing
                        st.session_state.reconciliation_success = (
                            result["reconciliation_possible"] is not False
                        )

                        expected = result["expected_bank_balance"] / 1000
                        if result["reconciliation_possible"] is None:
                            st.info(
                                f"**Calculated mBank balance: {expected:,.2f} zł**  \n"
                                "No balance in this export - you'll be asked to confirm "
                                "it matches your mBank account before syncing."
                            )
                        elif result["reconciliation_possible"]:
                            st.success(
                                f"✅ Reconciliation is possible! Balance from export "
                                f"matches the calculated {expected:,.2f} zł."
                            )
                        else:
                            st.error("❌ Reconciliation not possible.")
                            st.markdown(
                                f"**Calculated balance:** {expected:,.2f} zł  \n"
                                f"**Difference in balance:** {result['balance_delta'] / 1000:.2f} zł"
                            )

                        st.markdown(f"**To Add:** {len(result['to_add'])}")
                        st.markdown(f"**To Delete:** {len(result['to_delete'])}")
                        st.markdown(f"**To Keep:** {len(result['to_keep'])}")

                    except Exception as e:
                        st.error(f"Error processing bank transactions: {e}")
                        raise e

    # Show "Finalize Sync" button if reconciliation is successful
    if st.session_state.reconciliation_success:
        st.divider()
        transactions_to_add = st.session_state.reconcile_result["to_add"]
        transactions_to_delete = st.session_state.reconcile_result["to_delete"]

        delete_enabled = False
        if transactions_to_delete:
            with st.expander(
                f"Show transactions to delete ({len(transactions_to_delete)})"
            ):
                st.dataframe(
                    [
                        {
                            "date": t.date,
                            "amount": t.amount / 1000,
                            "payee": t.payee_name,
                            "category": t.category_name,
                            "memo": t.memo,
                            "cleared": t.cleared,
                        }
                        for t in sorted(transactions_to_delete, key=lambda t: t.date)
                    ],
                    hide_index=True,
                    use_container_width=True,
                )
            delete_enabled = st.checkbox(
                f"Also delete {len(transactions_to_delete)} YNAB transaction(s) "
                "not found in the bank export",
                value=False,
            )

        if st.button("Run sync"):
            if st.session_state.reconcile_result["reconciliation_possible"] is None:
                confirm_balance_dialog(transactions_to_add, transactions_to_delete, delete_enabled)
            else:
                run_sync(transactions_to_add, transactions_to_delete, delete_enabled)

def run_sync(
    transactions_to_add: list[YNABTransactionInput],
    transactions_to_delete: list[YNABTransaction],
    delete_enabled: bool,
) -> None:
    client = st.session_state.client
    ok = True

    if transactions_to_add:
        with st.spinner("Adding new transactions..."):
            try:
                add_result = client.add_transactions(
                    BUDGET_ID, ACCOUNT_ID, transactions_to_add
                )
                if add_result.is_success:
                    st.success(
                        f"Added {add_result.number_of_transactions} transaction(s)."
                    )
                else:
                    ok = False
                    st.error(f"Adding failed: {add_result.error_msg}")
            except Exception as e:
                ok = False
                st.error(f"Error while adding: {e}")

    if ok and delete_enabled:
        with st.spinner("Deleting transactions..."):
            del_result = client.delete_transactions(
                BUDGET_ID, [t.id for t in transactions_to_delete]
            )
            if del_result.deleted_ids:
                st.success(f"Deleted {len(del_result.deleted_ids)} transaction(s).")
            if not del_result.is_success:
                ok = False
                st.error(f"Failed to delete {len(del_result.failed)} transaction(s):")
                for txn_id, err in del_result.failed.items():
                    st.text(f"{txn_id}: {err}")

    if ok:
        st.success("✅ Sync completed successfully!")
        st.session_state.reconciliation_success = False  # Reset after completion


@st.dialog("Confirm mBank balance")
def confirm_balance_dialog(
    transactions_to_add: list[YNABTransactionInput],
    transactions_to_delete: list[YNABTransaction],
    delete_enabled: bool,
) -> None:
    result = st.session_state.reconcile_result
    expected = result["expected_bank_balance"] / 1000
    st.markdown(
        "Based on YNAB and the uploaded export, your mBank account should show:"
    )
    st.markdown(f"## {expected:,.2f} zł")
    st.caption(
        f"YNAB balance {st.session_state.ynab_balance / 1000:,.2f} zł"
        f" + {len(result['to_add'])} to add"
        f" − {len(result['to_delete'])} to delete"
    )
    if transactions_to_delete and not delete_enabled:
        st.warning(
            "Deleting is unchecked - YNAB will not match this balance until "
            "the extra transactions are removed."
        )
    confirmed = st.checkbox("My mBank account shows exactly this balance")
    if st.button("Sync", type="primary", disabled=not confirmed):
        run_sync(transactions_to_add, transactions_to_delete, delete_enabled)


if __name__ == "__main__":
    main()
