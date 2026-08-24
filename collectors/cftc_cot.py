"""CFTC: Commitment of Traders (COT) report — gold/silver institutional positioning."""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow

API_BASE = "https://publicreporting.cftc.gov/resource"


def _int(row: dict[str, Any], key: str) -> int:
    """Socrata omits absent numeric fields and returns others as strings.

    `.get(key, 0)` alone yields None for a present-but-null field, which
    int() rejects — so coerce explicitly and treat null/blank as 0.
    """
    val = row.get(key)
    if val is None or val == "":
        return 0
    return int(float(val))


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

    # Socrata dataset id for the Disaggregated Futures-Only report.
    # The old "f_year" alias 404s — Socrata only serves the 4x4 id.
    RESOURCE = "72hh-3qpy"

    # CFTC *contract market* codes. Note: cftc_commodity_code is the coarse
    # group ("088" = precious metals, shared by micro/Coinbase contracts), so
    # filtering on it returns the wrong contract or nothing. The specific
    # COMEX contract lives in cftc_contract_market_code.
    COMMODITY_CODES = {
        "GOLD": "088691",    # GOLD - COMMODITY EXCHANGE INC.
        "SILVER": "084691",  # SILVER - COMMODITY EXCHANGE INC.
    }

    def __init__(self):
        super().__init__()
        # CFTC API is open, but we respect the limit
        self.limiter = get_limiter("cftc", rate_per_min=10)
        self.commodities = self.config.cftc.commodities

    @staticmethod
    def _parse_report_date(row: dict[str, Any]) -> datetime:
        """Socrata serves floating timestamps ('2026-08-18T00:00:00.000').

        Returned UTC-naive per §2.2 — an aware value here breaks the
        staleness comparison against utcnow() in BaseCollector.run().
        """
        raw = (row.get("report_date_as_yyyy_mm_dd") or "").strip()
        if not raw:
            raise SchemaDrift("CFTC row missing report_date_as_yyyy_mm_dd")
        try:
            return datetime.fromisoformat(raw).replace(tzinfo=None)
        except ValueError as e:
            raise SchemaDrift(f"CFTC unparseable report date {raw!r}") from e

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
                    data = self._get(
                        client,
                        self.RESOURCE,
                        {
                            "cftc_contract_market_code": code,
                            "$order": "report_date_as_yyyy_mm_dd DESC",
                            "$limit": 1,
                        }
                    )

                    if not data:
                        print(f"⚠️  {commodity}: no data", file=sys.stderr)
                        continue

                    latest = data[0]
                    ts = self._parse_report_date(latest)

                    rows.append({
                        "commodity": commodity,
                        "ts": ts,
                        # Managed money (funds/CTAs) — the speculative leg
                        "noncomm_long": _int(latest, "m_money_positions_long_all"),
                        "noncomm_short": _int(latest, "m_money_positions_short_all"),
                        # Producer/merchant hedgers. Disaggregated report drops
                        # the _all suffix here, unlike every other position field.
                        "comm_long": _int(latest, "prod_merc_positions_long"),
                        "comm_short": _int(latest, "prod_merc_positions_short"),
                        # Non-reportable (small traders)
                        "nonrep_long": _int(latest, "nonrept_positions_long_all"),
                        "nonrep_short": _int(latest, "nonrept_positions_short_all"),
                        "open_interest": _int(latest, "open_interest_all"),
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
