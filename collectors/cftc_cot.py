"""CFTC: Commitment of Traders (COT) report — gold/silver institutional positioning."""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow

API_BASE = "https://publicreporting.cftc.gov/resource"


class CftcCotCollector(BaseCollector):
    """
    CFTC Commitment of Traders (COT) report collector.

    Tracks institutional positioning in gold and silver futures — BTC's
    traditional-asset competitors. When institutions pile into gold (safe haven),
    BTC often sees inflows too. When they exit, BTC may follow.

    COT data structure:
    - Commercial hedgers: producers/consumers
    - Non-commercial (speculators): funds, CTAs
    - Non-reportable: small traders

    Free API, no key required. Updates every Friday after market close (3:30pm ET).
    Schedule: Weekly on Saturdays (data from Friday's close).
    """

    name = "cftc_cot"
    schedule = "0 12 * * 6"  # Saturdays at 12:00 UTC (COT released Friday 3:30pm ET)
    max_staleness = timedelta(days=8)

    # CFTC commodity codes (Disaggregated Futures Only)
    COMMODITY_CODES = {
        "GOLD": "088691",    # Gold futures (CME)
        "SILVER": "084691",  # Silver futures (CME)
    }

    def __init__(self):
        super().__init__()
        # CFTC API is open, but we respect the limit
        self.limiter = get_limiter("cftc", rate_per_min=10)
        self.commodities = self.config.cftc.commodities

    def _get(self, client: httpx.Client, resource: str, params: dict) -> list:
        """Rate-limited API call to CFTC Socrata API."""
        self.limiter.wait()
        resp = client.get(
            f"{API_BASE}/{resource}.json",
            params=params,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()

        # CFTC returns array directly
        if not isinstance(data, list):
            raise SchemaDrift(f"CFTC API unexpected format: {type(data)}")

        return data

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch latest COT positioning data."""
        rows = []
        now = utcnow()

        with httpx.Client() as client:
            for commodity in self.commodities:
                if commodity not in self.COMMODITY_CODES:
                    print(f"⚠️  Unknown commodity: {commodity}", file=sys.stderr)
                    continue

                code = self.COMMODITY_CODES[commodity]

                try:
                    # Get Disaggregated Futures and Options Combined report
                    # Resource: f_year (Disaggregated Futures Only)
                    data = self._get(
                        client,
                        "f_year",
                        {
                            "cftc_commodity_code": code,
                            "$order": "report_date_as_yyyy_mm_dd DESC",
                            "$limit": 1,
                        }
                    )

                    if not data:
                        print(f"⚠️  {commodity}: no data", file=sys.stderr)
                        continue

                    latest = data[0]

                    # Parse report date
                    report_date_str = latest.get("report_date_as_yyyy_mm_dd", "")
                    ts = datetime.strptime(report_date_str, "%Y-%m-%d").replace(tzinfo=UTC)

                    rows.append({
                        "commodity": commodity,
                        "ts": ts,
                        # Non-commercial (speculators)
                        "noncomm_long": int(latest.get("m_money_positions_long_all", 0)),
                        "noncomm_short": int(latest.get("m_money_positions_short_all", 0)),
                        # Commercial (hedgers)
                        "comm_long": int(latest.get("prod_merc_positions_long_all", 0)),
                        "comm_short": int(latest.get("prod_merc_positions_short_all", 0)),
                        # Non-reportable (small traders)
                        "nonrep_long": int(latest.get("nonrept_positions_long_all", 0)),
                        "nonrep_short": int(latest.get("nonrept_positions_short_all", 0)),
                        # Open interest
                        "open_interest": int(latest.get("open_interest_all", 0)),
                        "fetched_at": now,
                    })

                except Exception as e:
                    print(f"⚠️  {commodity} fetch failed: {e}", file=sys.stderr)
                    continue

        return rows

    def validate(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        required = {
            "commodity", "ts", "noncomm_long", "noncomm_short",
            "comm_long", "comm_short", "nonrep_long", "nonrep_short",
            "open_interest", "fetched_at"
        }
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
            CREATE TABLE IF NOT EXISTS cftc_cot (
                commodity VARCHAR NOT NULL,
                ts TIMESTAMP NOT NULL,
                noncomm_long BIGINT,
                noncomm_short BIGINT,
                comm_long BIGINT,
                comm_short BIGINT,
                nonrep_long BIGINT,
                nonrep_short BIGINT,
                open_interest BIGINT,
                fetched_at TIMESTAMP NOT NULL,
                PRIMARY KEY (commodity, ts)
            )
        """)

        inserted = 0
        for row in rows:
            try:
                conn.execute(
                    """
                    INSERT INTO cftc_cot
                    (commodity, ts, noncomm_long, noncomm_short, comm_long, comm_short,
                     nonrep_long, nonrep_short, open_interest, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [row["commodity"], row["ts"], row["noncomm_long"], row["noncomm_short"],
                     row["comm_long"], row["comm_short"], row["nonrep_long"], row["nonrep_short"],
                     row["open_interest"], row["fetched_at"]],
                )
                inserted += 1
            except Exception:
                pass  # duplicate (commodity, ts)

        conn.close()
        return inserted


if __name__ == "__main__":
    collector = CftcCotCollector()
    collector.run()
