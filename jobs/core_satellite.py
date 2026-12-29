"""코어-새틀라이트 하루 실행 [운용]. 전략(core_satellite/)이 낸 주문을 기존 주문·복구·대조 기능으로 보낸다.

--mode trade      거래일 15:00에 한 번. 손절·교체 매도 → 15:20 종가 매수 → 15:30 이후 체결 반영까지 한 프로세스가 한다
--mode start      운용 시작 (--amount 투자금). KODEX 200은 15:00에 지정가로, 개별주는 종가 단일가로 산다
--mode liquidate  운용 종료. 모두 종가 단일가로 판다

- 중간에 꺼지면 같은 명령을 다시 실행한다. 이미 보낸 주문은 다시 보내지 않고, 이어서 할 일이 없으면 그대로 끝난다.
- 시장가 매수는 상한가만큼 돈이 묶인다. 종가 매수의 상한가 합계가 주문 가능 금액을 넘으면 같은 금액씩 줄여 산다.
- 전략 오류(E01~E04 등)·미확정 주문·잔고 불일치면 주문 없이 멈추고 알린다.
- 기존 jobs.rebalance와 같은 DB·실행 잠금을 쓴다. 기존 모멘텀은 목표에 없는 보유 종목을 모두 팔므로 같은 계좌에서 함께 돌리지 않는다."""

import argparse
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, time
import logging
import os
from pathlib import Path
import signal
from uuid import uuid4

import yaml

from jobs.rebalance import KIS_ENV, KST, ROOT, RunResult, StopRun, _check_policy, _local_now, _Run, kst_now, unresolved_alert
from khuda_quant.execution.risk_gate import integer
from khuda_quant.kis.kis_broker import ioc_limit_price
from khuda_quant.kis.services import KisServices
from khuda_quant.market_day import is_trading_day
from khuda_quant.reporting.notifier import LogAlerts, Notifier
from khuda_quant.reporting.run_report import run_report
from khuda_quant.store import db, kpi
from khuda_quant.store.locking import execution_lock
from khuda_quant.strategy.core_satellite import CORE, CoreSatellite

DAILY_UNTIL = time(15, 10)  # 이 뒤에는 새 판단을 하지 않는다. 장중 매도를 끝낼 시간이 부족하다
INTRADAY = "09:15~15:19"
CLOSING = "15:20~15:29"  # 종가 단일가 접수. 15:30에 한꺼번에 체결된다
AUCTION_START, AUCTION_DONE = time(15, 20), time(15, 30, 40)
CORE_START, INTRADAY_END = time(15, 0), time(15, 19)  # KODEX 200 매수는 15:00부터 장중 지정가로 낸다
POLL_SEC = 10
CASH_USE_PCT = 99  # 주문 가능 금액 중 쓰는 비율(%). 나머지는 수수료·반올림 몫


