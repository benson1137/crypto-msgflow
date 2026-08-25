#!/usr/bin/env python3
"""One-time deep backfill of the 1H price_candles layer.

WHY THIS EXISTS
    OkxPriceCollector keeps LOOKBACK_DAYS=45 / MAX_PAGES=20 because it runs
    twice daily and only needs enough rope to self-heal a cron outage. That cap
    is what limited bar='1H' to ~2000 bars (2026-06-02 onward) -- NOT an OKX
    limit. Measured 2026-08-25: history-candles at bar=1H paginates past 500
    pages / 50k bars for both BTC-USDT-SWAP and ETH-USDT-SWAP without hitting a
    floor (reached 2020-12-11 and was still walking backward).

    Raising the cron collector's own lookback instead would make every run
    re-page the entire history twice a day, insert ~50k rows, and discard all of
    them as PK duplicates. So depth is a one-time job and cadence stays cheap.

DEPTH CHOICE
    Default 968 days aligns 1H price with the oldest OI history in this DB
    (oi_funding 1d BTC-USDT-SWAP starts 2023-12-31). That is the only defensible
    boundary here: past it there is no OI to pair a price with.

IDEMPOTENT
    Reuses OkxPriceCollector.upsert, whose INSERT swallows duplicate
    (inst_id, ts, bar). Re-runs add only missing bars. The 1D layer is untouched
    -- price_candles PK is (inst_id, ts, bar), so bar='1H' and bar='1D' at the
    same ts coexist.

    Does NOT write collector_runs: this is not a cron collector, and inventing a
    collector name there would show up as permanently stale in the health tests.

Usage:
    env -u ALL_PROXY -u all_proxy .venv/bin/python3 \
        scripts/backfill_price_1h.py --dry-run
    flock -x -w 600 /tmp/msgflow-collectors.lock env -u ALL_PROXY -u all_proxy \
        .venv/bin/python3 scripts/backfill_price_1h.py
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from collectors.dbpath import research_db_path  # noqa: E402
from collectors.okx_price import OkxPriceCollector  # noqa: E402

BAR = "1H"


def coverage(inst_ids: list[str]) -> dict[str, tuple[int, str, str]]:
    conn = duckdb.connect(research_db_path(), read_only=True)
    try:
        rows = conn.execute(
            "SELECT inst_id, COUNT(*), MIN(ts), MAX(ts) FROM price_candles "
            "WHERE bar=? AND inst_id IN ? GROUP BY 1 ORDER BY 1",
            [BAR, inst_ids],
        ).fetchall()
    finally:
        conn.close()
    return {r[0]: (r[1], str(r[2]), str(r[3])) for r in rows}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=968,
                    help="how far back to reach (default 968 = oi_funding 1d start)")
    ap.add_argument("--inst", action="append", dest="insts",
                    help="instrument id (repeatable); default = configured pair")
    ap.add_argument("--dry-run", action="store_true",
                    help="fetch and report span without writing")
    args = ap.parse_args()

    c = OkxPriceCollector()
    if args.insts:
        c.instruments = args.insts
    # instance attrs shadow the class caps the cron collector needs to keep
    c.LOOKBACK_DAYS = args.days
    c.MAX_PAGES = math.ceil(args.days * 24 / 100) + 2

    print(f"target {args.days}d back, max {c.MAX_PAGES} pages/inst, "
          f"instruments={c.instruments}")

    before = coverage(c.instruments)
    for inst in c.instruments:
        n, lo, hi = before.get(inst, (0, "-", "-"))
        print(f"  before  {inst:16s} {n:6d} bars  {lo} -> {hi}")

    rows = c.fetch()
    c.validate(rows)
    print(f"fetched {len(rows)} bars")
    if not rows:
        print("nothing fetched -- DB untouched")
        return 1

    if args.dry_run:
        for inst in c.instruments:
            ts = sorted(r["ts"] for r in rows if r["inst_id"] == inst)
            if ts:
                print(f"  [dry-run] {inst:16s} {len(ts):6d} bars  {ts[0]} -> {ts[-1]}")
        print("[dry-run] DB untouched")
        return 0

    written = c.upsert(rows)
    print(f"inserted {written} new bars ({len(rows) - written} already present)")

    for inst in c.instruments:
        n, lo, hi = coverage(c.instruments).get(inst, (0, "-", "-"))
        print(f"  after   {inst:16s} {n:6d} bars  {lo} -> {hi}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
