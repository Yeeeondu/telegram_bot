"""국내 테마 ETF 출시 알림 (지금은 사이버보안) — '논의·검토 중'은 빼고, 출시가 확정됐거나 실제 상장된 경우만.

매일 지난 실행 이후 국내 기사를 보고 Claude가 단계를 가림:
  확정 = 상장일이 정해짐 / 증권신고서 제출·효력 발생 / 운용사·거래소가 상장 예정을 공식 발표
  상장 = 실제로 거래소에 상장됨
같은 ETF는 단계마다 한 번씩만 보냄 (확정 때 한 번, 상장 때 한 번).
"""
import datetime as dt
import json
import re
import sys
import time

from common import html_escape, load_config, load_state, notify_error_once, save_state
from news import ask_claude_schema, dedupe, google_news, link, llm_available, send_long

SCHEMA = {"type": "object", "properties": {"etfs": {"type": "array", "items": {"type": "object", "properties": {
    "etf_name": {"type": "string", "description": "ETF 정식 이름 (예: 'KODEX ○○사이버보안'). 모르면 운용사+테마"},
    "manager": {"type": "string", "description": "운용사"},
    "stage": {"type": "string", "enum": ["확정", "상장", "기존", "논의"],
              "description": "확정: 새 ETF의 상장일 확정·증권신고서 제출/효력·공식 상장 예정 발표 / "
                             "상장: 새 ETF가 기사 시점 기준 최근에 처음 상장된 소식(신규 상장 당일·직후) / "
                             "기존: 예전에 이미 상장된 ETF의 수익률·순자산·자금 유입·마케팅·편입 변경 기사 / 논의: 검토·추진·계획·관측"},
    "listing_date": {"type": "string", "description": "상장(예정)일 YYYY-MM-DD, 모르면 빈칸"},
    "exchange": {"type": "string", "description": "상장 시장 (예: 한국거래소 유가증권시장)"},
    "index": {"type": "string", "description": "기초지수와 산출 기관 (기사에 있을 때만)"},
    "holdings": {"type": "array", "items": {"type": "string"},
                 "description": "구성 종목 (비중이 있으면 '안랩 15%'처럼). 기사에 있는 것만"},
    "holdings_count": {"type": "string", "description": "편입 종목 수 (기사에 있을 때만)"},
    "fee": {"type": "string", "description": "총보수 (기사에 있을 때만)"},
    "notes": {"type": "string", "description": "투자 포인트·운용 방식 등 기사에 나온 핵심 한두 문장 (사실만)"},
    "ids": {"type": "array", "items": {"type": "integer"}, "description": "근거 기사 번호"}},
    "required": ["etf_name", "stage", "ids"]}}}, "required": ["etfs"]}


def norm(name):
    return re.sub(r"\W+", "", name.lower())


