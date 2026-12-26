"""코어-새틀라이트 전략(core_satellite/)과 주문 DB를 잇는 어댑터.

- 전략이 낸 주문을 order_plans 계획으로 바꾸고, SQLite에 확정된 체결을 전략의 체결()에 돌려준다.
- 전략은 주문을 낸 뒤 체결을 받을 때까지 상태 파일을 바꾸지 않는다. 그래서 상태 파일의 해시가 주문 묶음(batch) 번호가 된다.
  run_id 끝에 이 번호를 넣어, 중간에 꺼져도 어느 체결이 어느 묶음의 것인지 다시 찾는다.
- 전략 오류는 종류와 관계없이 주문 없음 + 오류 코드로 돌려준다. 알림·주문 전송·시간은 실행부가 맡는다.
- 전략 코드는 수정하지 않는다."""

from collections.abc import Callable, Mapping
import csv
from dataclasses import dataclass, field
from datetime import date
import hashlib
import logging
from pathlib import Path
import sys
from uuid import uuid4

from khuda_quant.store import db

CODE_DIR = Path(__file__).resolve().parents[3] / "core_satellite"
SIDE = {"매수": "buy", "매도": "sell"}
CORE = "069500"  # KODEX 200. 전략 설정.py의 인덱스_코드와 같다


@dataclass(frozen=True)
class Step:
    """전략을 한 번 부른 결과. error가 있으면 orders는 항상 비어 있다."""
    orders: list[dict] = field(default_factory=list)
    error: str | None = None  # E01~E04, EX_RIGHTS, UNRESOLVED_ORDERS, STRATEGY_ERROR
    message: str = ""
    notices: list[str] = field(default_factory=list)  # 손절·권리락 등 전략의 안내


def _strategy():
    if str(CODE_DIR) not in sys.path:
        sys.path.append(str(CODE_DIR))
    import 운용
    return 운용


def _order(row) -> dict:
    # 지정가는 전송 직전 시세로 실행부가 정한다. close면 종가 단일가 주문이다
    return {"ticker": row["종목코드"], "side": SIDE[row["구분"]], "quantity": row["수량"], "limit_price": None,
            "close": row["방식"] == "종가"}


class ExRights(ValueError):
    코드 = "EX_RIGHTS"


