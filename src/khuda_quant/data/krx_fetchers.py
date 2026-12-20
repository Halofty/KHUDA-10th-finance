"""pykrx로 ETF NAV·거래대금·구성종목과 지수를 수집하고, 팀 기준으로 후보를 검증한다."""

from datetime import date

import numpy as np
import pandas as pd


MEGACAPS = ("005930", "000660")


class KrxFetcher:
    def __init__(self, api=None):
        if api is None:
            from pykrx import stock
            api = stock
        self.api = api

    def etf_daily(self, ticker, start, end):
        bars = self.api.get_etf_ohlcv_by_date(_date(start), _date(end), ticker)
        return _daily(bars, {"NAV": "nav", "거래대금": "traded_value"}, start, end)

    def index_daily(self, ticker, start, end):
        bars = self.api.get_index_ohlcv_by_date(_date(start), _date(end), ticker)
        return _daily(bars, {"종가": "close"}, start, end)

    def etf_pdf(self, ticker, as_of):
        pdf = _fields(self.api.get_etf_portfolio_deposit_file(ticker, _date(as_of)), {"비중": "weight_pct"})
        # 숫자로 받은 종목코드의 선행 0을 복원한다. 기타 자산 표기는 그대로 둔다.
        codes = pdf.index.astype("string").str.strip()
        if codes.isna().any() or (codes == "").any():
            raise ValueError("ETF 구성 종목코드에 빈 값이 있습니다.")
        pdf.index = pd.Index([c.zfill(6) if c.isascii() and c.isdigit() else c for c in codes],
                             name=pdf.index.name)
        if pdf.index.has_duplicates:
            raise ValueError("표준화한 ETF 구성 종목코드가 중복됩니다.")
        return pdf


def _date(value):
    return date.fromisoformat(value).strftime("%Y%m%d")


def _fields(frame, columns):
    if frame.empty or not columns.keys() <= set(frame.columns):
        raise ValueError("KRX 응답이 비어 있거나 필수 열이 없습니다. 조회 조건과 인증 상태를 확인하세요.")
    if frame.index.has_duplicates:
        raise ValueError("KRX 응답에 중복 행이 있습니다.")
    result = frame[list(columns)].rename(columns=columns).apply(pd.to_numeric, errors="raise")
    if not np.isfinite(result.to_numpy(dtype=float)).all():
        raise ValueError("KRX 응답의 숫자에 결측 또는 무한대가 있습니다.")
    return result


def _daily(frame, columns, start, end):
    result = _fields(frame, columns)
    result.index = pd.DatetimeIndex(pd.to_datetime(result.index, errors="raise")).normalize()
    if (result.index.has_duplicates or result.index.hasnans or
        not result.index.to_series().between(pd.Timestamp(start), pd.Timestamp(end)).all() or
        (result < 0).any().any()):
        raise ValueError("일별 데이터의 날짜 또는 값이 유효하지 않습니다.")
    return result.sort_index().rename_axis("date")


def megacap_weight(pdf):
    """PDF 비중(%)에서 두 종목을 합산하고 0~1 단위로 반환한다."""
    total = pdf.loc[pdf.index.isin(MEGACAPS), "weight_pct"].sum()
    if not 0 <= total <= 100:
        raise ValueError("메가캡 비중 합은 0~100%여야 합니다.")
    return total / 100


def turnover_sessions(sessions, as_of):
    """C9. 후보 선정에 신호 기준일 이후의 거래대금이 섞이지 않게 한다."""
    expected = pd.DatetimeIndex(pd.to_datetime(sessions))
    if expected.empty or expected.hasnans or expected.has_duplicates:
        raise ValueError("중복 없는 예상 거래일 목록이 필요합니다.")
    cutoff = pd.Timestamp(as_of)
    if pd.isna(cutoff):
        raise ValueError("거래대금 검증에 신호 기준일이 필요합니다.")
    future = expected[expected > cutoff]
    if not future.empty:
        dates = ", ".join(future.sort_values().strftime("%Y-%m-%d"))
        raise ValueError(f"신호 기준일 {cutoff:%Y-%m-%d} 이후의 거래일이 포함됐습니다: {dates}")
    return expected


def verify_turnover(daily, sessions, minimum_won, statistic, as_of):
    """팀이 정한 거래일·집계 방식·하한을 받아 거래대금을 검증한다."""
    expected = turnover_sessions(sessions, as_of)
    traded = daily["traded_value"].reindex(expected)
    if traded.isna().any():
        raise ValueError("거래대금이 빠진 거래일이 있습니다.")
    if statistic not in {"mean", "median", "min"} or not np.isfinite(minimum_won) or minimum_won < 0:
        raise ValueError("집계 방식 또는 거래대금 하한이 올바르지 않습니다.")
    amount = float(traded.agg(statistic))
    return amount, amount >= minimum_won


def read_vkospi(path, start, end):
    """KRX에서 내려받아 date,close 열로 정리한 VKOSPI 이력을 읽는다."""
    rows = pd.read_csv(path, dtype={"date": str}).set_index("date")
    result = _daily(rows, {"close": "close"}, start, end)
    if result["close"].le(0).any():
        raise ValueError("VKOSPI 값은 양수여야 합니다.")
    return result
