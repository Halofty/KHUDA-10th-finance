# 리밸런싱 실행 [운용] — systemd timer가 실행, 백테스트는 돌리지 않음
# - config/settings.yaml의 strategy(확정 전략)만 실행한다
# - --env paper|live, --mode plan|trade|settle (기본 plan), live + trade·settle은 --confirm-live 필수
#   settle: 새 주문 없이 ①만 한다. 주문 시간이 지난 뒤에도 실행할 수 있다
# - 실행 잠금: data/rebalance.lock을 flock으로 잡는다. 이미 잡혀 있으면 runs에 locked로 남기고 종료 (수동 실행 중복 방지)
# - 흐름 (거래일·시간·chk_holiday 판단은 systemd ExecCondition = market_day가 먼저 한다):
#   ① 이전 실행 상태와 미체결·unknown 주문 확인 → 먼저 정리 (정리 안 되면 중단 + 알림)
#      재시작 trade에서는 주문·체결 복원과 잔고 대조를 먼저 수행한다. settle은 남은 수량을 취소하며 plan은 조회만 한다
#   ② 시세 갱신(data/: 수집 → 검증 → 저장) → 확정 전략으로 목표 비중
#   ③ 잔고 조회 → 주문 계획(store 기록) → 사전 점검
#   ④ 매도 주문 → 체결 확인(fill_tracker)
#   ⑤ 주문 가능 금액 재조회(inquire_psbl_order) → ⑥ 매수 재계산 → 사전 점검 → 매수 주문 → 체결 확인
#   → 미체결 처리 → 사후 대조(reconcile) → SQLite 기록 → 알림
#   신규 주문의 응답이 없으면 정리로 접수·체결을 확정하고 잔고가 맞을 때만 남은 주문을 이어간다. 다시 보내지 않는다
#   ④~⑥에서 어떤 이유로든 멈추면(오류, Ctrl+C, SIGTERM) 끝내기 전에 ①과 같은 정리를 한다
# - 처음 시작할 때(보유 0)도 같은 흐름으로 목표 비중만큼 매수한다
# 2주차: 실행 순서·잠금·기록·사전 점검을 연결한다. 팀 모듈은 아래 Services 인터페이스로 받고,
# 실제 연결은 khuda_quant.kis.services.KisServices가 한다. --input은 예시/검증용 계획이며 계좌에 접속하지 않는다.
# 3주차: 정정 체결을 계획 단위로 합산하고, 잔량 종료가 확정된 미체결은 후속 계획을 재점검한다.

import argparse
from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR
import json
import logging
import os
from pathlib import Path
import signal
import time
from typing import Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

import yaml

from khuda_quant.execution.order_planner import target_shares
from khuda_quant.execution.risk_gate import check_order, estimated_amount, integer, money, valid_ticker
from khuda_quant.market_day import is_trading_day, parse_order_window
from khuda_quant.reporting.notifier import LogAlerts, Notifier, format_order_number
from khuda_quant.reporting.run_report import run_report
from khuda_quant.store import db, kpi
from khuda_quant.store.locking import execution_lock


ROOT = Path(__file__).resolve().parents[1]
KST = ZoneInfo("Asia/Seoul")
KIS_ENV = {"paper": "demo", "live": "real"}
# 최초 신규 주문 1회와 IOC 추가 신규 주문 3회. 운영자가 다시 실행해도 같은 거래일의 요청 횟수를 사용한다.
IOC_MAX_REORDERS = 3
IOC_REORDER_INTERVAL_SEC = 10
DAILY_NEW_ORDERS_PER_TICKER = 1 + IOC_MAX_REORDERS


class Services(Protocol):
    """다른 담당의 데이터·전략·주문·대조 모듈을 연결할 함수 약속 (docs 참고)."""

    broker_env: str  # KIS 내부 구분: demo(모의), real(실전)

    def refresh_prices(self, execution_date, settings): ...
    def target_weights(self, market, execution_date, settings): ...
    def account(self, tickers): ...
    def order_plans(self, targets, market, account, settings, *, side=None): ...
    def quote(self, ticker): ...
    def place(self, plan): ...
    def track(self, connection, plan_id, order_id, order_no, plan, policy, may_revise): ...
    def settle(self, connection, *, cancel): ...
    def recover(self, connection): ...
    def reconcile(self, before, after, fills): ...


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: str
    reason: str | None = None


class StopRun(RuntimeError):
    def __init__(self, reason, status="skipped"):
        super().__init__(reason)
        self.status, self.reason = status, reason


def kst_now() -> datetime:
    return datetime.now(KST)


def _local_now(clock):
    value = clock()
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("시간대가 있는 시각을 사용하세요")
    return value.astimezone(KST)


def _rows(table):
    # 전략·데이터 담당의 pandas 표와 로컬 JSON의 행 목록을 같은 형태로 받는다.
    if hasattr(table, "to_dict"):
        table = table.to_dict("records")
    if not isinstance(table, (list, tuple)) or any(not isinstance(row, Mapping) for row in table):
        raise ValueError("행 목록 또는 DataFrame이 필요합니다")
    return [dict(row) for row in table]


def _day(value):
    if isinstance(value, datetime):
        value = value.date()
    if type(value) is date:
        return value
    if not isinstance(value, str):
        raise ValueError("날짜 누락")
    result = date.fromisoformat(value)
    if value != result.isoformat():
        raise ValueError("YYYY-MM-DD 날짜가 필요합니다")
    return result


def _targets(table, execution_date, settings):
    rows = _rows(table)
    try:
        for row in rows:
            row.update(as_of=_day(row["as_of"]), execution_date=_day(row["execution_date"]))
            row["target_weight"] = money(row["target_weight"])
            if (not valid_ticker(row["ticker"]) or row["execution_date"] != execution_date
                    or row["as_of"] >= execution_date or not 0 <= row["target_weight"] <= 1
                    or not isinstance(row["strategy_version"], str) or not row["strategy_version"].strip()):
                raise ValueError
        if (not rows or len({r["ticker"] for r in rows}) != len(rows)
                # C2. 개별 비중은 위에서 검사하고 합계에만 1e-12를 허용한다.
                or sum(r["target_weight"] for r in rows) > money("1.000000000001")
                or len({r["as_of"] for r in rows}) != 1
                or len({r["strategy_version"] for r in rows}) != 1):
            raise ValueError
        strategy = settings.get("strategy") or {}
        configured = strategy.get("tickers")
        # 설정 후보는 0%까지 명시해야 한다. 목표 누락을 전량 매도 지시로 해석하지 않는다.
        if configured is not None and (not isinstance(configured, list)
                or not all(valid_ticker(ticker) for ticker in configured)
                or len(set(configured)) != len(configured)
                or set(configured) != {row["ticker"] for row in rows}):
            raise ValueError
        version = strategy.get("version")
        if version is not None and any(r["strategy_version"] != version for r in rows):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise StopRun("TARGETS_INVALID") from None
    for row in rows:
        row["target_weight"] = float(row["target_weight"])  # 데이터 담당의 pandas 계산과 연결하기 위한 숫자 타입
    return rows


