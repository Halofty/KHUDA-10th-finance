"""C3 중복 시세와 C7 운용 설정을 증권사 접속 없이 검증한다."""
from pathlib import Path

import pandas as pd
import pytest
import yaml

from jobs import backtest
from khuda_quant.kis.services import KisServices

ROOT = Path(__file__).resolve().parents[1]
PRICES = ROOT / "examples/week2/prices.csv"
MOCK = ROOT / "tests/fixtures/momentum_mock.yaml"


@pytest.mark.parametrize("conflict", [False, True])
def test_overlapping_parquet(tmp_path, conflict):
    bars = pd.DataFrame({"date": ["2026-10-01", "2026-10-02"], "ticker": "091160",
                         "close": [100, 101]})
    bars.to_parquet(tmp_path / "first.parquet")
    second = bars.iloc[1:].copy()
    if conflict:
        second["close"] = 102
    second.to_parquet(tmp_path / "second.parquet")
    if conflict:
        with pytest.raises(ValueError, match="2026-10-02 091160"):
            backtest.read_prices(tmp_path)
    else:
        assert backtest.read_prices(tmp_path)["091160"].tolist() == [100, 101]


def test_csv_duplicates_keep_distinct_tickers(tmp_path):
    path = tmp_path / "overlap.csv"
    path.write_text("date,ticker,close\n2026-10-01,091160,500\n"
                    "2026-10-01,091160,500.0\n2026-10-01,102970,300\n")
    assert backtest.read_prices(path).iloc[0].to_dict() == {"091160": 500, "102970": 300}


def test_default_settings_match_operations(tmp_path, monkeypatch):
    settings = yaml.safe_load(MOCK.read_text(encoding="utf-8"))
    strategy = settings["strategy"]
    strategy["tickers"] = ["117700", "091160"]
    strategy["params"] = {"lookback": 5, "top_n": 1, "invested": 0.6}
    strategy["version"] = "momentum-5-1-0.6-v1"
    settings.update(capital=1_000_000, fee_rate=0)
    config = tmp_path / "settings.yaml"
    config.write_text(yaml.safe_dump(settings), encoding="utf-8")
    monkeypatch.setattr(backtest, "DEFAULT_SETTINGS", config)
    backtest.main(["--prices", str(PRICES), "--output", str(tmp_path)])
    actual = pd.read_csv(tmp_path / "targets.csv", dtype={"ticker": str},
                         parse_dates=["as_of", "execution_date"])
    service = KisServices("demo", settings, broker=object())
    prices = backtest.read_prices(PRICES)[service.tickers]
    assert actual.execution_date.nunique() == 4
    for day, rows in actual.groupby("execution_date"):
        market = {"prices": prices.loc[prices.index < day]}
        expected = service.target_weights(market, day.date(), settings)
        pd.testing.assert_frame_equal(rows.reset_index(drop=True),
                                      expected.sort_values("ticker").reset_index(drop=True),
                                      check_dtype=False)
    daily = pd.read_csv(tmp_path / "daily.csv")
    assert daily.equity.iloc[0] == 1_000_000
    assert daily.fee.sum() == 0


def test_shared_candidate_file_filters_research_and_operations(tmp_path):
    settings = yaml.safe_load(MOCK.read_text(encoding="utf-8"))
    strategy = settings["strategy"]
    excluded = strategy["tickers"][0]
    candidates = tmp_path / "candidates.csv"
    prices = backtest.read_prices(PRICES)[strategy["tickers"]]
    pd.DataFrame([{"as_of": day.date().isoformat(), "ticker": ticker,
                   "passes": ticker != excluded, "megacap_weight": 0.1}
                  for day in prices.index for ticker in strategy["tickers"]]).to_csv(candidates, index=False)
    strategy["candidates_file"] = str(candidates)
    config = tmp_path / "settings.yaml"
    config.write_text(yaml.safe_dump(settings), encoding="utf-8")
    backtest.main(["--settings", str(config), "--prices", str(PRICES), "--output", str(tmp_path)])
    actual = pd.read_csv(tmp_path / "targets.csv", dtype={"ticker": str},
                         parse_dates=["as_of", "execution_date"])
    assert actual.loc[actual.ticker == excluded, "target_weight"].eq(0).all()
    service = KisServices("demo", settings, broker=object())
    for day, rows in actual.groupby("execution_date"):
        market = {"prices": prices.loc[prices.index < day]}
        expected = service.target_weights(market, day.date(), settings)
        pd.testing.assert_frame_equal(rows.reset_index(drop=True),
                                      expected.sort_values("ticker").reset_index(drop=True), check_dtype=False)


@pytest.mark.parametrize("invalid", [
    {"version": "wrong-version"},
    {"tickers": ["091160", "091160"]},
    {"tickers": ["091160", "999999"]},
])
def test_settings_mismatch_stops_run(tmp_path, invalid):
    config = tmp_path / "settings.yaml"
    settings = yaml.safe_load(MOCK.read_text(encoding="utf-8"))
    settings["strategy"].update(invalid)
    config.write_text(yaml.safe_dump(settings), encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        backtest.main(["--settings", str(config), "--prices", str(PRICES), "--output", str(tmp_path)])
    assert error.value.code == 2
    assert not (tmp_path / "daily.csv").exists()
