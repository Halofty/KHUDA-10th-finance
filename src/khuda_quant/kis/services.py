# 연결 어댑터 — jobs/rebalance.py의 Services 약속에 맞춰 시세·전략·주문 계획·KIS·체결·대조 모듈을 잇는다
# 계산이나 판단은 하지 않고, 각 모듈을 부른 뒤 rebalance가 기대하는 형식으로 바꿔 넘긴다
#
# 구조
# - KisServices(env, settings): env는 demo | real. settings에서 쓰는 값
#     strategy.tickers(후보 종목, 따옴표로 감싼 6자리), strategy.name·params, execution.order_type·limit_band, order_window
#     strategy.universe: kospi이면 tickers 대신 코스피 상장 주식 전체가 후보다 (strategy.liquid_top 필요)
#   KIS 접속은 처음 필요할 때 한다(broker). 그래야 인증 실패도 rebalance가 runs에 남기고 알린다
# - refresh_prices: 직전 거래일까지 일봉 수집 → 검증. 문제는 data_problems로 넘겨 risk_gate가 막는다 (DATA_INVALID)
#     현재가는 후보 + 보유 종목 전부 (후보에서 빠진 보유 종목도 매도하려면 시세가 있어야 점검을 통과한다)
#     universe: kospi — 상장 목록의 일봉을 받아 온전한 종목만 남기고, 직전 거래일 거래대금(종가 × 거래량) 상위
#       liquid_top 종목의 종가만 전략에 넘긴다. KIS 현재가는 보유 종목만 먼저 받고, 뽑힌 종목은 target_weights에서 받는다
#       (후보 전부를 조회하면 모의 계좌 호출 간격 1초로 30분이 넘는다). 이 후보들은 일반 주식 시세(stock_quote)로 조회한다
# - target_weights: 등록된 전략 실행 / account: 잔고 + 주문 가능 금액 / order_plans: plan_orders 결과를 이름 붙은 행으로
#     order_type이 ioc_limit이면 계획마다 주문 단가(limit_price = 현재가 ± limit_band, 호가 단위)를 붙인다
#     ioc_limit은 잔량이 바로 취소되어 정정이 없다 (on_unfilled: cancel, max_retries: 0만 받는다)
#     모의 계좌는 KisBroker.place가 같은 단가의 지정가로 보낸다. 남은 수량은 fill_tracker가 fill_wait_sec 뒤 취소한다
# - place: KisError(거절) → rejected, KisUnknown(응답 없음) → unknown
#     구분하지 않으면 확실한 거절도 unknown으로 남아 다음 실행이 UNRESOLVED_ORDERS로 막힌다
# - track: fill_tracker에 broker와 마감 시각(order_window 끝), 주문 접수 때 받은 조직번호(취소에 필요)를 붙여 넘긴다
#     may_revise(정정해도 되는지)는 rebalance가 준 것을 그대로 넘긴다
# - settle: 끝나지 않은(sent) 계획마다 fill_tracker.settle로 접수·체결을 확인하고 남은 수량을 취소한다
# - reconcile: 실행 전 잔고 ± 이번 체결 = 예상 수량, 실제 잔고와 비교

import logging
import time as time_module
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from functools import cached_property
from zoneinfo import ZoneInfo

import pandas as pd

from khuda_quant.data.fetchers import FdrFetcher
from khuda_quant.data.validators import validate_prices
from khuda_quant.execution import fill_tracker, recovery
from khuda_quant.execution.order_planner import plan_orders
from khuda_quant.execution.reconcile import compare_positions
from khuda_quant.execution.risk_gate import valid_ticker
from khuda_quant.kis.client import KisError, KisUnknown
from khuda_quant.kis.kis_broker import ORD_DVSN, KisBroker, ioc_limit_price
from khuda_quant.market_day import is_trading_day, parse_order_window
from khuda_quant.strategy.core import TARGET_COLUMNS, load_strategy, targets_from_weights
from khuda_quant.strategy.universe import configured_candidates_path, read_candidates

