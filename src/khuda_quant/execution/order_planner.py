# 목표 비중 → 정수 주 주문 계획 (내림)
# - 목표에 없는 보유 종목: 미정 (비중 0과 누락의 의미, docs/planning.md). 임시안은 비중 0으로 보고 매도
# - 매도 먼저, 매수는 주문 가능 금액 × (1 - 버퍼) 안에서
# - 지정가는 호가 단위에 맞춘다. 계획은 run_id로 묶어 주문 전에 store에 먼저 기록
# - 매도 체결 후 매수 재계산은 같은 run_id의 매수 행 수량을 갱신한다 (새 행을 넣지 않음)

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from uuid import uuid4

from khuda_quant.store.db import transaction


def _decimal(value):
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("금액과 비중은 유한한 음이 아닌 값이어야 합니다.")
    return number


def plan_orders(run_id, weights, holdings, prices, equity, buying_power, *,
                buffer=0, limit_prices=None, tick_sizes=None, sellable=None,
                current_prices=None):
    """종목별 입력에서 매도 계획과 예산 내 매수 계획을 만든다."""
    prices = prices if current_prices is None else current_prices
    weights = {ticker: _decimal(weight) for ticker, weight in weights.items()}
    equity, buying_power, buffer = map(_decimal, (equity, buying_power, buffer))
    # C2. 전략의 check_targets와 같은 합계 오차만 허용한다. 개별 비중과 예산은 그대로 검사한다.
    if (any(weight > 1 for weight in weights.values())
            or sum(weights.values()) > Decimal("1.000000000001") or buffer >= 1):
        raise ValueError("목표 비중 합계는 1 이하, 버퍼는 1 미만이어야 합니다.")
    budget = buying_power * (1 - buffer)
    sells, buys, remainders = [], [], []
    residual_cap = 0
    tickers = sorted(set(weights) | set(holdings), key=lambda t: (-weights.get(t, 0), t))
    for ticker in tickers:
        held = _decimal(holdings.get(ticker, 0))
        if held != int(held):
            raise ValueError("보유 수량은 정수여야 합니다.")
        weight = weights.get(ticker, 0)
        price = _decimal(prices[ticker]) if weight else None
        if price == 0:
            raise ValueError("기준가는 양수여야 합니다.")
        exact = equity * weight / price - held if weight else -held
        delta = int(exact.to_integral_value(rounding=ROUND_FLOOR))
        if exact <= 0 and delta == 0:
            continue
        side = "buy" if exact > 0 else "sell"
        limit = None
        if limit_prices is not None and ticker in limit_prices:
            tick = _decimal((tick_sizes or {})[ticker])
            if tick == 0:
                raise ValueError("호가 단위는 양수여야 합니다.")
            rounding = ROUND_FLOOR if side == "buy" else ROUND_CEILING
            limit = (_decimal(limit_prices[ticker]) / tick).to_integral_value(rounding=rounding) * tick
            if limit <= 0:
                raise ValueError("호가에 맞춘 지정가는 양수여야 합니다.")
        if side == "buy":
            buy_price = limit if limit is not None else price
            qty = min(delta, int(budget / buy_price))
            budget -= qty * buy_price
            residual_cap += (exact - qty) * buy_price
            if qty == delta and exact > delta:
                remainders.append((exact - delta, buy_price, len(buys)))
        else:
            available = _decimal(sellable.get(ticker, 0)) if sellable is not None else held
            if available != int(available):
                raise ValueError("매도 가능 수량은 정수여야 합니다.")
            qty = min(-delta, int(available))
        # 예산 한도에 걸린 매수도 0주 계획으로 남겨 체결 후 같은 행을 갱신한다.
        if qty or side == "buy":
            row = (uuid4().hex, run_id, ticker, side, qty, float(limit) if limit is not None else None)
            (buys if side == "buy" else sells).append(row)
    # 목표 매수 금액의 잔여분과 실제 주문 가능 금액을 모두 지킨다.
    remaining = min(budget, residual_cap)
    for _, price, index in sorted(remainders, key=lambda item: (-item[0], item[2])):
        if price <= remaining:
            plan_id, run, ticker, side, qty, limit = buys[index]
            buys[index] = (plan_id, run, ticker, side, qty + 1, limit)
            remaining -= price
    return sells + [row for row in buys if row[4] or row[2] in weights and
                    equity * weights[row[2]] >= _decimal(prices[row[2]])]


def save_plans(connection, plans):
    """실행 ID로 묶은 계획을 주문 전에 한 트랜잭션으로 저장한다."""
    with transaction(connection):
        connection.executemany(
            "INSERT INTO order_plans (plan_id,run_id,ticker,side,quantity,limit_price) VALUES (?,?,?,?,?,?)",
            plans,
        )


def update_buy_quantities(connection, run_id, quantities):
    """매도 체결 후 다시 계산한 수량을 기존 미전송 매수 행에만 반영한다."""
    with transaction(connection):
        for ticker, quantity in quantities.items():
            cursor = connection.execute(
                "UPDATE order_plans SET quantity=? WHERE run_id=? AND ticker=? AND side='buy' AND status='planned'",
                (quantity, run_id, ticker),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"갱신할 매수 계획 없음: {ticker}")
