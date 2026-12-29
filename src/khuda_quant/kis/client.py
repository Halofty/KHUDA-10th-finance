# KIS 연결부 — vendor(open-trading-api 예제 원본)를 고치지 않고 우리 설정으로 인증
#
# 구조
# 1. write_config(): .env의 KIS_* 값으로 ~/KIS/config/kis_devlp.yaml을 만든다 (권한 600).
#    vendor의 kis_auth.py는 import하는 순간 이 yaml을 읽으므로, 반드시 import 전에 만들어야 한다.
#
# 2. connect(env): vendor 폴더를 sys.path에 넣고 kis_auth를 import한 뒤 ka.auth()로 토큰을 받는다.
#    demo → 모의 서버(vps)        /        real → 실전 서버(prod).
#    성공하면 ka.getTREnv()(계좌·토큰·도메인 묶음)를 돌려줌
#    토큰 재사용은 vendor의 kis_auth로 함: 발급한 토큰을 ~/KIS/config/KIS<날짜>_<서버> 파일에 두고, 만료 전이면 재사용
#    (KIS는 토큰 발급을 1분 1회로 제한하고 발급마다 알림톡을 보내므로 재사용이 중요하다)
#
# 3. 직접 확인: uv run --env-file .env python -m khuda_quant.kis.client demo
#
# 4. 호출 제한기: connect()가 vendor의 ka._url_fetch(모든 API 함수가 거치는 공통 호출)를 limit_fetch로 감싼다.
#    vendor 파일은 고치지 않는다. vendor 함수는 호출할 때마다 ka._url_fetch를 찾으므로 감싼 함수가 쓰인다.
#    - lock으로 한 번에 하나씩, 최소 간격(INTERVAL: demo 1초, real 1/15초)을 지킨다. 연속조회 다음 페이지도 포함
#    - 조회(GET): EGW00201·EGW00215(초당 호출 초과)이면 1초 쉬고 다시 (최대 RATE_LIMIT_RETRIES번)
#      응답 없음(시간 초과·연결 끊김)도 같은 횟수만큼 다시 (모의 15:00 실행이 잔고 조회 한 번의 시간 초과로 멈춤, 26.12.28)
#    - 주문(POST): 자동 재시도 안 함
#
# 5. call(fn, **kwargs): vendor 함수를 실행하고, 실패면 KisError를 낸다.
#    vendor 함수는 실패해도 메시지만 출력하고 빈 표(또는 None)를 돌려주므로 "잔고 없음"과 "조회 실패"가 구분되지 않는다.
#    그래서 limit_fetch가 마지막 응답을 기억해 두고 call이 그 응답으로 성공 여부를 판단한다.
#    - KisError: KIS가 실패라고 답함 (주문이면 거절)
#    - KisUnknown(KisError의 하위): 네트워크 예외 또는 HTTP 200이 아님 → 주문이면 orders.status=unknown,
#      당일 주문 조회(kis_broker.find_orders)로 미접수가 확인된 뒤에만 재전송
#
# - 로그 가리기: vendor의 _DEBUG를 켜지 않는다(헤더의 키·토큰을 출력함). 계좌번호는 mask()로 가림
# - 시간 제한: vendor의 requests 호출에는 timeout이 없어 서버가 멈추면 무한 대기한다. connect()가 TIMEOUT을 붙이고,
#   넘으면 네트워크 예외이므로 KisUnknown이 된다 (TIMEOUT은 연결, 응답 대기에 각각 적용)
#   주문·정정·취소(POST)의 응답만 ORDER_TIMEOUT까지 기다린다. 끊으면 접수된 주문을 놓치기 때문이다


import logging
import os
import sys
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import requests
import yaml

