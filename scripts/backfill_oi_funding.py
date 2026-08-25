#!/usr/bin/env python3
"""Backfill single-instrument OI + funding history into oi_funding.

Why this exists: the 1h/1d backbone collectors (okx_oi.py) read the rubik
endpoint keyed by *base ccy*, which returns OI AGGREGATED across every contract
of that currency, so their rows land under '{BASE}-AGG-SWAP'. The true
single-contract series (BTC-USDT-SWAP) therefore only exists in the rt15 layer,
i.e. from whenever the collector first ran. This script fills the real history.

Sources (public, no auth, reachable only via the mihomo proxy):
  - /api/v5/rubik/stat/contracts/open-interest-history?instId=...&period=...
      → [ts, oi_contracts, oi_ccy, oi_usd]; limit hard-caps at 100 and `begin`
        is ignored, so we page backwards with `end`.
        Verified depth: 1D ~600d, 1H ~60d.
  - /api/v5/public/funding-rate-history?instId=...
      → 8h settlements, pages backwards with `after`. Verified depth ~3 months.
        Sparser than the OI grid, so it is forward-filled onto each OI ts
        (same convention as OkxOiHistoryCollector.funding_at).

Idempotent: DELETE+INSERT per (inst_id, ts, granularity), so re-runs refresh
rather than duplicate. Writes only rows whose granularity+inst_id this script
owns; the rt15 layer is never touched.
"""
import argparse
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.dbpath import research_db_path  # noqa: E402
from collectors.timeutil import utcnow  # noqa: E402

OKX_BASE = "https://www.okx.com"
OI_HIST = "/api/v5/rubik/stat/contracts/open-interest-history"
FUNDING_HIST = "/api/v5/public/funding-rate-history"

PAGE_LIMIT = 100  # OKX hard cap regardless of what we ask for
PACE_S = 0.35  # stay well inside the 5 req/s public budget

# period param → oi_funding.granularity
PERIODS = {"1H": "1h", "1D": "1d"}


def _ms_to_naive_utc(ms: int) -> datetime:
    """OKX millisecond epoch → UTC-naive datetime (project-wide convention)."""
    return datetime.fromtimestamp(int(ms) / 1000, UTC).replace(tzinfo=None)


def _get(client: httpx.Client, path: str, params: dict, attempts: int = 6) -> dict | None:
    """GET with retry on 429 / non-zero OKX code. None if all attempts fail."""
    for i in range(attempts):
        try:
            resp = client.get(f"{OKX_BASE}{path}", params=params)
        except httpx.HTTPError as exc:
            print(f"    transport error: {exc!r}")
            time.sleep(2 * (i + 1))
            continue
        if resp.status_code == 429:
            time.sleep(int(resp.headers.get("Retry-After", 2 * (i + 1))))
            continue
        if resp.status_code != 200:
            print(f"    HTTP {resp.status_code}")
            time.sleep(2 * (i + 1))
            continue
        data = resp.json()
        if data.get("code") != "0":
            print(f"    OKX code={data.get('code')} msg={data.get('msg')}")
            time.sleep(2 * (i + 1))
            continue
        return data
    return None


def fetch_oi_history(client, inst_id: str, period: str, max_pages: int) -> dict[int, dict]:
    """Page backwards through OI history. Returns {ts_ms: {oi_ccy, oi_usd}}."""
    out: dict[int, dict] = {}
    end: int | None = None
    oldest: int | None = None

    for page in range(max_pages):
        params = {"instId": inst_id, "period": period, "limit": str(PAGE_LIMIT)}
        if end is not None:
            params["end"] = str(end)

        data = _get(client, OI_HIST, params)
        if data is None:
            print(f"    OI {period}: request failed at page {page}, stopping")
            break

        rows = data.get("data", [])
        if not rows:
            break  # genuine end of history

        for r in rows:
            # [ts, oi_contracts, oi_ccy, oi_usd]
            ts_ms = int(r[0])
            out[ts_ms] = {
                "oi_ccy": float(r[2]) if r[2] else None,
                "oi_usd": float(r[3]) if r[3] else None,
            }

        page_oldest = min(int(r[0]) for r in rows)
        if oldest is not None and page_oldest >= oldest:
            break  # no backward progress — pagination floor
        oldest = page_oldest
        end = page_oldest
        time.sleep(PACE_S)

    return out


