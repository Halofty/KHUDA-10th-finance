"""코어-새틀라이트 운용 명령: 미리보기 · 시작 · 매일 · 체결 · 일시정지 · 재개 · 종료 · 상태 · 보유수정

이 파일은 '무엇을 몇 주 사고팔지'만 계산한다. 실제 주문은 개발팀 프로그램이 낸다.
    주문 = 운용().시작(금액=1_600_000, 날짜='2027-01-04', 현재가=가격함수, 제외=제외종목)
    다음주문 = 운용().체결(체결목록)        # 매도 체결을 넣으면 매수 주문이 나온다
"""
import argparse, functools, json, os, shutil, sys
import pandas as pd
import 설정 as 값
from 신호 import 폴더, 데이터폴더, 데이터오류, 신호

살때 = 값.수수료 + 값.슬리피지


def 거래세율(코드, 연도):
    if 코드 == 값.인덱스_코드:
        return 0.0
    if 연도 not in 값.거래세:
        raise ValueError(f'설정.py의 거래세에 {연도}년 값이 없습니다.')
    return 값.거래세[연도]


def 되돌림(f):
    """명령이 오류로 끝나면 메모리의 상태를 마지막 저장 상태로 되돌린다."""
    @functools.wraps(f)
    def g(self, *a, **k):
        self.안내 = []
        try:
            return f(self, *a, **k)
        except Exception:
            self.s = json.load(open(self.파일, encoding='utf-8')) if os.path.exists(self.파일) else None
            raise
    return g


