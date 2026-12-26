"""설치 확인: 2026-12-07 ~ 12-18(10거래일)을 160만 원으로 모의 운용해 예상 주문과 같은지 본다.
    python 점검.py
실제 상태/ 폴더는 건드리지 않는다. 주가는 KRX 실제 종가다."""
import os, tempfile
import pandas as pd
from 신호 import 폴더
from 운용 import 모의체결, 운용

자료 = os.path.join(폴더, '점검자료')


def 실행():
    표 = pd.read_csv(os.path.join(자료, '실제종가.csv'), index_col=0, parse_dates=True)
    모든주문 = []
    with tempfile.TemporaryDirectory() as 임시:
        상태 = os.path.join(임시, '상태')
        for i, d in enumerate(표.index):
            가격 = 표.loc[d].dropna().to_dict(); u = 운용(상태)          # 날마다 새로 켠다
            주문 = u.시작(1_600_000, d, 가격) if i == 0 else u.매일(d, 가격) if i < len(표) - 1 else u.종료(d, 가격)
            while 주문:
                모든주문 += 주문; 주문 = u.체결(모의체결(주문), 가격)
        return pd.DataFrame(모든주문)[['날짜', '구분', '종목코드', '종목명', '수량', '기준가', '방식']], u.결과


if __name__ == '__main__':
    x, 결과 = 실행(); 파일 = os.path.join(자료, '예상주문.csv')
    y = pd.read_csv(파일, dtype={'종목코드': str}) if os.path.exists(파일) else None
    if y is None:
        x.to_csv(파일, index=False, encoding='utf-8-sig')
    같음 = y is not None and x.astype(str).values.tolist() == y.astype({'기준가': float}).astype(str).values.tolist()
    print(f"주문 {len(x)}건, 최종 {결과['최종금액']:,.0f}원 ({결과['수익률']:+.3%})")
    print('정상: 예상 주문과 모두 같습니다.' if 같음 else '확인 필요: 예상 주문과 다릅니다. data/와 설정.py가 바뀌었는지 보세요.')
    raise SystemExit(0 if 같음 else 1)
