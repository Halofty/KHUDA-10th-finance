"""fill_tracker: 3분 대기 → 정정(최대 n회, 직전 iNAV 괴리 확인) → 취소, 마감 시각, 응답 없음을 가짜 broker와 실제 SQLite로 검증한다."""

from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from khuda_quant.execution.fill_tracker import track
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
        return {"order_no": order_no, "org_no": "91252", "ticker": "069500", "filled_qty": o["filled"], "filled_amt": o["filled"] * PRICE,
                "remaining_qty": o["qty"] - o["filled"] - o["closed"], "cancelled_qty": o["closed"]}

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


def run(setup, broker, policy=POLICY, start=START):
    connection, plan_id, order_id = setup
    clock = Clock(start)
    report = track(broker, connection, plan_id, order_id, "N1", policy, DEADLINE, clock=clock, sleep=clock.sleep)
    kinds = [tuple(r) for r in connection.execute("SELECT kind, status FROM orders ORDER BY id")]
    return report, kinds, clock


def test_fills_at_once(setup):
    report, kinds, _ = run(setup, FakeBroker({"N1": [10]}))
    assert report["complete"] and report["filled_qty"] == 10 and report["filled_amt"] == 100_000
    assert report["fills"][0]["fill_seq"] == "10" and kinds == [("new", "accepted")]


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
