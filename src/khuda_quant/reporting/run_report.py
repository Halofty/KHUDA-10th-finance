# 실행 보고 — 리밸런싱 한 번이 SQLite에 남긴 기록을 알림 한 건의 글로 만든다
# - 내용: 실행 상태·사유, 목표 비중, 종목별 계획(수량·단가·점검 사유)과 체결 합계, 주문 요청(시각·종류·응답·주문번호), 잔고 대조
# - jobs/rebalance.py가 실행을 끝낸 뒤 notifier의 run_report 이벤트로 보낸다 (settings.yaml notify.on에 run_report를 적었을 때만)
# - DB는 읽기만 한다. 주문번호는 format_order_number로, 금액은 쉼표를 넣어 적는다 (8자리 숫자는 notifier가 계좌번호로 보고 가린다)

from datetime import datetime
import json
from zoneinfo import ZoneInfo

from khuda_quant.reporting.notifier import format_order_number

KST = ZoneInfo("Asia/Seoul")
SIDE = {"buy": "매수", "sell": "매도"}


def run_report(connection, run_id: str, label: str = "") -> str:
    status, reason = connection.execute("SELECT status, skip_reason FROM runs WHERE run_id=?", (run_id,)).fetchone()
    lines = [" ".join(filter(None, ["실행", run_id[:6], label, status, reason]))]
    targets = connection.execute(
        "SELECT ticker, target_weight FROM targets WHERE run_id=? ORDER BY ticker", (run_id,)).fetchall()
    if targets:
        lines.append("목표 " + ", ".join(f"{ticker} {weight:.1%}" for ticker, weight in targets))
    plans = connection.execute(
        "SELECT plan_id, ticker, side, quantity, limit_price, status, gate_result FROM order_plans "
        "WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
    for plan_id, ticker, side, quantity, limit_price, plan_status, gate_result in plans:
        filled, amount = connection.execute(
            "SELECT COALESCE(SUM(f.quantity), 0), COALESCE(SUM(f.quantity * f.price), 0) "
            "FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.plan_id=?", (plan_id,)).fetchone()
        line = f"{ticker} {SIDE[side]} {quantity}주" + ("" if limit_price is None else f" @{limit_price:,.0f}")
        reasons = ", ".join(map(str, json.loads(gate_result)))
        line += f" {plan_status}" + (f" ({reasons})" if reasons else "")
        lines.append(line + (f" | 체결 {filled}주 평균 {amount / filled:,.0f}원" if filled else ""))
        for kind, order_status, order_no, requested_at in connection.execute(
                "SELECT kind, status, order_no, requested_at FROM orders WHERE plan_id=? ORDER BY id", (plan_id,)):
            at = datetime.fromisoformat(requested_at).astimezone(KST)
            number = f" {format_order_number(order_no)}" if order_no else ""
            lines.append(f"  {at:%H:%M:%S} {kind} {order_status}{number}")
    checked = connection.execute(
        "SELECT differences FROM reconciliations WHERE run_id=? ORDER BY reconciliation_id DESC LIMIT 1", (run_id,)).fetchone()
    if checked:
        lines.append(f"잔고 대조 차이 {len(json.loads(checked[0]))}건")
    return "\n".join(lines)
