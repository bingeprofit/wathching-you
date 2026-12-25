#!/usr/bin/env python3
"""알림 이후 수익률을 채워 넣고, 신호에 엣지가 있는지 집계한다.

왜 따로 도는가
  장중에는 '앞으로 어떻게 될지' 를 알 수 없다. 하루가 지나야 T+1 이 생긴다.
  그래서 장 끝난 뒤 하루 한 번 돌면서 signals.jsonl 의 빈 칸을 채운다.

왜 전수인가
  반자동으로 체결된 것만 보면 그것은 DH님이 고른 표본이다. 고르지 않은 알림이
  어떻게 됐는지를 모르면 "이 신호에 엣지가 있나" 에는 영영 답할 수 없고,
  "내 판단이 도움이 됐나" 에도 비교군이 없어 답할 수 없다.

집계의 마지막 줄이 이 시스템의 존재 이유다 — 승인한 것들의 평균에서 전체
알림 평균을 뺀 값. 음수면 재량이 신호를 깎아먹고 있다는 뜻이고, 그것도
알아야 하는 정보다.

실행:
  python backfill.py                 # 채우고 집계 출력
  python backfill.py --send          # 집계를 텔레그램으로, 원본도 파일로 첨부
"""
from __future__ import annotations
import argparse, json, os, statistics, time, datetime as dt
from zoneinfo import ZoneInfo
import requests

KST, ET = ZoneInfo("Asia/Seoul"), ZoneInfo("America/New_York")
STATE_DIR = os.environ.get("STATE_DIR", "state")
SIG = os.path.join(STATE_DIR, "signals.jsonl")
# 왕복 거래비용(%). 증권거래세 0.15% + 수수료 + 급변 종목 슬리피지 가정.
COST = float((os.environ.get("ROUND_TRIP_PCT") or "0.55").strip())
NO_EVENT = "확인된 촉발 사건 없음"
# 시뮬레이션할 익절 수준(%). 0 은 "익절 없음" — 시간청산·손절만 쓰는 기준선이다.
# 어느 수준이 맞는지 미리 고를 수 없으니, 전부 돌려 두고 데이터가 고르게 한다.
TP_GRID = [float(x) for x in (os.environ.get("TP_GRID") or "0,3,5,8,12").split(",")]
STOP_SD = float((os.environ.get("STOP_SD") or "1.5").strip())
HOLD_DAYS = int((os.environ.get("HOLD_DAYS") or "5").strip())
# 장기 추적 구간(거래일). 단타 성과(T+1·T+5)와 별개로, 알림이 '출발 신호' 였던
# 종목이 몇 달 동안 이어졌는지를 본다 — 주도주를 가려내는 것이 이 기록의 목적이다.
HORIZONS = [1, 5, 20, 60, 120]
LEADER_PCT = float((os.environ.get("LEADER_PCT") or "50").strip())   # T+60 이 이만큼 넘으면 '이어진 종목'

# 원인 문장 → 유형. 규칙 기반이라 비용이 없고 같은 문장은 항상 같은 유형이 된다.
# 위에서부터 먼저 맞는 것을 쓴다 (예: '수주 기대감' 은 테마가 아니라 수주).
CAUSE_TYPES = [
    ("원인 미확인", ("확인된 촉발 사건 없음",)),
    ("임상·허가", ("임상", "FDA", "허가", "승인", "품목허가", "기술이전", "라이선스")),
    ("M&A·지분", ("인수", "합병", "M&A", "공개매수", "지분", "최대주주", "경영권", "매각")),
    ("수주·계약", ("수주", "공급계약", "계약", "납품", "MOU", "협약", "파트너십", "수출")),
    ("실적", ("실적", "영업이익", "매출", "순이익", "어닝", "가이던스", "잠정")),
    ("증자·분할", ("무상증자", "유상증자", "액면분할", "자사주", "배당", "소각")),
    ("정책·규제", ("정책", "정부", "규제", "법안", "관세", "보조금", "지원", "대통령", "국회")),
    ("시황·테마", ("테마", "관련주", "기대감", "순환매", "급등", "섹터", "업종", "동반")),
]


def cause_type(cause) -> str:
    c = str(cause or "").strip()
    if not c:
        return "원인 미조회"
    for name, keys in CAUSE_TYPES:
        if any(k in c for k in keys):
            return name
    return "기타"


