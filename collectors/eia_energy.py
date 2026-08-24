"""EIA: Energy prices (oil, gas, electricity) → mining cost."""
import sys
from datetime import datetime, timedelta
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
    # EIA spot prices publish 2-4 business days behind, so a weekend run
    # legitimately sees Tuesday data on Saturday (4 days). 2 days guaranteed
    # false alarms; 7 absorbs the lag plus US market holidays.
    max_staleness = timedelta(days=7)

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

    @staticmethod
    def _parse_period(period: str) -> datetime:
        """EIA period granularity follows the series: daily, monthly, annual.

        Stored UTC-naive per §2.2 — monthly/annual pin to the 1st.
        """
        period = (period or "").strip()
        for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y-%m", "%Y"):
            try:
                return datetime.strptime(period, fmt)
            except ValueError:
                continue
        raise SchemaDrift(f"EIA unparseable period {period!r}")

    @staticmethod
    def _extract_value(row: dict[str, Any], response: dict[str, Any]) -> tuple[float, str]:
        """Locate the numeric column; EIA names it per dataset.

        Petroleum/gas use `value` + response-level `units`; retail electricity
        uses `price` + a row-level `price-units`. The old code read `value`
        unconditionally and would have stored 0.0 for electricity.
        """
        for key in ("value", "price"):
            if row.get(key) is not None:
                units = (
                    row.get(f"{key}-units")
                    or row.get("units")
                    or response.get("units")
                    or ""
                )
                return float(row[key]), units
        raise SchemaDrift(f"EIA row has no value/price column: {sorted(row)}")

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch latest energy prices."""
        rows = []
        now = utcnow()

        with httpx.Client() as client:
            for series_id in self.series:
                try:
                    # Don't pin frequency/data columns: the /seriesid route
                    # derives both from the series id itself. Forcing
                    # frequency=daily silently returns 0 rows for any
                    # non-daily series (e.g. monthly electricity prices).
                    data = self._get(
                        client,
                        f"/seriesid/{series_id}",
                        {
                            "sort[0][column]": "period",
                            "sort[0][direction]": "desc",
                            "length": 1,
                        },
                    )

                    response = data.get("response", {})
                    series_data = response.get("data", [])

                    if not series_data:
                        print(f"⚠️  {series_id}: no data", file=sys.stderr)
                        continue

                    # Take the most recent data point
                    latest = series_data[0]
                    ts = self._parse_period(latest.get("period", ""))
                    value, units = self._extract_value(latest, response)

                    rows.append({
                        "series_id": series_id,
                        "ts": ts,
                        "value": value,
                        "units": units,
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
