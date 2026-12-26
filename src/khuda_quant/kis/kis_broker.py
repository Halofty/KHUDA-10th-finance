# Broker의 KIS 구현 (auth·주문·잔고·체결을 따로 나누지 않음: vendor가 이미 API별로 나뉘어 있음)
# - 인자값은 open-trading-api의 chk_*.py 예시를 따른다
# - 잔고 inquire_balance, 주문 가능 금액 inquire_psbl_order, 주문 order_cash, 정정·취소 order_rvsecncl
# - 체결 조회 inquire_daily_ccld는 odno로 좁혀 한 페이지 안에서. 하루 전체 주문 조회(KPI)는 여러 페이지가 되므로
#   vendor의 다음 페이지 호출 인자 순서 오류를 _fix_ccld_next_page로 바로잡는다 (vendor 파일은 그대로)
#   주문번호가 없는 unknown 주문은 종목(PDNO)·매매구분으로 좁혀 당일 주문을 찾는다
#
# 구조
# - KisBroker(env): client.connect(env)로 인증한 뒤 vendor 함수를 import한다 (import 전에 yaml이 있어야 하므로)
# - 모든 vendor 호출은 client.call()로 한다 → 호출 간격 제한, 실패하면 KisError / 응답 없으면 KisUnknown
# - positions(): 잔고 조회(종목별) → {종목코드: 보유 수량}. 당일 전량 매도한 0주 행은 뺀다. 음수·중복 종목이면 ValueError
# - holdings(): 같은 조회에서 매도 가능 수량·평가금액까지 → {종목코드: {qty, sellable, value}} (kis/services.py가 쓴다)
#     보유 종목에 공란이 있거나 같은 종목이 두 줄이면 ValueError
# - cash_available(ticker): 매수 가능 조회 → 미수 없이 살 수 있는 금액(nrcvb_buy_amt, 원)
# - place(ticker, side, qty, order_type): 현금 주문 → {order_no, org_no}
#     order_type: best_limit(최유리지정가) | market(시장가)는 단가 "0", ioc_limit(IOC지정가)은 단가(price)를 넣는다
#     모의 계좌(demo)에서는 ioc_limit을 같은 단가의 지정가(00)로 보낸다. 잔량이 남으므로 호출자(fill_tracker)가 취소한다
#     취소한 잔량은 실전의 IOC 자동 취소처럼 같은 단가로 재주문된다 (jobs/rebalance.py)
#     KisUnknown이면 접수됐을 수 있음 → 호출자가 unknown으로 기록하고 find_orders로 확인 (재전송 금지)
# - fills(order_no): 당일 주문 한 건의 상태 → {주문·체결·잔량·취소·거부 수량, 체결 금액}. 아직 안 보이면 None
# - find_orders(ticker, side, day): 해당 거래일(date 또는 YYYYMMDD, 기본 당일)의 종목·매매구분 주문 전부 (정리 및 복원용)
# - quote(ticker): 주문 직전 시세 → {ticker, date, price, nav, nav_gap, lower_limit, upper_limit, halted}
#     ETF/ETN 현재가(etf_inquire_price)로 현재가·NAV(장중이면 iNAV)·상하한가, 주식 현재가(inquire_price)로 거래정지
#     halted: True(정지) | False(거래 가능) | None(응답이 공란이라 모름 → risk_gate가 막음)
#     nav_gap = 현재가 / NAV - 1. ±0.5% 넘으면 주문 안 함(전략팀 8-3)은 risk_gate가 판단
# - stock_quote(ticker): 일반 주식 시세 → {ticker, date, price, etf: False, lower_limit, upper_limit, halted, tick}
#     주식 현재가만 조회한다. iNAV가 없어 nav 항목이 없고, 주문 단가는 주식 호가 단위(tick_size)로 맞춘다
# - revise(order_no, org_no, order_type): 잔량 전부를 최유리지정가로 정정 (= 취소 후 재주문) → 정정 주문의 {order_no, org_no}
# - cancel(order_no, org_no): 잔량 전부 취소 → 취소 주문의 {order_no, org_no}
#     이미 다 체결됐으면 KIS가 거절(KisError) → 호출자가 fills로 다시 확인
# - 직접 확인: uv run --env-file .env python -m khuda_quant.kis.kis_broker demo [종목코드]
#     종목코드를 주면 1주 매수 → 체결 조회 → 잔량 정정 → 정정 주문 조회 → 잔량 취소 → 잔고까지 한 번에 (장중에만)
import logging
import sys
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from zoneinfo import ZoneInfo