# 집계 메시지 머리에 붙일 시장 이름. 한국·미국 두 번 보내는데 머리가 같으면
# 어느 쪽 숫자인지 알 수 없다. 비우면 행의 market 으로 정한다.
LABEL = (os.environ.get("MARKET_LABEL") or "").strip()
# fill() 이 왜 못 채웠는지. 0건이 '아직 5영업일이 안 지나서' 인지 '조회가
# 실패해서' 인지 메시지만 보고 구분할 수 있어야 한다.
DIAG: dict = {}


def sim_exit(entry: float, bars: list[dict], tp_pct: float,
             sl_pct: float, hold: int) -> dict | None:
    """일봉 경로로 익절·손절·시간청산을 재현한다. bars[0] 이 알림 당일(D0).

    D0 은 **종가만** 보고, **익절은 D+1 부터** 본다. 진입이 장중이라 그날
    고가·저가에는 진입 전 구간이 섞여 있고, 일봉으로는 당일 장중 경로를
    복원할 수 없다. 라이브 청산도 같은 규칙을 쓴다 — 한쪽만 당일 익절하면
    두 결과를 나란히 놓을 수 없고, 그 비교가 이 기록의 존재 이유다.
    손절은 D0 종가부터 본다(리스크 관리는 미루지 않는다).

    같은 날 고가·저가가 익절선과 손절선을 모두 건드리면 순서를 알 수 없다.
    **손절이 먼저 닿았다고 본다** — 역시 부풀리지 않는 쪽이다."""
    if entry <= 0 or not bars:
        return None
    tp = entry * (1 + tp_pct / 100) if tp_pct > 0 else None
    sl = entry * (1 - sl_pct / 100) if sl_pct > 0 else None

    for i, b in enumerate(bars[:hold + 1]):
        c = float(b.get("close") or 0)
        if i == 0:
            hi = lo = c                      # D0 은 종가만
        else:
            hi = float(b.get("high") or c) or c
            lo = float(b.get("low") or c) or c
        if not c:
            continue
        hit_sl = bool(sl and lo and lo <= sl)
        # 익절은 D+1 부터. 라이브도 같은 규칙이라 둘을 나란히 비교할 수 있다.
        hit_tp = bool(tp and hi and hi >= tp and i >= 1)
        if hit_sl:
            return {"ret": round(-sl_pct, 3), "day": i,
                    "why": "손절+익절 동일봉" if hit_tp else "손절"}
        if hit_tp:
            return {"ret": round(tp_pct, 3), "day": i, "why": "익절"}

    last = bars[min(hold, len(bars) - 1)]
    lc = float(last.get("close") or 0)
    if lc <= 0:
        return None
    return {"ret": round((lc / entry - 1) * 100, 3),
            "day": min(hold, len(bars) - 1), "why": "시간청산"}


def log(*a):
    print(dt.datetime.now(KST).strftime("[%H:%M:%S KST]"), *a, flush=True)


def load_rows() -> list[dict]:
    rows = []
    if not os.path.exists(SIG):
        return rows
    with open(SIG, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue          # 잡이 중간에 끊겨 잘린 줄 — 버리고 계속
    return rows


def save_rows(rows: list[dict]) -> None:
    tmp = SIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, SIG)          # 쓰다 죽어도 원본이 남게


def naver_daily(code: str, n: int = 110) -> list[dict]:
    """국내 일봉 대체 경로 — 네이버 차트(공개). KIS 가 연결 안 될 때 쓴다 (12/24·25 16:00 KIS ConnectTimeout).
    KIS daily() 와 같은 모양 [{date, open, high, low, close, volume}] (최신순)."""
    import re, requests
    try:
        t = requests.get("https://fchart.stock.naver.com/sise.nhn", timeout=8,
                         params={"symbol": code, "timeframe": "day", "count": n, "requestType": "0"},
                         headers={"User-Agent": "Mozilla/5.0"}).text
    except Exception:
        return []
    out = []
    for d in re.findall(r'data="([^"]+)"', t):
        p = d.split("|")
        try:
            o, h, l, c, v = (float(x) for x in p[1:6])
        except (ValueError, IndexError):
            continue
        if c > 0:
            out.append({"date": p[0], "open": o, "high": h, "low": l, "close": c, "volume": v})
    return out[::-1]


