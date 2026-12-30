#!/usr/bin/env python3
"""장중 급등락 모니터 — 미국 주식 / 한국 주식 / 해외선물. 시세는 전부 KIS OpenAPI.

장중에 짧은 주기로 스냅샷을 찍고, 통계적으로 이례적인 움직임만 골라 원인을
웹 검색으로 확인해 텔레그램으로 보낸다.

설계 원칙 (일일 귀인 블록과 동일):
  · 단순 등락률이 아니라 그 종목 자체의 변동성으로 표준화한 z 로 판단한다.
    변동성 큰 종목이 매일 걸리는 것을 막기 위함.
  · 거래량 동반을 함께 요구한다. 가격만 튀고 거래가 없으면 호가 공백일 뿐이다.
  · 근거 없는 서사를 만들지 않는다. 확인 안 되면 "확인된 촉발 사건 없음" 으로 둔다.

두 가지 탐지 경로:
  (A) 일중 누적 — 전일종가 대비 등락률이 그 종목 일간변동성 대비 이례적
  (B) 순간 급변 — 최근 N분 변동이 그 구간 기준으로 이례적  ← 촘촘한 폴링의 존재 이유
  (A) 만 보면 갭상승 후 종일 횡보하는 종목이 계속 걸린다. (B) 가 '지금 벌어지는 것'을 잡는다.

후보 종목은 전 종목을 훑어서가 아니라 KIS 등락률 순위·거래량급증 순위로 좁힌다.
거기에 항상 보는 관심종목과, 한 번이라도 순위에 들었던 종목(추적분)을 더한다.

실행:
  python monitor.py --market kr --loop-until 15:35 --interval 60
  python monitor.py --market us --loop-until 12:25 --interval 60
  python monitor.py --market us --universe full        # 단발, 순위를 더 깊게
  python monitor.py --market fut --loop-until 05:00 --interval 60   # 해외선물 (ET 기준)

선물은 순위 API 가 없어 볼 품목을 정해 두고 근월물을 매일 자동으로 찾는다.
쿨다운·이력은 월물이 아니라 품목(ES, GC …) 단위로 걸어 롤오버에 흔들리지 않게 한다.
"""
from __future__ import annotations
import argparse, atexit, json, os, re, statistics, time, datetime as dt
from collections import deque
from zoneinfo import ZoneInfo
import requests

import tgfmt as F

KST, ET = ZoneInfo("Asia/Seoul"), ZoneInfo("America/New_York")
STATE_DIR = os.environ.get("STATE_DIR", "state")
# 정규장 길이(분). 주식은 390분, 해외선물(CME Globex)은 일 23시간.
# 순간 변동 임계를 √(구간/세션) 로 환산할 때 쓰므로 시장마다 맞아야 한다.
SESSION_MIN = 390
SESSION_OF = {"kr": 390, "us": 390, "fut": 23 * 60}
MARKETS = ("kr", "us", "fut")


def env(k: str, d: str = "") -> str:
    return (os.environ.get(k) or d).strip()


def log(*a):
    print(dt.datetime.now(KST).strftime("[%H:%M:%S KST]"), *a, flush=True)


CFG = {
    "Z_THRESHOLD":   float(env("Z_THRESHOLD", "3.0")),    # 일간 변동성 대비 몇 σ 부터 알릴지
    "MIN_ABS_PCT":   float(env("MIN_ABS_PCT", "4.0")),    # z 와 별개로 최소 절대 등락률(%)
    "VOL_RATIO_MIN": float(env("VOL_RATIO_MIN", "1.8")),  # 같은 시각 기준 평소 대비 거래량 배수
    "MAX_ALERTS":    int(env("MAX_ALERTS", "4")),         # 1회 스캔당 알림 상한
    "MAX_PER_HOUR":  int(env("MAX_PER_HOUR", "8")),       # 시간당 상한 (루프 폭주 방어)
    "MAX_PER_DAY":   int(env("MAX_PER_DAY", "40")),       # 하루 상한 (API 비용 방어)
    "COOLDOWN_MIN":  int(env("COOLDOWN_MIN", "120")),     # 같은 종목 재알림 금지 시간(분)
    # ── 같은 날 같은 종목 재알림 ─────────────────────────────────────────
    # 쿨다운만으로는 +8% 로 오전에 알린 종목이 +8.5% 로 오후에 또 온다. 새 정보가
    # 없는 알림이다. 그래서 쿨다운이 지나도 **움직임이 커졌을 때만** 다시 알린다:
    #   같은 방향으로 max(REALERT_PP %p, 직전 알림 폭 × REALERT_REL) 이상 커졌거나
    #   방향이 뒤집혔을 때(+8% → -5%). 그래도 종목당 하루 MAX_PER_TICKER_DAY 회까지.
    "REALERT_PP":         float(env("REALERT_PP", "5.0")),
    "REALERT_REL":        float(env("REALERT_REL", "0.5")),
    "MAX_PER_TICKER_DAY": int(env("MAX_PER_TICKER_DAY", "2")),
    # ── 관심종목(핵심) 경로 ──────────────────────────────────────────────
    # AMD·META 같은 대형주는 σ 가 커서 '4% + 3σ + 거래량 1.8배' 를 좀처럼 못 넘는다.
    # 등락률 순위는 소형주가 차지하므로 결국 알림에 대형주가 안 보인다.
    # 관심종목은 문턱을 낮춰 따로 본다: |등락| ≥ CORE_MIN_ABS_PCT 이고 |z| ≥ CORE_Z,
    # 거래량 조건 없음. 다만 시장 전체가 빠지는 날 수십 개가 한꺼번에 걸리지 않게
    # 기준 ETF(미국 SPY) 대비 초과 등락이 CORE_MIN_REL_PCT 이상이어야 하고,
    # 이 경로로만 걸린 종목은 한 번에 CORE_MAX_PER_SCAN 개까지.
    "CORE_MIN_ABS_PCT":  float(env("CORE_MIN_ABS_PCT", "2.0")),
    "CORE_Z":            float(env("CORE_Z", "2.0")),
    "CORE_MIN_REL_PCT":  float(env("CORE_MIN_REL_PCT", "2.0")),
    "CORE_MAX_PER_SCAN": int(env("CORE_MAX_PER_SCAN", "2")),
    # ── 미국 위험 종목 필터 ─────────────────────────────────────────────
    # 하루 +300~600% 짜리는 대개 $1 안팎 종목이 펌프된 것이다. 주가 하한은 **전일
    # 종가** 기준 — 오늘 $1 → $6 으로 뛴 종목을 현재가로 보면 통과해 버린다.
    "MIN_PRICE_USD":     float(env("MIN_PRICE_USD", "5")),
    "MIN_TURNOVER_USD":  float(env("MIN_TURNOVER_USD", "1e7")),  # 일 환산 거래대금 하한($)
    "MAX_SD_PCT_US":     float(env("MAX_SD_PCT_US", "12")),      # 일간 σ 상한(%). 0 이면 끔
    # ── 급등 후 가라앉은 종목 (한국·미국 공통) ──────────────────────────
    # 한 번 펌프됐다 1/N 로 가라앉은 종목은 같은 패턴을 되풀이한다. 전일 종가가
    # 약 100거래일 최고 종가보다 DD_MAX_PCT % 이상 아래면 제외. 0 이면 끔.
    "DD_MAX_PCT":        float(env("DD_MAX_PCT", "60")),
    # ── 시가총액·종목 종류 (2026-10-12) ─────────────────────────────────
    # 9/21~10/12 알림 730건 점검: 한국 알림의 56% 가 시총 1천억 미만이었고 다음날
    # 중앙값 −4.9%·5일 승률 31%. 미국 $300M 미만은 다음날 −8.1%. 미국은 2배 레버리지
    # ETF·워런트·우선주가 18% 였고 한 사건(10/2 STX)에 2배 ETF 넷이 따로 알림이 갔다.
    # 시총·종류는 네이버페이 증권 목록(naver_ref.py)으로 하루 한 번 받는다. 관심종목은 면제.
    "MIN_MCAP_KRW":      float(env("MIN_MCAP_KRW", "1e11")),     # 1,000억. 0 이면 끔
    "MIN_MCAP_USD":      float(env("MIN_MCAP_USD", "3e8")),      # $300M. 0 이면 끔
    # 미국은 보통주만 (ETF·ETN·레버리지·워런트·유닛·우선주 제외). SPAC 은 우회상장 같은
    # 특수 상황이 있어 남기고 시총 하한도 면제한다 (신탁 현금이라 대개 $300M 미만).
    "US_COMMON_ONLY":    env("US_COMMON_ONLY", "1") == "1",
    # ── 체결 가능성 필터 (한국) ──────────────────────────────────────────
    # 급등률 순위 상위는 가벼운 종목이 지배한다. 호가가 얇으면 +20% 가 몇 억으로
    # 만들어지고, 사러 들어가는 순간 그 폭이 사라진다. z 는 변동성으로 정규화할 뿐
    # **유동성**은 보지 않으므로, 여기서 따로 건다.
    #
    # 거래대금은 하루가 갈수록 쌓이므로 절대값으로 자르면 아침엔 가혹하고 오후엔
    # 헐겁다. 그래서 '지금 속도면 종가에 얼마가 될지' 로 환산해 비교한다.
    "MIN_TURNOVER_KRW": float(env("MIN_TURNOVER_KRW", "5e9")),   # 일 환산 거래대금 하한(원)
    "MIN_PRICE_KRW":    float(env("MIN_PRICE_KRW", "1000")),     # 주가 하한 (호가단위 노이즈 방어)
    "MAX_SD_PCT":       float(env("MAX_SD_PCT", "0")),           # 일간 σ 상한(%). 0 이면 끔
    "SEARCH_PER_NAME": int(env("SEARCH_PER_NAME", "1")),     # 종목당 웹검색 (2026-10-12: 2→1)
    # 한국은 웹검색 대신 네이버 종목 뉴스·공시 제목(최근 24시간)을 붙여 Claude 가 그 안에서만
    # 원인을 고르게 한다. 9/21~10/12 한국 귀인의 70% 가 '확인된 촉발 사건 없음' 이었다 —
    # 웹검색 비용 대부분이 원인 없는 소형주에 쓰였다. 기사·공시가 하나도 없으면 Claude 를
    # 부르지 않는다. 목록을 받지 못한 종목만 예전처럼 웹검색으로 찾는다.
    "KR_NEWS_ATTRIB":  env("KR_NEWS_ATTRIB", "1") == "1",
    "MODEL":         env("ATTRIB_MODEL", "claude-sonnet-5"),
    # 24시간 안에 종목 기사가 없을 때 최근 3일 정책·테마 뉴스로 '배경' 을 붙인다 (2026-12-28, GC메디아이·비대면진료)
    "KR_BG_NEWS":    env("KR_BG_NEWS", "1") == "1",
    "KR_BG_MAX":     int(env("KR_BG_MAX", "6")),
    "MAX_TOKENS":    int(env("ATTRIB_MAX_TOKENS", "8000")),
    "BURST_MIN":     int(env("BURST_MIN", "5")),          # 순간 변동 측정 구간(분)
    "BURST_Z":       float(env("BURST_Z", "3.5")),        # 그 구간 기준 z 임계
    "BURST_MIN_PCT": float(env("BURST_MIN_PCT", "2.0")),  # 순간 변동 최소 절대폭(%)
    "RANK_N":        int(env("RANK_N", "20")),            # 순위에서 가져올 종목 수 (방향·거래소별)
    "SURGE_N":       int(env("SURGE_N", "10")),           # 거래량급증 순위에서 가져올 수
    "TRACK_MAX":     int(env("TRACK_MAX", "40")),         # 순위에서 빠진 뒤에도 계속 볼 종목 수
    "VOL_RANG":      env("VOL_RANG", "3"),                # 해외 순위 거래량 조건 (3=1만주 이상)
    "WORKERS":       int(env("WORKERS", "4")),            # 개별 현재가 동시 조회 수
    "FUT_ROLL_DAYS": int(env("FUT_ROLL_DAYS", "4")),      # 잔존일수가 이보다 적으면 다음 월물로
    # 공개 저장소의 Actions 로그는 누구나 읽을 수 있다. 무엇을 보고 있는지 감추려면 1.
    "QUIET_LOG":     env("QUIET_LOG", "0") == "1",

    # ── 모의투자 반자동 체결 ──────────────────────────────────────────
    # 시세는 실전 키로 받고 주문만 모의 도메인으로 보낸다 (paper.py 참고).
    # PAPER_TRADING=1 이고 --market kr 일 때만 버튼이 붙는다. 미국은 자는
    # 시간이라 승인이 불가능하므로 전수 로깅만 한다.
    "PAPER":            env("PAPER_TRADING", "0") == "1",
    "PAPER_UP_ONLY":    env("PAPER_UP_ONLY", "1") == "1",   # 매수 버튼을 상승 급변에만
    # 자동 주문 (2026-10-23~): 버튼 승인 없이 알림과 동시에 모의계좌로 주문한다.
    # 반자동은 회사 준법 사전승인 체계 때문이었는데 퇴사로 그 제약이 없어졌고,
    # 승인 대기·누락 없이 상승 신호 전체의 표본을 쌓는 편이 검증에 낫다.
    "PAPER_AUTO":       env("PAPER_AUTO", "0") == "1",
    "PAPER_ORDER_KRW":  int(env("PAPER_ORDER_KRW", "10000000")),
    # 미국 모의 자동주문 (2026-12-21~, paper_us.py). 상시모의투자 '국내+해외' 재신청으로 미국도 주문 가능.
    "PAPER_US":         env("PAPER_US", "0") == "1",
    "PAPER_ORDER_USD":  float(env("PAPER_ORDER_USD", "4300")),
    "MAX_POSITIONS_US": int(env("MAX_POSITIONS_US", "40")),
    "US_LIMIT_SLIP_PCT": float(env("US_LIMIT_SLIP_PCT", "1.0")),   # 모의 해외는 지정가만 — 현재가 ±1% 에 낸다
    "ROUND_TRIP_PCT_US": float(env("ROUND_TRIP_PCT_US", "0.25")),
    "APPROVE_TTL_MIN":  int(env("APPROVE_TTL_MIN", "15")),
    "HOLD_DAYS":        int(env("HOLD_DAYS", "5")),      # 시간청산: T+N 영업일
    "STOP_SD":          float(env("STOP_SD", "1.5")),    # 손절: 진입가 -N×일간σ
    # 익절: 진입가 +N%. 0 이면 끄고 시간청산·손절만 쓴다. 어느 수준이 맞는지는
    # 아직 모르므로, backfill 이 여러 수준을 동시에 시뮬레이션해 근거를 만든다.
    "TAKE_PROFIT_PCT":  float(env("TAKE_PROFIT_PCT", "5.0")),
    # 상한가·하한가는 반대 호가가 없어 실전에서 체결이 안 된다. 승인해도
    # 주문을 내지 않는다. 국내 가격제한폭이 ±30% 라 29.5 를 기준으로 둔다.
    "PRICE_LIMIT_PCT":  float(env("PRICE_LIMIT_PCT", "29.5")),
    # 주문 접수 후 잔고에 잡히기까지의 유예(초). 이 안에 잔고에 없어도
    # 체결 대기로 보고 장부를 지우지 않는다.
    "SETTLE_GRACE_SEC": float(env("SETTLE_GRACE_SEC", "600")),
    # 동시 보유 상한. 5 였을 때는 건당 1,000만원 × 5 = 5,000만원으로 시드 5억의
    # 10% 밖에 못 썼고, 그보다 나쁘게 **표본이 안 쌓였다** — 이 계좌의 목적은
    # 신호에 엣지가 있는지 볼 거래 기록을 모으는 것인데 대부분의 승인이 한도에
    # 막혔다. 30 × 1,000만원 = 3억(시드의 60%)이고, 그 위는 현금 확인이 막는다.
    "MAX_POSITIONS":    int(env("MAX_POSITIONS", "30")),
    # 잔고에는 있는데 장부에 없는 종목을 장부로 들여 손절·시간청산을 건다.
    # 0 이면 들이지 않고 하루 한 번 경고만 한다.
    "ADOPT_ORPHANS":    env("ADOPT_ORPHANS", "1") == "1",
    # 관리 대상에서 뺄 종목코드 (손으로 들고 있는 종목). 쉼표로 구분.
    "PAPER_IGNORE":     env("PAPER_IGNORE", ""),
    # σ 를 못 구했을 때의 손절 %. 예전엔 σ 가 없으면 손절이 아예 없었다.
    "STOP_FALLBACK_PCT": float(env("STOP_FALLBACK_PCT", "7.0")),
    # 장부가 비어 있을 때 잔고를 들여다보는 간격(초). 모의 서버 한도 보호용.
    "ORPHAN_SCAN_SEC":  float(env("ORPHAN_SCAN_SEC", "300")),
    # 매수 주문 구분. 01 시장가(기본). 13 은 IOC 시장가 — 즉시 체결되는
    # 만큼만 사고 나머지는 취소한다. 모의투자가 13 을 받는지는 확인 전이라
    # 기본값은 그대로 두었다 (거절되면 텔레그램에 사유가 온다).
    "PAPER_ORD_DVSN":   env("PAPER_ORD_DVSN", "01"),
    # 왕복 거래비용(%) — 증권거래세 0.15% + 수수료 + 급변 종목 슬리피지 가정.
    # 모의투자는 슬리피지 없이 체결되므로 빼 줘야 실전에 가까운 수익률이 된다.
    "ROUND_TRIP_PCT":   float(env("ROUND_TRIP_PCT", "0.55")),
}

# KIS 거래량급증 순위의 MINX 코드 (0:1분전 … 9:120분전)
MINX = {1: "0", 2: "1", 3: "2", 5: "3", 10: "4", 15: "5", 20: "6", 30: "7", 60: "8", 120: "9"}

