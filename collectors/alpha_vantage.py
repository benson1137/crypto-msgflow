"""Alpha Vantage: FX pairs & Commodities — BTC correlation indicators."""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow

API_BASE = "https://www.alphavantage.co/query"


class AlphaVantageCollector(BaseCollector):
    """
    Alpha Vantage FX & Commodity collector.

    Tracks:
    - FX pairs: EURUSD, JPYUSD (BTC correlations)
    - Commodities: WTI, Brent oil (mining energy cost proxy)

    Free tier: 25 calls/day.
    Rate: 5 calls/min (free tier, enforced by Alpha Vantage).

    Schedule: Daily at 22:00 UTC (once per day to stay within free tier).
    """

    name = "alpha_vantage"
    schedule = "0 22 * * *"  # daily at 22:00 UTC (6 calls total)
    max_staleness = timedelta(days=7)

    def __init__(self):
        super().__init__()
        self.api_key = self.config.alpha_vantage.api_key
        if not self.api_key:
            raise ValueError("ALPHA_VANTAGE_API_KEY not set")
        self.symbols = self.config.alpha_vantage.symbols
        self.commodities = ["WTI", "BRENT"]  # Oil prices for mining cost proxy
        self.limiter = get_limiter("alpha_vantage", rate_per_min=12)  # 1 call per 5 sec

    def _get(self, client: httpx.Client, params: dict) -> dict:
        """Rate-limited API call."""
        self.limiter.wait()
        resp = client.get(API_BASE, params={**params, "apikey": self.api_key}, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        # Alpha Vantage error signaling
        if "Error Message" in data:
            raise SchemaDrift(f"Alpha Vantage API error: {data}")

        # Rate limit hit (Information field)
        if "Information" in data:
            raise SchemaDrift(f"Alpha Vantage rate limit: {data['Information']}")

        return data

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch latest FX quotes and commodity prices."""
        rows = []
        now = utcnow()

        with httpx.Client() as client:
            # Fetch FX pairs
            for symbol in self.symbols:
                try:
                    # Standard FX pairs (EURUSD, JPYUSD, etc.)
                    from_sym = symbol[:3]
                    to_sym = symbol[3:]

                    data = self._get(client, {
                        "function": "CURRENCY_EXCHANGE_RATE",
                        "from_currency": from_sym,
                        "to_currency": to_sym,
                    })

                    realtime = data.get("Realtime Currency Exchange Rate", {})

                    # Never default a price to 0: a malformed or throttled
                    # response would land a fake 0.0 quote that looks like real
                    # data downstream. Missing rate => skip the symbol.
                    rate = realtime.get("5. Exchange Rate")
                    if rate is None:
                        raise SchemaDrift(
                            f"{symbol}: no exchange rate in response "
                            f"(keys={sorted(data)})"
                        )

                    rows.append({
                        "symbol": symbol,
                        "price": float(rate),
                        # Bid/ask are genuinely absent on some pairs; 0.0 here
                        # is a documented "not quoted" sentinel, not a price.
                        "bid": float(realtime.get("8. Bid Price") or 0),
                        "ask": float(realtime.get("9. Ask Price") or 0),
                        "ts": now,
                        "fetched_at": now,
                    })

                except Exception as e:
                    print(f"⚠️  {symbol} fetch failed: {e}", file=sys.stderr)
                    continue

            # Fetch commodities (WTI, Brent oil)
            for commodity in self.commodities:
                try:
                    data = self._get(client, {
                        "function": commodity,
                        "interval": "daily",
                    })

                    commodity_data = data.get("data", [])
                    if not commodity_data:
                        print(f"⚠️  {commodity}: no data in response", file=sys.stderr)
                        continue

                    latest = commodity_data[0]

                    date_str = latest.get("date", "")
                    commodity_ts = datetime.strptime(date_str, "%Y-%m-%d")

                    # Commodity data uses different schema: value + date.
                    # Alpha Vantage writes "." for a missing print — float()
                    # rejects it, so skip rather than store a bogus price.
                    raw_value = latest.get("value")
                    if raw_value in (None, "", "."):
                        raise SchemaDrift(
                            f"{commodity}: no value for {date_str!r}"
                        )

                    rows.append({
                        "symbol": commodity,
                        "price": float(raw_value),
                        "bid": 0.0,  # Not available for commodities
                        "ask": 0.0,
                        "ts": commodity_ts,  # Use data date, not fetch time
                        "fetched_at": now,
                    })

                except Exception as e:
                    print(f"⚠️  {commodity} fetch failed: {type(e).__name__}: {e}", file=sys.stderr)
                    continue

        return rows

    def validate(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        required = {"symbol", "price", "bid", "ask", "ts", "fetched_at"}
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
            CREATE TABLE IF NOT EXISTS alpha_vantage_fx (
                symbol VARCHAR NOT NULL,
                ts TIMESTAMP NOT NULL,
                price DOUBLE,
                bid DOUBLE,
                ask DOUBLE,
                fetched_at TIMESTAMP NOT NULL,
                PRIMARY KEY (symbol, ts)
            )
        """)

        inserted = 0
        for row in rows:
            try:
                conn.execute(
                    """
                    INSERT INTO alpha_vantage_fx (symbol, ts, price, bid, ask, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [row["symbol"], row["ts"], row["price"], row["bid"],
                     row["ask"], row["fetched_at"]],
                )
                inserted += 1
            except Exception:
                pass  # duplicate (symbol, ts)

        conn.close()
        return inserted


if __name__ == "__main__":
    collector = AlphaVantageCollector()
    collector.run()