def _plans(table):
    # DB에 담을 수 없는 수량·가격은 먼저 거부하고, 중복 종목은 사전 점검에 전달한다.
    unique, counts = {}, Counter()
    for row in _rows(table):
        ticker, side, quantity = row.get("ticker"), row.get("side"), row.get("quantity")
        if not valid_ticker(ticker) or side not in ("buy", "sell") or not integer(quantity):
            raise StopRun("INVALID_ORDER_PLAN")
        limit = row.get("limit_price")
        if limit is not None:
            try:
                if money(limit) <= 0:
                    raise ValueError
                limit = float(money(limit))
            except ValueError:
                raise StopRun("INVALID_ORDER_PLAN") from None
        counts[ticker] += 1
        unique.setdefault((ticker, side), {"ticker": ticker, "side": side, "quantity": int(quantity), "limit_price": limit})
    return list(unique.values()), {ticker for ticker, count in counts.items() if count > 1}


def _account(raw):
    if not isinstance(raw, Mapping):
        raise ValueError("잔고 형식 누락")
    positions, sellable = raw["positions"], raw.get("sellable", {})
    cash, values = money(raw["cash_available"]), raw["market_values"]
    if (not all(isinstance(item, Mapping) for item in (positions, sellable, values)) or cash < 0
            or any(not valid_ticker(ticker) or not integer(qty) for ticker, qty in positions.items())
            or any(not integer(qty) or qty > positions.get(ticker, 0) for ticker, qty in sellable.items())
            or any(ticker not in values or money(values[ticker]) < 0 for ticker in positions)):
        raise ValueError("잘못된 잔고 정보")
    cash_fields = raw.get("cash", {})
    return {"positions": dict(positions), "sellable": dict(sellable), "cash_available": cash,
            "market_values": {ticker: money(values[ticker]) for ticker in positions},
            "cash": {field: kpi.number(cash_fields.get(field)) for field in ("dnca_tot_amt", "prvs_rcdl_excc_amt")}
            if isinstance(cash_fields, Mapping) else {}}


def _check_window(settings, now, execution_date):
    # plan은 기록용으로 장외에서도 가능하지만, trade는 거래일과 설정된 시간에만 진행한다.
    try:
        start, end = parse_order_window(settings["order_window"])
    except (KeyError, AttributeError, TypeError, ValueError):
        raise StopRun("ORDER_WINDOW_UNSET") from None
    # 종료 시각부터는 새 주문을 전송하지 않고 남은 주문을 취소하는 단계다.
    if now.date() != execution_date or not is_trading_day(now.date()) or not start <= now.time() < end:
        raise StopRun("OUTSIDE_ORDER_WINDOW")


def _check_policy(settings):
    # 운용 전략과 체결 정책은 팀이 확정해 명시한 값만 사용한다.
    strategy, policy = settings.get("strategy"), settings.get("execution")
    if (not isinstance(strategy, Mapping) or not strategy.get("name")
            or not isinstance(policy, Mapping) or policy.get("order_type") not in ("limit", "market", "best_limit", "ioc_limit")
            or not integer(policy.get("fill_wait_sec"), 1)
            or policy.get("on_unfilled") not in ("cancel", "reprice", "keep")
            or not integer(policy.get("max_retries")) or type(policy.get("recheck_before_retry")) is not bool):
        raise StopRun("STRATEGY_OR_EXECUTION_UNSET")
    if policy["order_type"] == "ioc_limit" and (
            policy["on_unfilled"] != "cancel" or policy["max_retries"] != 0
            or not integer(policy.get("ioc_max_reorders", IOC_MAX_REORDERS))
            or policy.get("ioc_max_reorders", IOC_MAX_REORDERS) > IOC_MAX_REORDERS
            or not integer(policy.get("ioc_reorder_interval_sec", IOC_REORDER_INTERVAL_SEC), IOC_REORDER_INTERVAL_SEC)):
        raise StopRun("STRATEGY_OR_EXECUTION_UNSET")