# 미국에서 순위와 무관하게 항상 보는 기본 목록. 대형주는 8% 급락해도 등락률 순위
# 상위에는 못 드는 날이 많아, 순위만 보면 정작 중요한 것을 놓친다.
US_DEFAULT_WATCH = (
    "SPY,QQQ,IWM,DIA,TLT,HYG,GLD,SLV,USO,UNG,XLE,XLK,XLV,XLF,XLI,XLY,XLP,XLU,XLB,"
    "SMH,SOXX,ARKK,"
    # 유료 CME 선물을 대신하는 무료 대용물. 선물만큼 정밀하진 않아도
    # "오늘 이 원자재가 크게 움직였다"는 신호로는 충분하다.
    "CPER,CORN,WEAT,SOYB,DBA,IEF,UUP,"
    "AAPL,MSFT,NVDA,GOOGL,AMZN,META,AVGO,TSLA,LLY,JPM,V,MA,XOM,UNH,COST,WMT,NFLX,"
    "AMD,MU,INTC,QCOM,TSM,ASML,AMAT,LRCX,KLAC,ARM,SMCI,PLTR,COIN,MSTR,"
    # 메모리 — 커버리지 핵심. 낸드·HDD 까지 함께 본다
    "SNDK,STX,WDC,"
    # 네트워크·광통신·아날로그
    "MRVL,ANET,LITE,CIEN,TSEM,SMTC,SWKS,"
    # 소프트웨어·보안
    "CRM,SNOW,U,DOCU,OKTA,TEAM,NTNX,CRWD,PANW,"
    # 헬스케어
    "JNJ,MRK,ABBV,NVS,MRNA,NTRA,HUM,HALO,ROIV,RVMD,IQV,AVTR,CORT,PSNL"
)

SYSTEM = """당신은 장중 급등락 원인을 즉시 파악해 트레이더에게 보고하는 분석가다.

[가장 중요한 규칙]
웹 검색으로 확인한, 날짜·시각이 특정되는 사실만 원인으로 제시한다.
확인되는 사건이 없으면 cause 에 정확히 "확인된 촉발 사건 없음" 이라고 쓴다.
장중 급등락은 원인이 아직 보도되지 않은 경우가 흔하므로 이것은 정상적인 결과다.
없는 사건을 지어내는 것이 이 작업에서 가장 큰 오류다.

[금지]
- "매수세 유입", "투자심리 개선", "수급 개선" 같은 동어반복 금지. 주가가 올랐다는 사실은 원인이 아니다.
- 목표주가·매매의견·향후 전망 금지. 원인 설명만 한다.
- 확인하지 못한 실적·계약·규제 내용을 추정해 쓰지 마라.

[출력] 아래 JSON 객체 하나만. 코드블록이나 설명 문장 금지.
{"items":[{"ticker":"...","cause":"...","context":"...",
"sources":[{"title":"...","url":"...","date":"YYYY-MM-DD"}],
"confidence":"high"|"medium"|"low"}]}
cause 는 1~2문장, context 는 그 종목의 사업·테마 배경 1문장. 한국어로 쓴다.

[JSON 을 깨뜨리지 않기 위한 규칙]
문자열 값 안에 큰따옴표(")를 절대 쓰지 마라. 인용이 필요하면 작은따옴표를 써라.
줄바꿈도 넣지 마라. 각 값은 한 줄로 이어 쓴다."""


# ── 상태 (GitHub Actions 캐시로 실행 간 유지) ─────────────────────────────
def session_date(market: str) -> str:
    """그 시장의 '오늘'. 알림 상태·체결 이력을 언제 리셋할지 정한다.

    예전엔 전부 한국 날짜를 썼다. 미국장은 한국 자정을 걸쳐 돌기 때문에
    (09:30 ET = 22:30 KST) 오후 단발 스캔(01:00 KST 이후)이 시작될 때마다
    '날짜가 바뀌었다' 며 오전에 알린 기록을 지웠고, 같은 종목이 또 왔다.
    해외선물은 18:00 ET 에 거래일이 넘어가므로 6시간 당겨 센다."""
    if market == "kr":
        return dt.datetime.now(KST).strftime("%Y-%m-%d")
    now = dt.datetime.now(ET)
    if market == "fut":
        now += dt.timedelta(hours=6)
    return now.strftime("%Y-%m-%d")


def load_state(market: str) -> dict:
    # 종목명 캐시는 날짜와 무관하게 누적된다 (이름은 날마다 바뀌지 않는다).
    # 알림 상태는 자정에 리셋되지만 여기에 얹혀 가면 같이 날아가므로 별도 파일.
    if not _NAMES:
        load_names()
    p = os.path.join(STATE_DIR, f"alerts_{market}.json")
    today = session_date(market)
    try:
        d = json.load(open(p))
        if d.get("date") == today:
            d.setdefault("sent", {}); d.setdefault("log", []); d.setdefault("seen", {})
            return d
    except Exception:
        pass
    return {"date": today, "sent": {}, "log": [], "seen": {}}


def save_state(market: str, st: dict):
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        json.dump(st, open(os.path.join(STATE_DIR, f"alerts_{market}.json"), "w"))
    except Exception as e:
        log(f"상태 저장 실패: {str(e)[:80]}")
    save_names()


def on_cooldown(st: dict, key: str) -> bool:
    t = st["sent"].get(key)
    return bool(t) and (time.time() - t) < CFG["COOLDOWN_MIN"] * 60


def budget_left(st: dict, ignore_hourly: bool = False) -> int:
    """이번 스캔에서 보낼 수 있는 알림 수. 시간당·일일 상한을 함께 적용한다.
    1분 폴링에서는 상한이 없으면 변동성 큰 날 API 비용이 그대로 늘어난다.

    ignore_hourly 는 수동 테스트용이다. 설정 중에 몇 번 돌려보면 시간당 상한에
    걸려 '알림 0건'만 나오는데, 그러면 정작 확인하려던 것을 확인할 수 없다.
    일일 상한은 그대로 지키므로 비용은 여전히 묶여 있다."""
    now = time.time()
    st["log"] = [t for t in st.get("log", []) if now - t < 86400]
    hour = sum(1 for t in st["log"] if now - t < 3600)
    caps = [CFG["MAX_ALERTS"], CFG["MAX_PER_DAY"] - len(st["log"])]
    if not ignore_hourly:
        caps.append(CFG["MAX_PER_HOUR"] - hour)
    return max(0, min(caps))


# ── 장 시간 ──────────────────────────────────────────────────────────────
def market_open(market: str) -> bool:
    if market == "fut":
        # CME Globex: 일 18:00 ET 개장 ~ 금 17:00 ET 폐장, 매일 17:00~18:00 ET 정비.
        now = dt.datetime.now(ET)
        wd, hm = now.weekday(), now.hour * 60 + now.minute
        if wd == 5:                                    # 토요일 종일 휴장
            return False
        if wd == 6:                                    # 일요일은 18:00 ET 부터
            return hm >= 18 * 60
        if wd == 4 and hm >= 17 * 60:                  # 금요일 17:00 ET 이후 휴장
            return False
        return not (17 * 60 <= hm < 18 * 60)           # 평일 정비시간 제외
    now = dt.datetime.now(ET if market == "us" else KST)
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 30) <= hm <= (16 * 60) if market == "us" else (9 * 60) <= hm <= (15 * 60 + 30)


# 오늘 장이 실제로 섰는지 볼 대표 종목. 일봉 마지막 날짜가 오늘이면 개장.
PROBE = {"kr": ("005930", None), "us": ("SPY", ("AMS", "NYS", "NAS"))}


def traded_today(api, market: str) -> bool | None:
    """오늘 장이 섰는가. True/False, 확인 못 하면 None.

    market_open() 은 요일과 시각만 본다. 그래서 추석(9/24·25)에도 평일이라 돌았고,
    KIS 는 휴장일에 **직전 거래일 스냅샷**을 그대로 돌려준다 — 9/23 의 등락률이
    9/24 알림으로 다시 나가고, 그 날짜로 signals.jsonl 에 남았다. 달력을 들고
    있으면 임시공휴일에서 언젠가 틀리므로, 대표 종목 일봉의 마지막 날짜가
    오늘인지로 본다 (장중에는 KIS 일봉에 오늘 봉이 들어 있다)."""
    code, exs = PROBE.get(market, (None, None))
    if not code or api is None:
        return None
    today = dt.datetime.now(KST if market == "kr" else ET).strftime("%Y%m%d")
    try:
        if market == "kr":
            rows = api.daily(code, 10)
        else:
            rows = []
            for ex in exs:
                rows = api.daily_os(ex, code)
                if rows:
                    break
    except Exception as e:
        log(f"개장 확인 실패({type(e).__name__}) → 열린 것으로 진행")
        return None
    dates = [str(r.get("date") or "") for r in rows if r.get("date")]
    if not dates:
        return None
    return max(dates) == today


def _probe_px(api, market: str) -> float | None:
    code, exs = PROBE.get(market, (None, None))
    try:
        if market == "kr":
            q = api.price(code)
        else:
            q = next((x for x in (api.price_os(ex, code) for ex in exs) if x), None)
        return float(q.get("last") or 0) or None if q else None
    except Exception:
        return None


def wait_until_traded(api, market: str, grace_min: int = 15) -> bool:
    """휴장이라고 판정하려면 두 증거가 다 있어야 한다.
      ① 대표 종목 일봉에 오늘 봉이 없고
      ② grace_min 분 동안 그 종목 현재가가 한 번도 안 움직였다.
    ① 만으로 자르면, 혹시 일봉이 장 마감 뒤에야 오늘 봉을 싣는 경우 **매일**
    조용히 꺼진다. 휴장일 현재가는 전 거래일 종가에 멈춰 있으므로 ② 가 확실한
    구분이다. 확인 자체가 안 되면 열린 것으로 본다 (조용히 하루를 비우는 것이
    휴일에 한 번 더 도는 것보다 나쁘다)."""
    deadline = time.time() + grace_min * 60
    first = None
    while True:
        ok = traded_today(api, market)
        if ok is None or ok:
            return True
        px = _probe_px(api, market)
        if px is None:
            return True
        if first is None:
            first = px
        elif abs(px - first) > 1e-9:
            return True                   # 가격이 움직인다 = 장이 섰다
        if time.time() >= deadline:
            return False
        time.sleep(60)


def elapsed_frac(market: str) -> float:
    """정규장 경과 비율. 거래량을 '같은 시각의 평소'와 견주기 위한 것.

    해외선물은 18:00 ET 에 하루가 넘어가는 23시간 세션이라 '경과 비율'이 자정을
    걸쳐 꼬이기 쉽다. 잘못 계산하느니 일중 누적 거래량비는 쓰지 않는다 (0 을 돌려
    NaN 이 되게 한다). 근월물은 유동성이 충분해 '호가 공백' 걱정이 적고, 순간 구간
    거래량비는 세션 길이만 있으면 되므로 그쪽은 그대로 작동한다."""
    if market == "fut":
        return 0.0
    now = dt.datetime.now(ET if market == "us" else KST)
    open_min = (9 * 60 + 30) if market == "us" else 9 * 60
    return min(max((now.hour * 60 + now.minute - open_min) / SESSION_OF[market], 0.02), 1.0)


# ── 체결 이력 (KIS 는 스냅샷만 주므로 순간변동은 직접 쌓아 구한다) ──────────
_HIST: dict[str, deque] = {}


def push_hist(ticker: str, px: float, vol: float | None = None, ts: float | None = None):
    if not px or px <= 0:
        return
    _HIST.setdefault(ticker, deque(maxlen=400)).append((ts or time.time(), px, vol))


def save_hist(market: str, keep: int = 8):
    """체결 이력을 실행 간에 넘긴다. 30분 단발 스캔은 프로세스가 매번 새로 뜨므로
    이력을 저장해 두지 않으면 순간 변동 경로가 아예 작동하지 않는다."""
    os.makedirs(STATE_DIR, exist_ok=True)
    d = {"date": session_date(market),
         "h": {k: list(v)[-keep:] for k, v in _HIST.items() if k.startswith(f"{market}:")}}
    try:
        json.dump(d, open(os.path.join(STATE_DIR, f"hist_{market}.json"), "w"))
    except Exception as e:
        log(f"이력 저장 실패: {str(e)[:80]}")


def load_hist(market: str):
    p = os.path.join(STATE_DIR, f"hist_{market}.json")
    try:
        d = json.load(open(p))
    except Exception:
        return
    if d.get("date") != session_date(market):
        return                             # 어제 이력으로 오늘의 순간변동을 재면 안 된다
    for k, pts in (d.get("h") or {}).items():
        _HIST[k] = deque([tuple(x) for x in pts], maxlen=400)


def hist_burst(ticker: str, minutes: int):
    """최근 `minutes` 분 변동률·구간거래량·실제 구간길이(분).

    폴링 간격이 일정하지 않으므로 기준점은 요청 구간보다 조금 더 과거일 수 있다.
    그 오차를 임계값 쪽에서 흡수하도록 '실제' 구간길이를 함께 돌려준다.
    이력이 부족하면 (None, None, None)."""
    d = _HIST.get(ticker)
    if not d or len(d) < 2:
        return None, None, None
    t_end, p_end, v_end = d[-1]
    cut = t_end - minutes * 60
    base = None
    for t, p, v in d:                      # cut 이전 마지막 점을 기준으로 삼는다
        if t <= cut:
            base = (t, p, v)
        else:
            break
    if base is None or base[1] <= 0 or base[0] >= t_end:
        return None, None, None
    ret = p_end / base[1] - 1
    dv = (v_end - base[2]) if (v_end is not None and base[2] is not None and v_end >= base[2]) else None
    return ret, dv, (t_end - base[0]) / 60.0


# ── KIS ──────────────────────────────────────────────────────────────────
_KIS = {"api": None}


def kis_api():
    if _KIS["api"] is None:
        from kis import KIS
        k, s = env("KIS_APP_KEY"), env("KIS_APP_SECRET")
        if not (k and s):
            return None
        _KIS["api"] = KIS(k, s, paper=env("KIS_PAPER", "0") == "1",
                          state_dir=STATE_DIR, log=log)
    return _KIS["api"]


# ── 참조 데이터 (전일종가·일간변동성·평균거래량) ───────────────────────────
_REF: dict[str, dict | None] = {}      # "kr:005930" / "us:NVDA" → {...}


def ref_of(api, market: str, code: str, excd: str | None = None,
           symbol: str | None = None) -> dict | None:
    """최근 20영업일 일간수익률 표준편차와 평균거래량, 그리고 약 100거래일 최고
    종가(급등 후 가라앉은 종목 판별용). 하루에 한 번만 받으면 된다."""
    key = f"{market}:{code}"
    if key in _REF:
        return _REF[key]
    if market == "kr":
        # 150일(달력) ≈ 100거래일. KIS 일봉 한 번에 100개까지라 호출 수는 그대로다.
        rows = api.daily(code, 150)
    elif market == "fut":
        rows = api.fut_daily(symbol or code, excd or "CME")
    else:
        rows = api.daily_os(excd or "NAS", code)
    rows = sorted((r for r in rows if r.get("close", 0) > 0),
                  key=lambda r: str(r.get("date") or ""), reverse=True)
    today = dt.datetime.now(KST if market == "kr" else ET).strftime("%Y%m%d")
    if rows and str(rows[0].get("date")) == today:
        rows = rows[1:]                # 오늘 미완성 봉을 넣으면 지금 잡으려는 급등이
    longer = rows[:120]                # 제 자신의 σ 를 키워 z 를 눌러버린다 (순환 참조)
    rows = rows[:21]
    if len(rows) < 10:
        _REF[key] = None
        return None
    px = [r["close"] for r in rows]
    vs = [r.get("volume") or 0.0 for r in rows]
    rets = [px[i] / px[i + 1] - 1 for i in range(len(px) - 1)]   # 최신순이라 역순 비율
    sd = statistics.pstdev(rets)
    # 고점은 종가 기준(장중 꼬리는 펌프 당일 한 번 찍고 사라지는 값이라 과하다).
    # 봉이 너무 적으면 '고점' 이 의미가 없으므로 비워 두고 필터는 통과시킨다.
    hi = max(r["close"] for r in longer) if len(longer) >= 20 else None
    _REF[key] = {"sd": sd if sd > 0 else None, "prev": px[0], "hi": hi,
                 "avg_vol": sum(vs) / len(vs) if vs else 0.0}
    return _REF[key]


def build_rows(api, market: str, cand: dict) -> list[dict]:
    """후보 스냅샷 → 판정용 행. 이력을 쌓고 z·거래량비·순간변동을 채운다."""
    frac, bm, smin = elapsed_frac(market), CFG["BURST_MIN"], SESSION_OF[market]
    rows = []
    for code, m in cand.items():
        last = float(m.get("last") or 0.0)
        vol = float(m.get("volume") or 0.0)
        push_hist(f"{market}:{code}", last, vol)
        rf = ref_of(api, market, code, m.get("excd") or m.get("exch"),
                    m.get("symbol")) or {}
        sd, av = rf.get("sd"), rf.get("avg_vol") or 0.0
        pct = float(m.get("chg_pct") or 0.0)
        # 이름은 캐시를 거친다. 국내는 순위에서 빠지면 현재가 응답에 이름이
        # 없어, 이걸 안 하면 알림에 종목코드만 찍힌다.
        row = {"ticker": code,
               "name": (name_of(code, m.get("name")) if market == "kr"
                        else (m.get("name") or code)),
               "excd": m.get("excd"), "market": market,
               "prev_close": rf.get("prev"), "hi_long": rf.get("hi"),
               "last": last, "pct": pct, "sd_daily": sd, "session_min": smin,
               "value": float(m.get("value") or 0.0),
               "z": (pct / 100) / sd if sd else 0.0,
               "vol_ratio": (vol / max(av * frac, 1.0)) if (av and frac > 0) else float("nan")}
        b, bv, span = hist_burst(f"{market}:{code}", bm)
        if b is not None:
            row["burst"], row["burst_min"] = b, span
            if bv is not None and av and span > 0:
                # avg_vol / 세션길이 = 분당 평소 거래량. 세션 경과 비율은 필요 없다.
                row["burst_vol_ratio"] = bv / max(av * span / smin, 1.0)
        rows.append(row)
    return rows


def fetch_many(fn, items: list) -> list:
    """개별 현재가를 동시에 받는다. 서울-깃허브 왕복이 건당 0.2초쯤이라 순차로 돌면
    60초 안에 수십 종목을 못 본다. 유량제한은 KIS 래퍼가 락으로 지키므로 안전하다."""
    if not items:
        return []
    if CFG["WORKERS"] <= 1:
        return [r for r in (fn(x) for x in items) if r]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=CFG["WORKERS"]) as ex:
        return [r for r in ex.map(fn, items) if r]


