"""운영 SQLite를 읽어 KPI 15개의 일별·기간별 결과를 출력한다."""

import argparse
from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
import logging
from pathlib import Path
import sqlite3

import yaml

from khuda_quant.execution.risk_gate import integer, money
from khuda_quant.market_day import next_trading_day
from khuda_quant.reporting.kpi_report import KST, METRICS, build_report
from khuda_quant.reporting.notifier import Notifier
from khuda_quant.store import db

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config" / "kpi.yaml"
STATUSES = {"pass": "통과", "fail": "미달", "provisional": "잠정", "unmeasurable": "측정 불가", "not_applicable": "해당 없음"}


def load_config(path):
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    times = config["times"]
    ordered = [time.fromisoformat(times[key]) for key in ("order_start", "order_end", "pre_close_start", "pre_close_end", "daily_start")]
    if any(left >= right for left, right in zip(ordered, ordered[1:])):
        raise ValueError("주문·정리·일일 점검 시각은 순서대로 입력해야 합니다")
    if times["signal_due"] is not None:
        time.fromisoformat(times["signal_due"])
    thresholds = config["thresholds"]
    for key in ("nav_gap", "slippage_bp", "sell_proceeds_pct", "completion_pct", "weight_error_pp"):
        if money(thresholds[key]) < 0:
            raise ValueError(f"{key}에 0 이상의 기준값이 필요합니다")
    if not integer(thresholds["unattended_streak"], 1):
        raise ValueError("unattended_streak에 양의 정수가 필요합니다")
    for key in ("max_quote_age_sec", "max_alert_delay_sec"):
        if config[key] is not None and not integer(config[key]):
            raise ValueError(f"{key}에 0 이상의 정수 또는 null이 필요합니다")
    if config["portfolio_cash_field"] not in (None, "dnca_tot_amt", "prvs_rcdl_excc_amt"):
        raise ValueError("portfolio_cash_field에는 기록한 KIS 현금 필드 또는 null이 필요합니다")
    if config.get("report_from") is not None:
        config["report_from"] = date.fromisoformat(str(config["report_from"])).isoformat()
    cases = config["required_recovery_cases"]
    if (not isinstance(cases, list) or not all(isinstance(case, str) and case.strip() for case in cases)
            or len(cases) != len(set(cases))):
        raise ValueError("required_recovery_cases에는 고유한 시험 식별자 목록이 필요합니다")
    return config


def _decimal_text(value):
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(type(value).__name__)


def _save(connection, report, payload, now):
    key = (report["environment"], report["from"], report["to"])
    result = connection.execute(
        "INSERT INTO kpi_report_revisions "
        "SELECT ?, ?, ?, coalesce(max(revision), 0) + 1, ?, ? FROM kpi_report_revisions "
        "WHERE environment=? AND first_day=? AND last_day=? "
        "HAVING coalesce((SELECT payload FROM kpi_report_revisions WHERE environment=? AND first_day=? AND last_day=? "
        "ORDER BY revision DESC LIMIT 1), '') != ? "
        "AND coalesce(max(captured_at), '') <= ?",
        (*key, now.isoformat(), payload, *key, *key, payload, now.isoformat()),
    )
    return result.rowcount == 1