VENDOR_DIR = Path(__file__).parent / "vendor"
SERVERS = {"demo": "vps", "real": "prod"}
INTERVAL = {"demo": 1.0, "real": 1 / 15}  # 최소 호출 간격(초). demo 0.5초에서 EGW00201 남(26.12.02)
TIMEOUT = 10  # 초. 조회 응답은 느릴 때 약 3.7초였다(26.11.30)
ORDER_TIMEOUT = 30  # 초. 모의 주문은 보통 2~6초, 느릴 때 11초 뒤에 접수됐다(26.12.23). 바꾸면 fill_tracker.MATCH_SEC도 확인
# 초당 호출 초과. EGW00215는 "원장에서 허용 가능한 초당 거래건수를 초과" — 간격 1초를 지킨 모의 10:30 실행에서 남(26.12.21)
RATE_LIMIT_CODES = ("EGW00201", "EGW00215")
RATE_LIMIT_RETRIES = 3
# ponytail: 마지막 응답 하나만 기억 — 한 프로세스에서 한 스레드로 호출한다고 가정. 여러 스레드면 threading.local로 바꾼다
_last_response = None


class KisError(RuntimeError):
    pass  # KIS가 응답했고 실패라고 답함 (주문이면 거절: 접수 안 됨)


class KisUnknown(KisError):
    pass  # 응답이 없거나 HTTP 오류: 주문이면 접수됐을 수 있음 → unknown, 조회로 확인 전엔 재전송 금지


# 환경별로 반드시 있어야 하는 .env 항목 (yaml 키 ← 환경변수)
REQUIRED = {
    "demo": {"paper_app": "KIS_PAPER_APP_KEY", "paper_sec": "KIS_PAPER_APP_SECRET", "my_paper_stock": "KIS_PAPER_ACCT_STOCK"},
    "real": {"my_app": "KIS_APP_KEY", "my_sec": "KIS_APP_SECRET", "my_acct_stock": "KIS_ACCT_STOCK"},
}


def config_path() -> Path:
    return Path.home() / "KIS" / "config" / "kis_devlp.yaml"


def write_config(env: str) -> Path:
    missing = [name for name in REQUIRED[env].values() if not os.environ.get(name)]
    if missing:
        raise RuntimeError(f".env에 값이 없음: {', '.join(missing)}")
    cfg = {key: os.environ.get(name, "") for keys in REQUIRED.values() for key, name in keys.items()}
    cfg.update({
        "my_htsid": os.environ.get("KIS_HTS_ID", ""),
        "my_prod": os.environ.get("KIS_ACCT_PROD", "01"),
        "my_acct_future": "", "my_paper_future": "",  # 선물옵션은 안 쓰지만 vendor가 이 키를 찾아서 넣음
        "prod": "https://openapi.koreainvestment.com:9443",
        "vps": "https://openapivts.koreainvestment.com:29443",
        "ops": "ws://ops.koreainvestment.com:21000",
        "vops": "ws://ops.koreainvestment.com:31000",
        "my_token": "",
        "my_agent": "khuda-quant",
    })
    path = config_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 처음부터 600으로 만들어, 키가 다른 사용자에게 읽히는 순간이 없도록
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True)
    os.chmod(path, 0o600)  # 이미 있던 파일의 권한도 600으로
    return path


def connect(env: str):
    if env not in SERVERS:
        raise ValueError(f"env는 demo 또는 real: {env}")
    write_config(env)
    if str(VENDOR_DIR) not in sys.path:
        sys.path.insert(0, str(VENDOR_DIR))
    import kis_auth as ka  # yaml을 만든 뒤에 import해야 함

    # vendor가 쓰는 requests 함수는 get, post 둘뿐이다
    ka.requests = SimpleNamespace(get=partial(requests.get, timeout=TIMEOUT),
                                  post=partial(requests.post, timeout=(TIMEOUT, ORDER_TIMEOUT)))
    ka.auth(svr=SERVERS[env])
    # 발급에 실패하면 vendor는 메시지만 출력하고 넘어가므로 여기서 stop
    # getTREnv().my_token은 안 씀: vendor changeTREnv 버그로 새 토큰이 아니라 이전 값("")이 들어감
    # 성공하면 토큰이 서버별 파일에 저장되므로 그 파일로 확인
    if not ka.read_token(SERVERS[env]):
        raise RuntimeError(f"KIS {env} 인증 실패 (앱키·시크릿 확인, 토큰 발급은 1분 1회)")
    if not getattr(ka._url_fetch, "limited", False):  # 두 번 연결해도 한 번만 감싼다
        ka._url_fetch = limit_fetch(ka._url_fetch, INTERVAL[env])
    return ka.getTREnv()