class _Run:
    """한 실행에서 공통으로 쓰는 DB 연결·설정·조회 결과를 유지한다."""

    def __init__(self, connection, run_id, day, settings, services, notifier, stop_path, clock):
        self.connection, self.run_id, self.day = connection, run_id, day
        self.settings, self.services, self.notifier, self.stop_path, self.clock = settings, services, notifier, stop_path, clock
        self.deferred_tickers = set()  # iNAV 초과 또는 당일 재주문 대상이 아닌 종목은 보류한다.
        self.previous_tickers = set()
        self.rejected_reorders = {}
        self.resuming_failed_orders = False
        self.order_checks = {}
        self.before = None  # 주문 전 잔고
        self.interrupted = False  # 정리 도중 Ctrl+C·SIGTERM을 받음
        self.settle_failed = False  # 응답 없는 주문을 확인하지 못함. 멈추면서 같은 확인을 되풀이하지 않는다

    def now(self):
        return _local_now(self.clock)

    def account(self, *, snapshot=False, ticker=None):
        # 계획·스냅샷에는 기존 계좌 기준을 사용하고, 주문 직전에는 지정한 종목의 가용 금액을 조회한다.
        tickers = (ticker,) if ticker is not None else tuple(row["ticker"] for row in self.targets)
        account = _account(self.services.account(tickers))
        if snapshot:
            with db.transaction(self.connection):
                db.save_snapshot(self.connection, self.run_id, self.now(), account)
        return account

    def save_plans(self, plans):
        for plan in plans:
            if self.can_resume_rejected(plan):
                original = self.rejected_reorders[plan["ticker"]]
                # 재실행에서도 최초 목표 잔량과 지정가를 유지하고, 새 목표 수량이 더 적으면 그만큼만 허용한다.
                plan["quantity"] = min(plan["quantity"], original["quantity"])
                if original["limit_price"] is not None:
                    plan["limit_price"] = original["limit_price"]
            plan["plan_id"] = db.save_plan(self.connection, self.run_id, plan)

    def can_resume_rejected(self, plan):
        original = self.rejected_reorders.get(plan["ticker"])
        return (original is not None and original["attempts"] < DAILY_NEW_ORDERS_PER_TICKER
                and original["quantity"] > 0 and original["side"] == plan["side"]
                and (original["limit_price"] is None
                     or (self.settings.get("execution") or {}).get("order_type") in ("limit", "ioc_limit")))

    def target_quantity_reasons(self, plan, account, target_weights, quote):
        # 실제 운용 후보가 명시된 경우만 독립 검산한다. 기존 가상 입력은 전략 계산이 생략돼 있다.
        strategy = self.settings.get("strategy") or {}
        if not (strategy.get("tickers") or strategy.get("universe")) or not isinstance(quote, Mapping):
            return []
        try:
            price = money(quote.get("price"))
            if price <= 0:
                return []  # 시세 오류는 check_order가 기록한다.
            ticker = plan["ticker"]
            equity = account["cash_available"] + sum(account["market_values"].values())
            exact = target_shares(equity, money(target_weights.get(ticker, 0)), price)
            held = account["positions"].get(ticker, 0)
        except ValueError:
            return []
        # 주문 계획의 잔여 금액 배분은 정수 주 반올림으로 종목당 최대 한 주까지 허용한다.
        if plan["side"] == "buy":
            limit = max(0, int(exact.to_integral_value(rounding=ROUND_CEILING)) - held)
        else:
            limit = max(0, held - int(exact.to_integral_value(rounding=ROUND_FLOOR)))
        return ["TARGET_QUANTITY_LIMIT"] if plan["quantity"] > limit else []

    def gate(self, plans, account, duplicates=(), *, fresh=False, provisional_buys=False):
        # 일일 한도에는 이미 전송한 요청과 이 묶음에서 통과한 계획을 모두 반영한다.
        count, seen = db.daily_order_usage(self.connection, self.day)
        seen.update(duplicates)
        cash = account["cash_available"]
        target_weights = {row["ticker"]: row["target_weight"] for row in self.targets}
        buy_targets = {ticker for ticker, weight in target_weights.items() if weight > 0}
        blocked = False
        for plan in sorted(plans, key=lambda p: p["side"] != "sell"):
            ticker = plan["ticker"]
            quote = None
            available = cash
            stop_present = None
            resume = self.can_resume_rejected(plan) and ticker not in duplicates
            previous_order = (self.resuming_failed_orders and ticker in self.previous_tickers
                              and not resume and ticker not in duplicates and plan["quantity"] > 0)
            if plan["quantity"] == 0:
                reasons = ["DUPLICATE_TICKER"] if ticker in duplicates else []
            elif previous_order:
                # 거절 또는 응답 유실을 해결한 뒤에는 이미 요청한 종목을 보류하고 미요청 종목을 진행한다.
                reasons = ["DUPLICATE_TICKER"]
            else:
                quote = self.services.quote(ticker) if fresh else self.market["quotes"].get(ticker)
                reasons = check_order(
                    plan, quote=quote, execution_date=self.day, settings=self.settings, stop_path=self.stop_path,
                    data_problems=self.market.get("data_problems"), daily_count=count,
                    seen_tickers=seen - {ticker} if resume else seen,
                    cash_available=cash, sellable_quantity=account["sellable"].get(ticker),
                )
                stop_present = "STOP_FILE" in reasons
                if plan["side"] == "buy" and ticker not in buy_targets:
                    reasons.append("NO_BUY_TARGET")
                if not fresh:
                    reasons.extend(self.target_quantity_reasons(plan, account, target_weights, quote))
                # 매도 전의 매수 계획은 현금 부족만 잠정 보류한다. 나머지 사유는 매도 전에 검사한다.
                # 실제 매수 직전에는 이 옵션을 쓰지 않고 재조회한 금액으로 다시 점검한다.
                if provisional_buys and plan["side"] == "buy":
                    reasons = [reason for reason in reasons if reason != "INSUFFICIENT_CASH"]
                if not reasons:
                    count += 1
                    seen.add(ticker)
                    if plan["side"] == "buy" and not provisional_buys:
                        cash -= estimated_amount(plan, quote)
            with db.transaction(self.connection):
                db.set_gate_result(self.connection, plan["plan_id"], reasons, no_order=plan["quantity"] == 0)
                check_id = kpi.record_order_check(
                    self.connection, plan, self.now(), "new" if fresh else "plan", reasons, quote,
                    cash=available, sellable=account["sellable"].get(ticker), filled=0, stop_present=stop_present,
                    rejected_order_id=self.rejected_reorders[ticker]["order_id"] if resume else None,
                )
            if fresh:
                self.order_checks[plan["plan_id"]] = check_id
            # iNAV 초과로 보내지 않을 주문의 금액·가용 현금·수량·주문 건수 한도는 사용하지 않는다.
            # 데이터·시세·STOP·잘못된 계획 등 다른 점검 오류는 기존 실행 차단 조건을 적용한다.
            if previous_order or ("NAV_GAP_LIMIT" in reasons and set(reasons) <= {
                "NAV_GAP_LIMIT", "INSUFFICIENT_CASH", "INSUFFICIENT_POSITION", "ORDER_AMOUNT_LIMIT", "DAILY_LIMIT",
            }):
                if ticker not in self.deferred_tickers:
                    self.deferred_tickers.add(ticker)
                    self.notifier.send("skip", f'{ticker} {plan["side"]} 보류 {"DUPLICATE_TICKER" if previous_order else "NAV_GAP_LIMIT"}')
            else:
                blocked |= bool(reasons)
        return blocked

    def recalculate_buys(self, plans, account, *, plan_only=False):
        """보류 종목을 제외하고 실제 가용 현금으로 매수를 다시 계산한다. 나머지 목표 비중은 유지한다."""
        sells = [p for p in plans if p["side"] == "sell"] if plan_only else []
        previous = [p for p in plans if p["side"] == "buy"]
        while True:
            deferred = self.deferred_tickers.copy()
            targets = [row for row in self.targets if row["ticker"] not in deferred]
            buys, duplicates = _plans(self.services.order_plans(targets, self.market, account, self.settings, side="buy"))
            if any(plan["side"] != "buy" for plan in buys):
                raise StopRun("BUY_PLAN_INVALID", "skipped" if plan_only else "failed")
            buys = [p for p in buys if p["ticker"] not in deferred]
            tickers = {p["ticker"] for p in buys}
            # 보류한 계획은 DB의 차단 사유와 수량을 보존하며, 그 외 없어졌던 매수는 0주로 갱신한다.
            buys.extend({**p, "quantity": 0} for p in previous
                        if p["ticker"] not in deferred and p["ticker"] not in tickers)
            with db.transaction(self.connection):
                self.save_plans(buys)
            # 조회만 하는 plan은 아직 매도 주문 건수가 DB에 없으므로 함께 검사한다.
            plans_to_check = [p for p in sells if p["ticker"] not in deferred] + buys
            blocked = self.gate(plans_to_check, account, duplicates) or bool(duplicates)
            if blocked or deferred == self.deferred_tickers:
                return buys, blocked
            # 새로 iNAV 보류된 매수가 예산을 차지했다면 남은 종목의 원래 목표 안에서 재계산한다.
            previous = buys

    def retry_ready(self):
        try:
            _check_window(self.settings, self.now(), self.day)
        except StopRun:
            return False
        return not os.path.lexists(self.stop_path)

    def before_retry(self, plan, status, quote):
        """정정은 기존 계획 잔량만 대상으로 하며, 최초 주문과 같은 안전 조건을 적용한다."""
        remaining = status.get("remaining_qty")
        if (not self.retry_ready() or status.get("ticker") != plan["ticker"]
                or status.get("side", plan["side"]) != plan["side"] or not integer(remaining, 1)
                or db.filled_quantity_for_plan(self.connection, plan["plan_id"]) + remaining > plan["quantity"]):
            return False
        policy = self.settings["execution"]
        recheck = policy["recheck_before_retry"]
        account = None
        if recheck:
            try:
                # 해당 종목의 실제 주문 가능 금액과 매도 가능 주 수를 다시 조회한다.
                account = self.account(ticker=plan["ticker"])
            except Exception:
                self.notifier.send("error", "정정 차단 RETRY_ACCOUNT_UNAVAILABLE")
                return False
        retry_plan = {**plan, "quantity": remaining}
        reasons = self.retry_order_reasons(retry_plan, quote, account)
        if not recheck:
            reasons = [r for r in reasons if r not in ("CASH_UNKNOWN", "SELLABLE_UNKNOWN")]
        if reasons:
            self.notifier.send("skip", f'{plan["ticker"]} 정정 차단 {", ".join(reasons)}')
        check_id = kpi.record_order_check(
            self.connection, retry_plan, self.now(), "revise", reasons, quote,
            cash=account["cash_available"] if account is not None else None,
            sellable=account["sellable"].get(plan["ticker"]) if account is not None else None,
            filled=db.filled_quantity_for_plan(self.connection, plan["plan_id"]), approved=plan["quantity"],
            stop_present="STOP_FILE" in reasons,
        )
        return check_id if not reasons and self.retry_ready() else False

    def retry_order_reasons(self, plan, quote, account):
        count, seen = db.daily_order_usage(self.connection, self.day, same_plan_id=plan["plan_id"])
        # 수동 재실행한 계획도 최초 거절을 포함한 당일 주문 횟수를 모두 센다. 같은 종목의 이번 계획 잔량만 허용한다.
        if self.resuming_failed_orders and plan["ticker"] in self.previous_tickers:
            seen.discard(plan["ticker"])
        return check_order(
            plan, quote=quote, execution_date=self.day, settings=self.settings, stop_path=self.stop_path,
            data_problems=self.market.get("data_problems"), daily_count=count, seen_tickers=seen,
            cash_available=account["cash_available"] if account is not None else None,
            sellable_quantity=account["sellable"].get(plan["ticker"]) if account is not None else None,
        )

    def may_revise(self):
        # 정정도 새 주문이므로 STOP과 하루 한도를 다시 본다. gate는 같은 종목을 중복으로 막아 여기에 쓸 수 없다.
        count, _ = db.daily_order_usage(self.connection, self.day)
        return self.retry_ready() and count < self.settings["max_daily_orders"]

    def may_reorder_ioc(self, ticker):
        count, _ = db.daily_order_usage(self.connection, self.day)
        # 기존에 통과한 다른 종목의 최초 주문에 필요한 건수를 확보하고 나머지 한도만 재주문에 사용한다.
        planned = self.connection.execute(
            "SELECT count(*) FROM order_plans WHERE run_id=? AND status='planned' AND quantity>0",
            (self.run_id,),
        ).fetchone()[0]
        return (self.retry_ready() and count + planned < self.settings["max_daily_orders"]
                and db.daily_new_order_count(self.connection, self.day, ticker) < DAILY_NEW_ORDERS_PER_TICKER)

    def submit(self, plan):
        if plan["quantity"] == 0 or plan["ticker"] in self.deferred_tickers:
            return
        # 실제 요청 바로 전에 시간·잔고·현재가·누적 주문 건수·STOP을 다시 확인한다.
        _check_window(self.settings, self.now(), self.day)
        account = self.account(ticker=plan["ticker"] if plan["side"] == "buy" else None)
        prior = self.rejected_reorders.get(plan["ticker"]) if self.can_resume_rejected(plan) else None
        book = None
        order_book = getattr(self.services, "order_book", None)
        if prior is None and callable(order_book):
            try:
                book = order_book(plan["ticker"])
            except Exception as error:
                book = {"error_code": type(error).__name__}
        if self.gate([plan], account, fresh=True):
            raise StopRun("ORDER_GATE_BLOCKED", "failed")
        if plan["ticker"] in self.deferred_tickers:
            return  # 전송 직전에 괴리율이 한도를 벗어난 종목만 보류한다.
        _check_window(self.settings, self.now(), self.day)
        if os.path.lexists(self.stop_path):
            with db.transaction(self.connection):
                db.set_gate_result(self.connection, plan["plan_id"], ["STOP_FILE"])
            raise StopRun("STOP_FILE", "failed")
        return self.send_order(plan, check_id=self.order_checks[plan["plan_id"]], book=book,
                               prior_order_id=None if prior is None else prior["order_id"])

    def submit_phase(self, plans):
        """매도와 매수 각 단계에서 최초 IOC 주문을 모두 처리한 뒤 잔량을 순차적으로 재주문한다."""
        policy = self.settings["execution"]
        if policy["order_type"] != "ioc_limit":
            for plan in plans:
                self.submit(plan)
            return
        interval = timedelta(seconds=policy.get("ioc_reorder_interval_sec", IOC_REORDER_INTERVAL_SEC))
        _, end = parse_order_window(self.settings["order_window"])
        deadline = datetime.combine(self.day, end, KST)
        pending = []
        for plan in plans:
            report = self.submit(plan)
            if report is not None and report.get("ioc_cancelled_qty"):
                pending.append((plan, report, self.now() + interval))

        # 다른 종목을 주문하는 동안 흐른 시간도 종목별 재주문 간격에 포함한다.
        for _ in range(policy.get("ioc_max_reorders", IOC_MAX_REORDERS)):
            if not pending:
                break
            next_round = []
            for plan, report, ready_at in pending:
                report = self.reorder_ioc(plan, report, ready_at, deadline)
                if report is not None and report.get("ioc_cancelled_qty"):
                    next_round.append((plan, report, self.now() + interval))
            pending = next_round

    def reorder_ioc(self, plan, report, ready_at, deadline):
        """앞 주문의 자동 취소가 확인된 잔량만 최초 지정가로 한 번 더 주문한다."""
        remaining = plan["quantity"] - db.filled_quantity_for_plan(self.connection, plan["plan_id"])
        if (remaining <= 0 or not integer(report.get("ioc_cancelled_qty"), 1)
                or report["ioc_cancelled_qty"] != remaining
                or not self.may_reorder_ioc(plan["ticker"]) or ready_at >= deadline):
            return
        wait = (ready_at - self.now()).total_seconds()
        if wait > 0:
            getattr(self.services, "sleep", time.sleep)(wait)
        if self.now() < ready_at or not self.may_reorder_ioc(plan["ticker"]):
            return
        retry = {**plan, "quantity": remaining}  # 최초 limit_price는 변경하지 않는다.
        try:
            account = self.account(ticker=plan["ticker"])
            quote = self.services.quote(plan["ticker"])
        except Exception:
            self.notifier.send("error", f'{plan["ticker"]} IOC 재주문 차단 RETRY_ACCOUNT_OR_QUOTE_UNAVAILABLE')
            return
        # 최초 지정가 안의 시세 변동은 검산된 계획의 미체결 잔량으로 처리한다.
        # 최신 시세의 iNAV·거래 가능 상태·주문 금액 및 현재 가용 자원은 다시 검사한다.
        reasons = self.retry_order_reasons(retry, quote, account)
        if not reasons:
            current, limit = money(quote["price"]), money(retry["limit_price"])
            outside_limit = current > limit if retry["side"] == "buy" else current < limit
            if outside_limit:
                # 지정가 밖으로 움직인 시세에서는 기존 목표 수량 검산도 적용한다.
                reasons.extend(self.target_quantity_reasons(
                    retry, account, {row["ticker"]: row["target_weight"] for row in self.targets}, quote,
                ))
        check_id = kpi.record_order_check(
            self.connection, retry, self.now(), "reorder", reasons, quote,
            cash=account["cash_available"], sellable=account["sellable"].get(plan["ticker"]),
            filled=plan["quantity"] - remaining, approved=plan["quantity"], stop_present="STOP_FILE" in reasons,
            cancelled_quantity=report["ioc_cancelled_qty"],
        )
        if reasons:
            self.notifier.send("skip", f'{plan["ticker"]} IOC 재주문 차단 {", ".join(reasons)}')
            return
        if not self.may_reorder_ioc(plan["ticker"]):
            return
        return self.send_order(plan, check_id=check_id, quantity=remaining)

    def send_order(self, plan, *, check_id, quantity=None, book=None, prior_order_id=None):
        request = plan if quantity is None else {**plan, "quantity": quantity}
        # API 호출을 트랜잭션에 넣지 않는다. 응답이 없어도 requested 기록이 먼저 살아 있어야 한다.
        with db.transaction(self.connection):
            if db.daily_new_order_count(self.connection, self.day, plan["ticker"]) >= DAILY_NEW_ORDERS_PER_TICKER:
                raise StopRun("DAILY_TICKER_LIMIT", "failed")
            if quantity is None:
                order_id = db.record_order_request(self.connection, plan["plan_id"], self.now())
            else:
                # 앞 주문 = 마지막 신규 주문 (모의 계좌는 그 뒤에 우리 취소 요청이 있다)
                prior_order_id = [o for o in db.orders_for_plan(self.connection, plan["plan_id"]) if o["kind"] != "cancel"][-1]["id"]
                order_id = db.record_ioc_reorder_request(self.connection, plan["plan_id"], self.now(), quantity)
        self.rejected_reorders.pop(plan["ticker"], None)  # 거절 후 재실행 허용은 이번 계획의 최초 신규 주문에만 사용한다.
        if not self.retry_ready():
            with db.transaction(self.connection):
                db.record_order_response(self.connection, order_id, "rejected", responded_at=self.now())
                db.finish_plan(self.connection, plan["plan_id"])
            raise StopRun("STOP_FILE" if os.path.lexists(self.stop_path) else "OUTSIDE_ORDER_WINDOW", "failed")
        reason = "initial"
        if quantity is not None:
            reason = "ioc_remainder"
        elif prior_order_id is not None:
            reason = "confirmed_rejection"
        kpi.record_dispatch(self.connection, order_id, check_id, self.now(), request["quantity"],
                            self.settings["execution"]["order_type"], reason, prior_order_id=prior_order_id, book=book)
        lost = False
        try:
            reply = self.services.place(dict(request))
            status, order_no = reply.get("status"), reply.get("order_no")
            lost = status == "unknown"  # 응답 없음. 예상 못 한 오류·Ctrl+C는 이어가지 않고 멈춘다
            if status not in ("accepted", "rejected") or (
                status == "accepted" and (not isinstance(order_no, str) or not order_no.strip())
            ):
                status, order_no = "unknown", None
        except (Exception, KeyboardInterrupt):
            status, order_no = "unknown", None
        with db.transaction(self.connection):
            db.record_order_response(self.connection, order_id, status, order_no=order_no,
                                     responded_at=None if status == "unknown" else self.now(),
                                     broker_rejected=status == "rejected")
            if status == "rejected":
                db.finish_plan(self.connection, plan["plan_id"])
        if lost:
            return self.resume_lost_order(plan, order_id, request["quantity"])
        if status != "accepted":
            # 자동 재전송하지 않는다. 접수 여부는 멈추기 전에 settle이 KIS에서 확인한다.
            raise StopRun("ORDER_UNKNOWN" if status == "unknown" else "ORDER_REJECTED", "failed")
        self.notifier.send("order", f'{plan["ticker"]} {plan["side"]} 요청 접수')
        # YAML 정책은 보존하고, 그 실행에서 필요한 재조회와 STOP 검사를 호출 가능한 값으로 연결한다.
        policy = {**self.settings["execution"],
                  "before_retry": lambda status, quote: self.before_retry(plan, status, quote),
                  "may_send_retry": self.retry_ready}
        report = self.services.track(self.connection, plan["plan_id"], order_id, order_no, dict(request),
                                     policy, self.may_revise)
        if not isinstance(report, Mapping) or type(report.get("complete")) is not bool:
            raise StopRun("FILL_REPORT_INVALID", "failed")
        rejected = report.get("ioc_rejected_qty", 0)
        if not integer(rejected) or rejected > request["quantity"]:
            raise StopRun("FILL_REPORT_INVALID", "failed")
        with db.transaction(self.connection):
            for fill in _rows(report["fills"]):
                db.record_fill(self.connection, order_id, order_no, fill)
            filled_quantity = db.filled_quantity_for_plan(self.connection, plan["plan_id"])
            if filled_quantity > plan["quantity"]:
                raise StopRun("FILL_QUANTITY_INVALID", "failed")
            if report["complete"]:
                if rejected:
                    db.mark_broker_rejected(self.connection, order_id)
                db.finish_plan(self.connection, plan["plan_id"])
        self.notifier.send("fill", f'{plan["ticker"]} 체결 {filled_quantity}주 확인')
        # 미확정 잔량이 살아 있으면 멈춘다. 취소 등으로 잔량 종료가 확정되면 다음 주문을 검사한다.
        if not report["complete"]:
            raise StopRun("ORDER_NOT_FULLY_FILLED", "failed")
        if rejected:
            raise StopRun("ORDER_REJECTED", "failed")
        if filled_quantity < plan["quantity"]:
            self.notifier.send("fill", f'{plan["ticker"]} 미체결 {plan["quantity"] - filled_quantity}주 종료 확인')
        return report

    def resume_lost_order(self, plan, order_id, quantity):
        """응답 없는 신규 주문의 접수·체결을 확정한다. 확정되고 잔고도 맞으면 남은 주문을 이어가도록 결과를 돌려준다."""
        settled = self.settle(cancel=True)
        if self.interrupted:
            raise KeyboardInterrupt
        if not settled:
            self.settle_failed = True
            raise StopRun("ORDER_UNKNOWN", "failed")
        order = next(o for o in db.orders_for_plan(self.connection, plan["plan_id"]) if o["id"] == order_id)
        if order["broker_rejected"]:
            raise StopRun("ORDER_REJECTED", "failed")
        try:
            differences = self.services.reconcile(self.before, self.account(snapshot=True),
                                                  db.fills_for_run(self.connection, self.run_id))
        except Exception:
            differences = None
        # 차이가 있으면 멈춘다. 기록과 알림은 execute의 마지막 대조가 한 번만 한다.
        if order["status"] != "accepted" or differences != []:
            raise StopRun("ORDER_UNKNOWN", "failed")
        filled = self.connection.execute(
            "SELECT coalesce(sum(quantity), 0) FROM fills WHERE order_id=?", (order_id,)).fetchone()[0]
        self.notifier.send("fill", f'{plan["ticker"]} 응답 없던 주문 확인: 체결 {filled}주, 미체결 {quantity - filled}주 종료')
        return {"complete": True, "ioc_cancelled_qty": quantity - filled}

    def reconcile(self, before):
        after = self.account(snapshot=True)
        differences = self.services.reconcile(before, after, db.fills_for_run(self.connection, self.run_id))
        if not isinstance(differences, list):
            raise StopRun("RECONCILIATION_INVALID", "failed")
        with db.transaction(self.connection):
            db.record_reconciliation(self.connection, self.run_id, self.now(), differences)
        if differences:
            self.notifier.send("mismatch", f"잔고 불일치 {len(differences)}건 확인 필요")
            raise StopRun("BALANCE_MISMATCH", "failed")

    def settle(self, *, cancel):
        """끝나지 않은 주문을 KIS에서 확인해 기록하고, cancel이면 남은 수량을 취소한다. 모두 끝났으면 True."""
        if not db.has_unresolved_orders(self.connection):
            return True
        policy = self.settings.get("execution") or {}
        try:
            self.services.settle(self.connection, cancel=cancel and policy.get("on_unfilled") != "keep")
        except (Exception, KeyboardInterrupt) as exc:
            self.interrupted |= isinstance(exc, KeyboardInterrupt)
            # 정리에 실패해도 원래 멈춘 사유를 남긴다. 미확정 기록은 그대로라 다음 실행이 막힌다.
            logging.warning("미완료 주문 정리 실패: %s", type(exc).__name__)
        if db.has_unresolved_orders(self.connection):
            return False
        self.notifier.send("order", "미완료 주문 정리 완료 (KIS에 남은 수량 없음)")
        return True

    def recover_previous(self, *, failure_status="skipped", announce_success=True):
        """새 주문을 계산하기 전에 이전 요청과 잔고 대조를 복원한다."""
        if not db.needs_order_recovery(self.connection):
            return
        recover = getattr(self.services, "recover", None)
        if not callable(recover):
            if not self.settle(cancel=True) or db.needs_order_recovery(self.connection):
                raise StopRun("UNRESOLVED_ORDERS", failure_status)
            return
        try:
            reason = recover(self.connection)
        except Exception:
            raise StopRun("UNRESOLVED_ORDERS", failure_status) from None
        if reason == "RECOVERY_BALANCE_MISMATCH":
            self.notifier.send("mismatch", "이전 실행 복원 잔고 불일치 확인 필요")
        if reason is not None or db.needs_order_recovery(self.connection):
            raise StopRun(reason or "UNRESOLVED_ORDERS", failure_status)
        if announce_success:
            self.notifier.send("order", "이전 주문·체결 복원 및 잔고 대조 완료")

    def execute(self, mode):
        if mode == "trade":
            # 새 trade는 재시작 복원의 엄격한 주문 식별 및 잔고 대조를 먼저 거친다.
            self.recover_previous()
            _check_window(self.settings, self.now(), self.day)
            if os.path.lexists(self.stop_path):
                raise StopRun("STOP_FILE")
            _check_policy(self.settings)
        elif mode == "settle":
            had_pending = db.has_unresolved_orders(self.connection)
            if not self.settle(cancel=True):
                raise StopRun("UNRESOLVED_ORDERS", "failed")
            self.recover_previous(failure_status="failed", announce_success=not had_pending)
            return
        elif not self.settle(cancel=False) or db.needs_order_recovery(self.connection):
            raise StopRun("UNRESOLVED_ORDERS")
        _, self.previous_tickers = db.daily_order_usage(self.connection, self.day)
        self.rejected_reorders = db.rejected_reorder_plans(self.connection, self.day)
        # 이전 주문 종료 및 잔고 대조가 확인된 경우에만 여기까지 도달한다.
        policy = self.settings.get("execution")
        self.resuming_failed_orders = bool(self.rejected_reorders) or (
            isinstance(policy, Mapping) and policy.get("order_type") == "ioc_limit"
            and db.last_order_run_was_unknown(self.connection, self.day)
        )
        self.market = self.services.refresh_prices(self.day, self.settings)
        if not isinstance(self.market, Mapping) or not isinstance(self.market.get("quotes"), Mapping):
            raise StopRun("MARKET_INPUT_INVALID")
        problems = self.market.get("data_problems")
        if not isinstance(problems, (list, tuple)) or problems:
            # 검증되지 않은 데이터로 전략/수량 계산에 진입하지 않는다. runs에 실패 사유를 남긴다.
            raise StopRun("DATA_INVALID")
        self.targets = _targets(self.services.target_weights(self.market, self.day, self.settings), self.day, self.settings)
        account_started = self.now()
        before = self.before = self.account(snapshot=True)
        account_observed = self.now()
        quotes = self.market["quotes"]
        kpi.record_observation(self.connection, self.run_id, "initial_account", account_started, account_observed, payload={
            "positions": {ticker: int(quantity) for ticker, quantity in before["positions"].items()},
            "sellable": {ticker: int(quantity) for ticker, quantity in before["sellable"].items()},
            "market_values": {ticker: float(value) for ticker, value in before["market_values"].items()},
            "cash_available": float(before["cash_available"]),
            "cash": before["cash"],
            "reference_prices": {ticker: kpi.number(quote.get("price")) if isinstance(quote, Mapping) else None
                                 for ticker, quote in quotes.items()},
        })
        plans, duplicates = _plans(self.services.order_plans(self.targets, self.market, before, self.settings))
        with db.transaction(self.connection):
            db.save_targets(self.connection, self.run_id, self.targets)
            self.save_plans(plans)
            planned_at = self.now()
            kpi.save_initial_plans(self.connection, plans, quotes, planned_at)
            self.connection.execute("UPDATE kpi_run_contexts SET policy=json_set(policy, '$.plan_saved_at', ?) WHERE run_id=?",
                                    (planned_at.isoformat(), self.run_id))
        if mode == "plan" or duplicates:
            blocked = self.gate(plans, before, duplicates)
            if mode == "plan" and not blocked and not duplicates and any(
                p["side"] == "buy" and p["ticker"] in self.deferred_tickers for p in plans
            ):
                buys, blocked = self.recalculate_buys(plans, before, plan_only=True)
                plans = [p for p in plans if p["side"] == "sell"] + buys
            count = self.connection.execute("SELECT count(*) FROM order_plans WHERE run_id=?", (self.run_id,)).fetchone()[0]
            self.notifier.send("plan", f"계획 {count}건 저장 (주문 전송 없음)")
            all_deferred = bool(self.deferred_tickers) and not any(
                p["quantity"] > 0 and p["ticker"] not in self.deferred_tickers for p in plans)
            if blocked or duplicates or all_deferred or os.path.lexists(self.stop_path):
                raise StopRun("PLAN_GATE_BLOCKED")
            return  # plan 모드에서는 place, track, reconcile을 호출하지 않는다.

        # 매수 현금은 매도 후 재계산하되, 거래정지·중복·한도 등 현재 알 수 있는 문제는 먼저 차단한다.
        if self.gate(plans, before, provisional_buys=True):
            raise StopRun("PLAN_GATE_BLOCKED")
        sells = [p for p in plans if p["side"] == "sell"]
        try:
            self.submit_phase(sells)
            # 매도가 끝난 실제 잔고·주문 가능 금액으로 매수 계획을 다시 받는다.
            updated = self.account(snapshot=True)
            buys, blocked = self.recalculate_buys(plans, updated)
            if blocked:
                raise StopRun("BUY_GATE_BLOCKED", "failed")
            self.submit_phase(buys)
        except BaseException as exc:
            # 어떤 이유로 멈추든 남은 주문부터 정리한다. 모두 확정됐으면 잔고를 대조한다.
            self.connection.rollback()
            if not self.settle_failed and self.settle(cancel=True):
                if isinstance(exc, StopRun):
                    self.reconcile(before)
                elif db.run_has_order_requests(self.connection, self.run_id):
                    try:
                        self.reconcile(before)
                    except Exception as error:
                        # 원래 실패 사유는 유지하고 다음 실행에서 잔고 대조를 복원한다.
                        logging.warning("중단된 실행의 잔고 대조 실패: %s", type(error).__name__)
            raise
        if self.deferred_tickers and not db.run_has_order_requests(self.connection, self.run_id):
            raise StopRun("PLAN_GATE_BLOCKED")  # 전송할 주문이 모두 보류되면 거래 성공으로 기록하지 않는다.
        self.reconcile(before)