def fill(rows: list[dict]) -> int:
    """미완성 행에 D0 종가·T+1·T+5 수익률을 채운다. 채운 행 수를 돌려준다."""
    try:
        from kis import KIS
    except ImportError:
        log("kis.py 를 찾을 수 없습니다"); return 0
    key, sec = os.environ.get("KIS_APP_KEY", ""), os.environ.get("KIS_APP_SECRET", "")
    if not (key and sec):
        log("KIS 키 미설정 → 수익률 채우기 생략"); return 0
    api = KIS(key, sec, state_dir=STATE_DIR, log=log)

    for r in rows:
        if "ctype" not in r and r.get("cause") is not None:
            r["ctype"] = cause_type(r.get("cause"))
    todo = [r for r in rows if r.get("px") and not r.get("void")
            and (r.get(f"r_t{HORIZONS[-1]}") is None or not r.get("sim"))]
    # 장기 지평(T+60·T+120)만 남은 행은 5일에 한 번만 다시 본다 (2026-12-22).
    # 9/21 부터 쌓인 알림이 T+120 까지 매일 일봉을 다시 받느라 미국 집계가 8분 → 20분 제한 초과로 늘었다.
    # 일봉 창(약 100봉) 안에 기준점이 남아 있기만 하면 며칠 건너뛰어도 이어서 센다.
    today = dt.date.today()
    cut = (today - dt.timedelta(days=5)).isoformat()
    n0 = len(todo)
    todo = [r for r in todo if r.get("r_t20") is None or not r.get("sim") or str(r.get("_lf") or "") <= cut]
    if n0 != len(todo):
        log(f"장기 지평만 남은 {n0 - len(todo)}건은 이번엔 건너뜀 (5일 주기)")
    for r in todo:
        r["_lf"] = today.isoformat()
    DIAG.clear()
    DIAG.update(todo=len(todo), no_bars=set(), no_d0=0, api_fail=set())
    if not todo:
        log("채울 행 없음"); return 0

    # 종목별로 일봉을 한 번만 받는다. 알림 하나당 한 번 받으면 같은 종목이
    # 하루에 수십 번 나와 유량을 다 쓴다.
    bars: dict[str, list[dict]] = {}
    filled = 0
    for r in todo:
        mk, tk = r.get("market"), r.get("ticker")
        if mk == "fut":
            continue
        k = f"{mk}:{tk}"
        if k not in bars:
            try:
                # 국내는 150일(≈100봉) — 하루 이틀 건너뛰어도 기준점(anchor)이 창 안에 남게
                if mk == "kr" and DIAG.get("kis_down"):
                    bars[k] = []                 # 이번 실행에선 KIS 를 다시 기다리지 않는다
                else:
                    bars[k] = (api.daily(tk, 150) if mk == "kr"
                               else api.daily_os(r.get("excd") or "NAS", tk)) or []
                if not bars[k] and getattr(api, "_net_down_until", 0) > time.time():
                    DIAG["kis_down"] = True
                if not bars[k] and mk == "kr":
                    bars[k] = naver_daily(str(tk).zfill(6))
                    if bars[k]:
                        DIAG.setdefault("naver", set()).add(k)
            except Exception as e:
                log(f"{k} 일봉 실패: {type(e).__name__} {str(e)[:80]}")
                bars[k] = []
                DIAG["api_fail"].add(k)
            if not bars[k]:
                DIAG["no_bars"].add(k)
        seq = sorted(({**b, "date": str(b.get("date") or "")} for b in bars[k]
                      if b.get("close") and b.get("date")),
                     key=lambda b: b["date"])
        d0 = str(r.get("date") or "")
        px = float(r.get("px") or 0)
        if not seq or px <= 0:
            continue
        # 알림일로부터 몇 번째 거래일인지 매긴다. 알림일이 일봉 창(약 100봉) 안에
        # 있으면 그대로 세고, 창 밖으로 밀려났으면 지난 실행에 남긴 기준점
        # (anchor_date = anchor_n 번째 거래일)에서 이어 센다. T+120 은 알림일이
        # 창에서 빠진 뒤에야 오므로 이 이어 세기가 없으면 영영 못 채운다.
        if seq[0]["date"] <= d0:
            after = [b for b in seq if str(b.get("date") or "") >= d0]
            if not after:
                continue
            if str(after[0].get("date")) != d0:
                # 그날 봉은 없는데 그 뒤 봉은 있다 = 장이 안 선 날의 알림이다.
                # (추석 9/24·25 처럼 평일 휴장에 모니터가 돌아 전 거래일 스냅샷으로 알린 것)
                # 수익률이 정의되지 않으므로 표본에서 뺀다. 지우지는 않는다 — 기록은 남긴다.
                r["void"] = "휴장일 알림"
                DIAG["no_d0"] += 1
                continue
            idx = {str(b["date"]): i for i, b in enumerate(after)}
        elif r.get("anchor_date") and r["anchor_date"] in {str(b["date"]) for b in seq}:
            later = [b for b in seq if str(b["date"]) > r["anchor_date"]]
            after = None
            idx = {str(b["date"]): int(r["anchor_n"]) + 1 + i for i, b in enumerate(later)}
            idx[r["anchor_date"]] = int(r["anchor_n"])
        else:
            DIAG["lost"] = DIAG.get("lost", 0) + 1     # 너무 오래 건너뛰어 기준점을 잃음
            continue

        closes = {i: float(b["close"]) for b in seq
                  if (i := idx.get(str(b["date"]))) is not None}
        last_i = max(closes)
        r["days_after"] = last_i
        r["anchor_date"] = next(d for d, i in idx.items() if i == last_i)
        r["anchor_n"] = last_i
        if 0 in closes:
            r["r_close"] = round((closes[0] / px - 1) * 100, 3)
        for h in HORIZONS:
            if r.get(f"r_t{h}") is None and h in closes:
                r[f"r_t{h}"] = round((closes[h] / px - 1) * 100, 3)
        # 이어진 정도: T+1~T+120 사이 종가 기준 최고 수익률 (중간에 얼마나 갔나)
        path = [c for i, c in closes.items() if 1 <= i <= HORIZONS[-1]]
        if path:
            pk = round((max(path) / px - 1) * 100, 3)
            r["peak_ret"] = max(pk, r.get("peak_ret", pk))

        if r.get("r_t5") is not None and not r.get("sim") and after is not None:
            r["r_t5_net"] = round(r["r_t5"] - COST, 3)
            r["r_t1_net"] = round(r["r_t1"] - COST, 3) if r.get("r_t1") is not None else None
            # 익절 수준별로 "그 규칙이었으면 어땠을까" 를 같이 남긴다.
            # 손절선은 실제 운용과 같은 -STOP_SD×σ 를 쓴다.
            sd = float(r.get("sd_daily") or 0.0)
            sl_pct = STOP_SD * sd * 100 if sd > 0 else 0.0
            sim = {}
            for tp in TP_GRID:
                out = sim_exit(px, after, tp, sl_pct, HOLD_DAYS)
                if out:
                    out["net"] = round(out["ret"] - COST, 3)
                    sim[f"tp{tp:g}"] = out
            if sim:
                r["sim"] = sim
                r["sl_pct"] = round(sl_pct, 3)
            filled += 1
    if DIAG.get("naver"):
        log(f"KIS 대신 네이버 일봉으로 채움 {len(DIAG['naver'])}종목")
    if DIAG["no_bars"] or DIAG["no_d0"]:
        log(f"못 채운 이유 — 일봉 없음 {len(DIAG['no_bars'])}종목, "
            f"휴장일 알림(표본 제외) {DIAG['no_d0']}건")
    return filled


