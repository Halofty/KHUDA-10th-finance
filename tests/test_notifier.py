"""알림을 실제 Slack에 보내지 않고 출력·마스킹·전송 분기를 검증한다."""

import logging
from types import SimpleNamespace

import pytest
import requests
import yaml

from khuda_quant.reporting.notifier import LogAlerts, Notifier, main, redact


def test_missing_webhook_falls_back_to_output():
    messages = []
    notifier = Notifier({"channel": "slack"}, environ={}, output=messages.append)
    assert notifier.send("skip", "휴장일")
    assert messages == ["[skip] 휴장일"]


def test_only_selected_events_are_sent_even_for_unquoted_yaml_on():
    # 실제 settings.yaml에서 on을 따옴표 없이 적는 경우도 확인한다.
    messages = []
    config = yaml.safe_load("channel: stdout\non: [error]")
    notifier = Notifier(config, environ={}, output=messages.append)
    assert not notifier.send("fill", "체결")
    assert notifier.send("error", "실패")
    assert messages == ["[error] 실패"]


def test_redacts_credentials_but_keeps_ticker():
    secrets = {"KIS_PAPER_APP_KEY": "SYNTHETIC-KEY", "KIS_PAPER_APP_SECRET": "SYNTHETIC-SECRET",
               "KIS_PAPER_ACCT_STOCK": "51234567", "KRX_PW": "SYNTHETIC-PASSWORD"}
    message = ('000001 계좌 51234567-01 SYNTHETIC-KEY SYNTHETIC-SECRET SYNTHETIC-PASSWORD '
               'Authorization: Bearer dynamically-issued-value appkey="test-key-new" 87654321-01')
    masked = redact(message, secrets)
    assert "000001" in masked
    for sensitive in [*secrets.values(), "dynamically-issued-value", "test-key-new", "87654321"]:
        assert sensitive not in masked


def test_mock_webhook_receives_only_redacted_message():
    url = "https://hooks.slack.com/services/TEST/EXAMPLE/SYNTHETIC"
    calls, output = [], []

    def post(address, **kwargs):
        calls.append((address, kwargs))
        return SimpleNamespace(status_code=200)

    notifier = Notifier({"channel": "slack", "on": ["order"]},
                        environ={"SLACK_WEBHOOK_URL": url, "KIS_APP_KEY": "SYNTHETIC-KEY"},
                        post=post, output=output.append)
    assert notifier.send("order", f"SYNTHETIC-KEY {url} 51234567")
    address, kwargs = calls[0]
    assert address == url
    assert kwargs["timeout"] == 5 and kwargs["allow_redirects"] is False
    assert not any(value in kwargs["json"]["text"] for value in (url, "SYNTHETIC-KEY", "51234567"))
    assert output == []


def test_network_error_never_prints_exception_or_webhook_and_does_not_retry():
    url = "https://hooks.slack.com/services/TEST/ERROR/SYNTHETIC"
    attempts, messages = [], []

    def fail(address, **kwargs):
        attempts.append(address)
        raise requests.Timeout(f"private address={url}")

    notifier = Notifier({"channel": "slack"}, environ={"SLACK_WEBHOOK_URL": url},
                        post=fail, output=messages.append)
    assert not notifier.send("error", "오류 확인")
    assert attempts == [url]
    assert len(messages) == 1 and url not in messages[0]


def test_unexpected_webhook_domain_is_not_called():
    attempts, messages = [], []
    notifier = Notifier({"channel": "slack"}, environ={"SLACK_WEBHOOK_URL": "https://example.invalid/webhook"},
                        post=lambda *a, **kw: attempts.append(a), output=messages.append)
    assert not notifier.send("error", "오류")
    assert not attempts and len(messages) == 1


def test_mapping_is_not_serialized_into_notifications():
    messages = []
    notifier = Notifier(environ={}, output=messages.append)
    with pytest.raises(TypeError):
        notifier.send("error", {"settings": "secret"})
    assert messages == []


def test_explicit_slack_check_accepts_webhook_without_exposing_url():
    url = "https://hooks.slack.com/services/TEST/VERIFY/SYNTHETIC"
    calls, output = [], []

    def post(address, **kwargs):
        calls.append((address, kwargs))
        return SimpleNamespace(status_code=200)

    assert main(["--check-slack"], environ={"SLACK_WEBHOOK_URL": url},
                output=output.append, post=post) == 0
    assert len(calls) == 1 and calls[0][0] == url
    assert "수신 확인용 테스트" in calls[0][1]["json"]["text"]
    assert all(url not in message for message in output)