import pandas as pd

from khuda_quant.kis import client

HALTED_STATUS = "58"  # 주식 현재가 iscd_stat_cls_code 58: 거래정지 (KIS 문서 기준). 정상 종목은 55·57로 온다 (12/19 모의에서 확인)
# 11: IOC지정가 = 단가를 정해 내고, 바로 체결되지 않은 잔량은 거래소가 취소한다 (정정·취소 요청이 필요 없음)
# ponytail: 코드 11은 KIS에서 아직 확인하지 못했다 (python-kis는 11, 실전 전용으로 표기). 12/21 장중 실전 1주로 확인
# 모의 계좌는 IOC지정가를 받지 않는 것으로 보고(KIS에서는 미확인) 같은 단가의 지정가(00)로 보낸다 → KisBroker.place
ORD_DVSN = {"best_limit": "03", "market": "01", "ioc_limit": "11"}
SIDE_CODE = {"sell": "01", "buy": "02"}  # 체결 조회의 매도매수구분
SIDE_NAME = {code: side for side, code in SIDE_CODE.items()}


def today() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d")


def parse_market_open(rows: pd.DataFrame, day: date) -> bool:
    """조회 일자와 KIS 개장일여부를 대조해 명확한 Y/N만 사용한다."""
    if not {"bass_dt", "opnd_yn"} <= set(rows.columns):
        raise ValueError("KIS 개장일 조회 결과의 필드가 없습니다")
    values = set(rows.loc[rows["bass_dt"].astype(str) == day.strftime("%Y%m%d"), "opnd_yn"])
    if values not in ({"Y"}, {"N"}):
        raise ValueError("KIS 개장일 조회 결과가 불명확합니다")
    return values == {"Y"}


def query_market_open(env: str, day: date) -> bool:
    """운용의 거래일 조건 확인을 위한 조회 전용 KIS 어댑터."""
    client.connect(env)
    from chk_holiday import chk_holiday

    rows = client.call(chk_holiday, bass_dt=day.strftime("%Y%m%d"), max_depth=0)
    return parse_market_open(rows, day)


def _halted(s):
    stop, status = s["temp_stop_yn"], str(s["iscd_stat_cls_code"])
    halted = stop == "Y" or status == HALTED_STATUS
    return halted if halted or (stop == "N" and status.isdigit()) else None


def _restricted(s) -> bool:
    # 새로 사지 않을 종목: 관리종목(51), 투자위험(52·시장경고 03), 투자경고(53·시장경고 02), 정리매매
    return (str(s.get("iscd_stat_cls_code")) in ("51", "52", "53") or s.get("mrkt_warn_cls_code") in ("02", "03")
            or s.get("mang_issu_cls_code") == "Y" or s.get("sltr_yn") == "Y")


def parse_quote(ticker: str, etf: pd.DataFrame, stock: pd.DataFrame, day: str) -> dict:
    e, s = etf.iloc[0], stock.iloc[0]
    price, nav = _num(e["stck_prpr"]), float(e["nav"] or 0)
    return {
        "ticker": ticker, "date": day, "price": price, "nav": nav,
        "nav_gap": price / nav - 1 if nav else None,  # NAV가 없으면 판단 불가 → None
        "lower_limit": _num(e["stck_llam"]), "upper_limit": _num(e["stck_mxpr"]),
        "halted": _halted(s),
    }


def parse_stock_quote(ticker: str, stock: pd.DataFrame, day: str) -> dict:
    # 일반 주식: 주식 현재가 응답만 쓴다. iNAV가 없으므로 nav·nav_gap을 넣지 않는다 (risk_gate가 iNAV 검사를 건너뛴다)
    # etf=False는 호가 단위 선택에 쓴다. tick은 KIS가 알려 준 현재가의 호가 단위(aspr_unit, 없으면 None)
    s = stock.iloc[0]
    return {
        "ticker": ticker, "date": day, "price": _num(s["stck_prpr"]), "etf": False,
        "lower_limit": _num(s["stck_llam"]), "upper_limit": _num(s["stck_mxpr"]),
        "halted": _halted(s), "tick": _optional_int(s.get("aspr_unit")),
        # base_price: 오늘의 기준가. 권리락·분할이면 전날 종가와 다르다 (코어-새틀라이트의 손절 확인용)
        "restricted": _restricted(s), "base_price": _optional_int(s.get("stck_sdpr")),
    }


