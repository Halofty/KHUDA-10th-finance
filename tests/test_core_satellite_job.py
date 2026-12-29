"""코어-새틀라이트 하루 실행을 15:30에 종가 체결되는 KIS 대역과 실제 SQLite로 확인한다."""

from contextlib import closing
from datetime import datetime, time, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from jobs import core_satellite as job
from khuda_quant.kis.client import KisError, KisUnknown
from khuda_quant.market_day import KST
from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import db
from khuda_quant.strategy.core_satellite import CoreSatellite

if __package__:
    from .test_core_satellite import CODES, CORE, DAY1, DAY2, DAY3, frames, prices
    from .test_services import KisDouble
else:
    from test_core_satellite import CODES, CORE, DAY1, DAY2, DAY3, frames, prices
    from test_services import KisDouble

SETTINGS = yaml.safe_load((Path(job.ROOT) / "config" / "core_satellite.yaml").read_text(encoding="utf-8"))


class Broker(KisDouble):
    """시장가는 종가 단일가로 보고 15:30에 체결한다."""

    def __init__(self, clock, market):
        super().__init__(clock, cash=2_000_000)
        self.market, self.waiting, self.halted, self.base = market, [], set(), {}
        self.reject, self.no_reply, self.placed = set(), set(), []

    def _price(self, ticker):
        return self.market[ticker]

    def cash_available(self, ticker):  # 시장가 매수는 상한가만큼 묶인다
        self._auction()
        return self.cash - sum(order["remaining_qty"] * self.quote(order["ticker"])["upper_limit"]
                               for order in self.waiting if order["side"] == "buy")

    def order_book(self, ticker):
        now, price = self.clock(), self._price(ticker)
        return {"bid": price, "ask": price, "exchange_time": f"{now:%H%M%S}", "received_at": now.isoformat()}

    def _auction(self):
        if self.clock().time() < time(15, 30):
            return
        for order in self.waiting:
            quantity, order["remaining_qty"] = order["remaining_qty"], 0
            sign, amount = (1 if order["side"] == "buy" else -1), quantity * self._price(order["ticker"])
            order.update(filled_qty=quantity, filled_amt=amount)
            self.held[order["ticker"]] = self.held.get(order["ticker"], 0) + sign * quantity
            self.cash -= sign * amount
        self.waiting = []

    def place(self, ticker, side, qty, order_type, price=0):
        if ticker in self.reject:
            raise KisError("거절")
        self.placed.append((ticker, side, order_type, self.clock().time()))
        if order_type != "market":
            return super().place(ticker, side, qty, order_type, price)
        assert time(15, 20) <= self.clock().time() < time(15, 30)
        reply = self._new(ticker, side, qty, done=0)
        self.waiting.append(self.orders[reply["order_no"]])
        if ticker in self.no_reply:
            raise KisUnknown("응답 없음")
        return reply

    def holdings(self):
        self._auction()
        return super().holdings()

    def find_orders(self, ticker, side, day):
        self._auction()
        return super().find_orders(ticker, side, day)

    def fills(self, order_no, *, day=None):
        self._auction()
        return super().fills(order_no, day=day)

    def cancel(self, order_no, org_no):
        self._auction()
        self.waiting = [order for order in self.waiting if order["order_no"] != order_no]
        return super().cancel(order_no, org_no)

    def quote(self, ticker):
        return {**super().quote(ticker), "halted": ticker in self.halted, "base_price": self.base.get(ticker, 10000)}


