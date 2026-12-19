"""외부 계좌 없이 운영 순서·잠금·DB 기록을 검증한다."""

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3

import pytest
import yaml

from jobs.rebalance import execution_lock, main, run_rebalance
from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import db


FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime.fromisoformat("2026-11-30T09:30:00+09:00")


class SampleServices:
    """테스트 전용 응답. 네트워크나 실제 증권사 기능이 없다."""

    broker_env = "demo"

    def __init__(self, database):
        self.database = database
        self.sample = json.loads((FIXTURES / "week2_operations.json").read_text(encoding="utf-8"))
        self.positions = {"000001": 2}
        self.cash = 30000
        self.trace = []
        self.unknown = False
        self.partial = False
        self.unfinished = False
        self.mismatch = []

    def refresh_prices(self, execution_date, settings):
        self.trace.append(("prices",))
        return {"quotes": self.sample["quotes"], "data_problems": self.sample["data_problems"]}

    def target_weights(self, market, execution_date, settings):
        self.trace.append(("targets",))
        return self.sample["targets"]

    def account(self, tickers):
        self.trace.append(("account", self.cash))
        return {"positions": dict(self.positions), "sellable": dict(self.positions), "cash_available": self.cash,
                "market_values": {ticker: qty * self.sample["quotes"][ticker]["price"] for ticker, qty in self.positions.items()}}

    def order_plans(self, targets, market, account, settings, *, side=None):
        self.trace.append(("plans", side, account["cash_available"]))
        if side == "buy":
            # 매도 체결 후에만 매수 계획을 늘린다. 실제 수량 계산은 데이터 담당의 작업이다.
            return [{"ticker": "000002", "side": "buy",
                     "quantity": min(3, int(account["cash_available"] // 15000)), "limit_price": 15000}]
        return self.sample["plans"]

    def quote(self, ticker):
        self.trace.append(("quote", ticker))
        return self.sample["quotes"][ticker]

    def place(self, plan):
        self.trace.append(("place", plan["side"], plan["quantity"]))
        # 별도 연결에서도 requested 기록이 읽혀야 한다. 외부 요청 전에 DB에 커밋됐음을 검증한다.
        with closing(sqlite3.connect(self.database)) as observer:
            row = observer.execute(
                "SELECT o.status, p.status FROM orders o JOIN order_plans p ON o.plan_id=p.plan_id "
                "WHERE p.plan_id=?", (plan["plan_id"],),
            ).fetchone()
            assert row == ("requested", "sent")
        if self.unknown:
            raise TimeoutError("SYNTHETIC-PRIVATE-DATA")
        return {"status": "accepted", "order_no": f'SAMPLE-{plan["ticker"]}'}

    def track(self, connection, plan_id, order_id, order_no, plan, policy, may_revise):
        self.trace.append(("track", plan["side"]))
        quantity, ticker, price = plan["quantity"], plan["ticker"], plan["limit_price"]
        partial = self.partial and plan["side"] == "sell"
        if partial or self.unfinished:
            quantity = 1
        if plan["side"] == "sell":
            self.positions[ticker] -= quantity
            self.cash += int(quantity * price)
            if not self.positions[ticker]:
                self.positions.pop(ticker)
        else:
            self.positions[ticker] = self.positions.get(ticker, 0) + quantity
            self.cash -= int(quantity * price)
        if partial:
            # 테스트에서 취소 접수까지 기록하고 체결 결과를 확정했다고 가정한다.
            with db.transaction(connection):
                cancel_id = db.record_order_request(connection, plan_id, NOW, kind="cancel")
            with db.transaction(connection):
                db.record_order_response(connection, cancel_id, "accepted", order_no="SAMPLE-CANCEL", responded_at=NOW)
        return {"complete": not self.unfinished, "fills": [
            {"fill_seq": "1", "quantity": quantity, "price": price, "filled_at": NOW.isoformat()},
        ]}

    def settle(self, connection, *, cancel):
        pass  # 정리하지 못한 경우. 실제 정리는 test_fill_tracker, test_services에서 확인한다

    def reconcile(self, before, after, fills):
        self.trace.append(("reconcile", before["cash_available"], after["cash_available"], len(fills)))
        return self.mismatch


@pytest.fixture
def setup(tmp_path):
    database = tmp_path / "operation.sqlite3"
    services = SampleServices(database)
    messages = []
    options = {
        "settings": yaml.safe_load((FIXTURES / "week2_operations.yaml").read_text(encoding="utf-8")),
        "db_path": database, "lock_path": tmp_path / "rebalance.lock", "stop_path": tmp_path / "STOP",
        "clock": lambda: NOW, "notifier": Notifier(environ={}, output=messages.append),
    }
    return services, options, messages


def test_execution_lock_released_after_use(tmp_path):
    path = tmp_path / "rebalance.lock"
    with execution_lock(path) as acquired:
        assert acquired
        with execution_lock(path) as second:
            assert not second
    with execution_lock(path) as acquired:
        assert acquired


def _query(options, sql, args=()):
    with closing(sqlite3.connect(options["db_path"])) as connection:
        return connection.execute(sql, args).fetchall()


def test_plan_records_without_submitting_or_counting_orders(setup):
    services, options, messages = setup
    result = run_rebalance(services, **options)
    assert result.status == "ok"
    assert [event[0] for event in services.trace] == ["prices", "targets", "account", "plans"]
    assert _query(options, "SELECT count(*) FROM targets") == [(2,)]
    assert _query(options, "SELECT status, gate_result FROM order_plans") == [("planned", "[]"), ("planned", "[]")]
    assert _query(options, "SELECT count(*) FROM orders") == [(0,)]
    assert _query(options, "SELECT count(*) FROM fills") == [(0,)]
    assert any("주문 전송 없음" in message for message in messages)


def test_stop_file_keeps_block_reasons_and_no_orders(setup):
    services, options, _ = setup
    options["stop_path"].touch()
    result = run_rebalance(services, **options)
    assert result.status == "skipped"
    rows = _query(options, "SELECT status, gate_result FROM order_plans")
    assert rows and all(status == "blocked" and "STOP_FILE" in json.loads(reason) for status, reason in rows)
    assert _query(options, "SELECT count(*) FROM orders") == [(0,)]


def test_locked_run_records_status_without_starting_services(setup):
    services, options, _ = setup
    with execution_lock(options["lock_path"]):
        result = run_rebalance(services, **options)
    assert result.status == "locked" and not services.trace
    assert _query(options, "SELECT status, skip_reason FROM runs") == [("locked", "EXECUTION_LOCKED")]


def test_trade_orders_sell_then_refresh_cash_then_buy_and_reconcile(setup):
    services, options, messages = setup
    result = run_rebalance(services, **options, mode="trade")
    assert result.status == "ok", result.reason
    key_events = [event for event in services.trace if event[0] in {"plans", "place", "track", "reconcile"}]
    assert key_events == [
        ("plans", None, 30000), ("place", "sell", 2), ("track", "sell"),
        ("plans", "buy", 50000), ("place", "buy", 3), ("track", "buy"),
        ("reconcile", 30000, 5000, 2),
    ]
    assert _query(options, "SELECT side, quantity, status FROM order_plans ORDER BY side") == [
        ("buy", 3, "done"), ("sell", 2, "done"),
    ]
    assert _query(options, "SELECT status FROM orders ORDER BY id") == [("accepted",), ("accepted",)]
    assert _query(options, "SELECT quantity FROM fills ORDER BY order_id") == [(2,), (3,)]
    assert _query(options, "SELECT status FROM reconciliations") == [("resolved",)]
    assert _query(options, "SELECT count(*) FROM snapshots") == [(3,)]
    assert any("체결" in message for message in messages)


def test_lost_response_is_unknown_stops_and_blocks_next_run(setup):
    services, options, messages = setup
    services.unknown = True
    result = run_rebalance(services, **options, mode="trade")
    assert (result.status, result.reason) == ("failed", "ORDER_UNKNOWN")
    assert [event for event in services.trace if event[0] == "place"] == [("place", "sell", 2)]
    assert _query(options, "SELECT status, order_no, responded_at FROM orders") == [("unknown", None, None)]
    assert not any("SYNTHETIC-PRIVATE-DATA" in message for message in messages)
    services.trace.clear()
    again = run_rebalance(services, **options, mode="trade")
    assert again.reason == "UNRESOLVED_ORDERS" and not services.trace


def test_partial_and_cancelled_sell_recalculates_buys(setup):
    services, options, _ = setup
    services.partial = True
    result = run_rebalance(services, **options, mode="trade")
    assert result.status == "ok", result.reason
    assert [event for event in services.trace if event[0] == "place"] == [
        ("place", "sell", 2), ("place", "buy", 2)]
    assert _query(options, "SELECT kind,status FROM orders ORDER BY id") == [
        ("new", "accepted"), ("cancel", "accepted"), ("new", "accepted")]
    assert _query(options, "SELECT quantity FROM fills ORDER BY order_id") == [(1,), (2,)]
    assert _query(options, "SELECT status FROM reconciliations") == [("resolved",)]


def test_unfinished_sell_is_left_pending_and_never_buys(setup):
    services, options, _ = setup
    services.unfinished = True
    result = run_rebalance(services, **options, mode="trade")
    assert result.reason == "ORDER_NOT_FULLY_FILLED"
    assert _query(options, "SELECT status FROM order_plans WHERE side='sell'") == [("sent",)]
    assert _query(options, "SELECT count(*) FROM reconciliations") == [(0,)]
    assert not any(event[:2] == ("place", "buy") for event in services.trace)


@pytest.mark.parametrize("bad_time", ["2026-11-30T09:14:59+09:00", "2026-11-30T15:10:00+09:00",
                                     "2026-11-30T15:10:01+09:00"])
def test_trade_outside_strategy_window_does_not_start_services(setup, bad_time):
    services, options, _ = setup
    options["clock"] = lambda: datetime.fromisoformat(bad_time)
    result = run_rebalance(services, **options, mode="trade")
    assert result.reason == "OUTSIDE_ORDER_WINDOW" and not services.trace


def test_live_confirmation_and_broker_environment_checks(setup):
    services, options, _ = setup
    with pytest.raises(ValueError, match="confirm-live"):
        run_rebalance(services, **options, mode="trade", env="live")
    result = run_rebalance(services, **options, mode="trade", env="live", confirm_live=True)
    assert result.reason == "BROKER_ENV_MISMATCH" and not services.trace


def test_duplicate_plan_blocks_all_requests(setup):
    services, options, _ = setup
    services.sample["plans"].append(dict(services.sample["plans"][0]))
    result = run_rebalance(services, **options, mode="trade")
    assert result.reason == "PLAN_GATE_BLOCKED"
    assert _query(options, "SELECT count(*) FROM orders") == [(0,)]
    status, reason = _query(options, "SELECT status,gate_result FROM order_plans WHERE side='sell'")[0]
    assert status == "blocked" and "DUPLICATE_TICKER" in json.loads(reason)


def test_daily_limit_counts_sell_before_recomputed_buy(setup):
    services, options, _ = setup
    # 매도 전에는 매수 수량이 0이다. 매도 후 새 매수 계획을 받을 때 남은 주문 한도를 확인한다.
    services.sample["plans"][1]["quantity"] = 0
    options["settings"]["max_daily_orders"] = 1
    result = run_rebalance(services, **options, mode="trade")
    assert result.reason == "BUY_GATE_BLOCKED"
    assert [event for event in services.trace if event[0] == "place"] == [("place", "sell", 2)]
    status, reason = _query(options, "SELECT status,gate_result FROM order_plans WHERE side='buy'")[0]
    assert status == "blocked" and "DAILY_LIMIT" in json.loads(reason)


def test_known_buy_halt_blocks_sells_before_any_request(setup):
    services, options, _ = setup
    services.sample["quotes"]["000002"]["halted"] = True
    result = run_rebalance(services, **options, mode="trade")
    assert result.reason == "PLAN_GATE_BLOCKED"
    assert _query(options, "SELECT count(*) FROM orders") == [(0,)]
    assert not any(event[0] == "place" for event in services.trace)


def test_buy_insufficient_pre_sale_cash_can_be_recalculated_after_sells(setup):
    services, options, _ = setup
    services.sample["plans"][1]["quantity"] = 3  # 45,000원 > 매도 전 보유 현금 30,000원
    result = run_rebalance(services, **options, mode="trade")
    assert result.status == "ok", result.reason
    assert [event for event in services.trace if event[0] == "place"] == [("place", "sell", 2), ("place", "buy", 3)]


def test_initial_daily_limit_blocks_plan_before_first_sell(setup):
    services, options, _ = setup
    options["settings"]["max_daily_orders"] = 1
    result = run_rebalance(services, **options, mode="trade")
    assert result.reason == "PLAN_GATE_BLOCKED"
    assert _query(options, "SELECT count(*) FROM orders") == [(0,)]


def test_plan_reserves_cash_across_multiple_buys_without_requests(setup):
    services, options, _ = setup
    quote = dict(services.sample["quotes"]["000002"])
    services.sample["quotes"]["000003"] = quote
    services.sample["targets"].append({**services.sample["targets"][1], "ticker": "000003", "target_weight": 0.2})
    services.sample["plans"] = [
        {"ticker": "000002", "side": "buy", "quantity": 1, "limit_price": 15000},
        {"ticker": "000003", "side": "buy", "quantity": 2, "limit_price": 15000},
    ]
    result = run_rebalance(services, **options)
    assert result.reason == "PLAN_GATE_BLOCKED"
    assert _query(options, "SELECT count(*) FROM orders") == [(0,)]
    status, reason = _query(options, "SELECT status,gate_result FROM order_plans WHERE ticker='000003'")[0]
    assert status == "blocked" and "INSUFFICIENT_CASH" in json.loads(reason)


def test_plan_blocks_buy_not_in_the_selected_targets(setup):
    services, options, _ = setup
    services.sample["targets"][1]["target_weight"] = 0
    result = run_rebalance(services, **options, mode="trade")
    assert result.reason == "PLAN_GATE_BLOCKED"
    status, reasons = _query(options, "SELECT status,gate_result FROM order_plans WHERE side='buy'")[0]
    assert status == "blocked" and "NO_BUY_TARGET" in json.loads(reasons)
    assert _query(options, "SELECT count(*) FROM orders") == [(0,)]


def test_future_signal_is_rejected_before_planning(setup):
    services, options, _ = setup
    services.sample["targets"][0]["as_of"] = "2026-11-30"
    result = run_rebalance(services, **options)
    assert result.reason == "TARGETS_INVALID"
    assert _query(options, "SELECT count(*) FROM order_plans") == [(0,)]


def test_reconciliation_mismatch_is_open_and_alerted(setup):
    services, options, messages = setup
    services.mismatch = [{"ticker": "000002", "expected": 3, "actual": 2}]
    result = run_rebalance(services, **options, mode="trade")
    assert result.reason == "BALANCE_MISMATCH" and result.status == "failed"
    assert _query(options, "SELECT status FROM reconciliations") == [("open",)]
    assert any("[mismatch]" in message for message in messages)


def test_offline_cli_input_cannot_enable_trade():
    with pytest.raises(SystemExit) as exc:
        main(["--env", "paper", "--mode", "trade", "--input", str(FIXTURES / "week2_operations.json")])
    assert exc.value.code == 2
