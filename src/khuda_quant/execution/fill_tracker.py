# 체결 확인 — 접수된 주문 하나를 끝날 때까지 지켜보고, 미체결 잔량은 정책대로 정정·취소한다
# - 정책(전략팀 답, docs/strategy-requirements.md 8-3·8-4): 최유리지정가, fill_wait_sec(3분) 기다린 뒤
#   잔량이 있으면 최유리지정가로 정정(= 취소 후 재주문, 새 주문번호), max_retries번까지. 그래도 남으면 취소하고 현금 보유
#   최유리지정가의 잔량 정정은 revise로 기록한다. IOC 재주문은 종료 확인 후 실행부가 별도 new 요청으로 기록한다
# - 정정 직전마다 broker.quote로 다시 확인: 거래정지이거나 iNAV 괴리가 ±max_nav_gap(0.5%) 밖이거나 조회 실패면
#   정정하지 않고 취소 (2026-11-30 결정: 재주문마다 확인. 매도에도 적용할지는 미정이라 임시로 매도·매수 모두)
# - 정정도 새 주문이므로 보내기 직전에 may_revise(STOP 파일, 하루 주문 한도)와 마감 시각을 다시 본다. 걸리면 취소한다
#   취소는 남은 수량을 없애는 일이라 STOP이나 한도와 상관없이 보낸다
# - deadline(15:10)이 지나면 더 정정하지 않고 취소한다. 15:20 종가 동시호가에 걸리지 않게
# - on_unfilled: reprice(정정, 기본) | cancel(정정 없이 바로 취소) | keep(잔량 그대로 두고 끝)
# - ioc_limit(IOC지정가)은 거래소의 잔량 자동 취소가 확인되면 종료하며, 실행부에 확인된 취소·거절 수량을 돌려준다
#   모의 계좌(broker.env == "demo")는 같은 단가의 지정가로 나가므로, 기다린 뒤 우리가 취소한 잔량을 자동 취소와 같이 돌려준다
#   (실행부가 실전처럼 잔량을 재주문한다)
#
# 구조
# - track(broker, connection, plan_id, order_id, order_no, policy, deadline, may_revise): rebalance가 new 주문 접수 뒤 부른다
#   POLL_SEC마다 broker.fills(주문번호)로 누적 체결 수량·금액을 보고, DB에 기록된 합과의 차이를 체결 한 건으로 저장
#   (KIS 일별 체결 조회는 주문별 누적값만 준다. fill_seq = 누적 체결 수량이라 다시 조회해도 같은 행이 된다)
# - 체결 조회가 실패하면 멈추지 않고 다음 주기에 다시 조회한다. 대기가 끝날 때까지 실패하면 마지막으로 본 상태로
#   정정·취소를 정하고, 한 번도 못 봤으면 취소한다. org_no(주문 접수 때 받은 조직번호)가 있어야 취소할 수 있다
#   응답의 종목·방향·주문일이 우리 주문과 다르면 조회 실패와 같이 다룬다 (기록하지 않고 다시 조회)
# - 정정·취소는 db.record_order_request(kind=revise|cancel) → broker 호출 → record_order_response 순서
#   응답이 없으면(KisUnknown) unknown으로 남기고 멈춘다 (재전송 금지) → 이어서 settle이 확인한다
# - 예상 못 한 오류·Ctrl+C면 남은 수량 취소를 한 번 보내고 오류를 그대로 올린다 (keep이면 보내지 않음)
# - 반환: {complete, fills(new 주문의 체결, rebalance가 다시 기록해도 같은 값), filled_qty, filled_amt(정정 주문 포함 전체)}
#   complete = 마지막 주문이 끝났고(전량 체결 또는 취소 확정), 정정 전 주문의 체결도 모두 조회해 기록함
# - settle(broker, connection, plan_id, cancel): 끝나지 않은 계획 하나를 정리한다. 멈춘 직후와 다음 실행 시작 때 쓴다
#   주문한 날의 주문 목록(find_orders)에서 ① 응답이 없거나 기록하지 못한 요청을 목록에 맞춰 기록하고 ② 체결을 기록하고 ③ 남은 수량을 취소
#   접수 여부: 신규 = 종목·방향·수량이 같고 주문 시각이 요청 시각과 MATCH_SEC 안인 주문이 정확히 하나,
#   정정·취소 = 원주문번호가 우리 주문. 새로 주문하지는 않는다
#   목록에 늦게 보일 수 있으므로 정정은 UNSEEN_SEC, 신규는 UNSEEN_NEW_SEC가 지나도 안 보여야 접수 안 됨으로 본다.
#   신규는 멈춘 직후의 정리(SETTLE_SEC)에서는 정하지 않는다 → 다음 실행이 막히고, 그 뒤의 settle이 정한다.
#   시각만 다른 주문이 있으면 우리 주문인지 알 수 없으므로 그날은 취소도, 접수 안 됨 처리도 하지 않는다
#   지난 날짜의 주문은 장 마감으로 효력이 끝났으므로 체결만 기록한다. 확인하지 못하면 False → 다음 실행이 막힌다
# - 주문의 끝(_closed) = 잔량 0이고 체결 + 취소 + 거부 = 주문 수량. 잔량만 보면 안 된다:
#   정정된 원주문은 잔량·취소가 모두 0으로 나와 새 주문을 놓치고, 잔량이 공란인 응답은 0으로 읽혀 미체결을 놓친다
# - 운영 실행부가 전달하는 may_revise/before_retry/may_send_retry는 STOP, 시간, 주문 한도와 잔고를 검사한다.
# - 새 trade의 재시작 복원은 recovery.py에서 주문 시각·유형과 잔고를 확인한다.
import logging
import time
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from khuda_quant.execution.risk_gate import integer, nav_gap_reasons
from khuda_quant.kis.client import KisError, KisUnknown
from khuda_quant.store import db, kpi

