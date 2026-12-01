"""에펨코리아 주식 게시판 이슈 (매일 아침).

- 화제: 지난 하루 많이 언급·추천된 종목·테마 중 급등 기대가 담긴 것
- 소수 의견: 많이 언급되진 않았지만 근거(수치·뉴스·산업 변화)를 들어 기대를 말한 글
합쳐서 10개 이내. 이미 보낸 주제는 새 내용이 없으면 다시 안 보냄.

python src/community.py          # 매일
python src/community.py --force  # 이미 보낸 주제도 다시 고려
"""
import datetime as dt
import html
import json
import re
import sys
import time

import requests

from common import UA, html_escape, load_config, load_state, save_state, notify_error_once, send_message
from news import ask_claude_schema, llm_available, send_long

BASE = "https://www.fmkorea.com"
CATS = {"정보공유": "196633079", "종목추천,분석": "196459220", "국내주식": "2997203870", "해외주식": "2997204381"}
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9", "Referer": BASE + "/stock"})
KST = dt.timezone(dt.timedelta(hours=9))


def get(url):
    r = S.get(url, timeout=30)
    if r.status_code != 200 or "fmkorea" not in r.text[:5000].lower():
        raise RuntimeError(f"에펨코리아 접속 실패 HTTP {r.status_code}: {r.text[:120]!r}")
    return r.text


def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def to_date(s, today):
    s = s.strip()
    if re.fullmatch(r"\d{1,2}:\d{2}", s):
        return today
    m = re.fullmatch(r"(?:(\d{4})\.)?(\d{1,2})\.(\d{1,2})", s)
    if m:
        y = int(m.group(1) or today.year)
        d = dt.date(y, int(m.group(2)), int(m.group(3)))
        return d if d <= today else dt.date(y - 1, d.month, d.day)
    return None


def popular(since, today, max_pages=25):
    """인기글 목록 (추천 일정 이상 받은 글, 최신순)."""
    out = []
    for page in range(1, max_pages + 1):
        h = get(f"{BASE}/index.php?mid=stock&sort_index=pop&order_type=desc&page={page}")
        items = re.findall(r'<li class="li\s+li_best2[^"]*"[^>]*>(.*?)</li>', h, re.S)
        if not items:
            break
        old = 0
        for it in items:
            doc = re.search(r"document_srl=(\d+)", it)
            title = re.search(r'class="ellipsis-target">(.*?)</span>', it, re.S)
            if not doc or not title:
                continue
            votes = re.search(r'class="count">\s*(-?\d+)', it)
            com = re.search(r'class="comment_count">\[(\d+)\]', it)
            cat = re.search(r'class="category">\s*<a[^>]*>(.*?)</a>', it, re.S)
            reg = re.search(r'class="regdate">\s*([\d:.]+)', it)
            d = to_date(reg.group(1), today) if reg else None
            if d and d < since:
                old += 1
                continue
            out.append({"id": doc.group(1), "title": clean(title.group(1)), "votes": int(votes.group(1)) if votes else 0,
                        "comments": int(com.group(1)) if com else 0, "cat": clean(cat.group(1)) if cat else "",
                        "date": d.isoformat() if d else "", "popular": True})
        if old >= len(items) // 2:
            break
        time.sleep(0.8)
    return out


