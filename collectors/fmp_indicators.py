"""Financial Modeling Prep: Market-wide risk indicators (S&P, Nasdaq, VIX)."""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow

API_BASE = "https://financialmodelingprep.com/api/v3"


class FmpIndicatorsCollector(BaseCollector):
    """
    Financial Modeling Prep market risk indicators collector.

    Tracks broad market indices that signal risk appetite:
    - S&P 500 (^GSPC): overall market health
    - Nasdaq (^IXIC): tech/growth exposure (BTC correlates in risk-on)
    - Dow Jones (^DJI): blue-chip baseline
    - VIX (^VIX): fear gauge (inverse to BTC in risk-on, aligned in crash)

    When VIX spikes or Nasdaq dumps, BTC often follows (correlated beta).

    Free tier: 250 calls/day. Premium: unlimited.
    Schedule: Market close + intraday updates.
    """

    name = "fmp_indicators"
    schedule = "0 */4 * * *"  # every 4 hours (6x/day well within limit)
    max_staleness = timedelta(hours=6)

    def __init__(self):
        super().__init__()
        self.api_key = self.config.fmp.api_key
        if not self.api_key:
            raise ValueError("FMP_API_KEY not set")
        self.indices = self.config.fmp.indices
        self.limiter = get_limiter("fmp", rate_per_min=10)

    def _get(self, client: httpx.Client, path: str, params: dict = None) -> dict | list:
        """Rate-limited API call."""
        self.limiter.wait()
        full_params = {"apikey": self.api_key}
        if params:
            full_params.update(params)

        resp = client.get(f"{API_BASE}{path}", params=full_params, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        # FMP errors return dict with "Error Message"
        if isinstance(data, dict) and "Error Message" in data:
            raise SchemaDrift(f"FMP API error: {data['Error Message']}")

        return data

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch latest index quotes."""
        rows = []
        now = utcnow()

        with httpx.Client() as client:
            for symbol in self.indices:
                try:
                    # Get real-time quote
                    data = self._get(client, f"/quote/{symbol}")

                    if not data or not isinstance(data, list):
                        print(f"⚠️  {symbol}: no data", file=sys.stderr)
                        continue

                    quote = data[0]

                    # Use timestamp from API if available, otherwise now
                    timestamp = quote.get("timestamp", None)
                    if timestamp:
                        ts = datetime.fromtimestamp(timestamp, tz=UTC)
                    else:
                        ts = now

                    rows.append({
                        "symbol": symbol,
                        "ts": ts,
                        "price": float(quote.get("price", 0)),
                        "change": float(quote.get("change", 0)),
                        "change_percent": float(quote.get("changesPercentage", 0)),
                        "day_high": float(quote.get("dayHigh", 0)),
                        "day_low": float(quote.get("dayLow", 0)),
                        "volume": int(quote.get("volume", 0)),
                        "fetched_at": now,
                    })

                except Exception as e:
                    print(f"⚠️  {symbol} fetch failed: {e}", file=sys.stderr)
                    continue

        return rows

    def validate(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        required = {"symbol", "ts", "price", "change", "change_percent", "day_high", "day_low", "volume", "fetched_at"}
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
            CREATE TABLE IF NOT EXISTS fmp_indicators (
                symbol VARCHAR NOT NULL,
                ts TIMESTAMP NOT NULL,
                price DOUBLE,
                change DOUBLE,
                change_percent DOUBLE,
                day_high DOUBLE,
                day_low DOUBLE,
                volume BIGINT,
                fetched_at TIMESTAMP NOT NULL,
                PRIMARY KEY (symbol, ts)
            )
        """)

        inserted = 0
        for row in rows:
            try:
                conn.execute(
                    """
                    INSERT INTO fmp_indicators
                    (symbol, ts, price, change, change_percent, day_high, day_low, volume, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [row["symbol"], row["ts"], row["price"], row["change"],
                     row["change_percent"], row["day_high"], row["day_low"],
                     row["volume"], row["fetched_at"]],
                )
                inserted += 1
            except Exception:
                pass  # duplicate (symbol, ts)

        conn.close()
        return inserted


if __name__ == "__main__":
    collector = FmpIndicatorsCollector()
    collector.run()