KST = ZoneInfo("Asia/Seoul")
POLL_SEC = 10
CANCEL_CONFIRM_POLLS = 6  # 취소 뒤 끝난 것을 확인할 때까지 조회 횟수
SETTLE_SEC = 120  # settle이 확인을 계속하는 시간. 15:20 종가 동시호가 전에 끝나야 한다
SETTLE_CANCELS = 3  # settle이 보내는 취소 횟수. 남은 수량이 없으면 거절될 뿐이라 여러 번 보내도 된다
UNSEEN_SEC = 60  # 정정 요청이 이만큼 지나도 주문 목록에 없으면 접수되지 않은 것으로 보고 원주문을 취소한다
UNSEEN_NEW_SEC = 300  # 신규는 잘못 정하면 미체결 주문을 잊으므로 더 오래 본다
MATCH_SEC = 45  # 신규 주문의 요청 시각과 KIS 주문 시각의 최대 차이 (연결 10초 + 주문 응답 30초 + 시계 오차)


def _recorded(connection, order_id) -> tuple[int, float]:
    return connection.execute(
        "SELECT coalesce(sum(quantity), 0), coalesce(sum(quantity * price), 0) FROM fills WHERE order_id=?",
        (order_id,),
    ).fetchone()


def _save_new_fills(connection, order_id, order_no, status, now) -> None:
    with db.transaction(connection):
        db.record_cumulative_fill(connection, order_id, order_no, status["filled_qty"], status["filled_amt"], now)


def _retry_quote(broker, ticker, policy):
    # 정정(재주문) 직전 확인: 거래정지 아님 + 현재가가 iNAV ±max_nav_gap 안. 조회 실패도 정정하지 않음 → 취소
    try:
        quote = broker.quote(ticker)
    except KisError:
        return None
    if (isinstance(quote, Mapping) and quote.get("halted") is False
            and not nav_gap_reasons(quote, policy, required=True)):
        return quote
    return None


