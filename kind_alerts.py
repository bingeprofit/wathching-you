"""KIND 시장경보·시장조치 → Intraday trading 텔레그램 (kind-alerts.yml, 호스티드).

입력(KIND_ITEMS): 비공개 저장소의 VM(kind/kind_poll.py)이 KIND 에서 모은 공시 목록(JSON). KIND 는 호스티드 러너에
403 이라 VM 이 받아 dispatch 입력으로 넘긴다. 내용은 공개 거래소 공시뿐이다.

하는 일
  1) 유형별로 묶어 보낸다 — 위험·정지·경고(지정/예고/재지정)·단기과열은 종목마다 1·3·5·15일 등락률과 다음 단계 요건 도달 여부를,
     경고·위험 지정 종목은 가장 빠른 해제일과 15일 해제 기준선을,
     투자주의는 사유별 개수만 (우리 알림·모의 보유 종목은 이름까지).
  2) kind_state/kind_status.json 에 종목별 최근 시장경보를 쌓는다 → 장중 ⚡ 알림이 그 종목에 🚨 줄을 붙인다.

QUIET_LOG: 공개 저장소라 로그에는 건수만 남긴다.
"""
import datetime as dt, json, os, re, sys, time
import requests

STATE_DIR = os.environ.get("STATE_DIR", "state")         # 장중 상태(읽기 전용): signals.jsonl · paper_book.json
KIND_DIR = os.environ.get("KIND_DIR", "kind_state")
KST = dt.timezone(dt.timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"}

# (키, 제목에 쓸 이름, 머리 기호, 제목 패턴) — 위에서부터 먼저 맞는 것
CATS = [
    ("halt_pre", "매매거래정지 예고",          "⏸", r"매매거래\s*정지\s*예고"),
    ("halt",     "매매거래정지(경고·위험 지정중)", "⏸", r"매매거래\s*정지\s*및\s*재개\s*\(\s*투자(경고|위험)"),
    ("risk_pre", "투자위험 지정예고",          "⛔", r"투자위험종목\s*지정\s*예고"),
    ("risk",     "투자위험 지정",              "⛔", r"투자위험종목\s*지정(?!\s*(예고|해제|중))"),
    ("risk_off", "투자위험 해제",              "✅", r"투자위험종목\s*(지정)?\s*해제"),
    ("warn",     "투자경고 지정",              "🟥", r"투자경고종목\s*지정(?!\s*(예고|해제|중))"),
    ("warn_pre", "투자경고 지정예고",          "🟧", r"투자경고종목\s*지정\s*예고"),
    ("warn_re",  "투자경고 해제·재지정 예고",   "🔁", r"지정\s*해제\s*및\s*재지정\s*예고"),
    ("warn_off", "투자경고 해제",              "✅", r"투자경고종목\s*(지정)?\s*해제"),
    ("hot",      "단기과열 지정·예고",          "🔥", r"단기과열"),
    ("caution",  "투자주의",                   "🟨", r"\[투자주의\]"),
    ("other",    "기타 매매거래정지·유의",      "▫️", r"."),
]
DETAIL = {"risk_pre", "risk", "halt_pre", "halt", "warn", "warn_pre", "warn_re", "hot"}

# ── KRX 시장경보 정량 요건 (시장감시규정 시행세칙 요약, 2026-12 기준) ─────────────────────
#  투자경고 지정예고 → 지정(예고 후 10거래일 안): 판단일 종가가 3일 전 대비 +100%↑ · 5일 전 +60%↑ · 15일 전 +100%↑
#      중 하나 + 판단일 종가가 최근 15일 종가 중 최고가 (+ 지정 땐 같은 기간 지수 상승률의 5배 이상 등).
#      그 밖에 '1년 +200% + 상위계좌 관여', '5일 45%·15일 75% + 불건전 매매' 유형. 시총 상위 100위는 경고 지정 제외.
#  투자경고 지정 중 → 투자위험 지정예고·지정: 3일 +45%↑ · 5일 +60%↑ · 15일 +100%↑ 중 하나 + 15일 종가 최고가
#  투자경고 지정 중 매매거래정지: 2일 +40%↑ 이고 주가가 지정일 전일·직전 거래일보다 높으면 → 다음 거래일 1일 정지
#  해제(경고·위험): 지정일 포함 10거래일째가 첫 판단일. 판단일 종가가 5일 전 대비 +60% 미만 · 15일 전 대비 +100% 미만 ·
#      15일 종가 최고가 아님 — 셋 다면 다음 거래일 해제 (경고 해제 뒤 1일 투자주의, 위험 해제 뒤 투자경고).
#      못 맞추면 판단일을 하루씩 미뤄 다시 본다.
TH_WARN = {3: 100, 5: 60, 15: 100}       # 다음 단계 = 투자경고 지정
TH_RISK = {3: 45, 5: 60, 15: 100}        # 다음 단계 = 투자위험 지정(예고)
NEXT_TH = {"warn_pre": TH_WARN, "warn_re": TH_WARN, "hot": TH_WARN,
           "warn": TH_RISK, "halt_pre": TH_RISK, "halt": TH_RISK, "risk_pre": TH_RISK, "risk": TH_RISK}
LEGEND = {
    "warn_pre": "경고 지정 요건(예고 후 10거래일 안): 3일 100%·5일 60%·15일 100%↑ 중 하나 + 15일 종가 최고가",
    "warn_re": "재지정 요건: 3일 100%·5일 60%·15일 100%↑ 중 하나 + 15일 종가 최고가",
    "warn": "위험 예고 요건: 3일 45%·5일 60%·15일 100%↑ + 15일 종가 최고가 · 2일 40%↑면 다음 날 1일 정지",
    "risk_pre": "위험 지정 요건: 3일 45%·5일 60%·15일 100%↑ + 15일 종가 최고가 (지정 당일 1일 정지)",
    "risk": "해제되면 투자경고로 내려옴",
    "halt_pre": "경고 지정 중 2일 40%↑ + 지정일 전일·직전일보다 높음 → 1일 정지",
}
REL_KINDS = {"warn", "risk"}             # 해제 예상일을 적는 유형
SHORT = {"risk_pre": "위험예고", "risk": "위험", "risk_off": "위험해제", "halt_pre": "정지예고", "halt": "정지",
         "warn": "경고", "warn_pre": "경고예고", "warn_re": "재지정예고", "warn_off": "경고해제", "hot": "단기과열",
         "caution": "주의", "other": "기타"}


def classify(t: str) -> str:
    for k, _, _, pat in CATS:
        if re.search(pat, t):
            return k
    return "other"


def caution_reason(t: str) -> str:
    s = re.sub(r"\[정정\]\s*", "", t).replace("[투자주의]", "").strip()
    s = re.sub(r"\((?:[^()]*우[^()]*)\)$", "", s).strip()           # (OO우) 같은 종목 꼬리
    for a, b in (("15일간 상승종목의 당일 소수계좌 매수관여 과다종목", "15일 상승·소수계좌"),
                 ("소수계좌 거래집중 종목", "소수계좌 거래집중"), ("특정계좌(군) 매매관여 과다종목", "특정계좌 관여"),
                 ("종가급변 종목", "종가급변"), ("종가급변종목", "종가급변"), ("상한가잔량 상위종목", "상한가잔량"),
                 ("단일계좌 거래량 상위종목", "단일계좌 거래량"), ("스팸관여 과다종목", "스팸관여")):
        if s.startswith(a):
            return b
    return s[:14]


_AC: dict = {}

def code_of(it: dict) -> str | None:
    """종목코드. 보통은 KIND 회사코드+'0'. 제목 꼬리 (OO우) 는 우선주라 네이버 자동완성으로 찾는다."""
    m = re.search(r"\(([^()]*우[A-Z0-9]?)\)\s*$", it["t"])
    if m:
        nm = m.group(1).strip()
        if nm in _AC:
            return _AC[nm]
        try:
            r = requests.get("https://ac.stock.naver.com/ac", params={"q": nm, "target": "stock"}, headers=UA, timeout=8).json()
            hit = next((i for i in r.get("items", []) if i.get("name") == nm and i.get("nationCode") == "KOR"), None)
            _AC[nm] = hit["code"] if hit else None
        except Exception:
            _AC[nm] = None
        return _AC[nm]
    isur = it.get("isur") or ""
    return isur + "0" if re.fullmatch(r"[0-9A-Z]{5}", isur) else None


_CL: dict = {}

def closes(code: str, n: int = 40) -> list[tuple[dt.date, float]]:
    """(거래일, 종가) — 네이버 일봉."""
    if code in _CL:
        return _CL[code]
    out = []
    try:
        r = requests.get("https://fchart.stock.naver.com/sise.nhn", headers=UA, timeout=8,
                         params={"symbol": code, "timeframe": "day", "count": n, "requestType": "0"})
        for d in re.findall(r'data="([^"]+)"', r.text):
            p = d.split("|")
            if len(p) >= 5 and p[4] not in ("", "0"):
                out.append((dt.datetime.strptime(p[0], "%Y%m%d").date(), float(p[4])))
    except Exception:
        pass
    _CL[code] = out
    return out


def rets(code: str | None, k: str) -> str:
    """1·3·5·15일 등락률. 다음 단계 요건(NEXT_TH)에 닿은 창은 굵게, 15일 종가 최고가면 📈."""
    if not code:
        return ""
    c = [x[1] for x in closes(code)]
    if len(c) < 2:
        return ""
    th = NEXT_TH.get(k, {})
    parts = []
    for n in (1, 3, 5, 15):
        if len(c) <= n:
            parts.append(f"{n}일 —")
            continue
        v = (c[-1] / c[-1 - n] - 1) * 100
        hit = n in th and v >= th[n]
        parts.append(f"{n}일 " + (f"*{v:+.0f}%*✔" if hit else f"{v:+.0f}%"))
    top = len(c) >= 15 and c[-1] >= max(c[-15:])
    return " · ".join(parts) + (" · 📈15일 고점" if top else "")


def release_info(code: str | None, start: dt.date) -> tuple[str, dt.date, dt.date]:
    """경고·위험 지정 종목: 첫 판단일(지정일 포함 10거래일째)과 가장 빠른 해제일, 15일 기준선."""
    days = [start]
    while len(days) < 10:
        days.append(next_bday(days[-1]))
    judge = days[-1]
    rel = next_bday(judge)
    txt = f"지정 {start:%m/%d} · 해제 빠르면 {rel:%m/%d} ({judge:%m/%d} 종가 판단)"
    hist = closes(code) if code else []
    if hist:
        # 판단일 기준 15거래일 전 종가 = 해제 조건 '15일 전 대비 +100% 미만' 의 기준
        cal = [d for d, _ in hist if d < start] + days
        if judge in cal and cal.index(judge) >= 15:
            base_d = cal[cal.index(judge) - 15]
            base = dict(hist).get(base_d)
            if base:
                txt += f" · 15일 조건: 종가 {base * 2:,.0f}원 미만 (현재 {hist[-1][1]:,.0f})"
    return txt, judge, rel


def ours() -> tuple[set, set]:
    """최근 10일 ⚡ 알림 종목, 모의 보유 종목 (장중 상태 캐시에서)."""
    alerted, held = set(), set()
    cut = (dt.datetime.now(KST) - dt.timedelta(days=10)).strftime("%Y%m%d")
    try:
        for ln in open(os.path.join(STATE_DIR, "signals.jsonl"), encoding="utf-8"):
            try:
                j = json.loads(ln)
            except Exception:
                continue
            if j.get("market") == "kr" and str(j.get("date") or "") >= cut:
                alerted.add(str(j.get("ticker") or "").zfill(6))
    except Exception:
        pass
    try:
        held = {str(k).zfill(6) for k in (json.load(open(os.path.join(STATE_DIR, "paper_book.json"))).get("positions") or {})}
    except Exception:
        pass
    return alerted, held


def _krx_closed(d: dt.date) -> bool:
    """주말·공휴일·거래소 휴장일(근로자의 날·연말 휴장). 2026-12-24 공시를 '12/25(금) 적용' 으로
    잘못 적은 일이 있어 공휴일을 반영한다. holidays 패키지가 없으면 주말만 본다."""
    if d.weekday() >= 5 or (d.month, d.day) in ((5, 1), (12, 31)):
        return True
    try:
        import holidays
        return d in holidays.KR(years=d.year)
    except Exception:
        return False


def next_bday(d: dt.date) -> dt.date:
    d += dt.timedelta(days=1)
    while _krx_closed(d):
        d += dt.timedelta(days=1)
    return d


def esc(s: str) -> str:                    # 텔레그램 Markdown(v1) 특수문자
    return re.sub(r"([_*`\[])", r"\\\1", s or "")


def build(items: list[dict]) -> tuple[list[str], dict]:
    alerted, held = ours()
    groups: dict = {}
    status: dict = {}
    for it in items:
        k = classify(it["t"])
        it["k"], it["code"] = k, code_of(it)
        groups.setdefault(k, []).append(it)
        if it["code"]:
            status.setdefault(it["code"], []).append({"k": k, "d": it["d"], "t": it["t"][:60]})
    ds = sorted({it["d"] for it in items})
    d0 = dt.date.fromisoformat(ds[-1]) if ds else dt.datetime.now(KST).date()
    wd = "월화수목금토일"
    late = any(str(it.get("tm", "")) >= "19:00" for it in items)
    head = (f"🚨 *KIND 시장경보* — {d0:%m/%d}({wd[d0.weekday()]}) 공시"
            + (f" · {next_bday(d0):%m/%d}({wd[next_bday(d0).weekday()]}) 적용" if late else ""))
    lines = [head, "_자동 수집 · 매매 전 KIND 원문 확인 · 등락률 1·3·5·15일, 굵게✔ = 다음 단계 요건 도달, 📈 = 15일 종가 최고가_", ""]

    def tag(code):
        return ("🔔" if code in alerted else "") + ("💼" if code in held else "")

    for k, label, icon, _ in CATS:
        g = groups.get(k) or []
        if not g:
            continue
        if k == "caution":
            by: dict = {}
            for it in g:
                by.setdefault(caution_reason(it["t"]), []).append(it)
            parts = " · ".join(f"{esc(r)} {len(v)}" for r, v in sorted(by.items(), key=lambda x: -len(x[1])))
            lines.append(f"{icon} *{label}* {len(g)} — {parts}")
            hits = [it for it in g if it["code"] and tag(it["code"])]
            if hits:
                lines.append("  " + " · ".join(f"{tag(it['code'])}{esc(it['nm'])}({esc(caution_reason(it['t']))})" for it in hits))
            lines.append("")
            continue
        if k == "hot":                       # 우선주 가격괴리율은 매일 반복 — 개수만
            gap = [it for it in g if "괴리율" in it["t"]]
            g2 = [it for it in g if "괴리율" not in it["t"]]
            lines.append(f"{icon} *{label}* {len(g2)}" + (f"  (우선주 가격괴리율 {len(gap)}건 생략)" if gap else ""))
            g = g2
        else:
            lines.append(f"{icon} *{label}* {len(g)}")
        if LEGEND.get(k):
            lines.append(f"_{LEGEND[k]}_")
        seen = set()
        for it in g:
            key = (it["nm"], it["code"])
            if key in seen:
                continue
            seen.add(key)
            nm = it["nm"]
            m = re.search(r"\(([^()]*우[A-Z0-9]?)\)\s*$", it["t"])
            if m:
                nm = m.group(1)
            mk = f" ({it['mk']})" if it.get("mk") else ""
            extra = ""
            if k == "hot":
                extra = " 예고" if "예고" in it["t"] else (" 연장" if "연장" in it["t"] else "")
            rr = rets(it["code"], k) if k in DETAIL else ""
            lines.append(f"• {tag(it['code'] or '')}{esc(nm)}{esc(mk)}{extra}" + (f" — {rr}" if rr else ""))
            if k in REL_KINDS:
                start = next_bday(dt.date.fromisoformat(it["d"]))
                txt, judge, rel = release_info(it["code"], start)
                lines.append(f"   ↳ {txt}")
                if it["code"]:
                    for e in status.get(it["code"], []):
                        if e["k"] == k and e["d"] == it["d"]:
                            e["start"], e["rel"] = start.isoformat(), rel.isoformat()
        lines.append("")
    if any(tag(c) for c in status):
        lines.append("🔔 최근 10일 ⚡알림 · 💼 모의 보유")
    return lines, status


def send(lines: list[str]) -> None:
    tok, chat = os.environ.get("TELEGRAM_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not tok or not chat:
        print("텔레그램 설정 없음"); return
    chunks, cur = [], ""
    for ln in lines:
        if len(cur) + len(ln) + 1 > 3800:
            chunks.append(cur); cur = ""
        cur += ln + "\n"
    if cur.strip():
        chunks.append(cur)
    for c in chunks:
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30,
                          data={"chat_id": chat, "text": c, "parse_mode": "Markdown", "disable_web_page_preview": "true"})
        if r.status_code != 200:   # 마크다운이 깨지면 기호를 빼고 평문으로
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=30,
                          data={"chat_id": chat, "text": re.sub(r"[*_\\]", "", c), "disable_web_page_preview": "true"})
        time.sleep(0.5)


