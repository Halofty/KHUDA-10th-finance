"""시세 수집부터 리밸런싱까지 과거에 발생한 오류가 다시 나타나는지 검사한다."""
from pathlib import Path
import sys

import pandas as pd
import pytest

from jobs import backtest, fetch_prices, rebalance
from khuda_quant.backtest.run_bt import run_backtest
from khuda_quant.data.fetchers import FdrFetcher
from khuda_quant.data.krx_fetchers import KrxFetcher, megacap_weight
from khuda_quant.data.storage import save_prices
from khuda_quant.data.validators import validate_prices
from khuda_quant.execution.order_planner import plan_orders
from khuda_quant.kis.kis_broker import parse_holdings, parse_positions
from khuda_quant.strategy.core import check_targets
from khuda_quant.strategy.momentum import generate_targets

if __package__:
    from .test_services import flow, LOSER, WINNERS, MONDAY, KisDouble
else:
    from test_services import flow, LOSER, WINNERS, MONDAY, KisDouble

ROOT = Path(__file__).resolve().parents[1]
CODES = [LOSER, *WINNERS]
A = WINNERS[0]
PX = ROOT / "examples/week2/prices.csv"
CFG = ROOT / "tests/fixtures/momentum_mock.yaml"
DATES = pd.to_datetime(["2026-10-12", "2026-10-19", "2026-10-26"])


def flat_backtest(capital, weights, fee=0):
    cols = CODES[:len(weights)]
    prices = pd.DataFrame(10000, index=DATES, columns=cols)
    targets = pd.DataFrame([dict(execution_date=d, ticker=t, target_weight=w)
                            for d in DATES for t, w in zip(cols, weights)])
    return run_backtest(prices, targets, capital, fee)


@pytest.mark.parametrize("units", [1, 10, 100])
def test_exact_thirds_budget(units):
    # 1만원짜리 3종목에 3만원의 정수배를 정확히 3등분한다.
    history = flat_backtest(30000*units, [1/3]*3)
    assert (history[CODES] == units).all().all(), history.to_string()


def test_exact_thirds_plan_gate(flow):
    # 43,095원 중 14,365원짜리 한 주 보유, 비중은 정확히 1/3이다.
    run = flow("plan", held={A: 1}, cash=28730, weights={LOSER: 0, A: 1/3, WINNERS[1]: 0})
    records = run.query("SELECT ticker,side,quantity,gate_result FROM order_plans")
    assert run.status == "ok" and not any(r[2] for r in records), (run.reason, records)


@pytest.mark.parametrize("fee", [0, 0.0005])
def test_static_allocation_does_not_churn(fee):
    # 동일 가격과 목표에서 첫 배분 후 다시 매도/매수를 반복할 필요가 있는지 검토한다.
    result = flat_backtest(40000, [0.4, 0.4], fee)
    assert result[CODES[:2]].drop_duplicates().shape[0] == 1, result.to_string()


def test_buy_with_rounded_limit_within_target():
    # 팀 정책 확인. 수량 목표를 현재가와 지정가 중 무엇으로 계산하는가?
    plans = plan_orders("r", {A: 0.4}, {}, {A: 10000}, 100000, 100000,
                        limit_prices={A: 12500}, tick_sizes={A: 5})
    principal = sum(row[4]*row[5] for row in plans)
    assert principal <= 40000, (principal, plans[0][4:])


def test_cash_sale_after_rounding():
    # buy 가격과 sell 가격이 같고 계좌 정보도 그대로일 때 발생하는 역매매를 분리한다.
    weights = {A: 0.4, WINNERS[1]: 0.4}
    prices = dict.fromkeys(weights, 10000)
    buys = plan_orders("a", weights, {}, prices, 40000, 40000)
    held = {t: q for _, _, t, side, q, _ in buys if side == "buy"}
    next_rows = plan_orders("b", weights, held, prices, 40000, 10000)
    assert not any(r[3] == "sell" and r[4] for r in next_rows), (held, [r[2:] for r in next_rows])


@pytest.mark.parametrize("field,value", [
    ("ticker", "1234"), ("ticker", "abcdef"), ("ticker", 123456),
    ("strategy_version", "  "), ("strategy_version", 1), ("target_weight", True),
    ("as_of", "NaT"), ("execution_date", "NaT")])
def test_strategy_contract_matches_rebalance(field, value):
    row = dict(as_of="2026-10-23", execution_date="2026-10-26", ticker=A,
               strategy_version="demo", target_weight=0.4)
    row[field] = value
    with pytest.raises(rebalance.StopRun):
        rebalance._targets([row.copy()], MONDAY.date(), {})
    with pytest.raises(ValueError):
        check_targets(pd.DataFrame([row]))


