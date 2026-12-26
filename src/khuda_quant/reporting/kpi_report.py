"""SQLite 운영 원장으로 일별·기간별 KPI를 집계한다."""

from collections import Counter
from dataclasses import asdict
from datetime import datetime, time, timedelta
from decimal import Decimal
import json
from zoneinfo import ZoneInfo

from khuda_quant.execution.order_planner import target_shares
from khuda_quant.execution.risk_gate import integer, money
from khuda_quant.market_day import is_trading_day
from .kpi import (Assessment, Dispatch, average_slippage, completion_rate, duplicate_orders, stop_violations,
                  unattended_round, unattended_streak)

KST = ZoneInfo("Asia/Seoul")
METRICS = dict(zip((f"{i:02d}" for i in range(1, 16)), (
    "중복 전송", "잔고 불일치", "미체결 확인", "시세 위반 전송", "수량·예산 초과", "STOP 중 전송",
    "평균 슬리피지", "매도 대금 확보율", "목표 주문 완료율", "ETF·현금 비중 오차",
    "신호·계획 저장", "시간 내 처리", "장애 복구 시험", "중요 알림 수신", "무인 실행",
), strict=True))
SAFE_BLOCKS = frozenset({"NAV_GAP_LIMIT", "STOP_FILE", "TRADING_HALTED", "QUOTE_STALE", "QUOTE_INVALID",
                         "NAV_GAP_UNKNOWN", "TRADABILITY_UNKNOWN", "PRICE_LIMIT", "ORDER_PRICE_OUTSIDE_LIMITS",
                         "ORDER_AMOUNT_LIMIT", "DAILY_LIMIT", "INSUFFICIENT_CASH", "INSUFFICIENT_POSITION"})


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp.astimezone(KST) if stamp.utcoffset() is not None else None


def _amount(value):
    try:
        return money(value)
    except ValueError:
        return None


def _number_count(count):
    return Assessment("fail" if count else "pass", count, count)


def _ratio(numerator, denominator, minimum=100):
    if not denominator:
        return Assessment("not_applicable")
    percent = Decimal(numerator) * 100 / Decimal(denominator)
    return Assessment("pass" if percent >= money(minimum) else "fail", percent, numerator, denominator)


def _incomplete(missing, violations=0):
    if violations:
        return _number_count(violations)
    return Assessment("unmeasurable") if missing else _number_count(0)


def _rows(connection, query, args=()):
    return [dict(row) for row in connection.execute(query, args)]


def _events(connection, environment, now):
    events = _rows(connection, "SELECT * FROM kpi_operator_events WHERE environment=?", (environment,))
    for row in events:
        row["at"] = _stamp(row["occurred_at"])
    return [row for row in events if row["at"] is not None
            and (row["kind"] == "scheduled" or row["at"] <= now)]


def _day_data(connection, environment, day, now):
    args = (environment, day.isoformat())
    scope = "c.environment=? AND c.execution_date=?"
    runs = _rows(connection, "SELECT r.*, c.mode, c.policy FROM runs r JOIN kpi_run_contexts c USING (run_id) "
                            f"WHERE {scope} ORDER BY julianday(r.started_at), r.rowid", args)
    runs = [row for row in runs if (started := _stamp(row["started_at"])) is not None and started <= now]
    run_ids = {row["run_id"] for row in runs}
    trade_ids = {row["run_id"] for row in runs if row["mode"] == "trade"}
    observations = _rows(connection, "SELECT o.*, c.mode FROM kpi_observations o JOIN kpi_run_contexts c USING (run_id) "
                                    f"WHERE {scope} ORDER BY julianday(o.observed_at), o.observation_id", args)
    for row in observations:
        row["start"], row["at"] = _stamp(row["started_at"]), _stamp(row["observed_at"])
    observations = [row for row in observations if row["run_id"] in run_ids and row["at"] is not None and row["at"] <= now]
    plans = _rows(connection, "SELECT p.*, i.quantity AS initial_quantity, i.reference_price FROM order_plans p "
                             "JOIN kpi_run_contexts c USING (run_id) LEFT JOIN kpi_initial_plans i USING (plan_id) "
                             f"WHERE {scope} ORDER BY p.rowid", args)
    # Recovery can finish an earlier day's order. Keep fills and requests with their original run.
    orders_join = "JOIN orders o USING (plan_id) JOIN kpi_run_contexts c ON c.run_id=p.run_id"
    orders = _rows(connection, "SELECT o.*, p.ticker, p.side, p.run_id FROM order_plans p "
                              f"{orders_join} WHERE {scope} ORDER BY o.id", args)
    dispatches = _rows(connection, "SELECT d.*, o.kind, p.ticker, p.side, p.run_id, k.inputs, k.reasons, k.limit_price "
                                  f"FROM order_plans p {orders_join} JOIN kpi_order_dispatches d ON d.order_id=o.id "
                                  f"LEFT JOIN kpi_order_checks k USING (check_id) WHERE {scope} "
                                  "ORDER BY julianday(d.attempted_at), d.dispatch_id", args)
    fills = _rows(connection, "SELECT f.*, p.ticker, p.side, p.run_id FROM order_plans p "
                             f"{orders_join} JOIN fills f ON f.order_id=o.id WHERE {scope} AND o.kind IN ('new', 'revise')", args)
    unresolved_balance = connection.execute(
        "SELECT 1 FROM reconciliations r JOIN kpi_run_contexts c USING (run_id) "
        f"WHERE {scope} AND r.status='open' LIMIT 1", args,
    ).fetchone() is not None
    return (runs, observations, [row for row in plans if row["run_id"] in trade_ids],
            [row for row in orders if row["run_id"] in trade_ids],
            [row for row in dispatches if row["run_id"] in trade_ids],
            [row for row in fills if row["run_id"] in trade_ids], unresolved_balance)


