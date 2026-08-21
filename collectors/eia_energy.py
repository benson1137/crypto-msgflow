"""EIA: Energy prices (oil, gas, electricity) → mining cost."""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow

API_BASE = "https://api.eia.gov/v2"


class EiaEnergyCollector(BaseCollector):
    """
    EIA (Energy Information Administration) collector.

    Tracks energy prices that drive BTC mining costs:
    - WTI Crude Oil spot price
    - Henry Hub Natural Gas spot price
    - US average electricity price

    Higher energy costs → higher mining break-even → BTC price floor.

    Free tier: unlimited (no key required, but key lifts rate limit).
    Schedule: Daily (energy prices update daily).
    """

    name = "eia_energy"
    schedule = "0 10 * * *"  # daily at 10:00 UTC (after US data release)
    max_staleness = timedelta(days=2)

    def __init__(self):
        super().__init__()
        self.api_key = self.config.eia.api_key
        if not self.api_key:
            raise ValueError("EIA_API_KEY not set")
        self.series = self.config.eia.series
        self.limiter = get_limiter("eia", rate_per_min=60)

    def _get(self, client: httpx.Client, path: str, params: dict) -> dict:
        """Rate-limited API call."""
        self.limiter.wait()
        resp = client.get(
            f"{API_BASE}{path}",
            params={**params, "api_key": self.api_key},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        if "error" in data:
            raise SchemaDrift(f"EIA API error: {data['error']}")

        return data

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch latest energy prices."""
        rows = []
        now = utcnow()

        with httpx.Client() as client:
            for series_id in self.series:
                try:
                    # EIA v2 API structure: /seriesid/{series_id}/data
                    data = self._get(
                        client,
                        f"/seriesid/{series_id}",
                        {"frequency": "daily", "data[0]": "value", "sort[0][column]": "period", "sort[0][direction]": "desc", "length": 1}
                    )

                    response = data.get("response", {})
                    series_data = response.get("data", [])

                    if not series_data:
                        print(f"⚠️  {series_id}: no data", file=sys.stderr)
                        continue

                    # Take the most recent data point
                    latest = series_data[0]

                    # Parse period (YYYYMMDD format, store as UTC-naive per §2.2)
                    period = latest.get("period", "")
                    try:
                        ts = datetime.strptime(period, "%Y%m%d")
                    except ValueError:
                        # Try YYYY-MM-DD format
                        ts = datetime.strptime(period, "%Y-%m-%d")

                    rows.append({
                        "series_id": series_id,
                        "ts": ts,
                        "value": float(latest.get("value", 0)),
                        "units": response.get("units", ""),
                        "fetched_at": now,
                    })

                except Exception as e:
                    print(f"⚠️  {series_id} fetch failed: {e}", file=sys.stderr)
                    continue

        return rows

    def validate(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        required = {"series_id", "ts", "value", "units", "fetched_at"}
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
            CREATE TABLE IF NOT EXISTS eia_energy (
                series_id VARCHAR NOT NULL,
                ts TIMESTAMP NOT NULL,
                value DOUBLE,
                units VARCHAR,
                fetched_at TIMESTAMP NOT NULL,
                PRIMARY KEY (series_id, ts)
            )
        """)

        inserted = 0
        for row in rows:
            try:
                conn.execute(
                    """
                    INSERT INTO eia_energy (series_id, ts, value, units, fetched_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [row["series_id"], row["ts"], row["value"],
                     row["units"], row["fetched_at"]],
                )
                inserted += 1
            except Exception:
                pass  # duplicate (series_id, ts)

        conn.close()
        return inserted


if __name__ == "__main__":
    collector = EiaEnergyCollector()
    collector.run()
