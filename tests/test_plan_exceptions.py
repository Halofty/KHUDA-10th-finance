"""주문 계획 전후의 예외처리. 기존 연결 테스트의 가짜 계좌와 예시 시세만 사용한다."""

import pytest

from khuda_quant.execution.order_planner import plan_orders
from khuda_quant.kis.kis_broker import ioc_limit_price

# pytest가 tests를 패키지로 읽는 경우와 일반 폴더로 읽는 경우를 모두 지원한다.
if __package__:
    from .test_services import CLOSES, IOC, LOSER, MONDAY, WINNERS, cash_to_buy, flow, gate_results
else:
    from test_services import CLOSES, IOC, LOSER, MONDAY, WINNERS, cash_to_buy, flow, gate_results


A, B = WINNERS
PRICES = {t: int(CLOSES.loc[MONDAY.date().isoformat(), t]) for t in WINNERS}
# 두 종목을 각각 5주씩 살 수 있는 현금. 각각 6주를 사면 정확히 120%다.
CASH = 5 * sum(PRICES.values())
WEIGHTS = {LOSER: 0, **{t: price / sum(PRICES.values()) for t, price in PRICES.items()}}


def buy_each(quantity):
    # 기본 정책이 IOC지정가라 계획마다 주문 단가(현재가 +1%)가 있어야 한다.
    return [{"ticker": t, "side": "buy", "quantity": quantity, "limit_price": ioc_limit_price(
        "buy", {"price": price, "lower_limit": 1, "upper_limit": 2 * price}, IOC["limit_band"])}
            for t, price in PRICES.items()]


@pytest.mark.parametrize("mode", ["plan", "trade"])
def test_invalid_weights_stop_before_planning(flow, mode):
    # 전략에서 이미 120%가 들어오면 계획이나 주문이 한 건도 생기면 안 된다.
    run = flow(mode, weights={LOSER: 0, A: 0.7, B: 0.5})
    assert run.reason == "TARGETS_INVALID"
    assert run.query("SELECT count(*) FROM order_plans") == [(0,)]
    assert run.query("SELECT count(*) FROM orders") == [(0,)]
    assert not run.broker.orders


@pytest.mark.parametrize("mode", ["plan", "trade"])
def test_valid_weights_but_plan_costs_120_percent(flow, mode):
    # 비중은 정상이다. 계획 생성 직후의 결과만 잘못된 수량으로 대체한다.
    # 각 주문의 현금 한도와 달리 전략에서 정한 목표 수량 상한을 검사한다.
    assert all(6 * price < CASH for price in PRICES.values())
    assert 6 * sum(PRICES.values()) * 100 == CASH * 120
    run = flow(mode, weights=WEIGHTS, cash=CASH, plans=buy_each(6))
    assert run.reason == "PLAN_GATE_BLOCKED"
    assert all("TARGET_QUANTITY_LIMIT" in reasons for reasons in gate_results(run).values())
    # 매도할 종목이 없으므로 먼저 통과한 첫 매수도 나가면 안 된다.
    assert not run.broker.orders
    assert run.query("SELECT count(*) FROM orders") == [(0,)]


def test_exact_budget_passes_plan_check(flow):
    # 같은 입력에서 계획을 5주씩으로 낮추면 예산에 맞는다. 현금은 주문 단가(+1%) 기준으로 따지므로 그만큼 더 둔다.
    run = flow("plan", weights=WEIGHTS, cash=cash_to_buy(CASH), plans=buy_each(5))
    assert run.status == "ok", run.reason
    assert gate_results(run) == {A: [], B: []}
    assert not run.broker.orders


@pytest.mark.parametrize("mode,reason", [("plan", "PLAN_GATE_BLOCKED"), ("trade", "BUY_GATE_BLOCKED")])
def test_rounding_allowance_still_respects_total_cash(flow, mode, reason):
    # 각 목표가 5.5주인 경우 6주는 종목별 올림 범위지만 동시에 살 현금은 부족하다.
    cash = 11 * sum(PRICES.values()) // 2
    run = flow(mode, weights=WEIGHTS, cash=cash, plans=buy_each(6))
    assert run.reason == reason and not run.broker.orders
    assert gate_results(run) == {A: [], B: ["INSUFFICIENT_CASH"]}


def test_planner_itself_rejects_120_percent():
    # 리밸런싱의 검사 경로를 거치지 않고 데이터 담당 함수만 직접 확인한다.
    with pytest.raises(ValueError, match="비중"):
        plan_orders("test", {A: 0.7, B: 0.5}, {}, PRICES, CASH, CASH)


def test_planner_respects_sellable_quantity():
    # 보유 5주를 전부 팔아야 해도 매도 가능 수량이 2주면 2주만 계획한다.
    rows = plan_orders("test", {A: 0}, {A: 5}, PRICES, 5 * PRICES[A], 0, sellable={A: 2})
    assert [(r[2], r[3], r[4]) for r in rows] == [(A, "sell", 2)]