def run_topic(t, st, hours):
    items = []
    for q in t["queries"]:
        try:
            items += google_news(q, "ko", hours)
        except Exception as e:  # noqa: BLE001
            print(f"기사 실패 {q}: {e}", file=sys.stderr)
        time.sleep(1.2)
    kw = re.compile(t["must"], re.I)
    etf = re.compile(r"ETF|상장지수|\b(KODEX|TIGER|ACE|RISE|SOL|PLUS|KIWOOM|HANARO|TIMEFOLIO|KoAct|BNK|WON|1Q|UNICORN|FOCUS|TRUSTON|마이티|에셋플러스)\b", re.I)
    items = [i for i in dedupe(items) if kw.search(i["title"] + " " + i["desc"]) and etf.search(i["title"] + " " + i["desc"])]
    if not items:
        print(f"{t['name']}: 관련 기사 없음")
        return
    sent = st.setdefault("sent", {})
    lines = [f"[{k}] ({i['source']}, {i['date']:%m/%d}) {i['title']} — {i['desc'][:300]}" for k, i in enumerate(items[:60])]
    res = ask_claude_schema(
        f"국내 {t['name']} 관련 ETF 기사들이다. 국내(한국거래소)에 상장되는 {t['name']} 테마 ETF를 ETF별로 정리하라.\n"
        "단계 판단은 엄격하게: 상장일이 정해졌거나, 증권신고서를 냈거나, 운용사·거래소가 '○일 상장'을 공식 발표했으면 '확정'. "
        "새 ETF가 '오늘·이번 주 신규 상장'처럼 처음 상장된 소식이면 '상장'(listing_date 필수). "
        "이미 예전에 상장돼 있던 ETF의 수익률·순자산·자금 유입·순위·홍보 기사는 '기존'이다 — 상장 소식이 아니다. "
        "'추진·검토·준비 중·출시 예정(날짜 없음)·관측'은 '논의'.\n"
        "숫자·종목·날짜는 기사에 있는 것만. 지어내지 마라. 같은 ETF를 다룬 기사는 하나로 묶어라.\n"
        f"[이미 보낸 것 — 같은 ETF·같은 단계면 다시 넣지 마라]\n{json.dumps(sent, ensure_ascii=False)}\n\n" + "\n".join(lines),
        SCHEMA, max_tokens=4000, name="etfs")
    for e in res.get("etfs", []):
        if e.get("stage") not in ("확정", "상장"):
            continue
        ld = e.get("listing_date") or ""
        try:
            days = (dt.date.today() - dt.date.fromisoformat(ld)).days if ld else None
        except ValueError:
            days = None
        if e["stage"] == "상장" and (days is None or days > 14):   # 상장일이 없거나 2주보다 오래됐으면 신규 상장 소식이 아님
            print(f"건너뜀(신규 상장 아님): {e['etf_name']} {ld}")
            continue
        if e["stage"] == "확정" and days is not None and days > 0:   # 예정일이 이미 지났으면 확정 소식이 아님
            continue
        key = norm(e["etf_name"])
        if not key or e["stage"] in sent.get(key, {}):
            continue
        if not e.get("holdings"):   # 구성 종목이 기사에 없으면 ETF 이름으로 한 번 더 찾아봄
            try:
                more = google_news(f'"{e["etf_name"]}" 편입 OR 구성종목 OR 담는다 OR 투자', "ko", 24 * 30)[:15]
                if more:
                    extra = ask_claude_schema(
                        f"'{e['etf_name']}' ETF 기사들이다. 구성 종목(비중), 편입 종목 수, 기초지수, 총보수가 있으면 뽑아라. 없으면 빈칸.\n"
                        + "\n".join(f"- {m['title']} — {m['desc'][:300]}" for m in more),
                        {"type": "object", "properties": {"holdings": SCHEMA["properties"]["etfs"]["items"]["properties"]["holdings"],
                                                          "holdings_count": {"type": "string"}, "index": {"type": "string"},
                                                          "fee": {"type": "string"}}},
                        max_tokens=1500, name="holdings")
                    for k in ("holdings", "holdings_count", "index", "fee"):
                        if extra.get(k) and not e.get(k):
                            e[k] = extra[k]
            except Exception as err:  # noqa: BLE001
                print(f"구성 종목 추가 검색 실패: {err}", file=sys.stderr)
        head = "🚀 상장" if e["stage"] == "상장" else "📌 출시 확정"
        out = [f"{t['icon']} <b>{html_escape(t['name'])} ETF {head}</b>",
               f"<b>{html_escape(e['etf_name'])}</b>" + (f" ({html_escape(e['manager'])})" if e.get("manager") else "")]
        if e.get("listing_date"):
            out.append(f"• {'상장일' if e['stage'] == '상장' else '상장 예정일'}: {html_escape(e['listing_date'])}"
                       + (f" · {html_escape(e['exchange'])}" if e.get("exchange") else ""))
        if e.get("index"):
            out.append(f"• 기초지수: {html_escape(e['index'])}")
        if e.get("holdings"):
            cnt = f" (총 {html_escape(e['holdings_count'])})" if e.get("holdings_count") else ""
            out.append(f"• 구성 종목{cnt}: {html_escape(', '.join(e['holdings'][:15]))}")
        else:
            out.append("• 구성 종목: 기사에서 확인 안 됨 (운용사 상품 페이지·투자설명서 공개 후 확인 필요)")
        if e.get("fee"):
            out.append(f"• 총보수: {html_escape(e['fee'])}")
        if e.get("notes"):
            out.append(f"• {html_escape(e['notes'])}")
        refs = [items[i] for i in e.get("ids", []) if isinstance(i, int) and 0 <= i < len(items)][:3]
        if refs:
            out.append("기사: " + " · ".join(link(r["title"][:60], r["link"]) for r in refs))
        send_long("\n".join(out))
        sent.setdefault(key, {})[e["stage"]] = dt.date.today().isoformat()
        save_state("etf_watch", st)


def main():
    cfg = load_config().get("etf_watch", {})
    if not llm_available():
        print("ANTHROPIC_API_KEY 없음 → 중단")
        return
    st = load_state("etf_watch")
    now = dt.datetime.now(dt.timezone.utc)
    last = st.get("last_run")
    # 지난 실행 이후 전부 (첫 실행은 최근 2주 — 이미 확정된 건이 있으면 바로 알려 줌)
    hours = 24 * 14 if not last else min(24 * 7, max(26, (now - dt.datetime.fromisoformat(last)).total_seconds() / 3600 + 2))
    try:
        for t in cfg.get("topics", []):
            run_topic(t, st, hours)
    except Exception as e:
        notify_error_once("ETF 출시 알림", e)
        raise
    st["last_run"] = now.isoformat()
    save_state("etf_watch", st)


if __name__ == "__main__":
    main()