# ── 집계 ─────────────────────────────────────────────────────────────────
def _stat(vals: list[float]) -> str:
    vals = [v for v in vals if v is not None]
    if not vals:
        return "표본 없음"
    win = sum(1 for v in vals if v > 0) / len(vals) * 100
    med = statistics.median(vals)
    return (f"n={len(vals):>3}  평균 {statistics.fmean(vals):+.2f}%  "
            f"중앙 {med:+.2f}%  승률 {win:.0f}%")


def _label(rows: list[dict]) -> str:
    if LABEL:
        return LABEL
    mk = {r.get("market") for r in rows}
    return {"kr": "한국", "us": "미국"}.get(mk.pop(), "") if len(mk) == 1 else ""


def pipeline(rows: list[dict]) -> list[str]:
    """T+5 가 0건일 때 그게 정상인지 아닌지를 말해 주는 몇 줄.

    '표본 0건' 만 보면 고장인지 기다리는 중인지 알 수 없다. 가장 앞선 알림이
    지금 T+몇 까지 왔는지, 조회가 실패한 종목이 있는지를 함께 보여 준다."""
    out = []
    d = [r.get("date") for r in rows if r.get("date")]
    if d:
        first = min(d)
        out.append(f"첫 알림 {first[:4]}-{first[4:6]}-{first[6:]} · "
                   f"T+1 확정 {sum(r.get('r_t1') is not None for r in rows)}건 · "
                   f"T+5 대기 {sum(r.get('r_t5') is None for r in rows)}건")
    pend = [r for r in rows if r.get("r_t5") is None]
    lead = max((r.get("days_after") or 0 for r in pend), default=None)
    if pend and lead is not None:
        left = max(HOLD_DAYS - lead, 1)
        out.append(f"가장 앞선 대기 알림이 T+{lead} — {left}거래일 뒤 첫 확정"
                   " (휴장일은 세지 않음)")
    if DIAG.get("no_bars"):
        out.append(f"⚠️ 일봉 조회 실패 {len(DIAG['no_bars'])}종목 — KIS 키·유량을 확인하세요")
    return out


