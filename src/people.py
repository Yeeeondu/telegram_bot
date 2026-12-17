"""매일 06:00 — 지난 24시간 동안 관심 인물들이 AI·주식시장에 대해 직접 한 말·글(인터뷰·연설·메모·SNS)만 링크 (없으면 안 보냄).
이미 보낸 자리(같은 인터뷰·같은 메모)는 45일 동안 다시 보내지 않음. 포트폴리오 변동·해석 기사는 뺌."""
import datetime as dt
import html
import json
import re
import sys

from common import html_escape, load_config, load_state, save_state
from news import (link_ko, translate_titles, ask_claude_json, dedupe, fetch_rss, google_news, link,
                  llm_available, send_long)

SYSTEM = ("너는 투자 리서치 비서다. 뉴스 제목·요약만 보고, 해당 인물 '본인'이 직접 한 말·글을 전하는 기사만 고른다. "
          "애매하면 뺀다. 아무것도 고르지 않는 것이 정답인 날이 많다.")

# 발언이 아닌 기사(포트폴리오 변동·13F·부동산·자선·소송 등)는 처음부터 뺌
NOT_REMARK = re.compile(
    r"13F|\bstake\b|portfolio|holdings?\b|\bposition|\bbought\b|\bbuys?\b|\bsold\b|\bsells?\b|\bdumps?\b|"
    r"\btrims?\b|\badds?\b.*shares|\bshares of\b|\bfund(s)? (sold|bought)|\bduplex|mansion|penthouse|apartment|"
    r"\bhome\b|real estate|property|donat|philanthrop|lawsuit|\bsues?\b|net worth|richest|"
    r"포트폴리오|지분|매수|매도|사들|팔아|처분|담았|부동산|저택|기부", re.I)
# 본인이 말한 자리라는 표시 — 이게 있으면 '매수·buy' 같은 단어가 있어도 거르지 않음 ("최고의 매수 기회" 같은 발언)
SPOKE = re.compile(r"\bsays?\b|\bsaid\b|\btells?\b|\btold\b|interview|podcast|\bwarns?\b|\bcalls?\b|letter|memo|"
                   r"speech|remarks?|\bon (cnbc|bloomberg|fox|x)\b|keynote|panel|conference|"
                   r"말했|밝혔|강조|언급|인터뷰|팟캐스트|출연|경고|서한|메모|연설|\u201c|\"", re.I)


def is_noise(title):
    return bool(NOT_REMARK.search(title)) and not SPOKE.search(title)


def youtube_items(person, hours):
    """유튜브에서 이 인물이 나온 최근 인터뷰·팟캐스트 (8분 이상, 제목·채널에 이름이 있는 것)."""
    from youtube import search
    en = next((q["q"] for q in person.get("queries", []) if q.get("lang", "en") == "en"), "").replace('"', "")
    en = re.sub(r"\(.*?\)", "", en).strip()
    if not en:
        return []
    last = en.split()[-1].lower()
    out, now = [], dt.datetime.now(dt.timezone.utc)
    for q in (f"{en} interview", f"{en} podcast"):
        try:
            vids = search(q)
        except Exception as e:  # noqa: BLE001
            print(f"{person['name']} 유튜브 검색 실패: {e}", file=sys.stderr)
            continue
        for v in vids:
            m = re.search(r"(\d+)\s*(minute|hour|day|분|시간|일)", v.get("when") or "")
            if not m:
                continue
            n, unit = int(m.group(1)), m.group(2)
            age_h = n / 60 if unit in ("minute", "분") else n if unit in ("hour", "시간") else n * 24
            if age_h > hours or (v.get("minutes") or 0) < 8:
                continue
            if last not in (v["title"] + " " + v.get("channel", "")).lower():
                continue
            out.append({"title": v["title"], "link": f"https://www.youtube.com/watch?v={v['id']}",
                        "source": f"YouTube · {v.get('channel', '')}", "desc": v.get("desc", ""),
                        "date": now - dt.timedelta(hours=age_h)})
    return out


def collect(person, hours=26):
    items = youtube_items(person, hours)
    for q in person.get("queries", []):
        try:
            items += google_news(q["q"], q.get("lang", "en"), hours)
        except Exception as e:  # noqa: BLE001
            print(f"{person['name']} {q}: {e}", file=sys.stderr)
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    for f in person.get("feeds", []):
        try:
            items += [i for i in fetch_rss(f) if not i["date"] or i["date"] >= cutoff]
        except Exception as e:  # noqa: BLE001
            print(f"{person['name']} {f}: {e}", file=sys.stderr)
    return dedupe(items)[:40]


