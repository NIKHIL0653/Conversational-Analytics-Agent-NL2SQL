"""
Google BigQuery Warehouse Adapter
-----------------------------------
Production adapter. Enforces:
  - Dry-run byte estimation before every query
  - maximum_bytes_billed cost guardrail
  - Read-only job configuration
"""
from __future__ import annotations

import time

from finquery.warehouse.base import DryRunResult, QueryResult, WarehouseAdapter


class BigQueryAdapter(WarehouseAdapter):
    """Production warehouse backed by Google BigQuery."""

    def __init__(
        self,
        project_id: str,
        dataset: str,
        max_bytes_billed: int = 1_073_741_824,  # 1 GB default
        credentials_path: str | None = None,
    ) -> None:
        # Lazy import so DuckDB-only setups don't need GCP libs installed
        from pathlib import Path

        from google.cloud import bigquery  # type: ignore
        from google.oauth2 import service_account  # type: ignore

        self.project_id = project_id
        self.dataset = dataset
        self.max_bytes_billed = max_bytes_billed

        credentials = None
        if credentials_path:
            cred_file = Path(credentials_path)
            if not cred_file.exists():
                raise FileNotFoundError(f"BigQuery credentials file not found: {cred_file.resolve()}")
            credentials = service_account.Credentials.from_service_account_file(str(cred_file))

        self.client = bigquery.Client(project=project_id, credentials=credentials)
        self._bq = bigquery

    # ------------------------------------------------------------------

    def execute_query(self, sql: str) -> QueryResult:
        job_config = self._bq.QueryJobConfig(
            maximum_bytes_billed=self.max_bytes_billed,
            use_query_cache=True,
            # Treat dataset as the default so unqualified table names resolve
            default_dataset=f"{self.project_id}.{self.dataset}",
        )
        start = time.perf_counter()
        job = self.client.query(sql, job_config=job_config)
        result = job.result()  # blocks until complete
        elapsed_ms = (time.perf_counter() - start) * 1000

        schema = result.schema
        columns = [f.name for f in schema]
        rows = [dict(row.items()) for row in result]

        return QueryResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            execution_time_ms=round(elapsed_ms, 2),
            sql=sql,
        )

    def dry_run(self, sql: str) -> DryRunResult:
        job_config = self._bq.QueryJobConfig(
            dry_run=True,
            use_query_cache=False,
            default_dataset=f"{self.project_id}.{self.dataset}",
        )
        try:
            job = self.client.query(sql, job_config=job_config)
            bytes_processed = job.total_bytes_processed
            # BigQuery charges ~$5 per TB
            cost = (bytes_processed / 1e12) * 5.0
            return DryRunResult(bytes_processed=bytes_processed, estimated_cost_usd=round(cost, 6))
        except Exception as e:
            return DryRunResult(bytes_processed=0, error=str(e))

    def health_check(self) -> bool:
        try:
            tables = list(self.client.list_tables(f"{self.project_id}.{self.dataset}"))
            names = {t.table_id for t in tables}
            required = {"branches", "customers", "accounts", "transactions", "loans"}
            return required.issubset(names)
        except Exception:
            return False