def _request(connection, broker, plan_id, kind, current, now, order_type, *, before_send=None,
             check_id=None, quantity=None, clock=None):
    # 정정·취소 요청을 먼저 기록하고 보낸다. 반환: 새 주문 {order_id, order_no, org_no} | None(거절) | "unknown"
    with db.transaction(connection):
        order_id = db.record_order_request(connection, plan_id, now, kind=kind)
    if before_send is not None and not before_send():
        # 기록 후 외부 호출 직전 STOP/마감 조건이 바뀌면 발송하지 않았음을 확정한다.
        with db.transaction(connection):
            db.record_order_response(connection, order_id, "rejected", responded_at=now)
        return None
    try:
        if kind == "revise":
            kpi.record_dispatch(connection, order_id, check_id, clock(), quantity, order_type,
                                "revise_remainder", prior_order_id=current["order_id"])
            reply = broker.revise(current["order_no"], current["org_no"], order_type)
        else:
            reply = broker.cancel(current["order_no"], current["org_no"])
    except KisUnknown:
        with db.transaction(connection):
            db.record_order_response(connection, order_id, "unknown")
        return "unknown"
    except KisError:  # 예: 그 사이 전량 체결돼 정정·취소할 수량이 없음
        with db.transaction(connection):
            db.record_order_response(connection, order_id, "rejected", responded_at=now)
        return None
    with db.transaction(connection):
        db.record_order_response(connection, order_id, "accepted", order_no=reply["order_no"], responded_at=now)
    return {"order_id": order_id, **reply}


def track(broker, connection, plan_id, order_id, order_no, policy, deadline: datetime,
          *, may_revise=None, org_no=None, clock=lambda: datetime.now(KST), sleep=time.sleep,
          before_retry=None, may_send_retry=None) -> dict:
    orders = [{"order_id": order_id, "order_no": order_no, "org_no": org_no}]
    try:
        return _track(broker, connection, plan_id, order_id, policy, deadline, orders, clock, sleep,
                      before_retry, may_send_retry, may_revise)
    except BaseException:
        connection.rollback()  # 트랜잭션 도중에 멈췄으면 되돌린다. 열려 있으면 취소 요청을 기록할 수 없다
        if policy.get("on_unfilled") != "keep" and orders[-1]["org_no"] is not None:
            with suppress(Exception):  # 취소도 실패하면 원래 오류를 올리고 settle에 맡긴다
                try:
                    _request(connection, broker, plan_id, "cancel", orders[-1], clock(), None)
                except Exception:  # DB에 기록할 수 없어도 취소는 보낸다. 기록은 settle이 KIS 목록을 보고 채운다
                    broker.cancel(orders[-1]["order_no"], orders[-1]["org_no"])
        raise