class World:
    def __init__(self, folder):
        self.folder, self.now, self.data, self.market = folder, None, frames(), prices()
        self.broker, self.alerts, self.on_sleep = Broker(lambda: self.now, self.market), [], None
        self.income = pd.DataFrame({"code": CODES, "end": pd.Timestamp("2026-09-30"), "avail": pd.Timestamp("2026-11-14"),
                                    "v": np.arange(1, 31) * 1e9})

    def sleep(self, seconds):
        self.now += timedelta(seconds=max(seconds, 0.001))
        if self.on_sleep:
            self.on_sleep()

    def adapter(self, quote=None):
        return CoreSatellite(self.folder / "상태", quote, data=self.data, income=self.income, closes=dict.fromkeys(CODES, 10000))

    def run(self, day, mode="trade", at=time(15, 0, 5)):
        self.now = datetime.combine(day.date(), at, KST)
        self.alerts.clear()
        services = job.Services("demo", SETTINGS, broker=self.broker, clock=lambda: self.now, sleep=self.sleep)
        result, _ = job.run_core_satellite(
            services, self.adapter(services.quote), settings=SETTINGS, db_path=self.folder / "t.sqlite3",
            lock_path=self.folder / "lock", stop_path=self.folder / "STOP", mode=mode,
            amount=1_600_000 if mode == "start" else None, clock=lambda: self.now,
            notifier=Notifier(environ={}, output=self.alerts.append))
        return result.status, result.reason

    def state(self):
        return self.adapter()._run().s

    def picked(self):
        """시작일에 세 번째로 살 종목 (KODEX 200 다음 두 번째 개별주)."""
        self.now = datetime.combine(DAY1.date(), time(15), KST)
        preview = CoreSatellite(self.folder / "미리보기", self.broker.quote, data=self.data, income=self.income)
        return preview.start(1_600_000, DAY1.date()).orders[2]["ticker"]

    def same(self):
        s = self.state()
        ours = {CORE: s["인덱스수량"], **s["보유"]} if s else {}
        return {t: q for t, q in ours.items() if q} == {t: q for t, q in self.broker.held.items() if q}

    def unresolved(self):
        with closing(db.connect(self.folder / "t.sqlite3")) as connection:
            return db.needs_order_recovery(connection)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def started(world):
    assert world.run(DAY1, "start") == ("ok", None), world.alerts
    world.broker.placed.clear()
    world.ticker, world.other = list(world.state()["보유"])[:2]
    return world


def test_start_before_deposit_saves_nothing_and_can_start_later(world):
    world.broker.cash = 1_599_999
    assert world.run(DAY1, "start") == ("failed", "CASH_BELOW_AMOUNT")
    assert not world.broker.placed and world.adapter().progress()[0] is None
    world.broker.cash = 2_000_000
    assert world.run(DAY1, "start") == ("ok", None), world.alerts


def test_live_needs_both_flags(monkeypatch, capsys):
    monkeypatch.setattr(job, "run_core_satellite", lambda *_, **__: pytest.fail("주문 실행까지 가면 안 된다"))
    with pytest.raises(SystemExit):
        job.main(["--env", "live"])
    assert "--confirm-live" in capsys.readouterr().err


def test_whole_life_from_start_to_liquidation(world):
    assert world.run(DAY1, "start") == ("ok", None), world.alerts
    assert len(world.broker.placed) == 8 and world.broker.placed[0][:3] == (CORE, "buy", "ioc_limit")
    assert world.broker.placed[0][3] < time(15, 1) and not any("줄임" in alert for alert in world.alerts)
    assert {(side, kind) for _, side, kind, _ in world.broker.placed[1:]} == {("buy", "market")}
    assert world.now.time() >= time(15, 30) and world.same() and not world.broker.cancels

    world.broker.placed.clear()
    stop, leaving = list(world.state()["보유"])[:2]
    world.market[stop] = 8500
    assert world.run(DAY2) == ("ok", None)
    assert [row[:3] for row in world.broker.placed] == [(stop, "sell", "ioc_limit")] and world.now.time() < time(15, 10)
    assert world.same() and any("손절" in alert for alert in world.alerts)

    world.broker.placed.clear()
    world.data[1].loc[DAY2, leaving] = 5e10  # 시총 기준 미달 → 교체
    assert world.run(DAY3) == ("ok", None)
    sells, buys = ([row for row in world.broker.placed if row[1] == side] for side in ("sell", "buy"))
    assert leaving in {row[0] for row in sells} and {row[2] for row in sells} == {"ioc_limit"}
    assert buys and {row[2] for row in buys} == {"market"} and stop not in {row[0] for row in buys}
    assert world.same() and len(world.state()["보유"]) == 7

    world.data = None  # 종료는 전략 데이터 없이도 된다
    assert world.run(pd.Timestamp("2026-12-24"), "liquidate") == ("ok", None), world.alerts
    assert not any(world.broker.held.values()) and world.state() is None
    assert world.run(pd.Timestamp("2026-12-28")) == ("skipped", "NOT_STARTED")