def unresolved_alert(connection, reason, notifier):
    """미완료 계획의 DB 기록만 사용해 운영자가 추가로 확인할 항목을 표시한다."""
    lines = [reason]
    try:
        for plan in db.pending_order_plans(connection):
            filled = db.filled_quantity_for_plan(connection, plan["plan_id"])
            remaining = max(0, plan["quantity"] - filled)
            order_no = next((order["order_no"] for order in reversed(db.orders_for_plan(connection, plan["plan_id"]))
                             if order["kind"] in ("new", "revise") and order["status"] == "accepted"), None)
            reference = format_order_number(order_no, getattr(notifier, "environ", None))
            ticker = plan["ticker"] if valid_ticker(plan["ticker"]) else "종목코드 확인 필요"
            side = "매수" if plan["side"] == "buy" else "매도"
            lines.append(f"{ticker} {side} {plan['quantity']}주 중 {filled}주 체결 기록, "
                         f"{remaining}주 미확인. 주문번호 {reference} → HTS에서 확인·취소")
    except Exception as error:
        # DB 조회가 실패해도 기존 장애 사유와 이미 확인한 내용은 전달한다.
        logging.warning("미완료 주문 알림 조회 실패: %s", type(error).__name__)
        lines.append("미완료 주문 DB 조회 실패 → HTS에서 확인")
    return "\n".join(lines)