class CoreSatellite:
    def __init__(self, state_dir: str | Path, quote: Callable[[str], Mapping], *, data=None, income=None, closes=None):
        # 상태 폴더는 계좌·환경마다 따로 둔다 (모의와 실전이 섞이지 않게 기본값을 두지 않는다)
        self.state_dir, self.quote, self.data, self.income = Path(state_dir), quote, data, income
        self.closes = closes  # 전날 종가 {종목코드: 가격}. 넣지 않으면 데이터.py가 만든 전일종가.csv

    def _run(self):
        return _strategy().운용(str(self.state_dir), 데이터=self.data, 영업이익표=self.income)  # 항상 저장된 상태에서 시작

    def _prices(self, run):
        needed = {_strategy().값.인덱스_코드, *(run.s or {}).get("보유", {})}

        def prices(tickers):
            found = {}
            for ticker in tickers:
                try:
                    quote = self.quote(ticker)
                    # 거래정지·관리·투자경고·투자위험 종목은 새로 사지 않는다. 보유 종목은 평가에 가격이 필요해 남긴다
                    if ticker in needed or (quote.get("halted") is False and not quote.get("restricted")):
                        found[ticker] = quote["price"]
                except Exception as error:  # 없는 가격은 전략이 판단한다 (보유 종목이면 E04, 후보면 건너뛰고 안내)
                    logging.warning("%s 현재가 조회 실패: %s", ticker, type(error).__name__)
            return found
        return prices

    def _call(self, action) -> Step:
        run = None
        try:
            run = self._run()
            orders = action(run, self._prices(run))
            return Step([_order(row) for row in orders], notices=list(run.안내))
        except Exception as error:
            # 데이터오류는 E01~E04 코드를 갖는다. 그 밖의 오류도 주문 없이 멈춘다
            return Step(error=getattr(error, "코드", "STRATEGY_ERROR"), message=f"{type(error).__name__}: {error}",
                        notices=list(run.안내) if run else [])

    def start(self, amount, day: date, excluded=()) -> Step:
        return self._call(lambda run, prices: run.시작(amount, day.isoformat(), prices, excluded))

    def daily(self, day: date, excluded=()) -> Step:
        def action(run, prices):
            self._check_ex_rights(run)
            return run.매일(day.isoformat(), prices, excluded)
        return self._call(action)

    def _check_ex_rights(self, run):
        """손절선에 닿은 종목의 오늘 기준가가 전날 종가와 다르면 권리락·분할로 보고 멈춘다.
        사람이 전략의 보유수정으로 수량을 맞추면 매수가도 같이 바뀌어 다시 실행할 수 있다."""
        s, limit = run.s or {}, _strategy().값.손절
        for ticker, quantity in s.get("보유", {}).items():
            if ticker in s["손절종목"]:
                continue
            try:
                quote = self.quote(ticker)
                fallen = quote["price"] / s["산값"][ticker] - 1 <= -limit
            except Exception:
                continue  # 가격이 없으면 전략이 E04로 멈춘다
            if fallen:
                close, base = self._close(ticker), quote.get("base_price")
                if not close or not base or abs(base / close - 1) > 0.001:
                    raise ExRights(f"{ticker} 손절 보류: 전날 종가 {close}, 오늘 기준가 {base}. 권리락·분할인지 확인하세요")

    def _close(self, ticker):
        if self.closes is None:
            with (CODE_DIR / "data" / "전일종가.csv").open(encoding="utf-8-sig", newline="") as file:
                self.closes = {row["종목코드"].zfill(6): float(row["가격"]) for row in csv.DictReader(file)}
        return self.closes.get(ticker)

    def liquidate(self, day: date) -> Step:
        return self._call(lambda run, prices: run.종료(day.isoformat(), prices))

    def progress(self) -> tuple[str | None, list[dict], str | None]:
        """(마지막 실행일, 체결을 기다리는 주문, 그 주문의 날짜). 시작 전이면 모두 비어 있다."""
        s = self._run().s
        if not s:
            return None, [], None
        waiting = s["대기주문"]
        return s["오늘"], [_order(row) for row in waiting], waiting[0]["날짜"] if waiting else None

    def batch(self) -> str | None:
        """체결을 기다리는 주문 묶음 번호. 기다리는 주문이 없으면 None."""
        run = self._run()
        if not run.s or not run.s["대기주문"]:
            return None
        return hashlib.sha256(Path(run.파일).read_bytes()).hexdigest()[:16]

    def new_run_id(self) -> str:
        batch = self.batch()
        if batch is None:
            raise ValueError("보낼 주문이 없습니다")
        return f"{uuid4().hex}-cs-{batch}"

    def unsent(self, connection) -> list[dict]:
        """대기 주문 중 증권사에 한 번도 요청하지 않은 것. 재시작하면 이것만 이어서 보낸다."""
        batch = self.batch()
        if batch is None:
            return []
        sent = {tuple(row) for row in connection.execute(
            "SELECT p.ticker, p.side FROM order_plans p WHERE p.run_id LIKE ? "
            "AND EXISTS (SELECT 1 FROM orders o WHERE o.plan_id=p.plan_id)", (f"%-cs-{batch}",))}
        orders = [_order(row) for row in self._run().s["대기주문"]]
        return [order for order in orders if (order["ticker"], order["side"]) not in sent]

    def apply_fills(self, connection) -> Step:
        """이 묶음의 확정 체결을 전략에 반영한다. 보내지 않았거나 체결되지 않은 주문은 0주다. 매도였으면 이어서 낼 매수 주문을 돌려준다.
        반영하면 대기 주문이 사라지므로 같은 체결이 두 번 들어가지 않는다."""
        if db.needs_order_recovery(connection):
            return Step(error="UNRESOLVED_ORDERS", message="확정되지 않은 주문이 있어 체결을 반영하지 않습니다")
        batch = self.batch()
        if batch is None:
            return Step()
        # 비용은 DB에 없으므로 넣지 않는다. 전략이 설정.py의 수수료·거래세로 계산한다
        fills = [{"종목코드": ticker, "체결수량": quantity, "체결가": amount / quantity} for ticker, quantity, amount in connection.execute(
            "SELECT p.ticker, sum(f.quantity), sum(f.quantity * f.price) FROM fills f JOIN orders o ON o.id=f.order_id "
            "JOIN order_plans p USING (plan_id) WHERE p.run_id LIKE ? GROUP BY p.ticker", (f"%-cs-{batch}",))]
        return self._call(lambda run, prices: run.체결(fills, prices))

    def resume_buys(self, day: date) -> Step:
        """매도 체결은 반영됐는데 매수 주문을 만들기 전에 멈췄으면 매수 주문을 다시 만든다. 이미 만든 적이 있으면 빈 결과."""
        def action(run, prices):
            s = run.s
            if (not s or s["대기주문"] or s["단계"] != "운용중" or s["일시정지"] or s["오늘"] != day.isoformat()
                    or not s["판종목"] or self._bought_on(day)):
                return []
            return run.매수다시(prices)
        return self._call(action)

    def _bought_on(self, day):
        path = self.state_dir / "주문기록.csv"  # 전략이 낸 주문의 기록: 날짜,구분,종목코드,…
        lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
        return any(line.startswith(f"{day.isoformat()},매수,") for line in lines)
