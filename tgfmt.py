"""텔레그램 메시지 서식 — 모든 봇 공통 (HTML 모드).

텔레그램 본문 글자는 크기·색을 바꿀 수 없다. 그래서 위계를 이렇게 만든다.
  굵게      제목 · 종목명 · 핵심 숫자
  밑줄      행동이 필요한 값 (요건 도달, 해제일, 손절가)
  기울임    설명 · 범례 · 출처 (덜 중요한 글)
  고정폭    숫자 묶음 (가격·기준선)
  인용 블록  범례·세부 설명 (왼쪽 세로줄로 본문과 구분, 길면 접힘)
  빈 줄     항목 사이 — 휴대폰에서 덩어리가 보이게
  색 이모지  🟥🟧🟨🟩🟦 — 색 대신 단계·방향
크기·색이 꼭 필요한 표와 추이는 그림(차트 카드)으로 보낸다.

규칙: b·i·u·code·title·section·item 의 글자 인자는 평문으로 보고 이스케이프한다(H 는 그대로).
      quote·sub 는 이미 HTML 인 조각을 받는다 — 평문을 넣을 땐 esc() 로 감싼다.
공개 저장소(watching-you)와 비공개 저장소(common/tgfmt.py)에 같은 파일을 둔다 — 고치면 둘 다.
"""
from __future__ import annotations

import html as _html
import re
import time

import requests


class H(str):
    """이미 HTML 로 다듬어진 문자열 표시 — 다시 이스케이프하지 않는다."""


def esc(s) -> H:
    if isinstance(s, H):
        return s
    return H(_html.escape("" if s is None else str(s), quote=False))


def _wrap(tag: str, s, attr: str = "") -> H:
    return H(f"<{tag}{attr}>{esc(s)}</{tag}>")


def b(s) -> H: return _wrap("b", s)
def i(s) -> H: return _wrap("i", s)
def u(s) -> H: return _wrap("u", s)
def code(s) -> H: return _wrap("code", s)
def bu(s) -> H: return b(u(s))


def link(text, url: str) -> H:
    return H(f'<a href="{_html.escape(url, quote=True)}">{esc(text)}</a>')


def quote(s, expand: bool = False) -> H:
    """인용 블록. expand=True 면 접힌 채로 보낸다 (긴 범례·세부).
    s 는 HTML 로 본다 — 평문 조각은 호출부에서 esc() 를 거친다."""
    return H(f"<blockquote{' expandable' if expand else ''}>{s}</blockquote>")


DIV = H("━━━━━━━━━━━━━━")


def title(icon: str, text, sub=None) -> H:
    """메시지 머리: 굵은 제목 + 기울임 부제."""
    out = f"{icon} {b(text)}" if icon else str(b(text))
    if sub:
        out += f"\n{i(sub)}"
    return H(out)


def section(icon: str, label, n=None, note=None) -> H:
    """구획 제목: 🟥 투자경고 지정 · 5  (+ 기울임 한 줄 설명)"""
    out = f"{icon} {b(label)}" + (f" {b('· ' + str(n))}" if n is not None else "")
    if note:
        out += f"\n{i(note)}"
    return H(out)


def item(name, tags: str = "", meta=None) -> H:
    """항목 첫 줄: 🔔<b>이름</b>  <i>메타</i>"""
    return H(f"{tags}{b(name)}" + (f"  {i(meta)}" if meta else ""))


def bullets(label, items, icon: str = "", limit: int | None = None) -> H:
    """굵은 소제목 아래 한 줄에 하나씩:  <b>🆕 1시간 새 진입</b>\n• 제노 4위\n• …
    items 는 HTML 조각(이름을 굵게 등) 또는 평문. 빈 목록이면 빈 문자열."""
    items = [x for x in (items or []) if x]
    if limit:
        items = items[:limit]
    if not items:
        return H("")
    head = f"{icon} {b(label)}" if icon else str(b(label))
    return H(head + "\n" + "\n".join(f"• {x if isinstance(x, H) else esc(x)}" for x in items))


def join(*parts, sep: str = "\n\n") -> H:
    """빈 조각을 빼고 이어 붙인다."""
    return H(sep.join(str(p) for p in parts if p))


def sub(s, last: bool = False) -> H:
    """항목 아래 줄. s 는 HTML 로 본다 (평문 조각은 esc())."""
    return H(f"  {'└' if last else '├'} {s}")


def pct(v, nd: int = 0, hit: bool = False, sign: bool = True, unit: str = "%") -> H:
    """수익률 표기. hit=True 면 굵게+밑줄 (요건 도달)."""
    if v is None:
        return H("—")
    s = f"{v:+.{nd}f}{unit}" if sign else f"{v:.{nd}f}{unit}"
    return bu(s) if hit else esc(s)


def updown(v) -> str:
    """방향 색 이모지 (한국식: 오르면 빨강)."""
    if v is None:
        return "⚪"
    return "🔺" if v > 0 else ("🔽" if v < 0 else "⏺")