def long_track(rows: list[dict]) -> list[str]:
    """출발 신호 → 몇 달 뒤. 주도주를 가려내려는 질문에 답하는 부분.

    T+5 는 단타 성과다. 여기서는 알림이 '출발' 이었던 종목이 20·60·120거래일
    뒤 어디 있는지, 원인 유형별로 이어진 비율이 다른지를 본다."""
    out = ["", "─" * 28, f"*장기 추적 — 출발 신호 이후* (이어진 종목 = T+60 ≥ +{LEADER_PCT:g}%)"]
    any_long = False
    for h in (20, 60, 120):
        v = [r.get(f"r_t{h}") for r in rows if r.get(f"r_t{h}") is not None]
        if v:
            any_long = True
            out.append(f"  T+{h:<3} {_stat(v)}")
    if not any_long:
        lead = max((r.get("days_after") or 0 for r in rows), default=0)
        out.append(f"  아직 T+20 에 닿은 알림이 없습니다 (가장 앞선 알림 T+{lead}).")
        return out
    t60 = [r for r in rows if r.get("r_t60") is not None]
    if t60:
        hit = [r for r in t60 if r["r_t60"] >= LEADER_PCT]
        out.append(f"  이어진 종목 {len(hit)}/{len(t60)}건 ({len(hit) / len(t60) * 100:.0f}%)")
        by: dict[str, list] = {}
        for r in t60:
            by.setdefault(r.get("ctype") or "원인 미조회", []).append(r)
        out.append("  _유형별 이어진 비율 (T+60)_")
        for t, g in sorted(by.items(), key=lambda kv: -len(kv[1])):
            k = sum(1 for r in g if r["r_t60"] >= LEADER_PCT)
            out.append(f"   {t}: {k}/{len(g)}  평균 {statistics.fmean(r['r_t60'] for r in g):+.1f}%")
    # 지금까지 가장 멀리 간 종목 — 이름과 원인을 눈으로 보고 공통점을 찾는 용도
    top = sorted((r for r in rows if r.get("peak_ret") is not None and (r.get("days_after") or 0) >= 20),
                 key=lambda r: -r["peak_ret"])[:5]
    if top:
        out.append("  _가장 멀리 간 알림 (최고 수익률, T+120 내)_")
        for r in top:
            d = str(r.get("date") or "")
            out.append(f"   {r.get('name') or r.get('ticker')} {d[4:6]}/{d[6:]} "
                       f"+{r['peak_ret']:.0f}% · {r.get('ctype') or '-'}")
    return out


