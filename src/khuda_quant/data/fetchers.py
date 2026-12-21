# 주가 가져오고, 우리 팀 표 양식으로 바꾸어줌
# 시세 수집 (FinanceDataReader)
# - OpenBB식 TET: transform_query → extract_data → transform_data
# - FdrFetcher, 결과는 FetchResult(data, provider, warnings)
# - 결과는 data/schema.py의 표준 컬럼으로 변환

#준비물!
from dataclasses import dataclass   #데이터담는 클래스.. FetchResult 만들 때 사용

import FinanceDataReader as fdr   #주가데이터가져오는 라이브러리
import pandas as pd

from .schema import COLUMNS, OHLCV, valid_price_ticker      #schema.py에서 열 이름과 시세 열 5개

PROVIDER = "FinanceDataReader"


@dataclass(frozen=True)           #아래적힌 항목들.. 받아 객체 만듦
class FetchResult:
    data: pd.DataFrame
    provider: str
    warnings: tuple[str, ...]
    raw: pd.DataFrame


class FdrFetcher:                     #시세수집에 필요한 함수들 모아놓은 클래스
    @staticmethod
    def etf_listing() -> pd.DataFrame:
        listing = fdr.StockListing("ETF/KR")
        return listing.loc[:, ["Symbol", "Name"]].rename(columns={"Symbol": "ticker", "Name": "name"})

    def fetch(self, ticker: str, start: str, end: str) -> FetchResult:
        query = self.transform_query(ticker, start, end)      #조회조건정리, query에 담기
        raw = self.extract_data(query)               #정리된 조건으로 시세 가져와 raw에
        return self.transform_data(raw, query[0])      #원본시세, 종목코드 넘겨 표준화한 결과 돌려줌

    @staticmethod            #조회할 종목과 날짜 정리 (오류있는가?)
    def transform_query(ticker, start, end):
        if isinstance(ticker, str):
            ticker = ticker.strip()
        if not valid_price_ticker(ticker):  # 길이 6, ASCII 숫자 또는 영문 대문자여야 함
            raise ValueError("ticker는 숫자와 영문 대문자로 된 6자리 문자열이어야 합니다.")
        dates = pd.to_datetime([start, end], format="%Y-%m-%d")  
        if dates.hasnans or dates[0] > dates[1]:    #날짜맞는지..
            raise ValueError("invalid date range")
        return ticker, *dates.strftime("%Y-%m-%d")

    @staticmethod
    def kospi_listing() -> list[str]:
        # 코스피 상장 주식 전체의 종목코드 (보통주·우선주 포함, ETF는 들어 있지 않다)
        return fdr.StockListing("KOSPI")["Code"].astype(str).tolist()

    @staticmethod                  #실제 시세 가져옴
    def extract_data(query):
        return fdr.DataReader(*query)

    @staticmethod               #가져온표>팀양식으로
    def transform_data(raw, ticker):
        if raw.empty:
            return FetchResult(pd.DataFrame(columns=COLUMNS), PROVIDER, ("no data",), raw)
        bars = raw.rename(columns=str.lower).loc[:, list(OHLCV)].copy()
        for name in OHLCV:
            bars[name] = pd.to_numeric(bars[name], errors="coerce")
        # 8자리 숫자를 나노초로 해석해 1970년이 되는 것을 막는다.
        if pd.api.types.is_numeric_dtype(raw.index.dtype):
            dates = raw.index.astype(str)
            if not dates.str.fullmatch(r"[0-9]{8}").all():
                raise ValueError("숫자 시세 날짜는 YYYYMMDD 형식이어야 합니다.")
            dates = pd.to_datetime(dates, format="%Y%m%d")
        else:
            dates = pd.to_datetime(raw.index, errors="raise")
        bars.insert(0, "date", dates.date)
        bars = bars.reset_index(drop=True).assign(ticker=ticker, source=PROVIDER)
        return FetchResult(bars.loc[:, list(COLUMNS)], PROVIDER, (), raw)