def _observation(rows, kind, mode, after=None, before=None, run_id=None):
    return next((row for row in reversed(rows) if row["kind"] == kind and row["mode"] == mode
                 and (run_id is None or row["run_id"] == run_id)
                 and (after is None or row["start"] is not None and row["start"] >= after)
                 and (before is None or row["at"] < before)), None)


def _payload(row):
    return json.loads(row["payload"]) if row is not None and row["payload"] is not None else None


def _position_check(observations, events, daily_start):
    check = _observation(observations, "position_check", "daily", after=daily_start)
    result = _payload(check)
    if result is None:
        return Assessment("unmeasurable")
    actual = _observation(observations, "positions", "daily", after=daily_start, run_id=check["run_id"])
    positions = _payload(actual)
    if positions is None:
        return Assessment("unmeasurable")
    expected = Counter(result["expected"])
    baseline = _stamp(result.get("baseline_at"))
    movements = [row for row in events if row["kind"] == "position_adjustment" and not row["trial"]
                 and row["at"] <= actual["at"]]
    if movements and baseline is None:
        return Assessment("unmeasurable")
    for row in movements:
        if row["at"] > baseline:
            expected[row["ticker"]] += row["quantity"]
    holdings = positions["positions"]
    return _number_count(sum(expected.get(t, 0) != holdings.get(t, 0) for t in expected.keys() | holdings.keys()))


def _ours(row, kinds):
    # 증권사 주문 목록 중 우리 DB의 주문과 그 정정·취소만 본다. 계좌에서 직접 낸 주문이나 같은 계좌의 다른 주문은 뺀다.
    # 번호를 못 받은 우리 요청은 아래 DB 쪽 검사(observed_at)와 _fill_evidence의 접수 확인이 따로 잡는다.
    return row.get("order_no") in kinds or row.get("orig_order_no") in kinds


def _open_orders(rows, orders, observed_at=None):
    if rows is None:
        return None, None
    kinds = {row["order_no"]: row["kind"] for row in orders if row["order_no"]}
    rows = [row for row in rows if _ours(row, kinds)]
    successors = {}
    for row in rows:
        kind = row.get("order_kind") or kinds.get(row.get("order_no"))
        if kind == "revise" and row.get("orig_order_no"):
            successors.setdefault(row["orig_order_no"], []).append(row)
    active = unknown = 0
    seen = set()
    for row in rows:
        order_no = row.get("order_no")
        kind = row.get("order_kind") or kinds.get(order_no)
        if kind == "cancel":
            continue
        remaining = row.get("remaining_qty")
        if integer(remaining, 1):
            active += 1
        total, filled, cancelled, rejected = (row.get(key) for key in ("qty", "filled_qty", "cancelled_qty", "rejected_qty"))
        # 체결 + 취소만으로 수량 전체가 설명될 때 거부 수량을 추가로 요구할 이유가 없다.
        quantities_ok = integer(total, 1) and integer(filled) and integer(cancelled) and integer(remaining)
        accounted = False
        if quantities_ok and (rejected is None or integer(rejected)):
            known = filled + cancelled + remaining + (rejected or 0)
            accounted = known == total
            chain = successors.get(order_no, [])
            if not accounted and remaining == 0 and len(chain) == 1:
                child = chain[0]
                accounted = (integer(child.get("qty"), 1) and child.get("ticker") == row.get("ticker")
                             and child.get("side") == row.get("side") and known + child["qty"] == total)
        if not order_no or order_no in seen or not accounted or kind is None and row.get("orig_order_no"):
            unknown += 1
        seen.add(order_no)
    if observed_at is not None:
        for row in orders:
            requested, responded = _stamp(row["requested_at"]), _stamp(row["responded_at"])
            if (row["kind"] == "cancel" or requested is not None and requested > observed_at
                    or row["order_no"] and row["order_no"] in seen):
                continue
            if row["status"] != "rejected" or responded is None or responded > observed_at:
                unknown += 1
    return active, unknown