def tick_size(price, *, etf: bool = True) -> int:
    # KRX 호가 단위. ETF: 2,000원 미만 1원, 이상 5원. 일반 주식은 가격대별 7단계 (2023-01-25 개편 기준)
    if etf:
        return 5 if price >= 2000 else 1
    return next((tick for below, tick in ((2000, 1), (5000, 5), (20000, 10), (50000, 50), (200000, 100), (500000, 500))
                 if price < below), 1000)


def ioc_limit_price(side: str, quote: dict, band) -> int:
    # IOC지정가의 주문 단가: 현재가에서 band만큼 불리한 쪽(매수는 위, 매도는 아래)까지만 체결을 허용한다
    # - 호가 단위에 맞춘다 (tick_size. 시세에 etf=False가 있으면 일반 주식 기준). 매수는 내림, 매도는 올림이라 band를 넘지 않는다
    # - 상·하한가 밖의 단가는 KIS가 거절하므로 그 안으로 넣는다
    band = Decimal(str(band))
    raw = Decimal(str(quote["price"])) * (1 + band if side == "buy" else 1 - band)
    tick = tick_size(raw, etf=quote.get("etf", True))
    price = int((raw / tick).to_integral_value(ROUND_FLOOR if side == "buy" else ROUND_CEILING) * tick)
    return max(int(quote["lower_limit"]), min(int(quote["upper_limit"]), price))


def parse_positions(holdings: pd.DataFrame) -> dict[str, int]:
    # 잔고 output1 → {종목코드: 보유 수량}. 계좌가 비어 있으면 열도 없는 빈 table
    if holdings.empty:
        return {}
    # 거래 시와 같은 수량 검사를 거친다. 일일 점검에는 평가금액과 매도 가능 수량이 필요 없다.
    qty = holdings.set_index("pdno")["hldg_qty"].map(
        lambda value: _required_nonnegative_int(value, "hldg_qty")
    )
    held = qty[qty > 0]
    if (qty < 0).any() or not held.index.is_unique:
        raise ValueError("잔고에 음수 수량이나 같은 종목이 두 줄 있습니다")
    return held.to_dict()


def parse_holdings(holdings: pd.DataFrame) -> dict[str, dict]:
    # ord_psbl_qty(주문 가능 수량)·evlu_amt(평가금액)는 KIS 문서 기준, 모의에서 확인 전
    result = {}
    for _, row in holdings.iterrows():
        ticker = row["pdno"]
        try:
            qty = _required_nonnegative_int(row["hldg_qty"], "hldg_qty")
            if qty == 0:
                continue
            sellable = _required_nonnegative_int(row["ord_psbl_qty"], "ord_psbl_qty")
            value = _required_nonnegative_int(row["evlu_amt"], "evlu_amt")
            if ticker in result:
                raise ValueError("같은 종목이 두 줄 있습니다")
            if sellable > qty or value <= 0:
                raise ValueError("매도 가능 수량 또는 평가금액이 유효하지 않습니다")
        except (KeyError, ValueError) as error:
            raise ValueError(f"{ticker}: 잔고 필드가 유효하지 않습니다 ({error})") from None
        result[ticker] = {"qty": qty, "sellable": sellable, "value": value}
    return result


def _required_nonnegative_int(value, field):
    # 보유 종목의 공란, 결측, 소수 수량은 실제 0원/0주와 다른 값이다.
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0 or number != number.to_integral_value():
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError(f"KIS 잔고 필드 {field}의 숫자값이 유효하지 않습니다") from None
    return int(number)


def parse_order(output: pd.DataFrame) -> dict:
    # 주문·취소 응답 output → 주문번호와 거래소 전송 조직번호(취소할 때 필요). 주문 API는 키가 대문자
    row = output.rename(columns=str.lower).iloc[0]
    return {"order_no": row["odno"], "org_no": row["krx_fwdg_ord_orgno"]}


def _num(value) -> int:
    return int(float(value or 0))  # KIS는 숫자를 "1234" 또는 "1234.00" 문자열로 준다


def _optional_int(value) -> int | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return int(number) if number.is_finite() and number == number.to_integral_value() else None