def summarize(rows: list[dict]) -> str:
    void = [r for r in rows if r.get("void")]
    rows = [r for r in rows if not r.get("void")]
    # 성과 집계의 본체는 상승 급변(추종 매수) — 2026-10-20 사용자 결정. 급락 알림은 알림으로는
    # 계속 나가지만 '반등 매수' 가정 성과는 맨 끝 참고 블록으로만 본다.
    if os.environ.get("REVIEW_UP_ONLY", "1") == "1":
        dn_rows = [r for r in rows if (r.get("pct") or 0) < 0]
        rows = [r for r in rows if (r.get("pct") or 0) > 0]
    else:
        dn_rows = []
    # 아래 익절 표가 'rows' 라는 이름을 다른 용도로 다시 쓰므로 미리 만들어 둔다
    lt = long_track(rows)
    done = [r for r in rows if r.get("r_t5") is not None]
    lab = _label(rows)
    out = [f"📊 *신호 집계{' · ' + lab if lab else ''}* — 상승 급변 {len(rows)}건, "
           f"수익률 확정 {len(done)}건" + (f" (급락 {len(dn_rows)}건은 맨 끝 참고)" if dn_rows else ""),
           f"_알림가 매수 가정 · T+5 영업일 종가 기준, 비용 {COST:.2f}% 차감 전 원수익률_", ""]
    out += pipeline(rows)
    if void:
        ds = sorted({str(r.get("date")) for r in void})
        out.append(f"휴장일 알림 {len(void)}건은 표본에서 제외 "
                   f"({', '.join(d[4:6] + '/' + d[6:] for d in ds)})")
    out.append("")
    if len(done) < 20:
        out.append(f"아직 표본이 적습니다 ({len(done)}건). 판단은 100건 이후에 하세요.")
        # T+5 가 쌓이기 전에도 방향은 볼 수 있게 T+1 만 따로 (참고용)
        t1 = [r for r in rows if r.get("r_t1") is not None]
        if t1:
            out.append(f"_참고 — T+1 조기 집계: {_stat([r['r_t1'] for r in t1])}_")
        out.append("")
    if not done:
        return "\n".join(out)

    def cut(name, sel):
        sub = [r for r in done if sel(r)]
        if sub:
            out.append(f"*{name}*")
            out.append(f"  T+1  {_stat([r.get('r_t1') for r in sub])}")
            out.append(f"  T+5  {_stat([r.get('r_t5') for r in sub])}")

    cut("전체", lambda r: True)
    out.append("")
    if not dn_rows:
        cut("급등 알림 (추종 시 수익)", lambda r: (r.get("pct") or 0) > 0)
        cut("급락 알림 (반등 베팅 시 수익)", lambda r: (r.get("pct") or 0) < 0)
        out.append("")
    cut("순간급변 경로", lambda r: "순간" in str(r.get("trigger") or ""))
    cut("누적 경로만", lambda r: str(r.get("trigger") or "") == "누적")
    # 관심종목은 낮은 문턱으로 걸린 대형주다. 소형주 급등과 성과가 다를 것이라
    # 따로 본다. 재알림(같은 날 두 번째)도 첫 알림과 다를 수 있어 분리한다.
    cut("관심종목 경로", lambda r: str(r.get("trigger") or "") == "관심종목")
    cut("같은 날 재알림", lambda r: (r.get("alert_n") or 1) > 1)
    out.append("")
    # 원인 유형별 — 어떤 종류의 급등이 이어지고 어떤 것이 꺼지는가
    types = sorted({r.get("ctype") for r in done if r.get("ctype")})
    for t in types:
        cut(f"유형: {t}", lambda r, t=t: r.get("ctype") == t)
    if types:
        out.append("")
    # 이 갈래가 가장 흥미롭다 — 원인이 특정되지 않은 급변은 수급 충격일
    # 가능성이 높고, 그렇다면 되돌림이 나와야 한다. 가설의 1차 검증이다.
    cut("원인 미확인", lambda r: NO_EVENT in str(r.get("cause") or ""))
    cut("원인 특정됨", lambda r: r.get("cause") and NO_EVENT not in str(r.get("cause")))
    out.append("")
    cut("한국", lambda r: r.get("market") == "kr")
    cut("미국", lambda r: r.get("market") == "us")
    # 품질 별점 (2026-10-21 도입 — 그 뒤 알림부터 붙는다)
    if any(r.get("q") is not None for r in done):
        out += ["", "*한국 상승 — 품질 별점별* (중형주·거래량 3~30배·개장 30분 뒤·고점 -25%↓·허가/원인 확실)"]
        cut("  ★4~5", lambda r: r.get("market") == "kr" and (r.get("q") or 0) >= 4)
        cut("  ★2~3", lambda r: r.get("market") == "kr" and r.get("q") in (2, 3))
        cut("  ★0~1", lambda r: r.get("market") == "kr" and r.get("q") is not None and r["q"] <= 1)
    # 순도 (2026-12-03 도입 — σ4.5%↑·12~14시·시총 5천억~3조·원인 덜 알려짐·고점 직하 아님). 전진 검증용.
    if any(r.get("pur") is not None for r in done):
        out += ["", "*한국 상승 — 순도별 (12/3 이후 알림, 전진 검증)*"]
        cut("  💎 5/5", lambda r: r.get("market") == "kr" and (r.get("pur") or 0) >= 5)
        cut("  🔷 4/5", lambda r: r.get("market") == "kr" and r.get("pur") == 4)
        cut("  ▫️ 0~3", lambda r: r.get("market") == "kr" and r.get("pur") is not None and r["pur"] <= 3)
    # 미국 급등주 종가 추격: 종가가 알림가 이상으로 끝난 것을 '종가에' 샀다면
    us_up = [r for r in done if r.get("market") == "us" and r.get("r_close") is not None]
    if us_up:
        def from_close(r):
            return ((1 + r["r_t5"] / 100) / (1 + r["r_close"] / 100) - 1) * 100
        held = [from_close(r) for r in us_up if r["r_close"] >= 0]
        faded = [from_close(r) for r in us_up if r["r_close"] < 0]
        out += ["", "*미국 상승 — 알림 당일 종가에 샀다면 T+5*"]
        if held:
            out.append(f"  종가까지 버팀  {_stat(held)}")
        if faded:
            out.append(f"  장중 밀림      {_stat(faded)}")

    # ── 익절 수준 비교 ─────────────────────────────────────────────────
    # 이 표가 "몇 %에서 익절할 것인가" 에 답한다. 손절선은 실제 운용과 같은
    # -1.5σ 로 고정하고 익절만 바꿔 가며 같은 표본에 적용한 결과다.
    sims = [r for r in done if r.get("sim")]
    if sims:
        out += ["", "─" * 28, f"*익절 수준 비교* (n={len(sims)}, 손절 −{STOP_SD}σ 고정)",
                "_비용 차감 기준. 0% 는 익절 없이 T+5·손절만_", ""]
        rows = []
        for tp in TP_GRID:
            k = f"tp{tp:g}"
            v = [r["sim"][k] for r in sims if r.get("sim", {}).get(k)]
            if not v:
                continue
            nets = [x["net"] for x in v]
            hit = sum(1 for x in v if x["why"] == "익절") / len(v) * 100
            cut = sum(1 for x in v if x["why"].startswith("손절")) / len(v) * 100
            days = statistics.fmean([x["day"] for x in v])
            rows.append((statistics.fmean(nets), tp, len(v), hit, cut, days,
                         sum(1 for x in nets if x > 0) / len(nets) * 100))
        for avg, tp, n, hit, cut, days, win in rows:
            # 한글은 반각 둘 폭이라 %>7 같은 정렬이 어긋난다. 라벨을 모두
            # 같은 시각 폭(반각 8)으로 맞춰 둔다.
            tag = "익절없음" if tp == 0 else f"익절{f'+{tp:g}%':>4}"
            out.append(f"  `{tag}` 평균 {avg:+.2f}%  승률 {win:.0f}%  "
                       f"(익절 {hit:.0f}% · 손절 {cut:.0f}%)  보유 {days:.1f}일")
        if rows:
            best = max(rows)
            tag = "익절 없음" if best[1] == 0 else f"+{best[1]:g}% 익절"
            out.append(f"  → 현재 표본 최선: *{tag}* (평균 {best[0]:+.2f}%)")
            if len(sims) < 50:
                out.append("  _표본 50건 전에는 순위가 계속 바뀝니다._")

    out += lt

    # ── 재량의 기여 ────────────────────────────────────────────────────
    try:
        bk = json.load(open(os.path.join(STATE_DIR, "paper_book.json")))
        # 계좌 교체 청산(12/21 상시모의투자 재신청)은 전략의 청산이 아니라 장부 정리라 뺀다
        closed = [c for c in (bk.get("closed") or []) if c.get("ret_pct") is not None and not c.get("acct_switch")]
    except Exception:
        closed = []
    out += ["", "─" * 28, "*모의 체결 (승인한 것만)*"]
    if not closed:
        out.append("  아직 체결된 것이 없습니다.")
    else:
        rets = [c["ret_pct"] for c in closed]
        nets = [c.get("ret_net_pct") for c in closed]
        out.append(f"  실현  {_stat(rets)}")
        out.append(f"  비용차감  {_stat(nets)}")
        kr5 = [r.get("r_t5") for r in done if r.get("market") == "kr"]
        kr5 = [v for v in kr5 if v is not None]
        if kr5 and rets:
            gap = statistics.fmean(rets) - statistics.fmean(kr5)
            verdict = "재량이 더한 쪽" if gap > 0 else "재량이 깎은 쪽"
            out.append(f"  *승인표본 − 전체평균 = {gap:+.2f}%p* ({verdict})")
            out.append("  _표본이 30건은 넘어야 의미를 둘 수 있습니다._")
        byr: dict[str, list] = {}
        for c in closed:
            byr.setdefault(c.get("exit_reason") or "?", []).append(c["ret_pct"])
        for k, v in sorted(byr.items()):
            out.append(f"  {k}: {_stat(v)}")
    # 급락 알림 — 반등 매수 가정 성과 (참고)
    dn_done = [r for r in dn_rows if r.get("r_t5") is not None or r.get("r_t1") is not None]
    if dn_rows:
        out += ["", "─" * 28, f"*참고 — 급락 알림 {len(dn_rows)}건 (반등 매수 가정)*"]
        if dn_done:
            out.append(f"  T+1  {_stat([r.get('r_t1') for r in dn_done if r.get('r_t1') is not None])}")
            v5 = [r.get("r_t5") for r in dn_done if r.get("r_t5") is not None]
            if v5:
                out.append(f"  T+5  {_stat(v5)}")
        else:
            out.append("  아직 확정된 수익률이 없습니다.")
        lc = [r for r in dn_done if r.get("lc_oversold")]
        if lc:
            out.append(f"  _미국 대형주 과매도 태그 {len(lc)}건_")
            out.append(f"  T+1  {_stat([r.get('r_t1') for r in lc if r.get('r_t1') is not None])}")
            v5 = [r.get("r_t5") for r in lc if r.get("r_t5") is not None]
            if v5:
                out.append(f"  T+5  {_stat(v5)}")
    return "\n".join(out)