def test_rerun_after_finishing_sends_nothing(started):
    started.market[started.ticker] = 8500
    assert started.run(DAY2) == ("ok", None)
    count = len(started.broker.orders)
    assert started.run(DAY2, at=time(15, 5)) == ("ok", None) and len(started.broker.orders) == count


def test_killed_during_auction_keeps_orders_and_rerun_applies_them(world):
    def kill():
        if world.now.time() >= time(15, 25):
            raise KeyboardInterrupt
    world.on_sleep = kill
    assert world.run(DAY1, "start") == ("failed", "INTERRUPTED")
    assert len(world.broker.waiting) == 7 and not world.broker.cancels
    world.on_sleep = None
    assert world.run(DAY1, at=time(15, 26)) == ("ok", None), world.alerts
    assert len(world.broker.orders) == 8 and not world.broker.cancels and world.same() and not world.unresolved()


def test_stop_file_cancels_waiting_auction_orders(world):
    def stop():
        if world.now.time() >= time(15, 25):
            (world.folder / "STOP").touch()
    world.on_sleep = stop
    world.run(DAY1, "start")
    assert len(world.broker.cancels) == 7 and {t for t, q in world.broker.held.items() if q} == {CORE}


def test_one_rejected_buy_does_not_stop_the_others(world):
    world.broker.reject = {world.picked()}
    assert world.run(DAY1, "start") == ("ok", None)
    assert len(world.broker.orders) == 7 and world.same() and any("거절" in alert for alert in world.alerts)


def test_lost_reply_stops_sending_and_the_fill_is_found_after_close(world):
    ticker = world.picked()
    world.broker.no_reply = {ticker}
    assert world.run(DAY1, "start") == ("ok", None), world.alerts
    assert world.broker.placed[-1][0] == ticker and world.broker.held[ticker] > 0
    assert world.same() and len(world.broker.orders) == 3


def test_data_error_sends_no_order_even_on_a_stop_loss_day(started):
    started.market[started.ticker] = 8000
    started.data[1].loc[DAY1, started.other] = np.nan
    assert started.run(DAY2) == ("failed", "E02") and not started.broker.placed
    assert any("E02" in alert for alert in started.alerts)
    started.data = frames()
    assert started.run(DAY2, at=time(15, 5)) == ("ok", None) and len(started.broker.placed) == 1  # 고친 뒤 다시 실행


def test_balance_mismatch_is_not_applied_and_blocks_the_next_day(started):
    started.market[started.ticker] = 8500
    started.broker.lost = -1  # 우리가 모르는 1주가 남는다
    before = started.state()["보유"]
    assert started.run(DAY2) == ("failed", "BALANCE_MISMATCH") and started.state()["보유"] == before
    started.broker.placed.clear()
    status, _ = started.run(DAY3)
    assert status == "failed" and not started.broker.placed


def test_halted_holding_does_not_block_other_sells(started):
    started.market.update({started.ticker: 8000, started.other: 8000})
    started.broker.halted = {started.ticker}
    assert started.run(DAY2) == ("ok", None), started.alerts
    assert [row[0] for row in started.broker.placed] == [started.other] and started.same()
    assert started.state()["다시매도"] == [started.ticker]


