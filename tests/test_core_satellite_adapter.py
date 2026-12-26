"""코어-새틀라이트 어댑터를 KIS 대역·실제 SQLite·기존 복구 코드와 연결해 확인한다."""

from contextlib import closing
from datetime import datetime, timedelta
import hashlib

import numpy as np
import pandas as pd
import pytest

from khuda_quant.execution import recovery
from khuda_quant.market_day import KST
from khuda_quant.store import db
from khuda_quant.strategy.core_satellite import CoreSatellite

if __package__:
    from .test_core_satellite import CODES, CORE, DAY1, DAY2, DAY3, frames, prices
    from .test_services import KisDouble
else:
    from test_core_satellite import CODES, CORE, DAY1, DAY2, DAY3, frames, prices
    from test_services import KisDouble

SETTINGS = {"execution": {"on_unfilled": "cancel", "fill_wait_sec": 30}, "order_window": "09:15~15:10"}


class Broker(KisDouble):
    def _price(self, ticker):
        return self.market[ticker]


class World:
    """하루씩 넘기며 어댑터의 주문을 KIS 대역으로 보내는 최소 실행부. 어댑터는 매번 새로 만든다(= 프로세스 재시작)."""

    def __init__(self, folder):
        self.folder, self.now, self.data, self.market = folder, None, frames(), prices()
        self.broker = Broker(lambda: self.now, cash=1_600_000)
        self.broker.market = self.market
        self.connection = db.connect(folder / "t.sqlite3")
        self.failing = set()

    def quote(self, ticker):
        if ticker in self.failing:
            raise TimeoutError
        return {**self.broker.quote(ticker), "base_price": 10000}

    @property
    def adapter(self):
        income = pd.DataFrame({"code": CODES, "end": pd.Timestamp("2026-09-30"), "avail": pd.Timestamp("2026-11-14"),
                               "v": np.arange(1, 31) * 1e9})
        return CoreSatellite(self.folder / "상태", self.quote, data=self.data, income=income,
                             closes=dict.fromkeys(CODES, 10000))

    def at(self, day):
        self.now = datetime(day.year, day.month, day.day, 15, 0, 5, tzinfo=KST)
        return self.now.date()

    def send(self, orders, crash=None):
        """crash=n: n번째 주문을 KIS에 보낸 직후 응답을 기록하지 못하고 종료."""
        run_id = self.adapter.new_run_id()
        held = self.broker.holdings()
        db.start_run(self.connection, run_id, self.now)
        with db.transaction(self.connection):
            db.save_snapshot(self.connection, run_id, self.now, {
                "positions": {t: r["qty"] for t, r in held.items()}, "cash_available": self.broker.cash,
                "market_values": {t: r["value"] for t, r in held.items()}})
            plans = [db.save_plan(self.connection, run_id, order) for order in orders]
        for n, (plan, order) in enumerate(zip(plans, orders)):
            with db.transaction(self.connection):
                order_id = db.record_order_request(self.connection, plan, self.now)
            reply = self.broker.place(order["ticker"], order["side"], order["quantity"], "market")
            if n == crash:
                return run_id
            with db.transaction(self.connection):
                db.record_order_response(self.connection, order_id, "accepted", order_no=reply["order_no"], responded_at=self.now)
        assert self.recover() is None
        db.finish_run(self.connection, run_id, "ok", self.now)
        return run_id

    def recover(self):
        return recovery.recover_orders(self.broker, self.connection, SETTINGS, clock=lambda: self.now, sleep=self.sleep)

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)

    def restart(self):
        db.fail_interrupted_runs(self.connection, "new", self.now)
        return self.recover()

    def finish(self, step):
        while step.orders:
            self.send(step.orders)
            step = self.adapter.apply_fills(self.connection)
            assert step.error is None, step.message

    def held(self):
        """전략 기록과 증권사 잔고. 둘이 같아야 한다."""
        state = self.adapter._run().s
        ours = {t: q for t, q in {CORE: state["인덱스수량"], **state["보유"]}.items() if q}
        assert ours == {t: q for t, q in self.broker.held.items() if q}
        return ours


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    with closing(world.connection):
        yield world


@pytest.fixture
def started(world):
    step = world.adapter.start(1_600_000, world.at(DAY1))
    assert step.error is None and all(o["side"] == "buy" and o["close"] for o in step.orders)
    world.finish(step)
    assert len(world.held()) == 8
    world.ticker = next(t for t in world.held() if t != CORE)
    return world


def test_stop_loss_then_rebalance_keeps_strategy_and_account_equal(started):
    world, day = started, started.at(DAY2)
    world.market[world.ticker] = 8500
    step = world.adapter.daily(day)
    assert [(o["ticker"], o["side"], o["close"]) for o in step.orders] == [(world.ticker, "sell", False)]
    assert "손절" in step.notices[0]
    world.finish(step)
    assert world.ticker not in world.held()
    world.finish(world.adapter.daily(world.at(DAY3)))
    assert len(world.held()) == 8 and world.ticker not in world.held()


