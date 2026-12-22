"""거래일 계산과 systemd ExecCondition의 실행 조건·건너뜀 기록을 담당한다.

python -m khuda_quant.market_day rebalance|daily: 0=실행, 1=건너뜀, 255=설정 오류.
KST 거래일과 리밸런싱 시간대를 확인하고, 실전 환경에서는 KIS 개장일도 조회한다.
실전 조회 결과는 계좌별 SQLite에 날짜당 한 번 보존하며, 실패·불일치 시 건너뜀을 기록한다.
모의 환경의 KIS 개장일 API는 지원되지 않으므로 확인된 휴장일 파일을 사용한다.
리밸런싱은 현재 전략과 일일 점검이 사용하는 그 주 첫 거래일에 실행한다.
"""

import argparse
from collections.abc import Mapping
from contextlib import closing
from datetime import date, datetime, time, timedelta
import os
from pathlib import Path
import tomllib
from uuid import uuid4
from zoneinfo import ZoneInfo

import yaml

from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import db
from khuda_quant.store.locking import execution_lock


# 현재 작업 폴더 대신 이 소스 파일의 위치를 기준으로 프로젝트의 설정 파일을 찾는다.
# __file__은 이 파일의 경로이며, parents[2]는 src 위의 프로젝트 폴더다.
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALENDAR_PATH = ROOT / "config" / "krx_holidays.toml"
KST = ZoneInfo("Asia/Seoul")
KIS_ENV = {"paper": "demo", "live": "real"}


def _load_calendar(path: str | Path) -> tuple[set[int], set[date], date]:
    """잘못된 설정은 평일을 거래일로 간주하지 않고 즉시 거부한다."""
    # tomllib은 TOML 설정을 딕셔너리로 읽는다. rb는 이 함수가 요구하는 바이너리 읽기 모드다.
    # with 블록이 끝나면 설정 파일은 자동으로 닫힌다.
    with Path(path).open("rb") as calendar_file:
        calendar = tomllib.load(calendar_file)
    years, closed = calendar.get("covered_years"), calendar.get("closed")
    # 지원 연도는 비어 있지 않은 정수 목록이어야 한다. 실제 날짜에 가능한 연도만 허용한다.
    # type(year) is int로 검사해 Python에서 정수처럼 취급되는 True/False도 제외한다.
    if (
        not isinstance(years, list)
        or not years
        or any(type(year) is not int or not 1 <= year <= 9999 for year in years)
    ):
        raise ValueError("covered_years에는 지원하는 연도 목록이 필요합니다")
    # 마지막 연도의 일부만 확인했다면 종료 날짜를 지정한다. 기존 설정은 연말까지 지원한다.
    covered_through = calendar.get("covered_through", date(max(years), 12, 31))
    if type(covered_through) is not date or covered_through.year != max(years):
        raise ValueError("covered_through는 마지막 지원 연도의 따옴표 없는 TOML 날짜여야 합니다")
    # "2026-01-01" 같은 문자열이나 시각이 포함된 값은 date와 다르므로 설정 오류로 처리한다.
    if not isinstance(closed, list) or any(type(day) is not date for day in closed):
        raise ValueError("closed에는 따옴표 없는 TOML 날짜 목록이 필요합니다")
    # set은 중복을 제거하므로, 변환 전후 개수가 다르면 같은 값이 두 번 등록된 것이다.
    if len(set(years)) != len(years) or len(set(closed)) != len(closed):
        raise ValueError("연도와 휴장일은 중복해서 등록할 수 없습니다")
    # weekday()는 월요일=0, 일요일=6이다. 주말은 별도로 판단하므로 휴장일 목록에서는 제외한다.
    if any(day.year not in years or day > covered_through or day.weekday() >= 5 for day in closed):
        raise ValueError("closed에는 지원 범위의 평일 휴장일만 등록합니다")
    # 반환값을 set으로 만들면 이후에 '이 날짜가 휴장일에 포함되는가'를 빠르게 확인할 수 있다.
    return set(years), set(closed), covered_through


