"""전략 백테스트. 프로젝트 폴더에서 uv run python jobs/backtest.py 로 실행."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from khuda_quant.backtest.metrics import summarize
from khuda_quant.backtest.run_bt import run_backtest
from khuda_quant.market_day import is_trading_day
from khuda_quant.strategy.universe import read_candidates, snapshot
from khuda_quant.strategy.core import check_targets, load_strategy


def read_prices(path):
    if path.is_dir():
        files = sorted(path.glob("*.parquet"))
        if not files:
            raise ValueError("표준 시세 폴더에 parquet 파일이 없습니다")
        raw = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
    else:
        raw = pd.read_csv(path, dtype={"ticker": str})
    raw["date"] = pd.to_datetime(raw.date, format="%Y-%m-%d")
    raw["close"] = pd.to_numeric(raw.close, errors="raise")
    return raw.pivot(index="date", columns="ticker", values="close").sort_index()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prices", type=Path, default=Path("examples/week2/prices.csv"))
    parser.add_argument("--start", default="2026-10-01")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--benchmark", default="069500")
    parser.add_argument("--strategy", default="momentum", choices=["momentum", "targets"])
    parser.add_argument("--candidates", type=Path, help="신호 기준일별 candidates.csv를 합친 표")
    parser.add_argument("--targets", type=Path, help="팀 전략 출력 CSV")
    parser.add_argument("--capital", type=int, default=2_000_000)
    parser.add_argument("--fee", type=float, default=0.0005)
    parser.add_argument("--output", type=Path, default=Path("output/week2"))
    args = parser.parse_args()
    if args.capital <= 0 or not 0 <= args.fee < 1:
        parser.error("초기 자본 또는 수수료 범위 오류")
    prices = read_prices(args.prices)
    start, end = pd.Timestamp(args.start), pd.Timestamp(args.end)
    dates = pd.date_range(min(prices.index.min(), start), end)
    required = pd.DatetimeIndex([d for d in dates if is_trading_day(d.date())], name="date")
    prices = prices.reindex(required)
    sessions = required[required >= start]
    if sessions.empty or not np.isfinite(prices).all().all() or (prices <= 0).any().any():
        parser.error("검증 기간과 과거 신호 계산 기간에 양수 종가가 모두 필요합니다")
    if args.benchmark not in prices:
        parser.error("시세 파일에 벤치마크 종가가 필요합니다")
    benchmark = prices.pop(args.benchmark).loc[sessions]
    candidates = read_candidates(args.candidates) if args.candidates else None
    if args.strategy == "targets":
        if not args.targets:
            parser.error("--strategy targets에는 --targets가 필요합니다")
        rows = pd.read_csv(args.targets, dtype={"ticker": str})
    else:
        rows = load_strategy(args.strategy)(prices, sessions, candidates=candidates)
    targets = check_targets(rows)
    if not targets.execution_date.isin(sessions).all() or not targets.as_of.isin(required).all():
        parser.error("목표 표의 기준일 또는 실행일을 입력 시세와 대조하세요")
    if any(set(g.ticker) != set(prices) for _, g in targets.groupby("execution_date")):
        parser.error("각 실행일마다 전체 후보의 비중(미편입은 0)을 명시하세요")
    exposure = []
    if candidates is not None:
        for day, group in targets.groupby("execution_date"):
            weights = group.set_index("ticker").target_weight
            info = snapshot(candidates, group.as_of.iloc[0], weights.index)
            if (weights[~info.passes] > 0).any():
                parser.error("거래대금 미통과 종목에 양의 목표 비중이 있습니다")
            exposure.append((day, weights.dot(info.megacap_weight)))
    daily = run_backtest(prices.loc[sessions], targets, args.capital, args.fee)
    daily["benchmark_close"] = benchmark
    args.output.mkdir(parents=True, exist_ok=True)
    if exposure:
        pd.DataFrame(exposure, columns=["execution_date", "target_megacap_weight"]).to_csv(
            args.output / "exposure.csv", index=False)
    targets.to_csv(args.output / "targets.csv", index=False)
    daily.to_csv(args.output / "daily.csv", float_format="%.8f")
    summarize(daily, prices.loc[sessions], args.capital).to_csv(args.output / "metrics.csv")
    print(f"{len(daily)} sessions, {targets.execution_date.nunique()} rebalances")
    print(f"final equity {daily.equity.iloc[-1]:,.4f} KRW, return {daily.equity.iloc[-1] / args.capital - 1:.4%}, fees {daily.fee.sum():,.4f} KRW")
    print(args.output.resolve())


if __name__ == "__main__":
    main()