def test_partial_fill_reaches_the_strategy(world):
    world.broker.fill = lambda n, quantity: quantity // 2
    world.finish(world.adapter.start(1_600_000, world.at(DAY1)))
    assert world.held()[CORE] == 6 and world.adapter._run().s["미체결"] is True


def test_crash_after_sending_recovers_fills_and_sends_only_the_rest(world):
    step = world.adapter.start(1_600_000, world.at(DAY1))
    world.send(step.orders, crash=2)
    blocked = world.adapter.apply_fills(world.connection)
    assert blocked.error == "UNRESOLVED_ORDERS" and not blocked.orders
    assert world.restart() is None
    rest = world.adapter.unsent(world.connection)
    assert rest == step.orders[3:]
    world.send(rest)
    assert world.adapter.apply_fills(world.connection).error is None
    assert len(world.broker.orders) == len(step.orders) and len(world.held()) == 8  # 중복 전송 없음
    before = world.adapter._run().s
    assert world.adapter.apply_fills(world.connection).orders == [] and world.adapter._run().s == before  # 두 번 반영되지 않음


def test_buys_resume_once_when_prices_fail_after_sell_fills(started):
    world = started
    world.finish(world.adapter.daily(world.at(DAY2)))
    day = world.at(DAY3)
    world.data[1].loc[DAY2, world.ticker] = 5e10  # 시총 1,000억 미만 → 교체일에 매도
    step = world.adapter.daily(day)
    assert world.ticker in {o["ticker"] for o in step.orders} and {o["side"] for o in step.orders} == {"sell"}
    world.send(step.orders)
    run = world.adapter._run()
    real, type(run)._매수주문 = type(run)._매수주문, lambda self, prices: (_ for _ in ()).throw(TimeoutError())
    try:
        assert world.adapter.apply_fills(world.connection).error == "STRATEGY_ERROR"
    finally:
        type(run)._매수주문 = real
    assert world.ticker not in world.held()  # 매도 체결은 남아 있다
    buys = world.adapter.resume_buys(day)
    assert buys.error is None and {o["side"] for o in buys.orders} == {"buy"}
    world.finish(buys)
    assert len(world.held()) == 8 and world.adapter.resume_buys(day).orders == []


def test_same_day_liquidation_does_not_reuse_earlier_sell_fills(started):
    world, day = started, started.at(DAY2)
    world.market[world.ticker] = 8000
    world.broker.fill = lambda n, quantity: quantity // 2
    world.finish(world.adapter.daily(day))
    left = world.held()[world.ticker]
    world.broker.fill = lambda n, quantity: quantity
    step = world.adapter.liquidate(day)
    assert {o["ticker"]: o["quantity"] for o in step.orders}[world.ticker] == left
    world.finish(step)
    assert not any(world.broker.held.values()) and world.adapter._run().s is None


@pytest.mark.parametrize("problem, code", [("blank", "E02"), ("blank_day", None), ("price", "E04")])
def test_any_strategy_failure_gives_no_orders_and_keeps_state(started, problem, code):
    world, day = started, started.at(DAY2)
    world.market[world.ticker] = 8000  # 손절할 상황이어도 데이터 오류면 멈춘다
    if problem == "price":
        world.failing.add(world.ticker)
    else:
        world.data[1].loc[DAY1, world.ticker if problem == "blank" else slice(None)] = np.nan
    state = world.folder / "상태" / "운용상태.json"
    before = hashlib.sha256(state.read_bytes()).digest()
    step = world.adapter.daily(day)
    # 하루치가 전부 비면 pandas 3에서는 E02가 아닌 TypeError다. 어느 쪽이든 주문이 없어야 한다
    assert step.error in ({code} if code else {"E02", "STRATEGY_ERROR"}) and step.orders == []
    assert hashlib.sha256(state.read_bytes()).digest() == before
    world.failing.clear()
    world.data = frames()
    assert [o["ticker"] for o in world.adapter.daily(day).orders] == [world.ticker]  # 고친 뒤 같은 날 다시 실행


def test_halted_candidates_are_not_bought(world):
    picked = {o["ticker"] for o in world.adapter.start(1_600_000, world.at(DAY1)).orders} - {CORE}
    halted, quote = min(picked), world.quote
    world.quote = lambda ticker: {**quote(ticker), "halted": ticker == halted}
    other = CoreSatellite(world.folder / "다른상태", world.quote, data=world.data, income=world.adapter.income)
    step = other.start(1_600_000, world.now.date())
    assert halted not in {o["ticker"] for o in step.orders} and len(step.orders) == 8
