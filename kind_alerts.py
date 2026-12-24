"""KIND 시장경보·시장조치 → Intraday trading 텔레그램 (kind-alerts.yml, 호스티드).

입력(KIND_ITEMS): 비공개 저장소의 VM(kind/kind_poll.py)이 KIND 에서 모은 공시 목록(JSON). KIND 는 호스티드 러너에
403 이라 VM 이 받아 dispatch 입력으로 넘긴다. 내용은 공개 거래소 공시뿐이다.

하는 일
  1) 유형별로 묶어 보낸다 — 위험·정지·경고(지정/예고/재지정)·단기과열은 종목마다 1·5·15일 등락률(KRX 요건 창)을,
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


def closes(code: str, n: int = 40) -> list[float]:
    try:
        r = requests.get("https://fchart.stock.naver.com/sise.nhn", headers=UA, timeout=8,
                         params={"symbol": code, "timeframe": "day", "count": n, "requestType": "0"})
        out = []
        for d in re.findall(r'data="([^"]+)"', r.text):
            p = d.split("|")
            if len(p) >= 5 and p[4] not in ("", "0"):
                out.append(float(p[4]))
        return out
    except Exception:
        return []


def rets(code: str | None) -> str:
    """1·5·15일 등락률 — 투자경고 지정 요건(5일 60%·15일 100% 등)을 가늠하는 창."""
    if not code:
        return ""
    c = closes(code)
    if len(c) < 2:
        return ""
    def r(n):
        return f"{(c[-1] / c[-1 - n] - 1) * 100:+.0f}%" if len(c) > n else "—"
    return f"1일 {r(1)} · 5일 {r(5)} · 15일 {r(15)}"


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
    lines = [head, "_자동 수집 · 매매 전 KIND 원문 확인 · 등락률 = 1·5·15일 (경고 요건 창)_", ""]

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
            rr = rets(it["code"]) if k in DETAIL else ""
            lines.append(f"• {tag(it['code'] or '')}{esc(nm)}{esc(mk)}{extra}" + (f" — {rr}" if rr else ""))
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
        keys = {(e["k"], e["d"]) for e in old}
        old += [e for e in evs if (e["k"], e["d"]) not in keys]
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