class 운용:
    def __init__(self, 상태폴더=None, 데이터=None, 영업이익표=None):
        self.폴더 = 상태폴더 or os.path.join(폴더, '상태')
        self.파일 = os.path.join(self.폴더, '운용상태.json')
        self.데이터, self.영업이익표 = 데이터, 영업이익표       # 넣지 않으면 data/ 폴더에서 읽음
        self.안내 = []
        self.s = json.load(open(self.파일, encoding='utf-8')) if os.path.exists(self.파일) else None

    # ── 저장 ──
    def _저장(self):
        os.makedirs(self.폴더, exist_ok=True)
        with open(self.파일 + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(self.s, f, ensure_ascii=False, indent=1)
        os.replace(self.파일 + '.tmp', self.파일)             # 쓰다가 꺼져도 이전 상태가 남음

    def _기록(self, 이름, 행들):
        p = os.path.join(self.폴더, 이름)
        pd.DataFrame(행들).to_csv(p, mode='a', index=False, header=not os.path.exists(p), encoding='utf-8' if os.path.exists(p) else 'utf-8-sig')

    def _확인(self, *단계):
        if self.s is None:
            raise ValueError('진행 중인 운용이 없습니다. 시작을 먼저 실행하세요.')
        if self.s['대기주문']:
            raise ValueError('체결을 넣지 않은 주문이 있습니다. 체결을 먼저 실행하세요 (안 된 주문은 수량 0).')
        if self.s['단계'] not in 단계:
            raise ValueError(f"지금 단계({self.s['단계']})에서는 실행할 수 없습니다.")

    # ── 가격 ──
    @staticmethod
    def _가격(현재가, 코드들):
        x = 현재가(list(코드들)) if callable(현재가) else 현재가
        빠짐 = [c for c in 코드들 if not (x.get(c) or 0) > 0]
        return {c: float(x[c]) for c in 코드들 if c not in 빠짐}, 빠짐

    def _필수가격(self, 현재가, 코드들):
        x, 빠짐 = self._가격(현재가, 코드들)
        if 빠짐:
            raise 데이터오류('E04', f'현재가를 받지 못했습니다: {빠짐}.')
        return x

    def _매수목록(self, 순위, 개수, 칸, 현금, 현재가, 빼기):
        """순위대로 보면서 한 칸 금액으로 1주 이상 살 수 있는 종목을 개수만큼 고르고 수량을 정한다."""
        고름, 가격 = [], {}
        후보 = [c for c in 순위 if c not in 빼기]
        for i in range(0, len(후보), 50):                    # 앞에서부터 50개씩만 가격을 묻는다
            if len(고름) >= 개수:
                break
            x, 빠짐 = self._가격(현재가, 후보[i:i + 50])
            if 빠짐:
                self.안내.append(f'현재가가 없어 건너뛴 종목: {빠짐}')
            가격.update(x)
            고름 += [c for c in 후보[i:i + 50] if c in x and x[c] * (1 + 살때) <= 칸]
        결과, 고름 = [], 고름[:개수]
        for i, c in enumerate(고름):
            주 = int(min(칸, 현금 / (len(고름) - i)) // (가격[c] * (1 + 살때)))
            if 주 > 0:
                결과.append((c, 주, 가격[c])); 현금 -= 주 * 가격[c] * (1 + 살때)
        if any(순위.index(c) >= 값.버퍼 for c, *_ in 결과):
            self.안내.append(f'버퍼 {값.버퍼}위 밖 종목이 매수에 들어갔습니다. 금액이 작아 살 수 있는 종목이 부족한 경우입니다.')
        if len(결과) < 개수:
            self.안내.append(f'{개수}종목 중 {len(결과)}종목만 살 수 있습니다.')
        return 결과

    def _주문(self, 구분, 목록, 방식):
        이름 = self.s['종목명']
        return [{'날짜': self.s['오늘'], '구분': 구분, '종목코드': c, '종목명': 이름.get(c, ''), '수량': int(q), '기준가': p, '방식': 방식} for c, q, p in 목록]

    def _이름(self, sig):
        return {**{c: str(sig.종목명.get(c, '')) for c in sig.종목}, 값.인덱스_코드: 'KODEX 200'}

    # ── 명령 ──
    def _첫매수(self, 금액, 날짜, 현재가, 제외):
        금액 = float(금액)
        if not 금액 > 0:
            raise ValueError('금액은 0보다 커야 합니다.')
        sig = 신호(날짜, self.데이터); sig.빈칸검사(); 가치 = sig.가치계산(self.영업이익표); 순위 = sig.순위(가치)
        k = 값.인덱스_코드; pk = self._필수가격(현재가, [k])[k]
        nk = round(값.인덱스_비중 * 금액 / pk)
        if nk < 1:
            raise ValueError(f'금액이 작아 KODEX 200을 1주도 살 수 없습니다 (1주 {pk:,.0f}원).')
        남음 = 금액 - nk * pk * (1 + 살때)
        새틀 = min((1 - 값.인덱스_비중) * 금액, 남음)
        목록 = self._매수목록(순위, 값.종목수, 새틀 / 값.종목수, 새틀, 현재가, set(제외))
        if abs(nk * pk / 금액 - 값.인덱스_비중) > 0.03:
            self.안내.append(f'1주 단위라서 인덱스 비중이 {nk * pk / 금액:.1%}가 됩니다 (목표 {값.인덱스_비중:.0%}).')
        t = str(sig.오늘.date())
        for e in 값.배당락일:
            if t < e and (pd.Timestamp(e) - sig.오늘).days <= 14:
                self.안내.append(f'{e} 배당락일 전에 시작합니다. 배당락 하락이 성과에 들어갑니다.')
        self.s = {'단계': '운용중', '일시정지': False, '금액': 금액, '시작일': t, '오늘': t, '일차': 1, '마지막교체일차': 1,
                  '인덱스현금': 남음 + nk * pk * (1 + 살때) - 새틀, '새틀라이트현금': 새틀, '인덱스수량': 0, '인덱스목표': int(nk), '보유': {},
                  '산값': {}, '손절종목': [], '손절빈칸': [], '매수함': True,
                  '칸': 새틀 / 값.종목수, '순위': 순위, '제외': sorted(제외), '판종목': [], '다시매도': [], '미체결': False,
                  '대기주문': [], '대기단계': None, '종목명': self._이름(sig)}
        return self._주문('매수', [(k, nk, pk)] + 목록, '종가'), 가치

    def 미리보기(self, 금액=값.기본_금액, 날짜=None, 현재가=None, 제외=()):
        """시작하면 나올 주문만 보여 주고 아무것도 저장하지 않는다."""
        옛 = self.s
        try:
            return self._첫매수(금액, 날짜, 현재가, 제외)[0]
        finally:
            self.s = 옛

    @되돌림
    def 시작(self, 금액=값.기본_금액, 날짜=None, 현재가=None, 제외=()):
        """날짜 = 시작일(1일째). 전날 기준으로 가치를 계산해 고정하고 첫 매수 주문을 돌려준다."""
        if self.s is not None:
            raise ValueError('이미 진행 중인 운용이 있습니다. 종료한 뒤 시작하세요.')
        주문, 가치 = self._첫매수(금액, 날짜, 현재가, 제외)
        os.makedirs(self.폴더, exist_ok=True)
        가치.to_csv(os.path.join(self.폴더, '가치_고정.csv'), encoding='utf-8-sig')
        return self._내보냄(주문, '매수')

    def _내보냄(self, 주문, 단계):
        self.s['대기주문'], self.s['대기단계'] = 주문, 단계 if 주문 else None
        self._저장()
        if 주문:
            self._기록('주문기록.csv', 주문)
        return 주문

    @되돌림
    def 매일(self, 날짜, 현재가, 제외=()):
        """거래일마다 한 번 실행. 교체일이면 매도 주문(없으면 매수 주문)을, 아니면 빈 목록을 돌려준다."""
        self._확인('운용중', '종료중'); s = self.s; t = str(pd.Timestamp(날짜).date())
        if t <= s['오늘']:
            raise ValueError(f"{t}은 이미 실행했습니다 (마지막 실행일 {s['오늘']}).")
        sig = 신호(날짜, self.데이터)
        if s['단계'] == '운용중':                              # 데이터가 비면 여기서 멈춘다: 주문 없음, 상태 그대로
            sig.빈칸검사(s['보유'])
        for d, c in sig.주식수변동(list(s['보유']), s['오늘']):
            self.안내.append(f"{d} {s['종목명'].get(c, c)}({c}): 권리락·주식배당·분할 등으로 주식 수가 바뀌었을 수 있습니다. 증권사 잔고와 다르면 보유수정으로 맞추세요.")
        s['일차'] = int((sig.거래일 >= pd.Timestamp(s['시작일'])).sum())
        s['오늘'] = t; s['제외'] = sorted(제외); s['판종목'] = []; s['종목명'].update(self._이름(sig))
        가격 = self._필수가격(현재가, [값.인덱스_코드, *s['보유']])
        self._평가기록(가격)
        if s['단계'] == '종료중':
            return self._전량매도(가격)
        if s['일차'] == 값.안내_거래일:
            self.안내.append(f'{값.안내_거래일}거래일째입니다. 계속하거나 종료할 수 있습니다 (백테스트는 이 기간까지만 확인).')
        교체일 = s['일차'] - s['마지막교체일차'] >= 값.거래주기
        if s['일시정지']:
            self._저장(); return []
        보유 = s['보유']
        걸림 = [c for c in 보유 if c not in s['손절종목'] and 가격[c] / s['산값'][c] - 1 <= -값.손절]
        for c in 걸림:
            self.안내.append(f"손절: {s['종목명'].get(c, c)}({c}) 매수가 대비 {가격[c] / s['산값'][c] - 1:.1%}")
        s['손절종목'] += 걸림
        손절팔것 = [c for c in 보유 if c in s['손절종목']]         # 전에 덜 팔린 손절 종목도 다시 판다
        if not (교체일 or s['미체결'] or 손절팔것):
            self._저장(); return []
        s['매수함'] = 교체일 or s['미체결']                     # 손절만 하는 날은 사지 않고 다음 교체일까지 현금
        s['손절빈칸'] = [] if 교체일 else s['손절빈칸'] + 걸림
        가치 = pd.read_csv(os.path.join(self.폴더, '가치_고정.csv'), dtype={0: str}, index_col=0, float_precision='round_trip')['가치']
        순위 = sig.순위(가치)
        유지 = [c for c in 순위[:값.버퍼] if c in 보유 and c not in 손절팔것][:값.종목수]
        팔것 = [c for c in 보유 if c not in 유지]
        if not 교체일:                                        # 미체결과 손절만 처리하는 날
            팔것 = [c for c in 팔것 if c in s['다시매도'] or c in 손절팔것]
        s['칸'] = (s['새틀라이트현금'] + sum(q * 가격[c] for c, q in 보유.items())) / 값.종목수
        s['순위'] = 순위; s['미체결'] = False; s['다시매도'] = []
        if 교체일:
            s['마지막교체일차'] = s['일차']
        if 팔것:
            return self._내보냄(self._주문('매도', [(c, 보유[c], 가격[c]) for c in 팔것], '장중(15:20 전)'), '매도')
        return self._매수주문(현재가)

    def _매수주문(self, 현재가):
        s = self.s; 주문 = []
        if not s['매수함']:
            return self._내보냄([], '매수')
        if s['인덱스수량'] < s['인덱스목표']:                    # 첫날 KODEX 200이 덜 체결된 경우
            k = 값.인덱스_코드; p = self._필수가격(현재가, [k])[k]
            q = min(s['인덱스목표'] - s['인덱스수량'], int(max(s['인덱스현금'], 0) // (p * (1 + 살때))))
            주문 += self._주문('매수', [(k, q, p)] if q > 0 else [], '종가')
        빈자리 = 값.종목수 - len(s['보유']) - sum(c not in s['보유'] for c in s['손절빈칸'])
        if 빈자리 > 0:
            현금 = s['새틀라이트현금'] + min(s['인덱스현금'], 0)
            목록 = self._매수목록(s['순위'], 빈자리, s['칸'], 현금, 현재가, {*s['제외'], *s['보유'], *s['판종목'], *s['손절종목']})
            주문 += self._주문('매수', 목록, '종가')
        return self._내보냄(주문, '매수')

    @되돌림
    def 체결(self, 체결목록, 현재가=None):
        """체결목록: [{'종목코드', '체결수량', '체결가', '비용'(선택: 실제 수수료+세금)}]. 목록에 없는 주문은 0주로 본다.
        매도 체결을 넣으면 이어서 낼 매수 주문을 돌려준다(이때 현재가가 필요하다)."""
        s = self.s
        if s is None or not s['대기주문']:
            raise ValueError('체결을 기다리는 주문이 없습니다.')
        단계 = s['대기단계']
        if 단계 == '매도' and s['단계'] == '운용중' and 현재가 is None:
            raise ValueError('매도 체결 뒤 매수 수량을 계산하려면 현재가가 필요합니다.')
        주문 = {o['종목코드']: o for o in s['대기주문']}; 체결 = {}
        for x in 체결목록:                                    # 먼저 전부 검사하고, 문제가 없을 때만 반영
            c, q = str(x['종목코드']).zfill(6), int(x['체결수량'])
            if c not in 주문 or c in 체결 or not 0 <= q <= 주문[c]['수량']:
                raise ValueError(f'주문과 맞지 않는 체결입니다: {x}')
            if q and not float(x['체결가']) > 0:
                raise ValueError(f'체결가가 없습니다: {x}')
            체결[c] = (q, float(x['체결가']) if q else 0.0, x.get('비용'))
        행 = []
        for c, o in 주문.items():
            q, p, 비용 = 체결.get(c, (0, 0.0, None)); 매도 = o['구분'] == '매도'; 금액 = q * p
            if 비용 is None or 비용 != 비용:                   # 비용을 안 넣으면 수수료(+거래세)로 계산
                비용 = 금액 * (값.수수료 + (거래세율(c, int(o['날짜'][:4])) if 매도 else 0))
            현금 = '인덱스현금' if c == 값.인덱스_코드 else '새틀라이트현금'
            s[현금] += 금액 - 비용 if 매도 else -(금액 + 비용)
            부호 = -q if 매도 else q
            if c == 값.인덱스_코드:
                s['인덱스수량'] += 부호
            else:
                남음 = s['보유'].get(c, 0) + 부호
                s['보유'].pop(c, None)
                if 남음:
                    s['보유'][c] = 남음
                if not 매도 and q:
                    s['산값'][c] = p
                if 매도:
                    s['판종목'].append(c)
            if q < o['수량']:
                s['미체결'] = True
                if 매도:
                    s['다시매도'].append(c)
            행.append({'날짜': o['날짜'], '구분': o['구분'], '종목코드': c, '종목명': o['종목명'], '주문수량': o['수량'], '체결수량': q, '체결가': p, '비용': round(비용, 2)})
        s['대기주문'], s['대기단계'] = [], None
        self._기록('체결기록.csv', 행)
        if s['단계'] == '종료중':
            if not s['보유'] and not s['인덱스수량']:
                self._마감()
            else:
                self.안내.append('덜 팔린 종목이 있습니다. 다음 거래일에 매일을 실행하면 다시 매도합니다.'); self._저장()
            return []
        if 단계 == '매도':
            self._저장()                                      # 매수 계산이 실패해도 매도 체결은 남긴다
            return self._매수주문(현재가)
        self._저장(); return []

    @되돌림
    def 매수다시(self, 현재가):
        """매도 체결은 저장됐는데 가격 오류로 매수 주문을 못 만든 경우, 같은 날 다시 만든다."""
        self._확인('운용중')
        if not self.s['판종목'] or self.s['일시정지']:
            raise ValueError('다시 만들 매수 주문이 없습니다.')
        return self._매수주문(현재가)

    @되돌림
    def 보유수정(self, 종목코드, 수량):
        """주식배당·분할 등으로 증권사 잔고의 수량이 달라졌을 때 그 수량으로 맞춘다. 새 종목은 넣을 수 없다."""
        self._확인('운용중', '종료중'); c, q = str(종목코드).zfill(6), int(수량); s = self.s
        if q <= 0 or (c not in s['보유'] and c != 값.인덱스_코드):
            raise ValueError(f'보유 종목이 아니거나 수량이 잘못됐습니다: {c} {q}')
        옛 = s['인덱스수량'] if c == 값.인덱스_코드 else s['보유'][c]
        if c == 값.인덱스_코드:
            s['인덱스수량'] = s['인덱스목표'] = q
        else:
            s['보유'][c] = q
            s['산값'][c] *= 옛 / q                             # 분할 등으로 주식 수가 바뀐 만큼 매수가도 맞추고 손절은 다시 판단
            for k in ('손절종목', '손절빈칸'):
                s[k] = [x for x in s[k] if x != c]
        self._저장(); self._기록('보유수정기록.csv', [{'날짜': s['오늘'], '종목코드': c, '이전수량': 옛, '수정수량': q}])

    def 일시정지(self):
        self._확인('운용중'); self.s['일시정지'] = True; self._저장()

    def 재개(self):
        self._확인('운용중'); self.s['일시정지'] = False; self._저장()

    @되돌림
    def 종료(self, 날짜, 현재가):
        """KODEX 200과 보유 종목을 모두 파는 주문을 돌려준다. 다 체결되면 기록을 옮기고 끝낸다."""
        self._확인('운용중'); s = self.s; t = str(pd.Timestamp(날짜).date())
        if t < s['오늘']:
            raise ValueError(f"마지막 실행일({s['오늘']})보다 이전 날짜입니다.")
        if pd.Timestamp(t).weekday() >= 5 or t in 값.휴장일:
            raise ValueError(f'{t}은 휴장일입니다.')
        가격 = self._필수가격(현재가, [값.인덱스_코드, *s['보유']])
        s['단계'], s['오늘'] = '종료중', t
        return self._전량매도(가격)

    def _전량매도(self, 가격):
        s = self.s; k = 값.인덱스_코드
        목록 = [(c, q, 가격[c]) for c, q in s['보유'].items()] + ([(k, s['인덱스수량'], 가격[k])] if s['인덱스수량'] else [])
        if not 목록:
            self._마감(); return []
        return self._내보냄(self._주문('매도', 목록, '종가'), '매도')

    def _마감(self):
        s = self.s; 끝 = s['인덱스현금'] + s['새틀라이트현금']; s['단계'] = '종료'
        s['최종금액'], s['수익률'] = 끝, 끝 / s['금액'] - 1
        self._저장()
        밑 = os.path.join(os.path.dirname(os.path.abspath(self.폴더)), '지난운용', f"{s['시작일']}_{s['오늘']}"); 새, i = 밑, 2
        while os.path.exists(새):
            새, i = f'{밑}_{i}', i + 1
        os.makedirs(os.path.dirname(새), exist_ok=True); shutil.move(self.폴더, 새)
        self.결과 = {'시작일': s['시작일'], '종료일': s['오늘'], '시작금액': s['금액'], '최종금액': 끝, '수익률': s['수익률'], '기록': 새}
        self.안내.append(f"종료: {s['금액']:,.0f}원 → {끝:,.0f}원 ({s['수익률']:+.2%})"); self.s = None

    # ── 확인용 ──
    def _평가(self, 가격):
        s = self.s; a = s['인덱스수량'] * 가격[값.인덱스_코드]; b = sum(q * 가격[c] for c, q in s['보유'].items()); 현금 = s['인덱스현금'] + s['새틀라이트현금']
        V = a + b + 현금
        return {'날짜': s['오늘'], '일차': s['일차'], '평가금액': round(V), '수익률': round(V / s['금액'] - 1, 6), 'KODEX200': round(a), '새틀라이트': round(b), '현금': round(현금)}

    def _평가기록(self, 가격):
        self._기록('일별평가.csv', [self._평가(가격)])

    def 상태(self, 현재가=None):
        """보유 수량과 현금. 증권사 잔고와 같은지 대조할 때 쓴다."""
        if self.s is None:
            return {'단계': '없음'}
        s = self.s
        r = {k: s[k] for k in ('단계', '일시정지', '금액', '시작일', '오늘', '일차', '대기주문')}
        r['보유'] = {값.인덱스_코드: s['인덱스수량'], **s['보유']}; r['현금'] = round(s['인덱스현금'] + s['새틀라이트현금'])
        if 현재가 is not None:
            r['평가'] = self._평가(self._필수가격(현재가, [값.인덱스_코드, *s['보유']]))
        return r


def 모의체결(주문):
    """모든 주문이 기준가에 체결됐다고 보고 백테스트와 같은 비용을 붙인다 (모의 운용·점검용)."""
    return [{'종목코드': o['종목코드'], '체결수량': o['수량'], '체결가': o['기준가'],
             '비용': o['수량'] * o['기준가'] * (살때 + (거래세율(o['종목코드'], int(o['날짜'][:4])) if o['구분'] == '매도' else 0))} for o in 주문]


def 가격읽기(파일):
    if not os.path.exists(파일):
        raise 데이터오류('E04', f'가격 파일이 없습니다: {파일} (데이터.py로 갱신하거나 --가격 파일을 넣으세요).')
    x = pd.read_csv(파일, dtype={'종목코드': str}); return dict(zip(x.종목코드.str.zfill(6), x.가격))


def 제외읽기(파일=os.path.join(폴더, '제외종목.csv')):
    return set(pd.read_csv(파일, dtype=str).종목코드.dropna().str.zfill(6)) if os.path.exists(파일) else set()


if __name__ == '__main__':
    a = argparse.ArgumentParser(description='코어-새틀라이트 운용')
    a.add_argument('명령', choices=['미리보기', '시작', '매일', '체결', '매수다시', '일시정지', '재개', '종료', '상태', '보유수정'])
    a.add_argument('--금액', type=float, default=값.기본_금액)
    a.add_argument('--날짜', default=str(pd.Timestamp.now(tz='Asia/Seoul').date()), help='기본값: 오늘')
    a.add_argument('--가격', default=os.path.join(데이터폴더, '전일종가.csv'), help='종목코드,가격 CSV. 기본값: 전날 종가')
    a.add_argument('--파일', help='체결: 체결수량·체결가를 채운 CSV')
    a.add_argument('--종목'); a.add_argument('--수량', type=int)
    a.add_argument('--모의', action='store_true', help='체결: 모두 기준가에 체결된 것으로 처리')
    o = a.parse_args(); u = 운용(); 주문 = None
    try:
        P = lambda: 가격읽기(o.가격)
        if o.명령 in ('미리보기', '시작'):
            주문 = getattr(u, o.명령)(o.금액, o.날짜, P(), 제외읽기())
        elif o.명령 == '매일':
            주문 = u.매일(o.날짜, P(), 제외읽기())
        elif o.명령 == '체결':
            if u.s is None or not u.s['대기주문']:
                raise ValueError('체결을 기다리는 주문이 없습니다.')
            if not (o.모의 or o.파일):
                raise ValueError('--파일 또는 --모의가 필요합니다.')
            f = 모의체결(u.s['대기주문']) if o.모의 else pd.read_csv(o.파일, dtype={'종목코드': str}).to_dict('records')
            주문 = u.체결(f, P() if u.s['대기단계'] == '매도' and u.s['단계'] == '운용중' else None)
        elif o.명령 == '매수다시':
            주문 = u.매수다시(P())
        elif o.명령 == '종료':
            주문 = u.종료(o.날짜, P())
        elif o.명령 == '보유수정':
            if not o.종목 or o.수량 is None:
                raise ValueError('--종목과 --수량이 필요합니다.')
            u.보유수정(o.종목, o.수량); print('보유수정 완료')
        elif o.명령 == '상태':
            print(json.dumps(u.상태(), ensure_ascii=False, indent=1))
        else:
            getattr(u, o.명령)(); print(f'{o.명령} 완료')
    except 데이터오류 as e:                                   # 종료 코드 3 = 데이터 문제로 멈춤 (포지션 유지)
        print(f'오류: {e}', file=sys.stderr); raise SystemExit(3)
    except ValueError as e:
        raise SystemExit(f'오류: {e}')
    if 주문:
        x = pd.DataFrame(주문); x['금액'] = x.수량 * x.기준가; print(x.to_string(index=False)); print(f'합계 {x.금액.sum():,.0f}원')
        if o.명령 != '미리보기':
            x = pd.DataFrame(주문); x['체결수량'] = ''; x['체결가'] = ''; x.to_csv(os.path.join(폴더, '주문.csv'), index=False, encoding='utf-8-sig')
            print('주문.csv 저장. 체결수량·체결가를 채워 "체결 --파일 주문.csv"로 넣으세요.')
    elif 주문 == []:
        print('낼 주문이 없습니다.')
    for m in u.안내:
        print('안내:', m)
