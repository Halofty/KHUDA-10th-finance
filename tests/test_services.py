"""연결 테스트: 시세 → momentum → 잔고 → 주문 계획 → 점검 → 주문 → 체결 → 대조를 실제 모듈로 끝까지 잇는다.

대역은 바깥과 닿는 두 곳뿐이다: KIS(KisDouble)와 시세 내려받기(raw_bars, examples/week2/prices.csv 사용).
기본 체결 정책은 운용에서 쓰는 IOC지정가(IOC)다. 정정·취소 요청이 나가는 시험만 execution=BEST(최유리지정가, 3분 대기, 정정 3회)로 돌린다.
3주차에는 정정 체결 합산, 최유리지정가, 첫 주문 iNAV 검사와 마감 시각을 함께 검증한다.
맨 아래는 IOC지정가(ioc_limit): 단가 계산, 잔량 재주문, 확정 거절 뒤 재실행, 현금 여유.
"""

from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import logging
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

from jobs import rebalance
from khuda_quant.data.fetchers import FdrFetcher
from khuda_quant.kis import services as services_module
from khuda_quant.kis.client import KisError, KisUnknown
from khuda_quant.kis.kis_broker import ioc_limit_price
from khuda_quant.kis.services import KisServices
from khuda_quant.reporting.notifier import LogAlerts, Notifier, redact
from khuda_quant.reporting.run_report import run_report

ROOT = Path(__file__).resolve().parents[1]
CLOSES = pd.read_csv(ROOT / "examples/week2/prices.csv", dtype={"ticker": str}, parse_dates=["date"]).pivot(
    index="date", columns="ticker", values="close")
# 2026-10-26 실행의 momentum 결과: 102970·117700에 40%씩, 091160은 0
MONDAY = datetime(2026, 10, 26, 15, 0, tzinfo=services_module.KST)
LOSER, WINNERS = "091160", ("102970", "117700")
SETTINGS = yaml.safe_load((ROOT / "tests/fixtures/momentum_mock.yaml").read_text(encoding="utf-8"))


def test_default_settings_start_a_paper_run():
    # 예약 실행(systemd)이 그대로 읽는 config/settings.yaml이 시작 단계 검사를 통과하는지 본다. KIS에는 접속하지 않는다
    settings = yaml.safe_load((ROOT / "config/settings.yaml").read_text(encoding="utf-8"))
    assert settings["paper_only"] is True and settings["max_order_krw"] > 0 and settings["max_daily_orders"] > 0
    KisServices("demo", settings, broker=object())
    rebalance._check_policy(settings)  # 값이 빠졌으면 StopRun
    Notifier(settings["notify"])
# 시험용 설정 파일은 모의 계좌에서도 쓰므로 최유리지정가(BEST)로 남아 있다. 테스트의 기본은 운용 정책인 IOC지정가다
BEST = SETTINGS["execution"]
IOC = {"order_type": "ioc_limit", "limit_band": 0.01, "on_unfilled": "cancel", "max_retries": 0}


def cash_to_buy(amount):
    """IOC지정가는 주문 단가(+1%)만큼 현금을 남긴다. amount어치를 사려면 그만큼 더 있어야 한다."""
    return amount * 101 // 100 + 1


def raw_bars(query):
    ticker, start, end = query
    close = CLOSES.loc[start:end, ticker]
    return pd.DataFrame({name: close for name in ("Open", "High", "Low", "Close")} | {"Volume": 1})


class KisDouble:
    """KisBroker와 같은 메서드·반환 형태. fill(주문 순번, 수량) = 그 주문에서 바로 체결될 수량."""

    def __init__(self, clock, cash=2_000_000, held=None, fill=lambda n, qty: qty, nav_gap=0.001, error=None, lost=0):
        self.clock, self.cash, self.held, self.fill = clock, cash, dict(held or {}), fill
        self.nav_gap, self.error, self.lost, self.orders, self.order_types = nav_gap, error, lost, {}, []
        self.cancels = []  # 취소도 KIS에서는 원주문번호가 달린 별도 주문이다
        self.stock_quotes = []  # 일반 주식 시세로 조회한 종목

    def _price(self, ticker):
        return int(CLOSES.loc[pd.Timestamp(self.clock().date()), ticker])

    def holdings(self):
        return {t: {"qty": q, "sellable": q, "value": q * self._price(t)} for t, q in self.held.items() if q}

    def cash_available(self, ticker):
        return self.cash

    def quote(self, ticker):
        price = self._price(ticker)
        return {"ticker": ticker, "date": self.clock().date().isoformat(), "price": price, "nav_gap": self.nav_gap,
                "lower_limit": int(price * 0.7), "upper_limit": int(price * 1.3), "halted": False}

    def stock_quote(self, ticker):  # 일반 주식: iNAV 항목이 없고 호가 단위가 다르다
        self.stock_quotes.append(ticker)
        return {key: value for key, value in self.quote(ticker).items() if key != "nav_gap"} | {"etf": False}

    def _new(self, ticker, side, qty, orig="", done=None):
        no = f"N{len(self.orders) + 1}"
        done = self.fill(len(self.orders) + 1, qty) if done is None else done
        price, sign = self._price(ticker), 1 if side == "buy" else -1
        self.held[ticker] = self.held.get(ticker, 0) + sign * done - self.lost
        self.cash -= sign * done * price
        self.orders[no] = {"order_no": no, "org_no": "91252", "orig_order_no": orig, "ticker": ticker, "side": side, "qty": qty,
                           "filled_qty": done, "filled_amt": done * price, "remaining_qty": qty - done,
                           "cancelled_qty": 0, "rejected_qty": 0,
                           "order_date": f"{self.clock():%Y%m%d}", "order_time": f"{self.clock():%H%M%S}"}
        return {"order_no": no, "org_no": "91252"}

    def place(self, ticker, side, qty, order_type, price=0):
        self.order_types.append(order_type)
        if self.error:
            raise self.error
        if order_type != "ioc_limit":
            return self._new(ticker, side, qty)
        # IOC지정가: 단가가 현재가에 닿을 때만 체결되고, 남은 수량은 거래소가 바로 취소한다 (취소 주문이 따로 생기지 않는다)
        current = self._price(ticker)
        marketable = price >= current if side == "buy" else price <= current
        reply = self._new(ticker, side, qty, done=None if marketable else 0)
        order = self.orders[reply["order_no"]]
        order.update(limit_price=price, cancelled_qty=order["remaining_qty"], remaining_qty=0)
        return reply

    def fills(self, order_no, *, day=None):
        order = self.orders[order_no]
        if day is not None and order["order_date"] != (day.strftime("%Y%m%d") if isinstance(day, date) else day):
            return None
        return dict(order)

    def find_orders(self, ticker, side, day):
        query_day = day.strftime("%Y%m%d") if isinstance(day, date) else day
        return [dict(o) for o in [*self.orders.values(), *self.cancels]
                if (o["ticker"], o["side"], o["order_date"]) == (ticker, side, query_day)]

    def _close(self, order_no):
        order = self.orders[order_no]
        if not order["remaining_qty"]:
            raise KisError("정정/취소할 수량이 없습니다")
        left, order["remaining_qty"] = order["remaining_qty"], 0
        return order, left

    def revise(self, order_no, org_no, order_type):
        order, left = self._close(order_no)  # 원주문의 cancelled_qty는 0으로 남는다 (12/2 모의에서 확인)
        return self._new(order["ticker"], order["side"], left, orig=order_no)

    def cancel(self, order_no, org_no):
        order, left = self._close(order_no)
        order["cancelled_qty"] = left
        self.cancels.append({**order, "order_no": f"{order_no}-C", "orig_order_no": order_no, "qty": left,
                             "filled_qty": 0, "filled_amt": 0, "cancelled_qty": 0, "order_date": f"{self.clock():%Y%m%d}",
                             "order_time": f"{self.clock():%H%M%S}"})
        return {"order_no": f"{order_no}-C", "org_no": org_no}

    def open_qty(self):
        return sum(order["remaining_qty"] for order in self.orders.values())


@pytest.fixture
def flow(tmp_path, monkeypatch):
    monkeypatch.setattr(services_module, "HISTORY_DAYS", 55)  # 예시 시세가 9/1부터 있다
    monkeypatch.setattr(FdrFetcher, "extract_data", staticmethod(raw_bars))

    def run(mode="trade", *, start=MONDAY, execution=IOC, weights=None, plans=None, broker=None, **kis):
        now = [start]
        clock, alerts = lambda: now[0], []
        settings = {**SETTINGS, "execution": {**BEST, **execution}}  # execution은 시험용 설정 파일 위에 덮어쓴다
        broker = broker or KisDouble(clock, **kis)  # 앞 실행의 broker를 주면 같은 계좌에서 다시 시작한 것이 된다
        broker.clock = clock
        services = KisServices("demo", settings, broker=broker, clock=clock,
                               sleep=lambda sec: now.__setitem__(0, now[0] + timedelta(seconds=sec)))
        if weights:  # 전략 출력 자리에 직접 넣는다
            services.target_weights = lambda market, day, settings: [
                {"as_of": "2026-10-23", "execution_date": day, "ticker": t, "target_weight": w,
                 "strategy_version": SETTINGS["strategy"]["version"]} for t, w in weights.items()]
        if plans:  # 주문 계획과 점검 사이에 직접 넣는다
            services.order_plans = lambda *args, side=None: [dict(p) for p in plans if side in (None, p["side"])]
        database = tmp_path / "t.sqlite3"
        result = rebalance.run_rebalance(
            services, settings=settings, db_path=database, lock_path=tmp_path / "lock", stop_path=tmp_path / "STOP",
            mode=mode, clock=clock, notifier=Notifier(environ={}, output=alerts.append))

        def query(sql):
            with closing(sqlite3.connect(database)) as connection:
                return connection.execute(sql).fetchall()

        return SimpleNamespace(status=result.status, reason=result.reason, alerts=alerts, broker=broker, query=query,
                               elapsed=now[0] - start)
    return run


def test_kospi_universe_picks_among_liquid_stocks_and_quotes_only_what_it_trades(flow, monkeypatch):
    """universe: kospi — 상장 목록에서 일봉이 온전한 종목 중 거래대금 상위 안에서 고르고, 고른 종목만 주식 시세로 조회한다."""
    # 000020은 일봉이 없는 종목(신규 상장·거래정지)이라 후보에서 빠진다. 069500은 상장 목록 밖의 보유 ETF다
    monkeypatch.setattr(FdrFetcher, "kospi_listing", staticmethod(lambda: [LOSER, *WINNERS, "000020"]))
    strategy = {"name": "momentum", "universe": "kospi", "liquid_top": 2,
                "params": {"lookback": 20, "top_n": 1, "invested": 1.0}, "version": "momentum-20-1-1-v1"}
    monkeypatch.setitem(globals(), "SETTINGS", {**SETTINGS, "strategy": strategy})
    # 시험용 설정의 max_nav_gap을 뺀다 (일반 주식에는 iNAV가 없다)
    monkeypatch.setitem(globals(), "BEST", {key: value for key, value in BEST.items() if key != "max_nav_gap"})
    as_of = CLOSES.loc[:"2026-10-23"]
    liquid = as_of.iloc[-1][[LOSER, *WINNERS]].nlargest(2).index  # 대역의 거래량은 모두 1이라 거래대금 순위 = 종가 순위
    winner = (as_of.iloc[-1] / as_of.iloc[-21] - 1)[liquid].idxmax()
    run = flow(cash=3_000_000, held={"069500": 2})
    assert (run.status, run.reason) == ("ok", None) and not any(gate_results(run).values())
    assert run.query("SELECT ticker, target_weight FROM targets") == [(winner, 1.0)]  # 0%인 후보는 넘기지 않는다
    assert set(run.broker.stock_quotes) == {winner}  # 후보 전부가 아니라 뽑힌 종목만 조회
    assert [(o["ticker"], o["side"]) for o in run.broker.orders.values()] == [("069500", "sell"), (winner, "buy")]