def pick_with_llm(bundle, topic_hint, already):
    """API 키가 있을 때: 본인 발언 기사만 고르고, 이미 보낸 발언과 같은 내용은 뺌 (요약은 보내지 않음)."""
    payload = [{"person": name, "articles": [
        {"id": k, "title": i["title"], "source": i["source"], "snippet": i["desc"][:200]}
        for k, i in enumerate(items)]} for name, items in bundle.items() if items]
    prompt = (f"인물별 지난 24시간 뉴스 목록이다. 각 인물 '본인'이 '{topic_hint}'에 대해 직접 한 말·글을 전하는 기사만 골라라.\n"
              "포함: 본인이 나온 인터뷰·팟캐스트·방송·컨퍼런스 연설, 본인이 쓴 서한·메모·칼럼·SNS 글, "
              "또는 그런 자리의 발언을 따옴표로 그대로 옮긴 기사. 제목·요약에 그 자리(인터뷰, 연설, 메모, 글 등)와 발언이 드러나야 한다.\n"
              "제외(하나라도 해당하면 뺀다):\n"
              " - 포트폴리오·13F·매수·매도·지분 변동 기사 (본인이 직접 설명한 인터뷰가 아니면)\n"
              " - 남이 그 사람의 생각·전략을 해석·분석·추측한 기사 ('~가 보는 시장', '~를 따라 할까', '~가 팔았다, 누가 맞나' 류)\n"
              " - 예전 발언을 다시 모아 소개하는 기사, 명언 모음\n"
              " - 아래 '이미 보낸 자리'의 발언(remark)을 다시 전하거나 재정리한 기사 (다른 매체·다른 제목이어도, "
              "여러 사람·여러 주제를 섞은 시황·코인 정리 기사 속에 들어 있어도 제외)\n"
              " - 여러 인물이나 주제를 한데 묶은 시황 정리·뉴스 모음 기사\n"
              " - 부동산·자선·개인사·소송·재산, 그 사람 회사(시타델·버크셔·테슬라 등)의 일반 뉴스, 이름만 나오는 일반 기사\n"
              " - 동명이인\n"
              "같은 자리(같은 인터뷰·같은 메모·같은 글)에서 나온 발언은 기사가 여러 개여도 하나의 occasion으로 묶고 그중 원문에 가장 가까운 기사 1개만.\n"
              "아래 '이미 보낸 자리'와 같은 자리를 다룬 기사는 제목이 달라도 제외. 같은 사람의 새 인터뷰·새 글만 포함.\n"
              f"[이미 보낸 자리]\n{json.dumps(already, ensure_ascii=False)}\n\n"
              '출력: [{"person": 이름, "ids": [기사 id], "occasion": "어떤 자리인지 한 줄 (예: 11월 TomorrowX 인터뷰, 11월 오크트리 메모 \'제목\')", '
              '"remark": "핵심 발언 한 줄"}] — 해당하는 게 없으면 빈 배열 [].\n\n'
              + json.dumps(payload, ensure_ascii=False))
    return ask_claude_json(prompt, SYSTEM, max_tokens=1500)


def _key(title):
    return re.sub(r"\W+", "", title.lower())[:60]


CITADEL = "https://www.citadelsecurities.com"
CITADEL_SERIES = ("global-macro-strategy", "global-market-intelligence", "macro-thoughts")


def citadel_new(st):
    """시타델 시큐리티즈 코멘터리(Global Macro Strategy 등) 새 글. 처음 실행 때는 최근 3일 글만."""
    import requests
    from common import UA
    seen = set(st.setdefault("citadel_seen", []))
    first = not seen
    page = requests.get(f"{CITADEL}/news-and-insights/", headers={"User-Agent": UA}, timeout=30).text
    paths = re.findall(r"/news-and-insights/(?:" + "|".join(CITADEL_SERIES) + r")/[a-z0-9-]+", page)
    out = []
    for path in dict.fromkeys(paths):
        if path in seen:
            continue
        seen.add(path)
        try:
            art = requests.get(CITADEL + path + "/", headers={"User-Agent": UA}, timeout=30).text
        except Exception:  # noqa: BLE001
            continue
        d = re.search(r'"datePublished":"(\d{4}-\d{2}-\d{2})', art) or re.search(r'published_time" content="(\d{4}-\d{2}-\d{2})', art)
        t = re.search(r"<title>(.*?)</title>", art, re.S)
        if not d or (dt.date.today() - dt.date.fromisoformat(d.group(1))).days > 3:
            continue
        title = html.unescape(t.group(1)).replace(" - Citadel Securities", "").strip() if t else path.rsplit("/", 1)[-1]
        series = path.split("/")[2].replace("-", " ").title()
        out.append((title, CITADEL + path + "/", series, d.group(1)))
    st["citadel_seen"] = sorted(seen)
    return out


