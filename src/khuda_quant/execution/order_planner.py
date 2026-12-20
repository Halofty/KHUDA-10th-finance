# 목표 비중 → 정수 주 주문 계획 (내림)
# - 목표에 없는 보유 종목: 미정 (비중 0과 누락의 의미, docs/planning.md). 임시안은 비중 0으로 보고 매도
# - 매도 먼저, 매수는 주문 가능 금액 × (1 - 버퍼) 안에서
# - 지정가는 호가 단위에 맞춘다. 계획은 run_id로 묶어 주문 전에 store에 먼저 기록
# - 매도 체결 후 매수 재계산은 같은 run_id의 매수 행 수량을 갱신한다 (새 행을 넣지 않음)

from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from uuid import uuid4

from khuda_quant.store.db import transaction


def _decimal(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("금액과 비중은 숫자여야 합니다.") from exc
    if not number.is_finite() or number < 0:
        raise ValueError("금액과 비중은 유한한 음이 아닌 값이어야 합니다.")
    return number


def target_shares(equity, weight, price):
    """주문 계획과 사전 점검이 같은 정수 경계를 사용한다. 현금 한도에는 적용하지 않는다."""
    if price <= 0:
        raise ValueError("기준가는 양수여야 합니다.")
    exact = equity * weight / price
    nearest = exact.to_integral_value()
    return nearest if abs(exact - nearest) <= Decimal("1e-12") else exact


def _allocation(tickers, weights, prices, equity):
    """보유량과 무관하게 정수 주 목표를 정한다. 잔여금은 소수 부분이 큰 순으로 배분한다."""
    floors, extras = {}, []
    pool = Decimal(0)
    fractions = []
    for ticker in tickers:
        weight = weights.get(ticker, 0)
        if not weight:
            floors[ticker] = 0
            continue
        price = _decimal(prices[ticker])
        exact = target_shares(equity, weight, price)
        floors[ticker] = int(exact)
        fraction = exact - floors[ticker]
        if fraction:
            pool += fraction * price
            fractions.append((ticker, fraction, price))
    # 동률이면 기존 정렬(높은 목표 비중, 종목코드 순)을 유지한다.
    for ticker, _, price in sorted(fractions, key=lambda row: -row[1]):
        if price <= pool:
            extras.append(ticker)
            pool -= price
    return floors, extras


def _rounded_limit(ticker, side, limit_prices, tick_sizes):
    if limit_prices is None or ticker not in limit_prices:
        return None
    tick = _decimal((tick_sizes or {})[ticker])
    if tick == 0:
        raise ValueError("호가 단위는 양수여야 합니다.")
    rounding = ROUND_FLOOR if side == "buy" else ROUND_CEILING
    limit = (_decimal(limit_prices[ticker]) / tick).to_integral_value(rounding=rounding) * tick
    if limit <= 0:
        raise ValueError("호가에 맞춘 지정가는 양수여야 합니다.")
    return limit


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
    tickers = sorted(set(weights) | set(holdings), key=lambda t: (-weights.get(t, 0), t))
    floors, extras = _allocation(tickers, weights, prices, equity)
    extra_set = set(extras)
    sells, buys = [], {}
    extra_cost = {}

    for ticker in tickers:
        held = _decimal(holdings.get(ticker, 0))
        if held != int(held):
            raise ValueError("보유 수량은 정수여야 합니다.")
        # 지난번 잔여금으로 산 주식도 최종 목표에 포함해 불필요한 매도·재매수를 막는다.
        target = floors[ticker] + int(ticker in extra_set)
        delta = target - int(held)
        if not delta:
            continue
        side = "buy" if delta > 0 else "sell"
        limit = _rounded_limit(ticker, side, limit_prices, tick_sizes)
        order_limit = float(limit) if limit is not None else None
        if side == "sell":
            available = _decimal(sellable.get(ticker, 0)) if sellable is not None else held
            if available != int(available):
                raise ValueError("매도 가능 수량은 정수여야 합니다.")
            qty = min(-delta, int(available))
            if qty:
                sells.append((uuid4().hex, run_id, ticker, side, qty, order_limit))
            continue

        # 먼저 기본 수량을 배정한다. 매도 대금은 실제 잔고를 재조회한 뒤에만 사용한다.
        price = _decimal(prices[ticker])
        cost = max(price, limit) if limit is not None else price
        if cost > price:
            # 명시적 매수 지정가가 높으면 목표 원금과 실제 주문 가능 금액을 모두 지킨다.
            cap = int(target_shares(equity, weights[ticker], cost))
            delta = min(delta, max(0, cap - int(held)))
        base = min(delta, max(0, floors[ticker] - int(held)))
        qty = min(base, int(budget / cost))
        budget -= qty * cost
        if qty == base and delta > base:
            extra_cost[ticker] = cost
        # 예산 한도에 걸린 매수도 0주 계획으로 남겨 체결 후 같은 행을 갱신한다.
        buys[ticker] = (uuid4().hex, run_id, ticker, side, qty, order_limit)

    # 목표 매수 금액의 잔여분과 실제 주문 가능 금액을 모두 지킨다.
    for ticker in extras:
        if ticker in extra_cost and extra_cost[ticker] <= budget:
            plan_id, run, code, side, qty, limit = buys[ticker]
            buys[ticker] = (plan_id, run, code, side, qty + 1, limit)
            budget -= extra_cost[ticker]
    return sells + list(buys.values())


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