def test_kospi_universe_settings_are_checked_at_start():
    strategy = {"name": "momentum", "universe": "kospi", "liquid_top": 200}
    for wrong in ({**strategy, "universe": "kosdaq"}, {**strategy, "tickers": ["091160"]}, {**strategy, "liquid_top": 0}):
        with pytest.raises(ValueError):
            KisServices("demo", {"strategy": wrong, "execution": IOC}, broker=object())
    with pytest.raises(ValueError, match="max_nav_gap"):  # iNAV 한도를 둔 채로는 주식 주문이 모두 막힌다
        KisServices("demo", {"strategy": strategy, "execution": {**IOC, "max_nav_gap": 0.005}}, broker=object())
    assert KisServices("demo", {"strategy": strategy, "execution": IOC}, broker=object()).liquid_top == 200


def gate_results(run):
    return {ticker: json.loads(reasons) for ticker, reasons in run.query("SELECT ticker, gate_result FROM order_plans")}


# --- 정상 흐름

def test_plan_goes_from_prices_to_gate_without_orders(flow):
    run = flow("plan")
    assert run.status == "ok", run.reason
    assert run.query("SELECT ticker, target_weight FROM targets ORDER BY ticker") == [
        (LOSER, 0.0), (WINNERS[0], 0.4), (WINNERS[1], 0.4)]
    assert gate_results(run) == {ticker: [] for ticker in WINNERS}
    assert not run.broker.orders and run.alerts == ["[plan] 계획 2건 저장 (주문 전송 없음)"]


def test_trade_sells_then_buys_and_reconciles(flow):
    run = flow(cash=1_200_000, held={LOSER: 5})
    assert run.status == "ok", run.reason
    assert [(o["ticker"], o["side"]) for o in run.broker.orders.values()] == [
        (LOSER, "sell"), (WINNERS[0], "buy"), (WINNERS[1], "buy")]
    filled = run.query("SELECT p.ticker, sum(f.quantity) FROM fills f JOIN orders o ON o.id=f.order_id "
                       "JOIN order_plans p USING(plan_id) WHERE p.side='buy' GROUP BY p.ticker")
    assert dict(filled) == {t: q for t, q in run.broker.held.items() if q}
    assert run.broker.cash >= 0 and set(run.broker.order_types) == {"ioc_limit"}
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]


def test_named_strategy_dict_rebalances_five_etfs(flow, monkeypatch):
    names = {LOSER: "KODEX 반도체", WINNERS[0]: "KODEX 증권", WINNERS[1]: "KODEX 건설",
             "069500": "KODEX 200", "102110": "TIGER 200", "123450": "가상 ETF"}
    selected = list(names)[1:]
    monkeypatch.setitem(SETTINGS["strategy"], "tickers", list(names))
    monkeypatch.setattr("test_services.CLOSES", pd.DataFrame(10_000, index=CLOSES.index, columns=list(names)))
    monkeypatch.setattr(services_module, "load_strategy",
                        lambda name: lambda *args, **kwargs: {names[ticker]: 0.2 for ticker in selected})
    monkeypatch.setattr(FdrFetcher, "etf_listing", staticmethod(lambda: pd.DataFrame({
        "ticker": list(names), "name": list(names.values()),
    })))
    run = flow(cash=1_200_000, held={LOSER: 5}, execution={**IOC, "limit_band": 0.02})
    assert run.status == "ok", run.reason
    assert run.query("SELECT ticker,target_weight FROM targets ORDER BY ticker") == [
        (ticker, 0 if ticker == LOSER else 0.2) for ticker in sorted(names)
    ]
    assert [(o["ticker"], o["side"]) for o in run.broker.orders.values()] == [
        (LOSER, "sell"), *((ticker, "buy") for ticker in sorted(selected)),
    ]
    assert run.broker.held[LOSER] == 0
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]


@pytest.mark.parametrize(("weights", "version"), [
    ({"없는 ETF": 0.2}, "named-v1"),
    ({"KODEX 반도체": Decimal("1.00000000000000000001")}, "named-v1"),
    ({"KODEX 반도체": -0.1}, "named-v1"),
    ({"KODEX 반도체": True}, "named-v1"),
    ({"KODEX 반도체": 0.2}, None),
])
def test_invalid_named_strategy_dict_blocks_orders(flow, monkeypatch, weights, version):
    monkeypatch.setitem(SETTINGS["strategy"], "version", version)
    monkeypatch.setattr(services_module, "load_strategy", lambda name: lambda *args, **kwargs: weights)
    monkeypatch.setattr(FdrFetcher, "etf_listing", staticmethod(lambda: pd.DataFrame({
        "ticker": [LOSER], "name": ["KODEX 반도체"],
    })))
    run = flow(held={LOSER: 5})
    assert run.reason == "TARGETS_INVALID"
    assert not run.broker.orders and run.broker.held[LOSER] == 5


def test_holding_outside_candidates_is_sold(flow):
    run = flow(held={"069500": 3})
    assert run.status == "ok", run.reason
    assert run.broker.held["069500"] == 0


# --- 비정상 입력: 어디서 막히고 무엇을 알리는가

def test_changed_params_do_not_match_pinned_version(flow, monkeypatch):
    monkeypatch.setitem(SETTINGS["strategy"], "params", {"lookback": 10})
    assert flow("plan").reason == "TARGETS_INVALID"


def test_weight_sum_of_exactly_one_passes(flow):
    assert flow("plan", weights={LOSER: 0, WINNERS[0]: 0.5, WINNERS[1]: 0.5}).status == "ok"


@pytest.mark.parametrize("mode", ["plan", "trade"])
def test_weight_sum_over_one_stops_before_planning(flow, mode):
    run = flow(mode, weights={LOSER: 0, WINNERS[0]: 0.7, WINNERS[1]: 0.5})
    assert run.reason == "TARGETS_INVALID" and run.alerts == ["[skip] TARGETS_INVALID"]
    assert run.query("SELECT count(*) FROM order_plans") == [(0,)]


OVER_BUDGET = dict(cash=1_000_000, held={LOSER: 5}, plans=[
    {"ticker": LOSER, "side": "sell", "quantity": 5, "limit_price": None},
    *({"ticker": t, "side": "buy", "quantity": int(900_000 / CLOSES.loc["2026-10-26", t]), "limit_price": None}
      for t in WINNERS)])


def test_oversized_target_plan_is_caught_by_gate_in_plan_mode(flow):
    run = flow("plan", **OVER_BUDGET)
    assert "TARGET_QUANTITY_LIMIT" in gate_results(run)[WINNERS[1]]
    assert run.alerts == ["[plan] 계획 3건 저장 (주문 전송 없음)", "[skip] PLAN_GATE_BLOCKED"]


def test_wrong_target_quantity_blocks_trade_before_selling(flow):
    run = flow(**OVER_BUDGET)
    assert (run.status, run.reason) == ("skipped", "PLAN_GATE_BLOCKED")
    assert not run.broker.orders
    assert run.alerts[-1] == "[skip] PLAN_GATE_BLOCKED"


def test_missing_last_close_blocks_orders(flow, monkeypatch):
    monkeypatch.setattr(FdrFetcher, "extract_data", staticmethod(lambda query: raw_bars(query).iloc[:-1]))
    run = flow()
    assert run.reason == "DATA_INVALID" and not run.broker.orders
    assert run.query("SELECT count(*) FROM order_plans") == [(0,)]


# --- KIS 응답과 체결

def test_rejected_order_does_not_block_next_run(flow):
    assert flow(error=KisError("거절")).reason == "ORDER_REJECTED"
    assert flow("plan").reason != "UNRESOLVED_ORDERS"


def test_order_that_never_reached_kis_does_not_block_next_run(flow):
    run = flow(error=KisUnknown("응답 없음"))
    # 멈춘 직후에는 접수 안 됨으로 정하지 않고 다음 실행을 막는다. 5분이 지난 뒤의 settle이 정한다
    assert run.reason == "ORDER_UNKNOWN" and run.query("SELECT status FROM orders") == [("unknown",)]
    assert run.elapsed < timedelta(minutes=3)  # 2분 확인을 멈추면서 되풀이하지 않는다
    assert flow("plan", start=MONDAY + timedelta(minutes=3)).reason == "UNRESOLVED_ORDERS"
    assert flow("settle", start=MONDAY + timedelta(minutes=5)).status == "ok"
    assert run.query("SELECT status FROM orders") == [("rejected",)]
    assert flow("plan").reason != "UNRESOLVED_ORDERS"


def test_order_that_appears_late_is_cancelled_by_settle(flow, monkeypatch):
    with monkeypatch.context() as hidden:
        broken("place", LOST, accepted=True)(hidden)
        hidden.setattr(KisDouble, "find_orders", lambda self, ticker, side, day: [])
        run = flow(execution=BEST, fill=lambda n, qty: 0)
    assert run.reason == "ORDER_UNKNOWN" and run.broker.open_qty() > 0
    assert flow("settle", broker=run.broker, start=MONDAY + timedelta(minutes=3)).status == "ok"
    assert run.broker.open_qty() == 0


def test_unfilled_order_is_cancelled_at_order_window_end(flow):
    run = flow(execution=BEST, start=MONDAY.replace(minute=5), fill=lambda n, qty: 0)
    assert (run.status, run.reason) == ("failed", "OUTSIDE_ORDER_WINDOW")
    assert run.query("SELECT kind FROM orders ORDER BY id") == [("new",), ("revise",), ("cancel",)]
    assert run.elapsed <= timedelta(minutes=5, seconds=10)


@pytest.mark.parametrize("stop,limit,start,kinds,reason", [
    (True, 30, MONDAY, ["new", "cancel"], "ORDER_GATE_BLOCKED"),
    (False, 2, MONDAY, ["new", "revise", "cancel"], "ORDER_GATE_BLOCKED"),
    (False, 30, MONDAY.replace(minute=6, second=55), ["new", "cancel"], "OUTSIDE_ORDER_WINDOW"),
], ids=["stop", "daily-limit", "deadline"])
def test_revise_is_checked_again_right_before_sending(flow, monkeypatch, tmp_path, stop, limit, start, kinds, reason):
    quote, track = KisDouble.quote, KisServices.track

    def slow_quote(self, ticker):  # 정정 직전의 시세 조회에 20초(KIS 2회 × 시간 제한 10초)가 걸린다
        if self.orders:
            self.sleep(20)
            if stop:
                (tmp_path / "STOP").touch()
        return quote(self, ticker)

    def track_with_sleep(self, *args):
        self.broker.sleep = self.sleep
        return track(self, *args)
    monkeypatch.setattr(KisDouble, "quote", slow_quote)
    monkeypatch.setattr(KisServices, "track", track_with_sleep)
    monkeypatch.setitem(SETTINGS, "max_daily_orders", limit)
    run = flow(execution=BEST, start=start, fill=lambda n, qty: 0)
    assert [kind for (kind,) in run.query("SELECT kind FROM orders ORDER BY id")] == kinds
    # 잔량 취소를 확정한 뒤 다음 종목을 검사하므로 중단 이유는 그때의 STOP/한도/마감이다.
    assert (run.status, run.reason) == ("failed", reason) and run.broker.open_qty() == 0