def main():
    cfg = load_config()["people"]
    st = load_state("people")
    cutoff = (dt.date.today() - dt.timedelta(days=45)).isoformat()
    sent = [x for x in st.get("sent", []) if x.get("date", "") >= cutoff]  # 최근 45일 보낸 발언·기사
    sent_titles = {x.get("key") for x in sent}
    bundle = {}
    # 지난 실행 이후 전부 본다 (실행이 하루 빠져도 그 사이 기사를 놓치지 않게, 최소 26시간·최대 4일)
    now = dt.datetime.now(dt.timezone.utc)
    last = st.get("last_run")
    hours = 26 if not last else min(96, max(26, (now - dt.datetime.fromisoformat(last)).total_seconds() / 3600 + 2))
    print(f"지난 {hours:.0f}시간 기사 확인")
    for p in cfg["list"]:  # 이미 보낸 기사는 처음부터 제외
        bundle[p["name"]] = [i for i in collect(p, hours) if _key(i["title"]) not in sent_titles
                             and not is_noise(i["title"])]
    try:
        citadel = citadel_new(st)
    except Exception as e:  # noqa: BLE001
        print(f"시타델 코멘터리 실패: {e}", file=sys.stderr)
        citadel = []
    if sum(len(v) for v in bundle.values()) == 0 and not citadel:
        print("새 기사 없음")
        st["last_run"] = now.isoformat()
        save_state("people", st)
        return

    chosen, remarks = None, {}
    if llm_available():
        try:
            seen_occ, already = set(), []
            for x in sent:
                k = (x["person"], x.get("occasion") or x.get("remark", ""))
                if k[1] and k not in seen_occ:
                    seen_occ.add(k)
                    already.append({"person": x["person"], "occasion": x.get("occasion", ""),
                                    "remark": x.get("remark", ""), "date": x["date"]})
            chosen, today_occ = {}, set()
            for r in pick_with_llm(bundle, cfg["topic_hint"], already):
                name = r.get("person")
                if name in bundle:
                    picks = [bundle[name][i] for i in r.get("ids", []) if isinstance(i, int) and 0 <= i < len(bundle[name])][:1]
                    occ = (name, r.get("occasion", ""))
                    if picks and occ[1] and occ in today_occ:
                        continue  # 같은 자리는 하루에 하나만
                    today_occ.add(occ)
                    if picks:
                        chosen.setdefault(name, []).extend(picks)
                        remarks.setdefault(name, []).append((r.get("occasion", ""), r.get("remark", ""), picks))
        except Exception as e:  # noqa: BLE001
            print(f"AI 선별 실패, 키워드로 대신 고름: {e}", file=sys.stderr)
            chosen = None
    if chosen is None:
        print("AI 선별을 못 해서 오늘은 인물 기사는 보내지 않음 (해석 기사가 섞일 수 있어서)")
        chosen = {}
    if False:
        # 영어 단어는 단어 단위로 비교 ('ai'가 'said' 안에서 걸리지 않도록)
        pats = [re.compile(r"\b" + re.escape(k.lower()) + r"\b") if k.isascii() else re.compile(re.escape(k))
                for k in cfg["fallback_keywords"]]
        chosen = {name: [i for i in items if any(p.search(i["title"].lower()) for p in pats)][:3]
                  for name, items in bundle.items()}

    all_titles = [i["title"] for items in chosen.values() for i in items] + [t for t, *_ in citadel]
    ko = dict(zip(all_titles, translate_titles(all_titles)))

    def line(title, url, extra):
        return "  · " + link_ko(title, ko.get(title, title), url, f" ({extra})")
    blocks = [f"<b>{html_escape(name)}</b>\n" + "\n".join(line(i["title"], i["link"], html_escape(i["source"])) for i in items)
              for name, items in chosen.items() if items]
    if citadel:
        blocks.append("<b>시타델 시큐리티즈 코멘터리</b>\n" + "\n".join(
            line(t, u, f"{html_escape(sr)}, {d[5:].replace('-', '/')}") for t, u, sr, d in citadel))
    if not blocks:
        st["last_run"] = now.isoformat()
        save_state("people", st)
        print("관련 발언 없음 → 메시지 안 보냄")
        return
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%m/%d")
    span = "지난 24시간" if hours <= 30 else f"지난 {round(hours / 24)}일"
    send_long(f"🗣 <b>투자 거물 발언</b> ({today}, {span})\n\n" + "\n\n".join(blocks))
    for name, groups in remarks.items():
        for occasion, remark, items in groups:
            for i in items:
                sent.append({"date": dt.date.today().isoformat(), "person": name, "key": _key(i["title"]),
                             "occasion": occasion, "remark": remark})
    st["sent"] = sent
    st["last_run"] = now.isoformat()
    save_state("people", st)


if __name__ == "__main__":
    main()