def category_list(name, since, today, max_pages=8):
    """정보공유·종목추천 같은 분류 글 목록 (인기글이 아니어도 근거 있는 소수 의견을 찾으려고)."""
    out = []
    for page in range(1, max_pages + 1):
        h = get(f"{BASE}/index.php?mid=stock&category={CATS[name]}&page={page}")
        rows = re.findall(r"<tr(?! class=\"notice)[^>]*>(.*?)</tr>", h, re.S)
        n, old = 0, 0
        for r in rows:
            a = re.search(r'<td class="title[^"]*">\s*<a href="[^"]*?(?:document_srl=|/)(\d{6,})"[^>]*>(.*?)</a>', r, re.S)
            if not a:
                continue
            n += 1
            t = re.search(r'<td class="time">\s*([\d:.]+)', r)
            nums = re.findall(r'<td class="m_no[^"]*">\s*([\d,]*)', r)
            com = re.search(r'class="replyNum"[^>]*>(\d+)', r)
            d = to_date(t.group(1), today) if t else None
            if d and d < since:
                old += 1
                continue
            out.append({"id": a.group(1), "title": clean(a.group(2)), "views": int((nums[0] or "0").replace(",", "")) if nums else 0,
                        "votes": int((nums[1] or "0").replace(",", "")) if len(nums) > 1 and nums[1] else 0,
                        "comments": int(com.group(1)) if com else 0, "cat": name,
                        "date": d.isoformat() if d else "", "popular": False})
        if n == 0 or old >= max(1, n // 2):
            break
        time.sleep(0.8)
    return out


def post(doc_id, limit=2500):
    h = get(f"{BASE}/{doc_id}")
    body = re.search(r'<article>.*?class="document_\d+_\d+ xe_content"[^>]*>(.*?)(?:<!--\s*serverLog|</article>)', h, re.S)
    comments = re.findall(r'class="comment_\d+_\d+ xe_content"[^>]*>(.*?)</div>', h, re.S)
    return {"body": clean(body.group(1))[:limit] if body else "",
            "comments": [clean(c)[:150] for c in comments[:8] if clean(c)]}


# ---------- Claude ----------
PICK_SCHEMA = {"type": "object", "properties": {
    "hot": {"type": "array", "description": "화제 주제 후보 (최대 8)", "items": {"type": "object", "properties": {
        "topic": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}, "description": "대표 글 id 최대 4"}},
        "required": ["topic", "ids"]}},
    "minority": {"type": "array", "description": "근거 있는 소수 의견 후보 글 id (최대 10)", "items": {"type": "string"}}},
    "required": ["hot", "minority"]}

FINAL_SCHEMA = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {
    "kind": {"type": "string", "enum": ["화제", "소수 의견"]},
    "topic": {"type": "string", "description": "주제 한 줄 (예: '블룸에너지·연료전지 — 스페이스X 4.3GW 도입 보도')"},
    "stocks": {"type": "string", "description": "언급된 종목·티커 (쉼표로)"},
    "buzz": {"type": "string", "description": "화제면 '관련 글 N개·추천 합 M' 처럼, 소수 의견이면 '글 1개·추천 M'"},
    "reason": {"type": "string", "description": "글쓴이들이 든 근거·기대 논리를 2~3문장으로 (평가·의견 붙이지 말 것)"},
    "ids": {"type": "array", "items": {"type": "string"}, "description": "대표 글 id 1~2"}},
    "required": ["kind", "topic", "stocks", "buzz", "reason", "ids"]}}}, "required": ["items"]}