@pytest.mark.parametrize("env", [{}, {"SLACK_WEBHOOK_URL": "https://example.invalid/webhook"}])
def test_slack_check_missing_or_invalid_webhook_does_not_claim_success(env):
    messages = []
    assert main(["--check-slack"], environ=env, output=messages.append,
                post=lambda *_a, **_kw: pytest.fail("웹훅 정보가 없으면 전송하지 않음")) == 1
    assert messages


def test_run_report_and_log_are_sent_only_when_listed():
    printed = []
    assert not Notifier(environ={}, output=printed.append).send("run_report", "실행 요약")  # on에 적지 않으면 보내지 않는다
    notifier = Notifier({"on": ["log"]}, environ={"KIS_APP_KEY": "live-key-value"}, output=printed.append)
    logger, handler = logging.getLogger("test_log_alerts"), LogAlerts(notifier)
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        logger.info("경고가 아닌 로그는 보내지 않는다")
        logger.warning("KIS 주문 거절: %s", "live-key-value 주문가능금액 초과")
    finally:
        logger.removeHandler(handler)
    assert printed == ["[log] KIS 주문 거절: [REDACTED] 주문가능금액 초과"]


def test_error_alert_records_incident_and_slack_receipt_for_metric_14(tmp_path):
    from contextlib import closing
    from khuda_quant.store import db, kpi

    path, posts, printed = tmp_path / "operations-paper.sqlite3", [], []
    url = {"SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T/B/fake"}
    status = iter((200, 200, 500))
    slack = Notifier({"channel": "slack", "on": ["error", "mismatch", "order"]}, environ=url, output=printed.append,
                     post=lambda _url, json, **_: posts.append(json["text"]) or SimpleNamespace(status_code=next(status)),
                     incidents=kpi.incident_recorder(path, "paper"))
    slack.send("order", "033240 buy 요청 접수")
    slack.send("error", "INTERNAL_ERROR:KisUnknown")      # Slack이 받음 → 장애와 수신 기록
    slack.send("mismatch", "잔고 불일치 1건 확인 필요")     # Slack 전송 실패 → 장애 기록만
    with closing(db.connect(path)) as connection:
        rows = connection.execute("SELECT event_key, kind, trial FROM kpi_operator_events ORDER BY event_key, kind").fetchall()
    keys = sorted({row["event_key"] for row in rows})
    assert [(row["kind"], row["trial"]) for row in rows] == [("incident", 0), ("slack_received", 0), ("incident", 0)]
    # 알림 끝에 식별자가 그대로 보인다 (8자리 숫자가 이어지지 않아 계좌번호로 가려지지 않음)
    assert posts[1].endswith(f"(장애 기록 {keys[0]})") and keys[1] in printed[0] and keys[0] not in posts[0]


def test_errors_in_the_same_second_are_separate_incidents(tmp_path, monkeypatch):
    from contextlib import closing
    from datetime import datetime, timedelta
    from khuda_quant.reporting import notifier
    from khuda_quant.store import db, kpi

    class Clock(datetime):
        ticks = 0

        @classmethod
        def now(cls, tz=None):
            cls.ticks += 1
            return datetime(2026, 12, 23, 15, 0, 5, tzinfo=tz) + timedelta(milliseconds=cls.ticks)

    monkeypatch.setattr(notifier, "datetime", Clock)
    path, status = tmp_path / "operations-paper.sqlite3", iter((200, 500))
    slack = Notifier({"channel": "slack", "on": ["error"]},
                     environ={"SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T/B/fake"}, output=lambda _: None,
                     post=lambda *_, **__: SimpleNamespace(status_code=next(status)),
                     incidents=kpi.incident_recorder(path, "paper"))
    assert [slack.send("error", "첫 번째"), slack.send("error", "두 번째")] == [True, False]
    with closing(db.connect(path)) as connection:
        kinds = [row["kind"] for row in connection.execute("SELECT kind FROM kpi_operator_events ORDER BY event_key, kind")]
    assert kinds == ["incident", "slack_received", "incident"]  # 못 받은 두 번째 장애가 첫 번째 수신 기록에 가려지지 않는다