def _rate_limited(res):
    """초당 호출 초과로 거절됐으면 그 오류 코드, 아니면 None."""
    text = "" if res.isOK() else f"{res.getErrorCode()} {res.getErrorMessage()}"
    return next((code for code in RATE_LIMIT_CODES if code in text), None)


def limit_fetch(fetch, interval):
    # fetch는 vendor의 _url_fetch
    lock = threading.Lock()
    last_at = [float("-inf")]

    def limited(api_url, ptr_id, tr_cont, params, appendHeaders=None, postFlag=False, hashFlag=True):
        global _last_response
        with lock:
            for attempt in range(RATE_LIMIT_RETRIES + 1):
                wait = last_at[0] + interval - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                last_at[0] = time.monotonic()
                try:
                    res = fetch(api_url, ptr_id, tr_cont, params, appendHeaders, postFlag, hashFlag)
                except requests.RequestException as error:
                    # 응답 없는 조회는 다시 해도 안전하다. 주문은 접수됐을 수 있어 그대로 올려 보낸다
                    if postFlag or attempt == RATE_LIMIT_RETRIES:
                        raise
                    logging.warning("KIS 조회 응답 없음(%s) — 1초 쉬고 다시: %s", type(error).__name__, api_url)
                    time.sleep(1)
                    continue
                # 주문(postFlag)은 재전송하지 않고, 조회만 초당 제한에 걸렸을 때 쉬고 다시
                code = _rate_limited(res)
                if postFlag or not code or attempt == RATE_LIMIT_RETRIES:
                    break
                logging.warning("KIS 초당 호출 초과(%s) — 1초 쉬고 다시: %s", code, api_url)
                time.sleep(1)
            _last_response = res
            return res

    limited.limited = True
    return limited


def _failure(cls, message):
    # 호출자는 예외 종류만 기록하는 곳이 많다 (INTERNAL_ERROR:KisUnknown 등). 어느 호출이 왜 실패했는지는 여기서 로그로 남긴다
    logging.warning("KIS 호출 실패: %s", message[:300])
    return cls(message)


def call(fn, **kwargs):
    global _last_response
    _last_response = None
    try:
        result = fn(**kwargs)
    except requests.RequestException as e:  # 연결 끊김 등: 서버가 받았는지 알 수 없음
        # 예외 원문에는 요청 주소의 계좌번호(CANO)가 들어 있을 수 있어 종류만 남긴다
        raise _failure(KisUnknown, f"{fn.__name__}: 응답 없음 ({type(e).__name__})") from e
    res = _last_response
    if res is None:
        raise KisError(f"{fn.__name__}: KIS 호출이 없었음 (connect()를 먼저 해야 함)")
    if not res.isOK():
        # HTTP 200이 아니면 vendor가 APIRespError(status_code 있음)를 돌려준다 → 처리 여부 불명확
        cls = KisUnknown if getattr(res, "status_code", None) is not None else KisError
        raise _failure(cls, f"{fn.__name__}: {res.getErrorCode()} {res.getErrorMessage()}")
    return result


def mask(account: str) -> str:
    return "*" * (len(account) - 4) + account[-4:]


if __name__ == "__main__":
    env = sys.argv[1] if len(sys.argv) > 1 else "demo"
    trenv = connect(env)
    print(f"KIS {env} 인증 성공: 계좌 {mask(trenv.my_acct)}-{trenv.my_prod}, 서버 {trenv.my_url}")
