# 알림 — settings.yaml의 notify(채널·보낼 이벤트), 주소는 .env (SLACK_WEBHOOK_URL 없으면 출력만)
# - 보내기 전에 키·토큰·계좌번호를 가린다. 설정이나 환경변수를 통째로 넣지 않는다
# 이벤트 이름과 짧은 메시지만 전달하고, 외부 알림 실패 시에도 주문을 다시 시도하지 않는다.
# --check-slack은 운영자가 설정된 Webhook의 접수를 시험할 때만 사용한다.
# run_report·kpi_report(실행·KPI 요약)와 log(경고 로그)는 notify.on에 적었을 때만 보낸다.
# error·mismatch를 보낼 때 incidents가 있으면 KPI 14의 장애 기록을 남기고 그 키를 메시지 끝에 붙인다.
# Slack이 알림을 받으면(2xx) 같은 키로 수신 기록도 남긴다.

import argparse
from collections.abc import Mapping
from datetime import datetime
import logging
import os
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests


OPT_IN = frozenset({"run_report", "kpi_report", "log"})  # on에 적어야만 보낸다.
INCIDENTS = frozenset({"error", "mismatch"})  # 보낼 때 장애 기록(KPI 14)을 남기는 알림
EVENTS = frozenset({"plan", "order", "fill", "error", "mismatch", "skip", "daily_report"}) | OPT_IN
MASK = "[REDACTED]"
SECRET_NAMES = (
    "KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ACCT_STOCK", "KIS_PAPER_APP_KEY",
    "KIS_PAPER_APP_SECRET", "KIS_PAPER_ACCT_STOCK", "KIS_HTS_ID", "KIS_ACCESS_TOKEN",
    "KIS_TOKEN", "KRX_ID", "KRX_PW", "SLACK_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN",
)
_LABEL = re.compile(
    r'''(?i)((?:"|')?(?:kis_(?:paper_)?(?:app_(?:key|secret)|acct_stock|(?:access_)?token)|'''
    r'''authorization|(?:access|refresh)[_ -]?token|token|app[_ -]?(?:key|secret)|'''
    r'''api[_ -]?key|client[_ -]?secret|password|passwd|secret|'''
    r'''account(?:[_ -]?(?:no|number))?|cano|my_acct(?:_stock)?|my_paper_stock|'''
    r'''my_(?:app|sec|token)|paper_(?:app|sec)|slack_webhook_url|krx_pw)(?:"|')?\s*[:=]\s*)'''
    r'''(?:"[^"\n]*"|'[^'\n]*'|[^\s,;\]\}]+)'''
)


def redact(message: str, environ: Mapping | None = None) -> str:
    """환경변수의 비밀값 및 문자열에 섞인 인증 정보·계좌번호를 가린다."""
    if not isinstance(message, str):
        raise TypeError("알림에는 문자열 메시지만 전달합니다")
    environ = os.environ if environ is None else environ
    values = {environ.get(name) for name in SECRET_NAMES} - {None, ""}
    # 긴 값을 먼저 대체해야 같은 접두어를 갖는 키도 원문이 남지 않는다.
    for value in sorted(values, key=len, reverse=True):
        message = message.replace(value, MASK)
    message = re.sub(r"(?i)\bbearer\s+[^\s,;'\"\]}]+", f"Bearer {MASK}", message)
    message = re.sub(r"https://hooks\.slack(?:-gov)?\.com/services/[^\s;'\"<>]+", MASK, message)
    message = _LABEL.sub(lambda m: m.group(1) + MASK, message)
    # 국내 계좌 앞 8자리 또는 8자리+상품코드. 6자리 종목코드는 그대로 둔다.
    return re.sub(r"(?<!\d)\d{8}(?:[- ]?\d{2})?(?!\d)", MASK, message)


def format_order_number(order_no, environ: Mapping | None = None) -> str:
    """DB의 확정 주문번호를 표시하되 알림 전체의 계좌번호 마스킹은 유지한다."""
    if order_no is None:
        return "접수 여부 모름"
    if not isinstance(order_no, str) or not re.fullmatch(r"[0-9]{1,10}", order_no):
        return "번호 확인 필요"
    environ = os.environ if environ is None else environ
    secrets = (environ.get(name) for name in SECRET_NAMES)
    if any(value and value in order_no for value in secrets):
        return MASK
    # KIS는 앞의 0을 생략해도 조회할 수 있다. 긴 번호는 두 부분으로 표시한다.
    number = order_no.lstrip("0") or "0"
    return f"{number[:5]}-{number[5:]}" if len(number) >= 8 else number


