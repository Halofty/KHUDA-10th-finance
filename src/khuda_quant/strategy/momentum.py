"""연구용 첫 전략. 지난 20거래일 수익률 상위 두 ETF에 각각 40% 배분."""
from numbers import Integral, Real

import pandas as pd

from .core import TARGET_COLUMNS
from .universe import snapshot
from khuda_quant.market_day import next_trading_day


def generate_targets(prices, sessions, *, candidates=None, lookback=20, top_n=2, invested=0.8):
    # bool은 int의 하위 타입이므로 숫자 검사와 별도로 거부한다.
    for field, value in (("lookback", lookback), ("top_n", top_n)):
        if isinstance(value, bool) or not isinstance(value, Integral) or value < 1:
            raise ValueError(f"{field}은 양의 정수여야 합니다")
    if top_n > len(prices.columns):
        raise ValueError("top_n이 종목 수보다 큽니다")
    if isinstance(invested, bool) or not isinstance(invested, Real) or not 0 < invested <= 1:
        raise ValueError("invested는 0 초과 1 이하의 숫자여야 합니다")
    # 기존 0.8 등은 그대로 두고, 서로 다른 투자 비율이 같은 버전명으로 반올림되지 않게 한다.
    ratio = str(invested).removesuffix(".0")
    version = f"momentum-{lookback}-{top_n}-{ratio}-v1"
    rows = []
    for execution in sessions:
        monday = execution - pd.Timedelta(days=execution.weekday())
        if execution.date() != next_trading_day((monday - pd.Timedelta(days=1)).date()):
            continue
        history = prices.loc[prices.index < monday]
        if len(history) <= lookback:
            raise ValueError(f"{execution.date()}: 과거 {lookback + 1}개 종가 필요")
        scores = history.iloc[-1] / history.iloc[-1-lookback] - 1
        if candidates is not None:
            eligible = snapshot(candidates, history.index[-1], scores.index).passes
            scores = scores[eligible]
            if len(scores) < top_n:
                raise ValueError("거래대금 기준을 통과한 종목이 부족합니다")
        winners = scores.sort_index().nlargest(top_n).index
        for ticker in prices:
            weight = invested / top_n if ticker in winners else 0
            rows.append((history.index[-1], execution, ticker, weight, version))
    return pd.DataFrame(rows, columns=TARGET_COLUMNS)
