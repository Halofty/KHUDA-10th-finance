"""재시작 시 유일한 주문을 복원하고, 애매한 요청은 재전송하지 않는지 검증한다."""

from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from jobs.rebalance import run_rebalance
from khuda_quant.execution.recovery import recover_orders
from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import db

REQUESTED = datetime.fromisoformat("2026-12-21T15:00:01+09:00")
NOW = REQUESTED + timedelta(minutes=5)
TICKER = "000002"
SETTINGS = {
    "order_window": "09:15~15:10",
    "max_order_krw": 100_000, "max_daily_orders": 20,
    "strategy": {"name": "test"},
    "execution": {"order_type": "best_limit", "fill_wait_sec": 180, "max_retries": 3,
                  "on_unfilled": "reprice", "recheck_before_retry": True},
}


def broker_row(no, *, qty=2, filled=2, remaining=0, cancelled=0, parent="", clock="150003", kind=None):
    row = {"order_no": no, "org_no": "12345", "orig_order_no": parent,
           "order_date": REQUESTED.strftime("%Y%m%d"), "order_time": clock,
           "ticker": TICKER, "side": "buy", "qty": qty, "filled_qty": filled,
           "filled_amt": filled * 10000, "remaining_qty": remaining, "cancelled_qty": cancelled, "rejected_qty": 0}
    if kind:
        row["order_kind"] = kind
    return row


class Broker:
    def __init__(self, rows, positions):
        self.rows = {row["order_no"]: row for row in rows}
        self.positions = positions
        self.cancelled = []
        self.queried_days = []

    def find_orders(self, ticker, side, *, day):
        self.queried_days.append(day)
        return list(self.rows.values())

    def fills(self, order_no, *, day=None):
        if day is not None:
            self.queried_days.append(day)
        return self.rows.get(order_no)

    def holdings(self):
        return {t: {"qty": q} for t, q in self.positions.items()}

    def cancel(self, order_no, org_no):
        self.cancelled.append(order_no)
        self.rows[order_no]["cancelled_qty"] += self.rows[order_no]["remaining_qty"]
        self.rows[order_no]["remaining_qty"] = 0
        return {"order_no": f"C-{order_no}", "org_no": org_no}

    def place(self, *args):
        pytest.fail("복원 중 신규 주문 전송 금지")

    def revise(self, *args):
        pytest.fail("복원 중 정정 재전송 금지")


def seed(connection, *, accepted=False):
    with db.transaction(connection):
        db.start_run(connection, "old-run", REQUESTED)
        db.save_snapshot(connection, "old-run", REQUESTED,
                         {"positions": {}, "cash_available": 40000, "market_values": {}})
        plan_id = db.save_plan(connection, "old-run",
                               {"ticker": TICKER, "side": "buy", "quantity": 2, "limit_price": None})
        order_id = db.record_order_request(connection, plan_id, REQUESTED)
        if accepted:
            db.record_order_response(connection, order_id, "accepted", order_no="N1", responded_at=REQUESTED)
        else:
            db.record_order_response(connection, order_id, "unknown")
    return plan_id, order_id


def restore(broker, connection):
    return recover_orders(broker, connection, SETTINGS, clock=lambda: NOW,
                          sleep=lambda seconds: pytest.fail("만료된 잔량의 대기가 필요하지 않음"))


def test_unique_unknown_new_order_recovers_once():
    with closing(db.connect(":memory:")) as connection:
        plan_id, order_id = seed(connection)
        broker = Broker([broker_row("N1")], {TICKER: 2})
        assert restore(broker, connection) is None
        assert restore(broker, connection) is None
        assert tuple(connection.execute("SELECT status,order_no FROM orders WHERE id=?", (order_id,)).fetchone()) == (
            "accepted", "N1")
        assert db.filled_quantity_for_plan(connection, plan_id) == 2
        assert not db.has_unresolved_orders(connection)
        assert broker.queried_days == [REQUESTED.date()] and not broker.cancelled


@pytest.mark.parametrize("rows", [
    [],
    [broker_row("N1"), broker_row("N2")],
    [broker_row("N1", clock="145959")],
    [broker_row("N1", clock="150103")],
    [broker_row("N1", qty=1, filled=1)],
    [broker_row("N1", parent="OTHER")],
])
def test_absent_ambiguous_or_unrelated_request_stays_unknown(rows):
    with closing(db.connect(":memory:")) as connection:
        plan_id, _ = seed(connection)
        broker = Broker(rows, {})
        assert restore(broker, connection) == "UNRESOLVED_ORDERS"
        assert db.has_unresolved_orders(connection)
        assert db.orders_for_plan(connection, plan_id)[0]["status"] == "unknown"
        assert not broker.cancelled


def test_revision_response_recovery_uses_parent_kind_and_total():
    with closing(db.connect(":memory:")) as connection:
        plan_id, order_id = seed(connection, accepted=True)
        with db.transaction(connection):
            db.record_cumulative_fill(connection, order_id, "N1", 1, 10000, REQUESTED)
            revise_id = db.record_order_request(connection, plan_id, REQUESTED + timedelta(minutes=3), kind="revise")
        child = broker_row("R1", qty=1, filled=1, parent="N1", clock="150302", kind="revise")
        broker = Broker([broker_row("N1", filled=1), child], {TICKER: 2})
        assert restore(broker, connection) is None
        assert db.filled_quantity_for_plan(connection, plan_id) == 2
        assert db.orders_for_plan(connection, plan_id)[1]["id"] == revise_id
        assert db.orders_for_plan(connection, plan_id)[1]["order_no"] == "R1"
        assert connection.execute("SELECT count(*) FROM fills").fetchone()[0] == 2