def fetch_funding_history(client, inst_id: str, max_pages: int) -> list[tuple[int, float]]:
    """Page backwards through funding settlements. Returns sorted [(ts_ms, rate)]."""
    points: dict[int, float] = {}
    after: int | None = None
    oldest: int | None = None

    for page in range(max_pages):
        params = {"instId": inst_id, "limit": str(PAGE_LIMIT)}
        if after is not None:
            params["after"] = str(after)

        data = _get(client, FUNDING_HIST, params)
        if data is None:
            print(f"    funding: request failed at page {page}, stopping")
            break

        rows = data.get("data", [])
        if not rows:
            break

        for x in rows:
            if x.get("fundingRate"):
                points[int(x["fundingTime"])] = float(x["fundingRate"])

        page_oldest = min(int(x["fundingTime"]) for x in rows)
        if oldest is not None and page_oldest >= oldest:
            break
        oldest = page_oldest
        after = page_oldest
        time.sleep(PACE_S)

    return sorted(points.items())


def _funding_at(points: list[tuple[int, float]], ts_ms: int) -> float | None:
    """Most recent settlement at or before ts_ms (forward-fill)."""
    import bisect

    idx = bisect.bisect_right(points, (ts_ms, float("inf"))) - 1
    return points[idx][1] if idx >= 0 else None


def upsert(conn, rows: list[dict]) -> int:
    """DELETE+INSERT per key so re-runs refresh instead of duplicating."""
    n = 0
    for r in rows:
        conn.execute(
            "DELETE FROM oi_funding WHERE inst_id=? AND ts=? AND granularity=?",
            [r["inst_id"], r["ts"], r["granularity"]],
        )
        # funding_source='okx' where a rate was found: it is forward-filled from
        # /api/v5/public/funding-rate-history, i.e. the authoritative 8h
        # settlement. NULL rate -> NULL source (no provenance to claim).
        conn.execute(
            """
            INSERT INTO oi_funding
            (inst_id, ts, granularity, oi_ccy, oi_usd, funding_rate,
             funding_source, mark_price, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [r["inst_id"], r["ts"], r["granularity"], r["oi_ccy"], r["oi_usd"],
             r["funding_rate"], "okx" if r["funding_rate"] is not None else None,
             r["mark_price"], r["fetched_at"]],
        )
        n += 1
    return n


def backfill(inst_ids: list[str], periods: list[str], max_pages: int,
             dry_run: bool) -> None:
    fetched_at = utcnow()
    plan: list[dict] = []

    with httpx.Client(timeout=30, trust_env=True) as client:  # OKX needs mihomo
        for inst_id in inst_ids:
            print(f"\n{inst_id}")
            funding = fetch_funding_history(client, inst_id, max_pages)
            if funding:
                print(f"  funding: {len(funding)} settlements, "
                      f"{_ms_to_naive_utc(funding[0][0])} → {_ms_to_naive_utc(funding[-1][0])}")
            else:
                print("  funding: none (OI rows will carry funding_rate=NULL)")

            for period in periods:
                gran = PERIODS[period]
                oi = fetch_oi_history(client, inst_id, period, max_pages)
                if not oi:
                    print(f"  {gran}: no OI rows returned")
                    continue

                rows = [
                    {
                        "inst_id": inst_id,
                        "ts": _ms_to_naive_utc(ts_ms),
                        "granularity": gran,
                        "oi_ccy": v["oi_ccy"],
                        "oi_usd": v["oi_usd"],
                        # Forward-filled from 8h settlements; NULL before the
                        # funding window starts rather than guessed.
                        "funding_rate": _funding_at(funding, ts_ms),
                        "mark_price": None,  # not exposed by history endpoints
                        "fetched_at": fetched_at,
                    }
                    for ts_ms, v in sorted(oi.items())
                ]
                covered = sum(1 for r in rows if r["funding_rate"] is not None)
                print(f"  {gran}: {len(rows)} rows, {rows[0]['ts']} → {rows[-1]['ts']}, "
                      f"funding on {covered}/{len(rows)}")
                plan.extend(rows)

    if not plan:
        print("\nNothing fetched — aborting without touching the DB.")
        return

    if dry_run:
        print(f"\n[dry-run] would upsert {len(plan)} rows; DB untouched.")
        return

    conn = duckdb.connect(str(research_db_path()))
    try:
        written = upsert(conn, plan)
    finally:
        conn.close()
    print(f"\nUpserted {written} rows into oi_funding.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--inst", action="append", dest="insts",
                    help="instrument id (repeatable); default BTC-USDT-SWAP")
    ap.add_argument("--period", action="append", dest="periods",
                    choices=sorted(PERIODS), help="repeatable; default both 1H and 1D")
    ap.add_argument("--max-pages", type=int, default=40,
                    help="pagination cap per series (default 40 = up to 4000 points)")
    ap.add_argument("--dry-run", action="store_true",
                    help="fetch and report coverage without writing")
    args = ap.parse_args()

    backfill(
        inst_ids=args.insts or ["BTC-USDT-SWAP"],
        periods=args.periods or ["1H", "1D"],
        max_pages=args.max_pages,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
