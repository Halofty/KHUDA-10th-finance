"""팀의 정수 주 주문 계획을 bt에서 종가 체결로 모의 실행한다."""
from decimal import Decimal

import bt
import pandas as pd

from khuda_quant.execution.order_planner import plan_orders


class ExecuteTargets(bt.Algo):
    def __init__(self, targets, fee):
        self.scheduled = {d: g.set_index("ticker").target_weight.to_dict()
                          for d, g in targets.groupby("execution_date")}
        self.fee = Decimal(str(fee))

    def __call__(self, portfolio):
        day = portfolio.now
        if day not in self.scheduled:
            return True
        weights = self.scheduled[day]
        prices = {t: Decimal(str(portfolio.universe.at[day, t])) for t in portfolio.children}
        held = {t: int(child.position) for t, child in portfolio.children.items()}
        # 부동소수점 누적 오차가 정수 주 경계에서 주문 한 주를 바꾸지 않도록 한다.
        cash = Decimal(str(portfolio.capital)).quantize(Decimal("0.00000001"))
        equity = cash + sum(held[t] * prices[t] for t in held)
        args = (str(day.date()), weights, held, prices, equity)
        sells = [row for row in plan_orders(*args, buying_power=0) if row[3] == "sell"]
        proceeds = sum(q * prices[t] * (1 - self.fee) for _, _, t, _, q, _ in sells)
        budget = (cash + proceeds) / (1 + self.fee)
        plans = plan_orders(*args, buying_power=budget)
        for _, _, ticker, side, qty, _ in plans:
            if qty:
                portfolio.children[ticker].transact(qty if side == "buy" else -qty)
        return True


def run_backtest(prices, targets, capital, fee):
    algo = ExecuteTargets(targets, fee)
    strategy = bt.Strategy("week2", [algo], children=[bt.core.Security(t, lazy_add=False) for t in prices])
    backtest = bt.Backtest(strategy, prices, initial_capital=capital, integer_positions=True,
                           commissions=lambda q, p: abs(q) * p * fee, progress_bar=False)
    bt.run(backtest)
    p = backtest.strategy
    result = pd.DataFrame(index=prices.index)
    for ticker in prices:
        result[ticker] = p[ticker].positions.reindex(prices.index).fillna(0).astype(int)
    result["cash"] = p.cash.reindex(prices.index)
    result["equity"] = p.values.reindex(prices.index)
    changes = result[list(prices)].diff().fillna(result[list(prices)])
    result["fee"] = (changes.abs() * prices).sum(axis=1) * fee
    return result.rename_axis("date")