def parse_orders(rows: pd.DataFrame, *, preserve_missing=False) -> list[dict]:
    # 일별 주문체결 output1 → 주문별 상태. 정정·취소 주문은 원주문과 별도 행으로 나온다(orig_order_no가 채워짐)
    # 신규 주문의 원주문번호는 빈 값이 아니라 "0000000000"으로 온다 (12/19 모의에서 확인) → ""로 맞춘다
    if rows.empty:
        return []
    orders = []
    for _, r in rows.iterrows():
        order = {
            "order_no": r["odno"], "org_no": r["ord_gno_brno"],
            "orig_order_no": r["orgn_odno"] if r["orgn_odno"].strip("0") else "",
            "ticker": r["pdno"], "side": SIDE_NAME[r["sll_buy_dvsn_cd"]],
        }
        for key, field in (("qty", "ord_qty"), ("filled_qty", "tot_ccld_qty"), ("filled_amt", "tot_ccld_amt"),
                           ("remaining_qty", "rmn_qty"), ("cancelled_qty", "cncl_cfrm_qty")):
            order[key] = _optional_int(r.get(field)) if preserve_missing else _num(r[field])
        rejected = r.get("rjct_qty")
        order["rejected_qty"] = _optional_int(rejected) if preserve_missing else _num(rejected) if pd.notna(rejected) else 0
        if preserve_missing:
            order["order_price"] = _optional_int(r.get("ord_unpr"))
        # 복원할 때만 필요한 식별 필드다. 증권사 응답에 명시된 값만 보존한다.
        for field, key in (("ord_dt", "order_date"), ("ord_tmd", "order_time")):
            if field in r and pd.notna(r[field]):
                order[key] = str(r[field])
        kind = {"01": "revise", "02": "cancel"}.get(r.get("rvse_cncl_dvsn_cd"))
        if kind is not None:
            order["order_kind"] = kind
        orders.append(order)
    return orders


