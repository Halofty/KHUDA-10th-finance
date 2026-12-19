"""C2·C4의 운영 담당 변경과 데이터 담당 변경을 모두 적용한 뒤 확인한다."""
import pytest

from khuda_quant.execution.risk_gate import valid_ticker
from khuda_quant.kis.services import KisServices

if __package__:
    from .test_services import SETTINGS, LOSER, WINNERS, flow
else:
    from test_services import SETTINGS, LOSER, WINNERS, flow


@pytest.mark.parametrize("second", [0.5, 0.5000000000000002, 0.500000000001])
def test_c2_rebalance_accepts_only_roundoff(flow, second):
    run = flow("plan", weights={LOSER: 0, WINNERS[0]: 0.5, WINNERS[1]: second})
    assert run.status == "ok", run.reason
    assert not run.broker.orders


def test_c2_over_tolerance(flow):
    run = flow("plan", weights={LOSER: 0, WINNERS[0]: 0.5, WINNERS[1]: 0.5000000000011})
    assert run.reason == "TARGETS_INVALID"
    assert run.query("SELECT count(*) FROM order_plans") == [(0,)]


def test_c4_adapter_and_gate():
    settings = {**SETTINGS, "strategy": {**SETTINGS["strategy"], "tickers": ["0138D0", "005930"]}}
    service = KisServices("demo", settings, broker=object())
    assert service.tickers == ["0138D0", "005930"]
    assert all(valid_ticker(t) for t in service.tickers)
    assert not any(valid_ticker(t) for t in ("0138d0", "0138D00", "0138-D", 123456, None))
