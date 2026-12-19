"""fill_tracker: 3분 대기 → 정정(최대 n회, 직전 iNAV 괴리 확인) → 취소, 마감 시각, 응답 없음, 조회 실패, 남은 주문 정리(settle)를 가짜 broker와 실제 SQLite로 검증한다."""

from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from khuda_quant.execution.fill_tracker import settle, track
from khuda_quant.kis.client import KisError, KisUnknown
from khuda_quant.store import db

START = datetime(2026, 12, 7, 15, 0, tzinfo=ZoneInfo("Asia/Seoul"))
DEADLINE = START.replace(minute=10)
POLICY = {"order_type": "best_limit", "fill_wait_sec": 180, "on_unfilled": "reprice", "max_retries": 3}
PRICE = 10_000


class FakeBroker:
    # fills를 부를 때마다 script의 누적 체결 수량을 하나씩 진행한다 (마지막 값 유지)
    def __init__(self, script, unknown=(), nav_gap=0.001):
        self.script, self.unknown, self.calls, self.nav_gap = script, set(unknown), [], nav_gap
        self.orders = {"N1": {"qty": 10, "filled": 0, "closed": 0}}

    def fills(self, order_no):
        o = self.orders[order_no]
        steps = self.script.get(order_no, [0])
        o["filled"] = max(o["filled"], min(steps.pop(0) if len(steps) > 1 else steps[0], o["qty"] - o["closed"]))
        return {"order_no": order_no, "org_no": "91252", "ticker": "069500", "side": "buy", "qty": o["qty"], "filled_qty": o["filled"], "filled_amt": o["filled"] * PRICE,
                "remaining_qty": o["qty"] - o["filled"] - o["closed"], "cancelled_qty": o["closed"], "rejected_qty": 0}

    def _close(self, op, order_no, new_no):
        self.calls.append(op)
        if op in self.unknown:
            raise KisUnknown(op)
        o = self.orders[order_no]
        left = o["qty"] - o["filled"] - o["closed"]
        o["closed"] += left
        if op == "revise":
            self.orders[new_no] = {"qty": left, "filled": 0, "closed": 0}
        return {"order_no": new_no, "org_no": "91252"}

    def quote(self, ticker):
        self.calls.append("quote")
        if self.nav_gap == "error":
            raise KisError("조회 실패")
        return {"ticker": ticker, "halted": False, "nav_gap": self.nav_gap}

    def revise(self, order_no, org_no, order_type):
        return self._close("revise", order_no, f"R{self.calls.count('revise') + 1}")

    def cancel(self, order_no, org_no):
        return self._close("cancel", order_no, "C1")


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, sec):
        self.now += timedelta(seconds=sec)


@pytest.fixture
def setup(tmp_path):
    with closing(db.connect(tmp_path / "t.sqlite3")) as connection:
        with db.transaction(connection):
            db.start_run(connection, "run", START)
            plan_id = db.save_plan(connection, "run", {"ticker": "069500", "side": "buy", "quantity": 10})
            db.set_gate_result(connection, plan_id, [])
            order_id = db.record_order_request(connection, plan_id, START)
            db.record_order_response(connection, order_id, "accepted", order_no="N1", responded_at=START)
        yield connection, plan_id, order_id


def run(setup, broker, policy=POLICY, start=START, org_no=None):
    connection, plan_id, order_id = setup
    clock = Clock(start)
    report = track(broker, connection, plan_id, order_id, "N1", policy, DEADLINE, may_revise=lambda: True, org_no=org_no, clock=clock, sleep=clock.sleep)
    kinds = [tuple(r) for r in connection.execute("SELECT kind, status FROM orders ORDER BY id")]
    return report, kinds, clock


def test_fills_at_once(setup):
    report, kinds, _ = run(setup, FakeBroker({"N1": [10]}))
    assert report["complete"] and report["filled_qty"] == 10 and report["filled_amt"] == 100_000
    assert report["fills"][0]["fill_seq"] == "10" and kinds == [("new", "accepted")]


