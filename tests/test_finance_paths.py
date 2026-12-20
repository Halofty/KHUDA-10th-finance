"""외부 접속 없이 데이터, 전략, 연구 장부, 정수 주 계획과 잔고 대조를 확인한다."""
from decimal import Decimal
from pathlib import Path
import random

import pandas as pd
import pyarrow.parquet as pq
import pytest

from jobs import backtest
from khuda_quant.backtest.metrics import summarize
from khuda_quant.backtest.run_bt import run_backtest
from khuda_quant.data.fetchers import FdrFetcher
from khuda_quant.data.krx_fetchers import read_vkospi, verify_turnover
from khuda_quant.data.storage import save_prices
from khuda_quant.data.validators import validate_prices
from khuda_quant.execution.order_planner import plan_orders
from khuda_quant.execution.reconcile import compare_positions
from khuda_quant.strategy.core import check_targets
from khuda_quant.strategy.momentum import generate_targets
from khuda_quant.strategy.universe import read_candidates, snapshot

ROOT = Path(__file__).resolve().parents[1]
TICKERS = ("005930", "0138D0", "102970")
DAYS = pd.to_datetime(["2026-10-21", "2026-10-22", "2026-10-23"])


def raw():
    return pd.DataFrame({"Open": [101, 102, 103], "High": [110]*3,
                         "Low": [90]*3, "Close": [103, 104, 105],
                         "Volume": [0, 10, 20]}, index=DAYS)


@pytest.mark.parametrize("ticker", TICKERS)
@pytest.mark.parametrize("reverse", [True, False])
def test_fdr_to_storage_to_research(tmp_path, ticker, reverse):
    data = raw().iloc[::-1] if reverse else raw()
    result = FdrFetcher.transform_data(data, ticker)
    assert validate_prices(result.data, DAYS) == []
    file = save_prices(result, tmp_path, "p.parquet")
    meta = pq.read_metadata(file).metadata
    assert meta[b"source"].decode() == result.provider and meta[b"collected_at"]
    assert meta[b"schema_version"] == b"1"
    assert backtest.read_prices(file.parent)[ticker].tolist() == [103, 104, 105]
    pd.testing.assert_frame_equal(pd.read_parquet(tmp_path / "raw" / result.provider / file.name),
                                  data, check_freq=False)


@pytest.mark.parametrize("field,value", [
    ("Open", 0), ("Open", float("nan")), ("Close", -1), ("High", 99),
    ("Low", 110), ("Volume", -1), ("Volume", float("inf")), ("Close", "잘못된 시세")])
def test_bad_ohlcv(field, value):
    data = raw().astype(object)
    data.loc[DAYS[1], field] = value
    assert validate_prices(FdrFetcher.transform_data(data, TICKERS[0]).data, DAYS)


@pytest.mark.parametrize("how,expected", [("min", 100), ("median", 200), ("mean", 300)])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_turnover_filter(how, expected, delta):
    data = pd.DataFrame({"traded_value": [100, 600, 200, 10**10]},
                        index=DAYS.append(pd.to_datetime(["2026-10-26"])))
    assert verify_turnover(data, DAYS[::-1], expected+delta, how, DAYS[-1]) == (expected, delta <= 0)


@pytest.mark.parametrize("dates", [[], [DAYS[0]]*2, [None], ["2026-10-20"], ["2026-10-26"]])
def test_bad_sessions(dates):
    bars = pd.DataFrame({"traded_value": [100, 200, 300]}, index=DAYS)
    with pytest.raises(ValueError):
        verify_turnover(bars, dates, 1, "mean", DAYS[-1])


@pytest.mark.parametrize("bad", [0, -1, "bad", "NaN", "inf"])
def test_vkospi_invalid(tmp_path, bad):
    file = tmp_path / "v.csv"
    file.write_text(f"date,close\n2026-10-22,19\n2026-10-23,{bad}\n")
    with pytest.raises(ValueError):
        read_vkospi(file, "2026-10-21", "2026-10-23")


