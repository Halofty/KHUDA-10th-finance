"""연결 테스트: 시세 → momentum → 잔고 → 주문 계획 → 점검 → 주문 → 체결 → 대조를 실제 모듈로 끝까지 잇는다.

대역은 바깥과 닿는 두 곳뿐이다: KIS(KisDouble)와 시세 내려받기(raw_bars, examples/week2/prices.csv 사용).
xfail(strict)은 아직 고치지 않은 연결 오류다. 고치면 테스트가 실패로 바뀌므로 그때 표시를 지운다.
"""

from contextlib import closing
from datetime import datetime, timedelta
import json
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
from khuda_quant.kis.services import KisServices
from khuda_quant.reporting.notifier import Notifier

ROOT = Path(__file__).resolve().parents[1]
CLOSES = pd.read_csv(ROOT / "examples/week2/prices.csv", dtype={"ticker": str}, parse_dates=["date"]).pivot(
    index="date", columns="ticker", values="close")
# 2026-10-26 실행의 momentum 결과: 102970·117700에 40%씩, 091160은 0
MONDAY = datetime(2026, 10, 26, 15, 0, tzinfo=services_module.KST)
LOSER, WINNERS = "091160", ("102970", "117700")
SETTINGS = yaml.safe_load((ROOT / "tests/fixtures/momentum_mock.yaml").read_text(encoding="utf-8"))


def raw_bars(query):
    ticker, start, end = query
    close = CLOSES.loc[start:end, ticker]
    return pd.DataFrame({name: close for name in ("Open", "High", "Low", "Close")} | {"Volume": 1})


class KisDouble:
    """KisBroker와 같은 메서드·반환 형태. fill(주문 순번, 수량) = 그 주문에서 바로 체결될 수량."""

    def __init__(self, clock, cash=2_000_000, held=None, fill=lambda n, qty: qty, nav_gap=0.001, error=None, lost=0):
        self.clock, self.cash, self.held, self.fill = clock, cash, dict(held or {}), fill
        self.nav_gap, self.error, self.lost, self.orders, self.order_types = nav_gap, error, lost, {}, []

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

    def _new(self, ticker, side, qty):
        no = f"N{len(self.orders) + 1}"
        done, price, sign = self.fill(len(self.orders) + 1, qty), self._price(ticker), 1 if side == "buy" else -1
        self.held[ticker] = self.held.get(ticker, 0) + sign * done - self.lost
        self.cash -= sign * done * price
        self.orders[no] = {"order_no": no, "org_no": "91252", "ticker": ticker, "side": side, "qty": qty,
                           "filled_qty": done, "filled_amt": done * price, "remaining_qty": qty - done}
        return {"order_no": no, "org_no": "91252"}

    def place(self, ticker, side, qty, order_type):
        self.order_types.append(order_type)
        if self.error:
            raise self.error
        return self._new(ticker, side, qty)

    def fills(self, order_no):
        return dict(self.orders[order_no])

    def revise(self, order_no, org_no, order_type):
        left, self.orders[order_no]["remaining_qty"] = self.orders[order_no]["remaining_qty"], 0
        return self._new(self.orders[order_no]["ticker"], self.orders[order_no]["side"], left)

    def cancel(self, order_no, org_no):
        self.orders[order_no]["remaining_qty"] = 0
        return {"order_no": f"{order_no}-C", "org_no": org_no}


@pytest.fixture
def flow(tmp_path, monkeypatch):
    monkeypatch.setattr(services_module, "HISTORY_DAYS", 55)  # 예시 시세가 9/1부터 있다
    monkeypatch.setattr(FdrFetcher, "extract_data", staticmethod(raw_bars))

    def run(mode="trade", *, start=MONDAY, execution=None, weights=None, plans=None, **kis):
        now = [start]
        clock, alerts = lambda: now[0], []
        settings = {**SETTINGS, "execution": {**SETTINGS["execution"], **(execution or {})}}
        broker = KisDouble(clock, **kis)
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
    assert run.broker.cash >= 0 and set(run.broker.order_types) == {"market"}
    assert run.query("SELECT status FROM reconciliations") == [("resolved",)]


def test_holding_outside_candidates_is_sold(flow):
    run = flow(held={"069500": 3})
    assert run.status == "ok", run.reason
    assert run.broker.held["069500"] == 0


# --- 비정상 입력: 어디서 막히고 무엇을 알리는가

def test_changed_params_do_not_match_pinned_version(flow, monkeypatch):
    monkeypatch.setitem(SETTINGS["strategy"], "params", {"lookback": 10})
    assert flow("plan").reason == "TARGETS_INVALID"


def test_weight_sum_of_exactly_one_passes(flow):
    assert flow("plan", weights={WINNERS[0]: 0.5, WINNERS[1]: 0.5}).status == "ok"