def test_ex_rights_drop_is_held_until_a_person_corrects_the_holding(started):
    quantity = started.state()["보유"][started.ticker]
    started.market[started.ticker] = started.broker.base[started.ticker] = 5000  # 1:2 분할
    assert started.run(DAY2) == ("failed", "EX_RIGHTS") and not started.broker.placed
    started.adapter()._run().보유수정(started.ticker, quantity * 2)
    started.broker.held[started.ticker] = quantity * 2
    assert started.run(DAY2, at=time(15, 5)) == ("ok", None) and not started.broker.placed


def test_no_new_decision_when_too_late_for_intraday_sells(started):
    started.market[started.ticker] = 8500
    assert started.run(DAY2, at=time(15, 12)) == ("failed", "OUTSIDE_ORDER_WINDOW") and not started.broker.placed


def test_short_cash_cuts_every_stock_to_the_same_amount(world):
    world.broker.cash = 1_600_000
    assert world.run(DAY1, "start") == ("ok", None), world.alerts
    amounts = {q * world.market[t] for t, q in world.state()["보유"].items()}
    assert len(world.state()["보유"]) == 7 and len(amounts) == 1 and world.same()
    assert any("줄임" in alert for alert in world.alerts) and not any("거절" in alert for alert in world.alerts)


def test_no_cash_left_buys_only_the_core(world):
    def withdraw():  # 시작한 뒤 15:00을 기다리는 동안 돈이 빠졌다
        world.broker.cash, world.on_sleep = 1_100_000, None
    world.on_sleep = withdraw
    assert world.run(DAY1, "start") == ("ok", None), world.alerts
    assert [row[0] for row in world.broker.placed][:1] == [CORE] and world.same() and not world.unresolved()


def test_start_waits_until_three_and_late_start_buys_core_at_the_close(world, tmp_path):
    assert world.run(DAY1, "start", at=time(14, 0)) == ("ok", None), world.alerts
    assert world.broker.placed[0][0] == CORE and world.broker.placed[0][3] >= time(15)
    late = World(tmp_path / "late")
    late.folder.mkdir()
    assert late.run(DAY1, "start", at=time(15, 19, 30)) == ("ok", None), late.alerts
    assert late.broker.placed[0][:3] == (CORE, "buy", "market") and late.same()


def test_killed_after_core_buy_continues_with_the_rest(world):
    def kill():
        if world.broker.placed:
            raise KeyboardInterrupt
    world.on_sleep = kill
    assert world.run(DAY1, "start") == ("failed", "INTERRUPTED")
    world.on_sleep = None
    assert world.run(DAY1, at=time(15, 5)) == ("ok", None), world.alerts
    assert [row[0] for row in world.broker.placed].count(CORE) == 1 and len(world.broker.orders) == 8 and world.same()


@pytest.mark.parametrize("cash", (0, 50_000, 300_000, 600_000, 900_000, 5_000_000))
def test_fit_cash_keeps_the_total_within_cash_and_the_same_cap(cash):
    price = {CORE: 81_495, "A": 61_300, "B": 9_870, "C": 1_234}
    quotes = {t: {"price": p, "upper_limit": int(p * 1.33)} for t, p in price.items()}
    orders = [{"ticker": t, "quantity": q} for t, q in ((CORE, 2), ("A", 1), ("B", 8), ("C", 64))]
    got = {row["ticker"]: row["quantity"] for row in job.fit_cash(orders, quotes, cash)}
    assert sum(q * quotes[t]["upper_limit"] for t, q in got.items()) <= cash * 0.99
    assert all(0 <= got[o["ticker"]] <= o["quantity"] for o in orders)
    cap = max(got[t] * price[t] for t in "ABC")
    for order in orders[1:]:  # 줄어든 종목은 1주만 더 사도 공통 금액을 넘는다
        t = order["ticker"]
        assert got[t] == order["quantity"] or (got[t] + 1) * price[t] > cap
    if cash == 5_000_000:
        assert all(got[o["ticker"]] == o["quantity"] for o in orders)
