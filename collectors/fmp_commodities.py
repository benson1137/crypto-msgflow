"""FMP: commodity futures (gold) — BTC's traditional safe-haven competitor."""
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow

# The legacy /api/v3/ paths were retired 2025-08-31 and now reject free keys
# with "Legacy Endpoint". /stable/ is the current free-tier surface.
API_BASE = "https://financialmodelingprep.com/stable"


class FmpCommoditiesCollector(BaseCollector):
    """
    FMP commodity futures collector.

    Tracks GCUSD (COMEX gold futures) — the safe-haven asset BTC competes
    with for the same flows. Gold ripping while BTC stalls is a different
    regime than both rising together.

    Gold has no other configured source: alpha_vantage's free tier rejects
    XAUUSD as premium-only, and nasdaq_datalink (removed 2026-08-22) is
    WAF-blocked. Broad indices come from market_indicators (yfinance).

    Free tier. Schedule: every 4h, matching market_indicators.
    """

    name = "fmp_commodities"
    schedule = "0 */4 * * *"
    # Futures don't print on weekends; a 6h window would false-alarm every
    # Saturday. 3d covers a long holiday weekend.
    max_staleness = timedelta(days=3)

    def __init__(self):
        super().__init__()
        self.api_key = self.config.fmp.api_key
        if not self.api_key:
            raise ValueError("FMP_API_KEY not set")
        self.symbols = self.config.fmp.symbols
        self.limiter = get_limiter("fmp", rate_per_min=30)

    def _get(self, client: httpx.Client, symbol: str) -> list:
        self.limiter.wait()
        resp = client.get(
            f"{API_BASE}/quote",
            params={"symbol": symbol, "apikey": self.api_key},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        # FMP signals key/plan problems as a JSON object (not the usual list)
        # with HTTP 200 — surface it instead of silently yielding no rows.
        if isinstance(data, dict):
            raise SchemaDrift(f"FMP error for {symbol}: {data}")
        if not isinstance(data, list):
            raise SchemaDrift(f"FMP unexpected format for {symbol}: {type(data)}")
        return data

    def fetch(self) -> list[dict[str, Any]]:
        rows = []
        now = utcnow()

        with httpx.Client() as client:
            for symbol in self.symbols:
                try:
                    data = self._get(client, symbol)
                    if not data:
                        print(f"⚠️  {symbol}: empty quote", file=sys.stderr)
                        continue

                    q = data[0]

                    # Never default a price to 0 — a throttled or malformed
                    # response would store a fake 0.0 that reads as real data
                    # downstream. Missing price => skip the symbol.
                    price = q.get("price")
                    if price is None:
                        raise SchemaDrift(
                            f"{symbol}: no price in quote (keys={sorted(q)})"
                        )

                    rows.append({
                        "symbol": symbol,
                        "ts": now,
                        "price": float(price),
                        "change": float(q.get("change") or 0),
                        "change_percent": float(q.get("changePercentage") or 0),
                        "day_high": float(q["dayHigh"]) if q.get("dayHigh") else None,
                        "day_low": float(q["dayLow"]) if q.get("dayLow") else None,
                        "volume": int(q["volume"]) if q.get("volume") else 0,
                        "fetched_at": now,
                    })

                except Exception as e:
                    print(f"⚠️  {symbol} fetch failed: {e}", file=sys.stderr)
                    continue

        return rows

    def validate(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        required = {"symbol", "ts", "price", "change", "change_percent", "fetched_at"}
        actual = set(rows[0].keys())
        if not required.issubset(actual):
            raise SchemaDrift(f"Missing fields: {required - actual}")

    def upsert(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0

        import duckdb
        conn = duckdb.connect(str(self.db_path))

        # Shares market_indicators so gold sits alongside SPX/NDX/VIX and
        # cross-asset queries need no join.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_indicators (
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
                    INSERT INTO market_indicators
                    (symbol, ts, price, change, change_percent,
                     day_high, day_low, volume, fetched_at)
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
    collector = FmpCommoditiesCollector()
    collector.run()
