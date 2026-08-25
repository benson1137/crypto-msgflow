"""Entrypoint for the OKX 1d price collector (see okx_price.py).

Long history (~2460 bars, back to 2019-11-27) — the multi-cycle price base for
detrending long-window OI percentiles and for verdicts older than the 1H buffer.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from collectors.okx_price import OkxPriceDailyCollector


def main():
    OkxPriceDailyCollector().run()


if __name__ == "__main__":
    main()