def test_backtest_must_reject_blank_version(tmp_path):
    # 외부 목표표 재생 경로까지 실제로 통과하는지 확인한다.
    targets = tmp_path / "input.csv"
    pd.DataFrame([dict(as_of="2026-10-23", execution_date="2026-10-26",
                       ticker=t, strategy_version="   ", target_weight=0.2)
                  for t in CODES]).to_csv(targets, index=False)
    with pytest.raises((ValueError, SystemExit)):
        backtest.main(["--strategy", "targets", "--targets", str(targets), "--prices", str(PX),
                       "--output", str(tmp_path/"out")])


def test_version_identifies_different_weights():
    prices = backtest.read_prices(PX).drop(columns="069500")
    x, y = [generate_targets(prices, DATES[-1:], invested=v) for v in (0.8, 0.8000004)]
    assert not x.target_weight.equals(y.target_weight)
    assert x.strategy_version.iloc[0] != y.strategy_version.iloc[0], (
        x.strategy_version.iloc[0], x.target_weight.max(), y.target_weight.max())


def test_no_stale_exposure_on_second_run(tmp_path):
    candidates = tmp_path / "candidate.csv"
    pd.DataFrame([dict(ticker=t, as_of="2026-10-23", passes=True, megacap_weight=0.25)
                  for t in CODES]).to_csv(candidates, index=False)
    out = tmp_path / "results"
    common = ["--settings", str(CFG), "--prices", str(PX), "--output", str(out),
              "--start", "2026-10-26", "--end", "2026-10-30"]
    backtest.main(common + ["--candidates", str(candidates)])
    assert (out/"exposure.csv").is_file()
    backtest.main(common)
    assert not (out/"exposure.csv").exists(), (out/"exposure.csv").read_text()


def test_integer_yyyymmdd_index():
    raw = pd.DataFrame([dict(Open=100, High=110, Low=100, Close=105, Volume=100)],
                       index=pd.Index([20261023]))
    result = FdrFetcher.transform_data(raw, A)
    assert str(result.data.date.iloc[0]) == "2026-10-23", result.data.date.iloc[0]


@pytest.mark.parametrize("ticker", [123456, "00593", "0138d0", "      "])
def test_price_schema_checker(ticker):
    df = pd.DataFrame([dict(date=MONDAY.date(), ticker=ticker, open=10, low=9, high=11,
                            close=10, volume=42, source="fake")])
    assert validate_prices(df), ticker


def test_gap_in_requested_span_without_sessions(tmp_path, monkeypatch):
    # 22일과 23일은 모두 거래일이다. 명령행에서 --sessions는 선택 인수다.
    bars = pd.DataFrame([dict(Open=100, High=101, Low=99, Close=100, Volume=2)],
                        index=pd.to_datetime(["2026-10-22"]))
    monkeypatch.setattr(FdrFetcher, "extract_data", staticmethod(lambda q: bars))
    monkeypatch.setattr(sys, "argv", ["fetch_prices.py", A, "--start", "2026-10-22",
                                     "--end", "2026-10-23", "--output", str(tmp_path)])
    try:
        fetch_prices.main()
    except SystemExit as exc:
        assert exc.code != 0
        return
    assert not list((tmp_path/"std").glob("*.parquet")), "23일 누락 시세가 저장됨"


def test_raw_and_std_after_interrupted_write(tmp_path, monkeypatch):
    from khuda_quant.data import storage
    def result(price):
        data = pd.DataFrame([dict(Open=price, High=price, Low=price, Close=price, Volume=100)],
                            index=DATES[-1:])
        return FdrFetcher.transform_data(data, A)
    std = save_prices(result(100), tmp_path, "sample.parquet")
    real = storage.pq.write_table
    def fail_on_std(table, path, **kw):
        if Path(path).parent == std.parent:
            raise OSError("표준본 쓰기 오류")
        return real(table, path, **kw)
    monkeypatch.setattr(storage.pq, "write_table", fail_on_std)
    with pytest.raises(OSError):
        save_prices(result(200), tmp_path, "sample.parquet")
    raw = tmp_path / "raw" / result(100).provider / "sample.parquet"
    assert pd.read_parquet(raw).Close.iloc[0] == pd.read_parquet(std).close.iloc[0]


