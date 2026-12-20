# 주문 전 사전 점검 → 사유 목록 반환 (order_plans.gate_result에 기록)
# - 긴급 정지 파일(STOP), 데이터 이상, 1일 주문 건수, 1회 주문 금액, 같은 종목 중복
# - 거래 가능 여부: 거래정지, 상·하한가, ETF iNAV 괴리가 허용 범위를 벗어난 주문은 차단
# 외부 호출 없이 계획 1건과 이미 조회한 시세·잔고·설정을 비교한다.
# 반환 목록이 비어 있을 때만 통과하며, 이유 코드는 SQLite에 그대로 남길 수 있다.

from collections.abc import Collection, Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from numbers import Integral
import os
import re
from pathlib import Path


def money(value) -> Decimal:
    """금액 비교에서 부동소수점 반올림 오차를 줄이고 NaN·무한대를 거부한다."""
    if isinstance(value, bool):
        raise ValueError("숫자 대신 bool을 사용할 수 없습니다")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("유효한 금액이 아닙니다") from None
    if not amount.is_finite():
        raise ValueError("유한한 금액이 아닙니다")
    return amount


def integer(value, minimum=0) -> bool:
    return isinstance(value, Integral) and not isinstance(value, bool) and value >= minimum


def valid_ticker(ticker) -> bool:
    return isinstance(ticker, str) and re.fullmatch(r"[A-Z0-9]{6}", ticker) is not None


def estimated_amount(plan: Mapping, quote: Mapping) -> Decimal:
    """현재가·지정가 중 높은 가격으로 주문 원금을 보수적으로 검사한다."""
    price = money(quote.get("price"))
    limit = plan.get("limit_price")
    if limit is not None:
        price = max(price, money(limit))
    return price * int(plan["quantity"])


def nav_gap_reasons(quote: Mapping, policy: Mapping, *, required=False) -> list[str]:
    """ETF의 현재가/iNAV 괴리율을 같은 기준으로 최초 주문과 정정 전에 검사한다."""
    if not (required or "nav_gap" in quote or "nav" in quote or "max_nav_gap" in policy
            or policy.get("order_type") == "best_limit"):
        return []  # iNAV가 없는 일반 주식/기존 오프라인 지정가 계획
    try:
        limit = money(policy.get("max_nav_gap", "0.005"))
        if not 0 <= limit <= 1:
            raise ValueError
    except ValueError:
        return ["NAV_LIMIT_INVALID"]
    try:
        if "nav" in quote:
            # 원자료에서 가격 차이와 허용 금액을 Decimal로 비교한다. 나눗셈 오차를 피한다.
            price, nav = money(quote.get("price")), money(quote["nav"])
            if price <= 0 or nav <= 0:
                raise ValueError
            return ["NAV_GAP_LIMIT"] if abs(price - nav) > nav * limit else []
        # 기존 어댑터는 괴리율만 전달할 수 있다.
        gap = money(quote.get("nav_gap"))
        if gap <= -1:
            raise ValueError
    except ValueError:
        return ["NAV_GAP_UNKNOWN"]
    return ["NAV_GAP_LIMIT"] if abs(gap) > limit else []


def check_order(
    plan: Mapping, *, quote: Mapping | None, execution_date: date,
    settings: Mapping, stop_path: str | Path, data_problems: Collection[str] | None,
    daily_count: int, seen_tickers: Collection[str], cash_available=None,
    sellable_quantity=None,
) -> list[str]:
    """입력 주문이 위반한 모든 조건의 이유 코드를 반환한다 (빈 목록이면 통과)."""
    reasons = []
    # 비어 있는 STOP 파일이나 깨진 심볼릭 링크도 긴급 정지로 간주한다.
    if os.path.lexists(stop_path):
        reasons.append("STOP_FILE")
    # 검증 결과를 받지 못했거나 문제가 있으면 안전하다고 가정하지 않는다.
    if not isinstance(data_problems, (list, tuple)) or data_problems:
        reasons.append("DATA_INVALID")

    ticker, side, quantity = plan.get("ticker"), plan.get("side"), plan.get("quantity")
    valid_order = valid_ticker(ticker) and side in ("buy", "sell") and integer(quantity, 1)
    if not valid_order:
        reasons.append("INVALID_ORDER")
    policy = settings.get("execution")
    policy = policy if isinstance(policy, Mapping) else {}
    if policy.get("order_type") in ("limit", "ioc_limit") and plan.get("limit_price") is None:
        reasons.append("LIMIT_PRICE_MISSING")
    if valid_ticker(ticker) and ticker in seen_tickers:
        reasons.append("DUPLICATE_TICKER")

    # 이미 요청한 건수(접수가 불명확한 요청도 포함)를 기준으로 검사한다.
    max_daily = settings.get("max_daily_orders")
    if not integer(max_daily) or not integer(daily_count):
        reasons.append("DAILY_LIMIT_UNSET")
    elif daily_count >= max_daily:
        reasons.append("DAILY_LIMIT")
    try:
        max_amount = money(settings.get("max_order_krw"))
        if max_amount < 0:
            raise ValueError
    except ValueError:
        max_amount = None
        reasons.append("ORDER_LIMIT_UNSET")

    # 거래 가능 정보는 주문 날짜의 최신 자료여야 하며, 거래 정지 여부도 명시해야 한다.
    usable_quote = isinstance(quote, Mapping)
    if usable_quote:
        if quote.get("ticker", ticker) != ticker or str(quote.get("date")) != execution_date.isoformat():
            reasons.append("QUOTE_STALE")
        if quote.get("halted") is True:
            reasons.append("TRADING_HALTED")
        elif quote.get("halted") is not False:
            reasons.append("TRADABILITY_UNKNOWN")
        # 정정 주문과 동일한 기준을 적용한다. 매도 적용 범위가 확정되기 전에는 양쪽을 검사한다.
        reasons.extend(nav_gap_reasons(quote, policy))
        try:
            current, lower, upper = (money(quote.get(key)) for key in ("price", "lower_limit", "upper_limit"))
            if not 0 < lower < upper or current <= 0:
                raise ValueError
            if not lower < current < upper:
                reasons.append("PRICE_LIMIT")
            if plan.get("limit_price") is not None:
                limit = money(plan["limit_price"])
                if not lower <= limit <= upper:
                    reasons.append("ORDER_PRICE_OUTSIDE_LIMITS")
        except ValueError:
            usable_quote = False
    if not usable_quote:
        reasons.append("QUOTE_INVALID")

    if valid_order and usable_quote:
        amount = estimated_amount(plan, quote)
        if max_amount is not None and amount > max_amount:
            reasons.append("ORDER_AMOUNT_LIMIT")
        if side == "buy":
            try:
                # 한도 검사와 별개로 실제 주문에 사용할 수 있는 예수금도 확인한다.
                if amount > money(cash_available):
                    reasons.append("INSUFFICIENT_CASH")
            except ValueError:
                reasons.append("CASH_UNKNOWN")
    if valid_order and side == "sell":
        if not integer(sellable_quantity):
            reasons.append("SELLABLE_UNKNOWN")
        elif quantity > sellable_quantity:
            reasons.append("INSUFFICIENT_POSITION")
    return reasons