def _track(broker, connection, plan_id, order_id, policy, deadline, orders, clock, sleep,
           before_retry=None, may_send_retry=None, may_revise=None) -> dict:
    on_unfilled = policy.get("on_unfilled", "reprice")
    retries = 0
    ticker, side, plan_quantity = connection.execute(
        "SELECT ticker,side,quantity FROM order_plans WHERE plan_id=?", (plan_id,),
    ).fetchone()
    new_quantities = {o["id"]: db.new_order_quantity(o, plan_quantity) for o in db.orders_for_plan(connection, plan_id)}

    def poll(current):
        try:
            status = broker.fills(current["order_no"])
        except KisError as error:
            logging.warning("체결 조회 실패, 다음 주기에 다시 조회: %s", type(error).__name__)
            return None
        if status is None:  # 접수 직후 아직 조회에 안 보일 수 있다
            return None
        today = f"{clock():%Y%m%d}"
        if (not isinstance(status, Mapping) or status.get("order_no") != current["order_no"]
                or (status.get("ticker"), status.get("side"), status.get("order_date", today)) != (ticker, side, today)
                or not valid_fill_quantities(status, plan_quantity, new_quantities.get(current["order_id"]))):
            logging.warning("체결 조회 응답이 우리 주문과 다름, 다음 주기에 다시 조회: %s", current["order_no"])
            return None
        current.update(org_no=status["org_no"], seen=status)
        _save_new_fills(connection, current["order_id"], current["order_no"], status, clock())
        return status

    def report(complete, *, terminal=None, auto_cancelled=False):
        for order in orders[:-1]:  # 정정 직전 체결분을 그때 조회하지 못했으면 여기서 채운다. 확인 못 하면 완료가 아니다
            complete = poll(order) is not None and complete
        totals = [_recorded(connection, o["order_id"]) for o in orders]
        rows = connection.execute(
            "SELECT fill_seq, quantity, price, filled_at FROM fills WHERE order_id=? ORDER BY filled_at", (order_id,),
        ).fetchall()
        result = {"complete": complete, "fills": [dict(row) for row in rows],
                  "filled_qty": sum(q for q, _ in totals), "filled_amt": round(sum(a for _, a in totals))}
        if complete and terminal is not None and policy.get("order_type") == "ioc_limit":
            result["ioc_cancelled_qty"] = terminal.get("cancelled_qty", 0) if auto_cancelled else 0
            result["ioc_rejected_qty"] = terminal.get("rejected_qty", 0)
        return result

    def retry_ready():
        return clock() < deadline and (may_send_retry is None or may_send_retry())

    def allow_revise(status):
        if (status is None or status["remaining_qty"] <= 0 or on_unfilled != "reprice"
                or retries >= policy["max_retries"] or not retry_ready()):
            return False
        quote = _retry_quote(broker, status["ticker"], policy)
        if quote is None:
            return False
        approval = True if before_retry is None else before_retry(status, quote)
        # 느린 시세/잔고 응답 뒤에도 마감과 STOP을 다시 확인한다.
        return approval if approval and (may_revise is None or may_revise()) and retry_ready() else False

    while True:
        current = orders[-1]
        wait_until = min(clock().timestamp() + policy["fill_wait_sec"], deadline.timestamp())
        while (status := poll(current)) is None or not _closed(status):
            if clock().timestamp() >= wait_until or (may_send_retry is not None and not may_send_retry()):
                break
            sleep(POLL_SEC)
        if status is not None and _closed(status):
            return report(True, terminal=status, auto_cancelled=True)
        status = status or current.get("seen")  # 마지막 조회만 실패했으면 그 전에 본 상태로 정한다
        if current["org_no"] is None:
            return report(False)  # 조직번호를 몰라 취소할 수 없음 → 사람이 확인
        if on_unfilled == "keep":
            return report(False)

        if approval := allow_revise(status):
            reply = _request(connection, broker, plan_id, "revise", current, clock(),
                             policy.get("order_type", "best_limit"), before_send=retry_ready,
                             check_id=approval if type(approval) is int else None,
                             quantity=status["remaining_qty"], clock=clock)
            if reply == "unknown":
                return report(False)
            if reply:
                orders.append(reply)  # 아래에서 오류가 나도 긴급 취소가 새 주문을 향하도록 먼저 바꾼다
            status = poll(current)  # 정정 직전에 체결된 몫을 원주문에 기록
            if reply:
                # 원주문 조회가 실패해도 새 주문을 추적하고, report에서 이전 체결을 다시 확인한다.
                retries += 1
                continue
            if status is not None and _closed(status):
                return report(True)  # 정정 거절: 그 사이 전량 체결
            # 다른 이유로 거절되면 아래에서 취소
        if _request(connection, broker, plan_id, "cancel", current, clock(), None) == "unknown":
            return report(False)
        # 취소 뒤(거절이면 그 사이 전량 체결됐을 수 있음): 끝난 것이 확인될 때까지
        paper_ioc = getattr(broker, "env", None) == "demo"  # 모의의 지정가 취소 = 실전 IOC의 자동 취소
        for _ in range(CANCEL_CONFIRM_POLLS):
            if (status := poll(current)) is not None and _closed(status):
                return report(True, terminal=status, auto_cancelled=paper_ioc)
            sleep(POLL_SEC)
        return report(False)