def _check_coverage(day: date, years: set[int], covered_through: date) -> None:
    # datetime은 시각까지 포함해 휴장일의 date와 비교 결과가 달라질 수 있어 명시적으로 거부한다.
    if type(day) is not date:
        raise TypeError("날짜는 datetime.date로 전달해야 합니다")
    # 주말이라도 확인한 날짜 범위를 벗어나면 거래일 계산을 중단한다.
    if day.year not in years:
        raise LookupError(f"{day.year}년 휴장일 목록이 없습니다")
    if day > covered_through:
        raise LookupError(f"{day} 휴장일 목록은 지원 범위({covered_through}까지)를 벗어납니다")


def is_trading_day(day: date, *, calendar_path: str | Path = DEFAULT_CALENDAR_PATH) -> bool:
    """지원 범위에서 주말과 등록된 휴장일을 제외한다."""
    # * 뒤의 calendar_path는 이름을 지정해 전달하는 선택 인자다. 테스트용 설정도 넣을 수 있다.
    years, closed, covered_through = _load_calendar(calendar_path)
    _check_coverage(day, years, covered_through)
    # 평일이고 휴장일 목록에도 없을 때만 True(거래일)를 반환한다.
    return day.weekday() < 5 and day not in closed


def next_trading_day(day: date, *, calendar_path: str | Path = DEFAULT_CALENDAR_PATH) -> date:
    """입력 날짜 다음 날부터 찾는다. 지원 범위를 벗어나면 멈춘다."""
    # 탐색하는 동안 설정 파일을 반복해서 읽지 않도록 연도와 휴장일을 한 번만 불러온다.
    years, closed, covered_through = _load_calendar(calendar_path)
    _check_coverage(day, years, covered_through)
    while True:
        # 입력 당일은 제외하고 하루씩 이동하며, 처음 만나는 거래일에서 탐색을 끝낸다.
        day += timedelta(days=1)
        # 하루를 이동할 때마다 해당 날짜의 휴장일 자료가 확인되었는지 검사한다.
        _check_coverage(day, years, covered_through)
        if day.weekday() < 5 and day not in closed:
            return day


def rebalance_cadence(settings) -> str:
    """설정의 strategy.params.rebalance. daily가 아니면 주간(그 주 첫 거래일)이다. 전략·예약 조건·일일 점검이 같은 값을 본다."""
    strategy = settings.get("strategy") if isinstance(settings, Mapping) else None
    params = strategy.get("params") if isinstance(strategy, Mapping) else None
    return "daily" if isinstance(params, Mapping) and params.get("rebalance") == "daily" else "weekly"


def is_rebalance_day(day: date, *, calendar_path=DEFAULT_CALENDAR_PATH, cadence="weekly") -> bool:
    """주간 전략의 실행일은 그 주(월~금)의 첫 거래일이다. cadence가 daily면 모든 거래일이다."""
    if not is_trading_day(day, calendar_path=calendar_path):
        return False
    if cadence == "daily":
        return True
    for offset in range(1, day.weekday() + 1):
        earlier = day - timedelta(days=offset)
        if earlier.year == day.year and is_trading_day(earlier, calendar_path=calendar_path):
            return False
    return True


def parse_order_window(value) -> tuple[time, time]:
    """설정에서 시간대 없는 시작·종료 시각을 읽는다."""
    if not isinstance(value, str):
        raise ValueError("order_window 문자열이 필요합니다")
    start, end = (time.fromisoformat(part.strip()) for part in value.split("~"))
    if start.tzinfo is not None or end.tzinfo is not None or start >= end:
        raise ValueError("유효한 주문 가능 시간대가 필요합니다")
    return start, end


