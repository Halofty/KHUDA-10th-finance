# 사전 점검: STOP 파일, 데이터 이상, 주문 건수·금액, 같은 종목 중복, 거래정지·상하한가

from datetime import date

import pytest

from khuda_quant.execution.risk_gate import check_order, nav_gap_reasons


@pytest.fixture
def case(tmp_path):
    return {
        "plan": {"ticker": "000001", "side": "buy", "quantity": 2, "limit_price": 10000},
        "quote": {"date": "2026-11-30", "price": 10000, "halted": False,
                  "lower_limit": 7000, "upper_limit": 13000},
        "execution_date": date(2026, 11, 30),
        "settings": {"max_order_krw": 20000, "max_daily_orders": 3},
        "stop_path": tmp_path / "STOP", "data_problems": [],
        "daily_count": 2, "seen_tickers": set(), "cash_available": 20000, "sellable_quantity": 2,
    }


def test_valid_order_at_exact_amount_boundary_passes(case):
    assert check_order(**case) == []


def test_stop_file_and_data_issues_are_all_reported(case):
    case["stop_path"].touch()
    case["data_problems"] = ["missing sessions"]
    assert {"STOP_FILE", "DATA_INVALID"} <= set(check_order(**case))


@pytest.mark.parametrize(("change", "reason"), [
    ({"data_problems": None}, "DATA_INVALID"),
    ({"daily_count": 3}, "DAILY_LIMIT"),
    ({"seen_tickers": {"000001"}}, "DUPLICATE_TICKER"),
    ({"cash_available": 19999}, "INSUFFICIENT_CASH"),
    ({"cash_available": None}, "CASH_UNKNOWN"),
    ({"quote": None}, "QUOTE_INVALID"),
    ({"settings": {}}, "ORDER_LIMIT_UNSET"),
    ({"settings": {}}, "DAILY_LIMIT_UNSET"),
])
def test_missing_or_unsafe_inputs_block_order(case, change, reason):
    case.update(change)
    assert reason in check_order(**case)


@pytest.mark.parametrize(("change", "reason"), [
    ({"date": "2026-11-27"}, "QUOTE_STALE"),
    ({"halted": True}, "TRADING_HALTED"),
    ({"halted": None}, "TRADABILITY_UNKNOWN"),
    ({"price": 7000}, "PRICE_LIMIT"),
    ({"price": 13000}, "PRICE_LIMIT"),
    ({"price": float("nan")}, "QUOTE_INVALID"),
    ({"upper_limit": None}, "QUOTE_INVALID"),
])
def test_stale_halted_and_limit_prices_are_blocked(case, change, reason):
    case["quote"].update(change)
    assert reason in check_order(**case)


@pytest.mark.parametrize("quantity", [0, -1, 1.5, True])
def test_no_zero_fractional_or_negative_order_request(case, quantity):
    case["plan"]["quantity"] = quantity
    assert "INVALID_ORDER" in check_order(**case)


def test_limit_order_price_and_conservative_amount_are_checked(case):
    # 현재가보다 지정가가 높으면 높은 가격으로 주문 금액을 검사한다.
    case["plan"]["limit_price"] = 11000
    assert {"ORDER_AMOUNT_LIMIT", "INSUFFICIENT_CASH"} <= set(check_order(**case))
    case["plan"]["limit_price"] = 14000
    assert "ORDER_PRICE_OUTSIDE_LIMITS" in check_order(**case)
    case["plan"]["limit_price"] = None
    case["settings"]["execution"] = {"order_type": "limit"}
    assert "LIMIT_PRICE_MISSING" in check_order(**case)


def test_sell_uses_sellable_quantity_instead_of_cash(case):
    case["plan"]["side"] = "sell"
    case["cash_available"] = 0
    assert check_order(**case) == []
    case["sellable_quantity"] = 1
    assert "INSUFFICIENT_POSITION" in check_order(**case)
    case["sellable_quantity"] = None
    assert "SELLABLE_UNKNOWN" in check_order(**case)


@pytest.mark.parametrize(("gap", "reason"), [
    ("0.005", None), ("-0.005", None), ("0.00501", "NAV_GAP_LIMIT"),
    ("-0.00501", "NAV_GAP_LIMIT"), (None, "NAV_GAP_UNKNOWN"), (float("nan"), "NAV_GAP_UNKNOWN"),
])
def test_nav_gap_boundaries_for_buy_and_sell(case, gap, reason):
    case["quote"]["nav_gap"] = gap
    case["settings"]["execution"] = {"order_type": "best_limit", "max_nav_gap": "0.005"}
    for side in ("buy", "sell"):
        case["plan"]["side"] = side
        assert check_order(**case) == ([reason] if reason else [])


def test_etf_gap_and_invalid_limit_are_blocked(case):
    case["settings"]["execution"] = {"order_type": "best_limit"}
    assert "NAV_GAP_UNKNOWN" in check_order(**case)
    case["quote"]["nav_gap"] = 0.001
    case["settings"]["execution"]["max_nav_gap"] = -0.1
    assert "NAV_LIMIT_INVALID" in check_order(**case)


@pytest.mark.parametrize(("price", "reason"), [
    (9949, "NAV_GAP_LIMIT"), (9950, None), (10050, None), (10051, "NAV_GAP_LIMIT"),
])
def test_nav_gap_uses_exact_price_difference_at_both_boundaries(price, reason):
    nav = 10000
    quote = {"price": price, "nav": nav, "nav_gap": price / nav - 1}
    assert nav_gap_reasons(quote, {"max_nav_gap": "0.005"}) == ([reason] if reason else [])


@pytest.mark.parametrize("nav", [None, 0, -1, "NaN", "Infinity"])
def test_invalid_raw_nav_cannot_be_overridden_by_a_valid_gap(nav):
    assert nav_gap_reasons({"price": 10000, "nav": nav, "nav_gap": 0},
                           {"max_nav_gap": "0.005"}) == ["NAV_GAP_UNKNOWN"]
