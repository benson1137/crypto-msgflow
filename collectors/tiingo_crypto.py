"""Tiingo: Multi-source crypto price validation."""
import sys
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow

API_BASE = "https://api.tiingo.com"


class TiingoCryptoCollector(BaseCollector):
    """
    Tiingo crypto price collector — multi-exchange aggregation.

    Provides price validation against OKX data. Tiingo aggregates from
    multiple exchanges (Binance, Coinbase, Kraken, etc.) with volume-weighted
    pricing. Useful for detecting OKX-specific anomalies or wick-outs.

    Free tier: 50 req/hour, 500 req/day.
    Schedule: Every 30 min (48 calls/day well within limit).
    """

    name = "tiingo_crypto"
    schedule = "*/30 * * * *"  # every 30 min
    max_staleness = timedelta(hours=2)

    def __init__(self):
        super().__init__()
        self.api_key = self.config.tiingo.api_key
        if not self.api_key:
            raise ValueError("TIINGO_API_KEY not set")
        self.crypto_tickers = self.config.tiingo.crypto_tickers
        self.limiter = get_limiter("tiingo", rate_per_min=50)

    def _get(self, client: httpx.Client, path: str) -> dict | list:
        """Rate-limited API call."""
        self.limiter.wait()
        resp = client.get(
            f"{API_BASE}{path}",
            headers={"Authorization": f"Token {self.api_key}"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        # Tiingo errors return dict with "detail" key
        if isinstance(data, dict) and "detail" in data:
            raise SchemaDrift(f"Tiingo API error: {data['detail']}")

        return data

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch latest crypto prices."""
        rows = []
        now = utcnow()

        with httpx.Client() as client:
            for ticker in self.crypto_tickers:
                try:
                    # Get top-of-book (latest price)
                    data = self._get(client, f"/tiingo/crypto/prices?tickers={ticker}")

                    if not data or not isinstance(data, list):
                        print(f"⚠️  {ticker}: no data", file=sys.stderr)
                        continue

                    # Tiingo returns array of exchange-level data
                    # We'll aggregate by taking the latest across all exchanges
                    latest = None
                    for exchange_data in data:
                        ticker_data = exchange_data.get("priceData", [])
                        if ticker_data:
                            # Sort by timestamp, take most recent
                            sorted_data = sorted(
                                ticker_data,
                                key=lambda x: x.get("date", ""),
                                reverse=True
                            )
                            if sorted_data:
                                latest = sorted_data[0]
                                break

                    if not latest:
                        continue

                    rows.append({
                        "ticker": ticker,
                        "ts": now,
                        "last": float(latest.get("last", 0)),
                        "bid": float(latest.get("bidSize", 0)),  # Tiingo uses bidSize
                        "ask": float(latest.get("askSize", 0)),
                        "volume": float(latest.get("volume", 0)),
                        "fetched_at": now,
                    })

                except Exception as e:
                    print(f"⚠️  {ticker} fetch failed: {e}", file=sys.stderr)
                    continue

        return rows

    def validate(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        required = {"ticker", "ts", "last", "bid", "ask", "volume", "fetched_at"}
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
            CREATE TABLE IF NOT EXISTS tiingo_crypto (
                ticker VARCHAR NOT NULL,
                ts TIMESTAMP NOT NULL,
                last DOUBLE,
                bid DOUBLE,
                ask DOUBLE,
                volume DOUBLE,
                fetched_at TIMESTAMP NOT NULL,
                PRIMARY KEY (ticker, ts)
            )
        """)

        inserted = 0
        for row in rows:
            try:
                conn.execute(
                    """
                    INSERT INTO tiingo_crypto
                    (ticker, ts, last, bid, ask, volume, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [row["ticker"], row["ts"], row["last"], row["bid"],
                     row["ask"], row["volume"], row["fetched_at"]],
                )
                inserted += 1
            except Exception:
                pass  # duplicate (ticker, ts)

        conn.close()
        return inserted


if __name__ == "__main__":
    collector = TiingoCryptoCollector()
    collector.run()