def _remaining_shares(rows, orders):
    """KIS 주문 조회에서 아직 체결도 취소도 안 된 주식 수. 취소 주문 행은 뺀다."""
    if rows is None:
        return None
    kinds = {row["order_no"]: row["kind"] for row in orders if row["order_no"]}
    return sum(row["remaining_qty"] for row in rows if integer(row.get("remaining_qty"), 1) and _ours(row, kinds)
               and (row.get("order_kind") or kinds.get(row.get("order_no"))) != "cancel")


def _fill_evidence(closing_orders, orders, fills):
    if closing_orders is None:
        return "unmeasurable"
    if _open_orders(closing_orders, orders) != (0, 0):
        return "provisional"
    broker = {row["order_no"]: row for row in closing_orders if row.get("order_no")}
    recorded_quantity, recorded_amount = Counter(), Counter()
    for row in fills:
        recorded_quantity[row["order_id"]] += row["quantity"]
        recorded_amount[row["order_id"]] += Decimal(str(row["price"])) * row["quantity"]
    for order in orders:
        if order["kind"] == "cancel" or order["status"] == "rejected":
            continue
        proof = broker.get(order["order_no"])
        if order["status"] != "accepted" or proof is None:
            return "provisional"
        amount = _amount(proof.get("filled_amt"))
        if amount is None or proof.get("filled_qty") is None:
            return "unmeasurable"
        if (proof["filled_qty"] != recorded_quantity[order["id"]]
                or abs(amount - recorded_amount[order["id"]]) > Decimal("0.01")):
            return "provisional"
    return "pass"


def _dispatch_records(dispatch_rows, orders):
    dispatches, books = [], {}
    ids = {row["order_id"] for row in dispatch_rows}
    if any(row["kind"] in {"new", "revise"} and (row["status"] in {"accepted", "requested", "unknown"}
           or row["broker_rejected"]) and row["id"] not in ids for row in orders):
        return None, {}
    for row in dispatch_rows:
        if (at := _stamp(row["attempted_at"])) is None:
            return None, {}
        inputs = json.loads(row["inputs"]) if row["inputs"] else {}
        prior = row["prior_order_id"]
        approved = None
        if row["reason"] == "ioc_remainder" and "confirmed_cancelled_quantity" in inputs:
            approved = row["quantity"] == inputs["confirmed_cancelled_quantity"]
        elif row["reason"] == "confirmed_rejection" and "confirmed_rejection_order_id" in inputs:
            approved = prior == inputs["confirmed_rejection_order_id"]
        dispatches.append(Dispatch(row["order_id"], row["ticker"], row["side"], at, row["kind"], prior, approved))
        if row["kind"] in {"new", "revise"}:
            book = json.loads(row["book"]) if row["book"] else {}
            received = _stamp(book.get("received_at"))
            valid_book = received is not None and received.date() == at.date() and received <= at
            books.setdefault((row["ticker"], row["side"]), book if valid_book else None)
    return dispatches, books


def _stop_intervals(events, start, until):
    opened = {row["event_key"]: row["at"] for row in events if row["kind"] == "stop_created" and not row["trial"]}
    closed = {row["event_key"]: row["at"] for row in events if row["kind"] == "stop_cleared" and not row["trial"]}
    if any((key not in opened or stamp < opened[key]) and start <= stamp <= until for key, stamp in closed.items()):
        return None
    return [(stamp, closed.get(key)) for key, stamp in opened.items()
            if stamp <= until and (key not in closed or closed[key] > start)]


def _nav_checks(dispatches, limit, max_age):
    missing = violations = checked = 0
    for row in dispatches:
        if row["kind"] not in {"new", "revise"}:
            continue
        if row["inputs"] is not None and json.loads(row["inputs"]).get("etf") is False:
            continue  # 일반 주식에는 iNAV가 없다
        checked += 1
        if row["inputs"] is None:
            missing += 1
            continue
        inputs = json.loads(row["inputs"])
        price, nav = (_amount(inputs.get(key)) for key in ("price", "nav"))
        if price is None or nav is None or price <= 0 or nav <= 0 or abs(price - nav) > nav * limit:
            violations += 1
            continue
        at = _stamp(row["attempted_at"])
        stamps = tuple(_stamp(inputs.get(key)) for key in ("price_updated_at", "nav_updated_at"))
        if at is None or None in stamps or max_age is None:
            missing += 1
        elif any(not 0 <= (at - stamp).total_seconds() <= max_age for stamp in stamps):
            violations += 1
    if not checked:
        return Assessment("not_applicable")
    result = _incomplete(missing, violations)
    return Assessment(result.status, result.value, result.numerator, checked)