def run_rebalance(services, *, settings, db_path, lock_path, stop_path, env="paper", mode="plan",
                  confirm_live=False, execution_date=None, clock=kst_now, notifier=None, trigger=None) -> RunResult:
    if env not in KIS_ENV or mode not in ("plan", "trade", "settle"):
        raise ValueError("env 또는 mode가 잘못됐습니다")
    if env == "live" and mode != "plan" and not confirm_live:
        raise ValueError("실전 주문에는 --confirm-live가 필요합니다")
    if not isinstance(settings, Mapping):
        raise ValueError("운용 설정이 필요합니다")
    if settings.get("paper_only") and env == "live":
        raise ValueError("모의 전용 설정을 실전 환경에서 사용할 수 없습니다")
    notifier = Notifier(settings.get("notify")) if notifier is None else notifier
    started = _local_now(clock)
    day = started.date() if execution_date is None else _day(execution_date)
    run_id = uuid4().hex
    with execution_lock(lock_path) as acquired, closing(db.connect(db_path)) as connection:
        if not acquired:
            # 다른 프로세스가 잡은 잠금과는 별개인 locked 기록을 원자적으로 완료한다.
            with db.transaction(connection):
                db.start_run(connection, run_id, started)
                kpi.save_run_context(connection, run_id, day, env, mode, settings, trigger=trigger)
                db.finish_run(connection, run_id, "locked", started, "EXECUTION_LOCKED")
            if mode != "settle":
                notifier.send("skip", "EXECUTION_LOCKED")
            return RunResult(run_id, "locked", "EXECUTION_LOCKED")
        with db.transaction(connection):
            interrupted = db.fail_interrupted_runs(connection, run_id, started)
            db.start_run(connection, run_id, started)
            environment = "offline" if isinstance(services, OfflinePlan) else env
            kpi.save_run_context(connection, run_id, day, environment, mode, settings, trigger=trigger)
        status, reason = "ok", None
        run = _Run(connection, run_id, day, settings, services, notifier, stop_path, clock)
        try:
            if interrupted:
                notifier.send("error", f"INTERRUPTED_PREVIOUS_RUN 이전 실행 {interrupted}건 강제 종료 확인")
            # settle은 신규 주문 없이 이전 거래일의 기록과 잔량을 확인하는 작업이다.
            if mode != "settle" and not is_trading_day(day):
                raise StopRun("NON_TRADING_DAY")
            if mode == "settle":
                methods = ["settle"] if db.needs_order_recovery(connection) else []
            else:
                methods = ["refresh_prices", "target_weights", "account", "order_plans"]
                if mode == "trade":
                    methods += ["quote", "place", "track", "reconcile"]
                    if not callable(getattr(services, "recover", None)):
                        methods.append("settle")
            if mode != "plan" and methods:
                if getattr(services, "broker_env", None) != KIS_ENV[env]:
                    raise StopRun("BROKER_ENV_MISMATCH", "failed")
            if any(not callable(getattr(services, name, None)) for name in methods):
                raise StopRun("INTEGRATION_INCOMPLETE", "failed")
            run.execute(mode)
        except StopRun as exc:
            status, reason = exc.status, exc.reason
            if status == "skipped" and reason == "OUTSIDE_ORDER_WINDOW" and db.run_has_order_requests(connection, run_id):
                status = "failed"
        except KeyboardInterrupt:
            status, reason = "failed", "INTERRUPTED"
        except Exception as exc:
            # 외부 예외의 원문은 키·계좌번호가 섞일 수 있어 DB와 알림에 복사하지 않는다.
            status, reason = "failed", f"INTERNAL_ERROR:{type(exc).__name__}"
        try:
            connection.rollback()  # 트랜잭션 도중에 멈췄으면 되돌린다
            db.finish_run(connection, run_id, status, run.now(), reason)
        finally:  # DB에 쓸 수 없어도 알림은 보낸다
            if status != "ok":
                notifier.send("error" if status == "failed" else "skip",
                              unresolved_alert(connection, reason, notifier))
        return RunResult(run_id, status, reason)