@pytest.mark.parametrize("wrong", [{"ticker": "000001"}, {"side": "sell"}, {"order_date": "20261204"}, {"cancelled_qty": 1}])
def test_contradictory_fill_is_not_taken_as_finished(setup, wrong):
    # 전량 체결로 보여도 종목·방향·주문일이 다르거나 체결 + 취소가 주문 수량을 넘으면 다음 주문으로 넘어가지 않는다
    class Wrong(FakeBroker):
        def fills(self, order_no):
            return {**super().fills(order_no), **wrong}
    assert not run(setup, Wrong({"N1": [10]}), org_no="91252")[0]["complete"]


def test_partial_then_revise_fills_rest(setup):
    # 원주문 4주 체결 후 3분 → 잔량 6주 정정 → 정정 주문에서 전량 체결
    report, kinds, _ = run(setup, FakeBroker({"N1": [4], "R1": [6]}))
    assert report["complete"] and report["filled_qty"] == 10 and report["filled_amt"] == 100_000
    assert [f["quantity"] for f in report["fills"]] == [4]  # rebalance가 다시 기록하는 new 주문 몫
    assert kinds == [("new", "accepted"), ("revise", "accepted")]


def test_never_filled_revises_max_then_cancels(setup):
    report, kinds, clock = run(setup, FakeBroker({}))
    assert report["complete"] and report["filled_qty"] == 0
    assert kinds == [("new", "accepted")] + [("revise", "accepted")] * 3 + [("cancel", "accepted")]
    assert clock.now <= DEADLINE + timedelta(minutes=1)  # 4번 × 3분 = 15:12 → 마감에서 잘림


def test_after_deadline_cancels_without_revise(setup):
    report, kinds, _ = run(setup, FakeBroker({"N1": [2]}), start=DEADLINE)
    assert report["complete"] and report["filled_qty"] == 2
    assert kinds == [("new", "accepted"), ("cancel", "accepted")]


def test_revise_without_response_stops_as_unknown(setup):
    report, kinds, _ = run(setup, FakeBroker({}, unknown={"revise"}))
    assert not report["complete"]
    assert kinds == [("new", "accepted"), ("revise", "unknown")]


def test_cancel_policy_skips_revise(setup):
    report, kinds, _ = run(setup, FakeBroker({"N1": [3]}), {**POLICY, "on_unfilled": "cancel"})
    assert report["complete"] and report["filled_qty"] == 3
    assert kinds == [("new", "accepted"), ("cancel", "accepted")]


@pytest.mark.parametrize("nav_gap", [0.006, -0.006, None, "error"])
def test_bad_quote_before_revise_cancels_instead(setup, nav_gap):
    # 괴리 ±0.5% 밖, NAV 없음, 조회 실패 → 정정하지 않고 잔량 취소
    broker = FakeBroker({"N1": [4]}, nav_gap=nav_gap)
    report, kinds, _ = run(setup, broker)
    assert report["complete"] and report["filled_qty"] == 4
    assert kinds == [("new", "accepted"), ("cancel", "accepted")]
    assert broker.calls == ["quote", "cancel"]


def test_quote_checked_before_every_revise(setup):
    broker = FakeBroker({})
    run(setup, broker)
    assert broker.calls == ["quote", "revise"] * 3 + ["cancel"]  # 마감 뒤엔 시세 확인 없이 취소


class FlakyBroker(FakeBroker):
    """fail(몇 번째 조회, 주문번호, 지금까지의 요청)이 참이면 조회가 실패한다. late: 마지막 조회 뒤 정정 직전에 체결되는 수량."""

    def __init__(self, script, fail, late=0):
        super().__init__(script)
        self.fail, self.late, self.polls = fail, late, 0

    def fills(self, order_no):
        self.polls += 1
        if self.fail(self.polls, order_no, self.calls):
            raise KisUnknown("조회 실패")
        return super().fills(order_no)

    def revise(self, *args):
        self.orders["N1"]["filled"] += self.late
        return super().revise(*args)

    def open_qty(self):
        return sum(o["qty"] - o["filled"] - o["closed"] for o in self.orders.values())


