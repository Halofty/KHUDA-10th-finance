"""재시작 시 기존 주문을 조회하여 확정된 체결을 복원하고 잔고를 대조한다.

내부 요청과 같은 거래일·종목·방향·수량·시각의 유일한 증권사 주문만 연결한다.
이미 접수된 잔량은 같은 날에 한해 취소 정책으로 추적할 수 있다.
조회가 불명확하거나 대조가 불일치하면 계획을 sent로 보존하고 다음 주문을 막는다.
"""

from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from khuda_quant.execution import fill_tracker
from khuda_quant.execution.reconcile import compare_positions
from khuda_quant.execution.risk_gate import integer, money, valid_ticker
from khuda_quant.market_day import parse_order_window
from khuda_quant.store import db

KST = ZoneInfo("Asia/Seoul")
MATCH_SECONDS = 60  # 요청 직후 60초 이내의 주문만 자동 연결한다. 불명확하면 수동 확인한다.


def _request_time(order):
    stamp = datetime.fromisoformat(order["requested_at"])
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("요청 시각의 시간대가 없습니다")
    return stamp.astimezone(KST)


def _same_order(row, plan, order_no, day):
    return (isinstance(row, Mapping) and row.get("order_no") == order_no
            and row.get("ticker") == plan["ticker"] and row.get("side") == plan["side"]
            and row.get("order_date", day.strftime("%Y%m%d")) == day.strftime("%Y%m%d"))


def _matches_request(row, plan, kind, parent_no, requested):
    if not isinstance(row, Mapping):
        return False
    order_no = row.get("order_no")
    if not isinstance(order_no, str) or not order_no.strip():
        return False
    if (not _same_order(row, plan, order_no, requested.date())
            or row.get("order_date") != requested.strftime("%Y%m%d")):
        return False
    try:
        stamp = row["order_time"]
        if not isinstance(stamp, str) or len(stamp) != 6 or not stamp.isascii() or not stamp.isdigit():
            return False
        clock = datetime.strptime(stamp, "%H%M%S").time()
        placed = datetime.combine(requested.date(), clock, KST)
    except (KeyError, TypeError, ValueError):
        return False
    # KIS 응답은 초 단위이므로 로컬 요청의 소수 초는 비교에서 버린다.
    if not 0 <= (placed - requested.replace(microsecond=0)).total_seconds() <= MATCH_SECONDS:
        return False
    original = row.get("orig_order_no")
    if kind == "new":
        return (isinstance(original, str) and not original.strip().strip("0")
                and integer(row.get("qty"), 1) and row["qty"] == plan["quantity"])
    # 정정·취소는 원주문 연결과 응답의 명시적인 요청 유형이 필요하다.
    return (parent_no is not None and original == parent_no and row.get("order_kind") == kind
            and integer(row.get("qty")) and row["qty"] <= plan["quantity"])


def _find_unknown(broker, connection, plan, order, parent_no, claimed):
    requested = _request_time(order)
    day = requested.date()
    candidates = broker.find_orders(plan["ticker"], plan["side"], day=day)
    # IOC 재주문은 계획의 총수량이 아니라 해당 신규 주문에 저장된 실제 요청 수량과 대조한다.
    requested_quantity = db.new_order_quantity(order, plan["quantity"])
    request_plan = {**plan, "quantity": requested_quantity} if requested_quantity is not None else plan
    matches = [
        row for row in candidates
        if _matches_request(row, request_plan, order["kind"], parent_no, requested)
        and (day, row["order_no"]) not in claimed
        and not db.order_number_used(connection, day, row["order_no"])
    ]
    # 조회가 비어 있더라도 미접수라고 단정하거나 재전송하지 않는다.
    return matches[0] if len(matches) == 1 else None


def _validate_fill_status(row, plan, order, day):
    if not _same_order(row, plan, order["order_no"], day):
        raise ValueError("조회한 주문의 식별 정보 불일치")
    if not fill_tracker.valid_fill_quantities(row, plan["quantity"], db.new_order_quantity(order, plan["quantity"])):
        raise ValueError("조회한 주문의 수량 불일치")
    amount = money(row.get("filled_amt"))
    if amount < 0 or (row["filled_qty"] == 0) != (amount == 0):
        raise ValueError("조회한 체결 금액 불일치")


def _collect_orders(broker, connection, plan):
    """한 계획의 요청을 순서대로 연결하고 확인한 응답·체결 상태를 모은다."""
    updates, executions, claimed = [], [], set()
    parent_no = None
    orders = db.orders_for_plan(connection, plan["plan_id"])
    if plan["status"] != "sent" or not orders or orders[0]["kind"] != "new":
        return None
    for order in orders:
        if order["status"] == "rejected":
            continue
        if order["kind"] != "new" and parent_no is None:
            return None
        day = _request_time(order).date()
        row = None
        if order["status"] in ("requested", "unknown"):
            row = _find_unknown(broker, connection, plan, order, parent_no, claimed)
            if row is None:
                return None
            order["order_no"] = row["order_no"]
            updates.append(order)
        key = (day, order["order_no"])
        if not isinstance(key[1], str) or not key[1].strip() or key in claimed:
            return None
        claimed.add(key)
        if order["kind"] == "cancel":
            if row is not None and row.get("filled_qty") != 0:
                return None
            continue  # 취소 요청의 체결이 아니라 원주문 잔량을 확인한다.
        if row is None:
            row = broker.fills(order["order_no"], day=day)
        _validate_fill_status(row, plan, order, day)
        executions.append((order, row))
        parent_no = order["order_no"]
    return updates, executions, orders