class OfflinePlan:
    """검증용 JSON에서 이미 계산된 목표·주문 계획을 읽는 어댑터. 주문 기능은 없다."""

    def __init__(self, payload):
        self.payload = payload

    def refresh_prices(self, execution_date, settings):
        return {"quotes": self.payload["quotes"], "data_problems": self.payload.get("data_problems")}

    def target_weights(self, market, execution_date, settings):
        return self.payload["targets"]

    def account(self, tickers):
        return self.payload["account"]

    def order_plans(self, targets, market, account, settings, *, side=None):
        return [row for row in self.payload["plans"] if side is None or row["side"] == side]


def main(argv=None, *, services=None):
    parser = argparse.ArgumentParser(description="리밸런싱 계획 및 운영 흐름")
    parser.add_argument("--env", choices=KIS_ENV, default="paper")
    parser.add_argument("--mode", choices=("plan", "trade", "settle"), default="plan")
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--trigger", choices=("scheduled", "manual"), help="실행 출처 기록")
    parser.add_argument("--settings", type=Path, default=ROOT / "config" / "settings.yaml")
    parser.add_argument("--input", type=Path, help="계좌 접속 없는 계획 검증용 JSON")
    parser.add_argument("--db", type=Path, help="SQLite 저장 위치")
    args = parser.parse_args(argv)
    if args.env == "live" and args.mode != "plan" and not args.confirm_live:
        parser.error("실전 주문에는 --confirm-live가 필요합니다")
    if args.input and args.mode != "plan":
        parser.error("--input은 plan 모드에서만 사용할 수 있습니다")
    if args.input and services is not None:
        parser.error("--input과 실제 서비스 연결을 함께 사용하지 않습니다")
    try:
        settings = yaml.safe_load(args.settings.read_text(encoding="utf-8")) or {}
        if not isinstance(settings, Mapping):
            raise ValueError
        payload = json.loads(args.input.read_text(encoding="utf-8")) if args.input else None
        day = _day(payload["execution_date"]) if args.input else None
    except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError):
        parser.error("설정 또는 계획 입력 파일을 읽을 수 없습니다")
    if settings.get("paper_only") and args.env == "live":
        parser.error("모의 전용 설정을 실전 환경에서 사용할 수 없습니다")
    if args.mode == "trade" and (ROOT / "core_satellite" / "상태" / args.env / "운용상태.json").exists():
        # 이 전략은 목표에 없는 보유 종목을 모두 판다
        parser.error("코어-새틀라이트가 운용 중인 계좌에서는 실행할 수 없습니다")
    if args.input:
        services = OfflinePlan(payload)
        # 로컬 입력 검증은 모의/실전 운영 DB와 별도 파일을 사용하고 알림도 화면에만 남긴다.
        db_path = args.db or ROOT / "data" / "rebalance-offline.sqlite3"
        if db_path.resolve() in {(ROOT / "data" / f"operations-{env}.sqlite3").resolve() for env in KIS_ENV}:
            parser.error("검증용 입력은 실제 운용 DB에 기록할 수 없습니다")
        notifier = Notifier(settings.get("notify"), environ={})
    else:
        if services is None:
            from khuda_quant.kis.services import KisServices  # --input 검증에는 KIS·시세 모듈이 필요 없다
            try:
                if args.mode == "settle":
                    services = KisServices(KIS_ENV[args.env], settings, settle_only=True)
                else:
                    services = KisServices(KIS_ENV[args.env], settings)
            except ValueError as exc:
                parser.error(str(exc))
        db_path = args.db or ROOT / "data" / f"operations-{args.env}.sqlite3"
        notifier = Notifier(settings.get("notify"), incidents=kpi.incident_recorder(db_path, args.env))
    if "log" in notifier.events:  # 화면에만 남던 경고 로그도 알림으로 보낸다
        logging.getLogger().addHandler(LogAlerts(notifier))
    result = run_rebalance(services, settings=settings, db_path=db_path, lock_path=ROOT / "data" / "rebalance.lock",
                           stop_path=ROOT / "STOP", env=args.env, mode=args.mode, confirm_live=args.confirm_live,
                           execution_date=day, notifier=notifier, trigger=args.trigger)
    if "run_report" in notifier.events:  # 이 실행이 DB에 남긴 기록을 알림으로도 보낸다. 실패해도 실행 결과는 그대로다
        try:
            with closing(db.connect(db_path)) as connection:
                notifier.send("run_report", run_report(connection, result.run_id, f"{args.env} {args.mode}"))
        except Exception as error:
            logging.warning("실행 보고 실패: %s", type(error).__name__)
    print(f"run_id={result.run_id} status={result.status} reason={result.reason or '-'}")
    return 0 if result.status == "ok" or (args.mode == "settle" and result.status == "locked") else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # systemd의 종료 신호도 Ctrl+C처럼 정리하고 끝낸다
    raise SystemExit(main())