def _approval_checks(dispatches):
    # 보낸 수량 + 그때까지 체결된 수량이 계산된 주문 수량(승인 수량)을 넘으면 위반이다.
    # 주문은 계획의 지정가로만 나가므로 예산(승인 수량 × 지정가) 초과도 이 검사로 본다. 두 주문이 동시에 열린 것은 01이 잡는다.
    missing = violations = checked = 0
    for row in dispatches:
        if row["kind"] not in {"new", "revise"}:
            continue
        checked += 1
        inputs = json.loads(row["inputs"]) if row["inputs"] else {}
        quantity, filled, approved = row["quantity"], inputs.get("filled_quantity"), inputs.get("approved_quantity")
        if not all(integer(v) for v in (quantity, filled, approved)):
            missing += 1
        elif quantity + filled > approved:
            violations += 1
    result = _incomplete(missing, violations)
    return Assessment(result.status, result.value, result.numerator, checked)


def _objective(connection, run_id, starting):
    if run_id is None or starting is None:
        return None, set(), False
    rows = _rows(connection, "SELECT * FROM targets WHERE run_id=?", (run_id,))
    if not rows:
        return None, set(), False
    positions, prices = starting["positions"], starting["reference_prices"]
    weights = {row["ticker"]: Decimal(str(row["target_weight"])) for row in rows}
    equity = Decimal(str(starting["cash_available"])) + sum(Decimal(str(v)) for v in starting["market_values"].values())
    objectives = {}
    intended = positions.keys() | weights.keys()
    for ticker in intended:
        reference = _amount(prices.get(ticker))
        weight, held = weights.get(ticker, 0), positions.get(ticker, 0)
        if weight and (reference is None or reference <= 0):
            return None, intended, True
        goal = int(target_shares(equity, weight, reference)) if weight else 0
        if goal != held:
            objectives[ticker, "buy" if goal > held else "sell"] = (abs(goal - held), reference)
    return objectives, intended, True


def _sell_proceeds(initial, fills, state):
    sales = [row for row in initial if row["side"] == "sell"]
    if not sales:
        return Assessment("not_applicable")
    if state != "pass":
        return Assessment(state)
    if any(row["initial_quantity"] is None or _amount(row["reference_price"]) is None
           or _amount(row["reference_price"]) <= 0 for row in sales if row["initial_quantity"] != 0):
        return Assessment("unmeasurable")
    planned = sum(row["initial_quantity"] * _amount(row["reference_price"]) for row in sales if row["initial_quantity"])
    actual = sum(row[3] * Decimal(str(row[4])) for row in fills if row[2] == "sell")
    return actual, planned


def _weight_error(starting, initial, policy, closing, values, cash_field, maximum):
    if starting is None or closing is None or values is None or cash_field is None:
        return Assessment("unmeasurable")
    plan_cash = _amount(starting.get("cash", {}).get(cash_field))
    actual_cash = _amount(closing.get("cash", {}).get(cash_field))
    fee, tax = (_amount(policy.get(key)) for key in ("fee_rate", "sell_tax_rate"))
    if any(value is None or value < 0 for value in (plan_cash, actual_cash, fee, tax)):
        return Assessment("unmeasurable")
    plan = Counter(starting["positions"])
    actual = closing["positions"]
    for row in initial:
        # 매수는 매도 후 다시 계산한 수량(order_plans)과 비교한다. initial_quantity는 매도 대금이 들어오기 전 수량이다
        quantity, price = row["quantity"], _amount(row["reference_price"])
        if quantity == 0:
            continue
        if not integer(quantity, 1) or price is None or price <= 0:
            return Assessment("unmeasurable")
        direction = 1 if row["side"] == "buy" else -1
        plan[row["ticker"]] += direction * quantity
        plan_cash -= price * quantity * (direction + fee + (tax if direction < 0 else 0))
    if plan_cash < 0 or any(quantity < 0 for quantity in plan.values()):
        return Assessment("unmeasurable")
    left, right = [plan_cash], [actual_cash]
    for ticker in plan.keys() | actual.keys():
        a, b = plan.get(ticker, 0), actual.get(ticker, 0)
        if not (a or b):
            continue
        price = _amount(values.get(ticker, {}).get("price"))
        if price is None or price <= 0:
            return Assessment("unmeasurable")
        left.append(a * price)
        right.append(b * price)
    total_left, total_right = sum(left), sum(right)
    if not total_left or not total_right:
        return Assessment("unmeasurable")
    # 종목·현금별 비중 차이의 절댓값 합의 절반 = 계획에서 다른 곳으로 옮겨 간 비중. 못 산 1%는 주식 -1%·현금 +1%라 합은 2, 오차는 1%p
    error = 50 * sum(abs(a / total_left - b / total_right) for a, b in zip(left, right, strict=True))
    return Assessment("pass" if error <= maximum else "fail", error)