def test_untyped_revision_is_not_guessed():
    with closing(db.connect(":memory:")) as connection:
        plan_id, _ = seed(connection, accepted=True)
        with db.transaction(connection):
            db.record_order_request(connection, plan_id, REQUESTED + timedelta(minutes=3), kind="revise")
        broker = Broker([broker_row("N1", filled=1),
                         broker_row("R1", qty=1, filled=1, parent="N1", clock="150302")], {TICKER: 2})
        assert restore(broker, connection) == "UNRESOLVED_ORDERS"
        assert db.orders_for_plan(connection, plan_id)[1]["status"] == "requested"


def test_zero_remaining_without_fill_or_cancel_proof_is_unresolved():
    with closing(db.connect(":memory:")) as connection:
        plan_id, _ = seed(connection, accepted=True)
        broker = Broker([broker_row("N1", filled=1)], {TICKER: 1})
        assert restore(broker, connection) == "UNRESOLVED_ORDERS"
        assert db.has_unresolved_orders(connection) and not broker.cancelled
        assert db.filled_quantity_for_plan(connection, plan_id) == 1


def test_accepted_remaining_quantity_is_cancelled_and_reconciled():
    with closing(db.connect(":memory:")) as connection:
        plan_id, _ = seed(connection, accepted=True)
        broker = Broker([broker_row("N1", filled=1, remaining=1)], {TICKER: 1})
        assert restore(broker, connection) is None
        assert broker.cancelled == ["N1"]
        assert [row["kind"] for row in db.orders_for_plan(connection, plan_id)] == ["new", "cancel"]
        assert db.filled_quantity_for_plan(connection, plan_id) == 1
        assert not db.has_unresolved_orders(connection)


def test_accepted_cancel_is_not_sent_twice():
    with closing(db.connect(":memory:")) as connection:
        plan_id, _ = seed(connection, accepted=True)
        with db.transaction(connection):
            cancel_id = db.record_order_request(connection, plan_id, REQUESTED + timedelta(minutes=3), kind="cancel")
            db.record_order_response(connection, cancel_id, "accepted", order_no="C1")
        broker = Broker([broker_row("N1", filled=1, remaining=1)], {TICKER: 1})
        assert restore(broker, connection) == "UNRESOLVED_ORDERS"
        assert db.has_unresolved_orders(connection) and not broker.cancelled


def test_recovery_mismatch_blocks_until_holdings_match():
    with closing(db.connect(":memory:")) as connection:
        plan_id, _ = seed(connection, accepted=True)
        broker = Broker([broker_row("N1")], {TICKER: 1})
        assert restore(broker, connection) == "RECOVERY_BALANCE_MISMATCH"
        assert restore(broker, connection) == "RECOVERY_BALANCE_MISMATCH"
        assert db.has_unresolved_orders(connection)
        assert connection.execute("SELECT count(*) FROM reconciliations WHERE status='open'").fetchone()[0] == 1
        broker.positions[TICKER] = 2
        assert restore(broker, connection) is None
        assert not db.has_unresolved_orders(connection)
        assert db.filled_quantity_for_plan(connection, plan_id) == 2
        assert connection.execute("SELECT count(*) FROM reconciliations WHERE status='open'").fetchone()[0] == 0


def test_interrupted_after_all_orders_closed_still_requires_balance_check():
    with closing(db.connect(":memory:")) as connection:
        plan_id, order_id = seed(connection, accepted=True)
        with db.transaction(connection):
            db.record_cumulative_fill(connection, order_id, "N1", 2, 20000, REQUESTED)
            db.finish_plan(connection, plan_id)
            db.fail_interrupted_runs(connection, "next-run", NOW)
        assert not db.has_unresolved_orders(connection) and db.needs_order_recovery(connection)
        broker = Broker([], {TICKER: 2})
        assert restore(broker, connection) is None
        assert not db.needs_order_recovery(connection)
        assert not broker.queried_days


def test_trade_recovers_before_planning_and_marks_interrupted_run(tmp_path):
    path = tmp_path / "operations.sqlite3"
    with closing(db.connect(path)) as connection:
        seed(connection)
    broker = Broker([broker_row("N1")], {TICKER: 2})
    alerts, sequence = [], []

    def recover(connection):
        sequence.append("recover")
        return restore(broker, connection)

    def refresh(*_):
        sequence.append("market")
        return {"quotes": {}, "data_problems": []}

    services = SimpleNamespace(
        broker_env="demo", recover=recover, refresh_prices=refresh,
        target_weights=lambda *_: [{"ticker": TICKER, "target_weight": 0.0, "as_of": "2026-12-18",
                                    "execution_date": "2026-12-21", "strategy_version": "test"}],
        account=lambda *_: {"positions": broker.positions, "sellable": broker.positions,
                            "market_values": {TICKER: 20000}, "cash_available": 20000},
        order_plans=lambda *_, **kw: [], quote=lambda *_: None, place=broker.place,
        track=lambda *_: None, reconcile=lambda *_: [],
    )
    result = run_rebalance(services, settings=SETTINGS, db_path=path, lock_path=tmp_path / "lock",
                           stop_path=tmp_path / "STOP", mode="trade", clock=lambda: NOW,
                           notifier=Notifier(environ={}, output=alerts.append))
    assert result.status == "ok" and sequence == ["recover", "market"]
    with closing(db.connect(path)) as connection:
        assert tuple(connection.execute(
            "SELECT status,skip_reason FROM runs WHERE run_id='old-run'").fetchone()) == (
                "failed", "INTERRUPTED_PREVIOUS_RUN")
        assert not db.has_unresolved_orders(connection)