def test_blank_remaining_quantity_is_not_taken_as_finished(flow, monkeypatch):
    real = KisDouble.fills
    monkeypatch.setattr(KisDouble, "fills", lambda self, no: {**real(self, no), "remaining_qty": 0})  # 공란은 0으로 읽힌다
    run = flow(execution=BEST, fill=lambda n, qty: 0)
    # 잔량 0만으로는 완료하지 않고 실제 취소를 확인한 뒤 다음 종목으로 이동한다.
    assert run.status == "ok" and run.broker.open_qty() == 0
    assert run.query("SELECT kind FROM orders ORDER BY id") == [("new",), ("cancel",), ("new",), ("cancel",)]


def test_order_rejected_by_the_exchange_can_be_retried_after_manual_restart(flow, monkeypatch):
    real = KisDouble.fills

    def rejected(self, no):
        order = self.orders[no]
        order.update(remaining_qty=0, cancelled_qty=0, rejected_qty=order["qty"])
        return real(self, no)

    with monkeypatch.context() as patched:
        patched.setattr(KisDouble, "fills", rejected)
        run = flow(fill=lambda n, qty: 0)
    assert run.reason == "ORDER_REJECTED" and not run.elapsed and run.broker.open_qty() == 0
    assert run.query("SELECT kind,status,broker_rejected FROM orders ORDER BY id") == [("new", "accepted", 1)]
    run.broker.fill = lambda n, qty: qty
    resumed = flow(broker=run.broker)
    assert resumed.status == "ok", resumed.reason
    assert [o["ticker"] for o in resumed.broker.orders.values()] == [WINNERS[0], WINNERS[0], WINNERS[1]]


def test_one_failed_fill_query_does_not_stop_the_run(flow, monkeypatch):
    fills, failed = KisDouble.fills, []

    def once(self, order_no):
        if not failed:
            failed.append(order_no)
            raise KisUnknown("응답 없음")
        return fills(self, order_no)
    monkeypatch.setattr(KisDouble, "fills", once)
    assert flow().status == "ok" and failed


@pytest.mark.parametrize("execution", [IOC, BEST], ids=["ioc_limit", "best_limit"])
def test_unfilled_order_is_cancelled_even_if_fill_queries_keep_failing(flow, monkeypatch, execution):
    def fail(self, order_no):
        raise KisUnknown("응답 없음")
    monkeypatch.setattr(KisDouble, "fills", fail)
    monkeypatch.setattr(KisDouble, "find_orders", lambda self, ticker, side, day: fail(self, None))
    run = flow(execution=execution, fill=lambda n, qty: 0)
    assert run.reason == "ORDER_NOT_FULLY_FILLED" and [o["remaining_qty"] for o in run.broker.orders.values()] == [0]
    assert flow("plan").reason == "UNRESOLVED_ORDERS"  # 취소를 확인하지 못했으므로 사람이 볼 때까지 막는다


# --- 멈출 때와 다시 시작할 때 남은 주문 정리

def broken(name, error, *, accepted=False, times=99):
    """KisDouble.<name>이 times번까지 error를 낸다. accepted면 KIS에는 반영된 뒤 응답만 잃는다."""
    def patch(monkeypatch):
        real, left = getattr(KisDouble, name), [times]

        def method(self, *args):
            if not left[0]:
                return real(self, *args)
            left[0] -= 1
            if accepted:
                real(self, *args)
            raise error
        monkeypatch.setattr(KisDouble, name, method)
    return patch


def zero_amount(monkeypatch):
    real = KisDouble.fills
    monkeypatch.setattr(KisDouble, "fills", lambda self, no: {**real(self, no), "filled_amt": 0})


def broken_quote_before_revise(monkeypatch):
    real = KisDouble.quote
    monkeypatch.setattr(KisDouble, "quote", lambda self, ticker: {}["price"] if self.orders else real(self, ticker))


def broken_order_alert(monkeypatch):
    real = Notifier.send

    def send(self, event, message):
        if message.endswith("요청 접수"):
            raise RuntimeError("알림 오류")
        return real(self, event, message)
    monkeypatch.setattr(Notifier, "send", send)


LOST, REFUSED, CHANGED = KisUnknown("응답 없음"), KisError("거절"), KeyError("필드 이름")


FAULTS = {  # 이름: (장애, 중단 사유)
    "fills-changed": (broken("fills", CHANGED), "INTERNAL_ERROR:KeyError"),
    "zero-amount": (zero_amount, "INTERNAL_ERROR:ValueError"),
    "quote-broken": (broken_quote_before_revise, "INTERNAL_ERROR:KeyError"),
    "alert-broken": (broken_order_alert, "INTERNAL_ERROR:RuntimeError"),
    "ctrl-c": (broken("fills", KeyboardInterrupt()), "INTERRUPTED"),
}
REVISE_FAULTS = {  # 정정·취소 요청은 최유리지정가에서만 나간다
    "revise-lost": (broken("revise", LOST, accepted=True), "ORDER_NOT_FULLY_FILLED"),
    "revise-not-sent": (broken("revise", LOST), "ORDER_NOT_FULLY_FILLED"),
    "cancel-lost": (broken("cancel", LOST, accepted=True), "ORDER_NOT_FULLY_FILLED"),
    "cancel-not-sent": (broken("cancel", LOST, times=1), "ORDER_NOT_FULLY_FILLED"),
    "cancel-refused": (broken("cancel", REFUSED, times=1), "ORDER_NOT_FULLY_FILLED"),
    "revise-changed": (broken("revise", CHANGED, accepted=True), "INTERNAL_ERROR:KeyError"),
}


@pytest.mark.parametrize("execution,patch,reason", [
    *(pytest.param(IOC, *fault, id=f"ioc_limit-{name}") for name, fault in FAULTS.items()),
    *(pytest.param(BEST, *fault, id=f"best_limit-{name}") for name, fault in (FAULTS | REVISE_FAULTS).items()),
])
def test_nothing_is_left_open_however_the_run_stops(flow, monkeypatch, execution, patch, reason):
    with monkeypatch.context() as patched:
        patch(patched)
        run = flow(execution=execution, fill=lambda n, qty: 5 if n == 1 else 0)
    assert run.reason == reason and run.alerts[-1] == f"[error] {reason}"
    assert run.broker.orders and run.broker.open_qty() == 0
    assert run.query("SELECT sum(quantity) FROM fills") == [(5,)]  # 정리하면서 체결도 빠짐없이 기록한다
    assert flow("plan", broker=run.broker).reason != "UNRESOLVED_ORDERS"


@pytest.mark.parametrize("name", ["cancel", "find_orders"])
def test_next_run_is_blocked_when_cleanup_cannot_be_confirmed(flow, monkeypatch, name):
    with monkeypatch.context() as patched:
        broken("cancel", REFUSED)(patched)
        broken(name, REFUSED)(patched)
        run = flow(execution=BEST, fill=lambda n, qty: 0)
        assert run.broker.open_qty() > 0 and not any("정리 완료" in alert for alert in run.alerts)
        again = flow("settle", broker=run.broker)
        assert (again.status, again.reason) == ("failed", "UNRESOLVED_ORDERS")


def test_order_is_cancelled_even_if_db_cannot_be_written(flow, monkeypatch):
    real = rebalance.db.record_order_request

    def locked(*args, kind="new"):  # 신규 주문을 기록한 뒤부터 DB에 쓸 수 없다
        if kind == "new" and len(args) == 3:
            return real(*args)
        raise sqlite3.OperationalError("database is locked")
    with monkeypatch.context() as patched:
        patched.setattr(rebalance.db, "record_fill", locked)
        patched.setattr(rebalance.db, "record_order_request", locked)
        run = flow(execution=BEST, fill=lambda n, qty: 5)
    assert run.reason == "INTERNAL_ERROR:OperationalError" and run.broker.open_qty() == 0
    assert flow("settle", broker=run.broker).status == "ok" and run.query("SELECT sum(quantity) FROM fills") == [(5,)]
    assert run.query("SELECT kind, status, order_no FROM orders") == [  # 기록 없이 보낸 취소도 KIS 목록을 보고 채운다
        ("new", "accepted", "N1"), ("cancel", "accepted", "N1-C")]


def test_stop_inside_a_transaction_still_records_the_cancel(flow, monkeypatch):
    def stop(broker, connection, *args):
        connection.execute("BEGIN")
        raise KeyboardInterrupt
    with monkeypatch.context() as patched:
        patched.setattr("khuda_quant.kis.services.fill_tracker._track", stop)
        run = flow(execution=BEST, fill=lambda n, qty: 5)
    assert run.query("SELECT status, skip_reason FROM runs") == [("failed", "INTERRUPTED")]
    assert run.query("SELECT kind, status FROM orders ORDER BY id") == [("new", "accepted"), ("cancel", "accepted")]


def test_interrupted_revise_is_not_recorded_as_the_cancel_that_replaced_it(flow, monkeypatch):
    with monkeypatch.context() as patched:
        broken("revise", KeyboardInterrupt())(patched)
        run = flow(execution=BEST, fill=lambda n, qty: 5)
    assert run.reason == "INTERRUPTED" and run.broker.open_qty() == 0
    assert run.query("SELECT kind, status, order_no FROM orders ORDER BY id") == [
        ("new", "accepted", "N1"), ("revise", "rejected", None), ("cancel", "accepted", "N1-C")]


def test_stop_inside_a_transaction_before_orders_still_records_the_run(flow, monkeypatch):
    def stop(run, **options):
        run.connection.execute("BEGIN")
        raise KeyboardInterrupt
    monkeypatch.setattr(rebalance._Run, "account", stop)
    assert flow().query("SELECT status, skip_reason FROM runs") == [("failed", "INTERRUPTED")]


def test_failure_is_alerted_even_if_run_cannot_be_recorded(flow, monkeypatch):
    alerts, send = [], Notifier.send
    monkeypatch.setattr(Notifier, "send", lambda self, event, message: alerts.append((event, message)) or send(self, event, message))

    def locked(*args):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(rebalance.db, "finish_run", locked)
    with pytest.raises(sqlite3.OperationalError):
        flow(error=KisError("거절"))
    assert alerts[-1] == ("error", "ORDER_REJECTED")