def _plan_saved_at(connection, runs):
    candidates = []
    for row in runs:
        if row["mode"] not in {"plan", "trade"}:
            continue
        stamp = _stamp(json.loads(row["policy"]).get("plan_saved_at"))
        if stamp is None:
            saved = connection.execute(
                "SELECT min(i.planned_at) FROM order_plans p JOIN kpi_initial_plans i USING (plan_id) WHERE p.run_id=?",
                (row["run_id"],),
            ).fetchone()[0]
            stamp = _stamp(saved)
        if stamp is not None and connection.execute("SELECT 1 FROM targets WHERE run_id=? LIMIT 1", (row["run_id"],)).fetchone():
            candidates.append(stamp)
    return min(candidates, default=None)


def _timely_orders(connection, tickers, unchanged, planned_at, plans, closing, orders, start, end):
    if tickers is None:
        return Assessment("unmeasurable")
    if not tickers:
        return Assessment("not_applicable")
    received = set(unchanged) if planned_at is not None and start <= planned_at < end else set()
    unknown = set()
    rows = {row.get("order_no"): row for row in closing or []}
    for order in orders:
        if order["kind"] == "cancel" or order["status"] == "rejected":
            continue
        found = rows.get(order["order_no"], {})
        if integer(found.get("qty"), 1) and found.get("rejected_qty") == found["qty"]:
            continue
        try:
            accepted = datetime.strptime(found["order_date"] + found["order_time"], "%Y%m%d%H%M%S").replace(tzinfo=KST)
        except (KeyError, ValueError, TypeError):
            unknown.add(order["ticker"])
            continue
        if start <= accepted < end:
            received.add(order["ticker"])
    attempted = {row["ticker"] for row in orders if row["kind"] != "cancel"}
    for plan in plans:
        ticker = plan["ticker"]
        if ticker in attempted:
            continue
        checks = connection.execute(
            "SELECT quantity, checked_at, reasons FROM kpi_order_checks WHERE plan_id=? ORDER BY check_id DESC LIMIT 1",
            (plan["plan_id"],),
        ).fetchone()
        if checks is None or (decided := _stamp(checks["checked_at"])) is None or not start <= decided < end:
            continue
        reasons = set(json.loads(checks["reasons"]))
        if (reasons and reasons <= SAFE_BLOCKS and plan["status"] == "blocked"
                or not reasons and checks["quantity"] == 0 and plan["status"] == "done"):
            received.add(ticker)
    result = _ratio(len(received & tickers), len(tickers))
    if (unknown - received) & tickers:
        return Assessment("unmeasurable", result.value, result.numerator, result.denominator)
    return result


def _recovery(events, required, pre_close_end, now):
    if not required:
        return Assessment("not_applicable")
    trial = {(row["event_key"], row["kind"]): row["at"] for row in events if row["trial"]}
    successes = pending = missing = failures = 0
    for key in required:
        start = trial.get((key, "recovery_started"))
        end = trial.get((key, "recovery_passed"))
        failed = trial.get((key, "recovery_failed"))
        if start is None:
            missing += 1
            continue
        deadline = datetime.combine(start.date(), pre_close_end, KST)
        if failed is not None:
            failures += 1
        elif end is not None and start <= end < deadline:
            successes += 1
        elif end is not None or now >= deadline:
            failures += 1
        else:
            pending += 1
    result = _ratio(successes, len(required))
    status = "fail" if failures else "unmeasurable" if missing else "provisional" if pending else "pass"
    return Assessment(status, result.value, successes, len(required))


def _alert_receipts(incidents, receipts):
    # 장애마다 Slack 수신 기록이 장애 시각 이후에 있는지만 본다. 걸린 시간은 알림의 장애 시각과 Slack 시각으로 사람이 본다
    if not incidents:
        return Assessment("not_applicable")
    received = sum((at := receipts.get((row["event_key"], row["trial"]))) is not None and at >= row["at"] for row in incidents)
    return _ratio(received, len(incidents))


def _run_status(runs, mode):
    matched = [row for row in runs if row["mode"] == mode]
    if any(row["status"] == "failed" for row in matched):
        return "failed"
    return matched[-1]["status"] if matched else None