def send_tg(text: str, attach: bool) -> None:
    tok, cid = os.environ.get("TELEGRAM_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not (tok and cid):
        print(text); return
    # 텔레그램 한 메시지는 4,096자. 예전엔 3,900자에서 잘랐는데, 미국 집계가 길어지면서
    # 굵게(*)·코드(`) 표시가 중간에 잘려 Markdown 해석 오류(HTTP 400)로 통째로 안 갔다.
    # → 줄 단위로 나눠 보내고, 그래도 거절되면 서식 없이 다시 보낸다. (응답 내용은 로그에 안 남김)
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3500 and cur:
            chunks.append(cur); cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    for i, ch in enumerate(chunks, 1):
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30,
                              data={"chat_id": cid, "text": ch, "parse_mode": "Markdown"})
            if r.status_code != 200:
                log(f"텔레그램 {i}/{len(chunks)} 서식 거절 HTTP {r.status_code} → 서식 없이 재전송")
                r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30,
                                  data={"chat_id": cid, "text": ch.replace("*", "").replace("`", "")})
            log(f"텔레그램 {i}/{len(chunks)} HTTP {r.status_code} ({len(ch)}자)")
        except Exception as e:
            log(f"텔레그램 전송 실패: {str(e)[:80]}")
    # 원본은 공개 저장소에 커밋하거나 Actions 아티팩트로 올리면 관심종목이
    # 그대로 드러난다. 텔레그램 비공개 대화로 보내는 편이 안전하다.
    if attach and os.path.exists(SIG):
        try:
            with open(SIG, "rb") as f:
                requests.post(f"https://api.telegram.org/bot{tok}/sendDocument", timeout=60,
                              data={"chat_id": cid}, files={"document": ("signals.jsonl", f)})
        except Exception as e:
            log(f"원본 첨부 실패: {str(e)[:80]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true", help="집계를 텔레그램으로 보낸다")
    ap.add_argument("--attach", action="store_true", help="원본 jsonl 도 함께 첨부")
    a = ap.parse_args()

    rows = load_rows()
    if not rows:
        log(f"{SIG} 가 비어 있습니다 — 알림이 쌓이면 채워집니다"); return
    n = fill(rows)
    # 장기 구간·기준점·원인 유형은 T+5 와 무관하게 매일 바뀐다 — 항상 저장한다.
    save_rows(rows)
    log(f"수익률 채움 {n}건 / 전체 {len(rows)}건")
    text = summarize(rows)
    if a.send:
        send_tg(text, a.attach)
    else:
        print(text)


if __name__ == "__main__":
    main()
