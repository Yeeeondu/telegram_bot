"""pv magazine 새 기사 제목·링크 (매일 아침).

피드(https://www.pv-magazine.com/feed/)는 한 페이지에 10건이라, 지난 발송 이후 글이 다 나올 때까지 여러 페이지를 읽음.
제목은 Haiku로 한국어로 옮기고, 원문 제목은 링크 아래 작게 붙임.
"""
import datetime as dt
import re
import sys
import time

from common import html_escape, load_config, load_state, notify_error_once, save_state, send_message
from news import ask_claude_schema, fetch_rss, llm_available

FEED = "https://www.pv-magazine.com/feed/"


def collect(since, max_pages=10):
    items, seen = [], set()
    for p in range(1, max_pages + 1):
        got = fetch_rss(FEED if p == 1 else f"{FEED}?paged={p}")
        if not got:
            break
        for x in got:
            if x["link"] in seen or not x["date"]:
                continue
            seen.add(x["link"])
            if x["date"] > since:
                items.append(x)
        if min(x["date"] for x in got if x["date"]) <= since:
            break
        time.sleep(1)
    return sorted(items, key=lambda x: x["date"])


def translate(titles, model):
    if not titles or not llm_available():
        return titles
    try:
        res = ask_claude_schema(
            "태양광·에너지 전문지 기사 제목들을 자연스러운 한국어 제목으로 옮겨라. 회사명·제품명은 원어 그대로 두고, "
            "단위(MW, GWh 등)와 숫자는 유지. 순서와 개수를 그대로.\n\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(titles)),
            {"type": "object", "properties": {"ko": {"type": "array", "items": {"type": "string"}}}, "required": ["ko"]},
            max_tokens=4000, model=model, name="translate")
        ko = [re.sub(r"^\s*\d+\s*[.)]\s*", "", k).strip() for k in res.get("ko", [])]   # 앞에 붙는 "0. " 번호 제거
        return ko if len(ko) == len(titles) else titles
    except Exception as e:  # noqa: BLE001
        print(f"번역 실패: {e}", file=sys.stderr)
        return titles


def main():
    cfg = load_config().get("pvmag", {})
    st = load_state("pvmag")
    now = dt.datetime.now(dt.timezone.utc)
    since = dt.datetime.fromisoformat(st["last"]) if st.get("last") else now - dt.timedelta(hours=24)
    try:
        items = collect(since)
    except Exception as e:
        notify_error_once("pv magazine", e)
        raise
    if not items:
        print("새 기사 없음")
        return
    ko = translate([x["title"] for x in items], cfg.get("model", "claude-haiku-5-5"))
    kst = dt.timezone(dt.timedelta(hours=9))
    head = f"☀️ <b>pv magazine 새 기사</b> {now.astimezone(kst):%m/%d} ({len(items)}건)"
    lines = []
    for x, k in zip(items, ko):
        en = "" if k == x["title"] else f"\n   <i>{html_escape(x['title'])}</i>"
        lines.append(f"• <a href=\"{html_escape(x['link'])}\">{html_escape(k)}</a>{en}")
    cur = head
    for ln in lines:
        if len(cur) + len(ln) + 1 > 3900:
            send_message(cur, silent=True, limit=None)
            time.sleep(1.2)
            cur = head + " (이어서)"
        cur += "\n" + ln
    send_message(cur, silent=True, limit=None)
    st["last"] = max(x["date"] for x in items).isoformat()
    save_state("pvmag", st)


if __name__ == "__main__":
    main()