def _daily_report(connection, day, environment, config, events, now):
    bounds = {key: datetime.combine(day, time.fromisoformat(value), KST) if value else None
              for key, value in config["times"].items()}
    thresholds = config["thresholds"]
    runs, observations, plans, orders, dispatch_rows, fills, unsettled = _day_data(connection, environment, day, now)
    scheduled = any(row["kind"] == "scheduled" and not row["trial"] and row["at"].date() == day for row in events)
    trade = next((row for row in runs if row["mode"] == "trade"), None)
    # 코어-새틀라이트는 하루에 판단(settle) 실행 하나와 매도·매수 실행이 따로 있고, 목표 비중 대신 주문 수량을 낸다
    core = [row for row in runs if json.loads(row["policy"]).get("strategy") == "core_satellite"]
    decided = [row for row in core if row["mode"] == "trade" or row["status"] == "ok"]
    trade = trade or next(iter(decided), None)
    trade_id = trade["run_id"] if trade else None
    incident_rows = [row for row in events if row["kind"] == "incident" and row["at"].date() == day]
    receipts = {(row["event_key"], row["trial"]): row["at"] for row in events if row["kind"] == "slack_received"}
    result = dict.fromkeys(METRICS, Assessment("not_applicable"))
    result["14"] = _alert_receipts([row for row in incident_rows if not row["trial"]], receipts)
    trial_alerts = _alert_receipts([row for row in incident_rows if row["trial"]], receipts)
    day_info = {"date": day.isoformat(), "scheduled": scheduled, "trade_run_id": trade_id,
                "traded": bool(fills), "metrics": result, "trial_alerts": trial_alerts,
                "evidence": {"run_ids": [row["run_id"] for row in runs],
                             "observation_ids": [row["observation_id"] for row in observations],
                             "dispatch_ids": [row["dispatch_id"] for row in dispatch_rows]}}
    if not is_trading_day(day):
        return day_info
    result["02"] = (_position_check(observations, events, bounds["daily_start"])
                    if now >= bounds["daily_start"] else Assessment("provisional"))
    settle_times = [_stamp(row["finished_at"]) for row in runs if row["mode"] == "settle" and row["status"] == "ok"]
    cutoff_start = max((stamp for stamp in settle_times if stamp is not None and stamp < bounds["pre_close_end"]),
                       default=bounds["pre_close_start"])
    pre_start = max(bounds["pre_close_start"], cutoff_start)
    pre_close = _observation(observations, "orders", "pre_close", pre_start, bounds["pre_close_end"])
    daily_orders = _observation(observations, "orders", "daily", bounds["daily_start"])
    pre_active, pre_unknown = _open_orders(_payload(pre_close), orders, pre_close["at"] if pre_close else None)
    closing = _payload(daily_orders)
    close_active, close_unknown = _open_orders(closing, orders, daily_orders["at"] if daily_orders else None)
    checks = (close_active, close_unknown, pre_active, pre_unknown) if scheduled or trade else (close_active, close_unknown)
    observed_issues = max((sum(checks[i:i + 2]) for i in range(0, len(checks), 2)
                           if None not in checks[i:i + 2]), default=0)
    if observed_issues:
        result["03"] = _number_count(observed_issues)
    elif None in checks:
        result["03"] = Assessment("provisional" if now < bounds["daily_start"] else "unmeasurable")
    else:
        result["03"] = _number_count(0)
    day_info["pre_close"] = {"active_orders": pre_active, "unconfirmed_orders": pre_unknown,
                             "remaining_qty": _remaining_shares(_payload(pre_close), orders),
                             "observation_id": pre_close["observation_id"] if pre_close else None}
    day_info["daily_orders"] = {"active_orders": close_active, "unconfirmed_orders": close_unknown,
                               "remaining_qty": _remaining_shares(closing, orders),
                               "observation_id": daily_orders["observation_id"] if daily_orders else None}
    if not scheduled and trade is None:
        return day_info

    state = _fill_evidence(closing, orders, fills)
    if now < bounds["daily_start"] and state == "unmeasurable":
        state = "provisional"
    dispatches, books = _dispatch_records(dispatch_rows, orders)
    result["01"] = kpi_duplicates = duplicate_orders(dispatches, settled=state == "pass")
    evidence_for_dispatch = bool(dispatch_rows) or trade is not None and state == "pass"
    if dispatches is None or not evidence_for_dispatch:
        result["01"] = result["04"] = result["05"] = result["06"] = Assessment(
            "provisional" if state == "provisional" else "unmeasurable",
        )
    else:
        missing_or_unknown = state if state != "pass" else None
        if missing_or_unknown is not None and kpi_duplicates.value == 0:
            result["01"] = Assessment(missing_or_unknown)
        elif kpi_duplicates.value == 0 and closing is not None:
            # DB에 없는 증권사 주문은 번호 없이 끝난 우리 요청(응답 유실 뒤 미접수 처리)일 때만 중복일 수 있다.
            # 그런 요청이 없으면 직접 낸 주문이나 같은 계좌의 다른 주문이다
            known_numbers = {row["order_no"] for row in orders if row["order_no"]}
            unnumbered = any(row["order_no"] is None and row["kind"] != "cancel" for row in orders)
            if unnumbered and any(row.get("order_no") not in known_numbers and row.get("order_kind") != "cancel" for row in closing):
                result["01"] = Assessment("unmeasurable")
        result["04"] = _nav_checks(dispatch_rows, Decimal(str(thresholds["nav_gap"])), config["max_quote_age_sec"])
        result["05"] = _approval_checks(dispatch_rows)
        result["06"] = stop_violations(dispatches, _stop_intervals(events, bounds["order_start"], now))

    starting = _payload(_observation(observations, "initial_account", "trade", run_id=trade_id)) if trade_id else None
    initial = [row for row in plans if row["run_id"] == trade_id and row["initial_quantity"] is not None]
    objective, instruments, has_signal = _objective(connection, trade_id, starting)
    if core:
        # 다시 실행해 같은 주문을 새로 계획했으면 마지막 계획만 센다
        initial = list({(row["ticker"], row["side"]): row for row in plans if row["initial_quantity"] is not None}.values())
        objective = {(row["ticker"], row["side"]): (row["initial_quantity"], _amount(row["reference_price"]))
                     for row in initial} if decided else None
        instruments, has_signal = {row["ticker"] for row in initial}, bool(decided)
    fills_by_symbol = Counter()
    fill_rows = []
    for row in fills:
        key = (row["ticker"], row["side"])
        fills_by_symbol[key] += row["quantity"]
        fill_rows.append((row["order_id"], *key, row["quantity"], row["price"]))
    if state == "pass":
        # 종가 단일가 체결은 비교할 최우선 호가가 없으므로 뺀다
        auction = {row["order_id"] for row in dispatch_rows if core and row["order_type"] == "market"}
        result["07"] = average_slippage([row[1:] for row in fill_rows if row[0] not in auction], books, settled=True,
                                        maximum_bp=Decimal(str(thresholds["slippage_bp"])))
        result["09"] = completion_rate(objective, fills_by_symbol, settled=True,
                                       minimum=Decimal(str(thresholds["completion_pct"])))
    else:
        result["07"] = result["09"] = Assessment(state)
    proceeds = _sell_proceeds(initial, fill_rows, state) if has_signal else Assessment("unmeasurable")
    result["08"] = proceeds if isinstance(proceeds, Assessment) else _ratio(*proceeds, thresholds["sell_proceeds_pct"])
    def pre_close_value(kind):
        if pre_close is None:
            return None
        return _payload(_observation(observations, kind, "pre_close", pre_start, bounds["pre_close_end"], pre_close["run_id"]))

    positions, valuation = map(pre_close_value, ("positions", "valuation"))
    policy = json.loads(trade["policy"]) if trade else {}
    result["10"] = (_weight_error(starting, initial, policy, positions, valuation, config["portfolio_cash_field"],
                                   Decimal(str(thresholds["weight_error_pp"]))) if has_signal else Assessment("unmeasurable"))
    if core and decided and not initial:
        result["10"] = Assessment("not_applicable")  # 주문이 없는 날

    saved = _plan_saved_at(connection, runs)
    if core:
        stamps = [_stamp(row["planned_at"]) for row in _rows(connection, "SELECT i.planned_at FROM kpi_initial_plans i "
                  "JOIN order_plans p USING (plan_id) JOIN kpi_run_contexts c USING (run_id) "
                  "WHERE c.environment=? AND c.execution_date=?", (environment, day.isoformat()))]
        stamps += [_stamp(row["finished_at"]) for row in decided if row["mode"] == "settle"]
        saved = min((stamp for stamp in stamps if stamp is not None and stamp <= now), default=None)
    # 신호(targets)와 계획이 SQLite에 남았는지 최종 확인한다. signal_due를 정하면 그 시각까지 저장됐는지도 본다
    deadline = bounds["signal_due"] or bounds["daily_start"]
    in_time = saved is not None and (bounds["signal_due"] is None or saved <= deadline)
    result["11"] = (_ratio(int(in_time), 1) if scheduled and (now >= deadline or in_time)
                    else Assessment("provisional" if scheduled else "unmeasurable"))
    orders_needed = {ticker for ticker, _ in objective} if objective is not None else set()
    result["12"] = (_timely_orders(connection, instruments if objective is not None else None, instruments - orders_needed,
                                   saved, plans, closing, orders, bounds["order_start"], bounds["order_end"])
                    if now >= bounds["order_end"] else Assessment("provisional"))

    found_stages = {mode: _run_status(runs, mode) for mode in ("trade", "settle", "daily")}
    found_stages["plan"] = "ok" if saved is not None else _run_status(runs, "plan")
    qualifying_runs = [row for row in runs if row["mode"] in {"trade", "settle", "daily"}]
    triggers = [json.loads(row["policy"]).get("trigger") for row in qualifying_runs]
    manual = "manual" in triggers or any(row["kind"] == "manual_intervention" and row["at"].date() == day
                                         and not row["trial"] for row in events)
    automated = True if triggers and all(item == "scheduled" for item in triggers) else None
    unresolved = True if unsettled or result["03"].status == "fail" else False if state == "pass" and pre_active == pre_unknown == 0 else None
    if not scheduled:
        result["15"] = Assessment("unmeasurable")
    elif objective == {} and not fills and (
            _run_status(runs, "trade") or core and _run_status(runs, "settle")) == "ok":
        result["15"] = Assessment("not_applicable")
    elif now < bounds["daily_start"]:
        result["15"] = Assessment("provisional")
    else:
        status = unattended_round(found_stages, scheduled=True, automated=automated, manual_intervention=manual,
                                  unresolved=unresolved)
        result["15"] = Assessment(status, int(status == "pass") if status in {"pass", "fail"} else None)
    return day_info


