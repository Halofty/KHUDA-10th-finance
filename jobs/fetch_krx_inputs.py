"""승인된 후보 ETF와 벤치마크 입력을 읽어 전략팀용 CSV를 만든다."""

import argparse
from pathlib import Path

import pandas as pd

from khuda_quant.data.krx_fetchers import (
    KrxFetcher, megacap_weight, read_vkospi, turnover_sessions, verify_turnover,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("start", "end", "as-of", "kospi200-code"):
        parser.add_argument(f"--{name}", required=True)
    for name in ("etfs", "sessions", "vkospi-csv", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--minimum-won", required=True, type=float)
    parser.add_argument("--statistic", required=True, choices=("mean", "median", "min"))
    args = parser.parse_args()

    tickers = pd.read_csv(args.etfs, dtype={"ticker": str})["ticker"]
    if tickers.empty or tickers.duplicated().any() or not tickers.str.fullmatch(r"[A-Z0-9]{6}", na=False).all():
        parser.error("후보 파일에는 중복이나 누락 없이 6자리 ticker가 필요합니다.")
    # C9. 기준일을 넘긴 거래일이 있으면 KRX에 접속하거나 파일을 쓰기 전에 중단한다.
    try:
        sessions = turnover_sessions(pd.read_csv(args.sessions, dtype={"date": str})["date"], args.as_of)
    except (ValueError, KeyError) as error:
        parser.error(str(error))
    fetcher = KrxFetcher()
    tables = {
        "kospi200.csv": fetcher.index_daily(args.kospi200_code, args.start, args.end),
        "vkospi.csv": read_vkospi(args.vkospi_csv, args.start, args.end),
    }
    records = []
    for ticker in tickers:
        daily = fetcher.etf_daily(ticker, args.start, args.end)
        pdf = fetcher.etf_pdf(ticker, args.as_of)
        amount, passed = verify_turnover(daily, sessions, args.minimum_won, args.statistic, as_of=args.as_of)
        records.append((ticker, args.as_of, amount, passed, megacap_weight(pdf)))
        tables[f"{ticker}_daily.csv"] = daily
        tables[f"{ticker}_pdf.csv"] = pdf.rename_axis("ticker")
    args.output.mkdir(parents=True, exist_ok=True)
    for filename, table in tables.items():
        table.to_csv(args.output / filename)
    pd.DataFrame(records, columns=["ticker", "as_of", "traded_value", "passes", "megacap_weight"]).to_csv(
        args.output / "candidates.csv", index=False,
    )


if __name__ == "__main__":
    main()
