"""
DuckDB Warehouse Adapter
------------------------
Used for local development and CI.  Auto-seeds the banking dataset on first run.
"""
from __future__ import annotations

import time
from pathlib import Path

import duckdb

from finquery.warehouse.base import DryRunResult, QueryResult, WarehouseAdapter
from finquery.warehouse.seed import seed_database


class DuckDBAdapter(WarehouseAdapter):
    """Local analytical warehouse backed by DuckDB."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        # Seed schema + data idempotently on first connection
        seed_database(db_path)

    def _connect(self) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(str(self.db_path), read_only=False)

    # ------------------------------------------------------------------
    # WarehouseAdapter interface
    # ------------------------------------------------------------------

    def execute_query(self, sql: str) -> QueryResult:
        start = time.perf_counter()
        con = self._connect()
        try:
            rel = con.execute(sql)
            columns = [desc[0] for desc in rel.description]
            rows_raw = rel.fetchall()
            rows = [dict(zip(columns, r)) for r in rows_raw]
            elapsed_ms = (time.perf_counter() - start) * 1000
            return QueryResult(
                columns=columns,
                rows=rows,
                row_count=len(rows),
                execution_time_ms=round(elapsed_ms, 2),
                sql=sql,
            )
        finally:
            con.close()

    def dry_run(self, sql: str) -> DryRunResult:
        """DuckDB has no byte estimation; just parse-validate the SQL."""
        con = self._connect()
        try:
            con.execute(f"EXPLAIN {sql}")
            return DryRunResult(bytes_processed=0, estimated_cost_usd=0.0)
        except Exception as e:
            return DryRunResult(bytes_processed=0, error=str(e))
        finally:
            con.close()

    def health_check(self) -> bool:
        con = self._connect()
        try:
            tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
            required = {"branches", "customers", "accounts", "transactions", "loans"}
            return required.issubset(tables)
        except Exception:
            return False
        finally:
            con.close()