def _slack_webhook(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (parsed.scheme == "https" and parsed.netloc in {"hooks.slack.com", "hooks.slack-gov.com"}
            and parsed.path.startswith("/services/") and not parsed.query and not parsed.fragment)


class Notifier:
    """설정된 이벤트만 Slack으로 전달한다. 주소가 없으면 화면에만 출력한다."""

    def __init__(self, config=None, *, environ=None, output=print, post=None, incidents=None):
        config = {} if config is None else config
        if not isinstance(config, Mapping):
            raise ValueError("notify는 설정 표여야 합니다")
        self.channel = config.get("channel", "stdout")
        if self.channel not in ("stdout", "slack"):
            raise ValueError("notify.channel은 stdout 또는 slack을 사용합니다")
        # PyYAML의 기본 로더는 따옴표 없는 on 키를 True로 읽을 수 있다.
        selected = config.get("on", config.get(True, sorted(EVENTS - OPT_IN)))
        if not isinstance(selected, (list, tuple)) or any(not isinstance(event, str) or event not in EVENTS for event in selected):
            raise ValueError("알 수 없는 알림 이벤트 설정")
        self.events = frozenset(selected)
        self.environ = os.environ if environ is None else environ
        self.output = output
        self.post = requests.post if post is None else post
        self.incidents = incidents  # (키, 시각, 종류)를 받아 장애·수신을 기록하는 함수. 없으면 기록하지 않는다

    def send(self, event: str, message: str) -> bool:
        if event not in EVENTS:
            raise ValueError("알 수 없는 알림 이벤트")
        if not isinstance(message, str):
            raise TypeError("알림에는 설정이나 환경변수 표 대신 문자열 메시지를 전달합니다")
        if event not in self.events:
            return False
        key = None
        if event in INCIDENTS and self.incidents is not None:
            # 키에 8자리 숫자가 이어지면 계좌번호로 보고 가리므로 날짜를 -로 나눈다
            at = datetime.now(ZoneInfo("Asia/Seoul"))
            key = f"{at:%Y-%m-%d-%H%M%S-%f}-{event}"  # 같은 초의 알림도 따로 센다
            self.incidents(key, at)
            message = f"{message} (장애 기록 {key})"
        message = redact(f"[{event}] {message}", self.environ)
        url = self.environ.get("SLACK_WEBHOOK_URL", "")
        if self.channel == "stdout" or not url:
            self.output(message)
            return True
        # Slack 주소가 아니거나 전송에 실패하면 URL/원본 예외를 출력하지 않는다.
        if _slack_webhook(url):
            try:
                response = self.post(url, json={"text": message}, timeout=5, allow_redirects=False)
                if 200 <= response.status_code < 300:
                    if key is not None:
                        self.incidents(key, datetime.now(ZoneInfo("Asia/Seoul")), "slack_received")
                    return True
            except requests.RequestException:
                pass
        self.output(f"[알림 전송 실패] {message}")
        return False


class LogAlerts(logging.Handler):
    """경고 이상의 로그(KIS 거절 사유처럼 화면에만 남던 문구)를 log 이벤트로도 보낸다."""

    def __init__(self, notifier):
        super().__init__(logging.WARNING)
        self.notifier, self.sending = notifier, False

    def emit(self, record):
        if self.sending:  # 알림을 보내는 중에 나온 로그를 다시 알림으로 보내지 않는다
            return
        self.sending = True
        try:
            self.notifier.send("log", record.getMessage())
        except Exception:  # 알림 실패가 주문 흐름을 멈추지 않는다
            self.handleError(record)
        finally:
            self.sending = False


def main(argv=None, *, environ=None, output=print, post=None):
    """명시적으로 요청한 경우 Slack Webhook의 시험 메시지 접수를 확인한다."""
    parser = argparse.ArgumentParser(description="운영 알림 채널 확인")
    parser.add_argument("--check-slack", action="store_true", help="설정한 Slack 채널로 시험 메시지 전송")
    args = parser.parse_args(argv)
    if not args.check_slack:
        parser.print_help()
        return 0
    environ = os.environ if environ is None else environ
    if not _slack_webhook(environ.get("SLACK_WEBHOOK_URL", "")):
        output("Slack Webhook URL이 올바르게 설정되어 있지 않습니다.")
        return 1
    notifier = Notifier({"channel": "slack", "on": ["plan"]}, environ=environ, output=output, post=post)
    if notifier.send("plan", "KHUDA 운영 알림 수신 확인용 테스트"):
        output("Slack Webhook 요청이 접수되었습니다. 지정 채널에서 수신된 메시지를 확인하세요.")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