def recorded(setup):
    return setup[0].execute("SELECT coalesce(sum(quantity), 0) FROM fills").fetchone()[0]


@pytest.mark.parametrize("script,fail,start,filled", [
    ({"N1": [0, 10]}, lambda n, no, calls: n == 2, START, 10),  # 기다리는 중
    ({"R1": [10]}, lambda n, no, calls: n == 19, START, 10),  # 3분 대기의 마지막 조회
    ({}, lambda n, no, calls: n == 1, DEADLINE, 0),  # 마감 직전 주문의 유일한 조회
    ({"N1": [3]}, lambda n, no, calls: n == 2, DEADLINE, 3),  # 취소 확인
])
def test_failed_poll_is_retried(setup, script, fail, start, filled):
    broker = FlakyBroker(script, fail)
    report, _, _ = run(setup, broker, start=start, org_no="91252")
    assert report["complete"] and report["filled_qty"] == recorded(setup) == filled and broker.open_qty() == 0


def test_fills_missed_right_after_revise_are_recorded_at_the_end(setup):
    # 원주문이 정정 직전에 4주 체결됐는데 그 직후 조회가 실패 → 끝날 때 다시 조회해 채운다
    broker = FlakyBroker({"R1": [6]}, lambda n, no, calls: n == 20, late=4)
    report, _, _ = run(setup, broker)
    assert report["complete"] and report["filled_qty"] == recorded(setup) == 10


def test_not_complete_when_order_before_revise_cannot_be_checked(setup):
    broker = FlakyBroker({"R1": [6]}, lambda n, no, calls: no == "N1" and "revise" in calls, late=4)
    report, _, _ = run(setup, broker)
    assert not report["complete"] and report["filled_qty"] == 6  # 4주를 모르므로 완료로 보고하지 않는다


@pytest.mark.parametrize("org_no,kinds", [("91252", ["new", "cancel"]), (None, ["new"])])
def test_order_never_seen_is_cancelled_if_org_no_is_known(setup, org_no, kinds):
    broker = FlakyBroker({}, lambda n, no, calls: True)
    report, requests, clock = run(setup, broker, org_no=org_no)
    assert not report["complete"] and [kind for kind, _ in requests] == kinds
    assert broker.open_qty() == (0 if org_no else 10) and clock.now < DEADLINE


def test_error_right_after_revise_cancels_the_new_order(setup):
    class Broken(FakeBroker):
        def fills(self, order_no):
            if "revise" in self.calls:
                raise KeyError("필드 이름")
            return super().fills(order_no)
    broker = Broken({"N1": [4]})
    with pytest.raises(KeyError):
        run(setup, broker)
    assert all(o["qty"] == o["filled"] + o["closed"] for o in broker.orders.values())


# --- settle: 주문 목록의 행을 직접 만들어 판단만 본다 (전체 흐름은 test_services)

def row(order_no, orig="", qty=10, filled=0, left=0, cancelled=0, at=START):
    return {"order_no": order_no, "org_no": "91252", "orig_order_no": orig, "qty": qty, "filled_qty": filled,
            "filled_amt": filled * PRICE, "remaining_qty": left, "cancelled_qty": cancelled, "rejected_qty": 0,
            "order_date": f"{at:%Y%m%d}", "order_time": f"{at:%H%M%S}"}


class ListBroker:
    def __init__(self, *rows):
        self.rows, self.days, self.cancelled = rows, [], []

    def find_orders(self, ticker, side, day):
        self.days.append(day)
        return list(self.rows)

    def cancel(self, order_no, org_no):
        self.cancelled.append(order_no)
        raise KisError("거절")


