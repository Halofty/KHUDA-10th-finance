"""KIS 대역과 임시 SQLite로 KPI의 수치와 판정 경계를 검증한다."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
import json

import pytest

from jobs import kpi_events
from khuda_quant.kis.client import KisError, KisUnknown
from khuda_quant.kis.services import KisServices
from khuda_quant.reporting import kpi
from khuda_quant.store import db
from khuda_quant.store import kpi as evidence

if __package__:
    from .test_services import IOC, MONDAY, WINNERS, KisDouble, flow
else:
    from test_services import IOC, MONDAY, WINNERS, KisDouble, flow


TICKER = WINNERS[0]
PLAN = [{"ticker": TICKER, "side": "buy", "quantity": 10, "limit_price": 14505}]


def recorded_plans(run):
    return {(ticker, side): (quantity, price) for ticker, side, quantity, price in run.query(
        "SELECT p.ticker, p.side, i.quantity, i.reference_price FROM kpi_initial_plans i JOIN order_plans p USING (plan_id)"
    )}


def recorded_fills(run):
    return run.query("SELECT p.ticker, p.side, f.quantity, f.price FROM fills f "
                     "JOIN orders o ON o.id=f.order_id JOIN order_plans p USING (plan_id) ORDER BY f.order_id, f.fill_seq")


def filled_quantities(fills):
    totals = Counter()
    for ticker, side, quantity, _ in fills:
        totals[ticker, side] += quantity
    return totals


def recorded_dispatches(run):
    rows = run.query(
        "SELECT o.id, p.ticker, p.side, d.attempted_at, o.kind, d.prior_order_id, "
        "d.quantity, d.reason, c.inputs, d.book FROM kpi_order_dispatches d "
        "JOIN orders o ON o.id=d.order_id JOIN order_plans p USING (plan_id) "
        "LEFT JOIN kpi_order_checks c USING (check_id) ORDER BY d.dispatch_id"
    )
    dispatches, first_books = [], {}
    for order_id, ticker, side, at, kind, prior, quantity, reason, inputs, book in rows:
        check = json.loads(inputs) if inputs else {}
        approved = None
        if reason == "ioc_remainder":
            cancelled = check.get("confirmed_cancelled_quantity")
            approved = None if cancelled is None else quantity == cancelled
        elif reason == "confirmed_rejection":
            confirmed = check.get("confirmed_rejection_order_id")
            approved = None if confirmed is None else prior == confirmed
        dispatches.append(kpi.Dispatch(order_id, ticker, side, datetime.fromisoformat(at), kind, prior, approved))
        first_books.setdefault((ticker, side), json.loads(book) if book else None)
    return dispatches, first_books


def install_book(monkeypatch):
    def book(broker, ticker):
        price = broker._price(ticker)
        return {"bid": price - 5, "ask": price + 5, "received_at": broker.clock().isoformat()}

    monkeypatch.setattr(KisDouble, "order_book", book, raising=False)


@pytest.mark.parametrize("filled, outcome", [(10, "pass"), (9, "pass"), (6, "fail"), (0, "fail")])
def test_completed_paper_round_scores_full_partial_and_zero_fills(flow, monkeypatch, filled, outcome):
    install_book(monkeypatch)
    run = flow(plans=PLAN, fill=lambda n, quantity: filled, execution={**IOC, "ioc_max_reorders": 0})
    assert run.status == "ok"
    fills = recorded_fills(run)
    dispatches, books = recorded_dispatches(run)
    completion = kpi.completion_rate(recorded_plans(run), filled_quantities(fills), settled=True)
    slippage = kpi.average_slippage(fills, books, settled=True)
    assert (completion.status, completion.value) == (outcome, filled * 10)
    assert kpi.duplicate_orders(dispatches, settled=True) == kpi.Assessment("pass", 0, 0, 1)
    assert (slippage.status, slippage.value) == (("pass", 0) if filled else ("not_applicable", None))


def test_order_retry_uses_cancel_confirmation_from_sqlite(flow, monkeypatch, tmp_path):
    install_book(monkeypatch)
    run = flow(plans=PLAN, fill=lambda number, quantity: 4 if number == 1 else quantity)
    assert run.status == "ok"
    dispatches, books = recorded_dispatches(run)
    assert kpi.duplicate_orders(dispatches, settled=True) == kpi.Assessment("pass", 0, 0, 2)
    assert kpi.completion_rate(recorded_plans(run), filled_quantities(recorded_fills(run)), settled=True).value == 100
    assert kpi.average_slippage(recorded_fills(run), books, settled=True).measured_count == 2

    with closing(db.connect(tmp_path / "t.sqlite3")) as connection:
        evidence.record_dispatch(connection, dispatches[1].order_id, None, MONDAY + timedelta(seconds=11),
                                 6, "ioc_limit", "ioc_remainder", prior_order_id=dispatches[0].order_id)
    dispatches, _ = recorded_dispatches(run)
    assert kpi.duplicate_orders(dispatches, settled=True) == kpi.Assessment("fail", 1, 1, 3)


@pytest.mark.parametrize("prior, approval, status", [(None, None, "fail"), (1, None, "unmeasurable"),
                                                    (1, False, "fail"), (1, True, "pass")])
def test_repeat_new_order_requires_matching_and_confirmed_predecessor(prior, approval, status):
    orders = [kpi.Dispatch(1, TICKER, "buy", MONDAY),
              kpi.Dispatch(2, TICKER, "buy", MONDAY + timedelta(seconds=10),
                           prior_order_id=prior, authorized_retry=approval)]
    assert kpi.duplicate_orders(orders, settled=True).status == status


def test_confirmed_rejection_and_manual_retry_link_across_runs(flow, monkeypatch):
    install_book(monkeypatch)
    first = flow(plans=PLAN, error=KisError("시험용 증권사 거절"))
    assert first.reason == "ORDER_REJECTED"
    first.broker.error = None
    resumed = flow(plans=PLAN, broker=first.broker, start=MONDAY + timedelta(minutes=1))
    dispatches, _ = recorded_dispatches(resumed)
    assert resumed.status == "ok" and len(dispatches) == 2
    assert dispatches[1].prior_order_id == dispatches[0].order_id and dispatches[1].authorized_retry is True
    assert kpi.duplicate_orders(dispatches, settled=True).status == "pass"
    assert kpi.duplicate_orders(dispatches[1:], settled=True).status == "unmeasurable"


def test_unknown_order_is_provisional_then_recovery_does_not_resend(flow, monkeypatch):
    original = KisDouble.place

    def lose_response(self, *args):
        original(self, *args)
        raise KisUnknown("시험용 응답 유실")

    with monkeypatch.context() as patch:
        patch.setattr(KisDouble, "place", lose_response)
        patch.setattr(KisServices, "settle", lambda *args, **kwargs: None)
        run = flow(plans=PLAN, fill=lambda n, quantity: 6)
    assert run.reason == "ORDER_UNKNOWN" and run.query("SELECT status FROM orders") == [("unknown",)]
    dispatches, _ = recorded_dispatches(run)
    assert kpi.duplicate_orders(dispatches, settled=False).status == "provisional"
    assert kpi.completion_rate(recorded_plans(run), {}, settled=False).status == "provisional"

    resumed = flow(plans=PLAN, broker=run.broker, start=MONDAY + timedelta(minutes=1))
    assert resumed.reason == "PLAN_GATE_BLOCKED"
    assert resumed.query("SELECT status FROM orders") == [("accepted",)]
    assert len(resumed.broker.orders) == 1
    dispatches, _ = recorded_dispatches(resumed)
    assert kpi.duplicate_orders(dispatches, settled=True) == kpi.Assessment("pass", 0, 0, 1)
    assert kpi.completion_rate(recorded_plans(run), filled_quantities(recorded_fills(run)), settled=True).value == 60


@pytest.mark.parametrize("side, price, bp, status", [("buy", 10010, 10, "pass"), ("buy", 10011, 11, "fail"),
                                                      ("sell", 9989, 11, "fail"), ("sell", 10011, -11, "pass")])
def test_slippage_threshold_and_direction(side, price, bp, status):
    actual = kpi.average_slippage([(TICKER, side, 1, price)], {(TICKER, side): {"bid": 9995, "ask": 10005}}, settled=True)
    assert (actual.status, actual.value) == (status, bp)


def test_slippage_uses_first_midpoint_and_reference_notional_weight():
    other = WINNERS[1]
    fills = [(TICKER, "buy", 6, 10005), (TICKER, "buy", 4, 10010), (other, "sell", 5, 19800)]
    books = {(TICKER, "buy"): {"bid": 9995, "ask": 10005}, (other, "sell"): {"bid": 19995, "ask": 20005}}
    outcome = kpi.average_slippage(fills, books, settled=True)
    assert outcome == kpi.Assessment("fail", Decimal("53.5"), 1070, 200000, 3)
    incomplete = kpi.average_slippage(fills, {(TICKER, "buy"): books[TICKER, "buy"]}, settled=True)
    assert incomplete == kpi.Assessment("unmeasurable", 7, 70, 100000, 2)


def test_completion_keeps_original_prices_and_caps_fills_by_symbol_and_side():
    first, second = WINNERS
    planned = {(first, "sell"): (100, 10000), (second, "buy"): (100, 10000)}
    filled = {(first, "sell"): 95, (second, "buy"): 85}
    assert kpi.completion_rate(planned, filled, settled=True) == kpi.Assessment("pass", 90, 1800000, 2000000)
    filled[first, "sell"] = 120
    assert kpi.completion_rate(planned, filled, settled=True).value == Decimal("92.5")


def test_stop_interval_compares_dispatch_only_and_excludes_cancel(tmp_path):
    path = tmp_path / "events.sqlite3"
    for kind, at in (("stop_created", MONDAY), ("stop_cleared", MONDAY + timedelta(seconds=10))):
        assert kpi_events.main([kind, "stop-1", "--at", at.isoformat(), "--db", str(path), "--trial"]) == 0
    with closing(db.connect(path)) as connection:
        start, end = [datetime.fromisoformat(row[0]) for row in connection.execute(
            "SELECT occurred_at FROM kpi_operator_events ORDER BY occurred_at"
        )]
    orders = [kpi.Dispatch(1, TICKER, "buy", start - timedelta(seconds=1)),
              kpi.Dispatch(2, TICKER, "buy", start),
              kpi.Dispatch(3, TICKER, "buy", start + timedelta(seconds=1), kind="cancel"),
              kpi.Dispatch(4, TICKER, "buy", end)]
    assert kpi.stop_violations(orders, [(start, end)]) == kpi.Assessment("fail", 1, 1, 3)
    assert kpi.stop_violations([orders[-1]], [(start, end)]).value == 0
    assert kpi.stop_violations(orders, None).status == "unmeasurable"


def test_no_scheduled_trade_and_missing_data_have_distinct_statuses():
    assert kpi.completion_rate({}, {}, settled=True).status == "not_applicable"
    assert kpi.average_slippage([], {}, settled=True).status == "not_applicable"
    assert kpi.completion_rate(None, {}, settled=True).status == "unmeasurable"
    assert kpi.completion_rate({(TICKER, "buy"): (10, None)}, {}, settled=True).status == "unmeasurable"
    assert kpi.duplicate_orders(None, settled=True).status == "unmeasurable"
    assert kpi.average_slippage(None, {}, settled=True).status == "unmeasurable"


def test_unattended_rebalance_requires_all_steps_and_resets_after_failure():
    steps = dict.fromkeys(("plan", "trade", "settle", "daily"), "ok")
    def assess(stages=steps, **changes):
        return kpi.unattended_round(stages, **({"scheduled": True, "automated": True,
                                               "manual_intervention": False, "unresolved": False} | changes))

    assert assess() == "pass"
    assert assess({"plan": "ok"}) == "fail"
    assert assess(manual_intervention=True) == "fail"
    assert assess(unresolved=True) == "fail"
    assert assess(automated=None) == "unmeasurable"
    assert assess(scheduled=False) == "not_applicable"
    assert kpi.unattended_streak(["pass", "fail", "pass"]) == kpi.UnattendedStreak("fail", 1, 1, 2, 3)
    assert kpi.unattended_streak(["pass", "not_applicable", "pass", "pass"]) == kpi.UnattendedStreak("pass", 3, 3, 3, 3)