def md(text: str) -> H:
    """예전 Markdown(v1) 문구를 HTML 로: *굵게* _기울임_ `고정폭` (한 줄 안에서만).
    메시지 문구를 하나하나 고치지 않고도 HTML 로 보내기 위한 다리."""
    t = _html.escape(text or "", quote=False)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    t = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', t)
    t = re.sub(r"(?<![\w*])\*([^*\n]+?)\*(?![\w*])", r"<b>\1</b>", t)
    t = re.sub(r"(?<![\w])_([^_\n]+?)_(?![\w])", r"<i>\1</i>", t)
    return H(t)


def plain(s: str) -> str:
    """HTML 을 평문으로 (전송 실패 대비)."""
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"</?(b|i|u|s|code|pre|blockquote|tg-spoiler|a)[^>]*>", "", s)
    return _html.unescape(s)


_TAG = re.compile(r"<(/?)(b|i|u|s|code|pre|blockquote|tg-spoiler|a)(\s[^>]*)?>")


def _balance(piece: str, carry: list[str]) -> tuple[str, list[str]]:
    """조각 끝에 열린 태그를 닫고, 다음 조각 앞에 다시 열 태그 목록을 돌려준다."""
    stack = list(carry)
    for m in _TAG.finditer(piece):
        if m.group(1):
            for k in range(len(stack) - 1, -1, -1):
                if re.match(rf"<{m.group(2)}[\s>]", stack[k]):
                    del stack[k]
                    break
        else:
            stack.append(m.group(0))
    closing = "".join(f"</{re.match(r'<([a-z-]+)', t).group(1)}>" for t in reversed(stack))
    return piece + closing, stack


def chunks(text: str, limit: int = 3500) -> list[str]:
    """빈 줄(항목 경계)에서 자른다. 한 덩어리가 한도를 넘으면 줄 단위로 자르되
    열린 태그(굵게·인용 블록 등)는 조각마다 닫고 다음 조각에서 다시 연다."""
    raw, cur = [], ""
    for blk in re.split(r"\n{2,}", text):
        piece = blk if not cur else "\n\n" + blk
        if cur and len(cur) + len(piece) > limit and len(blk) <= limit:
            raw.append(cur)
            cur = blk
        else:                                   # 덩어리 자체가 크면 붙여 놓고 아래에서 줄 단위로 자른다
            cur += piece
        while len(cur) > limit:
            cut = cur.rfind("\n", 0, limit)
            cut = cut if cut > 0 else limit
            raw.append(cur[:cut])
            cur = cur[cut:].lstrip("\n")
    if cur.strip():
        raw.append(cur)
    out, carry = [], []
    for piece in raw:
        body, carry = _balance("".join(carry) + piece, [])
        out.append(body)
    return out


def send(tok: str, chat: str, text: str, log=print, preview: bool = False, **extra) -> bool:
    """HTML 메시지 보내기. 길면 나눠 보내고, 서식 오류면 같은 내용을 평문으로 다시 보낸다."""
    if not tok or not chat:
        log("텔레그램 설정 없음")
        return False
    ok = True
    for c in chunks(text):
        d = {"chat_id": chat, "text": c, "parse_mode": "HTML",
             "disable_web_page_preview": "false" if preview else "true", **extra}
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", data=d, timeout=30)
            if r.status_code != 200:
                log(f"텔레그램 HTML 실패 → 평문 재전송: {r.text[:160]}")
                d.pop("parse_mode")
                d["text"] = plain(c)
                r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", data=d, timeout=30)
            ok &= r.status_code == 200
        except Exception as e:  # noqa
            log(f"텔레그램 전송 실패: {type(e).__name__}")
            ok = False
        time.sleep(0.4)
    return ok


def cap(text: str, limit: int = 1000) -> str:
    """사진 설명(1024자 제한) — 빈 줄 경계에서 자른다."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n\n", 0, limit - 2)
    return (text[:cut] if cut > 0 else plain(text)[:limit - 2]) + "\n…"


def send_photo(tok: str, chat: str, path: str, caption: str = "", log=print) -> bool:
    if not tok or not chat:
        return False
    try:
        with open(path, "rb") as f:
            d = {"chat_id": chat, "caption": cap(caption), "parse_mode": "HTML"}
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendPhoto", data=d,
                              files={"photo": f}, timeout=60)
        if r.status_code != 200 and caption:
            log(f"사진 설명 HTML 실패 → 평문: {r.text[:160]}")
            with open(path, "rb") as f:
                r = requests.post(f"https://api.telegram.org/bot{tok}/sendPhoto",
                                  data={"chat_id": chat, "caption": plain(cap(caption))},
                                  files={"photo": f}, timeout=60)
        return r.status_code == 200
    except Exception as e:  # noqa
        log(f"사진 전송 실패: {type(e).__name__}")
        return False