@pytest.mark.parametrize("mode", ["plan", "trade"])
def test_weight_sum_over_one_stops_before_planning(flow, mode):
    run = flow(mode, weights={WINNERS[0]: 0.7, WINNERS[1]: 0.5})
    assert run.reason == "TARGETS_INVALID" and run.alerts == ["[skip] TARGETS_INVALID"]
    assert run.query("SELECT count(*) FROM order_plans") == [(0,)]


OVER_BUDGET = dict(cash=1_000_000, held={LOSER: 5}, plans=[
    {"ticker": LOSER, "side": "sell", "quantity": 5, "limit_price": None},
    *({"ticker": t, "side": "buy", "quantity": int(900_000 / CLOSES.loc["2026-10-26", t]), "limit_price": None}
      for t in WINNERS)])


def test_over_budget_plan_is_caught_by_gate_in_plan_mode(flow):
    run = flow("plan", **OVER_BUDGET)
    assert gate_results(run)[WINNERS[1]] == ["INSUFFICIENT_CASH"]
    assert run.alerts == ["[plan] 계획 3건 저장 (주문 전송 없음)", "[skip] PLAN_GATE_BLOCKED"]


def test_over_budget_plan_in_trade_mode_is_caught_only_after_selling(flow):
    run = flow(**OVER_BUDGET)
    assert (run.status, run.reason) == ("failed", "BUY_GATE_BLOCKED")
    assert [o["side"] for o in run.broker.orders.values()] == ["sell"]
    assert run.alerts[-1] == "[error] BUY_GATE_BLOCKED"


def test_missing_last_close_blocks_orders(flow, monkeypatch):
    monkeypatch.setattr(FdrFetcher, "extract_data", staticmethod(lambda query: raw_bars(query).iloc[:-1]))
    run = flow()
    assert run.reason == "PLAN_GATE_BLOCKED" and not run.broker.orders
    assert all("DATA_INVALID" in reasons for reasons in gate_results(run).values())


# --- KIS 응답과 체결

def test_rejected_order_does_not_block_next_run(flow):
    assert flow(error=KisError("거절")).reason == "ORDER_REJECTED"
    assert flow("plan").reason != "UNRESOLVED_ORDERS"


def test_order_without_response_blocks_next_run(flow):
    assert flow(error=KisUnknown("응답 없음")).reason == "ORDER_UNKNOWN"
    assert flow("plan").reason == "UNRESOLVED_ORDERS"


def test_unfilled_order_is_cancelled_at_order_window_end(flow):
    run = flow(start=MONDAY.replace(minute=5), fill=lambda n, qty: 0)
    assert run.reason == "ORDER_NOT_FULLY_FILLED"
    assert run.query("SELECT kind FROM orders ORDER BY id") == [("new",), ("revise",), ("cancel",)]
    assert run.elapsed <= timedelta(minutes=5, seconds=10)


def test_one_failed_fill_query_does_not_stop_the_run(flow, monkeypatch):
    fills, failed = KisDouble.fills, []

    def once(self, order_no):
        if not failed:
            failed.append(order_no)
            raise KisUnknown("응답 없음")
        return fills(self, order_no)
    monkeypatch.setattr(KisDouble, "fills", once)
    assert flow().status == "ok" and failed


def test_unfilled_order_is_cancelled_even_if_fill_queries_keep_failing(flow, monkeypatch):
    def fail(self, order_no):
        raise KisUnknown("응답 없음")
    monkeypatch.setattr(KisDouble, "fills", fail)
    run = flow(fill=lambda n, qty: 0)
    assert run.reason == "ORDER_NOT_FULLY_FILLED" and [o["remaining_qty"] for o in run.broker.orders.values()] == [0]
    assert flow("plan").reason == "UNRESOLVED_ORDERS"  # 취소를 확인하지 못했으므로 사람이 볼 때까지 막는다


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


# --- 아직 고치지 않은 연결 오류

@pytest.mark.xfail(strict=True, reason="rebalance.submit이 첫 주문의 체결만 세어, 정정 주문으로 전량 체결돼도 실패로 본다")
def test_fill_completed_by_revise_continues(flow):
    assert flow(fill=lambda n, qty: qty // 2 if n == 1 else qty).status == "ok"


@pytest.mark.xfail(strict=True, reason="rebalance._check_policy가 전략팀이 정한 best_limit을 받지 않는다")
def test_best_limit_policy_is_accepted(flow):
    assert flow(execution={"order_type": "best_limit"}).status == "ok"


@pytest.mark.xfail(strict=True, reason="risk_gate가 첫 주문 전에 iNAV 괴리를 확인하지 않는다")
def test_first_order_is_blocked_when_price_is_far_from_nav(flow):
    assert not flow(nav_gap=0.01).broker.orders
