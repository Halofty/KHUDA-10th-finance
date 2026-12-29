"""KIS 인증 전 단계: .env 값으로 vendor용 yaml을 만들고 권한·누락 검사를 하는지 검증한다 (네트워크 호출 없음)."""

import os
import socket
import stat
import sys
import time
from types import SimpleNamespace

import pytest
import yaml

from khuda_quant.kis import client
from khuda_quant.kis.client import KisError, KisUnknown, call, limit_fetch, mask, write_config

DEMO_ENV = {"KIS_PAPER_APP_KEY": "pk", "KIS_PAPER_APP_SECRET": "ps", "KIS_PAPER_ACCT_STOCK": "50001234"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    # 실제 ~/KIS를 건드리지 않도록 HOME을 임시 폴더로 바꾸고, KIS_* 환경변수를 비운다
    monkeypatch.setenv("HOME", str(tmp_path))
    # Windows의 Path.home()은 USERPROFILE을 사용한다. 실제 사용자 설정을 덮어쓰지 않도록 함께 변경한다.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for name in ["KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ACCT_STOCK", "KIS_ACCT_PROD", "KIS_HTS_ID", *DEMO_ENV]:
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_demo_config_has_vendor_keys_and_is_private(home, monkeypatch):
    for name, value in DEMO_ENV.items():
        monkeypatch.setenv(name, value)

    path = write_config("demo")

    assert path == home / "KIS" / "config" / "kis_devlp.yaml"
    # 0600은 POSIX 권한 의미이며 Windows의 chmod/stat은 같은 접근 제어를 표현하지 않는다.
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert (cfg["paper_app"], cfg["paper_sec"], cfg["my_paper_stock"]) == ("pk", "ps", "50001234")
    assert cfg["my_prod"] == "01"
    assert cfg["vps"] == "https://openapivts.koreainvestment.com:29443"
    # vendor kis_auth.py가 import 때와 auth 때 읽는 키가 모두 있어야 한다
    for key in ["my_app", "my_sec", "my_acct_stock", "my_htsid", "prod", "ops", "vops", "my_agent"]:
        assert key in cfg


def test_missing_env_stops_before_writing(home, monkeypatch):
    monkeypatch.setenv("KIS_PAPER_APP_KEY", "pk")
    with pytest.raises(RuntimeError, match="KIS_PAPER_APP_SECRET"):
        write_config("demo")
    assert not (home / "KIS").exists()


def test_mask_keeps_last_four_digits():
    assert mask("50001234") == "****1234"


class FakeResp:
    # vendor APIResp에서 limit_fetch·call이 쓰는 부분만 흉내 낸다
    def __init__(self, ok=True, code="", msg=""):
        self.ok, self.code, self.msg = ok, code, msg

    def isOK(self):
        return self.ok

    def getErrorCode(self):
        return self.code

    def getErrorMessage(self):
        return self.msg


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(round(seconds, 3))
        self.now += seconds

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    # limit_fetch가 쓰는 time.sleep·time.monotonic을 가짜 시계로 덮어쓴다 (테스트가 끝나면 자동으로 원래대로)
    fake = FakeClock()
    monkeypatch.setattr(time, "sleep", fake.sleep)
    monkeypatch.setattr(time, "monotonic", fake)
    return fake


def make_fetch(responses):
    sent = []

    def fetch(api_url, ptr_id, tr_cont, params, appendHeaders=None, postFlag=False, hashFlag=True):
        sent.append(postFlag)
        return responses.pop(0)

    return fetch, sent


RATE_LIMITED = FakeResp(False, "500", '{"msg_cd":"EGW00201","msg1":"초당 거래건수를 초과하였습니다."}')
# 12/21 모의 계좌 10:30 실행을 멈춘 응답 그대로
LEDGER_LIMITED = FakeResp(False, "500", '{"rt_cd":"1","msg1":"원장에서 허용 가능한 초당 거래건수를 초과하였습니다.","msg_cd":"EGW00215"}')


def test_calls_keep_minimum_interval(clock):
    fetch, _ = make_fetch([FakeResp(), FakeResp()])
    limited = limit_fetch(fetch, 0.5)
    limited("/a", "T", "", {})
    limited("/a", "T", "", {})
    assert clock.sleeps == [0.5]  # 첫 호출은 바로, 두 번째는 0.5초 기다림


@pytest.mark.parametrize("rejected", [RATE_LIMITED, LEDGER_LIMITED], ids=["EGW00201", "EGW00215"])
def test_query_retries_on_rate_limit_but_order_does_not(clock, rejected):
    fetch, sent = make_fetch([rejected, FakeResp()])
    limited = limit_fetch(fetch, 0.5)
    assert limited("/q", "T", "", {}).isOK()  # 조회: 한 번 걸리고 다시 보내 성공
    assert sent == [False, False]

    fetch, sent = make_fetch([rejected, FakeResp()])
    limited = limit_fetch(fetch, 0.5)
    assert not limited("/o", "T", "", {}, postFlag=True).isOK()  # 주문: 다시 보내지 않음
    assert sent == [True]


def test_query_retries_when_no_response_but_order_does_not(clock):
    import requests

    def make(failures):
        sent = []

        def fetch(*args):
            sent.append(args[5])
            if len(sent) <= failures:
                raise requests.ReadTimeout
            return FakeResp()
        return limit_fetch(fetch, 0), sent

    limited, sent = make(2)
    assert limited("/q", "T", "", {}).isOK() and sent == [False] * 3
    limited, sent = make(99)
    with pytest.raises(requests.ReadTimeout):  # 계속 응답이 없으면 정해진 횟수만 하고 멈춘다
        limited("/q", "T", "", {})
    assert len(sent) == client.RATE_LIMIT_RETRIES + 1
    limited, sent = make(1)
    with pytest.raises(requests.ReadTimeout):  # 주문은 접수됐을 수 있어 다시 보내지 않는다
        limited("/o", "T", "", {}, postFlag=True)
    assert sent == [True]


def test_call_raises_when_vendor_swallowed_error(clock, caplog):
    fetch, _ = make_fetch([FakeResp(False, "EGW00123", "기간이 만료된 token")])
    limited = limit_fetch(fetch, 0)

    def vendor_fn():
        limited("/q", "T", "", {})
        return None  # vendor처럼 실패해도 예외 없이 빈 결과

    with pytest.raises(KisError, match="EGW00123"):
        call(vendor_fn)
    # 호출자가 예외 종류만 남겨도 어느 호출이 왜 실패했는지 로그에 있다
    assert caplog.messages == ["KIS 호출 실패: vendor_fn: EGW00123 기간이 만료된 token"]


def test_call_marks_no_response_as_unknown(caplog):
    import requests

    def order_without_response():
        raise requests.ConnectionError("Max retries exceeded with url: /x?CANO=50001234")

    with pytest.raises(KisUnknown) as exc:
        call(order_without_response)
    assert "50001234" not in str(exc.value)  # 이 메시지는 로그에 남는다
    assert caplog.messages == ["KIS 호출 실패: order_without_response: 응답 없음 (ConnectionError)"]


def test_server_that_never_answers_times_out_as_unknown(home, monkeypatch):
    # 연결만 받고 답하지 않는 서버(내 컴퓨터 안). 제한이 없으면 이 테스트는 끝나지 않는다
    for name, value in DEMO_ENV.items():
        monkeypatch.setenv(name, value)
    with socket.create_server(("127.0.0.1", 0)) as server:
        url = f"http://127.0.0.1:{server.getsockname()[1]}"

        def url_fetch(api_url, ptr_id, tr_cont, params, appendHeaders=None, postFlag=False, hashFlag=True):
            return (ka.requests.post if postFlag else ka.requests.get)(url)
        ka = SimpleNamespace(auth=lambda svr: None, read_token=lambda svr: "t", getTREnv=lambda: None, _url_fetch=url_fetch)
        monkeypatch.setitem(sys.modules, "kis_auth", ka)
        monkeypatch.setattr(sys, "path", list(sys.path))
        monkeypatch.setattr(client, "TIMEOUT", 0.1)
        monkeypatch.setattr(client, "ORDER_TIMEOUT", 0.2)
        monkeypatch.setattr(client, "RATE_LIMIT_RETRIES", 0)
        client.connect("demo")
        assert ka.requests.get.keywords == {"timeout": 0.1}
        assert ka.requests.post.keywords == {"timeout": (0.1, 0.2)}  # 주문은 응답만 더 오래 기다린다
        for post in (False, True):
            with pytest.raises(KisUnknown):
                call(lambda: ka._url_fetch("/x", "T", "", {}, postFlag=post))