@pytest.fixture(params=[IOC, BEST], ids=["ioc_limit", "best_limit"])
def killed(flow, monkeypatch, request):
    """정리할 틈 없이 죽은 실행(kill -9, 정전): 일부 체결된 주문의 기록이 끝나지 않은 채 남는다."""
    with monkeypatch.context() as patched:
        patched.setattr(KisServices, "settle", lambda self, connection, cancel: None)
        patched.setattr("khuda_quant.kis.services.fill_tracker.track", broken_track)
        run = flow(execution=request.param, fill=lambda n, qty: 5)
    # 최유리지정가는 잔량이 KIS에 열려 있고, IOC지정가는 잔량이 이미 취소돼 기록만 남는다
    assert (run.broker.open_qty() > 0) == (request.param is BEST)
    run.execution = request.param
    return run


def broken_track(*args, **kwargs):
    raise RuntimeError("죽음")


def test_settle_mode_cleans_up_after_order_window(flow, killed):
    run = flow("settle", start=MONDAY.replace(minute=12), broker=killed.broker, execution=killed.execution)
    assert run.status == "ok" and run.alerts == ["[order] 미완료 주문 정리 완료 (KIS에 남은 수량 없음)"]
    assert killed.broker.open_qty() == 0 and len(killed.broker.orders) == 1  # 새 주문은 내지 않는다
    assert killed.query("SELECT sum(quantity) FROM fills") == [(5,)]
    assert killed.query("SELECT status FROM reconciliations") == [("resolved",)]
    assert flow("settle", broker=killed.broker, execution=killed.execution).alerts == []  # 정리할 것이 없으면 조용히 끝난다


def test_plan_mode_never_cancels(flow, killed):
    left = killed.broker.open_qty()
    run = flow("plan", broker=killed.broker, execution=killed.execution)
    # 잔량이 열려 있으면 조회만 하는 plan은 취소하지 못해 멈춘다.
    # IOC지정가는 잔량이 없어 체결만 복원하고, 같은 날 주문한 종목이라 새 계획이 막힌다
    assert run.reason == ("UNRESOLVED_ORDERS" if left else "PLAN_GATE_BLOCKED")
    assert killed.broker.open_qty() == left and not killed.broker.cancels
    assert left or run.query("SELECT sum(quantity) FROM fills") == [(5,)]


def test_trade_cleans_up_first(flow, killed):
    run = flow(broker=killed.broker, execution=killed.execution)
    assert killed.broker.open_qty() == 0
    assert "[order] 이전 주문·체결 복원 및 잔고 대조 완료" in run.alerts


def test_plan_and_trade_leave_unrelated_unknown_order_unresolved(flow, monkeypatch):
    with monkeypatch.context() as patched:
        patched.setattr(KisServices, "settle", lambda self, connection, cancel: None)
        broken("place", LOST, accepted=True, times=1)(patched)
        run = flow(fill=lambda n, qty: 0)
    assert run.reason == "ORDER_UNKNOWN" and len(run.broker.orders) == 1
    run.broker.orders["N1"]["order_time"] = "145900"  # 요청 시각과 일치하지 않음
    for mode in ("plan", "trade"):
        resumed = flow(mode, broker=run.broker)
        assert resumed.reason == "UNRESOLVED_ORDERS"
        assert resumed.query("SELECT status FROM orders") == [("unknown",)]
        assert len(run.broker.orders) == 1 and not run.broker.cancels


def test_balance_mismatch_is_recorded_and_alerted(flow):
    run = flow(lost=1)
    assert run.reason == "BALANCE_MISMATCH" and "[mismatch] 잔고 불일치 2건 확인 필요" in run.alerts
    [(status, differences)] = run.query("SELECT status, differences FROM reconciliations")
    assert status == "open" and [d["difference"] for d in json.loads(differences)] == [-1, -1]


def test_connection_failure_is_recorded_and_alerted(tmp_path, monkeypatch):
    def refuse(env):
        raise RuntimeError("인증 실패")
    monkeypatch.setattr(services_module, "KisBroker", refuse)
    monkeypatch.setattr(services_module, "HISTORY_DAYS", 55)
    monkeypatch.setattr(FdrFetcher, "extract_data", staticmethod(raw_bars))
    alerts = []
    result = rebalance.run_rebalance(
        KisServices("demo", SETTINGS), settings=SETTINGS, db_path=tmp_path / "t.sqlite3", lock_path=tmp_path / "lock",
        stop_path=tmp_path / "STOP", clock=lambda: MONDAY, notifier=Notifier(environ={}, output=alerts.append))
    assert result.status == "failed" and alerts == ["[error] INTERNAL_ERROR:RuntimeError"]


# --- 실행 보고: 실행이 DB에 남긴 기록을 알림 한 건의 글로

def report_of(tmp_path):
    with closing(sqlite3.connect(tmp_path / "t.sqlite3")) as connection:
        run_id = connection.execute("SELECT run_id FROM runs").fetchone()[0]
        return run_id, run_report(connection, run_id, "paper trade")


def test_run_report_lists_plans_orders_and_fills_of_the_run(flow, tmp_path):
    flow(cash=1_200_000, held={LOSER: 5})
    run_id, report = report_of(tmp_path)
    assert report.splitlines() == [
        f"실행 {run_id[:6]} paper trade ok",
        "목표 091160 0.0%, 102970 40.0%, 117700 40.0%",
        "091160 매도 5주 @102,060 done | 체결 5주 평균 103,090원",
        "  15:00:00 new accepted 번호 확인 필요",  # 대역의 주문번호(N1)는 숫자가 아니라서 이렇게 나온다
        "102970 매수 47주 @14,505 done | 체결 47주 평균 14,365원",
        "  15:00:00 new accepted 번호 확인 필요",
        "117700 매수 113주 @6,125 done | 체결 113주 평균 6,065원",
        "  15:00:00 new accepted 번호 확인 필요",
        "잔고 대조 차이 0건",
    ]
    assert redact(report, {}) == report  # 금액·시각이 계좌번호 가림(8자리 숫자)에 걸리지 않는다


def test_run_report_shows_why_plans_were_blocked(flow, tmp_path):
    flow(nav_gap=0.01)
    run_id, report = report_of(tmp_path)
    assert report.splitlines()[0] == f"실행 {run_id[:6]} paper trade skipped PLAN_GATE_BLOCKED"
    assert "102970 매수 55주 @14,505 blocked (NAV_GAP_LIMIT)" in report


# --- 실행 진입점

def test_cli_connects_adapter_for_selected_env(tmp_path, monkeypatch):
    seen = {}

    def capture(services, **options):
        seen.update(services=services, **options)
        return rebalance.RunResult("run", "ok")
    monkeypatch.setattr(rebalance, "run_rebalance", capture)
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(SETTINGS), encoding="utf-8")
    assert rebalance.main(["--settings", str(path), "--db", str(tmp_path / "t.sqlite3")]) == 0
    assert isinstance(seen["services"], KisServices) and seen["services"].broker_env == "demo" and seen["mode"] == "plan"


def test_cli_sends_run_report_and_warning_logs_when_listed(tmp_path, capsys):
    settings = yaml.safe_load((ROOT / "tests/fixtures/week2_operations.yaml").read_text(encoding="utf-8"))
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({**settings, "notify": {"on": ["run_report", "log"]}}, allow_unicode=True), encoding="utf-8")
    try:
        assert rebalance.main(["--input", str(ROOT / "tests/fixtures/week2_operations.json"), "--settings", str(path),
                               "--db", str(tmp_path / "t.sqlite3")]) == 0
        logging.warning("KIS 주문 거절: %s", "주문가능금액 초과")
    finally:  # main이 건 처리기를 다음 테스트에 남기지 않는다
        for handler in [h for h in logging.root.handlers if isinstance(h, LogAlerts)]:
            logging.root.removeHandler(handler)
    out = capsys.readouterr().out
    assert "[run_report] 실행 " in out and " paper plan ok\n" in out and "000002 매수 1주 @15,000 planned" in out
    assert "[log] KIS 주문 거절: 주문가능금액 초과" in out


@pytest.mark.parametrize("change", [
    {"strategy": None}, {"strategy": {"name": "momentum", "tickers": [102970]}},  # 따옴표가 없으면 숫자로 읽힌다
    {"execution": {"order_type": "limit"}},
])
def test_cli_rejects_settings_adapter_cannot_use(tmp_path, change):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({**SETTINGS, **change}), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        rebalance.main(["--settings", str(path)])
    assert exc.value.code == 2


def test_paper_only_settings_reject_live_before_connecting(tmp_path, monkeypatch):
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(SETTINGS), encoding="utf-8")
    monkeypatch.setattr(services_module, "KisBroker", lambda *_: pytest.fail("실전 접속 금지"))
    with pytest.raises(SystemExit) as exc:
        rebalance.main(["--settings", str(path), "--env", "live"])
    assert exc.value.code == 2


def test_missing_configured_target_blocks_before_liquidating_holding(flow):
    run = flow(held={WINNERS[0]: 5}, weights={LOSER: 0, WINNERS[1]: 0.4})
    assert run.reason == "TARGETS_INVALID" and not run.broker.orders


def test_configured_candidates_are_used_in_operations(flow, tmp_path, monkeypatch):
    candidate_file = tmp_path / "candidates.csv"
    pd.DataFrame([{"ticker": ticker, "as_of": "2026-10-23", "passes": ticker != WINNERS[0],
                   "megacap_weight": 0.1} for ticker in SETTINGS["strategy"]["tickers"]]).to_csv(
        candidate_file, index=False)
    monkeypatch.setitem(SETTINGS["strategy"], "candidates_file", str(candidate_file))
    run = flow("plan")
    assert run.status == "ok"
    assert (WINNERS[0], 0.0) in run.query("SELECT ticker,target_weight FROM targets")


@pytest.mark.parametrize("mode", ["trade", "settle"])
def test_live_orders_are_not_touched_without_confirmation(mode, capsys):
    with pytest.raises(SystemExit):
        rebalance.main(["--env", "live", "--mode", mode])
    assert "--confirm-live" in capsys.readouterr().err.splitlines()[-1]
    with pytest.raises(ValueError, match="--confirm-live"):
        rebalance.run_rebalance(None, settings={}, db_path=None, lock_path=None, stop_path=None, env="live", mode=mode)


# --- 3주차 운영 회귀 테스트

def test_fill_completed_by_revise_continues(flow):
    run = flow(execution=BEST, fill=lambda n, qty: qty // 2 if n == 1 else qty)
    assert run.status == "ok"
    assert ("revise", "accepted") in run.query("SELECT kind,status FROM orders")
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]
    assert all(quantity == filled for quantity, filled in run.query(
        "SELECT p.quantity,sum(f.quantity) FROM order_plans p JOIN orders o USING(plan_id) "
        "JOIN fills f ON f.order_id=o.id GROUP BY p.plan_id"))
    [(reason, stage, kind, quantity)] = run.query(
        "SELECT d.reason, c.stage, o.kind, d.quantity FROM kpi_order_dispatches d "
        "JOIN kpi_order_checks c USING (check_id) JOIN orders o ON o.id=d.prior_order_id "
        "WHERE d.reason='revise_remainder'"
    )
    assert (reason, stage, kind) == ("revise_remainder", "revise", "new") and quantity > 0


def test_best_limit_policy_is_accepted(flow):
    run = flow(execution={"order_type": "best_limit"})
    assert run.status == "ok" and set(run.broker.order_types) == {"best_limit"}


