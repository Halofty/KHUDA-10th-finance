"""연구용 첫 전략. 지난 20거래일 수익률 상위 두 ETF에 각각 40% 배분."""
import pandas as pd

from .core import TARGET_COLUMNS
from .universe import snapshot
from khuda_quant.market_day import next_trading_day


def generate_targets(prices, sessions, *, candidates=None, lookback=20, top_n=2, invested=0.8):
    if lookback < 1 or not 1 <= top_n <= len(prices.columns) or not 0 < invested <= 1:
        raise ValueError("lookback, top_n 또는 invested 범위 오류")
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
