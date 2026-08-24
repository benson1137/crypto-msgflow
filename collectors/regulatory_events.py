"""Regulatory events and corporate actions calendar."""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from feedparser import parse as parse_feed

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.base import BaseCollector, SchemaDrift
from collectors.rate_limit import get_limiter
from collectors.timeutil import utcnow


class RegulatoryEventsCollector(BaseCollector):
    """
    Regulatory events and corporate actions collector.

    Tracks:
    - SEC hearings and enforcement actions
    - Congressional crypto hearings
    - Regulatory deadlines (ETF decisions, rule proposals)
    - Token unlock schedules (from Token Unlocks API)
    - Major stock lockup expirations

    Uses:
    - SEC RSS feeds (public)
    - Token Unlocks API (free)
    - Manual curated list for known events

    Schedule: Daily at 9:00 UTC.
    """

    name = "regulatory_events"
    schedule = "0 9 * * *"  # Daily at 9:00 UTC
    max_staleness = timedelta(days=2)

    def __init__(self):
        super().__init__()
        self.limiter = get_limiter("regulatory_events", rate_per_min=30)

        # SEC RSS feeds
        self.sec_feeds = [
            "https://www.sec.gov/news/pressreleases.rss",
            "https://www.sec.gov/litigation/litreleases.rss",
        ]

        # Crypto-related keywords for filtering
        self.crypto_keywords = [
            "cryptocurrency",
            "crypto",
            "bitcoin",
            "ethereum",
            "digital asset",
            "stablecoin",
            "coinbase",
            "binance",
            "ripple",
            "sec v.",
            "blockchain",
        ]

    def fetch(self) -> list[dict[str, Any]]:
        """Fetch regulatory events and token unlocks."""
        rows = []
        now = utcnow()

        # Use proxy if configured
        proxy = None
        if hasattr(self.config, 'proxy') and self.config.proxy.https_proxy:
            proxy = self.config.proxy.https_proxy

        # 1. Fetch SEC enforcement/regulatory news
        rows.extend(self._fetch_sec_news(now, proxy))

        # 2. Fetch token unlock schedules
        rows.extend(self._fetch_token_unlocks(now, proxy))

        return rows

    def _fetch_sec_news(self, now: datetime, proxy: str | None) -> list[dict[str, Any]]:
        """Fetch SEC news related to crypto."""
        rows = []

        for feed_url in self.sec_feeds:
            try:
                self.limiter.wait()

                # Fetch RSS feed
                feed = parse_feed(feed_url)

                for entry in feed.entries[:50]:  # Last 50 entries
                    title = entry.get("title", "")
                    summary = entry.get("summary", "")

                    # Filter for crypto-related content
                    content = (title + " " + summary).lower()
                    if not any(keyword in content for keyword in self.crypto_keywords):
                        continue

                    # Parse publish date
                    published = entry.get("published_parsed")
                    if not published:
                        continue

                    pub_dt = datetime(*published[:6])

                    # Only include recent news (last 7 days) and future events
                    if pub_dt < now - timedelta(days=7):
                        continue

                    rows.append({
                        "event_type": "REGULATORY",
                        "source": "SEC",
                        "event_name": title,
                        "event_datetime": pub_dt,
                        "description": summary[:500] if summary else None,
                        "url": entry.get("link"),
                        "fetched_at": now,
                    })

            except Exception as e:
                print(f"⚠️  SEC feed {feed_url} fetch failed: {e}", file=sys.stderr)
                continue

        return rows

    # tokenomist.ai retired its public JSON API: /api/unlocks now returns the
    # marketing site (HTTP 200, text/html) and /api/unlock 404s, so the old
    # call could only ever fail — verified direct and via mihomo 2026-08-22.
    # Unlock rows are kept in the schema; set this to a working endpoint to
    # re-enable. Until then SEC feeds are this collector's only source.
    UNLOCKS_URL = ""

    def _fetch_token_unlocks(self, now: datetime, proxy: str | None) -> list[dict[str, Any]]:
        """Fetch upcoming token unlock schedules."""
        rows = []

        if not self.UNLOCKS_URL:
            return rows

        try:
            self.limiter.wait()

            with httpx.Client(proxy=proxy, timeout=30, follow_redirects=True) as client:
                # Get next 30 days of unlocks
                params = {
                    "start_date": now.strftime("%Y-%m-%d"),
                    "end_date": (now + timedelta(days=30)).strftime("%Y-%m-%d"),
                }

                resp = client.get(self.UNLOCKS_URL, params=params)
                resp.raise_for_status()
                # A retired endpoint often answers 200 with an HTML page; treat
                # anything non-JSON as "source gone" rather than crashing on it.
                if "json" not in resp.headers.get("content-type", ""):
                    print("⚠️  Token unlocks: non-JSON response, source likely retired",
                          file=sys.stderr)
                    return rows
                data = resp.json()

            unlocks = data if isinstance(data, list) else data.get("unlocks", [])

            for unlock in unlocks:
                # Filter for major tokens and large unlocks
                token_symbol = unlock.get("token_symbol", "").upper()
                unlock_value_usd = unlock.get("unlock_value_usd", 0)

                # Only track unlocks > $10M
                if unlock_value_usd < 10_000_000:
                    continue

                # Parse unlock date
                unlock_date_str = unlock.get("unlock_date")
                if not unlock_date_str:
                    continue

                try:
                    unlock_dt = datetime.fromisoformat(unlock_date_str.replace("Z", ""))
                except Exception as e:
                    print(f"⚠️  Unlock date parse failed: {e}", file=sys.stderr)
                    continue

                rows.append({
                    "event_type": "TOKEN_UNLOCK",
                    "source": "Tokenomist",
                    "event_name": f"{token_symbol} Unlock (${unlock_value_usd/1e6:.1f}M)",
                    "event_datetime": unlock_dt,
                    "description": f"Token unlock: {unlock.get('unlock_amount', 0):,.0f} {token_symbol}",
                    "url": f"https://tokenomist.ai/{token_symbol.lower()}",
                    "unlock_value_usd": unlock_value_usd,
                    "token_symbol": token_symbol,
                    "fetched_at": now,
                })

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                print("⚠️  Token Unlocks API endpoint not found (may have changed)", file=sys.stderr)
            else:
                print(f"⚠️  Token unlocks fetch failed: {e}", file=sys.stderr)
        except Exception as e:
            print(f"⚠️  Token unlocks fetch failed: {e}", file=sys.stderr)

        return rows

    def validate(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        required = {"event_type", "event_name", "event_datetime", "fetched_at"}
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
            CREATE TABLE IF NOT EXISTS regulatory_events (
                event_type VARCHAR NOT NULL,
                source VARCHAR,
                event_name VARCHAR NOT NULL,
                event_datetime TIMESTAMP NOT NULL,
                description VARCHAR,
                url VARCHAR,
                unlock_value_usd DOUBLE,
                token_symbol VARCHAR,
                fetched_at TIMESTAMP NOT NULL,
                PRIMARY KEY (event_type, event_name, event_datetime)
            )
        """)

        inserted = 0
        for row in rows:
            result = conn.execute(
                """
                INSERT INTO regulatory_events
                (event_type, source, event_name, event_datetime, description,
                 url, unlock_value_usd, token_symbol, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (event_type, event_name, event_datetime) DO UPDATE SET
                    description = EXCLUDED.description,
                    unlock_value_usd = EXCLUDED.unlock_value_usd,
                    fetched_at = EXCLUDED.fetched_at
                """,
                (
                    row["event_type"],
                    row.get("source"),
                    row["event_name"],
                    row["event_datetime"],
                    row.get("description"),
                    row.get("url"),
                    row.get("unlock_value_usd"),
                    row.get("token_symbol"),
                    row["fetched_at"],
                ),
            )
            inserted += result.fetchone()[0]

        conn.close()
        return inserted


if __name__ == "__main__":
    collector = RegulatoryEventsCollector()
    collector.run()