@pytest.mark.parametrize("bad", ["Falsee,0.1", "True,-0.01", "True,1.01", "True,inf", ",0.4"])
def test_invalid_candidate_before_strategy(tmp_path, bad):
    file = tmp_path / "c.csv"
    file.write_text("ticker,as_of,passes,megacap_weight\n005930,2026-10-23," + bad + "\n")
    with pytest.raises(ValueError):
        read_candidates(file)


@pytest.mark.parametrize("day,signal", [("2026-10-06", "2026-10-02"),
                                        ("2026-10-12", "2026-10-08"),
                                        ("2026-10-19", "2026-10-16"),
                                        ("2026-10-26", "2026-10-23")])
@pytest.mark.parametrize("top_n", [1, 2, 3])
def test_momentum_no_lookahead(day, signal, top_n):
    px = backtest.read_prices(ROOT / "examples/week2/prices.csv").drop(columns="069500")
    sessions = pd.to_datetime([day])
    signal_index = px.index.get_loc(signal)
    # 독립적인 종가 비율 계산. 실행일 이후 가격을 바꾸고 열 순서를 뒤집어도 같은 결과여야 한다.
    ratio = {t: Decimal(str(px.loc[signal, t])) / Decimal(str(px.iloc[signal_index-20][t])) for t in px}
    winners = sorted(px, key=lambda t: (-ratio[t], t))[:top_n]
    for frame in (px, px.iloc[:, ::-1].copy()):
        if frame is not px:
            frame.loc[day:, :] = 1
        rows = check_targets(generate_targets(frame, sessions, top_n=top_n))
        assert set(rows.as_of) == {pd.Timestamp(signal)}
        assert rows.set_index("ticker").target_weight.to_dict() == {
            t: 0.8/top_n if t in winners else 0 for t in px}


def test_tie_break_and_as_of(tmp_path):
    tickers = list(reversed(TICKERS))
    px = pd.DataFrame(100, index=DAYS, columns=tickers)
    file = tmp_path / "c.csv"
    pd.DataFrame([dict(as_of=day, ticker=t, passes=t != excluded, megacap_weight=0.1)
                  for day, excluded in [("2026-10-23", "005930"), ("2026-10-26", "0138D0")]
                  for t in tickers]).to_csv(file, index=False)
    table = read_candidates(file)
    assert not snapshot(table, DAYS[-1], tickers).at["005930", "passes"]
    out = generate_targets(px, pd.to_datetime(["2026-10-26"]), candidates=table, lookback=2, top_n=1)
    assert out.loc[out.target_weight > 0, "ticker"].tolist() == ["0138D0"]


@pytest.mark.parametrize("seed", range(20))
def test_ledger_crosscheck(seed):
    # 매일 현금은 전일 잔액에 매도 대금을 더하고 매수 대금·양방향 수수료를 차감해 다시 계산한다.
    rng = random.Random(20261220 + seed)
    days = pd.bdate_range("2026-11-02", periods=15)
    prices = pd.DataFrame({t: [5*rng.randrange(1000, 20000) for d in days] for t in TICKERS}, index=days)
    capital = rng.choice([10000, 500000, 2000000])
    fee = rng.choice([0, 0.0005, 0.001])
    patterns = [(0.4, 0.4, 0), (0, 0.2, 0.6), (0, 0, 0), (1, 0, 0), (0.6, 0, 0.4)]
    rows = [dict(execution_date=d, ticker=t, target_weight=w)
            for d in days[::3] for t, w in zip(TICKERS, rng.choice(patterns))]
    daily = run_backtest(prices, pd.DataFrame(rows), capital, fee)
    daily["benchmark_close"] = prices[TICKERS[0]]
    cash = prev = peak = Decimal(capital)
    held = dict.fromkeys(TICKERS, 0)
    total_fee = drawdown = turnover = Decimal(0)
    for day, row in daily.iterrows():
        q = {t: int(row[t]) for t in TICKERS}
        assert min(q.values()) >= 0 and (day in days[::3] or q == held)
        value = {t: (q[t]-held[t])*int(prices.at[day, t]) for t in TICKERS}
        gross = sum(map(abs, value.values()))
        paid = Decimal(gross)*Decimal(str(fee))
        total_fee += paid
        turnover += Decimal(gross)/prev
        cash -= sum(value.values()) + paid
        assert cash >= 0
        equity = cash + sum(q[t]*int(prices.at[day, t]) for t in TICKERS)
        peak = max(peak, equity)
        drawdown = min(drawdown, equity/peak-1)
        assert (row.cash, row.fee, row.equity) == pytest.approx(
            (float(cash), float(paid), float(equity)), rel=0, abs=1e-6)
        held, prev = q, equity
    metrics = summarize(daily, prices, capital)
    for name, value in [("max_drawdown", drawdown), ("gross_turnover", turnover),
                        ("fees_krw", total_fee), ("return", equity/capital-1)]:
        assert metrics[name] == pytest.approx(float(value), abs=1e-8)