def main():
    cfg = load_config().get("community", {})
    n_max = cfg.get("max_items", 10)
    if not llm_available():
        print("ANTHROPIC_API_KEY 없음")
        return
    now = dt.datetime.now(KST)
    today = now.date()
    since = today - dt.timedelta(days=1)
    st = load_state("community")
    try:
        posts = popular(since, today)
        for c in ("정보공유", "종목추천,분석"):
            posts += category_list(c, since, today)
    except Exception as e:
        notify_error_once("에펨코리아 이슈", e)
        raise
    seen, uniq = set(), []
    for p in posts:
        if p["id"] not in seen and p["cat"] not in ("매매인증", "이벤트", "공지"):
            seen.add(p["id"])
            uniq.append(p)
    print(f"글 {len(uniq)}개 (인기 {sum(p['popular'] for p in uniq)})")
    if not uniq:
        notify_error_once("에펨코리아 이슈", "글을 하나도 못 읽음 (페이지 구조가 바뀌었거나 막힘)")
        return

    recent = [x for x in st.get("sent", []) if x.get("date", "") >= (today - dt.timedelta(days=4)).isoformat()]
    already = [x["topic"] for x in recent] if "--force" not in sys.argv else []
    listing = [{"id": p["id"], "t": p["title"], "cat": p["cat"], "추천": p["votes"], "댓글": p["comments"],
                "인기": p["popular"]} for p in uniq]
    pick = ask_claude_schema(
        "에펨코리아 주식 게시판의 지난 하루 글 목록이다.\n"
        "1) hot: 여러 글에서 반복 언급되거나 추천이 많이 몰린 종목·테마 중, 주가 급등 기대감이 담긴 것. "
        "같은 종목·테마 글은 하나의 주제로 묶고 대표 글(추천 많고 내용 있어 보이는 것)을 골라라. "
        "단순 계좌 인증·한탄·잡담·정치 얘기는 빼라.\n"
        "2) minority: 많이 언급되진 않았지만 근거(수치·뉴스·보고서·산업 변화)를 들어 특정 종목·테마의 기회나 "
        "세상이 바뀌는 방향을 주장하는 것 같은 글 (정보공유·종목추천,분석 분류에 많음).\n"
        f"아래 '최근 보낸 주제'와 같은 주제는 새로운 재료가 보이지 않으면 빼라.\n최근 보낸 주제: {json.dumps(already, ensure_ascii=False)}\n\n"
        + json.dumps(listing, ensure_ascii=False),
        PICK_SCHEMA, max_tokens=2000, model=cfg.get("pick_model", "claude-haiku-5-5"), name="pick")
    ids = []
    for h in pick.get("hot", [])[:8]:
        ids += h.get("ids", [])[:4]
    ids += pick.get("minority", [])[:10]
    by_id = {p["id"]: p for p in uniq}
    ids = [i for i in dict.fromkeys(ids) if i in by_id][:40]
    details = []
    for i in ids:
        try:
            d = post(i)
        except Exception as e:  # noqa: BLE001
            print(f"글 {i} 실패: {e}", file=sys.stderr)
            continue
        p = by_id[i]
        details.append({"id": i, "title": p["title"], "cat": p["cat"], "추천": p["votes"], "댓글수": p["comments"],
                        "본문": d["body"], "댓글": d["comments"]})
        time.sleep(0.6)
    if not details:
        return
    hot_groups = [{"topic": h.get("topic"), "ids": h.get("ids")} for h in pick.get("hot", [])]
    final = ask_claude_schema(
        f"에펨코리아 주식 게시판에서 고른 글들이다. 최대 {n_max}개 항목으로 정리하라.\n"
        "- 화제: 여러 글이 같은 종목·테마의 급등 기대를 말하는 것. buzz에 관련 글 수와 추천 합을 적어라 (아래 묶음과 목록 기준).\n"
        "- 소수 의견: 언급은 적지만 근거를 들어 기대나 기회, 세상의 변화를 주장한 글. 근거가 없거나 '그냥 오를 것 같다'는 글은 빼라.\n"
        "- reason에는 글쓴이들이 든 근거와 논리를 그대로 요약만 하라. 네 평가·투자 판단은 넣지 마라.\n"
        "- 같은 주제는 하나로. 화제를 먼저, 소수 의견은 3~5개 정도.\n\n"
        f"[화제 묶음]\n{json.dumps(hot_groups, ensure_ascii=False)}\n\n[전체 목록 요약]\n"
        + json.dumps(listing[:400], ensure_ascii=False) + "\n\n[고른 글 본문]\n" + json.dumps(details, ensure_ascii=False),
        FINAL_SCHEMA, max_tokens=4000, model=cfg.get("model"), name="digest")
    items = (final or {}).get("items", [])[:n_max]
    if not items:
        print("정리할 주제 없음")
        return
    lines = [f"💬 <b>에펨코리아 주식 게시판 이슈</b> ({since.strftime('%m/%d')}~{today.strftime('%m/%d')})"]
    for kind, icon in (("화제", "🔥"), ("소수 의견", "🧭")):
        group = [x for x in items if x.get("kind") == kind]
        if not group:
            continue
        lines.append(f"\n<b>{icon} {kind}</b>")
        for k, x in enumerate(group, 1):
            links = " ".join(f'<a href="{BASE}/{i}">글{j + 1}</a>' for j, i in enumerate(x.get("ids", [])[:2]))
            lines.append(f"{k}. <b>{html_escape(x['topic'])}</b>\n"
                         f"   종목: {html_escape(x.get('stocks', ''))} · {html_escape(x.get('buzz', ''))}\n"
                         f"   {html_escape(x.get('reason', ''))}\n   {links}")
    send_long("\n".join(lines))
    st["sent"] = recent + [{"date": today.isoformat(), "topic": x["topic"]} for x in items]
    save_state("community", st)


if __name__ == "__main__":
    main()