@pytest.mark.parametrize("index", [[5930, 660], ["005930 ", "000660 "], ["005930", "000660"]])
def test_megacap_index_format(index):
    class Api:
        @staticmethod
        def get_etf_portfolio_deposit_file(ticker, day):
            return pd.DataFrame({"비중": [25, 15]}, index=index)
    table = KrxFetcher(Api).etf_pdf(A, "2026-10-23")
    w = megacap_weight(table)
    assert w == pytest.approx(0.4), (index, w)


@pytest.mark.parametrize("qty", [1.9, -0.1, True, "2.00", 2, "2"])
def test_daily_and_trading_agree_on_holdings(qty):
    table = pd.DataFrame([dict(pdno=A, hldg_qty=qty, ord_psbl_qty="1", evlu_amt="20000")])
    def read(parser):
        try:
            parsed = parser(table)
        except (TypeError, ValueError):
            return "invalid"
        return parsed[A]["qty"] if parser is parse_holdings and A in parsed else parsed.get(A, 0)
    trading, daily = read(parse_holdings), read(parse_positions)
    expected = "invalid" if isinstance(qty, (bool, float)) else 2
    assert trading == daily == expected, (qty, trading, daily)


@pytest.mark.parametrize("pair", [None, (5500, 7500), (5500, 11000), (5000, 5000),
                                  (5000, 7500), (10000, 20000)])
def test_roundtrip_on_stable_sample(flow, monkeypatch, pair):
    # 동일 종가와 목표로 직전 주에 이미 배분한 수량을 다음 주 시작 잔고로 넘긴다.
    # 시간과 시세를 고정하고 새 DB에서 한 번만 실행해 과거 이력 중복과 구분한다.
    px = backtest.read_prices(PX).loc["2026-10-26", list(WINNERS)].astype(int).to_dict()
    if pair:
        px = dict(zip(WINNERS, pair))
        original = KisDouble._price
        def fixed_price(self, ticker):
            return px[ticker] if ticker in px else original(self, ticker)
        monkeypatch.setattr(KisDouble, "_price", fixed_price)
    weights = {LOSER: 0, **dict.fromkeys(WINNERS, 0.4)}
    rows = plan_orders("previous", weights, {}, px, 2000000, 2000000)
    held = {r[2]: r[4] for r in rows if r[4]}
    cash = 2000000 - sum(q*px[t] for t, q in held.items())
    result = flow(held=held, cash=cash)
    plans = result.query("SELECT ticker,side,quantity,gate_result FROM order_plans ORDER BY rowid")
    assert result.status == "ok", (result.reason, held, cash, plans, result.broker.held)
    assert not result.broker.orders, plans


@pytest.mark.parametrize("first_save", [True, False])
def test_restore_pair_if_std_replace_fails(tmp_path, monkeypatch, first_save):
    def sample(price):
        bars = pd.DataFrame([dict(Open=price, High=price, Low=price, Close=price, Volume=1)],
                            index=DATES[-1:])
        return FdrFetcher.transform_data(bars, A)

    def files():
        return {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    if not first_save:
        save_prices(sample(100), tmp_path, "sample.parquet")
    previous = files()
    replace = Path.replace

    def interrupted(path, target):
        if Path(target) == tmp_path / "std" / "sample.parquet":
            raise OSError("표준본 교체 실패")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", interrupted)
    with pytest.raises(OSError, match="표준본 교체 실패"):
        save_prices(sample(200), tmp_path, "sample.parquet")
    assert files() == previous


def test_three_equal_weights_floor_and_keep_cash(flow, monkeypatch):
    monkeypatch.setattr(KisDouble, "_price", lambda self, ticker: 15500)
    weights = dict.fromkeys(CODES, 0.3)
    prices = dict.fromkeys(CODES, 15500)
    rows = plan_orders("previous", weights, {}, prices, 2_000_000, 2_000_000)
    held = {r[2]: r[4] for r in rows}
    # 600,000 / 15,500 = 38.7주 → 38주. 내림으로 남은 금액은 더 사지 않고 현금으로 둔다.
    assert sorted(held.values()) == [38, 38, 38]
    run = flow(held=held, cash=233_000, weights=weights)
    assert run.status == "ok", run.reason
    assert run.broker.held == held
    assert not run.broker.orders


@pytest.mark.parametrize("available, expected", [(0, 0), (1, 1), (39, 39)])
def test_real_exit_still_sells_up_to_available_quantity(available, expected):
    # 종목 편출로 목표가 0이 되면 잔여금으로 산 한 주까지 매도할 수 있다.
    rows = plan_orders("exit", {A: 0}, {A: 39}, {A: 15500}, 2_000_000,
                       1_395_500, sellable={A: available})
    assert all(row[3] == "sell" for row in rows)
    assert sum(row[4] for row in rows) == expected
