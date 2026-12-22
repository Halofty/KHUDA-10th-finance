"""KPI 집계에 쓰는 원자료를 운영 SQLite에 기록한다."""

from collections.abc import Mapping
from contextlib import closing
from datetime import datetime
import json
import logging
import math

from khuda_quant.store import db


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def number(value):
    """응답에서 확인할 수 없는 수치는 NULL로 보존한다."""
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def incident_recorder(path, environment):
    """오류·잔고 불일치 알림을 보낼 때 KPI 14의 장애 기록을 남기는 함수. 받은 시각은 운영자가 같은 키로 기록한다
    (python -m jobs.kpi_events slack_received <키> --at <받은 시각>). 기록에 실패해도 알림과 실행은 그대로 간다."""
    def record(key, at):
        try:
            with closing(db.connect(path)) as connection:
                connection.execute(
                    "INSERT INTO kpi_operator_events (environment, event_key, kind, occurred_at, recorded_at, trial) "
                    "VALUES (?, ?, 'incident', ?, ?, 0) ON CONFLICT DO NOTHING",
                    (environment, key, at.isoformat(), datetime.now(at.tzinfo).isoformat()),
                )
        except Exception as error:
            logging.warning("장애 기록 실패: %s", type(error).__name__)
    return record


def save_run_context(connection, run_id, day, environment, mode, settings, *, trigger=None):
    execution = settings.get("execution")
    execution = execution if isinstance(execution, Mapping) else {}
    policy = {key: number(settings.get(key)) for key in ("max_order_krw", "max_daily_orders", "fee_rate", "sell_tax_rate")}
    policy["max_nav_gap"] = number(execution.get("max_nav_gap", "0.005"))
    policy["limit_band"] = number(execution.get("limit_band"))
    window = settings.get("order_window")
    policy["order_window"] = window if isinstance(window, str) else None
    policy["trigger"] = trigger
    connection.execute(
        "INSERT INTO kpi_run_contexts VALUES (?, ?, ?, ?, ?)",
        (run_id, day.isoformat(), environment, mode, _json(policy)),
    )


def save_initial_plans(connection, plans, quotes, planned_at):
    rows = []
    for plan in plans:
        quote = quotes.get(plan["ticker"])
        price = number(quote.get("price")) if isinstance(quote, Mapping) else None
        rows.append((plan["plan_id"], planned_at.isoformat(), plan["quantity"],
                     price if price is not None and price > 0 else None, plan["limit_price"]))
    connection.executemany("INSERT INTO kpi_initial_plans VALUES (?, ?, ?, ?, ?)", rows)


def record_order_check(connection, plan, at, stage, reasons, quote, *, cash, sellable, filled, approved=None,
                       stop_present=None, cancelled_quantity=None, rejected_order_id=None):
    quote = quote if isinstance(quote, Mapping) else {}
    inputs = {key: number(quote.get(key)) for key in ("price", "nav", "nav_gap", "lower_limit", "upper_limit")}
    for key in ("date", "quote_received_at", "price_updated_at", "nav_updated_at"):
        value = quote.get(key)
        inputs[key] = value.isoformat() if isinstance(value, datetime) else value if isinstance(value, str) else None
    inputs.update(cash_available=number(cash), sellable_quantity=number(sellable), filled_quantity=int(filled),
                  approved_quantity=int(plan["quantity"] if approved is None else approved), stop_present=stop_present,
                  halted=quote.get("halted") if type(quote.get("halted")) is bool else None,
                  etf=quote.get("etf") if type(quote.get("etf")) is bool else None)  # 주식 시세만 False (iNAV 없음)
    if cancelled_quantity is not None:
        inputs["confirmed_cancelled_quantity"] = int(cancelled_quantity)
    if rejected_order_id is not None:
        inputs["confirmed_rejection_order_id"] = rejected_order_id
    row = connection.execute(
        "INSERT INTO kpi_order_checks (plan_id, checked_at, stage, quantity, limit_price, reasons, inputs) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (plan["plan_id"], at.isoformat(), stage, plan["quantity"], plan["limit_price"], _json(reasons), _json(inputs)),
    )
    return row.lastrowid


def record_dispatch(connection, order_id, check_id, at, quantity, order_type, reason, *, prior_order_id=None, book=None):
    connection.execute(
        "INSERT INTO kpi_order_dispatches (order_id, check_id, attempted_at, quantity, order_type, reason, prior_order_id, book) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (order_id, check_id, at.isoformat(), quantity, order_type, reason, prior_order_id,
         None if book is None else _json(book)),
    )


def record_schedule(connection, environment, day, scheduled_at, recorded_at):
    """예약표(KPI 11·15): 이날 예정된 리밸런싱 회차. jobs.kpi_events로 운영자가 넣는 것과 같은 식별자(날짜)를 쓴다."""
    connection.execute(
        "INSERT INTO kpi_operator_events (environment, event_key, kind, occurred_at, recorded_at, trial) "
        "VALUES (?, ?, 'scheduled', ?, ?, 0) ON CONFLICT DO NOTHING",
        (environment, day.isoformat(), scheduled_at.isoformat(), recorded_at.isoformat()),
    )


def record_observation(connection, run_id, kind, started, observed, *, payload=None, error_code=None):
    connection.execute(
        "INSERT INTO kpi_observations (run_id, kind, started_at, observed_at, payload, error_code) VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, kind, started.isoformat(), observed.isoformat(),
         None if payload is None else _json(payload), error_code),
    )
