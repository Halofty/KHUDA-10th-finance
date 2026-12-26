"""잔고 조회 응답(output1)을 {종목코드: 보유 수량}으로 바꾸는지 검증한다 (네트워크 호출 없음)."""

from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from khuda_quant.kis import kis_broker
from khuda_quant.kis.kis_broker import (parse_holdings, parse_market_open, parse_order, parse_orders,
                                       parse_positions, parse_quote)


def test_positions_keep_leading_zero_and_drop_sold_out():
    # KIS는 숫자도 문자열로 준다. 당일 전량 매도한 종목은 0주로 남는다
    holdings = pd.DataFrame({"pdno": ["005930", "069500"], "prdt_name": ["삼성전자", "KODEX 200"], "hldg_qty": ["3", "0"]})
    assert parse_positions(holdings) == {"005930": 3}


def test_empty_account_has_no_positions():
    assert parse_positions(pd.DataFrame()) == {}


def test_market_open_uses_exact_requested_date():
    rows = pd.DataFrame({"bass_dt": ["20261026", "20261027"], "opnd_yn": ["Y", "N"]})
    assert parse_market_open(rows, date(2026, 10, 26))
    assert not parse_market_open(rows, date(2026, 10, 27))
    with pytest.raises(ValueError):
        parse_market_open(rows, date(2026, 10, 28))


def test_holdings_include_sellable_quantity_and_value():
    rows = pd.DataFrame({"pdno": ["005930", "069500"], "hldg_qty": ["3", "0"], "ord_psbl_qty": ["2", "0"],
                         "evlu_amt": ["210000", "0"]})
    assert parse_holdings(rows) == {"005930": {"qty": 3, "sellable": 2, "value": 210000}}
    assert parse_holdings(pd.DataFrame()) == {}


@pytest.mark.parametrize("bad_value", ["", None, "NaN", "-1"])
def test_held_position_does_not_treat_missing_value_as_zero(bad_value):
    frame = pd.DataFrame({"pdno": ["005930"], "hldg_qty": ["3"], "ord_psbl_qty": ["2"],
                          "evlu_amt": [bad_value]})
    with pytest.raises(ValueError):
        parse_holdings(frame)


@pytest.mark.parametrize("blank", [{"evlu_amt": ""}, {"evlu_amt": "0"}, {"ord_psbl_qty": ""}, {"hldg_qty": ""}])
def test_blank_holdings_stop_instead_of_reading_zero(blank):
    row = {"pdno": "005930", "hldg_qty": "3", "ord_psbl_qty": "0", "evlu_amt": "210000"}
    assert parse_holdings(pd.DataFrame([row]))["005930"]["sellable"] == 0  # 공란이 아닌 0은 그대로 받는다
    with pytest.raises(ValueError, match="005930"):
        parse_holdings(pd.DataFrame([{**row, **blank}]))


@pytest.mark.parametrize("parse", [parse_holdings, parse_positions])
@pytest.mark.parametrize("quantities", [("8", "2"), ("-1",)])
def test_duplicate_or_negative_holdings_stop(parse, quantities):
    with pytest.raises(ValueError):
        parse(pd.DataFrame([{"pdno": "005930", "hldg_qty": q, "ord_psbl_qty": q, "evlu_amt": "70000"} for q in quantities]))


def test_order_response_keys_are_uppercase():
    output = pd.DataFrame([{"KRX_FWDG_ORD_ORGNO": "91252", "ODNO": "0000117057", "ORD_TMD": "150012"}])
    assert parse_order(output) == {"order_no": "0000117057", "org_no": "91252"}


def test_partial_fill_then_cancel_rows():
    # 10주 중 4주 체결, 잔량 6주 취소: 원주문 행과 취소 주문 행이 따로 나온다. 신규의 원주문번호는 0으로 채워져 온다
    rows = pd.DataFrame([
        {"odno": "0000117057", "ord_gno_brno": "91252", "orgn_odno": "0000000000", "pdno": "069500", "sll_buy_dvsn_cd": "02",
         "ord_qty": "10", "tot_ccld_qty": "4", "tot_ccld_amt": "140000.00", "rmn_qty": "0", "cncl_cfrm_qty": "6"},
        {"odno": "0000117060", "ord_gno_brno": "91252", "orgn_odno": "0000117057", "pdno": "069500",
         "sll_buy_dvsn_cd": "02", "ord_qty": "6", "tot_ccld_qty": "0", "tot_ccld_amt": "0", "rmn_qty": "0",
         "cncl_cfrm_qty": "6"},
    ])
    original, cancel = parse_orders(rows)
    assert original == {"order_no": "0000117057", "org_no": "91252", "orig_order_no": "", "ticker": "069500",
                        "side": "buy", "qty": 10, "filled_qty": 4, "filled_amt": 140000,
                        "remaining_qty": 0, "cancelled_qty": 6, "rejected_qty": 0}
    assert cancel["orig_order_no"] == "0000117057"


