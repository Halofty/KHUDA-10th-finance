"""일별 종가 평가액과 거래금액에서 기간 성과를 계산한다."""
import pandas as pd


def summarize(daily, prices, capital):
    shares = daily[list(prices)]
    amounts = (shares.diff().fillna(shares).abs() * prices).sum(axis=1)
    equity = daily.equity
    prior = equity.shift().fillna(capital)
    return pd.Series({
        "final_equity_krw": equity.iloc[-1],
        "return": equity.iloc[-1] / capital - 1,
        "benchmark_return": daily.benchmark_close.iloc[-1] / daily.benchmark_close.iloc[0] - 1,
        "max_drawdown": (equity / equity.cummax().clip(lower=capital) - 1).min(),
        "daily_volatility": (equity / prior - 1).std(ddof=1),
        "gross_turnover": (amounts / prior).sum(),
        "fees_krw": daily.fee.sum(),
        "fees_fraction_of_capital": daily.fee.sum() / capital,
    }, name="value")