def _merge(metric, values, config):
    relevant = [value for value in values if value.status != "not_applicable"]
    if not relevant:
        return Assessment("not_applicable")
    complete = [value for value in relevant if value.status in {"pass", "fail"}]
    incomplete_status = ("unmeasurable" if any(value.status == "unmeasurable" for value in relevant)
                         else "provisional" if any(value.status == "provisional" for value in relevant) else None)
    thresholds = config["thresholds"]
    if metric == "10":
        maximum = max((value.value for value in complete), default=None)
        result = _incomplete(0) if maximum is None else Assessment(
            "pass" if maximum <= Decimal(str(thresholds["weight_error_pp"])) else "fail", maximum,
        )
    elif metric == "07":
        measured = [value for value in relevant if value.denominator]
        numerator = sum(value.numerator for value in measured)
        denominator = sum(value.denominator for value in measured)
        bp = numerator * 10000 / denominator if denominator else None
        result = Assessment("pass" if bp is not None and bp <= Decimal(str(thresholds["slippage_bp"])) else "fail",
                            bp, numerator, denominator, sum(value.measured_count or 0 for value in measured))
    elif metric in {"08", "09", "11", "12", "14"}:
        measured = [value for value in relevant if value.numerator is not None and value.denominator]
        minimum = {"08": thresholds["sell_proceeds_pct"], "09": thresholds["completion_pct"]}.get(metric, 100)
        result = _ratio(sum(value.numerator for value in measured), sum(value.denominator for value in measured), minimum)
    else:
        count = sum(value.value for value in complete)
        denominators = [value.denominator for value in relevant]
        result = Assessment("fail" if count else "pass", count, count, None if None in denominators else sum(denominators))
    known_failure = metric in {"01", "02", "03", "04", "05", "06", "10"} and result.status == "fail"
    if incomplete_status is not None and not known_failure:
        value = result.value if complete or metric == "07" and result.denominator else None
        result = Assessment(incomplete_status, value, result.numerator, result.denominator, result.measured_count)
    return result


