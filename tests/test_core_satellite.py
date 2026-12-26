"""전략팀 코어-새틀라이트 코드에서 손절과 데이터 오류 코드가 함께 동작하는지 확인한다 (core_satellite/).

전략팀이 따로 전달한 두 버전을 합친 코드라, 합치면서 빠지기 쉬운 부분만 가상 데이터로 본다."""

from pathlib import Path
import subprocess
import sys

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1] / "core_satellite"
sys.path.insert(0, str(ROOT))

from 신호 import 데이터오류  # noqa: E402
from 운용 import 모의체결, 운용  # noqa: E402

DAYS = pd.bdate_range("2026-07-01", "2026-12-23")
DAY1, DAY2, DAY3 = DAYS[-3:]  # 시작일, 교체일이 아닌 날, 첫 교체일
CODES = [f"{i:05d}0" for i in range(1, 31)]
CORE = "069500"


def frames():
    rng = np.random.default_rng(0)
    returns = pd.DataFrame(rng.normal(0, 0.01, (len(DAYS), len(CODES))), index=DAYS, columns=CODES)
    caps = (1 + returns).cumprod() * 5e11
    return [returns, caps, returns * 0 + 1e9, pd.DataFrame("STK", index=DAYS, columns=CODES),
            pd.Series({code: f"종목{code}" for code in CODES})]


def prices(**changes):
    return {CORE: 80000, **dict.fromkeys(CODES, 10000), **changes}


@pytest.fixture
def started(tmp_path):
    """시작일 매수까지 끝낸 운용. 상태 폴더와 보유 종목 하나를 돌려준다."""
    income = pd.DataFrame({"code": CODES, "end": pd.Timestamp("2026-09-30"), "avail": pd.Timestamp("2026-11-14"),
                           "v": np.arange(1, 31) * 1e9})
    folder = tmp_path / "상태"
    run = 운용(str(folder), 데이터=frames(), 영업이익표=income)
    run.체결(모의체결(run.시작(1_600_000, DAY1, prices())))
    assert run.s["인덱스수량"] == 13 and len(run.s["보유"]) == 7
    return folder, next(iter(run.s["보유"]))


def test_stop_loss_sells_only_that_stock_and_never_buys_it_back(started):
    folder, ticker = started
    fallen = prices(**{ticker: 8500})  # 매수가 대비 정확히 -15%
    run = 운용(str(folder), 데이터=frames())
    quantity = run.s["보유"][ticker]
    orders = run.매일(DAY2, fallen)
    assert [(o["구분"], o["종목코드"], o["수량"]) for o in orders] == [("매도", ticker, quantity)]
    assert run.체결(모의체결(orders), fallen) == []  # 교체일까지 현금으로 둔다

    run = 운용(str(folder), 데이터=frames())
    orders, traded = run.매일(DAY3, prices()), []
    while orders:
        traded += orders
        orders = run.체결(모의체결(orders), prices())
    assert any(o["구분"] == "매수" for o in traded)  # 빈자리는 다른 종목으로 채운다
    assert not {ticker, CORE} & {o["종목코드"] for o in traded}


def test_loss_under_the_limit_keeps_every_position(started):
    folder, ticker = started
    assert 운용(str(folder), 데이터=frames()).매일(DAY2, prices(**{ticker: 8600})) == []


@pytest.mark.parametrize("code", ["E01", "E02", "E03", "E04"])
def test_data_error_makes_no_order_and_keeps_state_even_on_a_stop_loss_day(started, code):
    folder, ticker = started
    data, quotes = frames(), prices(**{ticker: 8000})
    if code == "E01":
        data[:4] = [frame.loc[:DAYS[-4]] for frame in data[:4]]  # 전날까지 갱신되지 않음
    elif code == "E02":
        data[1].loc[DAY1, ticker] = np.nan
    elif code == "E03":
        data[3].loc[DAY1, ticker] = None
    else:
        del quotes[ticker]
    state = folder / "운용상태.json"
    before = state.read_bytes()
    with pytest.raises(데이터오류) as error:
        운용(str(folder), 데이터=data).매일(DAY2, quotes)
    assert error.value.코드 == code and state.read_bytes() == before


@pytest.mark.skipif(not (ROOT / "data" / "수익률.csv").exists(), reason="전략 데이터(core_satellite/data)가 없음")
def test_bundled_check_matches_expected_orders():
    result = subprocess.run([sys.executable, "점검.py"], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