@pytest.mark.parametrize("seed", range(20))
def test_random_plan_invariants(seed):
    # 20개 고정 시드 × 500개 포트폴리오. 입력 순서, 예산, 매도 가능량, 매매 방향 검사.
    rng = random.Random(20261220 + seed)
    for case in range(500):
        tickers = [f"{i:06d}" for i in range(1, rng.randint(2, 9))]
        cash = rng.randint(0, 5000000)
        prices = {t: 5*rng.randint(100, 90000) for t in tickers}
        held = {t: rng.randint(0, 70) for t in tickers}
        sellable = {t: rng.randint(0, held[t]) for t in tickers}
        cuts = sorted([0] + [rng.randint(0, 10000) for _ in tickers])
        weights = {t: (b-a)/10000 for t, a, b in zip(tickers, cuts, cuts[1:])}
        equity = cash + sum(prices[t]*held[t] for t in tickers)
        buffer = rng.choice([0, 0.01, 0.1])
        def run(mapping):
            rows = plan_orders("case", mapping, held, prices, equity, cash,
                               buffer=buffer, sellable=sellable)
            return [r[2:] for r in rows]
        plan = run(weights)
        assert plan == run(dict(reversed(list(weights.items())))), (seed, case)
        assert len(set(r[0] for r in plan)) == len(plan)
        spent = 0
        for t, side, qty, limit in plan:
            assert isinstance(qty, int) and qty >= 0 and limit is None
            gap = Decimal(equity)*Decimal(str(weights[t]))/prices[t] - held[t]
            if side == "sell":
                assert not spent and qty <= sellable[t] and gap < 0
            else:
                assert side == "buy" and gap > 0 and qty <= int(gap)+1
                spent += prices[t]*qty
        assert spent <= Decimal(cash)*(1-Decimal(str(buffer))), (seed, case, spent, cash, buffer)


@pytest.mark.parametrize("tick,limit", [(5, 15003), (10, 12343), (1, 10000)])
def test_tick_rounding(tick, limit):
    a, b = TICKERS[:2]
    rows = plan_orders("r", {a: 0.5, b: 0}, {b: 10}, {a: 10000, b: 10000}, 500000, 400000,
                       limit_prices={a: limit, b: limit}, tick_sizes={a: tick, b: tick})
    assert [r[3] for r in rows] == ["sell", "buy"]
    assert rows[0][5] == -(-limit//tick)*tick and rows[1][5] == limit//tick*tick
    assert rows[1][4]*rows[1][5] <= 400000


@pytest.mark.parametrize("seed", range(10))
def test_position_diff(seed):
    rng = random.Random(seed)
    before = {t: rng.randrange(50) for t in TICKERS[:2]}
    after = {t: rng.randrange(50) for t in TICKERS[1:]}
    diff = compare_positions(before, after)
    expected = {t: after.get(t, 0)-before.get(t, 0) for t in set(before)|set(after)}
    assert dict(zip(diff.ticker, diff.difference)) == {t: n for t, n in expected.items() if n}
