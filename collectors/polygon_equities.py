"""Polygon.io: Crypto-adjacent equities (COIN, MSTR, MARA, RIOT)."""
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow

API_BASE = "https://api.polygon.io"


class PolygonEquitiesCollector(BaseCollector):
    """
    Polygon.io crypto-adjacent equities collector.

    Tracks: COIN (Coinbase), MSTR (MicroStrategy), MARA (Marathon Digital),
    RIOT (Riot Platforms), CLSK (CleanSpark) — mining/exchange stocks that
    move with BTC but trade during US market hours.

    Free tier: 5 calls/min. Paid: unlimited.
    Schedule: Market hours (9:30-16:00 ET) every 15 min + daily close.
    """

    name = "polygon_equities"
    # Run every 15 min during market hours + daily close
    schedule = "*/15 9-16 * * 1-5"  # Mon-Fri 9:00-16:59 UTC (covers US market)
    max_staleness = timedelta(hours=24)

    def __init__(self):
        super().__init__()
        self.api_key = self.config.polygon.api_key
        if not self.api_key:
            raise ValueError("POLYGON_API_KEY not set")
        self.tickers = self.config.polygon.tickers
        self.limiter = get_limiter("polygon", rate_per_min=5)

    def _get(self, client: httpx.Client, path: str) -> dict:
        """Rate-limited API call."""
        self.limiter.wait()
        resp = client.get(
            f"{API_BASE}{path}",
            params={"apiKey": self.api_key},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        if data.get("status") == "ERROR":
            raise SchemaDrift(f"Polygon API error: {data.get('error')}")

        return data

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch latest quotes for crypto equities."""
        rows = []
        now = utcnow()

        with httpx.Client() as client:
            for ticker in self.tickers:
                try:
                    # Get previous day's close (always available)
                    data = self._get(client, f"/v2/aggs/ticker/{ticker}/prev")

                    if not data.get("results"):
                        print(f"⚠️  {ticker}: no data", file=sys.stderr)
                        continue

                    result = data["results"][0]

                    # Polygon timestamps are in milliseconds (store as UTC-naive per §2.2)
                    ts = datetime.fromtimestamp(result["t"] / 1000, tz=UTC).replace(tzinfo=None)

                    rows.append({
                        "ticker": ticker,
                        "ts": ts,
                        "open": float(result["o"]),
                        "high": float(result["h"]),
                        "low": float(result["l"]),
                        "close": float(result["c"]),
                        "volume": int(result["v"]),
                        "vwap": float(result.get("vw", 0)),
                        "fetched_at": now,
                    })

                except Exception as e:
                    print(f"⚠️  {ticker} fetch failed: {e}", file=sys.stderr)
                    continue

        return rows

    def validate(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        required = {"ticker", "ts", "open", "high", "low", "close", "volume", "vwap", "fetched_at"}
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
            CREATE TABLE IF NOT EXISTS polygon_equities (
                ticker VARCHAR NOT NULL,
                ts TIMESTAMP NOT NULL,
                open DOUBLE,
                high DOUBLE,
                low DOUBLE,
                close DOUBLE,
                volume BIGINT,
                vwap DOUBLE,
                fetched_at TIMESTAMP NOT NULL,
                PRIMARY KEY (ticker, ts)
            )
        """)

        inserted = 0
        for row in rows:
            try:
                conn.execute(
                    """
                    INSERT INTO polygon_equities
                    (ticker, ts, open, high, low, close, volume, vwap, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [row["ticker"], row["ts"], row["open"], row["high"],
                     row["low"], row["close"], row["volume"], row["vwap"],
                     row["fetched_at"]],
                )
                inserted += 1
            except Exception:
                pass  # duplicate (ticker, ts)

        conn.close()
        return inserted


if __name__ == "__main__":
    collector = PolygonEquitiesCollector()
    collector.run()
