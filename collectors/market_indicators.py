"""Market-wide risk indicators (S&P, Nasdaq, VIX) using Yahoo Finance."""
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import yfinance as yf

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.timeutil import utcnow


class MarketIndicatorsCollector(BaseCollector):
    """
    Market risk indicators collector using Yahoo Finance.

    Tracks broad market indices that signal risk appetite:
    - S&P 500 (^GSPC): overall market health
    - Nasdaq (^IXIC): tech/growth exposure (BTC correlates in risk-on)
    - Dow Jones (^DJI): blue-chip baseline
    - VIX (^VIX): fear gauge (inverse to BTC in risk-on, aligned in crash)

    When VIX spikes or Nasdaq dumps, BTC often follows (correlated beta).

    Free, no API key required (Yahoo Finance public data).
    Schedule: Market close + intraday updates.
    """

    name = "market_indicators"
    schedule = "0 */4 * * *"  # every 4 hours
    max_staleness = timedelta(hours=6)

    def __init__(self):
        super().__init__()
        # Yahoo Finance symbols for major indices
        self.indices = ["^GSPC", "^IXIC", "^DJI", "^VIX"]

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch latest index quotes from Yahoo Finance."""
        rows = []
        now = utcnow()

        for symbol in self.indices:
            try:
                # Fetch ticker data
                ticker = yf.Ticker(symbol)

                # Get current info (includes latest price)
                info = ticker.info

                # Get latest price from fast_info (more reliable)
                try:
                    price = ticker.fast_info.last_price
                except (AttributeError, KeyError, TypeError, ValueError):
                    price = info.get('regularMarketPrice', info.get('currentPrice', 0))

                # Get previous close for change calculation
                prev_close = info.get('regularMarketPreviousClose', info.get('previousClose', 0))

                # Calculate change
                if prev_close and price:
                    change = price - prev_close
                    change_percent = (change / prev_close) * 100
                else:
                    change = 0
                    change_percent = 0

                # Get day high/low
                day_high = info.get('dayHigh', info.get('regularMarketDayHigh', 0))
                day_low = info.get('dayLow', info.get('regularMarketDayLow', 0))
                volume = info.get('volume', info.get('regularMarketVolume', 0))

                if price and price > 0:
                    rows.append({
                        "symbol": symbol,
                        "ts": now,
                        "price": float(price),
                        "change": float(change),
                        "change_percent": float(change_percent),
                        "day_high": float(day_high) if day_high else None,
                        "day_low": float(day_low) if day_low else None,
                        "volume": int(volume) if volume else 0,
                        "fetched_at": now,
                    })
                else:
                    print(f"⚠️  {symbol}: invalid price data", file=sys.stderr)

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

        # Create table if not exists (renamed from fmp_indicators)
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
                    (symbol, ts, price, change, change_percent, day_high, day_low, volume, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [row["symbol"], row["ts"], row["price"], row["change"],
                     row["change_percent"], row.get("day_high"), row.get("day_low"),
                     row["volume"], row["fetched_at"]],
                )
                inserted += 1
            except Exception:
                pass  # duplicate (symbol, ts)

        conn.close()
        return inserted


if __name__ == "__main__":
    collector = MarketIndicatorsCollector()
    collector.run()
