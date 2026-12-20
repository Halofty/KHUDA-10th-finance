"""운영 SQLite를 읽어 KPI 15개의 일별·기간별 결과를 출력한다."""

import argparse
from contextlib import closing
from datetime import date, datetime, time
from decimal import Decimal
import json
import logging
from pathlib import Path
import sqlite3

import yaml

from khuda_quant.execution.risk_gate import integer, money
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


def _format_metric(metrics, key, unit):
    row = metrics[key]
    value = row["value"]
    status = STATUSES[row["status"]]
    if value is None:
        return status
    display = f"{value:,.2f}" if isinstance(value, Decimal) else f"{value:,}"
    return f"{display}{unit} ({status})"


def _slack_summary(report, today):
    daily = today["metrics"]
    period = report["metrics"]
    streak = report["unattended"]
    lines = [
        f"{today['date']} {'모의' if report['environment'] == 'paper' else '실전'} ETF 리밸런싱 KPI",
        f"중복 전송 {_format_metric(daily, '01', '건')} · 평균 슬리피지 {_format_metric(daily, '07', 'bp')}",
        f"목표 체결 완료율 {_format_metric(daily, '09', '%')} · 잔고 불일치 {_format_metric(daily, '02', '종목')}",
    ]
    if report["from"] != report["to"]:
        lines.append(f"누적 {report['from']}~{report['to']} · 중복 {_format_metric(period, '01', '건')} · "
                     f"슬리피지 {_format_metric(period, '07', 'bp')} · 완료율 {_format_metric(period, '09', '%')}")
    if streak["scheduled"]:
        lines.append(f"무인 성공 {streak['successes']}/{streak['scheduled']}회 · 최장 연속 {streak['longest']}회 "
                     f"({STATUSES[streak['status']]})")
    else:
        lines.append("무인 성공 해당 없음")
    for status in ("fail", "provisional", "unmeasurable"):
        ids = [ident for ident in METRICS if daily[ident]["status"] == status]
        if ids:
            lines.append(f"{STATUSES[status]} {'·'.join(ids)}")
    return "\n".join(lines)


def _send_slack(notifier, report, day):
    if ("kpi_report" not in notifier.events or notifier.channel != "slack"
            or not notifier.environ.get("SLACK_WEBHOOK_URL")):
        logging.warning("KPI Slack 전송을 위해 채널, kpi_report 이벤트 및 Webhook 설정이 필요합니다")
        return False
    return notifier.send("kpi_report", _slack_summary(report, day))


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
        with db.transaction(connection):
            report = build_report(connection, environment, first, day, config, now=now)
            today = report if first == day else build_report(connection, environment, day, day, config, now=now)
        changed = _save(connection, today, _payload(today), now)
        if first != day:
            changed = _save(connection, report, _payload(report), now) or changed
    if changed and "kpi_report" in notifier.events and notifier.channel == "slack":
        if not _send_slack(notifier, report, today["days"][0]):
            logging.warning("KPI Slack 요약을 전송하지 못했습니다 (%s)", day)


def _print_report(report):
    print(f"KPI {report['environment']} {report['from']} ~ {report['to']}")
    for ident, label in METRICS.items():
        metric = report["metrics"][ident]
        value = metric["value"]
        display = f"{value:.2f}" if isinstance(value, Decimal) else str(value) if value is not None else "—"
        print(f"{ident} {label}  {display}  [{STATUSES[metric['status']]}]")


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
            if not _send_slack(Notifier(settings.get("notify")), report, report["days"][-1]):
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