_TRACK: dict[str, dict[str, float]] = {"kr": {}, "us": {}, "fut": {}}

# ── 종목명 캐시 ──────────────────────────────────────────────────────────
# 이름은 엔드포인트마다 실려 오기도 하고 안 오기도 한다. 국내 등락률 순위에는
# 붙어 오지만, 순위에서 빠진 뒤 현재가로만 재조회되는 종목은 이름이 없다.
# 그래서 알림에 종목코드만 찍히는 일이 생긴다 — 한 번 알아낸 이름은 보관한다.
_NAMES: dict[str, str] = {}
_NAMES_DIRTY = [False]


def _names_path() -> str:
    return os.path.join(STATE_DIR, "kr_names.json")


def load_names() -> None:
    try:
        d = json.load(open(_names_path()))
        if isinstance(d, dict):
            _NAMES.update({str(k): str(v) for k, v in d.items() if v})
    except Exception:
        pass


def save_names() -> None:
    if not _NAMES_DIRTY[0]:
        return
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        # 무한히 자라지 않게 상한을 둔다. 종목명은 건당 수십 바이트라
        # 넉넉히 잡아도 캐시가 가볍다.
        items = list(_NAMES.items())[-4000:]
        json.dump(dict(items), open(_names_path(), "w"), ensure_ascii=False)
        _NAMES_DIRTY[0] = False
    except Exception as e:
        log(f"종목명 캐시 저장 실패 (무시하고 진행): {type(e).__name__}")


def remember_name(code: str, name: str | None) -> None:
    """이름을 알아냈으면 보관. 코드와 같은 값은 이름이 아니므로 버린다."""
    n = str(name or "").strip()
    if not n or n == code or n == code.lstrip("0"):
        return
    if _NAMES.get(code) != n:
        _NAMES[code] = n
        _NAMES_DIRTY[0] = True


def name_of(code: str, fresh: str | None = None) -> str:
    """표시용 이름. 방금 받은 것 → 캐시 → (없으면) 코드."""
    remember_name(code, fresh)
    return _NAMES.get(code) or str(fresh or "").strip() or code


def fill_names(api, cand: dict, budget: int = 6) -> None:
    """이름이 비어 있는 종목을 종목 마스터로 채운다.

    한 회차에 budget 개까지만 — 이름 때문에 시세 조회 한도를 쓰면 본말전도다.
    한 번 채우면 캐시에 남으므로, 새 종목이 등장한 회차에만 실제로 호출된다."""
    todo = [c for c, m in cand.items()
            if not (m.get("name") or _NAMES.get(c))][:budget]
    if not todo or not hasattr(api, "stock_name"):
        return
    got = 0
    for c in todo:
        try:
            nm = api.stock_name(c)
        except Exception as e:
            log(f"종목명 조회 실패 [{c}]: {type(e).__name__} {str(e)[:60]}")
            break                       # 한 번 막히면 이 회차는 더 시도하지 않는다
        if nm:
            remember_name(c, nm); got += 1
    if got:
        log(f"종목명 {got}건 보충 (캐시 {len(_NAMES)}건)")


def _sticky(market: str, cand: dict, depth: int) -> list[str]:
    """한 번이라도 눈에 띈 종목은 순위에서 빠진 뒤에도 계속 본다.
    그래야 순위에 갓 진입한 종목도 다음 스캔부터는 순간급변을 판정할 수 있다."""
    now_t = time.time()
    for c in cand:
        _TRACK[market][c] = now_t
    return sorted((c for c in _TRACK[market] if c not in cand),
                  key=lambda c: -_TRACK[market][c])[:depth]


def watchlist(market: str) -> list[str]:
    if market == "kr":
        return [x.strip().zfill(6) for x in env("KR_WATCHLIST").split(",") if x.strip()]
    if market == "fut":
        return [x.strip().upper() for x in env("FUT_ROOTS", FUT_DEFAULT_ROOTS).split(",") if x.strip()]
    return [x.strip().upper() for x in env("US_WATCHLIST", US_DEFAULT_WATCH).split(",") if x.strip()]


# ── 해외선물 ─────────────────────────────────────────────────────────────
# 선물은 순위 API 가 없다. 볼 품목을 정해 두고 근월물을 매일 자동으로 찾는다.
# CME 계열(ES·NQ·CL·GC·ZC …)은 서브거래소마다 월 $228.8 — 네 곳 다 쓰면 월 $915 다.
# 이 모니터가 쓸 만한 금액이 아니라서 **시세료 0원인 ICE 거래소 품목만** 기본으로 둔다.
# 빠지는 것(지수·금리·곡물·구리·천연가스)은 미국 ETF 로 대신 본다 — 해외주식 시세는 무료다.
# CME 를 신청하셨다면 FUT_ROOTS 에 ES,NQ,ZN 처럼 넣으면 그대로 동작한다.
FUT_DEFAULT_ROOTS = "DX,BRN,WBS,MEM,SB,KC,CC"
FUT_LABEL = {
    # ICE — 시세료 0원
    "DX": "달러인덱스", "BRN": "브렌트유", "WBS": "WTI원유", "GAS": "가스오일",
    "MEM": "MSCI신흥국", "FTS": "FTSE100", "SB": "설탕", "KC": "커피", "CC": "코코아",
    "CT": "면화", "OJ": "오렌지주스", "YG": "미니금", "YS": "미니은", "LG": "영국국채",
    # CME 계열 — 유료 신청 시에만
    "ES": "S&P500", "NQ": "나스닥100", "RTY": "러셀2000", "YM": "다우",
    "CL": "WTI원유", "NG": "천연가스", "RB": "휘발유", "HO": "난방유", "BZ": "브렌트",
    "GC": "금", "SI": "은", "HG": "구리", "PL": "백금", "PD": "팔라듐",
    "ZC": "옥수수", "ZS": "대두", "ZW": "밀", "ZL": "대두유", "ZM": "대두박",
    "ZN": "미국10년물", "ZB": "미국30년물", "ZF": "미국5년물", "ZT": "미국2년물",
    "6E": "유로", "6J": "엔", "6A": "호주달러", "6B": "파운드", "KRW": "원화"}
MONTH_CODE = "FGHJKMNQUVXZ"          # 1~12월 선물 월물코드


def fut_candidates(root: str, months: int = 14) -> list[str]:
    """이번 달부터 앞으로 N개월치 종목코드 후보 (ROOT + 월물코드 + 2자리연도).
    품목마다 상장월이 달라 표를 들고 있기보다, 가까운 월부터 실제로 조회해 본다."""
    now = dt.datetime.now(ET)
    out = []
    for i in range(months):
        m = now.month + i
        y, m = now.year + (m - 1) // 12, (m - 1) % 12 + 1
        out.append(f"{root}{MONTH_CODE[m - 1]}{y % 100:02d}")
    return out


def fut_symbols(api) -> dict[str, dict]:
    """{root: {symbol, exch}}. 하루에 한 번만 찾고 state/ 에 캐시한다.
    롤오버로 종목이 바뀌면 그 품목의 체결 이력을 버린다 — 월물이 달라지면 가격
    수준이 점프해서, 이력을 이어 두면 롤을 '순간 급변'으로 오인한다."""
    p = os.path.join(STATE_DIR, "fut_symbols.json")
    today = dt.datetime.now(KST).strftime("%Y-%m-%d")
    try:
        c = json.load(open(p))
    except Exception:
        c = {}
    prev = dict(c.get("map") or {})
    if c.get("date") == today:
        if prev:
            return prev
        if c.get("failed"):
            # 오늘 이미 권한/코드 문제로 실패한 것이 확인됐다. 60초 루프에서 매 분
            # 다시 두드리면 하루 수천 번을 헛돌고 KIS 유량만 잡아먹는다.
            return {}
    out, roll = {}, []
    roots = watchlist("fut")
    for n, root in enumerate(roots):
        cands = fut_candidates(root)
        for sym in cands:
            q = api.fut_price(sym)
            if q and q.get("remain_days", 0) >= CFG["FUT_ROLL_DAYS"]:
                out[root] = {"symbol": sym, "exch": q.get("exch") or "CME"}
                if prev.get(root, {}).get("symbol") not in (None, sym):
                    roll.append(root)
                break
        # 첫 품목이 한 달도 안 잡히면 나머지 12개를 더 두드려 봐야 결과는 같다.
        # 180번을 헛돌며 2분을 쓰는 대신, 바로 멈추고 원인을 물어본다.
        if n == 0 and not out:
            log(f"'{root}' 근월물을 하나도 못 찾았습니다 — 나머지 품목 조회를 건너뛰고 원인을 확인합니다")
            probe = cands[:4] + (fut_candidates(roots[1])[:4] if len(roots) > 1 else [])
            api.fut_probe(probe)
            os.makedirs(STATE_DIR, exist_ok=True)
            try:                      # 오늘은 더 시도하지 않는다고 기록
                json.dump({"date": today, "map": {}, "failed": True}, open(p, "w"))
            except Exception:
                pass
            return {}
    for root in roll:                  # 롤오버된 품목은 이력·참조데이터를 초기화
        _HIST.pop(f"fut:{root}", None)
        _REF.pop(f"fut:{root}", None)
    if roll:
        log(f"선물 롤오버 {len(roll)}개 품목 → 해당 이력 초기화")
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        json.dump({"date": today, "map": out}, open(p, "w"))
    except Exception:
        pass
    log(f"선물 근월물 {len(out)}/{len(watchlist('fut'))}개 확정")
    return out


_DELAY_PROBED = [False]
_FUT_WARNED = [False]       # 권한 경고는 실행당 한 번만


def probe_delay(q: dict):
    """선물 시세가 실시간인지 지연인지 직접 잰다. 문서에 명시가 없어 추측하지 않는다.
    proc_date/proc_time 이 한국시간인지 현지시간인지도 불명이라 양쪽으로 재 본다."""
    if _DELAY_PROBED[0] or not (q.get("proc_date") and q.get("proc_time")):
        return
    _DELAY_PROBED[0] = True
    raw = f"{q['proc_date']} {q['proc_time']}"
    try:
        t = dt.datetime.strptime(q["proc_date"] + q["proc_time"].zfill(6), "%Y%m%d%H%M%S")
    except ValueError:
        log(f"선물 최종처리일시 형식 불명: {raw}"); return
    best = min((("KST", (dt.datetime.now(KST) - t.replace(tzinfo=KST)).total_seconds() / 60),
                ("ET", (dt.datetime.now(ET) - t.replace(tzinfo=ET)).total_seconds() / 60)),
               key=lambda x: abs(x[1]))
    log(f"선물 시세 지연 측정: 최종처리 {raw} → {best[0]} 기준 {best[1]:+.0f}분. "
        f"{'실시간으로 보입니다' if abs(best[1]) <= 3 else '지연 시세입니다 — 순간급변 탐지는 그만큼 늦습니다'}")


def scan_fut(universe: str = "focus") -> list[dict]:
    api = kis_api()
    if api is None:
        log("KIS_APP_KEY/SECRET 미설정 → 선물 스캔 생략"); return []
    syms = fut_symbols(api)
    if not syms:
        if not _FUT_WARNED[0]:        # 루프에서 매 분 같은 줄을 찍지 않는다
            _FUT_WARNED[0] = True
            log("선물 근월물을 찾지 못했습니다 — 해외선물 시세 이용 권한을 확인하세요. "
                "위 'KIS 오류' 줄의 msg_cd 가 원인입니다 "
                "(EGW00550 = CME 거래소 시세 신청이 안 된 계좌)")
        return []

    def one(item):
        root, info = item
        q = api.fut_price(info["symbol"])
        if not q:
            return None
        # 쿨다운·이력은 월물이 아니라 '품목' 단위로 건다. 롤오버로 초기화되지 않게.
        q["code"], q["exch"] = root, info["exch"]
        q["name"] = FUT_LABEL.get(root, root)
        q["symbol"] = info["symbol"]
        return q

    quotes = fetch_many(one, sorted(syms.items()))
    if quotes:
        probe_delay(quotes[0])
    return build_rows(api, "fut", {q["code"]: q for q in quotes})


def scan_kr(universe: str = "focus") -> list[dict]:
    api = kis_api()
    if api is None:
        log("KIS_APP_KEY/SECRET 미설정 → 한국 스캔 생략"); return []
    mult = 2 if universe == "full" else 1
    cand = {}
    for ud in ("0", "1"):                  # 0=상승률, 1=하락률
        for m in api.movers(ud, limit=CFG["RANK_N"] * mult):
            cand.setdefault(m["code"], m)
    # 순위 응답에는 이름이 붙어 온다. 여기서 거둬 두면, 이 종목이 나중에
    # 순위에서 빠져 현재가로만 조회될 때도 이름을 잃지 않는다.
    for c, m in cand.items():
        remember_name(c, m.get("name"))
    need = [c for c in watchlist("kr") + _sticky("kr", cand, CFG["TRACK_MAX"] * mult)
            if c not in cand]
    for p in fetch_many(api.price, need):
        cand[p["code"]] = p
    if not cand:
        log("KIS 등락률 순위 응답 없음 — 관심종목 설정이나 API 권한을 확인하세요")
        return []
    fill_names(api, cand)               # 그래도 비어 있으면 종목 마스터로 보충
    return build_rows(api, "kr", cand)


def _excd_cache() -> dict:
    p = os.path.join(STATE_DIR, "us_excd.json")
    try:
        return json.load(open(p))
    except Exception:
        return {}


def _save_excd(c: dict):
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        json.dump(c, open(os.path.join(STATE_DIR, "us_excd.json"), "w"))
    except Exception:
        pass


def scan_us(universe: str = "focus") -> list[dict]:
    from kis import US_EXCHANGES
    api = kis_api()
    if api is None:
        log("KIS_APP_KEY/SECRET 미설정 → 미국 스캔 생략"); return []
    mult = 2 if universe == "full" else 1
    minx = MINX.get(CFG["BURST_MIN"], "3")
    cand = {}
    for ex in US_EXCHANGES:
        for g in ("1", "0"):               # 해외는 1=상승율, 0=하락율 (국내와 반대)
            for m in api.movers_os(ex, g, limit=CFG["RANK_N"] * mult,
                                   vol_rang=CFG["VOL_RANG"]):
                cand.setdefault(m["code"], m)
        # KIS 가 '최근 N분 거래량이 급증한 종목'을 직접 골라준다. 순간급변 후보로 쓴다.
        for m in api.volume_surge_os(ex, minx=minx, limit=CFG["SURGE_N"] * mult,
                                     vol_rang=CFG["VOL_RANG"]):
            cand.setdefault(m["code"], m)
    cache = _excd_cache()
    need = [s for s in watchlist("us") + _sticky("us", cand, CFG["TRACK_MAX"] * mult)
            if s not in cand]
    # 거래소 탐색은 종목당 한 번뿐이지만 최대 3회 호출이라, 캐시에 없는 것만 먼저 순차로.
    for s in [s for s in need if s not in cache]:
        api.resolve_excd(s, cache)
    _save_excd(cache)
    for p in fetch_many(lambda s: api.price_os(cache[s], s),
                        [s for s in need if cache.get(s)]):
        cand[p["code"]] = p
    if not cand:
        log("해외 순위·현재가 응답 없음 — 해외주식 시세 이용 권한을 확인하세요")
        return []
    return build_rows(api, "us", cand)


# ── 시가총액·종목 종류 ──────────────────────────────────────────────────
_MCAP: dict = {}
_SPAC = re.compile(r"ACQUISITION|BLANK CHECK|\bSPAC\b|CAPITAL INVESTM", re.I)
_ETFNAME = re.compile(r"\bETF\b|\bETN\b|\bFUND\b|\bFD\b|\bTRUST\b|\bTR\b|\b[23]X\b|ULTRA|DAILY", re.I)
_CORPNAME = re.compile(r"\b(INC|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED|PLC|HOLDINGS?|HLDGS|GROUP|SA|NV|AG|SE|"
                       r"LLC|BANCORP|THERAPEUTICS|TECHNOLOGIES|PHARMACEUTICALS)\b\.?", re.I)
_NONCOMMON = re.compile(r"\bWTS?\b|WARRANT|\bUNITS?\b|\bRIGHTS?\b|\d+(\.\d+)?%|\bPERP|\bPFD\b|PREFERRED"
                        r"|\bNOTES?\b|DEBENTURE", re.I)


def fmt_mcap_us(v) -> str:
    """미국 시총(달러) → '$1.2B' 식. 모르면 ''."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    if not v or v != v:
        return ""
    if v >= 1e12:
        return f"${v / 1e12:.2f}T"
    if v >= 1e9:
        return f"${v / 1e9:.1f}B"
    return f"${v / 1e6:,.0f}M"


def fmt_mcap_kr(v) -> str:
    """한국 시총(원) → '1.2조' / '5,300억'. 모르면 ''."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    if not v or v != v:
        return ""
    if v >= 1e12:
        return f"{v / 1e12:.1f}조" if v < 1e13 else f"{v / 1e12:,.0f}조"
    return f"{v / 1e8:,.0f}억"


EX_KO = {"KOSPI": "코스피", "KOSDAQ": "코스닥", "KONEX": "코넥스",
         "NASDAQ": "나스닥", "NYSE": "NYSE", "AMEX": "아멕스"}
EXCD_EX = {"NAS": "NASDAQ", "NYS": "NYSE", "AMS": "AMEX"}
_FX: dict = {}


def mcap_label(r: dict, market: str) -> str:
    """'코스닥, 시총 1,249억원' / '나스닥, 시총 $1.2B≈1.7조원'. 모르는 부분은 빼고, 다 모르면 ''."""
    ex = r.get("ex") or (EXCD_EX.get(str(r.get("excd") or "").upper()) if market == "us" else None)
    exn = EX_KO.get(str(ex or "").upper(), "")
    mc = r.get("mcap")
    mct = ""
    if market == "kr":
        mct = fmt_mcap_kr(mc)
        mct = mct + "원" if mct else ""
    elif market == "us":
        mct = fmt_mcap_us(mc)
        if mct:
            if "rate" not in _FX:
                try:
                    import naver_ref as NR
                    _FX["rate"] = NR.usdkrw(STATE_DIR, log)
                except Exception:
                    _FX["rate"] = None
            fx = _FX.get("rate")
            krw = fmt_mcap_kr(float(mc) * fx) if fx else ""
            if krw:
                mct += f"≈{krw}원"
    parts = [x for x in (exn, f"시총 {mct}" if mct else "") if x]
    return ", ".join(parts)