@pytest.mark.parametrize("blocked_ticker", WINNERS)
def test_buy_checks_available_cash_for_the_order_ticker(flow, monkeypatch, blocked_ticker):
    seen = []

    def cash_available(self, ticker):
        seen.append(ticker)
        return 0 if ticker == blocked_ticker else self.cash

    monkeypatch.setattr(KisDouble, "cash_available", cash_available)
    run = flow()
    assert (run.status, run.reason) == ("failed", "ORDER_GATE_BLOCKED")
    assert blocked_ticker in seen
    assert "INSUFFICIENT_CASH" in gate_results(run)[blocked_ticker]
    bought = {order["ticker"] for order in run.broker.orders.values() if order["side"] == "buy"}
    assert blocked_ticker not in bought
    assert bought == (set() if blocked_ticker == WINNERS[0] else {WINNERS[0]})


def test_first_order_is_blocked_when_price_is_far_from_nav(flow):
    run = flow(nav_gap=0.01)
    assert run.reason == "PLAN_GATE_BLOCKED" and not run.broker.orders
    assert all("NAV_GAP_LIMIT" in reasons for reasons in gate_results(run).values())


def nav_gaps_for(monkeypatch, gaps, *, after=0):
    """특정 종목의 시세 조회에만 괴리율을 넣는다. after로 최초 계획/전송/정정 시점을 구분한다."""
    original = KisDouble.quote
    calls = {}

    def quote(broker, ticker):
        result = original(broker, ticker)
        calls[ticker] = calls.get(ticker, 0) + 1
        if ticker in gaps and calls[ticker] > after:
            result["nav_gap"] = gaps[ticker]
        return result

    monkeypatch.setattr(KisDouble, "quote", quote)


@pytest.mark.parametrize("mode", ["plan", "trade"])
@pytest.mark.parametrize("gap", [0.006, -0.006])
@pytest.mark.parametrize("deferred", WINNERS)
def test_nav_gap_defers_only_the_affected_buy(flow, monkeypatch, mode, gap, deferred):
    allowed = next(ticker for ticker in WINNERS if ticker != deferred)
    nav_gaps_for(monkeypatch, {deferred: gap})
    run = flow(mode)
    assert run.status == "ok", run.reason
    assert gate_results(run) == {deferred: ["NAV_GAP_LIMIT"], allowed: []}
    assert run.query(f"SELECT status FROM order_plans WHERE ticker='{deferred}'") == [("blocked",)]
    assert run.alerts.count(f"[skip] {deferred} buy 보류 NAV_GAP_LIMIT") == 1
    assert dict(run.query("SELECT ticker,target_weight FROM targets")) == {LOSER: 0, **dict.fromkeys(WINNERS, 0.4)}
    if mode == "trade":
        assert set(order["ticker"] for order in run.broker.orders.values()) == {allowed}
        assert run.query("SELECT status FROM reconciliations") == [("resolved",)]
        price = run.broker._price(allowed)
        assert run.broker.held[allowed] == 800_000 // price  # 목표 80만원을 내림한 수량까지만 산다
    else:
        assert not run.broker.orders


def test_nav_gap_sell_leaves_position_and_buys_use_actual_cash(flow, monkeypatch):
    nav_gaps_for(monkeypatch, {LOSER: 0.006})
    spend = 3 * int(CLOSES.loc[pd.Timestamp(MONDAY.date()), WINNERS[0]]) + 2 * int(
        CLOSES.loc[pd.Timestamp(MONDAY.date()), WINNERS[1]])
    run = flow(held={LOSER: 10}, cash=cash_to_buy(spend))
    assert run.status == "ok", run.reason
    assert run.broker.held == {LOSER: 10, WINNERS[0]: 3, WINNERS[1]: 2}
    assert run.broker.cash == cash_to_buy(spend) - spend
    assert gate_results(run)[LOSER] == ["NAV_GAP_LIMIT"]
    assert all(order["side"] == "buy" for order in run.broker.orders.values())
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]


@pytest.mark.parametrize("mode", ["plan", "trade"])
def test_nav_deferred_buy_does_not_reserve_other_symbols_cash(flow, monkeypatch, mode):
    first, second = WINNERS
    nav_gaps_for(monkeypatch, {LOSER: 0.006, first: -0.006})
    # 처음 계산은 첫 후보의 3주에만 현금을 배정한다. 보류 뒤 두 번째 후보에게 실제 현금을 배정한다.
    spend = 3 * int(CLOSES.loc[pd.Timestamp(MONDAY.date()), first])
    cash = cash_to_buy(spend)
    run = flow(mode, held={LOSER: 10}, cash=cash)
    assert run.status == "ok", run.reason
    quantity = spend // run.broker._price(second)
    assert run.query(f"SELECT quantity,status FROM order_plans WHERE ticker='{second}'") == [
        (quantity, "done" if mode == "trade" else "planned")]
    assert run.query(f"SELECT quantity,status FROM order_plans WHERE ticker='{first}'") == [(3, "blocked")]
    assert run.query("SELECT s.quantity, s.reference_price FROM kpi_initial_plans s JOIN order_plans p USING (plan_id) "
                     f"WHERE p.ticker='{second}'") == [(0, run.broker._price(second))]
    assert run.broker.held[LOSER] == 10
    if mode == "trade":
        assert run.broker.held[second] == quantity
        assert run.broker.cash == cash - quantity * run.broker._price(second)
        assert {order["ticker"] for order in run.broker.orders.values()} == {second}
    else:
        assert not run.broker.orders


def test_zero_quantity_buy_is_nav_checked_when_cash_becomes_available(flow, monkeypatch):
    first, second = WINNERS
    nav_gaps_for(monkeypatch, {second: 0.006})
    cash = cash_to_buy(3 * int(CLOSES.loc[pd.Timestamp(MONDAY.date()), first]))
    run = flow(held={LOSER: 10}, cash=cash)
    assert run.status == "ok", run.reason
    [(quantity, status)] = run.query(f"SELECT quantity,status FROM order_plans WHERE ticker='{second}'")
    assert quantity > 0 and status == "blocked"
    assert {order["ticker"] for order in run.broker.orders.values()} == {LOSER, first}
    assert gate_results(run)[second] == ["NAV_GAP_LIMIT"]


def test_recalculated_buy_with_unknown_tradability_still_blocks(flow, monkeypatch):
    first, second = WINNERS
    original = KisDouble.quote

    def quote(broker, ticker):
        result = original(broker, ticker)
        if ticker == second:
            result.update(nav_gap=0.006, halted=None)
        return result

    monkeypatch.setattr(KisDouble, "quote", quote)
    cash = cash_to_buy(3 * int(CLOSES.loc[pd.Timestamp(MONDAY.date()), first]))
    run = flow(held={LOSER: 10}, cash=cash)
    assert run.reason == "BUY_GATE_BLOCKED", run.reason
    assert {order["ticker"] for order in run.broker.orders.values()} == {LOSER}
    assert "TRADABILITY_UNKNOWN" in gate_results(run)[second]


@pytest.mark.parametrize("deferred", [LOSER, *WINNERS])
def test_nav_gap_crossing_at_submission_defers_only_that_symbol(flow, monkeypatch, deferred):
    # 계획에서는 정상이고 최초 주문 바로 전 조회에서만 괴리율이 한도를 벗어난다.
    nav_gaps_for(monkeypatch, {deferred: -0.006}, after=1)
    run = flow(held={LOSER: 5}, cash=1_200_000)
    assert run.status == "ok", run.reason
    assert {order["ticker"] for order in run.broker.orders.values()} == {LOSER, *WINNERS} - {deferred}
    assert run.query(f"SELECT status FROM order_plans WHERE ticker='{deferred}'") == [("blocked",)]
    assert gate_results(run)[deferred] == ["NAV_GAP_LIMIT"]
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]


def test_nav_deferred_order_does_not_consume_daily_order_limit(flow, monkeypatch):
    monkeypatch.setitem(SETTINGS, "max_daily_orders", 1)
    nav_gaps_for(monkeypatch, {WINNERS[1]: 0.006})
    run = flow()
    assert run.status == "ok", run.reason
    assert {order["ticker"] for order in run.broker.orders.values()} == {WINNERS[0]}
    assert "NAV_GAP_LIMIT" in gate_results(run)[WINNERS[1]]
    assert run.query("SELECT count(*) FROM orders") == [(1,)]


def test_nav_deferred_order_can_exceed_its_own_amount_limit_without_blocking_normal_buy(flow, monkeypatch):
    first, second = WINNERS
    monkeypatch.setitem(SETTINGS, "max_order_krw", 600_000)
    nav_gaps_for(monkeypatch, {first: 0.006})
    run = flow(weights={LOSER: 0, first: 0.6, second: 0.2})
    assert run.status == "ok", run.reason
    assert set(gate_results(run)[first]) == {"NAV_GAP_LIMIT", "ORDER_AMOUNT_LIMIT"}
    assert {order["ticker"] for order in run.broker.orders.values()} == {second}
    assert all(order["qty"] * run.broker._price(second) <= 600_000 for order in run.broker.orders.values())


def test_other_order_gate_errors_still_prevent_execution(flow, monkeypatch):
    original = KisDouble.quote

    def quote(broker, ticker):
        result = original(broker, ticker)
        if ticker == WINNERS[0]:
            result["nav_gap"] = 0.006
        if ticker == WINNERS[1]:
            result["halted"] = True
        return result

    monkeypatch.setattr(KisDouble, "quote", quote)
    run = flow(held={LOSER: 1})
    assert run.reason == "PLAN_GATE_BLOCKED" and not run.broker.orders
    assert "TRADING_HALTED" in gate_results(run)[WINNERS[1]]


def test_unknown_nav_still_blocks_execution(flow, monkeypatch):
    nav_gaps_for(monkeypatch, {WINNERS[0]: None})
    run = flow()
    assert run.reason == "PLAN_GATE_BLOCKED" and not run.broker.orders
    assert "NAV_GAP_UNKNOWN" in gate_results(run)[WINNERS[0]]


def test_all_fresh_nav_deferrals_without_orders_are_skipped(flow, monkeypatch):
    nav_gaps_for(monkeypatch, dict.fromkeys(WINNERS, 0.006), after=1)
    run = flow()
    assert (run.status, run.reason) == ("skipped", "PLAN_GATE_BLOCKED")
    assert not run.broker.orders
    assert all("NAV_GAP_LIMIT" in reasons for reasons in gate_results(run).values())


def test_nav_gap_before_revise_cancels_remainder_and_continues(flow, monkeypatch):
    # 계획·최초 주문까지는 정상 시세. 첫 주문의 정정 직전부터 괴리율을 초과한다.
    nav_gaps_for(monkeypatch, {WINNERS[0]: 0.006}, after=2)
    run = flow(execution=BEST, fill=lambda n, qty: qty // 2 if n == 1 else qty)
    assert run.status == "ok", run.reason
    assert run.query("SELECT kind FROM orders ORDER BY id") == [("new",), ("cancel",), ("new",)]
    assert {order["ticker"] for order in run.broker.orders.values()} == set(WINNERS)
    assert run.broker.open_qty() == 0
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]