def _accepted(connection, plan_id) -> list[tuple[int, str]]:
    return [tuple(row) for row in connection.execute(
        "SELECT id, order_no FROM orders WHERE plan_id=? AND status='accepted' AND kind != 'cancel' ORDER BY id", (plan_id,))]


def _closed(row) -> bool:
    return row["remaining_qty"] == 0 < row["qty"] == row["filled_qty"] + row.get("cancelled_qty", 0) + row.get("rejected_qty", 0)


def valid_fill_quantities(row, plan_quantity, requested_quantity=None) -> bool:
    qty = row.get("qty")
    parts = (row.get("filled_qty"), row.get("remaining_qty"), row.get("cancelled_qty", 0), row.get("rejected_qty", 0))
    return (integer(qty, 1) and all(integer(part) for part in parts) and sum(parts) <= qty <= plan_quantity
            and (requested_quantity is None or qty == requested_quantity))


def prior_new_orders_closed(executions) -> bool:
    # 새로운 IOC 주문을 내기 전 이전 주문은 종료되어야 한다. 정정으로 연결된 원주문은 예외다.
    return all(_closed(row) for (_, row), (next_order, _) in zip(executions, executions[1:])
               if next_order["kind"] == "new")


def mark_confirmed_rejection(connection, order, row):
    if order["kind"] == "new" and _closed(row) and row.get("rejected_qty", 0) > 0:
        db.mark_broker_rejected(connection, order["id"])


def _placed_near(row, requested_at, *, after=False) -> bool:
    try:
        placed = datetime.strptime(row["order_date"] + row["order_time"], "%Y%m%d%H%M%S").replace(tzinfo=KST)
    except (KeyError, ValueError):  # 시각을 모르면 우리 주문이라고 할 수 없다
        return False
    requested = datetime.fromisoformat(requested_at)
    if after:
        return 0 <= (placed - requested.replace(microsecond=0)).total_seconds() <= MATCH_SEC
    return abs((placed - requested).total_seconds()) <= MATCH_SEC


def _sync_requests(connection, plan_id, quantity, rows, at, live) -> bool:
    # KIS 주문 목록에 맞춰 요청 기록을 정한다: 응답을 못 받은 요청(한 계획에 최대 1건)의 접수 여부,
    # 그리고 기록하지 못하고 보낸 요청(DB 오류 때의 긴급 취소). 아직 정할 수 없으면 False
    requests = db.orders_for_plan(connection, plan_id)
    pending = next((r for r in requests if r["status"] in ("requested", "unknown")), None)
    accepted = _accepted(connection, plan_id)
    # IOC 재주문은 이전 주문과 별개인 신규 주문이다. 실제로 보낸 요청 수량으로 식별한다.
    new_pending = pending is not None and pending["kind"] == "new"
    parent = accepted[-1][1] if accepted and not new_pending else ""
    requested_quantity = db.new_order_quantity(pending, quantity) if new_pending else quantity
    if not pending and not parent:
        return True
    known = {r["order_no"] for r in requests}
    similar = [row for row in rows.values() if row["orig_order_no"] == parent and row["order_no"] not in known
               and not db.order_number_used(connection, at.astimezone(KST).date(), row["order_no"])
               and (parent or row["qty"] == requested_quantity)]
    found = [row for row in similar if parent or _placed_near(row, pending["requested_at"], after=bool(accepted))]
    original = rows.get(parent)
    if len(found) > 1 or (found and parent and (original is None or original["remaining_qty"] > 0)):
        return False  # 어느 것인지 모르거나, 원주문에 아직 반영되지 않음
    if not found:
        if pending is None:
            return True
        if live and pending["kind"] != "cancel":
            unseen = timedelta(seconds=UNSEEN_SEC if parent else UNSEEN_NEW_SEC)
            if similar or at - datetime.fromisoformat(pending["requested_at"]) < unseen:
                return False
            if parent and (original is None or (original["remaining_qty"] == 0 and not _closed(original))):
                return False  # 원주문이 정정된 흔적은 있는데 새 주문이 아직 안 보임
        with db.transaction(connection):
            db.record_order_response(connection, pending["id"], "rejected", responded_at=at)
        return True
    # 취소되면 원주문의 cancelled_qty가 늘고, 정정되면 0으로 남는다 (12/2 모의에서 확인)
    kind = "new" if not parent else "cancel" if original["cancelled_qty"] else "revise"
    with db.transaction(connection):
        if pending and pending["kind"] != kind:  # 정정 도중 멈춰 긴급 취소가 대신 접수된 경우
            db.record_order_response(connection, pending["id"], "rejected", responded_at=at)
            pending = None
        request_id = pending["id"] if pending else db.record_order_request(connection, plan_id, at, kind=kind)
        db.record_order_response(connection, request_id, "accepted", order_no=found[0]["order_no"], responded_at=at)
    return _sync_requests(connection, plan_id, quantity, rows, at, live)  # 새 주문에서 이어진 요청이 더 있을 수 있다