def test_find_orders_asks_for_the_given_day(monkeypatch):
    asked = []
    monkeypatch.setattr(kis_broker.client, "call", lambda fn, **kwargs: asked.append(kwargs) or (pd.DataFrame(), None))
    broker = object.__new__(kis_broker.KisBroker)  # 인증 없이 조회 인자만 본다
    broker.env, broker.trenv, broker._inquire_daily_ccld = "demo", SimpleNamespace(my_acct="", my_prod=""), None
    assert broker.find_orders("069500", "buy", "20261214") == []
    assert broker.find_orders("069500", "buy", day=date(2026, 12, 14)) == []
    assert broker.fills("0000000001", day=date(2026, 12, 14)) is None
    broker.find_orders("069500", "buy")
    assert [(a["inqr_strt_dt"], a["inqr_end_dt"]) for a in asked] == [
        ("20261214",) * 2, ("20261214",) * 2, ("20261214",) * 2, (kis_broker.today(),) * 2]


@pytest.mark.parametrize("env,order_type,code", [("demo", "ioc_limit", "00"), ("real", "ioc_limit", "11"), ("demo", "best_limit", "03")])
def test_paper_account_sends_ioc_limit_as_plain_limit_at_the_same_price(monkeypatch, env, order_type, code):
    sent = {}
    reply = pd.DataFrame({"ODNO": ["0000012345"], "KRX_FWDG_ORD_ORGNO": ["91252"]})
    monkeypatch.setattr(kis_broker.client, "call", lambda fn, **kwargs: sent.update(kwargs) or reply)
    broker = object.__new__(kis_broker.KisBroker)  # 인증 없이 주문 인자만 본다
    broker.env, broker.trenv, broker._order_cash = env, SimpleNamespace(my_acct="", my_prod=""), None
    price = 14505 if order_type == "ioc_limit" else 0
    assert broker.place("102970", "buy", 1, order_type, price) == {"order_no": "0000012345", "org_no": "91252"}
    assert (sent["ord_dvsn"], sent["ord_unpr"]) == (code, str(price))  # 모의는 IOC를 받지 않아 지정가(00)로, 단가는 그대로


def test_no_orders_today():
    assert parse_orders(pd.DataFrame()) == []


def test_order_lookup_keeps_recovery_identifiers_if_present():
    rows = pd.DataFrame([{
        "odno": "0000000002", "ord_gno_brno": "91252", "orgn_odno": "0000000001",
        "pdno": "069500", "sll_buy_dvsn_cd": "02", "ord_qty": "1", "tot_ccld_qty": "1",
        "tot_ccld_amt": "10000", "rmn_qty": "0", "cncl_cfrm_qty": "0",
        "ord_dt": "20261221", "ord_tmd": "150305", "rvse_cncl_dvsn_cd": "01",
    }])
    [row] = parse_orders(rows)
    assert (row["order_date"], row["order_time"], row["order_kind"]) == ("20261221", "150305", "revise")


def test_order_observation_preserves_missing_quantities(monkeypatch):
    rows = pd.DataFrame([{
        "odno": "0000000002", "ord_gno_brno": "91252", "orgn_odno": "0000000000",
        "pdno": "069500", "sll_buy_dvsn_cd": "02", "ord_qty": "1", "tot_ccld_qty": "1",
        "tot_ccld_amt": "10000", "rmn_qty": "", "cncl_cfrm_qty": "0", "ord_unpr": "10000",
        "ord_dt": "20261221", "ord_tmd": "150305",
    }])
    def call(fn, **kwargs):
        assert kwargs["sll_buy_dvsn_cd"] == "00" and kwargs["inqr_strt_dt"] == "20261221"
        return rows, pd.DataFrame()

    monkeypatch.setattr(kis_broker.client, "call", call)
    broker = object.__new__(kis_broker.KisBroker)
    broker.env, broker.trenv, broker._inquire_daily_ccld = "demo", SimpleNamespace(my_acct="", my_prod=""), None
    [order] = broker.order_observation(date(2026, 12, 21))
    assert order["remaining_qty"] is None and order["rejected_qty"] is None
    assert order["cancelled_qty"] == 0 and order["order_price"] == 10000 and "org_no" not in order


def _quote(prpr="35200", nav="35000.00", stop="N", stat="55"):
    etf = pd.DataFrame([{"stck_prpr": prpr, "nav": nav, "stck_llam": "24500", "stck_mxpr": "45500"}])
    stock = pd.DataFrame([{"temp_stop_yn": stop, "iscd_stat_cls_code": stat}])
    return parse_quote("069500", etf, stock, "2026-12-07")


def test_quote_shape_for_risk_gate():
    q = _quote()
    assert {k: q[k] for k in ("ticker", "date", "price", "lower_limit", "upper_limit", "halted")} == {
        "ticker": "069500", "date": "2026-12-07", "price": 35200,
        "lower_limit": 24500, "upper_limit": 45500, "halted": False}
    assert abs(q["nav_gap"] - 200 / 35000) < 1e-12  # 0.57%: 전략팀 기준 0.5% 밖


