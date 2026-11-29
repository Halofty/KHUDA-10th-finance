"""잔고 조회 응답(output1)을 {종목코드: 보유 수량}으로 바꾸는지 검증한다 (네트워크 호출 없음)."""

import pandas as pd

from khuda_quant.kis.kis_broker import parse_order, parse_orders, parse_positions


def test_positions_keep_leading_zero_and_drop_sold_out():
    # KIS는 숫자도 문자열로 준다. 당일 전량 매도한 종목은 0주로 남는다
    holdings = pd.DataFrame({"pdno": ["005930", "069500"], "prdt_name": ["삼성전자", "KODEX 200"], "hldg_qty": ["3", "0"]})
    assert parse_positions(holdings) == {"005930": 3}


def test_empty_account_has_no_positions():
    assert parse_positions(pd.DataFrame()) == {}


def test_order_response_keys_are_uppercase():
    output = pd.DataFrame([{"KRX_FWDG_ORD_ORGNO": "91252", "ODNO": "0000117057", "ORD_TMD": "150012"}])
    assert parse_order(output) == {"order_no": "0000117057", "org_no": "91252"}


def test_partial_fill_then_cancel_rows():
    # 10주 중 4주 체결, 잔량 6주 취소: 원주문 행과 취소 주문 행이 따로 나온다
    rows = pd.DataFrame([
        {"odno": "0000117057", "ord_gno_brno": "91252", "orgn_odno": "", "pdno": "069500", "sll_buy_dvsn_cd": "02",
         "ord_qty": "10", "tot_ccld_qty": "4", "tot_ccld_amt": "140000.00", "rmn_qty": "0", "cnc_cfrm_qty": "6"},
        {"odno": "0000117060", "ord_gno_brno": "91252", "orgn_odno": "0000117057", "pdno": "069500",
         "sll_buy_dvsn_cd": "02", "ord_qty": "6", "tot_ccld_qty": "0", "tot_ccld_amt": "0", "rmn_qty": "0",
         "cnc_cfrm_qty": "6"},
    ])
    original, cancel = parse_orders(rows)
    assert original == {"order_no": "0000117057", "org_no": "91252", "orig_order_no": "", "ticker": "069500",
                        "side": "buy", "qty": 10, "filled_qty": 4, "filled_amt": 140000,
                        "remaining_qty": 0, "cancelled_qty": 6}
    assert cancel["orig_order_no"] == "0000117057"


def test_no_orders_today():
    assert parse_orders(pd.DataFrame()) == []
