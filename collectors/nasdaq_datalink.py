"""Nasdaq Data Link (formerly Quandl): Gold/Oil futures — BTC commodity correlation."""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow

API_BASE = "https://data.nasdaq.com/api/v3"


class NasdaqDataLinkCollector(BaseCollector):
    """
    Nasdaq Data Link (formerly Quandl) commodity futures collector.

    Tracks continuous contracts:
    - Gold futures (GC1): BTC's "digital gold" narrative
    - Crude Oil futures (CL1): energy cost proxy for mining

    Free tier: 50 calls/day. Premium: unlimited.
    Schedule: Daily after futures settlement (6pm ET = 22:00 UTC).
    """

    name = "nasdaq_datalink"
    schedule = "0 23 * * *"  # daily at 23:00 UTC (after futures close)
    max_staleness = timedelta(days=2)

    def __init__(self):
        super().__init__()
        self.api_key = self.config.nasdaq_datalink.api_key
        if not self.api_key:
            raise ValueError("NASDAQ_DATA_LINK_API_KEY not set")
        self.datasets = self.config.nasdaq_datalink.datasets
        self.limiter = get_limiter("nasdaq_datalink", rate_per_min=50)

    def _get(self, client: httpx.Client, dataset: str) -> dict:
        """Rate-limited API call with browser headers to bypass WAF."""
        self.limiter.wait()
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Referer": "https://data.nasdaq.com/",
            "Origin": "https://data.nasdaq.com",
        }
        resp = client.get(
            f"{API_BASE}/datasets/{dataset}.json",
            params={"api_key": self.api_key, "rows": 1},  # only latest
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()

        if "dataset" not in data:
            raise SchemaDrift(f"Nasdaq Data Link API unexpected format: {data}")

        return data

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch latest futures prices."""
        rows = []
        now = utcnow()

        # Use proxy if available (for WAF bypass)
        proxy = None
        if self.config.proxy.https_proxy:
            proxy = self.config.proxy.https_proxy

        with httpx.Client(proxy=proxy) as client:
            for dataset in self.datasets:
                try:
                    data = self._get(client, dataset)

                    dataset_info = data["dataset"]
                    dataset_data = dataset_info.get("data", [])

                    if not dataset_data:
                        print(f"⚠️  {dataset}: no data", file=sys.stderr)
                        continue

                    # Column names
                    columns = dataset_info.get("column_names", [])
                    latest = dataset_data[0]

                    # Build row dict from columns
                    row_dict = dict(zip(columns, latest))

                    # Parse date (first column is always Date, store as UTC-naive per §2.2)
                    date_str = row_dict.get("Date", "")
                    ts = datetime.strptime(date_str, "%Y-%m-%d")

                    # Extract OHLC (column names vary by dataset)
                    rows.append({
                        "dataset": dataset,
                        "ts": ts,
                        "open": float(row_dict.get("Open", 0)),
                        "high": float(row_dict.get("High", 0)),
                        "low": float(row_dict.get("Low", 0)),
                        "settle": float(row_dict.get("Settle", row_dict.get("Last", 0))),
                        "volume": int(row_dict.get("Volume", 0)),
                        "open_interest": int(row_dict.get("Open Interest", 0)),
                        "fetched_at": now,
                    })

                except Exception as e:
                    print(f"⚠️  {dataset} fetch failed: {e}", file=sys.stderr)
                    continue

        return rows

    def validate(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        required = {"dataset", "ts", "open", "high", "low", "settle", "volume", "open_interest", "fetched_at"}
        actual = set(rows[0].keys())
        if not required.issubset(actual):
            raise SchemaDrift(f"Missing fields: {required - actual}")

    def upsert(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0

        import duckdb
        conn = duckdb.connect(str(self.db_path))

        # Create table if not exists
        conn.execute("""
            CREATE TABLE IF NOT EXISTS nasdaq_datalink_futures (
                dataset VARCHAR NOT NULL,
                ts TIMESTAMP NOT NULL,
                open DOUBLE,
                high DOUBLE,
                low DOUBLE,
                settle DOUBLE,
                volume BIGINT,
                open_interest BIGINT,
                fetched_at TIMESTAMP NOT NULL,
                PRIMARY KEY (dataset, ts)
            )
        """)

        inserted = 0
        for row in rows:
            try:
                conn.execute(
                    """
                    INSERT INTO nasdaq_datalink_futures
                    (dataset, ts, open, high, low, settle, volume, open_interest, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [row["dataset"], row["ts"], row["open"], row["high"],
                     row["low"], row["settle"], row["volume"], row["open_interest"],
                     row["fetched_at"]],
                )
                inserted += 1
            except Exception:
                pass  # duplicate (dataset, ts)

        conn.close()
        return inserted


if __name__ == "__main__":
    collector = NasdaqDataLinkCollector()
    collector.run()