def test_quote_halted_by_temp_stop_or_status():
    assert _quote(stop="Y")["halted"] and _quote(stat="58")["halted"]


@pytest.mark.parametrize("blank", [{"stop": ""}, {"stat": ""}, {"stat": None}, {"stop": "", "stat": ""}])
def test_quote_with_blank_status_is_unknown_not_tradable(blank):
    assert _quote(**blank)["halted"] is None


@pytest.mark.parametrize("price, tick", [(1999, 1), (2000, 5), (4995, 5), (5000, 10), (19990, 10), (20000, 50), (49950, 50),
                                         (50000, 100), (199900, 100), (200000, 500), (499500, 500), (500000, 1000)])
def test_stock_tick_size_by_price_band(price, tick):
    assert kis_broker.tick_size(price, etf=False) == tick
    assert kis_broker.tick_size(price) == (5 if price >= 2000 else 1)  # ETF는 그대로


def test_stock_quote_has_no_nav_and_order_price_follows_stock_ticks():
    stock = pd.DataFrame([{"stck_prpr": "67200", "stck_mxpr": "87300", "stck_llam": "47100", "temp_stop_yn": "N",
                           "iscd_stat_cls_code": "55", "aspr_unit": "100"}])
    quote = kis_broker.parse_stock_quote("272210", stock, "2026-12-21")
    assert quote["etf"] is False and quote["tick"] == 100 and quote["halted"] is False
    assert "nav" not in quote and "nav_gap" not in quote  # risk_gate가 iNAV 검사를 건너뛰는 조건
    assert kis_broker.ioc_limit_price("buy", quote, "0.01") == 67800   # 67,872원 → 100원 단위 내림 (ETF 기준이면 67,870)
    assert kis_broker.ioc_limit_price("sell", quote, "0.01") == 66600  # 66,528원 → 100원 단위 올림


@pytest.mark.parametrize("fields, restricted", [
    ({}, False), ({"mrkt_warn_cls_code": "01"}, False), ({"mrkt_warn_cls_code": "02"}, True), ({"mrkt_warn_cls_code": "03"}, True),
    ({"mang_issu_cls_code": "Y"}, True), ({"sltr_yn": "Y"}, True), ({"iscd_stat_cls_code": "51"}, True)])
def test_stock_quote_marks_stocks_not_to_buy(fields, restricted):
    stock = pd.DataFrame([{"stck_prpr": "67200", "stck_mxpr": "87300", "stck_llam": "47100", "temp_stop_yn": "N",
                           "iscd_stat_cls_code": "55", "aspr_unit": "100", "stck_sdpr": "67100", **fields}])
    quote = kis_broker.parse_stock_quote("272210", stock, "2026-12-21")
    assert quote["restricted"] is restricted and quote["base_price"] == 67100


def test_quote_without_nav_has_no_gap():
    assert _quote(nav="")["nav_gap"] is None


def test_daily_order_list_reads_the_next_page_with_the_right_arguments(monkeypatch):
    # 실제 vendor 함수를 가짜 KIS 응답 두 페이지로 돌린다. 고치기 전에는 두 번째 페이지에서 ValueError
    import sys
    from khuda_quant.kis.client import VENDOR_DIR

    pages, sent = [("M", [{"odno": "1"}]), ("D", [{"odno": "2"}])], []

    def url_fetch(api_url, tr_id, tr_cont, params):
        sent.append(params)
        cont, rows = pages.pop(0)
        body = SimpleNamespace(output1=rows, output2={}, ctx_area_fk100="F", ctx_area_nk100="N")
        return SimpleNamespace(isOK=lambda: True, getBody=lambda: body, getHeader=lambda: SimpleNamespace(tr_cont=cont))

    monkeypatch.setitem(sys.modules, "kis_auth", SimpleNamespace(_url_fetch=url_fetch, smart_sleep=lambda: None))
    monkeypatch.syspath_prepend(str(VENDOR_DIR))
    monkeypatch.delitem(sys.modules, "inquire_daily_ccld", raising=False)
    import inquire_daily_ccld as module

    first = kis_broker._fix_ccld_next_page(module)
    assert kis_broker._fix_ccld_next_page(module) is first  # 두 번 감싸지 않음
    rows, _ = first(env_dv="demo", pd_dv="inner", cano="0", acnt_prdt_cd="01", inqr_strt_dt="20261222",
                    inqr_end_dt="20261222", sll_buy_dvsn_cd="00", ccld_dvsn="00", inqr_dvsn="00", inqr_dvsn_3="00")
    assert list(rows["odno"]) == ["1", "2"]
    assert [(p["CCLD_DVSN"], p["PDNO"], p["CTX_AREA_NK100"]) for p in sent] == [("00", "", ""), ("00", "", "N")]