def _recover_plan(broker, connection, plan, settings, clock, sleep, *, cancel):
    collected = _collect_orders(broker, connection, plan)
    if collected is None:
        return False
    updates, executions, orders = collected
    if not fill_tracker.prior_new_orders_closed(executions):
        return False
    plan_id = plan["plan_id"]
    with db.transaction(connection):
        for order in updates:
            db.record_order_response(connection, order["id"], "accepted",
                                     order_no=order["order_no"], responded_at=clock())
        for order, row in executions:
            db.record_cumulative_fill(connection, order["id"], order["order_no"],
                                      row["filled_qty"], row["filled_amt"], clock())
            fill_tracker.mark_confirmed_rejection(connection, order, row)
        if db.filled_quantity_for_plan(connection, plan_id) > plan["quantity"]:
            raise ValueError("복원한 체결 수량이 계획을 초과합니다")

    active = [(order, row) for order, row in executions if row["remaining_qty"] > 0]
    if not active:
        # 정정 전 원주문은 잔량 0이어도 취소 수량이 0일 수 있다. 마지막 주문의 종료를 확인한다.
        if not executions:
            return True
        last = executions[-1][1]
        return last["filled_qty"] + last.get("cancelled_qty", 0) + last.get("rejected_qty", 0) == last["qty"]
    if not cancel or len(active) != 1 or active[0] != executions[-1]:
        return False  # 조회 전용이거나 여러 주문의 잔량이 남으면 보류한다.
    order, row = active[0]
    requested, now = _request_time(order), clock().astimezone(KST)
    policy = settings["execution"]
    if (requested.date() != now.date() or policy["on_unfilled"] == "keep"
            or any(o["kind"] == "cancel" and o["id"] > order["id"] for o in orders)):
        return False
    # 이전 재주문 횟수를 다시 시작하지 않는다. 원래 대기 시간/마감까지만 확인한 뒤 잔량 취소.
    _, end = parse_order_window(settings["order_window"])
    deadline = min(datetime.combine(now.date(), end, KST),
                   requested + timedelta(seconds=policy["fill_wait_sec"]))
    report = fill_tracker.track(
        broker, connection, plan_id, order["id"], order["order_no"],
        {**policy, "on_unfilled": "cancel", "max_retries": 0}, deadline,
        org_no=row.get("org_no"), clock=clock, sleep=sleep,
    )
    if not report["complete"]:
        return False
    final = broker.fills(order["order_no"], day=requested.date())
    _validate_fill_status(final, plan, order, requested.date())
    if (final["remaining_qty"] != 0
            or final["filled_qty"] + final.get("cancelled_qty", 0) + final.get("rejected_qty", 0) != final["qty"]):
        return False
    with db.transaction(connection):
        db.record_cumulative_fill(connection, order["id"], order["order_no"],
                                  final["filled_qty"], final["filled_amt"], clock())
        fill_tracker.mark_confirmed_rejection(connection, order, final)
        return db.filled_quantity_for_plan(connection, plan_id) <= plan["quantity"]


def recover_orders(broker, connection, settings, *, clock, sleep, cancel=True) -> str | None:
    """복원 완료(None) 또는 주문을 계속 보류해야 할 이유 코드를 반환한다."""
    plans = db.pending_order_plans(connection)
    run_ids = {p["run_id"] for p in plans} | db.interrupted_unreconciled_runs(connection)
    if not run_ids:
        return None
    # 정상적인 잠금 흐름에서는 미완결 리밸런싱이 한 실행에만 남는다.
    if len(run_ids) != 1:
        return "UNRESOLVED_ORDERS"
    run_id = next(iter(run_ids))
    try:
        initial = db.initial_positions(connection, run_id)
        if initial is None:
            return "RECOVERY_SNAPSHOT_MISSING"
        for plan in plans:
            if not _recover_plan(broker, connection, plan, settings, clock, sleep, cancel=cancel):
                return "UNRESOLVED_ORDERS"
        expected = Counter(initial)
        for fill in db.fills_for_run(connection, run_id):
            expected[fill["ticker"]] += fill["quantity"] if fill["side"] == "buy" else -fill["quantity"]
        actual = {ticker: row["qty"] for ticker, row in broker.holdings().items()}
        if (any(qty < 0 for qty in expected.values())
                or any(not valid_ticker(t) or not integer(qty) for t, qty in actual.items())):
            return "RECOVERY_BALANCE_INVALID"
        differences = compare_positions(dict(expected), actual).to_dict("records")
        with db.transaction(connection):
            db.record_recovery_check(connection, run_id, clock(), differences)
            if differences:
                return "RECOVERY_BALANCE_MISMATCH"
            # 체결과 잔고 일치가 확정되기 전까지 sent가 남아 있어 다음 실행도 차단된다.
            for plan in plans:
                db.finish_plan(connection, plan["plan_id"])
    except Exception:
        # 실제 API 오류 원문이나 민감한 응답은 알림으로 복사하지 않는다.
        return "UNRESOLVED_ORDERS"
    return None