def build_report(connection, environment, first, last, config, *, now=None):
    """현재까지 확정된 원자료와 미확정 항목을 모두 포함한 보고서를 만든다."""
    if first > last:
        raise ValueError("첫날은 마지막 날 이후일 수 없습니다")
    now = datetime.now(KST) if now is None else now.astimezone(KST)
    events = _events(connection, environment, now)
    period_events = [row for row in events if first <= row["at"].date() <= last]
    days = [_daily_report(connection, first + timedelta(days=offset), environment, config, events, now)
            for offset in range((last - first).days + 1)]
    required = config["required_recovery_cases"]
    pre_close_end = time.fromisoformat(config["times"]["pre_close_end"])
    recovery = _recovery(period_events, required, pre_close_end, now)
    for entry in days:
        today = [row for row in period_events if row["at"].date().isoformat() == entry["date"]]
        started_cases = {row["event_key"] for row in today if row["trial"] and row["kind"] == "recovery_started"}
        entry["metrics"]["13"] = _recovery(today, [key for key in required if key in started_cases], pre_close_end, now)
    summary = {metric: _merge(metric, [entry["metrics"][metric] for entry in days], config)
               for metric in METRICS if metric not in {"13", "15"}}
    streak = unattended_streak((entry["metrics"]["15"].status for entry in days), config["thresholds"]["unattended_streak"])
    summary["13"] = recovery
    summary["15"] = Assessment(streak.status, streak.longest if streak.scheduled else None, streak.successes, streak.scheduled)
    trial_alerts = _merge("14", [entry["trial_alerts"] for entry in days], config)
    for entry in days:
        entry["metrics"] = {key: asdict(value) for key, value in entry["metrics"].items()}
        entry["trial_alerts"] = asdict(entry["trial_alerts"])
    return {"environment": environment, "from": first.isoformat(), "to": last.isoformat(),
            "config": config, "metrics": {key: asdict(summary[key]) for key in METRICS}, "unattended": asdict(streak),
            "trial_alerts": asdict(trial_alerts), "days": days}
