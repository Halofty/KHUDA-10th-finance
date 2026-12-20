"""uv run --locked python -m pytest -v tests/test_three_weeks.py -s
가상 12월 시세와 저장소의 10월 예시만 사용한다. 외부 주문·인증·네트워크 없음.
"""
from pathlib import Path

import pandas as pd
import pytest
import yaml

from jobs import backtest
from khuda_quant.kis.services import KisServices
from khuda_quant.market_day import is_trading_day
from khuda_quant.strategy.momentum import generate_targets

ROOT = Path(__file__).resolve().parents[1]
CFG = ROOT / "tests/fixtures/momentum_mock.yaml"
TICKERS = ["091160", "102970", "117700"]
DAYS = pd.to_datetime(["2026-12-07", "2026-12-14", "2026-12-21"])
SIGNALS = pd.to_datetime(["2026-12-04", "2026-12-11", "2026-12-18"])


def data():
    dates = pd.DatetimeIndex([d for d in pd.date_range("2026-11-02", "2026-12-24")
                              if is_trading_day(d.date())], name="date")
    prices = pd.DataFrame(10000, index=dates, columns=TICKERS)
    for i, day in enumerate(SIGNALS):
        prices.loc[day, :] = [12000, 11000, 9000][i:] + [12000, 11000, 9000][:i]
    return prices


def run(tmp_path, prices, *args, folder="out"):
    path = tmp_path / "prices.csv"
    prices.assign(**{"069500": 20000}).rename_axis(columns="ticker").stack().rename(
        "close").reset_index().to_csv(path, index=False)
    out = tmp_path / folder
    backtest.main(["--prices", str(path), "--settings", str(CFG), "--output", str(out),
                   "--start", "2026-12-07", "--end", "2026-12-24", *args])
    return out


@pytest.mark.parametrize("day", DAYS)
def test_01_no_future(day):
    p = data()
    before = generate_targets(p, [day])
    p.loc[day:, TICKERS[0]] = 999999
    pd.testing.assert_frame_equal(before, generate_targets(p, [day]))


def test_02_operations(tmp_path):
    p = data()
    cfg = yaml.safe_load(CFG.read_text(encoding="utf-8"))
    service = KisServices("demo", cfg, broker=object())
    out = run(tmp_path, p)
    rows = pd.read_csv(out / "targets.csv", dtype={"ticker": str},
                       parse_dates=["execution_date", "as_of"])
    assert sorted(rows.execution_date.unique()) == list(DAYS)
    for i, (day, signal) in enumerate(zip(DAYS, SIGNALS)):
        bt = rows[rows.execution_date == day].set_index("ticker")
        op = service.target_weights({"prices": p.loc[:signal]}, day.date(), cfg).set_index("ticker")
        # 두 경로가 같은 함수를 호출하므로 미리 정해 둔 기대값과도 대조한다.
        weights = [[.4, .4, 0], [.4, 0, .4], [0, .4, .4]][i]
        for table in (bt, op):
            assert table.loc[TICKERS, "target_weight"].tolist() == pytest.approx(weights)
            assert table.as_of.eq(signal).all() and table.execution_date.eq(day).all()
            assert table.strategy_version.eq(cfg["strategy"]["version"]).all()
    ledger = pd.read_csv(out / "daily.csv", index_col="date")
    # 같은 가격, 수수료 0, 즉시 전량 체결이라는 동일 조건에서만 주문 수량도 대조한다.
    zero = run(tmp_path, p, "--fee", "0", folder="zero")
    zero_ledger = pd.read_csv(zero / "daily.csv", index_col="date", parse_dates=["date"])
    held = dict.fromkeys(TICKERS, 0)
    cash = 2000000
    for day in DAYS:
        px = p.loc[day].to_dict()
        market = {"prices": p.loc[p.index < day], "quotes": {t: {"price": px[t]} for t in TICKERS}}
        targets = service.target_weights(market, day.date(), cfg).to_dict("records")
        for side in ("sell", "buy"):
            account = {"positions": held.copy(), "sellable": held.copy(),
                       "market_values": {t: px[t] * held[t] for t in TICKERS},
                       "cash_available": cash}
            for plan in service.order_plans(targets, market, account, cfg, side=side):
                t = plan["ticker"]
                qty = plan["quantity"] * (1 if side == "buy" else -1)
                held[t] += qty
                cash -= qty * px[t]
        assert held == zero_ledger.loc[day, TICKERS].to_dict()
        assert cash == pytest.approx(zero_ledger.loc[day, "cash"])
    assert len(ledger) == 14
    assert ledger.loc["2026-12-07", TICKERS].tolist() == [80, 80, 0]
    assert ledger.loc["2026-12-07", "cash"] == pytest.approx(399200)


def test_03_holidays():
    p = backtest.read_prices(ROOT / "examples/week2/prices.csv")[TICKERS]
    rows = generate_targets(p, pd.to_datetime(["2026-10-06", "2026-10-07", "2026-10-12"]))
    pairs = rows[["as_of", "execution_date"]].drop_duplicates()
    assert pairs.astype(str).values.tolist() == [["2026-10-02", "2026-10-06"],
                                                  ["2026-10-08", "2026-10-12"]]


@pytest.mark.parametrize("cash", [1, 9999])
def test_04_cash(tmp_path, cash):
    daily = pd.read_csv(run(tmp_path, data(), "--capital", str(cash)) / "daily.csv")
    assert daily[TICKERS + ["fee"]].eq(0).all().all()
    assert daily[["cash", "equity"]].eq(cash).all().all()


def test_05_tie():
    p = data()
    p.loc[:, :] = 10000
    for frame in [p, p.iloc[:, ::-1]]:
        rows = generate_targets(frame, DAYS)
        for _, group in rows.groupby("execution_date"):
            assert set(group.loc[group.target_weight > 0, "ticker"]) == set(TICKERS[:2])


@pytest.mark.parametrize("rate", [0, 0.0005, 0.01, 0.9])
def test_06_fees(tmp_path, rate):
    p = data()
    daily = pd.read_csv(run(tmp_path, p, "--fee", str(rate)) / "daily.csv",
                        index_col="date", parse_dates=["date"])
    held, cash = pd.Series(0, index=TICKERS), 2000000
    for day, row in daily.iterrows():
        change = row[TICKERS] - held
        fee = (change.abs() * p.loc[day]).sum() * rate
        cash -= (change * p.loc[day]).sum() + fee
        held = row[TICKERS]
        assert row.fee == pytest.approx(fee, abs=1e-5)
        assert cash >= -1e-5 and row.cash == pytest.approx(cash, abs=1e-5)
        assert row.equity == pytest.approx(cash + held.dot(p.loc[day]), abs=1e-5)


@pytest.mark.parametrize("day", ["2026-12-04", "2026-12-14", "2026-12-24"])
def test_07_missing(tmp_path, day, capsys):
    p = data().astype(float)
    p.loc[day, TICKERS[1]] = float("nan")
    with pytest.raises(SystemExit) as exc:
        run(tmp_path, p)
    assert exc.value.code == 2 and "양수 종가" in capsys.readouterr().err
    assert not (tmp_path / "out/daily.csv").exists()


def test_08_repeat(tmp_path):
    out = run(tmp_path, data())
    names = ["daily.csv", "targets.csv", "metrics.csv"]
    expected = [(out / name).read_bytes() for name in names]
    run(tmp_path, data())
    assert expected == [(out / name).read_bytes() for name in names]
