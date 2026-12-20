"""운용 기록으로 KPI를 판정한다. 일자·회차별 원자료 조회는 호출자가 담당한다."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from khuda_quant.execution.risk_gate import integer, money


@dataclass(frozen=True)
class Assessment:
    status: str
    value: Decimal | int | None = None
    numerator: Decimal | int | None = None
    denominator: Decimal | int | None = None
    measured_count: int | None = None


@dataclass(frozen=True)
class Dispatch:
    order_id: int
    ticker: str
    side: str
    at: datetime
    kind: str = "new"
    prior_order_id: int | None = None
    authorized_retry: bool | None = None


def duplicate_orders(dispatches, *, settled):
    """같은 회차의 주문 시도와 확인되지 않은 후속 신규 전송을 센다."""
    if dispatches is None:
        return Assessment("unmeasurable")
    seen_ids, latest = set(), {}
    violations = 0
    missing_retry_evidence = False
    submissions = [row for row in dispatches if row.kind in {"new", "revise"}]
    for row in sorted(submissions, key=lambda item: item.at):
        key = (row.ticker, row.side)
        if row.order_id in seen_ids:
            violations += 1
            continue
        seen_ids.add(row.order_id)
        previous = latest.get(key)
        if previous is None and row.prior_order_id is not None:
            missing_retry_evidence = True
        elif row.kind == "new" and previous is not None:
            if row.prior_order_id != previous or row.authorized_retry is False:
                violations += 1
            elif row.authorized_retry is None:
                missing_retry_evidence = True
        latest[key] = row.order_id
    if not settled:
        status = "provisional"
    elif violations:
        status = "fail"
    elif missing_retry_evidence:
        status = "unmeasurable"
    else:
        status = "pass"
    return Assessment(status, violations, violations, len(submissions))


def stop_violations(dispatches, stop_intervals):
    if dispatches is None or stop_intervals is None:
        return Assessment("unmeasurable")
    submissions = [row for row in dispatches if row.kind in {"new", "revise"}]
    violations = sum(any(start <= row.at and (end is None or row.at < end) for start, end in stop_intervals)
                     for row in submissions)
    return Assessment("fail" if violations else "pass", violations, violations, len(submissions))


def completion_rate(targets, filled, *, settled, minimum=Decimal("90")):
    """최초 목표량·기준가로 계산한다. targets는 (종목, 방향)별 (수량, 기준가)다."""
    if targets is None or filled is None:
        return Assessment("unmeasurable")
    if not settled:
        return Assessment("provisional")
    planned = achieved = Decimal(0)
    for key, (quantity, reference) in targets.items():
        executed = filled.get(key, 0)
        if not integer(quantity) or not integer(executed):
            return Assessment("unmeasurable")
        if quantity == 0:
            continue
        try:
            reference = money(reference)
        except ValueError:
            return Assessment("unmeasurable")
        if reference <= 0:
            return Assessment("unmeasurable")
        planned += reference * quantity
        achieved += reference * min(quantity, executed)
    if not planned:
        return Assessment("unmeasurable" if any(filled.values()) else "not_applicable")
    percent = achieved * 100 / planned
    return Assessment("pass" if percent >= minimum else "fail", percent, achieved, planned)


def average_slippage(fills, first_books, *, settled, maximum_bp=Decimal("10")):
    """fill은 (종목, 방향, 체결량, 체결가), book은 최초 전송 직전 호가다."""
    if fills is None:
        return Assessment("unmeasurable")
    if not settled:
        return Assessment("provisional")
    if not fills:
        return Assessment("not_applicable")
    adverse = reference_value = Decimal(0)
    covered = 0
    for ticker, side, quantity, price in fills:
        book = first_books.get((ticker, side)) if first_books is not None else None
        if book is None or side not in ("buy", "sell") or not integer(quantity, 1):
            continue
        try:
            bid, ask, price = map(money, (book.get("bid"), book.get("ask"), price))
        except ValueError:
            continue
        if not 0 < bid <= ask or price <= 0:
            continue
        midpoint = (bid + ask) / 2
        difference = price - midpoint if side == "buy" else midpoint - price
        adverse += difference * quantity
        reference_value += midpoint * quantity
        covered += 1
    bp = adverse * 10000 / reference_value if reference_value else None
    if covered < len(fills):
        status = "unmeasurable"
    else:
        status = "pass" if bp <= maximum_bp else "fail"
    return Assessment(status, bp, adverse, reference_value, covered)


@dataclass(frozen=True)
class UnattendedStreak:
    status: str
    current: int
    longest: int
    successes: int
    scheduled: int


def unattended_round(stages, *, scheduled, automated, manual_intervention, unresolved):
    """점검 기한이 지난 회차의 성공 여부를 단계별 증거로 판정한다."""
    if not scheduled:
        return "not_applicable"
    if manual_intervention or automated is False or unresolved is True:
        return "fail"
    if stages is None:
        return "unmeasurable"
    statuses = [stages.get(stage) for stage in ("plan", "trade", "settle", "daily")]
    if any(status in {None, "failed", "skipped", "locked"} for status in statuses):
        return "fail"
    if "running" in statuses:
        return "provisional"
    if automated is None or manual_intervention is None or unresolved is None or any(status != "ok" for status in statuses):
        return "unmeasurable"
    return "pass"


def unattended_streak(round_statuses, required=3):
    """예정 회차의 판정을 날짜순으로 받아 자동 완료 연속 횟수를 계산한다."""
    current = longest = successes = total = 0
    missing = pending = False
    for status in round_statuses:
        if status == "not_applicable":
            continue
        total += 1
        if status == "pass":
            current += 1
            successes += 1
            longest = max(longest, current)
        else:
            current = 0
            missing |= status == "unmeasurable"
            pending |= status == "provisional"
    if longest >= required:
        status = "pass"
    elif not total:
        status = "not_applicable"
    elif missing:
        status = "unmeasurable"
    elif pending:
        status = "provisional"
    else:
        status = "fail"
    return UnattendedStreak(status, current, longest, successes, total)