def _fetch_order_book(ticker):
    import kis_auth as ka  # KisBroker가 초기화한 vendor 연결과 호출 제한을 사용한다.

    response = ka._url_fetch("/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
                             "FHKST01010200", "", {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": ticker})
    return response.getBody().output1 if response.isOK() else {}


def _fix_ccld_next_page(module):
    """vendor inquire_daily_ccld는 다음 페이지를 부를 때 pdno를 sll_buy_dvsn_cd 바로 뒤에 넘긴다(원래 자리는 inqr_dvsn_3 뒤).
    그래서 하루 주문이 한 페이지를 넘으면 ValueError(ccld_dvsn is required)가 난다 (12/22 15:18·15:40 KPI 조회).
    재귀 호출이 찾는 모듈 이름만 순서를 바로잡는 함수로 바꾸고, 첫 페이지 함수를 돌려준다."""
    first = getattr(module.inquire_daily_ccld, "first_page", module.inquire_daily_ccld)

    def next_page(*args):
        return first(*args[:7], *args[8:11], args[7], *args[11:])

    next_page.first_page = first  # KisBroker를 여러 번 만들어도 한 번만 감싼다
    module.inquire_daily_ccld = next_page
    return first


class KisBroker:
    def __init__(self, env: str):
        self.env = env
        self.trenv = client.connect(env)
        # vendor (connect가 sys.path에 넣음)
        from inquire_balance import inquire_balance
        from etf_inquire_price import inquire_price as etf_inquire_price
        import inquire_daily_ccld as daily_ccld
        from inquire_price import inquire_price
        from inquire_psbl_order import inquire_psbl_order
        from order_cash import order_cash
        from order_rvsecncl import order_rvsecncl

        self._inquire_balance = inquire_balance
        self._inquire_daily_ccld = _fix_ccld_next_page(daily_ccld)
        self._etf_inquire_price = etf_inquire_price
        self._inquire_price = inquire_price
        self._inquire_psbl_order = inquire_psbl_order
        self._order_cash = order_cash
        self._order_rvsecncl = order_rvsecncl

    def _account(self) -> dict:
        return {"env_dv": self.env, "cano": self.trenv.my_acct, "acnt_prdt_cd": self.trenv.my_prod}

    def _balance_response(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        return client.call(
            self._inquire_balance, **self._account(),
            afhr_flpr_yn="N", inqr_dvsn="02", unpr_dvsn="01",  # 02: 종목별
            fund_sttl_icld_yn="N", fncg_amt_auto_rdpt_yn="N", prcs_dvsn="00",  # 00: 전일매매 포함
        )

    def _balance(self) -> pd.DataFrame:
        return self._balance_response()[0]

    def positions(self) -> dict[str, int]:
        return parse_positions(self._balance())

    def holdings(self) -> dict[str, dict]:
        return parse_holdings(self._balance())

    @staticmethod
    def _cash_observation(totals):
        summary = totals.iloc[0] if not totals.empty else {}
        return {field: _optional_int(summary.get(field)) for field in ("dnca_tot_amt", "prvs_rcdl_excc_amt")}

    def holdings_observation(self):
        holdings, totals = self._balance_response()
        return parse_holdings(holdings), self._cash_observation(totals)

    def position_observation(self) -> dict:
        holdings, totals = self._balance_response()
        return {"positions": parse_positions(holdings), "cash": self._cash_observation(totals)}

    def cash_available(self, ticker: str) -> int:
        # vendor 설명: 가능 금액·수량은 시장가(01)로 조회해야 증거금율이 반영, 시장가는 단가 "0"
        result = client.call(
            self._inquire_psbl_order, **self._account(),
            pdno=ticker, ord_unpr="0", ord_dvsn="01", cma_evlu_amt_icld_yn="N", ovrs_icld_yn="N",
        )
        return int(result.loc[0, "nrcvb_buy_amt"])

    def quote(self, ticker: str) -> dict:
        stock = client.call(self._inquire_price, env_dv=self.env, fid_cond_mrkt_div_code="J", fid_input_iscd=ticker)
        etf = client.call(self._etf_inquire_price, fid_cond_mrkt_div_code="J", fid_input_iscd=ticker)  # J: KRX
        received = datetime.now(ZoneInfo("Asia/Seoul"))
        return {**parse_quote(ticker, etf, stock, received.date().isoformat()), "quote_received_at": received.isoformat()}

    def stock_quote(self, ticker: str) -> dict:
        # 일반 주식 시세. ETF 현재가 조회는 부르지 않는다
        stock = client.call(self._inquire_price, env_dv=self.env, fid_cond_mrkt_div_code="J", fid_input_iscd=ticker)
        received = datetime.now(ZoneInfo("Asia/Seoul"))
        quote = {**parse_stock_quote(ticker, stock, received.date().isoformat()), "quote_received_at": received.isoformat()}
        if quote["tick"] not in (None, tick_size(quote["price"], etf=False)):  # 호가 단위 표가 KIS와 다르면 주문이 거절된다
            logging.warning("호가 단위 불일치 %s: KIS %s, 표 %s", ticker, quote["tick"], tick_size(quote["price"], etf=False))
        return quote

    def order_book(self, ticker: str) -> dict:
        book = client.call(_fetch_order_book, ticker=ticker)
        received = datetime.now(ZoneInfo("Asia/Seoul"))
        hour = str(book.get("aspr_acpt_hour", ""))
        return {"bid": _optional_int(book.get("bidp1")), "ask": _optional_int(book.get("askp1")),
                "exchange_time": hour if len(hour) == 6 and hour.isdecimal() else None,
                "received_at": received.isoformat()}

    def place(self, ticker: str, side: str, qty: int, order_type: str = "best_limit", price: int = 0) -> dict:
        if qty <= 0:
            raise ValueError(f"주문 수량은 1 이상: {qty}")
        # 단가는 ioc_limit에만 넣는다. 최유리지정가·시장가는 KIS가 정하므로 0
        if (order_type == "ioc_limit") != (price > 0) or price != int(price):
            raise ValueError(f"주문 단가는 ioc_limit일 때만 양의 정수: {order_type} {price}")
        # 모의 계좌: IOC지정가 대신 같은 단가의 지정가. 거래소가 잔량을 취소해 주지 않아 fill_tracker가 fill_wait_sec 뒤 취소한다
        ord_dvsn = "00" if self.env == "demo" and order_type == "ioc_limit" else ORD_DVSN[order_type]
        output = client.call(
            self._order_cash, **self._account(), ord_dv=side, pdno=ticker,
            ord_dvsn=ord_dvsn, ord_qty=str(qty), ord_unpr=str(int(price)), excg_id_dvsn_cd="KRX",
            sll_type="01" if side == "sell" else "",  # 01: 일반매도
        )
        return parse_order(output)

    def _orders(self, day: date | str | None = None, *, preserve_missing=False, **narrow) -> list[dict]:
        query_day = day.strftime("%Y%m%d") if isinstance(day, date) else day or today()
        rows, _ = client.call(
            self._inquire_daily_ccld, **self._account(), pd_dv="inner",
            inqr_strt_dt=query_day, inqr_end_dt=query_day,
            ccld_dvsn="00", inqr_dvsn="00", inqr_dvsn_3="00", **narrow,  # 전체·역순·전체
        )
        return parse_orders(rows, preserve_missing=preserve_missing)

    def fills(self, order_no: str, *, day: date | str | None = None) -> dict | None:
        found = [o for o in self._orders(day, sll_buy_dvsn_cd="00", odno=order_no) if o["order_no"] == order_no]
        return found[0] if found else None

    def find_orders(self, ticker: str, side: str, day: date | str | None = None) -> list[dict]:
        return self._orders(day, sll_buy_dvsn_cd=SIDE_CODE[side], pdno=ticker)

    def order_observation(self, day: date) -> list[dict]:
        rows = self._orders(day, preserve_missing=True, sll_buy_dvsn_cd="00")
        return [{key: value for key, value in row.items() if key != "org_no"} for row in rows]

    def _revise_or_cancel(self, order_no: str, org_no: str, code: str, ord_dvsn: str) -> dict:
        output = client.call(
            self._order_rvsecncl, **self._account(), krx_fwdg_ord_orgno=org_no, orgn_odno=order_no,
            ord_dvsn=ord_dvsn, rvse_cncl_dvsn_cd=code, ord_qty="0", ord_unpr="0",
            qty_all_ord_yn="Y", excg_id_dvsn_cd="KRX",  # 잔량 전부
        )
        return parse_order(output)

    def revise(self, order_no: str, org_no: str, order_type: str = "best_limit") -> dict:
        # 잔량 전부를 그 시점의 최유리지정가로 다시 냄 = 취소 후 재주문. 새 주문번호가 생긴다
        return self._revise_or_cancel(order_no, org_no, "01", ORD_DVSN[order_type])

    def cancel(self, order_no: str, org_no: str) -> dict:
        return self._revise_or_cancel(order_no, org_no, "02", "00")


def demo_round_trip(broker: KisBroker, ticker: str, order_type: str) -> None:
    # 1주 매수 → 체결 조회 → 잔량 정정 → 정정 주문 조회 → 잔량 취소 → 잔고. 응답 필드 확인용이라 원본도 출력
    print("시세:", quote := broker.quote(ticker))
    print("주문 전 보유:", broker.positions())
    price = ioc_limit_price("buy", quote, "0.01") if order_type == "ioc_limit" else 0  # 모의에서는 이 단가의 지정가로 나간다
    order = broker.place(ticker, "buy", 1, order_type, price)
    print("주문:", order)
    time.sleep(3)
    print("체결 조회:", status := broker.fills(order["order_no"]))
    if status and status["remaining_qty"] > 0 and order_type == "ioc_limit":  # 정정 없이 잔량만 취소한다
        print("취소:", broker.cancel(order["order_no"], order["org_no"]))
        time.sleep(3)
        print("취소 후 조회:", broker.fills(order["order_no"]))
    elif status and status["remaining_qty"] > 0:
        revised = broker.revise(order["order_no"], order["org_no"], order_type)
        print("정정:", revised)
        time.sleep(3)
        print("정정 후 원주문:", broker.fills(order["order_no"]))
        print("정정 주문:", status := broker.fills(revised["order_no"]))
        if status and status["remaining_qty"] > 0:
            print("취소:", broker.cancel(revised["order_no"], revised["org_no"]))
            time.sleep(3)
            print("취소 후 조회:", broker.fills(revised["order_no"]))
    print("당일 같은 종목 매수 주문:", broker.find_orders(ticker, "buy"))
    print("주문 후 보유:", broker.positions())


if __name__ == "__main__":
    env = sys.argv[1] if len(sys.argv) > 1 else "demo"
    broker = KisBroker(env)
    print(f"계좌 {client.mask(broker.trenv.my_acct)}-{broker.trenv.my_prod} ({env})")
    if len(sys.argv) > 2:
        if env != "demo":
            sys.exit("주문 확인은 모의 계좌(demo)에서만")
        demo_round_trip(broker, sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "best_limit")
        sys.exit()
    print("보유:", broker.holdings())
    print("매수 가능 금액(005930 기준):", broker.cash_available("005930"))
    print("시세(069500):", broker.quote("069500"))
    print("주식 시세(005930):", broker.stock_quote("005930"))  # tick이 None이거나 호가 단위 불일치 경고가 나면 표를 고친다
    # 호출 간격 확인: 잔고 조회 5번을 연달아 —> 초당 호출 초과가 나면 경고 로그
    start = time.monotonic()
    for _ in range(5):
        broker.positions()
    print(f"잔고 조회 5회: {time.monotonic() - start:.2f}초")