def save_status(new: dict) -> None:
    p = os.path.join(KIND_DIR, "kind_status.json")
    try:
        cur = json.load(open(p))
    except Exception:
        cur = {}
    cut = f"{dt.datetime.now(KST).date() - dt.timedelta(days=30)}"
    for code, evs in new.items():
        old = cur.get(code) or []
        idx = {(e["k"], e["d"]): e for e in old}
        for e in evs:                       # 같은 공시가 다시 오면 새 필드(지정일·해제일)만 덧붙인다
            if (e["k"], e["d"]) in idx:
                idx[(e["k"], e["d"])].update({k: v for k, v in e.items() if v})
            else:
                old.append(e)
        cur[code] = [e for e in old if e["d"] >= cut]
    cur = {k: v for k, v in cur.items() if v}
    os.makedirs(KIND_DIR, exist_ok=True)
    json.dump(cur, open(p, "w"), ensure_ascii=False)


def main() -> int:
    raw = os.environ.get("KIND_ITEMS", "").strip()
    try:
        items = json.loads(raw) if raw else []
    except Exception as e:
        print(f"입력 해석 실패: {type(e).__name__}"); return 1
    if not items:
        print("항목 없음"); return 0
    lines, status = build(items)
    send(lines)
    save_status(status)
    print(f"KIND {len(items)}건 전송, 상태 {len(status)}종목")
    return 0


if __name__ == "__main__":
    sys.exit(main())
