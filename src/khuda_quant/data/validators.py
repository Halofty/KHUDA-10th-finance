# fetcher에서 가져온 시세 (팀양식으로 정리됨) 를 검사 >> 결과가 [] 면 검사 통과
# 시세 검증 → 문제 목록 반환 (빈 목록이면 통과)
# - 중복, 결측, 0 이하 가격, 고가 < 저가, 오래된 데이터

import numpy as np
import pandas as pd

from .schema import COLUMNS, OHLCV, valid_price_ticker


def validate_prices(bars, expected_dates=None, start=None, end=None) -> list[str]:
    if bars.empty:
        return ["no data"]
    if not set(COLUMNS).issubset(bars.columns) or bars.columns.has_duplicates:
        return ["invalid price columns"]
    problems = []
    if not bars["ticker"].map(valid_price_ticker).all():
        problems.append("invalid ticker")
    if any(not pd.api.types.is_numeric_dtype(bars[c]) or pd.api.types.is_bool_dtype(bars[c])
           for c in OHLCV):
        return problems + ["invalid price or volume type"]
    prices = bars[list(OHLCV[:-1])]
    if bars.duplicated(["date", "ticker"]).any():
        problems.append("duplicate date/ticker")
    if bars.isna().any().any() or not np.isfinite(bars[list(OHLCV)]).all().all():
        problems.append("missing or non-finite value")
    if prices.le(0).any().any() or bars["volume"].lt(0).any():
        problems.append("invalid price or volume")
    if (bars["low"].gt(prices.min(axis=1)) | bars["high"].lt(prices.max(axis=1))).any():
        problems.append("OHLC outside low/high")
    actual = pd.DatetimeIndex(bars["date"])
    if (start is not None and (actual < start).any()) or (end is not None and (actual > end).any()):
        problems.append("dates outside requested range")
    if expected_dates is None:
        return problems
    if len(expected_dates) and actual.max() < expected_dates.max():
        problems.append("stale data: latest expected session is missing")
    missing = expected_dates.difference(actual)
    extra = actual.difference(expected_dates)
    if len(missing):
        problems.append(f"missing sessions: {missing.strftime('%Y-%m-%d').tolist()}")
    if len(extra):
        problems.append(f"unexpected sessions: {extra.strftime('%Y-%m-%d').tolist()}")
    return problems