def mcap_info(market: str, code: str) -> dict | None:
    """{mcap, type} 또는 None(목록에 없음). 목록을 못 받았으면 None."""
    if market not in _MCAP:
        try:
            import naver_ref as NR
            _MCAP[market] = NR.load_mcap(market, STATE_DIR, session_date(market), log)
        except Exception as e:
            log(f"시총 목록 실패({type(e).__name__}) — 시총·종류 필터 없이 진행")
            _MCAP[market] = {}
    rows = _MCAP[market]
    if not rows:
        return None
    if market == "us":
        import naver_ref as NR
        return rows.get(NR.norm_us(code))
    return rows.get(str(code).zfill(6))


# ── 선별 ─────────────────────────────────────────────────────────────────
def prev_close_of(r: dict) -> float:
    """전일 종가. 스냅샷의 현재가·등락률로 되짚는 것이 가장 확실하고(일봉 API 가
    전일 봉을 늦게 올리는 날에도 맞다), 안 되면 일봉에서 받은 값."""
    last, pct = float(r.get("last") or 0), r.get("pct")
    if last > 0 and pct is not None and float(pct) > -99:
        return last / (1 + float(pct) / 100)
    return float(r.get("prev_close") or 0)


def sunk(r: dict) -> str:
    """급등 후 가라앉은 종목이면 이유를. 전일 종가가 ~100거래일 최고 종가보다
    DD_MAX_PCT % 이상 아래 — '순간 급등 → 1/N 로 복귀' 를 되풀이하는 종목의 모양."""
    lim, hi, pc = CFG["DD_MAX_PCT"], r.get("hi_long"), prev_close_of(r)
    if not (lim and hi and pc > 0):
        return ""
    return f"100일 고점 대비 -{lim:g}% 이하" if pc <= hi * (1 - lim / 100) else ""


def too_thin(r: dict) -> str:
    """체결하기 어렵거나 위험이 지나친 종목이면 그 이유를, 아니면 빈 문자열.

    **데이터가 없으면 거르지 않는다.** 거래대금 필드가 안 실려 온 종목까지
    막아 버리면, 필드 하나 빠진 날 알림이 통째로 멈추고 그 사실조차 모른다.
    필터는 값이 있을 때만 작동하고, 없으면 통과시킨 뒤 로그로 드러낸다."""
    mkt = r.get("market") or ("us" if r.get("excd") else "kr")
    if mkt == "fut":                                 # 근월물 선물은 대상 아님
        return ""
    why = sunk(r)
    if why:
        return why
    if mkt == "us":
        return _too_thin_us(r)
    px = float(r.get("last") or 0)
    lo = CFG["MIN_PRICE_KRW"]
    if lo and 0 < px < lo:
        return f"주가 {lo:,.0f}원 미만"
    mi = mcap_info("kr", r["ticker"]) if CFG["MIN_MCAP_KRW"] else None
    if mi and mi.get("type") == "stock" and mi.get("mcap") and mi["mcap"] < CFG["MIN_MCAP_KRW"]:
        return f"시총 {CFG['MIN_MCAP_KRW'] / 1e8:,.0f}억 미만"

    val = float(r.get("value") or 0)
    need = CFG["MIN_TURNOVER_KRW"]
    if need and val > 0:
        # 지금까지 쌓인 거래대금을 하루 전체로 환산한다. 장 초반 몇 분은
        # 분모가 너무 작아 아무 종목이나 통과하므로 하한을 둔다.
        frac = max(elapsed_frac(r.get("market") or "kr"), 0.08)
        if val / frac < need:
            return f"일환산 거래대금 {need / 1e8:,.0f}억 미만"

    cap = CFG["MAX_SD_PCT"]
    sd = r.get("sd_daily")
    if cap and sd and sd * 100 > cap:
        return f"일간 변동성 {cap:g}% 초과"
    return ""


def _too_thin_us(r: dict) -> str:
    name = str(r.get("name") or "")
    spac = bool(_SPAC.search(name))
    if CFG["US_COMMON_ONLY"]:
        # BRK/B·BF/B 같은 보통주 클래스는 살리고, /U·/WS·/R (유닛·워런트·권리) 만 뺀다
        tail = str(r["ticker"]).split("/", 1)[1].upper() if "/" in str(r["ticker"]) else ""
        if tail in ("U", "UN", "W", "WS", "WT", "R", "RT") or _NONCOMMON.search(name):
            return "보통주 아님(워런트·유닛·우선주 등)"
    mi = mcap_info("us", r["ticker"]) if (CFG["US_COMMON_ONLY"] or CFG["MIN_MCAP_USD"]) else None
    if mi:
        if CFG["US_COMMON_ONLY"] and mi.get("type") not in (None, "stock"):
            return "ETF·ETN(레버리지 포함)"
        if (CFG["MIN_MCAP_USD"] and not spac and mi.get("mcap")
                and mi["mcap"] < CFG["MIN_MCAP_USD"]):
            return f"시총 ${CFG['MIN_MCAP_USD'] / 1e6:,.0f}M 미만"
    elif CFG["US_COMMON_ONLY"] and not spac:
        # 네이버 미국 시총 목록에는 보통주만 있다 (2026-10-12 러너 확인: ETF·워런트·우선주 없음).
        # 목록에 없으면서 이름이 회사 같지 않으면(GLD·UNG·'2X LONG … DAILY ETF' 등) ETF 류로 본다.
        # 상장 며칠 된 신규 상장사는 목록에 늦게 올라오므로 INC·CORP 같은 이름이면 살린다.
        if _ETFNAME.search(name) or (_MCAP.get("us") and not _CORPNAME.search(name)):
            return "ETF·ETN(레버리지 포함)"
    lo, pc = CFG["MIN_PRICE_USD"], prev_close_of(r)
    if lo and 0 < pc < lo:
        return f"전일종가 ${lo:g} 미만"
    val, need = float(r.get("value") or 0), CFG["MIN_TURNOVER_USD"]
    if need and val > 0:
        frac = max(elapsed_frac("us"), 0.08)
        if val / frac < need:
            return f"일환산 거래대금 ${need / 1e6:,.0f}M 미만"
    cap, sd = CFG["MAX_SD_PCT_US"], r.get("sd_daily")
    if cap and sd and sd * 100 > cap:
        return f"일간 변동성 {cap:g}% 초과"
    return ""


def realert_block(prev: dict | None, pct: float) -> str:
    """오늘 이미 알린 종목을 또 알릴지. 막아야 하면 이유를, 알려도 되면 빈 문자열."""
    if not prev:
        return ""
    if int(prev.get("n") or 0) >= CFG["MAX_PER_TICKER_DAY"]:
        return "종목당 하루 상한"
    p0 = float(prev.get("pct") or 0.0)
    if p0 * pct < 0 and abs(pct) >= CFG["MIN_ABS_PCT"]:
        return ""                                   # 방향이 뒤집혔다 — 새 정보
    need = max(CFG["REALERT_PP"], CFG["REALERT_REL"] * abs(p0))
    if p0 * pct >= 0 and abs(pct) - abs(p0) >= need:
        return ""                                   # 같은 방향으로 크게 더 갔다
    return "움직임 확대 없음"


_LOGGED: dict = {}


def log_once(key: str, line: str) -> None:
    """60초 루프에서 같은 줄을 매 회차 찍지 않는다 — 내용이 바뀔 때만."""
    if _LOGGED.get(key) != line:
        _LOGGED[key] = line
        log(line)


def pick(rows: list[dict], st: dict, limit: int, market: str | None = None) -> list[dict]:
    """세 경로 중 하나라도 걸리면 알린다.
      (A) 일중 누적: 절대 등락률 + 일간변동성 대비 z + 거래량 동반
      (B) 순간 급변: 최근 N분 변동이 그 구간 기준으로 이례적 + 그 구간 거래량 동반
      (C) 관심종목: 낮은 문턱, 거래량 무관, 시장 대비 초과 등락 (market 을 줄 때만)

    걸린 뒤에는 '오늘 이미 알렸나' 와 체결성·위험 필터를 거친다. 관심종목은
    사용자가 직접 고른 것이라 필터를 건너뛴다."""
    out = []
    thin, held = {}, {}
    core = set(watchlist(market)) if market in ("us", "kr") else set()
    bench = {"us": env("CORE_BENCH_US", "SPY"), "kr": env("CORE_BENCH_KR", "069500")}.get(market)
    bpct = next((b.get("pct") for b in rows if b.get("ticker") == bench), None)
    seen = st.setdefault("seen", {})

    def ok(vr):
        return (not (vr is not None and vr == vr)) or vr >= CFG["VOL_RATIO_MIN"]

    for r in rows:
        z = r.get("z") or 0.0
        pct = float(r.get("pct") or 0.0)
        hit_day = (abs(pct) >= CFG["MIN_ABS_PCT"]
                   and abs(z) >= CFG["Z_THRESHOLD"] and ok(r.get("vol_ratio")))

        hit_burst = False
        b, sd_d = r.get("burst"), r.get("sd_daily")
        if b is not None and sd_d and abs(b) * 100 >= CFG["BURST_MIN_PCT"]:
            # 일간변동성을 '실제로 측정된' 구간 길이로 환산한다. 폴링이 밀려 구간이
            # 넓어지면 기대 변동폭도 함께 커져야 하고, 아니면 임계가 헐거워진다.
            # 세션 길이는 시장마다 다르다 (주식 390분, 해외선물 23시간).
            # 선물에 390분을 쓰면 임계가 1.9배 헐거워져 오탐이 쏟아진다.
            bmin = r.get("burst_min") or CFG["BURST_MIN"]
            sd_b = sd_d * (bmin / (r.get("session_min") or SESSION_MIN)) ** 0.5
            if sd_b > 0:
                r["z_burst"] = b / sd_b
                bvr = r.get("burst_vol_ratio")
                hit_burst = abs(r["z_burst"]) >= CFG["BURST_Z"] and ok(
                    bvr if bvr is not None else r.get("vol_ratio"))

        is_core = r["ticker"] in core
        hit_core = False
        if is_core and not (hit_day or hit_burst):
            rel_ok = (bpct is None or r["ticker"] == bench
                      or abs(pct - float(bpct)) >= CFG["CORE_MIN_REL_PCT"])
            hit_core = (abs(pct) >= CFG["CORE_MIN_ABS_PCT"]
                        and abs(z) >= CFG["CORE_Z"] and rel_ok)
        if not (hit_day or hit_burst or hit_core):
            continue

        # ── 여기부터는 '걸린' 종목만. 막힌 이유를 세어 로그로 남긴다 ──
        if on_cooldown(st, r["ticker"]):
            held["쿨다운"] = held.get("쿨다운", 0) + 1
            continue
        prev = seen.get(r["ticker"])
        why = realert_block(prev, pct)
        if why:
            held[why] = held.get(why, 0) + 1
            continue
        if not is_core:
            why = too_thin(r)
            if why:
                thin[why] = thin.get(why, 0) + 1
                continue
        r["core"] = is_core
        if prev:
            r["prev_alert_pct"], r["alert_n"] = prev.get("pct"), int(prev.get("n") or 0) + 1
        r["trigger"] = ("관심종목" if hit_core
                        else "순간급변" if hit_burst and not hit_day
                        else "급변+누적" if hit_burst else "누적")
        out.append(r)
    # 관심종목을 먼저 (순위에 밀려 안 보이던 것이 이 기능의 목적), 그다음 지금
    # 벌어지고 있는 것(순간급변), 각 그룹 안에서는 이례적인 순서로.
    # 순간 z 와 일간 z 는 같은 척도가 아니므로 섞어서 크기 비교하지 않는다.
    out.sort(key=lambda x: (0 if x.get("core") else 1,
                            0 if "급변" in x.get("trigger", "") else 1,
                            -abs((x.get("z_burst") if "급변" in x.get("trigger", "")
                                  else x.get("z")) or 0)))
    # 낮은 문턱으로만 걸린 관심종목은 한 번에 몇 개까지 — 시장이 크게 빠지는 날
    # 대형주 수십 개가 예산을 다 먹지 않게.
    n_core, kept = 0, []
    for x in out:
        if x.get("trigger") == "관심종목":
            n_core += 1
            if n_core > CFG["CORE_MAX_PER_SCAN"]:
                continue
        kept.append(x)
    # 필터가 실제로 무엇을 얼마나 잘랐는지 남긴다. 임계는 감이 아니라 이 숫자와
    # signals.jsonl 을 보고 조정해야 한다. 아무것도 안 잘리면 필터는 없는 셈이고,
    # 다 잘리면 알림이 사라진 이유가 여기 있다.
    if thin:
        log_once("thin", "체결성·위험 필터: "
                 + ", ".join(f"{k} {v}건" for k, v in sorted(thin.items())))
    if held:
        log_once("held", "재알림 보류: "
                 + ", ".join(f"{k} {v}건" for k, v in sorted(held.items())))
    return kept[:limit]


# ── 귀인 ─────────────────────────────────────────────────────────────────
def _attrib_client():
    key = env("ANTHROPIC_API_KEY")
    if not key:
        return None
    try:
        import anthropic
    except ImportError:
        log("anthropic 미설치 → 귀인 생략"); return None
    ws = env("ANTHROPIC_WORKSPACE_ID")
    return anthropic.Anthropic(api_key=key,
                               default_headers={"anthropic-workspace-id": ws} if ws else None)


# ── Anthropic 사용량 집계 ────────────────────────────────────────────────
# 잡이 끝날 때 한 줄 요약을 GitHub 주석(::notice::)으로 남긴다. 로그는 몇 시간짜리라
# 찾기 어렵지만 주석은 실행 요약 화면에 바로 보이고 API 로도 모을 수 있다.
# 단가 ($/MTok): 입력·출력·캐시읽기·캐시쓰기, 웹검색은 회당 $0.01.
PRICE = {"sonnet": (2.0, 10.0, 0.2, 2.5), "haiku": (1.0, 5.0, 0.1, 1.25), "opus": (5.0, 25.0, 0.5, 6.25)}
_USE = {"calls": 0, "in": 0, "out": 0, "cr": 0, "cw": 0, "search": 0}


def _use_add(u) -> None:
    g = lambda k: int(getattr(u, k, 0) or 0)
    _USE["calls"] += 1
    _USE["in"] += g("input_tokens"); _USE["out"] += g("output_tokens")
    _USE["cr"] += g("cache_read_input_tokens"); _USE["cw"] += g("cache_creation_input_tokens")
    _USE["search"] += int(getattr(getattr(u, "server_tool_use", None), "web_search_requests", 0) or 0)


def use_cost() -> float:
    m = next((v for k, v in PRICE.items() if k in CFG["MODEL"].lower()), PRICE["sonnet"])
    return (_USE["in"] * m[0] + _USE["out"] * m[1] + _USE["cr"] * m[2] + _USE["cw"] * m[3]) / 1e6 \
        + _USE["search"] * 0.01


@atexit.register
def _use_report() -> None:
    if not _USE["calls"]:
        return
    line = (f"호출 {_USE['calls']}회 · 검색 {_USE['search']}회 · 입력 {_USE['in']:,} · 출력 {_USE['out']:,} · "
            f"캐시읽기 {_USE['cr']:,} 토큰 → 약 ${use_cost():.2f}")
    log("Anthropic 사용량: " + line)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::notice title=Anthropic 사용량 ({os.environ.get('GITHUB_JOB', '')})::{line}", flush=True)


NEWS_SYSTEM = SYSTEM.replace("웹 검색으로 확인한", "아래에 주어진 기사·공시 목록에서 확인되는") + """

[이번 작업] 웹 검색은 쓸 수 없다. 종목마다 최근 24시간 네이버 뉴스·공시 제목 목록이 주어진다.
그 목록 안에서 급등락을 설명하는 사건을 고른다. 목록에 그런 사건이 없으면 cause 를
"확인된 촉발 사건 없음" 으로 둔다. sources 의 url 은 비워 두고 title 에 기사·공시 제목을 쓴다."""


BG_SYSTEM = """당신은 한국 증시 장중 급등 종목의 '배경'을 정리하는 분석가다.
아래 종목들은 최근 24시간 안에 종목 이름이 들어간 기사·공시가 없었다. 종목마다
(1) 회사 업종·사업 요약, (2) 최근 3일 종목 관련 기사·공시, (3) 최근 3일 정책·테마 뉴스 제목이 주어진다.

[할 일]
- cause: (2)에 오늘 움직임을 직접 설명하는 사건(종목 이름이 나온 기사·공시)이 있으면 1문장으로 쓰고 끝에 '(최근 3일 기사)'를 붙인다.
  그런 사건이 없으면 빈 문자열.
- background: (3)·(2) 가운데 이 회사의 사업과 직접 연결되는 정책·테마·업황 뉴스만 골라 1문장으로 쓴다.
  날짜가 있으면 넣는다 (예: '12/24 비대면진료 정식 시행 — 똑닥 운영사 연결 편입 회사라 비대면진료 테마로 묶임').
  연결이 약하거나 근거 제목이 없으면 빈 문자열. 이것은 '같이 움직였을 가능성'이지 확정된 원인이 아니다.
- sources: background·cause 근거가 된 기사 제목 1~2개 (title 만, url 은 비움).

[금지]
- 주어진 제목에 없는 사건·숫자를 지어내지 마라. 없으면 비워 두는 것이 정상이다.
- '매수세 유입', '투자심리 개선' 같은 동어반복, 목표가·전망 금지.

[출력] JSON 객체 하나만, 코드블록 금지. 문자열 안에 큰따옴표·줄바꿈 금지.
{"items":[{"ticker":"...","cause":"","background":"...","sources":[{"title":"..."}]}]}"""