def run_settle(setup, broker, *, pending=None, cancel=True, start=START):
    connection, plan_id, order_id = setup
    if pending == "new":
        connection.execute("UPDATE orders SET status='unknown', order_no=NULL WHERE id=?", (order_id,))
    elif pending:
        with db.transaction(connection):
            db.record_order_response(connection, db.record_order_request(connection, plan_id, START, kind=pending), "unknown")
    clock = Clock(start)
    done = settle(broker, connection, plan_id, cancel=cancel, clock=clock, sleep=clock.sleep)
    assert done != db.has_unresolved_orders(connection)  # 정리됐다고 할 때만 다음 실행이 풀린다
    return done, [tuple(r) for r in connection.execute("SELECT kind, status, order_no FROM orders ORDER BY id")], clock


def test_settle_does_not_finish_while_revised_order_is_invisible(setup):
    # 정정된 원주문은 잔량·취소가 모두 0이다. 새 주문이 아직 목록에 없으면 끝난 것으로 보면 안 된다
    done, orders, _ = run_settle(setup, ListBroker(row("N1", filled=4)), pending="revise")
    assert not done and orders[-1] == ("revise", "unknown", None)


def test_settle_adopts_revised_order(setup):
    done, orders, _ = run_settle(setup, ListBroker(row("N1", filled=4), row("R1", "N1", qty=6, filled=6)), pending="revise")
    assert done and orders[-1] == ("revise", "accepted", "R1") and recorded(setup) == 10


@pytest.mark.parametrize("rows,done", [
    ([row("N7", filled=10), row("N8", qty=3, filled=3), row("N9", "N8", filled=10)], True),  # 수량이 같고 정정·취소가 아닌 하나
    ([row("N7", filled=10), row("N8", filled=10)], False),  # 어느 것이 우리 주문인지 알 수 없다
])
def test_settle_matches_new_order_only_if_exactly_one_fits(setup, rows, done):
    result, orders, _ = run_settle(setup, ListBroker(*rows), pending="new")
    assert result is done and orders == [("new", "accepted", "N7") if done else ("new", "unknown", None)]


@pytest.mark.parametrize("seconds,ours", [(-60, False), (-30, True), (30, True), (60, False)])
def test_settle_never_touches_an_order_placed_at_another_time(setup, seconds, ours):
    # 같은 계좌의 다른 주문: 종목·방향·수량이 같아도 요청 시각과 다르면 취소하지 않고, 접수 안 됨으로도 정하지 않는다
    broker = ListBroker(row("N7", left=10, at=START + timedelta(seconds=seconds)))
    done, orders, _ = run_settle(setup, broker, pending="new", start=START + timedelta(minutes=10))
    assert not done and bool(broker.cancelled) is ours
    assert orders[0] == (("new", "accepted", "N7") if ours else ("new", "unknown", None))


def test_settle_gives_up_after_three_refused_cancels(setup):
    broker = ListBroker(row("N1", left=10))
    assert not run_settle(setup, broker)[0] and broker.cancelled == ["N1"] * 3


def test_settle_without_cancel_only_records(setup):
    broker = ListBroker(row("N1", filled=4, left=6))
    done, _, clock = run_settle(setup, broker, cancel=False)
    assert not done and not broker.cancelled and recorded(setup) == 4 and clock.now == START


def test_settle_on_a_later_day_records_fills_on_the_order_day(setup):
    broker = ListBroker(row("N1", filled=4, left=6))  # 그날 장 마감으로 효력이 끝난 주문
    assert run_settle(setup, broker, start=START + timedelta(days=7))[0]
    assert not broker.cancelled and broker.days == ["20261207"]
    assert [tuple(r) for r in setup[0].execute("SELECT quantity, filled_at FROM fills")] == [(4, START.isoformat())]


def test_settle_follows_a_chain_of_unrecorded_requests(setup):
    # 정정은 응답을 잃고 그 뒤의 취소는 기록하지 못한 경우: 원주문 → R1(정정) → C1(취소)
    done, orders, _ = run_settle(setup, ListBroker(
        row("N1", filled=4), row("R1", "N1", qty=6, filled=1, cancelled=5), row("C1", "R1", qty=5, cancelled=5)), pending="revise")
    assert done and orders[1:] == [("revise", "accepted", "R1"), ("cancel", "accepted", "C1")] and recorded(setup) == 5
