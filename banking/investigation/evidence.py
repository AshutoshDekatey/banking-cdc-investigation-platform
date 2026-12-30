"""Only read source and target evidence; no payment or replica write tools."""
import psycopg
from psycopg.rows import dict_row

from banking.config import dsn
from banking.investigation.schemas import LiveEvidence
from banking.reconcile import COLUMNS


def lookup(transaction_id: str) -> dict:
    try:
        with psycopg.connect(dsn("source"), row_factory=dict_row) as src:
            src.execute("SET TRANSACTION READ ONLY")
            source = src.execute(f"SELECT {COLUMNS} FROM bank.transactions WHERE transaction_id=%s",
                                 (transaction_id,)).fetchone()
        with psycopg.connect(dsn("target"), row_factory=dict_row) as dst:
            dst.execute("SET TRANSACTION READ ONLY")
            target = dst.execute(f"SELECT {COLUMNS},deleted FROM ingest.transaction_state WHERE transaction_id=%s",
                                 (transaction_id,)).fetchone()
        deleted = bool(target and target.pop("deleted"))
        return LiveEvidence(status="ok", source=source, target=None if deleted else target,
                            target_deleted=deleted).model_dump(mode="json")
    except psycopg.Error:
        return LiveEvidence(status="unavailable", source=None, target=None).model_dump(mode="json")
