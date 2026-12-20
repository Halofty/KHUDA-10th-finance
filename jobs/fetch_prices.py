# 시세 수집 실행 [연구·초기] — 사람이 필요할 때 실행
# - 수집(data/fetchers.py) → 검증(data/validators.py) → data/market/에 Parquet 저장(data/storage.py)
# - 처음 시작할 때, 백테스트 전에 실행. 운용 중 갱신은 rebalance.py가 같은 모듈로 직접 한다

import argparse
from pathlib import Path

import pandas as pd

from khuda_quant.data.fetchers import FdrFetcher, valid_price_ticker
from khuda_quant.data.storage import save_prices
from khuda_quant.data.validators import validate_prices
from khuda_quant.market_day import is_trading_day


def main():
    parser = argparse.ArgumentParser(description="Fetch and validate Korean daily bars")
    parser.add_argument("tickers", nargs="+", help="Six-character KRX codes")
    parser.add_argument("--start", required=True, help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end", required=True, help="End date (YYYY-MM-DD)")
    parser.add_argument("--sessions", type=Path, help="Optional CSV with expected trading dates")
    parser.add_argument("--output", type=Path, default=Path("data/market"))
    args = parser.parse_args()
    if any(not valid_price_ticker(t) for t in args.tickers):
        parser.error("종목코드는 숫자와 영문 대문자로 된 6자리 문자열이어야 합니다.")
    start, end = args.start, args.end
    start_date, end_date = pd.to_datetime([start, end], format="%Y-%m-%d")
    if start_date > end_date or [start, end] != [d.strftime("%Y-%m-%d") for d in (start_date, end_date)]:
        parser.error("조회 범위를 YYYY-MM-DD 형식으로 입력하세요.")
    # 거래일 CSV를 생략해도 누락된 일봉은 저장하지 않는다.
    if args.sessions is not None:
        try:
            values = pd.read_csv(args.sessions, dtype={"date": str})["date"]
            sessions = pd.DatetimeIndex(pd.to_datetime(values, format="%Y-%m-%d"))
        except (KeyError, OSError, ValueError) as error:
            parser.error(f"거래일 CSV를 확인하세요. {error}")
    else:
        days = pd.date_range(start_date, end_date)
        try:
            sessions = pd.DatetimeIndex([d for d in days if is_trading_day(d.date())])
        except LookupError:
            parser.error("휴장일 파일 지원 범위 밖입니다. 해당 기간의 거래일 CSV를 --sessions로 지정하세요.")
    if sessions.empty or sessions.hasnans or sessions.has_duplicates:
        parser.error("거래일 목록에는 유효한 날짜가 중복 없이 있어야 합니다.")
    fetcher = FdrFetcher()
    results = {}
    for ticker in dict.fromkeys(args.tickers):
        result = fetcher.fetch(ticker, start, end)
        if problems := validate_prices(result.data, sessions, start_date, end_date):
            parser.exit(1, f"{ticker}: {'; '.join(problems)}\n")
        results[ticker] = result
    for ticker, result in results.items():
        print(save_prices(result, args.output, f"{ticker}_{start}_{end}.parquet"))


if __name__ == "__main__":
    main()