def test_cancelled_buy_continues_to_next_symbol_before_deadline(flow):
    # 첫 종목은 체결되지 않지만 3분 뒤 취소가 확정된다.
    run = flow(execution={"on_unfilled": "cancel"}, fill=lambda n, qty: 0 if n == 1 else qty)
    assert run.status == "ok", run.reason
    assert run.query("SELECT kind FROM orders ORDER BY id") == [("new",), ("cancel",), ("new",)]
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]


# --- IOC지정가: 최초 지정가를 유지하고 자동 취소가 확인된 잔량을 최대 세 번 신규 재주문한다 ---


@pytest.mark.parametrize("side,price,expected", [
    ("buy", 14365, 14505),    # 14,508.65 → 5원 단위로 내림
    ("sell", 6065, 6005),     # 6,004.35 → 5원 단위로 올림
    ("buy", 1990, 2005),      # 2,009.9: 2,000원 이상이라 5원 단위
    ("sell", 2010, 1990),     # 1,989.9: 2,000원 미만이라 1원 단위
    ("buy", 99500, 100000),   # 100,495이지만 상한가 100,000을 넘지 않는다
])
def test_ioc_limit_price_follows_tick_and_price_limits(side, price, expected):
    quote = {"price": price, "lower_limit": 1500, "upper_limit": 100000}
    assert ioc_limit_price(side, quote, 0.01) == expected


def test_ioc_limit_sends_each_order_once_without_waiting(flow):
    run = flow(cash=1_200_000, held={LOSER: 5}, execution=IOC)
    assert run.status == "ok", run.reason
    assert run.broker.order_types == ["ioc_limit"] * 3 and not run.broker.cancels
    assert run.query("SELECT DISTINCT kind FROM orders") == [("new",)]
    assert run.elapsed == timedelta(0)  # 3분 대기와 정정이 없다
    for order in run.broker.orders.values():
        current, limit = run.broker._price(order["ticker"]), order["limit_price"]
        assert limit % 5 == 0 and order["filled_qty"] == order["qty"]
        if order["side"] == "buy":
            assert current * 1.01 - 5 < limit <= current * 1.01
        else:
            assert current * 0.99 <= limit < current * 0.99 + 5
    planned = dict(run.query("SELECT ticker, limit_price FROM order_plans"))
    assert planned == {o["ticker"]: o["limit_price"] for o in run.broker.orders.values()}


def test_ioc_limit_partial_fill_gives_other_symbols_a_first_order_before_retry(flow, monkeypatch):
    book = {"bid": 14000, "ask": 14010, "received_at": MONDAY.isoformat()}
    monkeypatch.setattr(KisDouble, "order_book", lambda *args: book, raising=False)
    run = flow(execution=IOC, fill=lambda n, qty: 10 if n == 1 else qty)
    assert run.status == "ok", run.reason
    first, other, retry = run.broker.orders.values()
    assert (first["filled_qty"], first["cancelled_qty"], first["remaining_qty"]) == (10, first["qty"] - 10, 0)
    assert other["ticker"] != first["ticker"] and other["filled_qty"] == other["qty"]
    assert (retry["ticker"], retry["qty"], retry["limit_price"]) == (
        first["ticker"], first["qty"] - 10, first["limit_price"],
    )
    assert retry["filled_qty"] == retry["qty"]
    assert not run.broker.cancels and run.elapsed == timedelta(seconds=10)
    assert run.query("SELECT requested_quantity FROM orders ORDER BY id") == [(o["qty"],) for o in (first, other, retry)]
    first_dispatch, other_dispatch, retry_dispatch = run.query(
        "SELECT d.order_id, d.reason, d.prior_order_id, d.book, c.stage, d.quantity "
        "FROM kpi_order_dispatches d JOIN kpi_order_checks c USING (check_id) ORDER BY d.dispatch_id"
    )
    assert json.loads(first_dispatch[3]) == json.loads(other_dispatch[3]) == book
    assert retry_dispatch[1:] == ("ioc_remainder", first_dispatch[0], None, "reorder", retry["qty"])
    assert any("미체결" in alert and "종료 확인" in alert for alert in run.alerts)
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]


def test_ioc_reorders_rotate_symbols_with_slow_requests_and_delayed_visibility(flow, monkeypatch):
    # KIS 요청마다 1초, 신규 주문 첫 체결 조회는 아직 표시되지 않는 상황을 재현한다.
    initialize = KisServices.__init__
    closed_at = {}

    def delayed_init(service, *args, **kwargs):
        initialize(service, *args, **kwargs)
        broker = service.broker
        observed = set()
        for name in ("holdings", "cash_available", "quote", "place", "fills"):
            original = getattr(broker, name)

            def delayed(*args, method=original, method_name=name, **kwargs):
                service.sleep(1)
                if method_name == "fills" and args[0] not in observed:
                    observed.add(args[0])
                    return None
                result = method(*args, **kwargs)
                if method_name == "fills" and result is not None and not result["remaining_qty"]:
                    closed_at[result["order_no"]] = service.clock()
                return result

            setattr(broker, name, delayed)

    monkeypatch.setattr(KisServices, "__init__", delayed_init)
    run = flow(execution=IOC, fill=lambda n, qty: 0)
    assert run.status == "ok", run.reason
    orders = list(run.broker.orders.values())
    assert [order["ticker"] for order in orders] == list(WINNERS) * 4, run.elapsed
    assert all(order["cancelled_qty"] == order["qty"] and not order["remaining_qty"] for order in orders)
    for ticker in WINNERS:
        requests = [order for order in orders if order["ticker"] == ticker]
        for earlier, later in zip(requests, requests[1:]):
            sent_at = datetime.combine(MONDAY.date(), datetime.strptime(later["order_time"], "%H%M%S").time(),
                                       tzinfo=MONDAY.tzinfo)
            assert sent_at - closed_at[earlier["order_no"]] >= timedelta(seconds=10)
    assert run.elapsed < timedelta(minutes=3, seconds=18)


def test_kpi_does_not_record_dispatch_when_stop_appears_after_request_record(flow, monkeypatch, tmp_path):
    record_request = rebalance.db.record_order_request

    def stop_after_request(*args, **kwargs):
        order_id = record_request(*args, **kwargs)
        (tmp_path / "STOP").touch()
        return order_id

    monkeypatch.setattr(rebalance.db, "record_order_request", stop_after_request)
    run = flow()
    assert run.reason == "STOP_FILE" and not run.broker.orders
    assert run.query("SELECT status, broker_rejected FROM orders") == [("rejected", 0)]
    assert run.query("SELECT order_id FROM kpi_order_dispatches") == []


def test_ioc_limit_below_market_stops_after_three_additional_orders_for_the_day(flow):
    # 단가가 시장 가격에 닿지 않아도 처음 설정한 지정가를 넘겨 따라가지 않는다.
    low = [{"ticker": WINNERS[0], "side": "buy", "quantity": 10, "limit_price": 14000}]
    run = flow(execution=IOC, plans=low)
    assert run.status == "ok", run.reason
    assert [(o["filled_qty"], o["cancelled_qty"], o["limit_price"]) for o in run.broker.orders.values()] == [(0, 10, 14000)] * 4
    assert not run.broker.held.get(WINNERS[0]) and run.elapsed == timedelta(seconds=30)
    resumed = flow(execution=IOC, plans=low, broker=run.broker)
    assert resumed.reason == "PLAN_GATE_BLOCKED" and len(resumed.broker.orders) == 4


def test_ioc_reorders_keep_original_price_across_multiple_partial_fills(flow, monkeypatch):
    ticker = WINNERS[0]
    initial = int(CLOSES.loc[pd.Timestamp(MONDAY.date()), ticker])
    limit = ioc_limit_price("buy", {"price": initial, "lower_limit": 1000, "upper_limit": 30000}, 0.01)
    plans = [{"ticker": ticker, "side": "buy", "quantity": 10, "limit_price": limit}]
    real = KisDouble._price
    monkeypatch.setattr(KisDouble, "_price", lambda self, t: real(self, t) + (50 if t == ticker and self.orders else 0))
    run = flow(execution=IOC, plans=plans, fill=lambda n, qty: [6, 2, 1, 0][n - 1])
    assert run.status == "ok", run.reason
    orders = list(run.broker.orders.values())
    assert [o["qty"] for o in orders] == [10, 4, 2, 1]
    assert [o["limit_price"] for o in orders] == [limit] * 4
    assert [o["order_time"] for o in orders] == ["150000", "150010", "150020", "150030"]
    assert run.broker.held[ticker] == 9
    assert run.query("SELECT quantity,limit_price,status FROM order_plans") == [(10, limit, "done")]
    assert run.query("SELECT sum(quantity) FROM fills") == [(9,)]


def test_ioc_sell_reorders_at_the_first_sell_floor(flow, monkeypatch):
    initial = int(CLOSES.loc[pd.Timestamp(MONDAY.date()), LOSER])
    limit = ioc_limit_price("sell", {"price": initial, "lower_limit": int(initial * 0.7), "upper_limit": int(initial * 1.3)}, 0.01)
    plans = [{"ticker": LOSER, "side": "sell", "quantity": 6, "limit_price": limit}]
    real = KisDouble._price
    monkeypatch.setattr(KisDouble, "_price", lambda self, t: real(self, t) - (5 if t == LOSER and self.orders else 0))
    run = flow(execution=IOC, plans=plans, held={LOSER: 10}, fill=lambda n, qty: 2 if n == 1 else qty)
    assert run.status == "ok", run.reason
    assert [(o["side"], o["qty"], o["limit_price"]) for o in run.broker.orders.values()] == [
        ("sell", 6, limit), ("sell", 4, limit)]
    assert run.broker.held[LOSER] == 4


