#!/usr/bin/env python3
"""Backfill oi_funding.funding_rate on the 1d layer from Coinalyze.

WHY THIS EXISTS
    OKX /api/v5/public/funding-rate-history only serves ~3 months. The 1d
    backbone reaches back 968 days (BTC-USDT-SWAP) / 218 days (the -AGG-SWAP
    rows), so most of that span had funding_rate IS NULL while oi_usd was
    populated. Funding percentiles computed off a 33-92 day sample are
    statistically meaningless, which is what this fixes.

SOURCE CHOICE (measured, not assumed)
    Coinalyze funding-rate-history retention shrinks as granularity rises:
        daily   -> 2024-01-01  (960 pts)   REJECTED
        4hour   -> 2025-09-25  (327 16:00 pts)  USED
        1hour   -> 2026-06-02  (no gain over OKX official)
    The 1d grid stores ts at 16:00 UTC (OKX splits days on UTC+8), so the
    Coinalyze *daily* bucket (00:00 UTC) is misaligned: median abs error
    2.7e-05 against funding amplitude of only +-1e-04, i.e. ~27% relative
    error, max error 1.3e-04 exceeding the entire value range. Filling from it
    would corrupt percentiles worse than leaving NULL.
    The 4hour bucket whose t == 16:00 UTC lands exactly on an 8h settlement
    instant; its `o` (open) matches OKX official to a median abs error of
    1.8e-07 over 85 overlapping days. That is the series used here.

    Coinalyze returns PERCENT (0.01 == 0.0001 as a decimal rate); we divide
    by 100 to match the OKX decimal convention in this column.

SCOPE / WHAT STAYS NULL
    BTC-USDT-SWAP before 2025-09-25 (~634 days) is unreachable from any source
    we have and is deliberately left NULL. Do not compute funding percentiles
    across that boundary. Both -AGG-SWAP series reach full coverage.

    The 4hour window is rolling (~11 months), so it narrows over time.

Only touches rows where funding_rate IS NULL. Never overwrites OKX official
values, never touches oi_usd/oi_ccy. Writes funding_source='coinalyze_4h'.

Usage:
    .venv/bin/python3 scripts/backfill_funding_coinalyze.py --dry-run
    flock -x -w 300 /tmp/msgflow-collectors.lock \
        .venv/bin/python3 scripts/backfill_funding_coinalyze.py
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import httpx
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from collectors.dbpath import research_db_path  # noqa: E402

API = "https://api.coinalyze.net/v1/funding-rate-history"
SOURCE = "coinalyze_4h"
GRAN = "1d"
SETTLE_HOUR = 16  # the 1d grid's ts hour, an 8h settlement instant in UTC

# db inst_id -> Coinalyze symbol. '.3' is OKX. The -AGG-SWAP rows carry
# aggregated OI but single-inst funding (see okx_oi.py SCOPE WARNING), so the
# single-contract symbol is the right funding source for them too.
INSTRUMENTS = {
    "BTC-USDT-SWAP": "BTCUSDT_PERP.3",
    "BTC-AGG-SWAP": "BTCUSDT_PERP.3",
    "ETH-USDT-SWAP": "ETHUSDT_PERP.3",
    "ETH-AGG-SWAP": "ETHUSDT_PERP.3",
}

# Coinalyze is reachable directly; ALL_PROXY (socks5) in the shell env breaks
# httpx, so trust_env=False rather than inheriting it.
HTTP_KW = {"timeout": 40.0, "trust_env": False}


def fetch_settlements(client: httpx.Client, symbol: str) -> dict[datetime, float]:
    """4hour buckets at 16:00 UTC -> decimal funding rate, keyed by UTC-naive ts."""
    r = client.get(API, params={
        "symbols": symbol, "interval": "4hour",
        "from": 1_700_000_000, "to": int(time.time()),
    })
    r.raise_for_status()
    payload = r.json()
    if not payload or not payload[0].get("history"):
        return {}
    out = {}
    for pt in payload[0]["history"]:
        ts = datetime.fromtimestamp(pt["t"], UTC).replace(tzinfo=None)
        if ts.hour == SETTLE_HOUR and pt.get("o") is not None:
            out[ts] = pt["o"] / 100.0  # percent -> decimal
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would change, write nothing")
    args = ap.parse_args()

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    key = os.environ.get("COINALYZE_API_KEY")
    if not key:
        print("COINALYZE_API_KEY not set", file=sys.stderr)
        return 1

    conn = duckdb.connect(research_db_path(), read_only=args.dry_run)
    total_filled = total_unreachable = 0

    with httpx.Client(headers={"api_key": key}, **HTTP_KW) as client:
        for inst_id, symbol in INSTRUMENTS.items():
            settlements = fetch_settlements(client, symbol)
            if not settlements:
                print(f"{inst_id}: no Coinalyze data for {symbol}, skip")
                continue

            gaps = [r[0] for r in conn.execute(
                "SELECT ts FROM oi_funding WHERE inst_id=? AND granularity=? "
                "AND funding_rate IS NULL ORDER BY ts", [inst_id, GRAN]).fetchall()]
            fillable = [(ts, settlements[ts]) for ts in gaps if ts in settlements]
            unreachable = len(gaps) - len(fillable)

            if fillable and not args.dry_run:
                fetched_at = datetime.now(UTC).replace(tzinfo=None)
                conn.executemany(
                    "UPDATE oi_funding SET funding_rate=?, funding_source=?, "
                    "fetched_at=? WHERE inst_id=? AND ts=? AND granularity=? "
                    "AND funding_rate IS NULL",
                    [[rate, SOURCE, fetched_at, inst_id, ts, GRAN]
                     for ts, rate in fillable])

            span = (f" {fillable[0][0].date()}->{fillable[-1][0].date()}"
                    if fillable else "")
            print(f"{inst_id:16s} gaps={len(gaps):4d} "
                  f"{'would fill' if args.dry_run else 'filled'}={len(fillable):4d}"
                  f" still_null={unreachable:4d}{span}")
            total_filled += len(fillable)
            total_unreachable += unreachable
            time.sleep(0.5)  # be polite to the API

    print(f"\n{'would fill' if args.dry_run else 'filled'} {total_filled} rows; "
          f"{total_unreachable} remain NULL (no source reaches them)")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
