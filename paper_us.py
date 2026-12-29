"""미국 모의 자동주문 (2026-12-21~).

한국 모의 자동주문(paper.py)과 같은 규칙으로 미국 상승 급변 알림에 모의계좌 주문을 낸다.
  매수: 상승 급변 알림과 동시에 지정가 (모의투자 해외주식은 지정가 00 만 받는다 — KIS 공식 예제
        examples_llm/overseas_stock/order). 체결되도록 현재가 +US_LIMIT_SLIP_PCT% 에 낸다.
  청산: 익절 +TAKE_PROFIT_PCT% · 손절 진입가 −STOP_SD×일간σ(없으면 고정 %) · 시간청산 T+HOLD_DAYS
        (미국 영업일, 14:45 ET 이후 — 오후는 1시간 단발 스캔이라 15:00 ET 회차가 장중 마지막).
        매도도 지정가 — 현재가 −US_LIMIT_SLIP_PCT%. 오전(09:30~12:25 ET)은 60초, 오후는 1시간마다 확인한다.
  장부: state/paper_book_us.json (한국 장부와 따로). 미국 장중 잡의 캐시(intraday-us-*)에 실린다.

전에는 미국 알림이 새벽이라 버튼 승인을 할 수 없어 로깅만 했다. 10/23 부터 한국이 자동주문으로 바뀌었고,
12/21 상시모의투자를 '국내+해외' 로 재신청하면서 미국도 같은 방식으로 표본을 쌓는다.

토큰·해시키·헤더·계좌 주문불가(40910000) 판정은 paper.PaperKIS 를 그대로 쓴다.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
from zoneinfo import ZoneInfo

import paper as P

ET = ZoneInfo("America/New_York")
EXCG = {"NAS": "NASD", "NYS": "NYSE", "AMS": "AMEX", "NASD": "NASD", "NYSE": "NYSE", "AMEX": "AMEX"}
TR_BUY, TR_SELL = "VTTT1002U", "VTTT1001U"      # 모의 미국 매수 / 매도
TR_BAL, TR_PSA = "VTTS3012R", "VTTS3007R"       # 모의 해외 잔고 / 매수가능금액


def book_path(state_dir: str) -> str:
    return os.path.join(state_dir, "paper_book_us.json")


def load_book(state_dir: str) -> dict:
    try:
        b = json.load(open(book_path(state_dir)))
    except Exception:
        b = {}
    b.setdefault("positions", {}); b.setdefault("closed", []); b.setdefault("_notes", {})
    return b


def save_book(state_dir: str, bk: dict, log=print) -> None:
    try:
        os.makedirs(state_dir, exist_ok=True)
        json.dump(bk, open(book_path(state_dir), "w"), ensure_ascii=False)
    except Exception as e:
        log(f"미국 장부 저장 실패: {type(e).__name__}")


def _px(x: float) -> str:
    """해외 주문단가 문자열 — $1 이상은 센트, 미만은 소수 넷째 자리."""
    return f"{x:.2f}" if x >= 1 else f"{x:.4f}"


def _rnd(x: float) -> float:
    return round(x, 2) if x >= 1 else round(x, 4)


def _get(pk, path: str, tr: str, params: dict, what: str):
    """모의 GET — 초당 거래건수 초과(EGW00201)는 잠깐 쉬고 다시 (모의 서버 한도가 빡빡하다, 12/21 점검에서 확인)."""
    for a in range(4):
        r = P.http("get", f"{P.PAPER_BASE}{path}", timeout=15, params=params, headers=pk._headers(tr))
        try:
            j = r.json()
        except Exception:
            j = {}
        if str(j.get("msg_cd") or "") in P.THROTTLE and a < 3:
            time.sleep(1.1 * (a + 1)); continue
        if str(j.get("msg_cd") or "") in P.TOKEN_DEAD and a == 0:
            pk._clear_token(); continue
        return r, j
    return r, j


class PaperOS:
    """해외주식 모의 주문·잔고. 인증과 실패 처리는 paper.PaperKIS 를 빌려 쓴다."""

    def __init__(self, pk: "P.PaperKIS"):
        self.pk = pk
        self.last_err = ""
        self._bal: tuple[float, dict | None] = (0.0, None)

    def order(self, excd: str, symb: str, qty: int, side: str, price: float,
              _retry: bool = False, _throttle: int = 0) -> dict | None:
        pk = self.pk
        if qty < 1 or price <= 0:
            return None
        b = pk.blocked()
        if b:
            self.last_err = f"모의계좌 주문 불가({b.get('code')}) — 오늘은 주문을 보내지 않습니다"
            return None
        body = {"CANO": pk.cano, "ACNT_PRDT_CD": pk.prod, "OVRS_EXCG_CD": EXCG.get(excd, excd),
                "PDNO": symb, "ORD_QTY": str(int(qty)), "OVRS_ORD_UNPR": _px(price),
                "CTAC_TLNO": "", "MGCO_APTM_ODNO": "", "SLL_TYPE": "" if side == "buy" else "00",
                "ORD_SVR_DVSN_CD": "0", "ORD_DVSN": "00"}
        hk = pk._hashkey(body)
        try:
            r = P.http("post", f"{P.PAPER_BASE}/uapi/overseas-stock/v1/trading/order", timeout=20, json=body,
                       headers=pk._headers(TR_BUY if side == "buy" else TR_SELL, {"hashkey": hk} if hk else None))
            j = r.json()
        except Exception as e:
            # 응답을 못 받았을 뿐 주문이 들어갔을 수 있다 — 중복을 피하려고 다시 보내지 않는다
            self.last_err = f"통신 실패 {type(e).__name__} — 재전송 안 함 (다음 잔고 확인 때 정리)"
            pk.log(f"미국 모의 주문 통신 실패 [{symb}]: {type(e).__name__}")
            return None
        if r.status_code != 200 or str(j.get("rt_cd", "1")) != "0":
            mc = str(j.get("msg_cd") or "")
            if mc in P.TOKEN_DEAD and not _retry:
                pk._clear_token()
                return self.order(excd, symb, qty, side, price, _retry=True)
            if mc in P.THROTTLE and _throttle < 3:
                time.sleep(1.0 + _throttle)
                return self.order(excd, symb, qty, side, price, _retry=_retry, _throttle=_throttle + 1)
            self.last_err = pk._fail(f"미국 주문({side})", r, j)
            if P.account_dead(mc, str(j.get("msg1") or "")):
                pk._set_block(mc, str(j.get("msg1") or ""))
            return None
        o = j.get("output") or {}
        return {"ord_no": o.get("ODNO") or "", "tmd": o.get("ORD_TMD") or ""}

    def balance(self, max_age: float = 0.0) -> dict | None:
        """{심볼: {qty, sellable, avg, now, excd}}. 모의는 거래소별로 따로 물어야 한다(NASD/NYSE/AMEX).
        하나라도 실패하면 None (모르면 모른다고 — 호출부가 '잔고 없음' 으로 오해하지 않게)."""
        ts, cached = self._bal
        if max_age and cached is not None and time.time() - ts < max_age:
            return cached
        pk, out = self.pk, {}
        for ex in ("NASD", "NYSE", "AMEX"):
            try:
                r, j = _get(pk, "/uapi/overseas-stock/v1/trading/inquire-balance", TR_BAL,
                            {"CANO": pk.cano, "ACNT_PRDT_CD": pk.prod, "OVRS_EXCG_CD": ex,
                             "TR_CRCY_CD": "USD", "CTX_AREA_FK200": "", "CTX_AREA_NK200": ""}, "잔고")
            except Exception as e:
                pk.log(f"미국 모의 잔고 조회 실패({ex}): {type(e).__name__}")
                return None
            if r.status_code != 200 or str(j.get("rt_cd", "1")) != "0":
                pk._fail(f"미국 잔고({ex})", r, j)
                return None
            for o in j.get("output1") or []:
                q = int(float(o.get("ovrs_cblc_qty") or 0))
                if q <= 0:
                    continue
                out[str(o.get("ovrs_pdno") or "").upper()] = {
                    "qty": q, "sellable": int(float(o.get("ord_psbl_qty") or 0)),
                    "avg": float(o.get("pchs_avg_pric") or 0), "now": float(o.get("now_pric2") or 0),
                    "excd": str(o.get("ovrs_excg_cd") or ex)}
            time.sleep(0.6)
        self._bal = (time.time(), out)
        return out

    def buy_power(self, excd: str = "NAS", symb: str = "AAPL", price: float = 100.0) -> float | None:
        """주문가능 외화(달러). 실패하면 None."""
        pk = self.pk
        try:
            r, j = _get(pk, "/uapi/overseas-stock/v1/trading/inquire-psamount", TR_PSA,
                        {"CANO": pk.cano, "ACNT_PRDT_CD": pk.prod, "OVRS_EXCG_CD": EXCG.get(excd, excd),
                         "OVRS_ORD_UNPR": _px(price), "ITEM_CD": symb}, "매수가능")
        except Exception:
            return None
        if r.status_code != 200 or str(j.get("rt_cd", "1")) != "0":
            pk._fail("미국 매수가능금액", r, j)
            return None
        o = j.get("output") or {}
        for k in ("ord_psbl_frcr_amt", "ovrs_ord_psbl_amt", "frcr_ord_psbl_amt1"):
            try:
                v = float(o.get(k) or 0)
            except (TypeError, ValueError):
                v = 0.0
            if v > 0:
                return v
        return 0.0


def _today_et() -> str:
    return dt.datetime.now(ET).strftime("%Y%m%d")


def auto_buy(pos: PaperOS, bk: dict, picks: list[dict], cfg: dict, log=print) -> list[str]:
    """상승 급변 알림 종목을 바로 지정가 매수. 결과 문장 목록."""
    held = bk["positions"]
    cap = int(cfg.get("MAX_POSITIONS_US", 40) or 0)
    usd = float(cfg.get("PAPER_ORDER_USD", 4300) or 0)
    slip = float(cfg.get("US_LIMIT_SLIP_PCT", 1.0) or 0) / 100
    today = _today_et()
    notes = bk.setdefault("_notes", {})
    out = []
    for p in picks:
        sym = str(p.get("ticker") or "").upper()
        if not sym or sym in held:
            continue
        if cap and len(held) >= cap:
            if notes.get("cap") != today:
                notes["cap"] = today
                out.append(f"동시 보유 한도({cap}종목)에 걸렸습니다 — 기존 포지션이 정리되면 다시 받습니다 "
                           "(오늘은 같은 사유로 건너뛰는 주문을 더 알리지 않습니다)")
            continue
        last = float(p.get("last") or 0)
        excd = str(p.get("excd") or "NAS")
        if last <= 0:
            continue
        lim = _rnd(last * (1 + slip))
        qty = int(usd // lim)
        if qty < 1:
            log(f"미국 자동주문 건너뜀 — 1주 가격이 건당 금액보다 큼 [{sym}]")
            continue
        bp = pos.buy_power(excd, sym, lim)
        if bp is not None and bp < qty * lim:
            q2 = int(bp * 0.98 // lim)
            if q2 < 1:
                if notes.get("cash") != today:
                    notes["cash"] = today
                    out.append(f"💸 주문가능 외화 ${bp:,.0f} — {sym} 1주(${lim:,.2f})도 못 삽니다 "
                               "(오늘은 같은 사유로 건너뛰는 주문을 더 알리지 않습니다)")
                continue
            qty = q2
        pos.last_err = ""
        o = pos.order(excd, sym, qty, "buy", lim)
        if not o:
            if pos.pk.blocked():
                n = pos.pk.block_notice()
                if n:
                    out.append(n)
                break
            out.append(f"❌ *{sym}* {qty:,}주 @ ${lim:,.2f} 주문 실패\n{pos.last_err or '사유 불명'}")
            continue
        sd = float(p.get("sd_daily") or 0.0)
        stop, src = P.stop_for(last, sd, cfg)
        tp_pct = float(cfg.get("TAKE_PROFIT_PCT", 0) or 0)
        tgt = last * (1 + tp_pct / 100) if tp_pct > 0 else 0.0
        held[sym] = {"name": p.get("name") or sym, "excd": excd, "qty": qty, "entry": last, "limit": lim,
                     "sd": sd, "stop": stop, "stop_src": src, "target": tgt, "entry_date": today,
                     "entry_ts": time.time(), "odno": o.get("ord_no"), "pct_at_alert": p.get("pct"),
                     "pur": p.get("pur")}
        tp_txt = f"익절 ${tgt:,.2f}" if tgt else "익절 없음"
        out.append(f"✅ *{sym}* 매수 접수 _지정가_\n"
                   f"`{qty:,}주 × ${lim:,.2f} ≈ ${qty * lim:,.0f}`\n"
                   f"_{tp_txt} · 손절 ${stop:,.2f} ({src}) · T+{cfg.get('HOLD_DAYS', 5)} 시간청산_")
    return out


def _held_days(entry_date: str) -> int:
    return P.weekdays_between(entry_date, dt.datetime.now(ET).date())


def check_exits(pos: PaperOS, bk: dict, price_fn, cfg: dict, log=print) -> list[str]:
    """익절·손절·시간청산. 잔고에 안 잡힌 매수는 유예 뒤 '미체결' 로 정리. 결과 문장 목록."""
    held = bk["positions"]
    if not held:
        return []
    msgs = []
    bal = pos.balance(max_age=120)
    grace = float(cfg.get("SETTLE_GRACE_SEC", 600))
    now = dt.datetime.now(ET)
    hm = now.hour * 60 + now.minute
    tp_pct = float(cfg.get("TAKE_PROFIT_PCT", 0) or 0)
    hold = int(cfg.get("HOLD_DAYS", 5))
    slip = float(cfg.get("US_LIMIT_SLIP_PCT", 1.0) or 0) / 100
    rt = float(cfg.get("ROUND_TRIP_PCT_US", 0.25) or 0)
    for sym, p in list(held.items()):
        b = (bal or {}).get(sym) if bal is not None else None
        if bal is not None and b is None:
            if time.time() - float(p.get("entry_ts") or 0) > grace:
                held.pop(sym, None)
                bk["closed"].append({**p, "_code": sym, "exit_reason": "매수 미체결", "exit_ts": int(time.time())})
                msgs.append(f"⚠️ *{sym}* 지정가 매수가 {grace / 60:.0f}분 안에 잔고에 잡히지 않아 장부에서 지웠습니다 (미체결)")
            continue
        if b:
            if b.get("avg"):
                if abs(float(p.get("entry") or 0) - b["avg"]) > 1e-9 and not p.get("_filled"):
                    p["entry"] = b["avg"]
                    p["stop"], p["stop_src"] = P.stop_for(b["avg"], float(p.get("sd") or 0.0), cfg)
                    if tp_pct > 0:
                        p["target"] = b["avg"] * (1 + tp_pct / 100)
                p["_filled"] = True
            p["qty"] = b["qty"]
        q = price_fn(p.get("excd") or "NAS", sym)
        px = float((q or {}).get("last") or 0)
        if px <= 0:
            continue
        ent = float(p.get("entry") or 0)
        days = _held_days(str(p.get("entry_date") or _today_et()))
        reason = ""
        if p.get("stop") and px <= float(p["stop"]):
            reason = "손절"
        elif p.get("target") and px >= float(p["target"]):
            reason = "익절"
        elif days >= hold and (hm >= int(cfg.get("US_TIME_EXIT_MIN", 14 * 60 + 45)) or days > hold):
            reason = "시간청산"
        if not reason:
            continue
        sell_q = int((b or {}).get("sellable") or p.get("qty") or 0)
        if sell_q <= 0:
            log(f"{sym} {reason} 대상이지만 매도 가능 수량 0 — 체결 대기 중으로 보고 건너뜀")
            continue
        pos.last_err = ""
        o = pos.order(p.get("excd") or "NAS", sym, sell_q, "sell", _rnd(px * (1 - slip)))
        if not o:
            if pos.pk.blocked():
                n = pos.pk.block_notice()
                if n:
                    msgs.append(n)
                continue
            last = float(p.get("_fail_note_ts") or 0)
            if time.time() - last >= 1800:
                p["_fail_note_ts"] = time.time()
                msgs.append(f"⚠️ *{sym}* {reason} 주문 실패 — 다음 회차에 다시 시도 (같은 알림은 30분에 한 번)\n{pos.last_err}")
            continue
        ret = (px / ent - 1) * 100 if ent else float("nan")
        held.pop(sym, None)
        bk["closed"].append({**p, "_code": sym, "sold_qty": sell_q, "exit": px, "exit_reason": reason,
                             "exit_ts": int(time.time()), "exit_date": _today_et(), "held_days": days,
                             "ret_pct": round(ret, 2), "ret_net_pct": round(ret - rt, 2)})
        icon = "🟢" if ret >= 0 else "🔻"
        msgs.append(f"{icon} *{sym}* {reason} *{ret - rt:+.1f}%* _비용 차감_\n"
                    f"`${ent:,.2f} → ${px:,.2f} × {sell_q:,}주` _세전 {ret:+.1f}% · 보유 {days}일_")
    return msgs