@pytest.mark.parametrize("band,rise", [(0.01, 0.004), (0.01, 0.006), (0.02, 0.006)])
def test_ioc_retry_fills_original_planned_quantity_inside_the_first_price_limit(flow, monkeypatch, band, rise):
    ticker = WINNERS[0]
    monkeypatch.setitem(SETTINGS, "max_order_krw", 10_000_000)
    real = KisDouble._price
    monkeypatch.setattr(KisDouble, "_price", lambda self, t: (
        int(real(self, t) * (1 + rise)) if t == ticker and self.orders else real(self, t)
    ))
    run = flow(execution={**IOC, "limit_band": band}, cash=20_000_000,
               weights={LOSER: 0, ticker: 0.4, WINNERS[1]: 0},
               fill=lambda n, qty: qty // 2 if n == 1 else qty)
    assert run.status == "ok", run.reason
    orders = list(run.broker.orders.values())
    assert [order["qty"] for order in orders] == [556, 278], run.alerts
    assert [order["filled_qty"] for order in orders] == [278, 278]
    assert orders[0]["limit_price"] == orders[1]["limit_price"]
    assert run.broker.held[ticker] == 556


def test_ioc_retry_still_checks_available_cash_after_partial_fill(flow, monkeypatch):
    ticker = WINNERS[0]
    available = KisDouble.cash_available
    monkeypatch.setattr(KisDouble, "cash_available", lambda self, t: (
        0 if self.orders and t == ticker else available(self, t)
    ))
    plans = [{"ticker": ticker, "side": "buy", "quantity": 10, "limit_price": 14505}]
    run = flow(execution=IOC, plans=plans, fill=lambda n, qty: 6)
    assert run.status == "ok", run.reason
    assert len(run.broker.orders) == 1 and run.broker.held[ticker] == 6
    assert any("IOC 재주문 차단 INSUFFICIENT_CASH" in alert for alert in run.alerts)


def test_ioc_retry_checks_target_quantity_when_quote_moves_outside_the_first_limit(flow, monkeypatch):
    ticker = WINNERS[0]
    monkeypatch.setitem(SETTINGS, "max_order_krw", 10_000_000)
    real = KisDouble._price
    monkeypatch.setattr(KisDouble, "_price", lambda self, t: (
        int(real(self, t) * 1.03) if t == ticker and self.orders else real(self, t)
    ))
    run = flow(execution=IOC, cash=20_000_000,
               weights={LOSER: 0, ticker: 0.4, WINNERS[1]: 0},
               fill=lambda n, qty: qty // 2 if n == 1 else qty)
    assert run.status == "ok", run.reason
    assert len(run.broker.orders) == 1 and run.broker.held[ticker] == 278
    assert any("IOC 재주문 차단 TARGET_QUANTITY_LIMIT" in alert for alert in run.alerts)


def test_manual_restart_after_rejected_ioc_reorder_retains_original_remainder_and_limit(flow, monkeypatch):
    ticker = WINNERS[0]
    plans = [{"ticker": ticker, "side": "buy", "quantity": 10, "limit_price": 14505}]
    real = KisDouble.place

    def reject_second(self, *args):
        if len(self.order_types) == 1:
            self.order_types.append("ioc_limit")
            raise KisError("일시 거절")
        return real(self, *args)

    with monkeypatch.context() as patched:
        patched.setattr(KisDouble, "place", reject_second)
        run = flow(execution=IOC, plans=plans, fill=lambda n, qty: 6 if n == 1 else qty)
    assert run.reason == "ORDER_REJECTED"
    assert run.query("SELECT requested_quantity,status,broker_rejected FROM orders ORDER BY id") == [
        (10, "accepted", 0), (4, "rejected", 1)]
    # 새 계획을 다시 계산해도 이전 계획의 미체결 수량과 주문 한도를 지킨다.
    resumed = flow(execution=IOC, plans=[{**plans[0], "limit_price": 14700}], broker=run.broker,
                   start=MONDAY + timedelta(seconds=30))
    assert resumed.status == "ok", resumed.reason
    assert [(o["qty"], o["limit_price"]) for o in resumed.broker.orders.values()] == [(10, 14505), (4, 14505)]
    assert resumed.broker.held[ticker] == 10
    assert resumed.query("SELECT sum(quantity) FROM fills") == [(10,)]


def test_manual_restarts_after_rejection_count_towards_the_daily_ticker_limit(flow):
    plans = [{"ticker": WINNERS[0], "side": "buy", "quantity": 10, "limit_price": 14505}]
    run = flow(execution=IOC, plans=plans, error=KisError("일시 거절"))
    assert run.reason == "ORDER_REJECTED"
    for attempt in range(1, 4):
        run = flow(execution=IOC, plans=plans, broker=run.broker, start=MONDAY + timedelta(seconds=30 * attempt))
        assert run.reason == "ORDER_REJECTED"
    run.broker.error = None
    blocked = flow(execution=IOC, plans=plans, broker=run.broker, start=MONDAY + timedelta(minutes=3))
    assert blocked.reason == "PLAN_GATE_BLOCKED" and not blocked.broker.orders
    assert blocked.query("SELECT status,broker_rejected FROM orders ORDER BY id") == [("rejected", 1)] * 4


def test_restart_after_rejection_skips_exhausted_symbol_and_places_unattempted_order(flow, monkeypatch):
    plans = [{"ticker": LOSER, "side": "sell", "quantity": 5, "limit_price": 1},
             {"ticker": WINNERS[0], "side": "buy", "quantity": 5, "limit_price": 14505},
             {"ticker": WINNERS[1], "side": "buy", "quantity": 5, "limit_price": 100000}]
    # 계획의 실제 IOC 가격은 각 종목의 현재가에서 계산한다.
    for plan in plans:
        price = int(CLOSES.loc[pd.Timestamp(MONDAY.date()), plan["ticker"]])
        plan["limit_price"] = ioc_limit_price(plan["side"], {
            "price": price, "lower_limit": int(price * 0.7), "upper_limit": int(price * 1.3),
        }, 0.01)
    real = KisDouble.place

    def reject_buy(self, ticker, *args):
        if ticker == WINNERS[0]:
            raise KisError("일시 거절")
        return real(self, ticker, *args)

    with monkeypatch.context() as patched:
        patched.setattr(KisDouble, "place", reject_buy)
        run = flow(execution=IOC, plans=plans, held={LOSER: 5}, fill=lambda n, qty: 0 if n <= 4 else qty)
    assert run.reason == "ORDER_REJECTED" and [o["ticker"] for o in run.broker.orders.values()] == [LOSER] * 4
    resumed = flow(execution=IOC, plans=plans, broker=run.broker, start=MONDAY + timedelta(minutes=2))
    assert resumed.status == "ok", resumed.reason
    assert [o["ticker"] for o in resumed.broker.orders.values()] == [LOSER] * 4 + list(WINNERS)


def test_response_lost_during_ioc_reorder_is_matched_by_actual_request_quantity(flow, monkeypatch):
    plans = [{"ticker": WINNERS[0], "side": "buy", "quantity": 10, "limit_price": 14505}]
    real = KisDouble.place

    def lose_second(self, *args):
        response = real(self, *args)
        if len(self.orders) == 2:
            raise KisUnknown("응답 없음")
        return response

    with monkeypatch.context() as patched:
        patched.setattr(KisDouble, "place", lose_second)
        patched.setattr(KisServices, "settle", lambda self, connection, cancel: None)
        run = flow(execution=IOC, plans=plans, fill=lambda n, qty: 6 if n == 1 else 2)
    assert run.reason == "ORDER_UNKNOWN" and len(run.broker.orders) == 2
    assert run.query("SELECT requested_quantity,status FROM orders ORDER BY id") == [
        (10, "accepted"), (4, "unknown")]
    resumed = flow(execution=IOC, plans=plans, broker=run.broker, start=MONDAY + timedelta(minutes=1))
    assert resumed.reason == "PLAN_GATE_BLOCKED" and len(resumed.broker.orders) == 2
    assert resumed.query("SELECT requested_quantity,status,order_no FROM orders ORDER BY id") == [
        (10, "accepted", "N1"), (4, "accepted", "N2")]
    assert resumed.query("SELECT sum(quantity) FROM fills") == [(8,)]


def test_recovered_unknown_sell_retry_does_not_block_an_unattempted_buy(flow, monkeypatch):
    # 매도 재주문의 응답 유실로 매수가 아직 시작되지 않았더라도, 복원 및 대조 후에는 매수를 재개한다.
    plans = [{"ticker": LOSER, "side": "sell", "quantity": 6,
              "limit_price": ioc_limit_price("sell", {
                  "price": int(CLOSES.loc[pd.Timestamp(MONDAY.date()), LOSER]),
                  "lower_limit": 1, "upper_limit": 200_000,
              }, 0.01)},
             {"ticker": WINNERS[0], "side": "buy", "quantity": 10, "limit_price": 14505}]
    original = KisDouble.place

    def lose_second(self, *args):
        response = original(self, *args)
        if len(self.orders) == 2:
            raise KisUnknown("응답 없음")
        return response

    with monkeypatch.context() as patched:
        patched.setattr(KisDouble, "place", lose_second)
        patched.setattr(KisServices, "settle", lambda self, connection, cancel: None)
        run = flow(execution=IOC, plans=plans, held={LOSER: 10},
                   fill=lambda n, qty: 2 if n <= 2 else qty)
    assert run.reason == "ORDER_UNKNOWN"
    assert [o["ticker"] for o in run.broker.orders.values()] == [LOSER, LOSER]
    resumed = flow(execution=IOC, plans=plans, broker=run.broker,
                   start=MONDAY + timedelta(minutes=3))
    assert resumed.status == "ok", resumed.reason
    assert [o["ticker"] for o in resumed.broker.orders.values()] == [LOSER, LOSER, WINNERS[0]]
    assert resumed.broker.held[LOSER] == 6 and resumed.broker.held[WINNERS[0]] == 10
    assert resumed.query("SELECT status FROM reconciliations ORDER BY rowid") == [("resolved",), ("resolved",)]


def planned(run):
    return dict(run.query("SELECT ticker, quantity FROM order_plans"))


@pytest.mark.parametrize("execution", [IOC, BEST], ids=["ioc_limit", "best_limit"])
def test_lost_response_is_confirmed_then_remaining_orders_continue(flow, monkeypatch, execution):
    # 12/23: 접수·체결됐는데 응답만 늦어 뒤 종목을 주문하지 못했다
    broken("place", LOST, accepted=True, times=1)(monkeypatch)
    run = flow(execution=execution)
    assert (run.status, run.reason) == ("ok", None)
    assert [o["ticker"] for o in run.broker.orders.values()] == list(WINNERS)  # 종목마다 한 번만 보낸다
    assert run.broker.held == planned(run)
    assert run.query("SELECT status FROM orders") == [("accepted",)] * 2
    assert run.query("SELECT sum(quantity) FROM fills") == [(sum(planned(run).values()),)]
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]
    assert not any(alert.startswith("[error]") for alert in run.alerts)


def test_partly_filled_lost_order_reorders_only_the_remainder_after_other_tickers(flow, monkeypatch):
    broken("place", LOST, accepted=True, times=1)(monkeypatch)
    run = flow(execution=IOC, fill=lambda n, qty: 6 if n == 1 else qty)
    assert run.status == "ok", run.reason
    first, second = WINNERS
    assert [(o["ticker"], o["qty"]) for o in run.broker.orders.values()] == [
        (first, planned(run)[first]), (second, planned(run)[second]), (first, planned(run)[first] - 6)]
    assert run.broker.held == planned(run)


def test_open_remainder_of_lost_order_is_cancelled_before_continuing(flow, monkeypatch):
    broken("place", LOST, accepted=True, times=1)(monkeypatch)
    run = flow(execution=BEST, fill=lambda n, qty: 6 if n == 1 else qty)
    assert run.status == "ok", run.reason
    assert run.query("SELECT kind FROM orders ORDER BY id") == [("new",), ("cancel",), ("new",)]
    assert run.broker.open_qty() == 0 and run.broker.held == {**planned(run), WINNERS[0]: 6}


def test_lost_response_stops_when_the_balance_does_not_match(flow, monkeypatch):
    broken("place", LOST, accepted=True, times=1)(monkeypatch)
    run = flow(execution=IOC, lost=1)
    assert run.reason == "BALANCE_MISMATCH" and len(run.broker.orders) == 1
    assert run.query("SELECT status FROM reconciliations") == [("open",)]


def test_interrupt_while_confirming_a_lost_response_stops_the_run(flow, monkeypatch):
    broken("place", LOST, accepted=True, times=1)(monkeypatch)
    real = KisServices.settle

    def interrupted(self, connection, *, cancel):
        real(self, connection, cancel=cancel)
        raise KeyboardInterrupt
    monkeypatch.setattr(KisServices, "settle", interrupted)
    run = flow(execution=IOC)
    assert run.query("SELECT status, skip_reason FROM runs") == [("failed", "INTERRUPTED")]
    assert len(run.broker.orders) == 1


def test_successful_ioc_run_still_blocks_an_ordinary_duplicate_trade(flow):
    first = {"ticker": WINNERS[0], "side": "buy", "quantity": 5, "limit_price": 14505}
    untouched = {"ticker": WINNERS[1], "side": "buy", "quantity": 5, "limit_price": 100000}
    run = flow(execution=IOC, plans=[first])
    assert run.status == "ok"
    resumed = flow(execution=IOC, plans=[first, untouched], broker=run.broker,
                   start=MONDAY + timedelta(minutes=1))
    assert resumed.reason == "PLAN_GATE_BLOCKED" and len(resumed.broker.orders) == 1


def test_unseen_ioc_retry_is_not_treated_as_explicit_rejection(flow, monkeypatch):
    plans = [{"ticker": WINNERS[0], "side": "buy", "quantity": 10, "limit_price": 14505}]
    real = KisDouble.place

    def lose_second(self, *args):
        if self.orders:
            raise KisUnknown("응답 없음")
        return real(self, *args)

    with monkeypatch.context() as patched:
        patched.setattr(KisDouble, "place", lose_second)
        run = flow(execution=IOC, plans=plans, fill=lambda n, qty: 6)
    assert run.reason == "ORDER_UNKNOWN" and len(run.broker.orders) == 1
    unresolved = flow(execution=IOC, plans=plans, broker=run.broker, start=MONDAY + timedelta(minutes=3))
    assert unresolved.reason == "UNRESOLVED_ORDERS"
    settled = flow("settle", execution=IOC, broker=run.broker, start=MONDAY + timedelta(minutes=6))
    assert settled.status == "ok", settled.reason
    assert settled.query("SELECT requested_quantity,status,broker_rejected FROM orders ORDER BY id") == [
        (10, "accepted", 0), (4, "rejected", 0)]
    resumed = flow(execution=IOC, plans=plans, broker=run.broker, start=MONDAY + timedelta(minutes=7))
    assert resumed.reason == "PLAN_GATE_BLOCKED" and len(resumed.broker.orders) == 1


@pytest.mark.parametrize("start,limit,attempts", [(MONDAY.replace(minute=9, second=50), 30, 1), (MONDAY, 2, 2)])
def test_ioc_reorders_stop_at_order_window_or_daily_limit(flow, monkeypatch, start, limit, attempts):
    monkeypatch.setitem(SETTINGS, "max_daily_orders", limit)
    plans = [{"ticker": WINNERS[0], "side": "buy", "quantity": 10, "limit_price": 14505}]
    run = flow(execution=IOC, plans=plans, start=start, fill=lambda n, qty: 0)
    assert run.status == "ok", run.reason
    assert len(run.broker.orders) == attempts


def test_ioc_reorders_reserve_daily_capacity_for_other_planned_orders(flow, monkeypatch):
    monkeypatch.setitem(SETTINGS, "max_daily_orders", 2)
    run = flow(execution=IOC, fill=lambda n, qty: 0 if n == 1 else qty)
    assert run.status == "ok", run.reason
    assert [o["ticker"] for o in run.broker.orders.values()] == list(WINNERS)


def test_ioc_reorder_rechecks_nav_before_sending(flow, monkeypatch):
    real = KisDouble.quote
    monkeypatch.setattr(KisDouble, "quote", lambda self, ticker: {
        **real(self, ticker), "nav_gap": 0.006 if ticker == WINNERS[0] and self.orders else 0.001,
    })
    run = flow(execution=IOC, fill=lambda n, qty: 0 if n == 1 else qty)
    assert run.status == "ok", run.reason
    assert [o["ticker"] for o in run.broker.orders.values()] == list(WINNERS)
    assert any("IOC 재주문 차단 NAV_GAP_LIMIT" in alert for alert in run.alerts)


def test_ioc_partial_exchange_rejection_requires_operator_restart(flow, monkeypatch):
    ticker = WINNERS[0]
    plans = [{"ticker": ticker, "side": "buy", "quantity": 10, "limit_price": 14505}]
    real = KisDouble.fills

    def reject_remainder(self, order_no):
        order = self.orders[order_no]
        order.update(rejected_qty=order["cancelled_qty"], cancelled_qty=0)
        return real(self, order_no)

    with monkeypatch.context() as patched:
        patched.setattr(KisDouble, "fills", reject_remainder)
        run = flow(execution=IOC, plans=plans, fill=lambda n, qty: 6 if n == 1 else qty)
    assert run.reason == "ORDER_REJECTED" and len(run.broker.orders) == 1
    assert run.query("SELECT status,broker_rejected FROM orders") == [("accepted", 1)]
    resumed = flow(execution=IOC, plans=plans, broker=run.broker, start=MONDAY + timedelta(seconds=30))
    assert resumed.status == "ok", resumed.reason
    assert [o["qty"] for o in resumed.broker.orders.values()] == [10, 4]
    assert resumed.broker.held[ticker] == 10


def test_ioc_reorder_respects_stop_file_after_terminal_confirmation(flow, monkeypatch, tmp_path):
    real = KisDouble.fills

    def stop_after_first(self, order_no):
        row = real(self, order_no)
        (tmp_path / "STOP").touch()
        return row

    monkeypatch.setattr(KisDouble, "fills", stop_after_first)
    run = flow(execution=IOC, fill=lambda n, qty: 0)
    assert run.status == "failed" and len(run.broker.orders) == 1
    assert not run.broker.cancels


@pytest.mark.parametrize("invalid", [
    {"ioc_max_reorders": 4}, {"ioc_max_reorders": -1}, {"ioc_max_reorders": True},
    {"ioc_reorder_interval_sec": 9}, {"ioc_reorder_interval_sec": False},
])
def test_ioc_reorder_policy_validates_count_and_interval(flow, invalid):
    run = flow(execution={**IOC, **invalid})
    assert run.reason == "STRATEGY_OR_EXECUTION_UNSET" and not run.broker.orders


def test_ioc_limit_keeps_cash_for_the_limit_price(flow):
    # KIS는 매수 가능 금액을 주문 단가(+1%)로 따진다. 100% 투자 목표여도 그만큼 남겨 주문이 막히지 않는다
    run = flow(execution=IOC, weights={LOSER: 0, WINNERS[0]: 0.5, WINNERS[1]: 0.5})
    assert run.status == "ok", run.reason
    orders = list(run.broker.orders.values())
    assert len(orders) == 2 and all(o["filled_qty"] == o["qty"] for o in orders)
    assert sum(o["qty"] * o["limit_price"] for o in orders) <= 2_000_000


@pytest.mark.parametrize("execution", [
    {**IOC, "limit_band": None}, {**IOC, "limit_band": 0}, {**IOC, "limit_band": True},
    {**IOC, "on_unfilled": "reprice"}, {**IOC, "max_retries": 3},
])
def test_ioc_limit_settings_are_checked_at_start(flow, execution):
    with pytest.raises(ValueError):
        flow(execution=execution)


def test_ioc_limit_plan_without_price_is_blocked_before_any_order(flow):
    run = flow(execution=IOC, plans=[{"ticker": WINNERS[0], "side": "buy", "quantity": 10, "limit_price": None}])
    assert run.reason == "PLAN_GATE_BLOCKED" and not run.broker.orders
    assert "LIMIT_PRICE_MISSING" in gate_results(run)[WINNERS[0]]


def test_paper_account_limit_order_is_cancelled_after_the_wait_and_the_run_goes_on(flow, monkeypatch):
    """실전 대역(env 없음)에서 지정가가 남으면: 대기 뒤 취소하고 다음 종목으로 넘어간다. 거래소 자동 취소가 아니라 재주문하지 않는다."""
    monkeypatch.setattr(KisDouble, "place", lambda self, ticker, side, qty, order_type, price=0: self._new(ticker, side, qty))
    run = flow(cash=1_200_000, held={LOSER: 5}, fill=lambda n, qty: qty // 2 if n == 1 else qty, execution={**IOC, "fill_wait_sec": 30})
    assert run.status == "ok" and run.elapsed == timedelta(seconds=30) and run.broker.open_qty() == 0
    assert [(o["side"], o["qty"], o["filled_qty"], o["cancelled_qty"]) for o in run.broker.orders.values()] == [
        ("sell", 5, 2, 3), ("buy", 47, 47, 0), ("buy", 113, 113, 0)]  # 취소한 잔량은 다시 주문하지 않는다
    assert run.query("SELECT kind, status FROM orders ORDER BY id") == [
        ("new", "accepted"), ("cancel", "accepted"), ("new", "accepted"), ("new", "accepted")]


def test_paper_account_reorders_the_cancelled_remainder_like_ioc(flow, monkeypatch):
    """모의 계좌(env=demo)는 ioc_limit을 같은 단가의 지정가로 낸다. 대기 뒤 취소한 잔량을 실전 IOC 자동 취소처럼 재주문한다."""
    monkeypatch.setattr(KisDouble, "env", "demo", raising=False)
    monkeypatch.setattr(KisDouble, "place", lambda self, ticker, side, qty, order_type, price=0:
                        self._new(ticker, side, qty) and self.orders[f"N{len(self.orders)}"].update(limit_price=price)
                        or {"order_no": f"N{len(self.orders)}", "org_no": "91252"})
    run = flow(cash=1_200_000, held={LOSER: 5}, fill=lambda n, qty: [2, 1][n - 1] if n <= 2 else qty,
               execution={**IOC, "fill_wait_sec": 30})
    assert run.status == "ok", run.reason
    sells = [o for o in run.broker.orders.values() if o["side"] == "sell"]
    # 5주 중 2주 → 30초 뒤 취소 3주 → 10초 뒤 같은 단가로 3주 → 1주 → 취소 2주 → 다시 2주 전량
    assert [(o["qty"], o["filled_qty"], o["cancelled_qty"]) for o in sells] == [(5, 2, 3), (3, 1, 2), (2, 2, 0)]
    assert len({o["limit_price"] for o in sells}) == 1 and run.broker.held.get(LOSER, 0) == 0
    assert run.query("SELECT reason FROM kpi_order_dispatches d JOIN orders o ON o.id=d.order_id "
                     "JOIN order_plans p USING(plan_id) WHERE p.side='sell' ORDER BY d.dispatch_id") == [
        ("initial",), ("ioc_remainder",), ("ioc_remainder",)]
    # 재주문의 앞 주문은 직전 신규 주문이다 (사이의 취소 요청이 아니다). KPI 01이 중복 전송으로 세지 않는다
    news = run.query("SELECT o.id FROM orders o JOIN order_plans p USING(plan_id) WHERE p.side='sell' AND o.kind='new' ORDER BY o.id")
    assert run.query("SELECT prior_order_id FROM kpi_order_dispatches WHERE reason='ioc_remainder' ORDER BY dispatch_id") == news[:2]