def check_execution(job, now, settings, connection, holiday_check, holiday_lock_path, *,
                    calendar_path=DEFAULT_CALENDAR_PATH, stop_path=ROOT / "STOP", require_kis_check=True):
    """예약 작업의 실행 가능 여부와 SQLite에 남길 이유 코드를 반환한다."""
    day = now.date()
    try:
        if not is_trading_day(day, calendar_path=calendar_path):
            return 1, "NON_TRADING_DAY"
        if job == "rebalance" and not is_rebalance_day(day, calendar_path=calendar_path, cadence=rebalance_cadence(settings)):
            return 1, "NOT_REBALANCE_DAY"
    except LookupError:
        return 255, "HOLIDAY_YEAR_UNSUPPORTED"
    except (OSError, ValueError, TypeError):
        return 255, "CALENDAR_INVALID"
    if job == "rebalance":
        if os.path.lexists(stop_path):
            return 1, "STOP_FILE"
        try:
            start, end = parse_order_window(settings["order_window"])
        except (KeyError, ValueError):
            return 255, "ORDER_WINDOW_UNSET"
        if not start <= now.time() < end:
            return 1, "OUTSIDE_ORDER_WINDOW"

    # 모의 계좌는 개장일 조회를 지원하지 않는다. 달력·시간·STOP을 검증한 결과만 사용한다.
    # 실제 KIS로 확인하지 않은 개장 여부를 market_day_checks에 저장하지 않는다.
    if not require_kis_check:
        return 0, None

    # 두 timer나 수동 점검이 겹쳐도 KIS에는 성공한 날짜의 조회를 반복하지 않는다.
    with execution_lock(holiday_lock_path) as acquired:
        if not acquired:
            return 1, "HOLIDAY_CHECK_LOCKED"
        is_open = db.market_open_on(connection, day)
        if is_open is None:
            try:
                is_open = holiday_check(day)
                if type(is_open) is not bool:
                    raise ValueError
            except Exception:
                return 1, "KIS_HOLIDAY_UNAVAILABLE"
            db.save_market_open(connection, day, is_open, now)
        if not is_open:
            return 1, "KIS_HOLIDAY_MISMATCH"
    return 0, None


def main(argv=None, *, clock=lambda: datetime.now(KST), holiday_check=None, notifier=None):
    parser = argparse.ArgumentParser(description="예약 작업의 거래일·시간·KIS 개장일 확인")
    parser.add_argument("job", choices=("rebalance", "daily"))
    parser.add_argument("--env", choices=KIS_ENV, default="paper")
    parser.add_argument("--settings", type=Path, default=ROOT / "config" / "settings.yaml")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--calendar", type=Path, default=DEFAULT_CALENDAR_PATH)
    parser.add_argument("--stop-path", type=Path, default=ROOT / "STOP")
    args = parser.parse_args(argv)

    now = clock()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("시간대가 있는 시각을 사용하세요")
    now = now.astimezone(KST)
    db_path = args.db or ROOT / "data" / f"operations-{args.env}.sqlite3"
    settings, error = {}, None
    try:
        settings = yaml.safe_load(args.settings.read_text(encoding="utf-8")) or {}
        if not isinstance(settings, Mapping):
            raise ValueError
        notifier = Notifier(settings.get("notify")) if notifier is None else notifier
        if settings.get("paper_only") and args.env == "live":
            error = "PAPER_ONLY_SETTINGS"
    except (OSError, ValueError, yaml.YAMLError):
        error = "SETTINGS_INVALID"
        notifier = Notifier() if notifier is None else notifier
    if holiday_check is None:
        def holiday_check(day):
            from khuda_quant.kis.kis_broker import query_market_open
            return query_market_open(KIS_ENV[args.env], day)

    with closing(db.connect(db_path)) as connection:
        if error:
            code, reason = 255, error
        else:
            code, reason = check_execution(args.job, now, settings, connection, holiday_check,
                                           db_path.with_suffix(db_path.suffix + ".holiday.lock"),
                                           calendar_path=args.calendar, stop_path=args.stop_path,
                                           require_kis_check=args.env == "live")
        if reason is not None:
            with db.transaction(connection):
                run_id = uuid4().hex
                db.start_run(connection, run_id, now, job=args.job)
                db.finish_run(connection, run_id, "skipped", now, reason)
            notifier.send("skip", f"{args.job} {reason}")
        return code


if __name__ == "__main__":
    raise SystemExit(main())