def _payload(report):
    return json.dumps(report, default=_decimal_text, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _cell(key, row, shares=None):
    """KPI 표에 그대로 옮겨 적는 값. 예: 01 '0 / 8건', 03 '0주 / 0건'. 판정은 괄호 안에 붙인다."""
    value, numerator, denominator = row["value"], row["numerator"], row["denominator"]
    if value is None:
        return STATUSES[row["status"]]
    if key in ("01", "04", "05", "06"):
        text = f"{value:,} / {denominator:,}건" if denominator is not None else f"{value:,}건"
    elif key == "02":
        text = f"{value:,}종목"
    elif key == "03":
        text = f"{'?' if shares is None else f'{shares:,}'}주 / {value:,}건"
    elif key == "07":
        text = f"{value:,.1f}bp ({row['measured_count'] or 0}건)"
    elif key in ("08", "09"):
        text = f"{value:,.1f}%"
    elif key == "10":
        text = f"{value:,.2f}%p"
    else:  # 11~14: 비율 (성공 / 대상)
        text = f"{value:,.0f}% ({numerator:,}/{denominator:,})"
    return f"{text} ({STATUSES[row['status']]})"


def _lines(metrics, shares, unattended):
    lines = [f"{key} {label}: {_cell(key, metrics[key], shares)}" for key, label in METRICS.items() if key != "15"]
    return [*lines, f"15 {METRICS['15']}: {unattended}"]


def _period_lines(title, report):
    shares = [day["pre_close"]["remaining_qty"] for day in report["days"] if "pre_close" in day]
    streak = report["unattended"]
    unattended = (f"최장 {streak['longest']}회 · 성공 {streak['successes']}/{streak['scheduled']}회 "
                  f"({STATUSES[streak['status']]})" if streak["scheduled"] else STATUSES["not_applicable"])
    return [f"[{title} {report['from']}~{report['to']}]",
            *_lines(report["metrics"], None if None in shares else sum(shares), unattended)]


def _slack_summary(report, today, periods=()):
    """일별 15개 지표. periods = [(제목, 보고서)]: 주 마지막 거래일의 주간·전체 합계"""
    status = today["metrics"]["15"]["status"]
    # 오늘 회차의 성공 여부 · 그날까지 이어진 연속 성공 횟수 (KPI 표의 '성공 · 4회')
    unattended = (f"{'성공' if status == 'pass' else '실패'} · {report['unattended']['current']}회"
                  if status in ("pass", "fail") else STATUSES[status])
    lines = [f"{today['date']} {'모의' if report['environment'] == 'paper' else '실전'} 리밸런싱 KPI",
             f"[일별 {today['date']}]",
             *_lines(today["metrics"], today.get("pre_close", {}).get("remaining_qty"), unattended)]
    for title, period in periods:
        lines += _period_lines(title, period)
    config = report["config"]
    unset = [name for name, value in (("계획 생성 마감 시각", config["times"]["signal_due"]),
                                      ("시세 유효시간", config["max_quote_age_sec"]),
                                      ("알림 수신 기한", config["max_alert_delay_sec"])) if value is None]
    if unset:
        lines.append(f"미설정 (config/kpi.yaml, 측정 불가 원인): {' · '.join(unset)}")
    return "\n".join(lines)


def _send_slack(notifier, report, day, periods=()):
    if ("kpi_report" not in notifier.events or notifier.channel != "slack"
            or not notifier.environ.get("SLACK_WEBHOOK_URL")):
        logging.warning("KPI Slack 전송을 위해 채널, kpi_report 이벤트 및 Webhook 설정이 필요합니다")
        return False
    return notifier.send("kpi_report", _slack_summary(report, day, periods))


def publish_after_daily(database, environment, run_id, notifier, *, config_path=DEFAULT_CONFIG, now=None):
    """완료된 일일 점검과 같은 DB에서 KPI를 저장하고 새 요약을 보낸다."""
    now = datetime.now(KST) if now is None else now.astimezone(KST)
    with closing(db.connect(database)) as connection:
        daily = connection.execute(
            "SELECT c.execution_date FROM runs r JOIN kpi_run_contexts c USING(run_id) WHERE r.run_id=? "
            "AND r.job='daily' AND c.mode='daily' AND c.environment=? AND r.status IN ('ok','failed')",
            (run_id, environment),
        ).fetchone()
        if daily is None:
            return
        day = date.fromisoformat(daily["execution_date"])
        config = load_config(config_path)
        configured_start = config.get("report_from")
        earliest = connection.execute(
            "SELECT min(date(occurred_at, '+09:00')) FROM kpi_operator_events "
            "WHERE environment=? AND kind='scheduled' AND trial=0 AND date(occurred_at, '+09:00')<=?",
            (environment, day.isoformat()),
        ).fetchone()[0]
        first = date.fromisoformat(configured_start or earliest or day.isoformat())
        first = min(first, day)
        # 그 주의 마지막 거래일이면 주간 합계도 만든다 (다음 거래일이 다음 주)
        monday = day - timedelta(days=day.weekday())
        week_end = next_trading_day(day) >= monday + timedelta(days=7)
        week_first = max(first, monday)
        with db.transaction(connection):
            report = build_report(connection, environment, first, day, config, now=now)
            today = report if first == day else build_report(connection, environment, day, day, config, now=now)
            week = build_report(connection, environment, week_first, day, config, now=now) if week_end else None
        changed = _save(connection, today, _payload(today), now)
        if first != day:
            changed = _save(connection, report, _payload(report), now) or changed
        periods = []
        if week is not None and week_first != day:
            changed = _save(connection, week, _payload(week), now) or changed
            periods.append(("주간", week))
        if week is not None and first != week_first:
            periods.append(("전체", report))
    if changed and "kpi_report" in notifier.events and notifier.channel == "slack":
        if not _send_slack(notifier, report, today["days"][0], periods):
            logging.warning("KPI Slack 요약을 전송하지 못했습니다 (%s)", day)


def _print_report(report):
    print(f"KPI {report['environment']}")
    print("\n".join(_period_lines("기간", report)))


def main(argv=None):
    parser = argparse.ArgumentParser(description="일별 또는 기간별 KPI 15개 집계")
    parser.add_argument("--date", type=date.fromisoformat, help="거래일. 생략하면 오늘(KST)")
    parser.add_argument("--from", dest="first", type=date.fromisoformat, help="기간 시작일")
    parser.add_argument("--to", dest="last", type=date.fromisoformat, help="기간 마지막 날 포함")
    parser.add_argument("--env", choices=("paper", "live"), default="paper")
    parser.add_argument("--db", type=Path, help="운용 SQLite 파일")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="KPI 기준과 시각 설정")
    parser.add_argument("--json", action="store_true", help="분자·분모와 일별 세부 결과를 JSON으로 출력")
    parser.add_argument("--save", action="store_true", help="결과가 바뀌었을 때 SQLite에 새 버전 저장")
    parser.add_argument("--slack", action="store_true", help="알림 설정을 사용해 보고서 요약을 Slack에 전송")
    parser.add_argument("--settings", type=Path, default=ROOT / "config" / "settings.yaml", help="Slack 알림 설정 파일")
    args = parser.parse_args(argv)
    now = datetime.now(KST)
    if bool(args.first) != bool(args.last) or args.date and args.first:
        parser.error("--date 한 개 또는 --from과 --to 한 쌍을 지정하세요")
    first, last = (args.first, args.last) if args.first else (args.date or now.date(),) * 2
    if first > last:
        parser.error("--from은 --to 이전 또는 같은 날이어야 합니다")
    database = args.db or ROOT / "data" / f"operations-{args.env}.sqlite3"
    if not database.is_file():
        parser.error(f"운용 DB를 찾을 수 없습니다. {database}")
    try:
        config = load_config(args.config)
        with closing(db.connect(database)) as connection:
            with db.transaction(connection):
                report = build_report(connection, args.env, first, last, config, now=now)
            payload = _payload(report)
            if args.save:
                _save(connection, report, payload, now)
        if args.slack:
            settings = yaml.safe_load(args.settings.read_text(encoding="utf-8")) or {}
            periods = [("기간", report)] if report["from"] != report["to"] else []
            if not _send_slack(Notifier(settings.get("notify")), report, report["days"][-1], periods):
                return 1
    except (OSError, ValueError, TypeError, LookupError, sqlite3.Error, yaml.YAMLError) as error:
        parser.error(str(error))
    if args.json:
        print(payload)
    else:
        _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