def settle(broker, connection, plan_id, *, cancel, clock=lambda: datetime.now(KST), sleep=time.sleep) -> bool:
    ticker, side, quantity, requested_at = connection.execute(
        "SELECT p.ticker, p.side, p.quantity, min(o.requested_at) FROM order_plans p JOIN orders o ON o.plan_id=p.plan_id "
        "WHERE p.plan_id=?", (plan_id,),
    ).fetchone()
    ordered = datetime.fromisoformat(requested_at).astimezone(KST)
    cancels = SETTLE_CANCELS if cancel else 0
    until, wait = clock() + timedelta(seconds=SETTLE_SEC), 0
    while clock() < until:
        sleep(wait)
        wait = POLL_SEC
        try:
            rows = {row["order_no"]: row for row in broker.find_orders(ticker, side, f"{ordered:%Y%m%d}")}
        except KisError as error:
            logging.warning("주문 목록 조회 실패, 다음 주기에 다시 조회: %s", type(error).__name__)
            continue
        live = clock().date() == ordered.date()
        at = clock() if live else ordered
        if not _sync_requests(connection, plan_id, quantity, rows, at, live):
            continue
        orders = [o for o in db.orders_for_plan(connection, plan_id) if o["status"] == "accepted" and o["kind"] != "cancel"]
        if any(o["order_no"] not in rows for o in orders):
            continue
        executions = [(o, rows[o["order_no"]]) for o in orders]
        if (any(not valid_fill_quantities(row, quantity, db.new_order_quantity(o, quantity)) for o, row in executions)
                or not prior_new_orders_closed(executions)):
            continue
        with db.transaction(connection):
            for order, row in executions:
                db.record_cumulative_fill(connection, order["id"], order["order_no"], row["filled_qty"], row["filled_amt"], at)
                mark_confirmed_rejection(connection, order, row)
            if db.filled_quantity_for_plan(connection, plan_id) > quantity:
                raise ValueError("복원한 체결 수량이 계획을 초과합니다")
        left = [row for _, row in executions if row["remaining_qty"] > 0]
        if not live or not orders or (not left and _closed(executions[-1][1])):
            with db.transaction(connection):
                db.finish_plan(connection, plan_id)
            return True
        if left:
            if not cancels:
                break
            cancels -= 1
            _request(connection, broker, plan_id, "cancel", left[0], at, None)
    logging.warning("정리하지 못한 주문: %s %s", ticker, side)
    return False