BG_KW_SYSTEM = """한국 상장사의 업종·사업 요약을 보고, 그 회사가 증시에서 묶일 만한 정책·테마 뉴스 검색어를
종목마다 2개 고른다. 각 검색어는 2~4단어 한국어 (예: '비대면진료', '전자의무기록 EMR', '사이버보안 해킹').
회사 이름은 넣지 않는다. JSON 하나만: {"items":[{"ticker":"...","kw":["...","..."]}]}"""


def _gnews(q: str, n: int = 6) -> list[str]:
    """구글 뉴스 RSS (한국어, 최근 3일) → '[뉴스 MM/DD HH:MM 매체] 제목'. 실패하면 []."""
    import html as _h, email.utils as _eu
    try:
        r = requests.get("https://news.google.com/rss/search", timeout=10,
                         params={"q": f"{q} when:3d", "hl": "ko", "gl": "KR", "ceid": "KR:ko"},
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0"})
        out = []
        for it in re.findall(r"<item>(.*?)</item>", r.text, re.S)[:n]:
            t = re.search(r"<title>(.*?)</title>", it, re.S)
            d = re.search(r"<pubDate>(.*?)</pubDate>", it)
            src = re.search(r"<source[^>]*>(.*?)</source>", it)
            when = ""
            if d:
                try:
                    when = _eu.parsedate_to_datetime(d.group(1)).astimezone(KST).strftime("%m/%d %H:%M")
                except Exception:
                    pass
            title = _h.unescape(t.group(1)).strip() if t else ""
            if src and title.endswith(" - " + _h.unescape(src.group(1))):
                title = title[: -len(" - " + _h.unescape(src.group(1)))]
            if title:
                out.append(f"[뉴스 {when} {_h.unescape(src.group(1)) if src else ''}] {title}")
        return out
    except Exception:
        return []


def _attribute_background(picks: list[dict], out: dict, NR) -> None:
    """24시간 기사 없는 한국 종목에 최근 3일 종목 기사·정책·테마 뉴스로 '배경' 을 붙인다 (Claude 2회, 묶음)."""
    cli = _attrib_client()
    if cli is None or not CFG["KR_BG_NEWS"]:
        return
    tgt = [r for r in picks if "기사·공시 없음" in str((out.get(r["ticker"]) or {}).get("cause"))][:CFG["KR_BG_MAX"]]
    if not tgt:
        return
    prof, own = {}, {}
    for r in tgt:
        t = r["ticker"]
        try:
            prof[t] = NR.kr_profile(t)
        except Exception:
            prof[t] = {}
        try:
            own[t] = (NR.kr_headlines(t, hours=72)[1] or [])[:8]
        except Exception:
            own[t] = []
        own[t] += _gnews(f'"{r.get("name") or t}"', 6)

    def _call(system, lines, max_tokens):
        msg = cli.messages.create(model=CFG["MODEL"], max_tokens=max_tokens,
                                  system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                                  messages=[{"role": "user", "content": "\n".join(lines)}])
        _use_add(msg.usage)
        return parse_items("".join(b.text for b in msg.content if getattr(b, "type", "") == "text"),
                           stop=getattr(msg, "stop_reason", None))

    try:
        lines = []
        for r in tgt:
            pf = prof[r["ticker"]]
            lines.append(f"- {r['ticker']} {r.get('name') or ''}: 업종 {pf.get('wics') or '?'} · {pf.get('summary') or '요약 없음'}")
        kws = {i.get("ticker"): [k for k in (i.get("kw") or []) if isinstance(k, str)][:2]
               for i in _call(BG_KW_SYSTEM, lines, 600)}
    except Exception as e:
        log(f"배경 검색어 실패: {type(e).__name__} {str(e)[:120]}")
        kws = {}
    lines = [f"현재 {dt.datetime.now(KST):%Y-%m-%d %H:%M} KST", ""]
    for r in tgt:
        t, pf = r["ticker"], prof[r["ticker"]]
        theme = []
        for kw in kws.get(t, []):
            theme += [f"({kw}) {h}" for h in _gnews(kw, 5)]
        lines.append(f"## {r.get('name') or t} ({t})  {r['pct']:+.1f}%  [{r.get('trigger', '')}]")
        lines.append(f"(1) 업종 {pf.get('wics') or '?'} · {pf.get('summary') or '요약 없음'}")
        lines.append("(2) 최근 3일 종목 기사·공시:" + ("" if own[t] else " 없음"))
        lines += [f"  - {h}" for h in own[t][:12]]
        lines.append("(3) 최근 3일 정책·테마 뉴스:" + ("" if theme else " 없음"))
        lines += [f"  - {h}" for h in theme[:10]]
        lines.append("")
    lines.append(f'각 종목을 items 에 하나씩, ticker 는 "{tgt[0]["ticker"]}" 형식 그대로.')
    try:
        items = _call(BG_SYSTEM, lines, 1500)
    except Exception as e:
        log(f"배경 정리 실패: {type(e).__name__} {str(e)[:120]}")
        return
    nb = nc = 0
    for i in items:
        a = out.get(i.get("ticker"))
        if not a:
            continue
        if (i.get("cause") or "").strip():
            a["cause"], a["confidence"] = i["cause"].strip(), "low"
            nc += 1
        if (i.get("background") or "").strip():
            a["background"] = i["background"].strip()
            nb += 1
        if i.get("sources"):
            a["sources"] = [x for x in i["sources"] if isinstance(x, dict)][:2]
    log(f"배경(최근 3일): 대상 {len(tgt)} · 원인 보강 {nc} · 배경 {nb}")


def attribute(picks: list[dict], market: str) -> dict:
    """원인 귀인. 한국은 네이버 기사·공시 → (없으면 생략), 받지 못한 종목만 웹검색."""
    if not picks:
        return {}
    if market != "kr" or not CFG["KR_NEWS_ATTRIB"]:
        return _attribute_web(picks, market)
    try:
        import naver_ref as NR
    except Exception:
        return _attribute_web(picks, market)
    heads, out, web = {}, {}, []
    for r in picks:
        got, items = NR.kr_headlines(r["ticker"])
        if not got:
            web.append(r)                         # 목록 자체를 못 받음 → 예전 방식
        elif not items:
            out[r["ticker"]] = {"ticker": r["ticker"], "confidence": "low",
                                "cause": "확인된 촉발 사건 없음 (최근 24시간 기사·공시 없음)"}
        else:
            heads[r["ticker"]] = items
    with_news = [r for r in picks if r["ticker"] in heads]
    if with_news:
        out.update(_attribute_news(with_news, heads))
    if web:
        out.update(_attribute_web(web, market))
    log(f"귀인(한국): 기사 있음 {len(with_news)} · 기사 없음 {sum(1 for v in out.values() if '기사·공시 없음' in str(v.get('cause')))}"
        f" · 웹검색 {len(web)}")
    try:
        _attribute_background(picks, out, NR)
    except Exception as e:
        log(f"배경(최근 3일) 실패: {type(e).__name__} {str(e)[:120]}")
    # 회사 설명(↳)이 비면 — 기사가 없어 Claude 를 부르지 않은 종목, 신규상장 등 — 와이즈리포트 업종·사업 요약으로 채운다
    need, why = 0, []
    for r in picks:
        a = out.setdefault(r["ticker"], {"ticker": r["ticker"]})
        if a.get("context"):
            continue
        need += 1
        try:
            pf = NR.kr_profile(r["ticker"], why)
        except Exception as e:
            pf = {}
            why.append(type(e).__name__)
        if pf.get("summary") or pf.get("wics"):
            a["context"] = " · ".join(x for x in (f"[{pf['wics']}]" if pf.get("wics") else "",
                                                   pf.get("summary") or "") if x)
    if need:   # 종목명은 남기지 않는다 (공개 저장소 QUIET_LOG)
        log(f"회사 설명(와이즈리포트): {need - len(why)}/{need} 채움" + (f" · 실패 {', '.join(why)}" if why else ""))
    return out


def _attribute_news(picks: list[dict], heads: dict) -> dict:
    cli = _attrib_client()
    if cli is None:
        return {}
    now = dt.datetime.now(KST)
    lines = [f"한국 증시 — 현재 {now:%Y-%m-%d %H:%M} KST", "",
             "아래 종목이 평소 변동성 대비 이례적으로 크게 움직이고 있다.",
             "종목마다 붙은 최근 기사·공시 목록에서 원인을 찾아라.", ""]
    for r in picks:
        nm = r.get("name") or r["ticker"]
        lines.append(f"## {nm} ({r['ticker']})  {r['pct']:+.1f}%  (일간변동성 대비 {r.get('z', 0):+.1f}σ) "
                     f"[{r.get('trigger', '')}]")
        lines += [f"- {h}" for h in heads.get(r["ticker"], [])]
        lines.append("")
    lines += [f'각 종목을 items 에 하나씩, ticker 는 "{picks[0]["ticker"]}" 형식 그대로 쓴다.']
    try:
        msg = cli.messages.create(
            model=CFG["MODEL"], max_tokens=min(CFG["MAX_TOKENS"], 3000),
            system=[{"type": "text", "text": NEWS_SYSTEM, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": "\n".join(lines)}])
    except Exception as e:
        m = str(e)
        log(f"귀인(기사) API 실패: {m[:300]}")
        if "anthropic-workspace-id" in m:
            log("  → 조직 범위 키입니다. ANTHROPIC_WORKSPACE_ID 를 설정하세요.")
        return {}
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    u = msg.usage
    _use_add(u)
    log(f"귀인(기사): 토큰 in {getattr(u, 'input_tokens', 0):,} / out {getattr(u, 'output_tokens', 0):,}")
    items = parse_items(text, stop=getattr(msg, "stop_reason", None))
    return {i.get("ticker"): i for i in items if i.get("ticker")}


def _attribute_web(picks: list[dict], market: str) -> dict:
    cli = _attrib_client()
    if cli is None or not picks:
        return {}
    now = dt.datetime.now(KST if market == "kr" else ET)
    mk = {"us": "미국 증시", "kr": "한국 증시", "fut": "해외선물(CME)"}[market]
    lines = [f"{mk} — 현재 {now:%Y-%m-%d %H:%M} ({'KST' if market=='kr' else 'ET'})", "",
             "아래 종목이 평소 변동성 대비 이례적으로 크게 움직이고 있다.",
             "각각의 원인을 웹 검색으로 확인하라. 오늘 날짜 기준 최신 뉴스를 우선한다.",
             "'순간급변' 표시가 있으면 바로 몇 분 사이에 움직인 것이므로",
             "방금 나온 속보·공시를 먼저 찾아라.", ""]
    if market == "fut":
        lines.insert(2, "종목은 CME 해외선물 근월물이다. 원자재·지수·금리·통화 선물이므로 "
                        "개별 기업 뉴스가 아니라 매크로 지표, 재고·수급 발표, 지정학, "
                        "중앙은행 발언 쪽에서 원인을 찾아라.")
    for r in picks:
        nm = r.get("name") or r["ticker"]
        lab = r["ticker"] if nm == r["ticker"] else f"{nm} ({r['ticker']})"
        vr = r.get("vol_ratio")
        vtxt = f", 거래량 평소의 {vr:.1f}배" if (vr is not None and vr == vr and vr) else ""
        b = r.get("burst")
        btxt = (f", 최근 {r.get('burst_min') or CFG['BURST_MIN']:.0f}분 {b*100:+.1f}%"
                if b is not None else "")
        lines.append(f"- {lab}  {r['pct']:+.1f}%  (일간변동성 대비 {r.get('z',0):+.1f}σ"
                     f"{btxt}{vtxt}) [{r.get('trigger','')}]")
    lines += ["", f'각 종목을 items 에 하나씩, ticker 는 "{picks[0]["ticker"]}" 형식 그대로 쓴다.',
              "확인되는 사건이 없으면 cause 를 \"확인된 촉발 사건 없음\" 으로 둔다."]
    try:
        msg = cli.messages.create(
            model=CFG["MODEL"], max_tokens=CFG["MAX_TOKENS"],
            system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": "\n".join(lines)}],
            tools=[{"type": "web_search_20250305", "name": "web_search",
                    "max_uses": min(CFG["SEARCH_PER_NAME"] * len(picks), 12)}])
    except Exception as e:
        m = str(e)
        log(f"귀인 API 실패: {m[:400]}")
        if "anthropic-workspace-id" in m:
            log("  → 조직 범위 키입니다. ANTHROPIC_WORKSPACE_ID 를 설정하세요.")
        return {}
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    text = re.sub(r"[<(]\s*/?\s*cite\b[^>)]*[>)]?", "", text).replace("</cite>", "")
    u = msg.usage
    _use_add(u)
    log(f"귀인: 검색 {getattr(getattr(u,'server_tool_use',None),'web_search_requests',0) or 0}회, "
        f"토큰 in {getattr(u,'input_tokens',0):,} / out {getattr(u,'output_tokens',0):,}")
    items = parse_items(text, stop=getattr(msg, "stop_reason", None))
    return {i.get("ticker"): i for i in items if i.get("ticker")}


def _repair_json(raw: str) -> str:
    """모델이 흔히 내는 사소한 흠을 고친다. 내용은 건드리지 않는다."""
    s = re.sub(r",\s*([}\]])", r"\1", raw)          # 뒤따르는 쉼표
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    # 문자열 안에 그대로 들어온 줄바꿈 (JSON 에서는 불법)
    out, inside, esc = [], False, False
    for ch in s:
        if esc:
            out.append(ch); esc = False; continue
        if ch == "\\":
            out.append(ch); esc = True; continue
        if ch == '"':
            inside = not inside
        if inside and ch in "\r\n":
            out.append(" "); continue
        out.append(ch)
    return "".join(out)


def _salvage_items(raw: str) -> list[dict]:
    """JSON 으로 못 읽을 때 항목을 하나씩 긁어낸다.

    원인 분석을 다 받아 놓고 따옴표 하나 때문에 4건을 통째로 버리는 것보다,
    읽히는 만큼이라도 건지는 편이 낫다. 알림은 이미 나가기로 정해진 상태다."""
    out, marks = [], [m.start() for m in re.finditer(r'"ticker"\s*:', raw)]
    for i, st in enumerate(marks):
        seg = raw[st: marks[i + 1] if i + 1 < len(marks) else len(raw)]
        t = re.search(r'"ticker"\s*:\s*"([^"]+)"', seg)
        if not t:
            continue
        def grab(key):
            g = re.search(rf'"{key}"\s*:\s*"(.*?)"\s*(?:,\s*"|\}}|\]|$)', seg, re.S)
            return re.sub(r"\s+", " ", g.group(1)).strip() if g else ""
        it = {"ticker": t.group(1), "cause": grab("cause"), "context": grab("context"),
              "confidence": (re.search(r'"confidence"\s*:\s*"(\w+)"', seg) or [None, ""])[1]}
        it["sources"] = [{"url": u} for u in re.findall(r'"url"\s*:\s*"(https?://[^"]+)"', seg)[:2]]
        if it["cause"]:
            out.append(it)
    return out


def parse_items(text: str, stop=None) -> list[dict]:
    """모델 출력에서 items 를 꺼낸다. 깨끗한 JSON → 수선 → 부분 회수 순으로 시도."""
    t = re.sub(r"```(?:json)?", "", text).strip()
    mm = re.search(r"\{.*\}", t, re.S)
    if not mm:
        log(f"귀인 응답에 JSON 없음 (stop={stop}) 앞부분: {t[:120]!r}")
        return []
    raw = mm.group(0)
    for cand in (raw, _repair_json(raw)):
        try:
            got = json.loads(cand).get("items", [])
            if isinstance(got, list):
                return got
        except json.JSONDecodeError as e:
            err, pos = e, e.pos
    salvaged = _salvage_items(raw)
    # 무엇 때문에 깨졌는지 보이도록 문제 지점 주변을 남긴다
    log(f"귀인 JSON 파싱 실패: {err} — 부분 회수 {len(salvaged)}건. "
        f"문제 부근: {raw[max(0, pos - 60):pos + 60]!r}")
    return salvaged


# ── 전수 로깅 ────────────────────────────────────────────────────────────
# 승인 여부와 무관하게 **모든 알림**을 남긴다. 반자동으로 체결된 것만 보면
# 그것은 고른 표본이라, "이 신호에 엣지가 있나" 에는 답할 수 없다. 나중에
# backfill.py 가 여기에 T+1·T+5 수익률을 채워 넣는다.
def _num(x):
    """NaN/inf 는 JSON 으로 못 쓴다 (json.dumps 가 표준 위반 문자열을 뱉는다)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None


def log_signals(picks: list[dict], attrib: dict, market: str) -> None:
    now = dt.datetime.now(KST if market == "kr" else ET)
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        with open(os.path.join(STATE_DIR, "signals.jsonl"), "a", encoding="utf-8") as f:
            for r in picks:
                a = attrib.get(r["ticker"], {})
                f.write(json.dumps({
                    "ts": int(time.time()), "date": now.strftime("%Y%m%d"),
                    "hhmm": now.strftime("%H:%M"), "market": market,
                    "ticker": r["ticker"], "name": r.get("name"), "excd": r.get("excd"),
                    "px": _num(r.get("last")), "pct": _num(r.get("pct")),
                    "z": _num(r.get("z")), "sd_daily": _num(r.get("sd_daily")),
                    "burst": _num(r.get("burst")), "burst_min": _num(r.get("burst_min")),
                    "vol_ratio": _num(r.get("vol_ratio")),
                    # 거래대금(원/달러). 소형주를 사후에 걸러내려면 이게 있어야 한다.
                    "value": _num(r.get("value")),
                    "trigger": r.get("trigger"), "core": bool(r.get("core")),
                    "alert_n": int(r.get("alert_n") or 1),
                    "prev_close": _num(r.get("prev_close")), "hi_long": _num(r.get("hi_long")),
                    "cause": a.get("cause"),
                    "confidence": a.get("confidence"),
                    "bg": a.get("background") or None,      # 최근 3일 정책·테마 배경 (성과 비교용)
                    "mcap": _num(r.get("mcap")), "q": r.get("q"), "q_hit": r.get("q_hit"),
                    "lc_oversold": bool(r.get("lc_oversold")), "chase_warn": bool(r.get("chase_warn")),
                    "pur": r.get("pur"), "pur_hit": r.get("pur_hit"), "pur_warn": r.get("pur_warn"),
                    "hi_dist": r.get("hi_dist"),
                    "regime_wr": (_REGIME.get(market) or {}).get("wr"),
                }, ensure_ascii=False) + "\n")
    except Exception as e:
        log(f"신호 로깅 실패: {str(e)[:80]}")


# ── 모의투자 반자동 ──────────────────────────────────────────────────────
_PAPER: dict = {}


def paper_on(market: str) -> bool:
    """한국장에서만 버튼을 단다. 미국 알림이 오는 시간엔 주무시므로 승인이
    불가능하고, 만료만 쌓여 데이터가 지저분해진다."""
    if market == "us":
        return bool(CFG["PAPER"]) and bool(CFG["PAPER_US"])
    return bool(CFG["PAPER"]) and market == "kr"


def _paper_mod():
    """paper.py 를 불러온다. 없으면 None.

    파일을 손으로 올리다 보면 monitor.py 만 갱신하고 paper.py 를 빠뜨리는 일이
    생긴다. 그때 예외가 나면 send() 앞에서 터져서 **알림이 통째로 사라진다.**
    반자동은 부가 기능이고 알림이 본체다. 없으면 없는 대로 돌아야 한다."""
    if "mod" in _PAPER:
        return _PAPER["mod"]
    try:
        import paper as P
    except Exception as e:
        log(f"paper.py 를 불러오지 못해 반자동 체결을 끕니다 ({type(e).__name__}) "
            "— 알림과 로깅은 그대로 돕니다")
        P = None
    _PAPER["mod"] = P
    return P


def paper_ctx():
    """(PaperKIS, 장부). 준비가 안 됐으면 (None, None)."""
    if "pk" in _PAPER:
        return _PAPER["pk"], _PAPER["bk"]
    P = _paper_mod()
    if P is None:
        _PAPER["pk"] = _PAPER["bk"] = None
        return None, None
    key, sec = env("KIS_PAPER_APP_KEY"), env("KIS_PAPER_APP_SECRET")
    acct = env("KIS_PAPER_ACCOUNT")
    if not (key and sec and acct):
        log("모의투자 키/계좌 미설정 → 반자동 체결 비활성 (알림·로깅은 그대로)")
        _PAPER["pk"] = _PAPER["bk"] = None
        return None, None
    try:
        pk = P.PaperKIS(key, sec, acct, state_dir=STATE_DIR, log=log)
        _PAPER["pk"], _PAPER["bk"] = pk, P.load_book(STATE_DIR)
        try:
            api = kis_api()
            m = P.switch_account(pk, _PAPER["bk"], (lambda c: api.price(c)) if api else (lambda c: None), log, "국내")
            if m:
                P.save_book(STATE_DIR, _PAPER["bk"], log)
                _tg_text(m)
        except Exception as e:
            log(f"계좌 교체 확인 실패: {type(e).__name__} {str(e)[:80]}")
    except Exception as e:
        log(f"모의투자 초기화 실패 → 반자동 비활성: {type(e).__name__} {str(e)[:100]}")
        _PAPER["pk"] = _PAPER["bk"] = None
    return _PAPER["pk"], _PAPER["bk"]


def paper_log(bk: dict):
    """모의투자 쪽 로그용. QUIET_LOG 면 장부에 있는 종목명·코드를 가린다.

    공개 저장소의 Actions 로그는 누구나 읽는다. paper.py 는 청산·편입 사유를
    종목명과 함께 남기고, paper_pump 는 텔레그램 메시지를 로그에도 그대로
    찍었다 — 그래서 QUIET_LOG 를 켜도 모의투자 쪽만은 이름이 새고 있었다.
    장부(보유·대기·최근 청산)에 오른 이름과 코드를 로그 직전에 지운다."""
    if not CFG["QUIET_LOG"]:
        return log

    def plog(*a):
        s = " ".join(map(str, a))
        hide = set()
        for k, v in (bk.get("positions") or {}).items():
            hide.update((k, str(v.get("name") or "")))
        for k, v in (bk.get("pending") or {}).items():
            hide.update((str(v.get("code") or k.split("|")[0]), str(v.get("name") or "")))
        for c in (bk.get("closed") or [])[-50:]:
            hide.update((str(c.get("_code") or ""), str(c.get("name") or "")))
        for n in sorted((h for h in hide if len(h) >= 2), key=len, reverse=True):
            s = s.replace(n, "●●")
        log(s)
    return plog


def _tg_text(text: str) -> None:
    tok, cid = env("TELEGRAM_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not (tok and cid and text):
        return
    F.send(tok, cid, F.md(text), log=log)


def paper_ctx_us():
    """(PaperOS, 미국 장부). 준비가 안 됐으면 (None, None)."""
    if "pos_us" in _PAPER:
        return _PAPER["pos_us"], _PAPER["bk_us"]
    _PAPER["pos_us"] = _PAPER["bk_us"] = None
    P = _paper_mod()
    key, sec, acct = env("KIS_PAPER_APP_KEY"), env("KIS_PAPER_APP_SECRET"), env("KIS_PAPER_ACCOUNT")
    if P is None or not (key and sec and acct):
        log("미국 모의투자 키/계좌 미설정 → 미국 자동주문 비활성 (알림·로깅은 그대로)")
        return None, None
    try:
        import paper_us as PU
        pk = P.PaperKIS(key, sec, acct, state_dir=STATE_DIR, log=log)
        bk = PU.load_book(STATE_DIR)
        api = kis_api()
        m = P.switch_account(pk, bk, (lambda c: (api.price_os((bk["positions"].get(c) or {}).get("excd") or "NAS", c)
                                                 if api else None)), log, "미국")
        if m:
            PU.save_book(STATE_DIR, bk, log)
            _tg_text(m)
        _PAPER["pos_us"], _PAPER["bk_us"] = PU.PaperOS(pk), bk
    except Exception as e:
        log(f"미국 모의투자 초기화 실패 → 미국 자동주문 비활성: {type(e).__name__} {str(e)[:100]}")
    return _PAPER["pos_us"], _PAPER["bk_us"]


def paper_pump_us() -> None:
    """미국 모의 포지션 청산 확인 — 루프 매 회차."""
    if not market_open("us"):                    # 장 밖에서는 지정가가 다음 날로 넘어가거나 거절된다
        return
    pos, bk = paper_ctx_us()
    if not pos:
        return
    import paper_us as PU
    api = kis_api()
    price_fn = (lambda ex, s: api.price_os(ex, s)) if api else (lambda ex, s: None)
    try:
        for m in PU.check_exits(pos, bk, price_fn, CFG, log):
            _tg_text("🤖 *미국 모의*\n" + m)
    except Exception as e:
        log(f"미국 모의 청산 처리 실패: {type(e).__name__} {str(e)[:150]}")
    PU.save_book(STATE_DIR, bk, log)


def paper_auto_us(buy: list[dict]) -> list[str]:
    pos, bk = paper_ctx_us()
    if not pos:
        return []
    import paper_us as PU
    # ETF·ETN 은 뺀다 (한국과 같음 — 신호 검증 대상은 개별 종목). 시총 목록에서 형태를 본다.
    keep = []
    for p in buy:
        try:
            mi = mcap_info("us", p["ticker"]) or {}
        except Exception:
            mi = {}
        if str(mi.get("type") or "stock") != "stock":
            continue
        keep.append(p)
    try:
        out = PU.auto_buy(pos, bk, keep, CFG, log)
    except Exception as e:
        log(f"미국 자동주문 실패: {type(e).__name__} {str(e)[:120]}")
        out = []
    PU.save_book(STATE_DIR, bk, log)
    return out


def paper_pump(market: str) -> None:
    """승인 버튼 수거 + 자동 청산. 루프 매 회차에 부른다.

    webhook 없이 getUpdates 로 돌기 때문에 서버를 따로 띄울 필요가 없다.
    대신 승인이 한 박자 늦는다 — 알림, 버튼, 다음 스캔."""
    if not paper_on(market):
        return
    if market == "us":
        paper_pump_us()
        return
    try:
        pk, bk = paper_ctx()
    except Exception as e:
        log(f"반자동 초기화 실패: {type(e).__name__} {str(e)[:100]}")
        return
    P = _paper_mod()
    if not pk or P is None:
        return
    api = kis_api()
    price_fn = (lambda c: api.price(c)) if api else (lambda c: None)
    # 보유일을 실제 거래일로 세기 위한 일봉. 포지션당 하루 한 번만 불린다
    # (paper 쪽에서 날짜별로 캐시하므로 매 회차 호출이 아니다).
    bars_fn = (lambda c: api.daily(c, 40)) if api else None
    tok, cid = env("TELEGRAM_TOKEN"), env("TELEGRAM_CHAT_ID")
    plog = paper_log(bk)
    try:
        P.collect(tok, bk, P.make_approver(pk, bk, price_fn, CFG, plog, bars_fn=bars_fn), plog)
        for m in P.check_exits(pk, bk, price_fn, CFG, plog, bars_fn=bars_fn):
            plog(m.replace("*", ""))
            if tok and cid:
                P.tg(tok, "sendMessage", chat_id=cid, text=F.md(m), parse_mode="HTML")
    except Exception as e:
        log(f"반자동 처리 실패: {type(e).__name__} {str(e)[:150]}")
    P.save_book(STATE_DIR, bk, log)


_KR_ETF = re.compile(r"^(KODEX|TIGER|ACE|RISE|KBSTAR|SOL|HANARO|KOSEF|ARIRANG|PLUS|KIWOOM|1Q|TIME|WON|BNK|ITF|"
                     r"TRUSTON|HK|KoAct|DAISHIN343|마이티|히어로즈|FOCUS|UNICORN|VITA|TREX|파워|에셋플러스|"
                     r"마이다스|KTOP|SMART|TRUE|QV|신한|미래에셋|삼성|N2|하나)\s|\bETN\b|\bETF\b|레버리지|인버스|선물",
                     re.I)


def paper_auto(P, pk, bk: dict, buy: list[dict], market: str) -> list[str]:
    """상승 급변 알림과 동시에 모의계좌로 바로 주문 (버튼 승인과 같은 검사를 그대로 거친다:
    보유 중·보유 상한·상한가·현금·체결 확인). 결과 문장 목록을 돌려준다."""
    api = kis_api()
    price_fn = (lambda c: api.price(c)) if api else (lambda c: None)
    bars_fn = (lambda c: api.daily(c, 40)) if api else None
    approve = P.make_approver(pk, bk, price_fn, CFG, paper_log(bk), bars_fn=bars_fn)
    buy = [p for p in buy if p["ticker"] not in (bk.get("positions") or {})]   # 재알림은 조용히 건너뜀
    # ETF·ETN 은 모의 자동주문에서 뺀다 (신호 검증 대상은 개별 종목, 10/30 ACE 아시아TOP50 주문이 체결 안 됨)
    buy = [p for p in buy if not _KR_ETF.search(str(p.get("name") or ""))]
    if not buy:
        return []
    ts = P.offer(bk, buy, market)
    out = []
    today = dt.datetime.now(KST).strftime("%Y%m%d")
    for p in buy:
        try:
            m = approve(f"b|{p['ticker']}|{ts}", "auto")
        except Exception as e:
            log(f"자동주문 실패: {type(e).__name__} {str(e)[:100]}")
            continue
        if m.startswith("⛔ 모의계좌 주문 불가 —"):      # 계좌 주문 불가 안내는 이미 한 번 나갔다
            log("자동주문 건너뜀(모의계좌 주문 불가)")
            continue
        # 현금 부족·보유 한도는 신호마다 같은 말이 반복된다 → 하루 한 번만 알리고 나머지는 로그로
        kind = "cash" if m.startswith("💸") else "cap" if m.startswith("동시 보유 한도") else ""
        if kind:
            note = bk.setdefault("_notes", {})
            if note.get(kind) == today:
                log("자동주문 건너뜀(" + ("현금 부족" if kind == "cash" else "보유 한도") + ")")
                continue
            note[kind] = today
            m += "\n(오늘은 같은 사유로 건너뛰는 주문을 더 알리지 않습니다)"
        out.append(m)
    return out


# ── 알림 ─────────────────────────────────────────────────────────────────
def send(picks: list[dict], attrib: dict, market: str, markup: str = ""):
    tok, cid = env("TELEGRAM_TOKEN"), env("TELEGRAM_CHAT_ID")
    txt = render(picks, attrib, market)
    if not (tok and cid):
        log("텔레그램 미설정 → 출력만"); print(F.plain(txt)); return
    chunks = F.chunks(txt, 3800) or [txt]
    for n, c in enumerate(chunks):
        # 키보드는 마지막 조각에만 붙인다. 조각마다 붙이면 같은 종목 버튼이
        # 여러 벌 생겨서 어느 것을 눌렀는지가 흐려진다.
        d = {"chat_id": cid, "text": c, "parse_mode": "HTML", "disable_web_page_preview": True}
        if markup and n == len(chunks) - 1:
            d["reply_markup"] = markup
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30, data=d)
            if not r.ok:
                log(f"알림 HTML 실패 → 평문: {r.text[:150]}")
                d.pop("parse_mode", None)
                d["text"] = F.plain(c)
                requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30, data=d)
        except Exception as e:
            log(f"텔레그램 전송 실패: {type(e).__name__}")


# ── 신호 품질 태그 (2026-10-21, 9/21~10/12 이력 분석에서 나온 특징) ───────────────
# 한국 상승: 중형주 · 거래량 3~30배 · 개장 30분 뒤 · 100일 고점 대비 -25% 이하 · 허가·승인류 원인 또는 원인 확실
#            → 맞는 개수를 별점으로. 이력상 이 조건들 쪽 5영업일 승률이 52~58% (반대쪽 27~34%).
# 미국 급락: 시총 $20억 이상 + 거래량 3배 미만 → '대형주 과매도' (이력상 반등 승률 59~65%).
# 미국 상승: 시총 $20억 미만 → '종가 추격 주의' (종가까지 오름폭을 지킨 소형 급등주를 종가에 사면 T+5 승률 18%).
_EVENT = re.compile(r"임상|허가|FDA|승인|신약|품목|CMS|EMA|식약처", re.I)


# ── 순도 (2026-12-03, 10/12~12/02 모의 자동매매 청산 369건 분석) ───────────────────
# '수익 청산'(익절 + 수익 난 시간청산) 비율이 높았던 조건 다섯 가지. 주차(시장 국면)를
# 통제한 로지스틱 회귀에서도 다섯 모두 5% 수준에서 유의했다.
#   σ 4.5%↑ : +15% 익절이 저변동 종목에겐 5σ 라 사실상 안 닿는다 (σ3%↓ 수익청산 11%)
#   12~14시  : 12·13시 신호 수익청산 52~54% vs 9~10시 28~31%, 14시 이후 17%
#   시총 5천억~3조 : 44~46% (그 밖 29~32%)
#   원인 '확실' 아님 : 공시·실적처럼 이미 다 알려진 급등은 20% — 알림 시점이 끝물
#   100일 고점 바로 아래(-5~0%) 아님 : 매물대 — 10%
# 다섯 다 맞은 23건은 수익청산 70%, 건당 +6.6% (표본이 작고 같은 데이터에서 찾은 조건 → 전진 검증 중).
PUR_SD, PUR_MC = 0.045, (5e11, 3e12)


def purity(r: dict, a: dict, mc: float | None) -> dict:
    now = dt.datetime.now(KST)
    hm = now.hour * 60 + now.minute
    sd = r.get("sd_daily")
    sd = float(sd) if sd is not None and sd == sd else None
    px, hi = float(r.get("last") or 0.0), r.get("hi_long")
    hd = (px / float(hi) - 1) if (px and hi) else None
    conf = str(a.get("confidence") or "").lower()
    conds = [("σ4.5%↑", sd is not None and sd >= PUR_SD),
             ("12~14시", 12 * 60 <= hm < 14 * 60),
             ("시총 5천억~3조", bool(mc) and PUR_MC[0] <= mc <= PUR_MC[1]),
             ("원인 덜 알려짐", conf != "high"),
             ("고점 직하 아님", hd is None or not (-0.05 < hd <= 0))]
    warn = []
    if hm >= 14 * 60:
        warn.append("14시 이후 진입")
    if conf == "high":
        warn.append("원인이 이미 다 알려짐")
    if hd is not None and -0.05 < hd <= 0:
        warn.append("100일 고점 바로 아래")
    if mc and mc > PUR_MC[1]:
        warn.append("대형주 — +15% 어려움")
    if sd is not None and sd < 0.03:
        warn.append("저변동 — +15% 어려움")
    return {"pur": sum(1 for _, ok in conds if ok),
            "pur_hit": [n for n, ok in conds if ok],
            "pur_miss": [n for n, ok in conds if not ok],
            "pur_warn": warn, "hi_dist": round(hd * 100, 2) if hd is not None else None}


def regime_note(market: str) -> dict | None:
    """최근 5영업일(7일) 모의매매 청산의 수익청산 비율. 국면 참고용 — 10~12월 표본에서는
    이 값(후행)이 다음 신호 성과를 예측하지 못했다. 그래서 판정에는 넣지 않고 보여 주기·기록만 한다."""
    if market != "kr":
        return None
    try:
        bk = json.load(open(os.path.join(STATE_DIR, "paper_book.json"), encoding="utf-8"))
    except Exception:
        return None
    cut = time.time() - 7 * 86400
    cl = [c for c in (bk.get("closed") or []) if float(c.get("exit_ts") or 0) >= cut
          and c.get("exit_reason") in ("익절", "손절", "시간청산")]
    if len(cl) < 5:
        return {"n": len(cl)}
    w = sum(1 for c in cl if float(c.get("ret_net_pct") or 0) > 0)
    return {"n": len(cl), "wr": round(w / len(cl), 3),
            "net": round(sum(float(c.get("ret_net_pct") or 0) for c in cl) / len(cl), 2)}


def quality(r: dict, a: dict, market: str) -> dict:
    out: dict = {}
    pct = float(r.get("pct") or 0)
    mi = mcap_info(market, r["ticker"]) if market in ("kr", "us") else None
    mc = (mi or {}).get("mcap")
    if mc:
        out["mcap"] = mc
    if (mi or {}).get("ex"):
        out["ex"] = mi["ex"]
    vr = r.get("vol_ratio")
    vr = float(vr) if vr is not None and vr == vr else None
    if market == "kr" and pct > 0:
        mins = elapsed_frac(market) * SESSION_OF.get(market, 390)
        pc, hi = prev_close_of(r), r.get("hi_long")
        dd = (pc / hi - 1) if pc and hi else None
        cause = str(a.get("cause") or "")
        conds = [("중형주", bool(mc) and 1e11 <= mc <= 1e12),
                 ("거래량 3~30배", vr is not None and 3 <= vr <= 30),
                 ("개장 30분 뒤", mins >= 30),
                 ("고점 대비 -25%↓", dd is not None and dd <= -0.25),
                 ("허가·승인/원인 확실", bool(_EVENT.search(cause)) or str(a.get("confidence")) == "high")]
        out["q"] = sum(1 for _, ok in conds if ok)
        out["q_hit"] = [n for n, ok in conds if ok]
        out.update(purity(r, a, mc))
    if market == "us" and pct < 0 and mc and mc >= 2e9 and (vr is None or vr < 3):
        out["lc_oversold"] = True
    if market == "us" and pct > 0 and (not mc or mc < 2e9) and not r.get("core"):
        out["chase_warn"] = True
    return out


def render(picks: list[dict], attrib: dict, market: str) -> str:
    """급변동 알림 (텔레그램 HTML). 종목마다 한 덩어리 — 1줄 이름·등락(굵게), 2줄 근거 수치(기울임),
    그 아래 순도·경고·KIND, '원인'·'배경' 줄, 회사 설명은 인용 블록. 종목 사이 구분선 (2026-12-29)."""
    now = dt.datetime.now(KST if market == "kr" else ET)
    tz = "KST" if market == "kr" else "ET"
    mark = {"high": "●●●", "medium": "●●○", "low": "●○○"}
    head = {"us": "US", "kr": "KR", "fut": "해외선물"}.get(market, market.upper())
    top_lines = [F.title("⚡", f"{head} 급변동", f"{now:%m-%d %H:%M} {tz} · 자동 생성·미검증")]
    try:
        il = index_line(market)
    except Exception:
        il = ""
    if il:
        top_lines.append(F.esc(il))
    top = [r for r in picks if (r.get("pur") or 0) >= 5]
    if top:
        top_lines.append("💎 " + str(F.b("순도 높은 신호: " + ", ".join(r.get("name") or r["ticker"] for r in top))))
    rg = _REGIME.get(market)
    if rg and rg.get("wr") is not None:
        tone = "순풍" if rg["wr"] >= 0.4 else ("역풍" if rg["wr"] <= 0.2 else "보통")
        top_lines.append(f"🌡 최근 5영업일 모의 수익청산 {F.b(format(rg['wr'], '.0%'))} "
                         f"({rg['n']}건, 건당 {rg['net']:+.1f}%) · {F.b(tone)} {F.i('(참고)')}")
    blocks = ["\n".join(map(str, top_lines))]
    # 순도 높은 것부터 보이게 (순서만 바꾼다 — 주문·기록은 원래 순서 그대로)
    picks = sorted(picks, key=lambda r: -(r.get("pur") or 0)) if any(r.get("pur") is not None for r in picks) else picks
    for r in picks:
        a = attrib.get(r["ticker"], {})
        nm = r.get("name") or r["ticker"]
        star = "⭐ " if r.get("core") else ""
        pc = float(r.get("pct") or 0)
        conf = mark.get(str(a.get("confidence", "")).lower(), "")
        L = [f"{F.DIV}",
             f"{star}{F.b(nm)}" + (f" {F.code(r['ticker'])}" if nm != r["ticker"] else "")
             + f"  {F.updown(pc)}{F.b(f'{pc:+.1f}%')}" + (f"  {conf}" if conf else "")]
        bits = [f"{r.get('z', 0):+.1f}σ"]
        if r.get("burst") is not None:
            bits.append(f"{r.get('burst_min') or CFG['BURST_MIN']:.0f}분 {r['burst'] * 100:+.1f}%")
        vr = r.get("vol_ratio")
        if vr is not None and vr == vr and vr:
            bits.append(f"거래량 {vr:.1f}x")
        if r.get("trigger"):
            bits.append(str(r["trigger"]))
        L.append(str(F.i(" · ".join(bits))))
        if r.get("pur") is not None:
            n = int(r["pur"])
            if n >= 5:
                L.append(f"💎 {F.bu('순도 높음 5/5')} {F.i('이력상 D+1~2 안에 승부가 나는 유형')}")
            else:
                L.append(f"{'🔷' if n == 4 else '▫️'} 순도 {n}/5"
                         + (f" {F.i('빠진 조건: ' + ' · '.join(r.get('pur_miss') or []))}" if r.get("pur_miss") else ""))
            if r.get("pur_warn"):
                L.append(f"⚠️ {F.u('끝물 위험')}: {F.esc(' · '.join(r['pur_warn']))}")
        elif r.get("q") is not None:
            L.append(f"품질 {'★' * r['q']}{'☆' * (5 - r['q'])}"
                     + (f" {F.i(' · '.join(r.get('q_hit') or []))}" if r.get("q_hit") else ""))
        if r.get("lc_oversold"):
            L.append(f"🟢 {F.b('대형주 과매도')} {F.i('이력상 5일 반등 우세 (거래량 적은 일회성 급락)')}")
        if r.get("chase_warn"):
            L.append(f"⚠️ {F.u('소형 급등')} {F.i('종가까지 버텨도 종가 추격은 이력상 불리')}")
        if market == "kr":
            try:
                kn = kind_note(r["ticker"])
            except Exception:
                kn = ""
            if kn:
                L.append(f"🚨 {F.b('KIND')} {F.esc(kn)}")
        if r.get("prev_alert_pct") is not None:
            L.append(f"🔁 오늘 {r.get('alert_n') or 2}번째 {F.i('직전 알림')} "
                     f"{float(r['prev_alert_pct']):+.1f}% → 지금 {F.b(f'{pc:+.1f}%')}")
        L.append(f"📰 {F.b('원인')} {F.esc(a.get('cause') or '원인 미조회')}")
        if a.get("background"):
            L.append(f"🧭 {F.b('배경')} {F.i('(최근 3일 정책·테마, 추정)')} {F.esc(a['background'])}")
        # 회사 설명 + 상장 시장·시총 — 인용 블록으로 본문과 구분
        try:
            mct = mcap_label(r, market) if market in ("kr", "us") else ""
        except Exception:
            mct = ""
        ctx = " ".join(x for x in (a.get("context") or "", f"({mct})" if mct else "") if x)
        if ctx:
            L.append(str(F.quote(F.esc(ctx))))
        links = [F.link(f"기사{k + 1}", s_["url"]) for k, s_ in enumerate((a.get("sources") or [])[:2]) if s_.get("url")]
        if links:
            L.append("🔗 " + " · ".join(map(str, links)))
        blocks.append("\n".join(map(str, L)))
    return "\n\n".join(blocks)


# ── KIND 시장경보 (종목 줄에 🚨) ─────────────────────────────────────────
# 2026-12-21: 쏠림 뒤 꺾이는 데 거래소 시장경보(투자주의→경고 지정예고→지정→위험·정지)가 큰 변수라,
# kind-alerts.yml 이 쌓아 둔 kind_state/kind_status.json(최근 30일)을 보고 해당 종목에 한 줄 붙인다.
# 장중 잡 시작 때 캐시(kind-*)로 복원한다 — 시장경보는 전날 20:00 에 다음 날 적용분이 올라오므로 그걸로 충분하다.
KIND_DIR = os.environ.get("KIND_DIR", "kind_state")
KIND_SHORT = {"risk_pre": "위험 지정예고", "risk": "투자위험", "risk_off": "위험 해제", "halt_pre": "매매정지 예고",
              "halt": "매매정지", "warn": "투자경고 지정", "warn_pre": "경고 지정예고", "warn_re": "경고 해제·재지정예고",
              "warn_off": "경고 해제", "hot": "단기과열", "caution": "투자주의", "other": "시장조치"}
_KIND: dict | None = None


def kind_note(code: str, days: int = 14) -> str:
    """'경고 지정예고 12/18 · 투자주의 12/17' — 최근 days 일, 최신 3건."""
    global _KIND
    if _KIND is None:
        try:
            _KIND = json.load(open(os.path.join(KIND_DIR, "kind_status.json")))
        except Exception:
            _KIND = {}
    evs = _KIND.get(str(code).zfill(6)) or []
    cut = f"{dt.datetime.now(KST).date() - dt.timedelta(days=days)}"
    evs = sorted((e for e in evs if str(e.get("d", "")) >= cut), key=lambda e: e["d"], reverse=True)
    out, seen = [], set()
    for e in evs:
        if e["k"] in seen:
            continue
        seen.add(e["k"])
        note = ""
        if e.get("rel"):                    # 투자경고·위험 지정: 가장 빠른 해제일 (kind_alerts.release_info)
            today = dt.datetime.now(KST).date().isoformat()
            note = f"(해제 빠르면 {e['rel'][5:].replace('-', '/')})" if e["rel"] > today else "(해제 심사 중)"
        out.append(f"{KIND_SHORT.get(e['k'], e['k'])} {e['d'][5:].replace('-', '/')}{note}")
        if len(out) >= 3:
            break
    return " · ".join(out)


# ── 시장 지수 (알림 머리에 한 줄) ─────────────────────────────────────────
# 2026-12-18: 종목 급등락이 시장 전체 흐름인지 종목 고유인지 바로 보이게 지수를 같이 보낸다.
#   한국: KIS 업종 현재가 (실시간) — 코스피 0001 · 코스닥 1001
#   미국·해외선물: 야후 차트 API (지수는 실시간에 가깝다). 실패하면 KIS 해외 시세로 ETF(QQQ·SPY·IWM)를 대신 보여 준다.
IDX_KR = [("0001", "코스피"), ("1001", "코스닥")]
IDX_US = [("^IXIC", "나스닥", "QQQ", "NAS"), ("^GSPC", "S&P500", "SPY", "AMS"), ("^RUT", "러셀2000", "IWM", "AMS")]
_INDEX: dict = {}           # market → (시각, 문자열)


def _yahoo_last(sym: str) -> tuple[float, float] | None:
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(sym)}",
                         params={"interval": "1m", "range": "1d"}, timeout=8,
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131 Safari/537.36"})
        m = ((r.json().get("chart") or {}).get("result") or [{}])[0].get("meta") or {}
        last, prev = m.get("regularMarketPrice"), m.get("chartPreviousClose") or m.get("previousClose")
        if last and prev:
            return float(last), (float(last) / float(prev) - 1) * 100
    except Exception:
        pass
    return None


def _pc(x: float) -> str:
    return f"{0.0 if abs(x) < 0.05 else x:+.1f}%"


def index_line(market: str) -> str:
    """'📊 코스피 5,242.1 (+0.8%) · 코스닥 1,034.5 (-0.3%)' — 60초 안에 다시 부르면 저장해 둔 값."""
    hit = _INDEX.get(market)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    parts, src = [], []
    if market == "kr":
        api = kis_api()
        for code, nm in IDX_KR:
            q = api.index_kr(code) if api else None
            if q:
                parts.append(f"{nm} {q['last']:,.1f} ({_pc(q['chg_pct'])})"); src.append("KIS")
            else:
                y = _yahoo_last({"0001": "^KS11", "1001": "^KQ11"}[code])
                if y:
                    parts.append(f"{nm} {y[0]:,.1f} ({_pc(y[1])})"); src.append("야후")
                else:
                    src.append("실패")
    else:
        api = None
        for sym, nm, etf, ex in IDX_US:
            y = _yahoo_last(sym)
            if y:
                parts.append(f"{nm} {y[0]:,.0f} ({_pc(y[1])})"); src.append("야후")
                continue
            api = api or kis_api()
            q = api.price_os(ex, etf) if api else None
            if q and q.get("prev_close"):
                parts.append(f"{nm}({etf}) {_pc((q['last'] / q['prev_close'] - 1) * 100)}"); src.append("ETF")
            else:
                src.append("실패")
    line = ("📊 " + " · ".join(parts)) if parts else ""
    # 출처가 바뀔 때만 한 줄 (지수 값은 공개 시세라 가릴 것이 없지만 로그는 짧게)
    sig = "/".join(src)
    if _INDEX.get(market + ":src") != sig:
        _INDEX[market + ":src"] = sig
        log(f"지수 줄 출처: {sig}")
    _INDEX[market] = (time.time(), line)
    return line


# ── 실행 ─────────────────────────────────────────────────────────────────
_BUDGET_SEEN: dict = {}
_REGIME: dict = {}


def mark_sent(st: dict, picks: list[dict], now: float | None = None, attrib: dict | None = None) -> None:
    """보낸 알림을 상태에 남긴다. 쿨다운·일일예산과 함께, 재알림 판정에 쓸
    '오늘 몇 번, 마지막에 몇 % 에서 알렸나' 를 기록한다."""
    now = now or time.time()
    seen = st.setdefault("seen", {})
    for p in picks:
        st["sent"][p["ticker"]] = now
        st.setdefault("log", []).append(now)
        s = seen.get(p["ticker"]) or {}
        a = (attrib or {}).get(p["ticker"]) or s.get("attrib")
        seen[p["ticker"]] = {"n": int(s.get("n") or 0) + 1,
                             "pct": _num(p.get("pct")), "t": now}
        if a and a.get("cause"):
            # 같은 날 재알림 때 원인을 다시 찾지 않도록 남겨 둔다 (Claude 호출 절약)
            seen[p["ticker"]]["attrib"] = {k: a.get(k) for k in ("ticker", "cause", "context",
                                                                   "confidence", "sources", "background")}


def scan_once(market: str, st: dict, universe: str,
              ignore_hourly: bool = False) -> tuple[int, int]:
    """한 번 스캔하고 알릴 것이 있으면 보낸다. (보낸 건수, 스캔한 종목수)."""
    rows = {"us": scan_us, "kr": scan_kr, "fut": scan_fut}[market](universe)
    save_hist(market)
    if not rows:
        return 0, 0
    lim = budget_left(st, ignore_hourly)
    if lim <= 0:
        used = len(st.get("log", []))
        # 60초 루프에서 매 회차 같은 줄을 찍으면 로그가 이것만으로 채워져
        # 정작 봐야 할 오류가 묻힌다. 사용량이 바뀔 때만 한 번 알린다.
        if _BUDGET_SEEN.get("used") != used:
            _BUDGET_SEEN["used"] = used
            log(f"알림 예산 소진 (시간당 {CFG['MAX_PER_HOUR']} / 일 "
                f"{CFG['MAX_PER_DAY']}, 오늘 {used}건 사용) → 상한이 풀릴 때까지 대기. "
                "수동 테스트는 --force 로 시간당 상한을 건너뜁니다")
        return 0, len(rows)
    _BUDGET_SEEN.pop("used", None)
    picks = pick(rows, st, lim, market)
    if not picks:
        return 0, len(rows)
    detail = "" if CFG["QUIET_LOG"] else ": " + ", ".join(
        f"{p['ticker']}({p['pct']:+.1f}%,{p.get('trigger','')})" for p in picks)
    log(f"스냅샷 {len(rows)}종목 → 알림 {len(picks)}{detail}")
    # 오늘 이미 알린 종목은 그때 찾은 원인을 다시 쓴다 (같은 날 재알림에 Claude 를 또 부르지 않음)
    seen = st.get("seen", {})
    reuse = {p["ticker"]: seen[p["ticker"]]["attrib"] for p in picks
             if (seen.get(p["ticker"]) or {}).get("attrib")}
    attrib = attribute([p for p in picks if p["ticker"] not in reuse], market)
    if market == "kr":
        for t, a in reuse.items():           # 첫 알림 때 회사 설명을 못 붙였으면 재알림 때 다시 시도
            if not a.get("context"):
                try:
                    import naver_ref as NR
                    pf = NR.kr_profile(t)
                    if pf.get("summary") or pf.get("wics"):
                        a["context"] = " · ".join(x for x in (f"[{pf['wics']}]" if pf.get("wics") else "",
                                                               pf.get("summary") or "") if x)
                except Exception:
                    pass
    attrib.update(reuse)
    if reuse:
        log(f"귀인 재사용 {len(reuse)}건 (같은 날 재알림)")
    try:
        _REGIME[market] = regime_note(market)
    except Exception:
        _REGIME[market] = None
    for p in picks:
        try:
            p.update(quality(p, attrib.get(p["ticker"], {}), market))
        except Exception as e:
            log(f"품질 태그 실패 {p.get('ticker')}: {type(e).__name__}")
    log_signals(picks, attrib, market)
    # 버튼을 붙이다 실패하더라도 알림 자체는 반드시 나가야 한다.
    # 반자동은 부가 기능이고, 급변을 알려 주는 것이 이 시스템의 본래 일이다.
    markup, auto_msgs = "", []
    if paper_on(market) and market == "us":
        try:
            buy = [p for p in picks if float(p.get("pct") or 0) > 0]
            if buy:
                auto_msgs = paper_auto_us(buy)
        except Exception as e:
            log(f"미국 자동주문 처리 실패(알림은 그대로 발송): {type(e).__name__} {str(e)[:100]}")
    elif paper_on(market):
        try:
            pk, bk = paper_ctx()
            P = _paper_mod()
            if pk and P is not None:
                # 매수 버튼은 상승 급변에만 (2026-10-20). 급락 '반등 매수' 는 이력상
                # 한국 T+5 평균 −8.5% 로 성과가 나빴고, 검증 대상도 상승 추종으로 좁힌다.
                buy = [p for p in picks if float(p.get("pct") or 0) > 0] if CFG["PAPER_UP_ONLY"] else picks
                if buy and CFG["PAPER_AUTO"]:
                    auto_msgs = paper_auto(P, pk, bk, buy, market)
                elif buy:
                    markup = P.keyboard(buy, P.offer(bk, buy, market))
                P.save_book(STATE_DIR, bk, log)
        except Exception as e:
            log(f"승인 버튼 생성 실패(알림은 그대로 발송): "
                f"{type(e).__name__} {str(e)[:100]}")
            markup = ""
    send(picks, attrib, market, markup)
    if auto_msgs:
        tok, cid = env("TELEGRAM_TOKEN"), env("TELEGRAM_CHAT_ID")
        if tok and cid:
            txt = (str(F.title("🤖", "미국 모의 자동주문" if market == "us" else "모의 자동주문"))
                   + "\n\n" + "\n\n".join(str(F.md(m)) for m in auto_msgs))
            F.send(tok, cid, txt, log=log)
    mark_sent(st, picks, attrib=attrib)
    save_state(market, st)
    return len(picks), len(rows)


def deadline_of(market: str, hhmm: str, roll: bool = False) -> dt.datetime:
    """시장 현지시각의 HH:MM.

    roll=True 면 그 시각이 이미 12시간 넘게 지났을 때 다음 날로 넘긴다. 해외선물은
    23:00 ET 에 시작해 다음 날 02:35 ET 까지 도는 구간이 있는데, 그대로 '오늘 02:35'
    로 읽으면 20시간 전이 되어 루프가 즉시 끝나 버리기 때문이다.
    --skip-if-before/after 가드는 roll 을 쓰지 않는다. 가드는 '오늘 이 시각을
    지났는가' 를 묻는 것이라, 다음 날로 밀면 판정이 뒤집힌다."""
    tz = KST if market == "kr" else ET
    now = dt.datetime.now(tz)
    h, m = (int(x) for x in hhmm.split(":"))
    d = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if roll and (now - d).total_seconds() > 12 * 3600:
        d += dt.timedelta(days=1)
    return d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=list(MARKETS), required=True)
    ap.add_argument("--force", action="store_true", help="장 시간 검사 건너뛰기 (테스트용)")
    ap.add_argument("--loop-until", help="HH:MM (시장 현지시각) 까지 반복 스캔")
    ap.add_argument("--interval", type=int, default=60, help="루프 간격(초)")
    ap.add_argument("--universe", choices=["focus", "full"], default="focus",
                    help="full 은 순위·추적 범위를 2배로 넓힌다 (단발 스캔용)")
    ap.add_argument("--skip-if-after", metavar="HH:MM",
                    help="시장 현지시각이 이 시각을 지났으면 즉시 종료 (서머타임 중복 크론 방어)")
    ap.add_argument("--skip-if-before", metavar="HH:MM",
                    help="시장 현지시각이 이 시각 전이면 즉시 종료 (앞 구간 잡과 겹치지 않게)")
    ap.add_argument("--once-per-day", nargs="?", const="", default=None, metavar="KEY",
                    help="이 시장의 루프가 오늘(시장 날짜) 이미 돌았으면 즉시 종료. 크론이 늦게 "
                         "떠도 루프를 살리고, 중복·예비 크론은 이걸로 자른다. KEY 를 주면 구간별로 "
                         "따로 센다 (한국 오전 am · 오후 pm)")
    ap.add_argument("--wait-open", type=int, default=0, metavar="MIN",
                    help="장 시작 전이면 최대 MIN 분까지 개장을 기다렸다가 시작. 크론을 정각 "
                         "(가장 붐비는 때)보다 일찍 걸어 두기 위한 것")
    ap.add_argument("--max-minutes", type=int, default=340,
                    help="잡 최대 수명(분). GitHub Actions 6시간 한도 방어")
    ap.add_argument("--paper-probe", action="store_true",
                    help="모의투자 연결만 확인하고 종료 (주문 없음)")
    a = ap.parse_args()

    if a.paper_probe:
        paper_probe(); return

    tz = KST if a.market == "kr" else ET
    now = dt.datetime.now(tz)
    if a.skip_if_after and now > deadline_of(a.market, a.skip_if_after):
        log(f"{a.market.upper()} {now:%H:%M} — {a.skip_if_after} 이후 시작이라 건너뜀 "
            "(다른 크론이 담당하는 구간)"); return
    if a.skip_if_before and now < deadline_of(a.market, a.skip_if_before):
        log(f"{a.market.upper()} {now:%H:%M} — {a.skip_if_before} 이전이라 건너뜀 "
            "(아직 앞 구간 잡이 담당)"); return
    # 오늘 이 구간 루프가 이미 돌았는지는 개장 대기·휴장 확인(최대 15분)보다 먼저 본다.
    # 상태는 앞 잡이 '성공'으로 끝나야 캐시에 저장되므로, 앞 잡이 죽었으면 표시가
    # 없어 이 잡이 이어받는다 (재시도). 정상 종료였으면 여기서 몇 초 만에 끝난다.
    once_key = None
    if a.once_per_day is not None and a.loop_until and not a.force:
        once_key = "loop_ran" + (f"_{a.once_per_day}" if a.once_per_day else "")
        ran = load_state(a.market).get(once_key)
        if ran:
            log(f"{a.market.upper()} {now:%H:%M} — 오늘 이 구간 루프는 이미 돌았습니다 "
                f"({ran}) → 종료"); return
    if a.wait_open and not a.force and not market_open(a.market):
        # 시총 목록(하루 1회, 약 1분)을 개장 대기 시간에 미리 받아 첫 스캔이 늦지 않게
        if a.market == "kr" and CFG["MIN_MCAP_KRW"] or a.market == "us" and (
                CFG["US_COMMON_ONLY"] or CFG["MIN_MCAP_USD"]):
            mcap_info(a.market, "")
        limit = now + dt.timedelta(minutes=a.wait_open)
        log(f"{a.market.upper()} {now:%H:%M} — 장 시작 전, 최대 {a.wait_open}분 개장 대기")
        while not market_open(a.market) and dt.datetime.now(tz) < limit:
            time.sleep(15)
        now = dt.datetime.now(tz)
    if not a.force and not market_open(a.market):
        log(f"{a.market.upper()} 장 시간 아님 ({now:%H:%M}) → 종료"); return
    # 평일이어도 공휴일이면 KIS 가 전 거래일 스냅샷을 준다 → 그걸로 알리면 안 된다.
    # 개장 직후엔 오늘 봉·첫 체결이 늦을 수 있어 넉넉히(15분) 기다리지만, 장이 선 지
    # 30분이 넘었으면 3분이면 충분하다 — 미국 오후 단발 잡은 제한시간이 15분이라
    # 15분을 기다리면 휴장일마다 잡이 강제 종료된다.
    since_open = elapsed_frac(a.market) * SESSION_OF.get(a.market, 390)
    grace = 15 if since_open < 30 else 3
    if not a.force and a.market in ("kr", "us") and not wait_until_traded(kis_api(), a.market, grace):
        if a.loop_until and not getattr(kis_api(), "last_ok", 1.0):
            # 휴장이 아니라 KIS 가 아예 응답하지 않은 것 (러너 IP 차단) → 새 러너로
            st0 = load_state(a.market)
            if handoff(a.market, a, st0, once_key, grace):
                save_state(a.market, st0)
                return
        log(f"{a.market.upper()} 오늘({now:%m-%d})은 휴장으로 보입니다 — 대표 종목에 오늘 봉이 "
            "없습니다. 전 거래일 스냅샷으로 알리지 않도록 종료합니다"); return

    st = load_state(a.market)
    load_hist(a.market)
    if a.market in ("kr", "us"):
        try: index_line(a.market)        # 첫 회차에 지수 조회 경로를 확인해 로그에 남긴다
        except Exception as e: log(f"지수 줄 확인 실패: {type(e).__name__}")
    if not a.loop_until:
        sent, nrows = scan_once(a.market, st, a.universe, ignore_hourly=a.force)
        paper_pump(a.market)
        save_state(a.market, st)
        log(f"완료 — {nrows}종목 스캔, 알림 {sent}건"); return

    end = min(deadline_of(a.market, a.loop_until, roll=True),
              now + dt.timedelta(minutes=a.max_minutes))
    log(f"{a.market.upper()} 루프 시작 — {a.interval}초 간격, {end:%H:%M} 까지 "
        f"(범위 {a.universe})")
    if once_key:
        st[once_key] = f"{now:%H:%M} 시작"
        save_state(a.market, st)
    n, sent, fail, nrows = 0, 0, 0, 0
    loop_t0 = time.time()
    while dt.datetime.now(tz) < end:
        t0 = time.time()
        n += 1
        try:
            s1, nrows = scan_once(a.market, st, a.universe, ignore_hourly=a.force)
            sent += s1
            fail = 0
        except KeyboardInterrupt:
            break
        except Exception as e:
            fail += 1
            log(f"스캔 실패({fail}): {type(e).__name__} {str(e)[:150]}")
            if fail >= 5:
                log("연속 실패 5회 → 간격을 2배로 늘려 진정시킨다")
                time.sleep(a.interval)
                fail = 0
        # 스캔이 실패해도 승인 수거와 청산은 돌아야 한다. 보유 중인 포지션이
        # 스캔 오류 때문에 손절선을 넘겨 방치되는 것이 훨씬 나쁘다.
        paper_pump(a.market)
        took = time.time() - t0
        if took > a.interval and n % 20 == 1:
            log(f"주의: 스캔 1회에 {took:.0f}초 — 간격({a.interval}초)을 넘습니다. "
                "관심종목이나 TRACK_MAX 를 줄이거나 WORKERS 를 늘리세요")
        if n % 20 == 1:                     # 살아있음 표시 (1분 루프에서 매회 찍으면 로그가 넘친다)
            log(f"…{n}회차 {dt.datetime.now(tz):%H:%M} — {nrows}종목 관측, 누적 알림 {sent}건 "
                f"(스캔 {took:.0f}초)")
        if not a.force and not market_open(a.market):
            log("장 종료 감지 → 루프 종료"); break
        # 러너의 IP 가 KIS 에 막히면 이 잡은 끝까지 아무것도 못 한다 → 10분 무응답이면 새 러너로
        try:
            idle = (time.time() - max(getattr(kis_api(), "last_ok", 0.0), loop_t0)) / 60
        except Exception:
            idle = 0
        if idle >= 10 and handoff(a.market, a, st, once_key, idle):
            break
        time.sleep(max(2.0, a.interval - (time.time() - t0)))
    save_state(a.market, st)
    tail = ""
    if paper_on(a.market):
        _, bk = paper_ctx_us() if a.market == "us" else paper_ctx()
        if bk is not None:
            tail = f", 보유 {len(bk.get('positions') or {})}종목"
    log(f"루프 종료 — {n}회 스캔, 알림 {sent}건{tail}")


def handoff(market: str, a, st: dict, once_key: str | None, mins: float) -> bool:
    """이 러너에서 KIS 가 계속 응답하지 않으면 같은 워크플로를 새로 걸고 이 잡은 정상 종료한다.

    2026-12-29 오후·12-30 오전: 러너 하나가 시작부터(또는 도중에) KIS 에 ConnectTimeout 만 받아
    한나절 동안 알림 0건·시간청산 주문 실패가 났다. 같은 시각 다른 러너(새 IP)는 정상 연결 —
    러너의 나가는 IP 가 KIS 에 막힌 것으로 본다. 새 잡은 다른 러너에 뜬다.
    · 상태는 이 잡이 '성공'으로 끝나야 캐시에 저장되므로 예외가 아니라 정상 종료로 넘긴다.
    · 오늘 이 구간을 돌았다는 표시(once_key)는 지워야 새 잡이 '이미 돌았음' 으로 끝나지 않는다.
    · 같은 구간에서 8번까지 (HANDOFF_N — 워크플로 시작 단계의 'KIS 접속 확인' 교체와 같은 카운터).
      12/30: 막힌 IP 비율이 높아(연속 2~3대) 3번으로는 모자랐다."""
    wf, tok, repo = env("HANDOFF_WORKFLOW"), env("GITHUB_TOKEN"), env("GITHUB_REPOSITORY")
    k = int(env("HANDOFF_N", "0") or 0)
    if not (wf and tok and repo):
        return False
    if k >= 8:
        log(f"KIS {mins:.0f}분째 응답 없음 — 러너 교체를 이미 {k}번 해서 더 하지 않습니다")
        return False
    try:
        r = requests.post(f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/dispatches", timeout=20,
                          headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"},
                          json={"ref": env("GITHUB_REF_NAME", "main"),
                                "inputs": {"loop_until": a.loop_until, "handoff": str(k + 1)}})
    except Exception as e:
        log(f"러너 교체 요청 실패: {type(e).__name__}")
        return False
    if r.status_code not in (200, 204):
        log(f"러너 교체 요청 거절 HTTP {r.status_code}: {r.text[:150]}")
        return False
    if once_key:
        st.pop(once_key, None)
    log(f"KIS {mins:.0f}분째 응답 없음 → 새 러너로 교체 ({k + 1}/8) — 이 잡은 상태를 저장하고 끝냅니다")
    _tg_text(f"⚠️ *{market.upper()} 장중 모니터 러너 교체* ({k + 1}/8)\n"
             f"_이 러너에서 KIS 가 {mins:.0f}분째 응답하지 않아 새 러너로 옮깁니다. 몇 분 뒤 이어서 감시합니다._")
    return True


def paper_probe() -> None:
    """모의투자 연결 점검. 토큰·계좌·잔고까지만 확인하고 주문은 내지 않는다.
    첫 설정에서 무엇이 틀렸는지를 한 번에 보려는 용도다."""
    P = _paper_mod()
    if P is None:
        log("paper.py 가 저장소에 없습니다 — 파일을 올렸는지 확인하세요"); return
    key, sec = env("KIS_PAPER_APP_KEY"), env("KIS_PAPER_APP_SECRET")
    acct = env("KIS_PAPER_ACCOUNT")
    if not (key and sec and acct):
        miss = [k for k, v in (("KIS_PAPER_APP_KEY", key), ("KIS_PAPER_APP_SECRET", sec),
                               ("KIS_PAPER_ACCOUNT", acct)) if not v]
        log(f"모의투자 설정 없음 — 비어 있는 시크릿: {', '.join(miss)}"); return
    pk = P.PaperKIS(key, sec, acct, state_dir=STATE_DIR, log=log)
    # 마스킹하되 자릿수는 그대로 보여 준다. 별표를 고정 개수로 찍으면 자릿수가
    # 틀려도 정상처럼 보여서, 정작 원인인 오타를 못 찾는다.
    log(f"모의계좌 {pk.cano[:4]}{'*' * max(0, pk.acc_len - 4)} "
        f"({pk.acc_len}자리) / 상품코드 {pk.prod}")
    if getattr(pk, "padded", False):
        log(f"  {pk.acc_len}자리로 들어와 앞에 0 을 채워 {pk.cano} 로 시도합니다 "
            "(화면에서 선행 0 이 빠졌을 수 있습니다)")
    bad = pk.acct_problem()
    if bad:
        log(f"계좌번호 형식 오류 — {bad}")
        log("  KIS_PAPER_ACCOUNT 시크릿을 다시 확인하세요. 하이픈은 넣으셔도 됩니다.")
        return
    if not pk.token():
        log("토큰 발급 실패 → 위 오류 메시지를 확인하세요"); return
    log("토큰 발급 성공")
    okb, lines = pk.diagnose()
    for l in lines:
        log(l)
    if not okb:
        # 다른 엔드포인트로 같은 계좌를 물어본다. 둘 다 막히면 계좌가 이 앱키에
        # 안 붙어 있다는 뜻이고, 한쪽만 되면 잔고조회 파라미터 문제다.
        okc, info = pk.can_buy()
        log(f"교차확인 — 매수가능조회: {'성공' if okc else '실패'} {info}")
        if okc:
            log("  계좌는 살아 있습니다. 잔고조회 파라미터만 문제이니 알려 주세요.")
            return
        log("  매수가능조회도 같은 이유로 막힙니다 → 계좌가 이 앱키에 연결돼 있지 않습니다.")
        log("잔고조회가 어느 조합으로도 안 됩니다. 가능성이 높은 순서로:")
        log("  1) 앱키와 계좌가 다른 세트 — 국내 앱키에 해외 모의계좌를 넣으면")
        log("     토큰은 발급되는데 잔고조회만 거부됩니다 (OPSQ2000 이 그 신호입니다).")
        log("     KIS Developers 에서 이 앱키에 연결된 계좌번호를 확인하세요.")
        log("  2) 계좌번호 오타 — 앞뒤 공백, 자릿수, 상품코드를 다시 보세요.")
        log(f"     지금 입력값은 {len(pk.cano)}자리 + 상품코드 {pk.prod} 로 읽혔습니다.")
        log("  3) 국내주식 모의투자 신청이 안 된 계좌 — 해외만 신청된 경우입니다.")
        return
    bal = pk.balance()
    if bal is None:
        log("잔고조회 실패 → 계좌번호나 모의투자 신청 상태를 확인하세요"); return
    cash = pk.cash()
    log(f"잔고조회 성공 — 보유 {len(bal)}종목" +
        (f", 주문가능현금 {cash:,.0f}원" if cash is not None else ""))
    for c, v in list(bal.items())[:10]:
        log(f"  {c} {v['qty']:,}주 @ {v['avg']:,.0f} ({v['pnl_pct']:+.2f}%)")
    try:
        import paper_us as PU
        po = PU.PaperOS(pk)
        time.sleep(1.5)                                  # 모의 서버 초당 한도 — 국내 조회 직후라 잠깐 쉰다
        bp = po.buy_power("NAS", "AAPL", 200.0)
        time.sleep(1.0)
        bo = po.balance()
        log(f"해외(미국) — 주문가능 외화 {('$' + format(bp, ',.0f')) if bp is not None else '조회 실패'}, "
            f"보유 {len(bo) if bo is not None else '조회 실패'}"
            + ("" if bo is not None else " (해외주식 모의 미신청이거나 이 계좌가 앱키에 연결 안 됨)"))
    except Exception as e:
        log(f"해외 점검 실패: {type(e).__name__} {str(e)[:80]}")
    bk = P.load_book(STATE_DIR)
    log(f"장부 — 대기 {len(bk.get('pending') or {})}건, "
        f"보유 {len(bk.get('positions') or {})}종목, "
        f"청산이력 {len(bk.get('closed') or [])}건")
    log("연결 정상. 실제 주문은 텔레그램 버튼을 눌렀을 때만 나갑니다.")


if __name__ == "__main__":
    main()