KST = ZoneInfo("Asia/Seoul")
HISTORY_DAYS = 90  # 수집할 달력 일수(약 60거래일). ponytail: 더 긴 이력이 필요한 전략이 오면 늘린다
FETCH_WORKERS = 8  # universe 후보(약 900종목)의 일봉을 동시에 받는 수. 하나씩 받으면 1분 30초쯤 걸린다


class KisServices:
    def __init__(self, env, settings, *, broker=None, clock=lambda: datetime.now(KST), sleep=time_module.sleep,
                 settle_only=False):
        self.broker_env, self.settings, self.clock, self.sleep = env, settings, clock, sleep
        # 주문 정리는 SQLite의 기존 계획을 조회하므로 확정 전략이나 신규 주문 방식이 필요하지 않다.
        strategy = settings.get("strategy") or {}
        self.tickers = [] if settle_only else strategy.get("tickers")
        self.universe = None if settle_only else strategy.get("universe")
        self.stocks = frozenset()  # universe의 후보 종목(일반 주식). 시세 조회와 호가 단위를 주식 기준으로 한다
        if self.universe is not None:
            self.liquid_top = strategy.get("liquid_top")
            if (self.universe != "kospi" or self.tickers is not None or isinstance(self.liquid_top, bool)
                    or not isinstance(self.liquid_top, int) or self.liquid_top < 1):
                raise ValueError("strategy.universe는 kospi만 되고 tickers 없이 liquid_top(양의 정수)과 함께 씁니다")
            if "max_nav_gap" in (settings.get("execution") or {}):
                # 이 값이 있으면 risk_gate가 iNAV 없는 종목을 NAV_GAP_UNKNOWN으로 막는다. 빼도 ETF 보유분은 기본 0.5%로 검사한다
                raise ValueError("일반 주식은 iNAV가 없습니다. strategy.universe를 쓸 때는 execution.max_nav_gap을 빼세요")
            self.tickers = []
        elif not settle_only and (not isinstance(self.tickers, list) or not self.tickers
                or len(set(self.tickers)) != len(self.tickers) or not all(valid_ticker(ticker) for ticker in self.tickers)):
            raise ValueError('settings의 strategy.tickers에 중복 없는 6자리 종목코드 목록이 필요합니다 (예: ["091160", "102970"])')
        policy = settings.get("execution") or {}
        self.order_type = None if settle_only else policy.get("order_type", "best_limit")
        if not settle_only and self.order_type not in ORD_DVSN:
            raise ValueError(f"execution.order_type은 {', '.join(ORD_DVSN)} 중 하나여야 합니다")
        self.limit_band = None  # ioc_limit 전용: 현재가에서 이 비율만큼 불리한 가격까지 체결을 허용한다
        if self.order_type == "ioc_limit":
            band = policy.get("limit_band")
            if isinstance(band, bool) or not isinstance(band, (int, float)) or not 0 < band < 0.3:
                raise ValueError("ioc_limit에는 execution.limit_band가 필요합니다 (예: 0.01 = 현재가에서 1%까지)")
            if policy.get("on_unfilled") == "reprice" or policy.get("max_retries"):
                raise ValueError("ioc_limit은 잔량이 바로 취소되어 정정하지 않습니다. on_unfilled: cancel, max_retries: 0으로 두세요")
            self.limit_band = Decimal(str(band))
        self.org_nos = {}  # 주문번호 → 조직번호
        if broker is not None:
            self.broker = broker

    @cached_property
    def broker(self):
        return KisBroker(self.broker_env)

    def _refresh_universe(self, start, sessions):
        codes = [code for code in FdrFetcher.kospi_listing() if valid_ticker(code)]

        def fetch(ticker):  # 거래정지·신규 상장처럼 일봉이 온전하지 않은 종목은 후보에서 뺀다 (None)
            try:
                bars = FdrFetcher().fetch(ticker, f"{start:%Y-%m-%d}", f"{sessions[-1]:%Y-%m-%d}").data
                return None if validate_prices(bars, sessions, start, sessions[-1]) else bars
            except Exception:
                return None
        with ThreadPoolExecutor(FETCH_WORKERS) as pool:
            good = {ticker: bars for ticker, bars in zip(codes, pool.map(fetch, codes)) if bars is not None}
        # 절반도 못 받았으면 수집 자체가 실패한 것으로 본다. 일부만으로 고르면 다른 종목이 뽑힌다
        problems = [] if len(good) * 2 >= len(codes) > 0 else [f"코스피 {len(codes)}종목 중 {len(good)}종목만 일봉이 온전함"]
        last = {ticker: bars.loc[pd.to_datetime(bars["date"]).idxmax()] for ticker, bars in good.items()}
        liquid = sorted(good, key=lambda t: (-float(last[t]["close"] * last[t]["volume"]), t))[:self.liquid_top]
        self.stocks = frozenset(codes)
        closes = {t: pd.Series(good[t]["close"].to_numpy(), index=pd.to_datetime(good[t]["date"])) for t in liquid}
        market = {"prices": pd.DataFrame(closes).sort_index(), "data_problems": problems, "quotes": {}}
        if problems:
            logging.warning("시세 문제: %s", "; ".join(problems))
            return market
        market["quotes"] = {ticker: self.quote(ticker) for ticker in self.broker.holdings()}
        return market

    def refresh_prices(self, execution_date, settings):
        start = pd.Timestamp(execution_date) - pd.Timedelta(days=HISTORY_DAYS)
        days = pd.date_range(start, execution_date, inclusive="left")  # 실행일 당일의 미완성 일봉은 쓰지 않는다
        sessions = pd.DatetimeIndex([day for day in days if is_trading_day(day.date())])
        if self.universe:
            return self._refresh_universe(start, sessions)
        closes, problems = {}, []
        for ticker in self.tickers:
            bars = FdrFetcher().fetch(ticker, f"{start:%Y-%m-%d}", f"{sessions[-1]:%Y-%m-%d}").data
            problems += [f"{ticker}: {p}" for p in validate_prices(bars, sessions, start, sessions[-1])]
            closes[ticker] = pd.Series(bars["close"].to_numpy(), index=pd.to_datetime(bars["date"]))
        market = {"prices": pd.DataFrame(closes).sort_index(), "data_problems": problems, "quotes": {}}
        if problems:  # DB와 알림에는 DATA_INVALID만 남으므로 어느 종목인지는 로그로 남긴다
            logging.warning("시세 문제: %s", "; ".join(problems))
            return market
        candidates_file = settings["strategy"].get("candidates_file")
        if candidates_file is not None:
            market["candidates"] = read_candidates(configured_candidates_path(candidates_file))
        tickers = dict.fromkeys([*self.tickers, *self.broker.holdings()])
        market["quotes"] = {ticker: self.broker.quote(ticker) for ticker in tickers}
        return market

    def target_weights(self, market, execution_date, settings):
        strategy = settings["strategy"]
        sessions = pd.DatetimeIndex([pd.Timestamp(execution_date)])
        params = strategy.get("params") or {}
        if "candidates" in params:
            raise ValueError("후보 표는 strategy.candidates_file로 지정하세요")
        candidates = market.get("candidates")
        if candidates is None and strategy.get("candidates_file") is not None:
            candidates = read_candidates(configured_candidates_path(strategy["candidates_file"]))
        targets = load_strategy(strategy["name"])(market["prices"], sessions, candidates=candidates, **params)
        if isinstance(targets, Mapping):
            try:
                return targets_from_weights(
                    targets, tickers=self.tickers, as_of=market["prices"].index.max().date(),
                    execution_date=execution_date, strategy_version=strategy.get("version"),
                    read_listing=FdrFetcher.etf_listing,
                )
            except ValueError as error:
                logging.warning("전략 dict 목표 비중 변환 실패: %s", error)
                return pd.DataFrame(columns=TARGET_COLUMNS)  # 기존 _targets에서 빈 목표를 차단한다.
        if self.universe:
            # 뽑힌 종목만 넘긴다 (0%인 후보 수백 줄은 뺀다. 목표에 없는 보유 종목은 주문 계획이 매도한다)
            targets = targets[targets["target_weight"] > 0]
            for ticker in targets["ticker"]:
                if ticker not in market["quotes"]:  # 뽑힌 종목의 현재가는 여기서 받는다 (refresh_prices 설명 참고)
                    market["quotes"][ticker] = self.quote(ticker)
        return targets

    def account(self, tickers):
        observe = getattr(self.broker, "holdings_observation", None)
        held, cash = observe() if callable(observe) else (self.broker.holdings(), {})
        return {
            "positions": {ticker: row["qty"] for ticker, row in held.items()},
            "sellable": {ticker: row["sellable"] for ticker, row in held.items()},
            "market_values": {ticker: row["value"] for ticker, row in held.items()},
            "cash_available": self.broker.cash_available(tickers[0]),
            "cash": cash,
        }

    def order_plans(self, targets, market, account, settings, *, side=None):
        equity = account["cash_available"] + sum(account["market_values"].values())
        band = self.limit_band
        rows = plan_orders(
            "", {row["ticker"]: row["target_weight"] for row in targets}, account["positions"],
            {ticker: quote["price"] for ticker, quote in market["quotes"].items()},
            equity, account["cash_available"], sellable=account["sellable"],
            # 수량은 현재가로 정하되, KIS는 매수 가능 금액을 주문 단가(현재가 × (1 + band))로 따지므로 그만큼 남긴다
            buffer=band / (1 + band) if band else 0,
        )  # plan_id·run_id는 rebalance의 store가 붙이므로 쓰지 않는다
        return [{"ticker": ticker, "side": row_side, "quantity": quantity,
                 "limit_price": ioc_limit_price(row_side, market["quotes"][ticker], band) if band else limit}
                for _, _, ticker, row_side, quantity, limit in rows if side in (None, row_side)]

    def quote(self, ticker):
        return self.broker.stock_quote(ticker) if ticker in self.stocks else self.broker.quote(ticker)

    def order_book(self, ticker):
        order_book = getattr(self.broker, "order_book", None)
        return order_book(ticker) if callable(order_book) else None

    def place(self, plan):
        try:
            price = (plan.get("limit_price") or 0) if self.order_type == "ioc_limit" else 0
            reply = self.broker.place(plan["ticker"], plan["side"], plan["quantity"], self.order_type, price)
        except KisUnknown:  # KisError의 하위라 먼저 잡는다
            return {"status": "unknown"}
        except KisError:  # 거절 사유는 client.call이 로그로 남긴다
            return {"status": "rejected"}
        self.org_nos[reply["order_no"]] = reply["org_no"]
        return {"status": "accepted", "order_no": reply["order_no"]}

    def track(self, connection, plan_id, order_id, order_no, plan, policy, may_revise=None):
        _, end = parse_order_window(self.settings["order_window"])
        deadline = datetime.combine(self.clock().date(), end, KST)
        return fill_tracker.track(self.broker, connection, plan_id, order_id, order_no, policy, deadline,
                                  org_no=self.org_nos.get(order_no), clock=self.clock, sleep=self.sleep,
                                  may_revise=may_revise,
                                  before_retry=policy.get("before_retry"),
                                  may_send_retry=policy.get("may_send_retry"))

    def recover(self, connection):
        return recovery.recover_orders(self.broker, connection, self.settings, clock=self.clock, sleep=self.sleep)

    def settle(self, connection, *, cancel):
        if not cancel:
            # plan 또는 keep 정책에서는 엄격한 주문 식별을 사용해 조회·기록만 한다.
            recovery.recover_orders(self.broker, connection, self.settings, clock=self.clock, sleep=self.sleep,
                                    cancel=False)
            return
        for (plan_id,) in connection.execute("SELECT plan_id FROM order_plans WHERE status='sent'").fetchall():
            fill_tracker.settle(self.broker, connection, plan_id, cancel=cancel, clock=self.clock, sleep=self.sleep)

    def reconcile(self, before, after, fills):
        expected = Counter(before["positions"])
        for fill in fills:
            expected[fill["ticker"]] += fill["quantity"] if fill["side"] == "buy" else -fill["quantity"]
        return compare_positions(dict(expected), after["positions"]).to_dict("records")