def fit_cash(orders, quotes, cash):
    """시장가 매수의 상한가 합계가 cash를 넘지 않게 수량을 줄인다. KODEX 200 몫을 먼저 떼고, 개별주는 종목당 금액 상한을 똑같이 낮춘다."""
    room, result = int(cash * CASH_USE_PCT // 100), {}
    price = {order["ticker"]: int(quotes[order["ticker"]]["price"]) for order in orders}
    upper = {order["ticker"]: int(quotes[order["ticker"]]["upper_limit"]) for order in orders}
    for order in orders:
        if order["ticker"] == CORE:
            result[CORE] = min(order["quantity"], max(room, 0) // upper[CORE])
            room -= result[CORE] * upper[CORE]
    wanted = {order["ticker"]: order["quantity"] for order in orders if order["ticker"] != CORE}
    # 수량이 바뀌는 금액만 큰 것부터 넣어 보고, 처음으로 합계가 들어가는 금액을 쓴다
    for budget in sorted({n * price[t] for t, most in wanted.items() for n in range(1, most + 1)} | {0}, reverse=True):
        fitted = {t: min(most, budget // price[t]) for t, most in wanted.items()}
        if budget == 0 or sum(n * upper[t] for t, n in fitted.items()) <= room:
            result.update(fitted)
            break
    return [{**order, "quantity": result[order["ticker"]]} for order in orders]


class Services(KisServices):
    """KisServices에서 주문 방식만 단계별로 바꾼다. 목표 비중 관련 기능은 쓰지 않는다."""

    def __init__(self, env, settings, **options):
        super().__init__(env, settings, settle_only=True, **options)
        self.order_type = "ioc_limit"

    def quote(self, ticker):
        return self.broker.quote(ticker) if ticker == CORE else self.broker.stock_quote(ticker)


class CoreSatelliteRun:
    def __init__(self, connection, services, adapter, *, settings, notifier, stop_path, env, clock, trigger=None):
        self.connection, self.services, self.adapter = connection, services, adapter
        self.settings, self.notifier, self.stop_path = settings, notifier, stop_path
        self.env, self.clock, self.trigger = env, clock, trigger
        self.day = _local_now(clock).date()
        self.reports = []  # 주문을 보낸 실행의 run_id

    def now(self):
        return _local_now(self.clock)

    def begin(self, run_id, mode, settings):
        with db.transaction(self.connection):
            db.start_run(self.connection, run_id, self.now())
            kpi.save_run_context(self.connection, run_id, self.day, self.env, mode, settings, trigger=self.trigger)
            # KPI와 일일 점검이 목표 비중 방식의 실행과 구분한다
            self.connection.execute("UPDATE kpi_run_contexts SET policy=json_set(policy, '$.strategy', 'core_satellite') "
                                    "WHERE run_id=?", (run_id,))
        return _Run(self.connection, run_id, self.day, settings, self.services, self.notifier, self.stop_path, self.clock)

    def wait_until(self, moment):
        """그 시각까지 기다린다. STOP 파일이 생기면 바로 돌아온다."""
        until = datetime.combine(self.day, moment, KST)
        while self.now() < until and not os.path.lexists(self.stop_path):
            self.services.sleep(min(POLL_SEC, (until - self.now()).total_seconds()))

    def take(self, step):
        """전략의 답을 확인한다. 오류면 주문 없이 멈춘다."""
        for notice in step.notices:
            self.notifier.send("plan", notice)
        if step.error:
            # 전략·데이터 오류는 사람이 고칠 내용이라 그대로 알린다. 예상 못 한 오류의 원문은 로그·알림에 넣지 않는다
            detail = step.message.split(":")[0] if step.error == "STRATEGY_ERROR" else step.message
            self.notifier.send("error", f"코어-새틀라이트 {step.error} 주문 없음: {detail}")
            raise StopRun(step.error, "failed")
        return step

    def execute(self, mode, amount=None):
        if not is_trading_day(self.day):
            raise StopRun("NON_TRADING_DAY")
        if db.has_unresolved_orders(self.connection) and AUCTION_START <= self.now().time() < AUCTION_DONE:
            self.wait_until(AUCTION_DONE)  # 종가 단일가에 접수된 주문을 정리하느라 취소하지 않는다
        self.main.execute("settle")  # 이전 주문을 확정하고 잔고를 대조한다. 안 되면 여기서 멈춘다
        if os.path.lexists(self.stop_path):
            raise StopRun("STOP_FILE")
        requested = mode == "trade"  # start·liquidate는 밀린 체결을 반영한 뒤 한 번 요청한다
        while True:
            last, orders, ordered = self.adapter.progress()
            if orders:
                if ordered == self.day.isoformat():
                    core = [{**order, "close": False} for order in self.adapter.unsent(self.connection)
                            if order["ticker"] == CORE and order["side"] == "buy"]
                    if core and self.now().time() < INTRADAY_END:
                        self.wait_until(CORE_START)
                        self.send(core)
                    # 장중에 보내지 못한 KODEX 200은 여기 남아 종가에 함께 나간다
                    self.send(self.adapter.unsent(self.connection))
                self.take(self.adapter.apply_fills(self.connection))
                continue
            if not requested:
                requested = True
                if self.now().time() >= AUCTION_START:
                    raise StopRun("OUTSIDE_ORDER_WINDOW", "failed")
                # 입금 전에 시작하면 0주 체결인 채로 운용이 시작된다
                if mode == "start" and self.services.account((CORE,))["cash_available"] < amount:
                    raise StopRun("CASH_BELOW_AMOUNT", "failed")
                self.take(self.adapter.start(amount, self.day) if mode == "start" else self.adapter.liquidate(self.day))
            elif last is None:
                if mode == "trade":
                    raise StopRun("NOT_STARTED")
                return  # 종료까지 끝남
            elif last != self.day.isoformat():
                if self.now().time() >= DAILY_UNTIL:
                    raise StopRun("OUTSIDE_ORDER_WINDOW", "failed")
                self.take(self.adapter.daily(self.day))
            else:
                self.take(self.adapter.resume_buys(self.day))
            if not self.adapter.progress()[1]:
                return  # 오늘 더 낼 주문이 없다

    def send(self, orders):
        """한 묶음을 보내고 체결 확정과 잔고 대조까지 끝낸다. 시간이 지나 보내지 못한 주문은 전략에 0주 체결로 들어간다."""
        if not orders:
            return
        closing_auction = orders[0]["close"]  # 한 묶음은 모두 장중이거나 모두 종가다
        if closing_auction:
            self.wait_until(AUCTION_START)
        elif self.now().time() >= INTRADAY_END:
            return
        if closing_auction and self.now().time() >= time(15, 29):
            return
        if os.path.lexists(self.stop_path):
            raise StopRun("STOP_FILE", "failed")
        execution = {**self.settings["execution"], **({"order_type": "market"} if closing_auction else {})}
        settings = {**self.settings, "order_window": CLOSING if closing_auction else INTRADAY, "execution": execution}
        self.services.settings, self.services.order_type = settings, execution["order_type"]
        run_id = self.adapter.new_run_id()
        run = self.begin(run_id, "trade", settings)
        self.reports.append(run_id)
        run.targets = [{"ticker": order["ticker"], "target_weight": 1.0} for order in orders]  # 매수 대상 확인용. 비중은 쓰지 않는다
        try:
            started = self.now()
            before = run.before = run.account(snapshot=True)
            observed = self.now()
            quotes = {order["ticker"]: self.services.quote(order["ticker"]) for order in orders}
            kpi.record_observation(self.connection, run_id, "initial_account", started, observed, payload={
                "positions": before["positions"], "cash": before["cash"]})  # KPI 10의 주문 전 잔고
            run.market = {"quotes": quotes, "data_problems": []}  # 데이터 문제는 전략이 E01~E03으로 먼저 걸렀다
            if closing_auction and orders[0]["side"] == "buy":
                fitted = fit_cash(orders, quotes, before["cash_available"])
                cut = [f'{old["ticker"]} {old["quantity"]}→{new["quantity"]}주' for old, new in zip(orders, fitted)
                       if old["quantity"] != new["quantity"]]
                if cut:
                    self.notifier.send("plan", "주문 가능 금액이 모자라 종가 매수 수량을 줄임: " + ", ".join(cut))
                orders = [order for order in fitted if order["quantity"]]
            plans = []
            for order in orders:
                limit = None if closing_auction else ioc_limit_price(order["side"], quotes[order["ticker"]], execution["limit_band"])
                plans.append({"ticker": order["ticker"], "side": order["side"], "quantity": order["quantity"], "limit_price": limit})
            with db.transaction(self.connection):
                run.save_plans(plans)
                kpi.save_initial_plans(self.connection, plans, quotes, self.now())
            if closing_auction:
                self.submit_auction(run, plans)
                self.wait_until(AUCTION_DONE)  # STOP이면 바로 정리(취소)로 넘어간다
            else:
                # 거래정지 등으로 막힌 종목만 빼고 나머지를 판다
                run.submit_phase([plan for plan in plans if self.passes(run, plan)])
            if not run.settle(cancel=True):
                raise StopRun("UNRESOLVED_ORDERS", "failed")
            run.reconcile(before)
        except BaseException as exc:
            self.connection.rollback()
            stopped = os.path.lexists(self.stop_path)
            if (not closing_auction or stopped) and not run.settle_failed and run.settle(cancel=True):
                try:
                    if run.before is not None:
                        run.reconcile(run.before)
                except Exception as error:
                    logging.warning("중단된 실행의 잔고 대조 실패: %s", type(error).__name__)
            # 종가 주문은 STOP이 아니면 멈춰도 취소하지 않는다. 다시 실행하면 15:30 이후 체결을 확인한다
            db.finish_run(self.connection, run_id, "failed", self.now(), _reason(exc))
            raise
        db.finish_run(self.connection, run_id, "ok", self.now())

    def passes(self, run, plan):
        account = run.account(ticker=plan["ticker"] if plan["side"] == "buy" else None)
        if (plan["side"] == "buy" and plan["limit_price"] is None
                and plan["quantity"] * int(run.market["quotes"][plan["ticker"]]["upper_limit"]) > account["cash_available"]):
            self.notifier.send("skip", f'{plan["ticker"]} 상한가 기준 주문 가능 금액 부족, 보내지 않음')
            return False
        if not run.gate([plan], account, fresh=True):
            return plan["ticker"] not in run.deferred_tickers
        if os.path.lexists(self.stop_path):
            raise StopRun("STOP_FILE", "failed")
        self.notifier.send("skip", f'{plan["ticker"]} {plan["side"]} 주문 전 점검에서 보류')
        return False

    def submit_auction(self, run, plans):
        """종가 단일가 주문은 15:30에 함께 체결되므로 체결을 기다리지 않고 모두 접수한다."""
        for plan in plans:
            if self.now().time() >= time(15, 29):
                self.notifier.send("skip", f'{plan["ticker"]} 접수 시간이 지나 보내지 않음')
                continue
            if not self.passes(run, plan):
                continue
            if not run.retry_ready():  # 점검하는 동안 STOP이 생겼거나 접수 시간이 지났으면 보내지 않는다
                continue
            with db.transaction(self.connection):
                order_id = db.record_order_request(self.connection, plan["plan_id"], self.now())
            kpi.record_dispatch(self.connection, order_id, run.order_checks[plan["plan_id"]], self.now(), plan["quantity"],
                                "market", "initial")
            try:
                reply = self.services.place(dict(plan))
            except Exception:
                reply = {"status": "unknown"}
            status = reply["status"]
            with db.transaction(self.connection):
                db.record_order_response(self.connection, order_id, status, order_no=reply.get("order_no"),
                                         responded_at=None if status == "unknown" else self.now(),
                                         broker_rejected=status == "rejected")
                if status == "rejected":
                    db.finish_plan(self.connection, plan["plan_id"])
            if status == "accepted":
                self.notifier.send("order", f'{plan["ticker"]} {plan["side"]} 종가 주문 접수')
            else:
                self.notifier.send("error", f'{plan["ticker"]} {plan["side"]} 종가 주문 '
                                            + ("거절" if status == "rejected" else "응답 없음, 남은 주문은 보내지 않음"))
            if status == "unknown":
                return  # 접수 여부는 15:30 이후 정리에서 확인한다


def _reason(exc):
    if isinstance(exc, StopRun):
        return exc.reason
    return "INTERRUPTED" if isinstance(exc, KeyboardInterrupt) else f"INTERNAL_ERROR:{type(exc).__name__}"


def run_core_satellite(services, adapter, *, settings, db_path, lock_path, stop_path, env="paper", mode="trade",
                       amount=None, clock=kst_now, notifier=None, trigger=None):
    notifier = Notifier(settings.get("notify")) if notifier is None else notifier
    settings = {**settings, "order_window": INTRADAY}
    services.settings = settings
    with execution_lock(lock_path) as acquired, closing(db.connect(db_path)) as connection:
        run_id = uuid4().hex
        work = CoreSatelliteRun(connection, services, adapter, settings=settings, notifier=notifier, stop_path=stop_path,
                                env=env, clock=clock, trigger=trigger)
        if not acquired:
            with db.transaction(connection):
                db.start_run(connection, run_id, work.now())
                db.finish_run(connection, run_id, "locked", work.now(), "EXECUTION_LOCKED")
            notifier.send("skip", "EXECUTION_LOCKED")
            return RunResult(run_id, "locked", "EXECUTION_LOCKED"), []
        with db.transaction(connection):
            db.fail_interrupted_runs(connection, run_id, work.now())
        work.main = work.begin(run_id, "settle", settings)  # 이전 주문 정리와 오늘의 판단
        status, reason = "ok", None
        try:
            _check_policy(settings)
            if services.broker_env != KIS_ENV[env]:
                raise StopRun("BROKER_ENV_MISMATCH", "failed")
            work.execute(mode, amount)
        except StopRun as exc:
            status, reason = exc.status, exc.reason
        except (Exception, KeyboardInterrupt) as exc:
            status, reason = "failed", _reason(exc)
        try:
            connection.rollback()
            db.finish_run(connection, run_id, status, work.now(), reason)
        finally:
            if status != "ok":
                notifier.send("error" if status == "failed" else "skip", unresolved_alert(connection, reason, notifier))
        return RunResult(run_id, status, reason), work.reports


def main(argv=None):
    parser = argparse.ArgumentParser(description="코어-새틀라이트 하루 실행")
    parser.add_argument("--env", choices=KIS_ENV, default="paper")
    parser.add_argument("--mode", choices=("trade", "start", "liquidate"), default="trade")
    parser.add_argument("--amount", type=int, help="start에서 쓸 총투자금(원)")
    parser.add_argument("--confirm-live", action="store_true")
    parser.add_argument("--trigger", choices=("scheduled", "manual"))
    parser.add_argument("--settings", type=Path, default=ROOT / "config" / "core_satellite.yaml")
    args = parser.parse_args(argv)
    if (args.mode == "start") != (args.amount is not None) or (args.amount is not None and not integer(args.amount, 1)):
        parser.error("--amount는 --mode start에서만, 1원 이상으로 넣습니다")
    if args.env == "live" and not args.confirm_live:
        parser.error("실전 주문에는 --confirm-live가 필요합니다")
    try:
        settings = yaml.safe_load(args.settings.read_text(encoding="utf-8"))
        if not isinstance(settings, Mapping):
            raise ValueError
    except (OSError, ValueError, yaml.YAMLError):
        parser.error("설정 파일을 읽을 수 없습니다")
    if settings.get("paper_only") and args.env == "live":
        parser.error("모의 전용 설정을 실전 환경에서 사용할 수 없습니다")
    db_path = ROOT / "data" / f"operations-{args.env}.sqlite3"
    notifier = Notifier(settings.get("notify"), incidents=kpi.incident_recorder(db_path, args.env))
    if "log" in notifier.events:
        logging.getLogger().addHandler(LogAlerts(notifier))
    services = Services(KIS_ENV[args.env], settings)
    adapter = CoreSatellite(ROOT / "core_satellite" / "상태" / args.env, services.quote)
    result, reports = run_core_satellite(
        services, adapter, settings=settings, db_path=db_path, lock_path=ROOT / "data" / "rebalance.lock",
        stop_path=ROOT / "STOP", env=args.env, mode=args.mode, amount=args.amount, notifier=notifier, trigger=args.trigger)
    if "run_report" in notifier.events:
        for run_id in reports:
            try:
                with closing(db.connect(db_path)) as connection:
                    notifier.send("run_report", run_report(connection, run_id, f"{args.env} 코어-새틀라이트"))
            except Exception as error:
                logging.warning("실행 보고 실패: %s", type(error).__name__)
    print(f"run_id={result.run_id} status={result.status} reason={result.reason or '-'}")
    return 0 if result.status == "ok" else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    raise SystemExit(main())
