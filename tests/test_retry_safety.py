"""최초 주문 후에도 운영 한도·STOP·마감·잔고 점검이 정정 요청에 적용되는지 확인한다.

정정은 최유리지정가에서만 나가므로 execution=BEST로 돌린다 (연결 테스트의 기본은 정정이 없는 IOC지정가).
"""

from datetime import timedelta

from khuda_quant.kis.client import KisError
from khuda_quant.kis.services import KisServices

if __package__:
    from .test_services import BEST, KisDouble, MONDAY, SETTINGS, flow
else:
    from test_services import BEST, KisDouble, MONDAY, SETTINGS, flow


def test_stop_during_fill_wait_prevents_revision(flow, monkeypatch, tmp_path):
    original = KisDouble.fills

    def stopped(self, order_no):
        (tmp_path / "STOP").touch()
        return original(self, order_no)

    monkeypatch.setattr(KisDouble, "fills", stopped)
    run = flow(execution=BEST, fill=lambda _n, _qty: 0)
    assert run.query("SELECT kind FROM orders ORDER BY id") == [("new",), ("cancel",)]


def test_revision_counts_towards_daily_order_limit(flow, monkeypatch):
    monkeypatch.setitem(SETTINGS, "max_daily_orders", 2)
    run = flow(execution=BEST, fill=lambda _n, _qty: 0)
    assert run.query("SELECT kind FROM orders ORDER BY id") == [("new",), ("revise",), ("cancel",)]


def test_slow_quote_does_not_send_after_deadline(flow, monkeypatch):
    original_quote, original_track = KisDouble.quote, KisServices.track

    def slow_quote(self, ticker):
        quote = original_quote(self, ticker)
        if self.orders:
            self.advance()
        return quote

    def track(self, *args, **kwargs):
        self.broker.advance = lambda: self.sleep(15)
        return original_track(self, *args, **kwargs)

    monkeypatch.setattr(KisDouble, "quote", slow_quote)
    monkeypatch.setattr(KisServices, "track", track)
    run = flow(execution=BEST, start=MONDAY + timedelta(minutes=6, seconds=50), fill=lambda _n, _qty: 0)
    assert run.query("SELECT kind FROM orders ORDER BY id") == [("new",), ("cancel",)]


def test_retry_rechecks_actual_buying_power(flow, monkeypatch):
    original_cash = KisDouble.cash_available
    observed = []

    def cash(self, ticker):
        observed.append(bool(self.orders))
        return 0 if self.orders else original_cash(self, ticker)

    monkeypatch.setattr(KisDouble, "cash_available", cash)
    run = flow(execution=BEST, fill=lambda _n, _qty: 0)
    assert True in observed
    assert ("revise",) not in run.query("SELECT kind FROM orders")
    assert any("INSUFFICIENT_CASH" in alert for alert in run.alerts)


def test_temporary_fill_lookup_failure_is_retried(flow, monkeypatch):
    original = KisDouble.fills
    calls = []

    def once(self, order_no):
        calls.append(order_no)
        if len(calls) == 1:
            raise KisError("temporary read error")
        return original(self, order_no)

    monkeypatch.setattr(KisDouble, "fills", once)
    run = flow()
    assert run.status == "ok" and calls[0] == calls[1]
