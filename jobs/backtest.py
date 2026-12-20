"""전략 백테스트. 프로젝트 폴더에서 uv run python jobs/backtest.py 로 실행."""
import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from khuda_quant.backtest.metrics import summarize
from khuda_quant.backtest.run_bt import run_backtest
from khuda_quant.market_day import is_trading_day
from khuda_quant.strategy.universe import configured_candidates_path, read_candidates, snapshot
from khuda_quant.strategy.core import check_targets, load_strategy

DEFAULT_SETTINGS = Path(__file__).resolve().parents[1] / "config" / "settings.yaml"


def read_prices(path, tickers=None):
    if path.is_dir():
        files = sorted(path.glob("*.parquet"))
        if not files:
            raise ValueError("표준 시세 폴더에 parquet 파일이 없습니다")
        raw = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
    else:
        raw = pd.read_csv(path, dtype={"ticker": str})
    if tickers is not None:
        raw = raw.loc[raw.ticker.isin(tickers)].copy()
        missing = sorted(set(tickers) - set(raw.ticker))
        if missing:
            raise ValueError(f"설정 종목 또는 벤치마크 시세 누락: {', '.join(missing)}")
    raw["date"] = pd.to_datetime(raw.date, format="%Y-%m-%d")
    raw["close"] = pd.to_numeric(raw.close, errors="raise")
    # 같은 날의 같은 종목이 여러 파일에 있어도 종가가 일치할 때만 합친다.
    raw = raw.drop_duplicates(["date", "ticker", "close"])
    conflict = raw.duplicated(["date", "ticker"], keep=False)
    if conflict.any():
        first = raw.loc[conflict].iloc[0]
        raise ValueError(f"중복 시세의 종가 불일치: {first.date:%Y-%m-%d} {first.ticker}")
    return raw.pivot(index="date", columns="ticker", values="close").sort_index()


def read_settings(path):
    settings = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(settings, dict):
        raise ValueError("설정 파일에 YAML 매핑이 필요합니다")
    if "strategy" not in settings:
        return settings
    strategy = settings["strategy"]
    if not isinstance(strategy, dict) or not strategy.get("name"):
        raise ValueError("strategy.name을 확인하세요")
    tickers = strategy.get("tickers")
    if (not isinstance(tickers, list) or not tickers
            or not all(isinstance(t, str) and re.fullmatch(r"[A-Z0-9]{6}", t) for t in tickers)
            or len(set(tickers)) != len(tickers)):
        raise ValueError("strategy.tickers에 중복 없는 6자리 종목코드를 문자열로 입력하세요")
    if not isinstance(strategy.get("params", {}), dict):
        raise ValueError("strategy.params는 YAML 매핑이어야 합니다")
    return settings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, help="리밸런싱과 공유할 YAML 설정 (기본 config/settings.yaml)")
    parser.add_argument("--prices", type=Path, default=Path("examples/week2/prices.csv"))
    parser.add_argument("--start", default="2026-10-01")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--benchmark", default="069500")
    parser.add_argument("--strategy", help="전략 이름 또는 외부 비중표 재생용 targets")
    parser.add_argument("--candidates", type=Path, help="신호 기준일별 candidates.csv를 합친 표")
    parser.add_argument("--targets", type=Path, help="팀 전략 출력 CSV")
    parser.add_argument("--capital", type=int)
    parser.add_argument("--fee", type=float)
    parser.add_argument("--output", type=Path, default=Path("output/week2"))
    args = parser.parse_args(argv)
    path = args.settings or DEFAULT_SETTINGS
    try:
        settings = read_settings(path)
    except (OSError, ValueError, yaml.YAMLError) as error:
        parser.error(f"{path}: {error}")
    strategy = settings.get("strategy", {})
    if not strategy and args.settings is not None:
        parser.error("지정한 설정 파일에 strategy가 없습니다")
    if args.capital is None:
        args.capital = settings.get("capital", 2_000_000)
    if args.fee is None:
        args.fee = settings.get("fee_rate", 0.0005)
    if (type(args.capital) is not int or args.capital <= 0
            or type(args.fee) not in (int, float) or not 0 <= args.fee < 1):
        parser.error("초기 자본 또는 수수료 범위 오류")
    if args.strategy == "targets" and args.settings is None:
        # 기존 독립 CSV 재생은 운용 종목과 버전에 구속되지 않는다.
        strategy = {}
    elif strategy and args.strategy not in (None, "targets", strategy["name"]):
        parser.error("--strategy와 설정의 strategy.name이 일치하지 않습니다")
    tickers = strategy.get("tickers")
    try:
        prices = read_prices(args.prices, [*tickers, args.benchmark] if tickers else None)
    except ValueError as error:
        parser.error(str(error))
    start, end = pd.Timestamp(args.start), pd.Timestamp(args.end)
    dates = pd.date_range(min(prices.index.min(), start), end)
    required = pd.DatetimeIndex([d for d in dates if is_trading_day(d.date())], name="date")
    prices = prices.reindex(required)
    sessions = required[required >= start]
    if sessions.empty or not np.isfinite(prices).all().all() or (prices <= 0).any().any():
        parser.error("검증 기간과 과거 신호 계산 기간에 양수 종가가 모두 필요합니다")
    if args.benchmark not in prices:
        parser.error("시세 파일에 벤치마크 종가가 필요합니다")
    benchmark = prices.loc[sessions, args.benchmark]
    prices = prices[tickers] if tickers else prices.drop(columns=args.benchmark)
    try:
        configured = strategy.get("candidates_file")
        configured_candidates = configured_candidates_path(configured) if configured is not None else None
        if configured_candidates and args.candidates and configured_candidates.resolve() != args.candidates.resolve():
            parser.error("--candidates와 설정의 strategy.candidates_file이 일치하지 않습니다")
        candidate_path = args.candidates or configured_candidates
        candidates = read_candidates(candidate_path) if candidate_path is not None else None
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.error(str(error))
    if args.strategy == "targets":
        if not args.targets:
            parser.error("--strategy targets에는 --targets가 필요합니다")
        rows = pd.read_csv(args.targets, dtype={"ticker": str})
    else:
        name = strategy.get("name", args.strategy or "momentum")
        params = strategy.get("params", {})
        if "candidates" in params:
            parser.error("후보 표는 --candidates로 지정하세요")
        print(f"strategy={name}, source={path if strategy else 'example defaults'}, "
              f"tickers={list(prices)}, params={params}")
        try:
            rows = load_strategy(name)(prices, sessions, candidates=candidates, **params)
        except (TypeError, ValueError) as error:
            parser.error(str(error))
    try:
        targets = check_targets(rows)
    except ValueError as error:
        parser.error(str(error))
    version = strategy.get("version")
    if version is not None and not targets.strategy_version.eq(version).all():
        parser.error(f"설정의 strategy.version({version})과 생성된 전략 버전이 다릅니다")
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
    # 출력 폴더를 재사용해도 이전 실행의 선택 결과가 남지 않게 한다.
    previous = args.output / "exposure.csv"
    if not exposure and previous.is_file():
        with previous.open(encoding="utf-8-sig") as stream:
            generated = stream.readline().strip() == "execution_date,target_megacap_weight"
        if generated:
            previous.unlink()
    print(f"{len(daily)} sessions, {targets.execution_date.nunique()} rebalances")
    print(f"final equity {daily.equity.iloc[-1]:,.4f} KRW, return {daily.equity.iloc[-1] / args.capital - 1:.4%}, fees {daily.fee.sum():,.4f} KRW")
    print(args.output.resolve())


if __name__ == "__main__":
    main()
