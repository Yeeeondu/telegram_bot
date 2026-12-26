"""격주 원자재·경기 업황 정리 + 관련 기업 저항대 돌파 점검.

1) 가격: 야후 선물 시세(금·은·구리·알루미늄·원유·천연가스·휘발유·디젤)와 계산값(3-2-1 크랙, 브렌트–WTI)
2) 시세가 공개되지 않는 지표(사우디 OSP, VLCC 운임, 정제마진, 인산·요소·칼륨, 황, 텅스텐, 아연, 제철탄 등)는
   최근 2주 기사에서 수치를 뽑음
3) 관련 기업 어닝콜(모틀리풀, 어닝콜 체크가 모아 둔 목록)에서 업황 발언을 뽑아 둠 (원문당 한 번만)
4) 위 자료로 Claude가 업종별 업황을 '왜 그렇게 됐는지' 흐름 중심으로 정리
5) 관련 기업 주가: 2주 등락 + 저항대 돌파 점검 (돌파 종목은 차트 사진)

python src/commodities.py        # 직전 발송 후 13일이 지났을 때만 (격주)
python src/commodities.py --now  # 바로 보냄
"""
import datetime as dt
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from common import UA, OUT_DIR, html_escape, load_config, load_state, notify_error_once, save_state
from common import send_media_group, send_message
from news import ask_claude_schema, dedupe, fetch_rss, google_news, llm_available

KST = dt.timezone(dt.timedelta(hours=9))
H = {"User-Agent": UA}
TOPICS = ["원유·OSP·유조선", "정유·석유제품", "석유서비스·해양시추", "석탄", "금·은", "비철금속", "비료·황", "운송·경기"]


# ───────────────────────── 1. 가격 ─────────────────────────
def yahoo(sym, rng="2y"):
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                     params={"range": rng, "interval": "1d"}, headers=H, timeout=30)
    res = r.json()["chart"]["result"][0]
    q, off = res["indicators"]["quote"][0], res["meta"].get("gmtoffset", 0)
    out = []
    for i, t in enumerate(res.get("timestamp") or []):
        if None in (q["close"][i], q["high"][i], q["low"][i], q["open"][i]):
            continue
        out.append({"d": dt.datetime.utcfromtimestamp(t + off).date().isoformat(), "o": q["open"][i],
                    "h": q["high"][i], "l": q["low"][i], "c": q["close"][i], "v": q["volume"][i] or 0})
    return out


def close_on_or_before(a, day):
    prev = [x for x in a if x["d"] <= day]
    return prev[-1]["c"] if prev else a[0]["c"]


def pct(a, b):
    return 100 * (a / b - 1) if b else 0.0


def ago(days):
    return (dt.date.today() - dt.timedelta(days=days)).isoformat()


def ytd_base(a):
    y = a[-1]["d"][:4]
    prev = [x for x in a if x["d"][:4] < y]
    return prev[-1]["c"] if prev else a[0]["c"]


def price_table(cfg, since):
    rows, series = [], {}
    for p in cfg["prices"]:
        try:
            a = yahoo(p["sym"], "2y")
            if len(a) < 30:
                raise RuntimeError("시세 부족")
            series[p["sym"]] = a
        except Exception as e:  # noqa: BLE001
            print(f"가격 실패 {p['name']} {p['sym']}: {e}", file=sys.stderr)
    for p in cfg["prices"]:
        a = series.get(p["sym"])
        if not a:
            continue
        c = a[-1]["c"]
        if p.get("unit") == "%":   # 금리는 %p 차이로
            ch = lambda b: c - b  # noqa: E731
        else:
            ch = lambda b: pct(c, b)  # noqa: E731
        y1 = [x for x in a if x["d"] <= ago(365)][-1:] or a[:1]
        rows.append({"name": p["name"], "unit": p.get("unit", ""), "last": c, "d": a[-1]["d"], "abs": p.get("unit") == "%",
                     "y1v": y1[0]["c"], "hi52": max(x["c"] for x in a[-252:]), "lo52": min(x["c"] for x in a[-252:]),
                     "avg2y": sum(x["c"] for x in a) / len(a),
                     "w2": ch(close_on_or_before(a, since)), "m3": ch(close_on_or_before(a, ago(91))),
                     "ytd": ch(ytd_base(a)), "y1": ch(close_on_or_before(a, ago(365)))})
    # 계산 지표: 3-2-1 크랙 스프레드($/배럴), 브렌트–WTI
    cl, rb, ho, bz = (series.get(s) for s in ("CL=F", "RB=F", "HO=F", "BZ=F"))

    def merged(*ss):
        common = set.intersection(*(set(x["d"] for x in s) for s in ss))
        maps = [{x["d"]: x["c"] for x in s} for s in ss]
        return [(d, [m[d] for m in maps]) for d in sorted(common)]

    def derived(name, unit, pts):
        if len(pts) < 30:
            return
        vals = [(d, v) for d, v in pts]
        last = vals[-1][1]

        def at(day):
            pr = [v for d, v in vals if d <= day]
            return pr[-1] if pr else vals[0][1]
        prev_year = [v for d, v in vals if d[:4] < vals[-1][0][:4]]
        rows.append({"name": name, "unit": unit, "last": last, "d": vals[-1][0], "abs": True,
                     "w2": last - at(since), "m3": last - at(ago(91)),
                     "ytd": last - (prev_year[-1] if prev_year else vals[0][1]), "y1": last - at(ago(365))})
    if cl and rb and ho:
        derived("미국 3-2-1 크랙 스프레드", "$/배럴",
                [(d, (2 * r * 42 + h * 42 - 3 * c) / 3) for d, (c, r, h) in merged(cl, rb, ho)])
    if cl and bz:
        derived("브렌트–WTI 스프레드", "$/배럴", [(d, b - c) for d, (c, b) in merged(cl, bz)])
    return rows


def fmt_num(v):
    a = abs(v)
    return f"{v:,.0f}" if a >= 1000 else f"{v:,.2f}" if a >= 10 else f"{v:,.3f}"


def render_prices(rows):
    out = []
    for r in rows:
        if r.get("abs"):
            u = "%p" if r["unit"] == "%" else ""
            ch = f"2주 {r['w2']:+.2f}{u} · 3개월 {r['m3']:+.2f}{u} · 연초 대비 {r['ytd']:+.2f}{u}"
        else:
            ch = f"2주 {r['w2']:+.1f}% · 3개월 {r['m3']:+.1f}% · 연초 대비 {r['ytd']:+.1f}%"
        out.append(f"• {r['name']} <b>{fmt_num(r['last'])}</b> {r['unit']} ({ch})")
    return out


# ───────────────────────── 2. 기사 ─────────────────────────
def collect_articles(cfg, hours):
    items = []
    for q in cfg["queries"]:
        try:
            got = google_news(q, hours=hours)[:8]
            for g in got:
                g["q"] = q
            items += got
        except Exception as e:  # noqa: BLE001
            print(f"기사 검색 실패 '{q}': {e}", file=sys.stderr)
        time.sleep(1.5)
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    kw = re.compile(cfg["feed_keywords"], re.I)
    for f in cfg["feeds"]:
        try:
            for it in fetch_rss(f):
                if it["date"] and it["date"] < cutoff:
                    continue
                if kw.search(it["title"] + " " + it["desc"]):
                    it["q"] = "feed"
                    it["source"] = it["source"] or re.sub(r"^https?://(www\.)?([^/]+).*", r"\2", f)
                    items.append(it)
        except Exception as e:  # noqa: BLE001
            print(f"피드 실패 {f}: {e}", file=sys.stderr)
    items = dedupe(items)
    print(f"기사 후보 {len(items)}개")
    return items


def pick_articles(items, model, n=45):
    if len(items) <= n:
        return items
    lines = [f"{i}. [{x['source']}] {x['title']} — {x['desc'][:160]}" for i, x in enumerate(items)]
    res = ask_claude_schema(
        "아래는 최근 2주 원자재·에너지·해운·비료·금속·화물운송·물가 기사 목록이다. 원자재 수급의 사실(산업별 수요, 공급 차질, 재고, "
        "지역별 교역 흐름, 운임, 설비 증설·폐쇄, 공식 통계)을 파악하는 데 가장 도움이 되는 기사를 "
        f"최대 {n}개 골라라. 구체적 수치가 있는 사실 기사와 실명 업계 인물·경영진의 직접 발언 기사만 고르고, "
        "해설·전망(기관·증권사 전망 포함)·주가 전망·광고·중복은 빼라. "
        "주제가 한쪽으로 쏠리지 않게 원유·정유·유조선·석유서비스·석탄·금은·비철·비료·황·운송을 고루 담아라. "
        "수급 데이터(생산·수출입·재고·가동률·물동량·공식 가격 발표·설비 가동/폐쇄·입찰 결과)를 담은 기사를 우선하라. "
        "최근 가격 방향과 반대쪽으로 작용할 수급 사실을 담은 기사도 꼭 포함하라.\n\n" + "\n".join(lines),
        {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "integer"}}}, "required": ["ids"]},
        max_tokens=1500, model=model, name="pick")
    ids = [i for i in res.get("ids", []) if isinstance(i, int) and 0 <= i < len(items)]
    return [items[i] for i in dict.fromkeys(ids)][:n] or items[:n]


def article_text(url, cap=4500):
    """직접 링크(피드 기사)만 본문을 읽음. 구글 뉴스 링크는 열 수 없어 제목·요약만 씀."""
    if "news.google.com" in url:
        return ""
    try:
        r = requests.get(url, headers=H, timeout=20)
        if r.status_code != 200:
            return ""
        paras = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", p)).strip()
                 for p in re.findall(r"<p[^>]*>(.*?)</p>", r.text, re.S)]
        txt = " ".join(p for p in paras if len(p) > 60)
        import html as _h
        return _h.unescape(txt)[:cap]
    except Exception:  # noqa: BLE001
        return ""


# ───────────────────────── 3. 어닝콜 업황 발언 ─────────────────────────
KW = re.compile(r"price|pricing|margin|crack|spread|demand|supply|inventor|stock|export|import|freight|rate|"
                r"capacity|utiliz|refin|crude|OSP|Saudi|Russia|China|India|Europe|Asia|Middle East|OPEC|"
                r"tanker|VLCC|dayrate|rig|backlog|tariff|sanction|shut|closure|outage|ton|barrel|met coal|"
                r"steel|copper|gold|silver|zinc|alumin|tungsten|sulfur|sulphur|phosphate|DAP|urea|potash|"
                r"ammonia|fertili|volume|carload|truckload|intermodal|cycle|recover|outlook", re.I)


def call_excerpt(paras, cap=26000):
    hit = [p for p in paras if KW.search(p["text"])]
    txt, out = 0, []
    for p in hit:
        line = f"{p['speaker']}: {p['text']}"
        if txt + len(line) > cap:
            break
        out.append(line)
        txt += len(line)
    return "\n".join(out)


CALL_SCHEMA = {"type": "object", "properties": {"points": {"type": "array", "items": {
    "type": "object", "properties": {"topic": {"type": "string", "enum": TOPICS}, "text": {"type": "string"}},
    "required": ["topic", "text"]}}}, "required": ["points"]}


def digest_call(e, name, model):
    from earnings import read_transcript
    tr = read_transcript(e["url"])
    ex = call_excerpt(tr["paras"])
    if len(ex) < 500:
        return {"points": []}
    res = ask_claude_schema(
        f"{name}({e['ticker']}) {e['q']} 어닝콜 발췌다. 회사 실적이 아니라 '업황'을 이해하는 데 필요한 발언만 뽑아 한국어로 정리하라.\n"
        "뽑을 것: 원자재·제품 가격 수준과 원인, 수요·공급·재고, 지역별 교역 흐름(누가 어디서 사 오고 어디로 파는지, 대체 조달처), "
        "운임, 설비 증설·폐쇄·가동률·정비, 러시아·중동·중국 등 지정학과 제재·수출통제, 수요처(철강·농업·건설·산업) 동향, "
        "최종 수요처(산업)별 수요 강약과 이유, 고객 재고 조정 여부, 원가 인플레이션(인건비·에너지·자재), 가격 인상·인하 계획, "
        "경영진의 업황 전망과 근거, 경영진이 말한 상방 요인과 하방 위험(둘 다), 업계 전체에 시사점이 있는 회사 계획(증산·감산·투자 축소 등).\n"
        "규칙: 각 항목 1~2문장, 수치가 있으면 반드시 포함(bp는 %p로: 110bp=1.1%p), 발언자 직책을 앞에 적기(예: 'CEO:'), "
        "항목 앞에 [자기 사업](회사 자신의 생산·판매·주문·고객 수요·가동률·원가·설비 계획) 또는 [업계 견해](업계 전체·가격 방향에 대한 전망·해석)를 붙여 구분하라. "
        "직전 분기·전년과 비교한 말이 있으면 괄호로. 4~12개. 회사 재무 숫자 나열·인사말·일반론은 빼라.\n\n" + ex,
        CALL_SCHEMA, max_tokens=3000, model=model, name="digest")
    return {"points": [p for p in res.get("points", []) if p.get("text")][:12]}


def company_calls(cfg, st, model):
    idx = load_state("earnings").get("index", {})
    calls = st.setdefault("calls", {})
    since = ago(cfg.get("call_days", 120))
    todo, latest = [], {}
    for c in cfg["companies"]:
        lst = [e for e in idx.get(c["t"], []) if e["date"] >= since]
        if not lst:
            continue
        e = lst[-1] | {"ticker": c["t"]}
        latest[c["t"]] = e
        if e["url"] not in calls or calls[e["url"]].get("v") != 3:   # v3: 자기 사업 사실 / 업계 견해 구분
            todo.append((e, c["name"]))
    print(f"관련 기업 콜: 최근 {len(latest)}개, 새로 읽을 것 {len(todo)}개")

    def work(arg):
        e, name = arg
        try:
            return e, digest_call(e, name, model)
        except Exception as err:  # noqa: BLE001
            print(f"  콜 실패 {e['ticker']}: {err}", file=sys.stderr)
            return e, None
    with ThreadPoolExecutor(4) as ex:
        for e, d in ex.map(work, todo):
            if d is not None:
                calls[e["url"]] = {"ticker": e["ticker"], "date": e["date"], "q": e["q"], "v": 3, **d}
    return [calls[e["url"]] | {"url": e["url"]} for e in latest.values() if e["url"] in calls]


# ───────────────────────── 4. 저항대 돌파 ─────────────────────────
def zones(hist, win=10, tol=0.025):
    """과거 일봉의 고점(전후 10거래일 중 최고)들을 2.5% 안쪽끼리 묶고,
    처음 막힌 뒤 지금까지 종가가 한 번도 1% 넘게 뚫지 못한 것만 '저항대'로 봄."""
    piv = []
    for i in range(win, len(hist) - win):
        h = hist[i]["h"]
        if h >= max(x["h"] for x in hist[i - win:i + win + 1]):
            piv.append((h, i))
    piv.sort()
    groups = []
    for h, i in piv:
        if groups and h <= groups[-1][0][0] * (1 + tol):
            groups[-1].append((h, i))
        else:
            groups.append([(h, i)])
    out = []
    for g in groups:
        top = max(h for h, _ in g)
        idx = sorted(i for _, i in g)
        if len(g) < 2 or idx[-1] - idx[0] < 15:            # 3주 이상 간격을 두고 2번 넘게 막혀야
            continue
        if max(x["c"] for x in hist[idx[0]:]) > top * 1.01:  # 그 사이 이미 뚫린 적 있으면 저항 아님
            continue
        out.append({"top": top, "low": min(h for h, _ in g), "n": len(g),
                    "dates": [hist[i]["d"] for i in idx]})
    return out


def breakout(a, since):
    s = next((i for i, x in enumerate(a) if x["d"] > since), len(a))
    if s >= len(a) or s < 260:
        return None
    hist = a[max(0, s - 500):s]
    c0, last = hist[-1]["c"], a[-1]["c"]
    cand = [z for z in zones(hist) if z["top"] > c0]
    hi52 = max(x["h"] for x in hist[-252:])
    broken = [z for z in cand if last > z["top"] * 1.01]
    res = {"near": None, "broke": None}
    vol_p = sum(x["v"] for x in a[s:]) / max(1, len(a) - s)
    vol_b = sum(x["v"] for x in hist[-50:]) / 50
    vol = vol_p / vol_b if vol_b else None
    if broken:
        z = max(broken, key=lambda z: z["top"])
        res["broke"] = z | {"over": pct(last, z["top"]), "vol": vol, "hi52": last > hi52, "hi52v": hi52}
    elif last > hi52 * 1.01 and c0 <= hi52:
        res["broke"] = {"top": hi52, "low": hi52, "n": 1, "dates": [], "over": pct(last, hi52),
                        "vol": vol, "hi52": True, "hi52v": hi52}
    above = [z for z in cand if z["top"] > last]
    if above and not res["broke"]:
        z = min(above, key=lambda z: z["top"])
        if pct(z["top"], last) <= 3:
            res["near"] = z | {"gap": pct(z["top"], last)}
    return res


def bo_chart(a, title, level, path, days=250):
    from charts import plt
    import matplotlib.dates as mdates
    seg = a[-days:]
    xs = [dt.date.fromisoformat(x["d"]) for x in seg]
    fig, ax = plt.subplots(figsize=(9, 4.6))
    for k, x in enumerate(seg):
        col = "#dc2626" if x["c"] >= x["o"] else "#2563eb"
        ax.vlines(xs[k], x["l"], x["h"], color=col, linewidth=0.6)
        ax.vlines(xs[k], min(x["o"], x["c"]), max(x["o"], x["c"]), color=col, linewidth=2.0)
    ax.axhline(level, color="#f59e0b", linestyle="--", linewidth=1.4, label=f"저항대 {fmt_num(level)}")
    ax.set_title(title, fontsize=12)
    ax.legend(loc="upper left", fontsize=8, frameon=False)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%y.%m"))
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return path


def stocks(cfg, since):
    out = []
    for c in cfg["companies"]:
        try:
            a = yahoo(c["t"], "3y")
            if len(a) < 300:
                raise RuntimeError("시세 부족")
            r = breakout(a, since) or {}
            out.append(c | {"a": a, "w2": pct(a[-1]["c"], close_on_or_before(a, since)),
                            "ytd": pct(a[-1]["c"], ytd_base(a)), **r})
        except Exception as e:  # noqa: BLE001
            print(f"주가 실패 {c['t']}: {e}", file=sys.stderr)
        time.sleep(0.3)
    return out


# ───────────────────────── 5. 정리 ─────────────────────────
SYSTEM = """너는 원자재 수급 '사실'을 모아 전하는 리서처다. 2주마다 정리한다. 독자는 스스로 판단하고 전망하려는 사람이다.

쓸 수 있는 것 (이 두 가지뿐):
1) 사건·데이터 사실 — 반드시 구체적 수치와 비교 기준이 함께 있는 것.
   예) 'VLCC 중동~중국(TD3C) 12/10 28.44달러 → 12/23 20.00달러/배럴', '푸자이라 제품 재고 12/21 주 1,105.6만 배럴(전주 -24%, 전쟁 시작 이후 -46%)',
       '콩고 12/10 45개사 구리 수출 보류, 12/17 최소 8개사 재개', '중국 구리 제련소 연합 산출 10% 감축 제안'.
   수치가 없거나('사상 최대라는 보도', '소련 붕괴 이후 최저라는 보도') 비교 기준이 없는 항목은 쓰지 마라.
   자료에 수치가 있으면 반드시 그 수치와 비교 대상(전주·전월·전년·전쟁 전 등)을 함께 적어라.
2) 이번 기간 안에 나온 업계 인물·경영진의 발언 — '이번 기간 콜'로 표시된 자료와, 기사에 실린 실명 업계 인물의 직접 발언만.
   누가(회사·직책) 언제 말했는지 문장 끝 괄호에.

쓰지 말 것:
- 이번 기간보다 앞서 나온 콜·발언을 사실처럼 다시 쓰는 것. '비교 기준용 과거 콜' 자료는 지금 수치와 비교할 때만 기준값으로 짧게 인용하라
  (예: '20.00달러/배럴 — 발레로가 2026년 10월 콜에서 말한 30~35달러보다 낮음').
- 기관·정부의 전망·추정(IEA·EIA·OPEC·정부 전망, 증권사 전망). 독자는 남의 전망을 원하지 않는다.
- 출처가 불분명한 기사 주장, 해설, 원인 단정, '(해석)', '확인할 수 없다', '비교가 어렵다' 같은 문장.
- 수급 전체에 영향이 작은 지엽적 단일 사건(광산 한 곳 파업·사고 등). 단, 세계·주요 지역 공급에서 차지하는 비중이 수치로 크면 써도 된다.
- 가격표 숫자를 나열만 하는 것. 가격 수치는 수급 사실과 엮일 때만.
- 같은 사실을 두 번(다른 업종 칸에서도) 쓰지 마라. 아래 '이미 쓴 내용'과 겹치면 빼라. 2주 전 정리에 이미 나온 사실도 새 수치가 없으면 빼라.

방향 표시: 각 항목에 그 사실이 해당 원자재 가격에 위로(공급 축소·수요 증가), 아래로(공급 증가·수요 감소), 중립 중 어디로 작용할 수 있는지 side로 표시.
쓸 내용이 없는 업종은 items를 빈 배열로 두어라 (억지로 채우지 마라).
월·분기에는 연도를 붙이고, 각 항목 끝에 근거 시점 [12/23 기사], [2026년 12월 콜]을 붙여라. bp는 %p로. 쉬운 한국어, 짧은 문장.
본문에 [A12] 같은 자료 번호를 쓰지 말고 refs에만."""

SEC_SCHEMA = {"type": "object", "properties": {"sections": {"type": "array", "items": {"type": "object", "properties": {
    "title": {"type": "string", "enum": TOPICS},
    "items": {"type": "array", "items": {"type": "object", "properties": {
        "text": {"type": "string", "description": "사실 1~2문장 (수치·비교 기준·시점 포함)"},
        "side": {"type": "string", "enum": ["위로", "아래로", "중립"]},
        "refs": {"type": "array", "items": {"type": "string"}}}, "required": ["text", "side"]},
        "description": "중요한 것만 0~6개"}},
    "required": ["title", "items"]}}}, "required": ["sections"]}


def synthesize(prices, arts, calls, stocks_, prev, model, names, since):
    def lvl(r):
        if "y1v" not in r:
            return ""
        return (f", 1년 전 {fmt_num(r['y1v'])}, 52주 범위 {fmt_num(r['lo52'])}~{fmt_num(r['hi52'])}")
    p_lines = [f"{r['name']}: {fmt_num(r['last'])} {r['unit']} ({r['d']} 종가) 2주 {r['w2']:+.2f}{'' if r.get('abs') else '%'}{lvl(r)}"
               for r in prices]
    a_lines = []
    for i, x in enumerate(arts):
        body = x.get("text") or x.get("desc") or ""
        a_lines.append(f"[A{i + 1}] ({x['source']}, {x['date']:%m/%d} 게시) {x['title']}\n{body}" if x.get("date")
                       else f"[A{i + 1}] ({x['source']}) {x['title']}\n{body}")

    def call_line(j, c):
        pts = "\n".join(f"  - [{p['topic']}] {p['text']}" for p in c["points"])
        return f"[C{j + 1}] {names.get(c['ticker'], c['ticker'])}({c['ticker']}) {c['q']} 콜 ({c['date']})\n{pts}"
    new_calls = [call_line(j, c) for j, c in enumerate(calls) if c["date"] > since]
    old_calls = [call_line(j, c) for j, c in enumerate(calls) if c["date"] <= since]
    material = ("# 가격표 (야후 선물 종가, 수급 사실과 엮을 때만 사용)\n" + "\n".join(p_lines) +
                f"\n\n# 이번 기간({since} 이후) 기사\n" + "\n\n".join(a_lines) +
                f"\n\n# 이번 기간 콜 ({since} 이후) — 발언으로 쓸 수 있음\n" + ("\n\n".join(new_calls) or "(없음)") +
                "\n\n# 비교 기준용 과거 콜 — 단독 사실로 쓰지 말고, 이번 기간 수치와 비교할 때 기준값으로만\n" + ("\n\n".join(old_calls) or "(없음)") +
                ("\n\n# 2주 전 정리에 이미 나온 사실 (새 수치 없으면 반복 금지)\n" + prev if prev else ""))
    rep, written = {"sections": []}, []
    for group in (TOPICS[0:3], TOPICS[3:6], TOPICS[6:]):
        try:
            part = ask_claude_schema(
                material + ("\n\n# 이미 쓴 내용 (다른 업종 칸) — 반복 금지\n" + "\n".join(written) if written else "") +
                f"\n\n위 자료로 다음 업종만 정리하라: {', '.join(group)}. 규칙을 엄격히 지켜라.",
                SEC_SCHEMA, system=SYSTEM, max_tokens=10000, model=model, name="sections")
            secs = [x for x in part.get("sections", []) if isinstance(x, dict) and x.get("title") in group]
            rep["sections"] += secs
            written += [f"[{x['title']}] {i.get('text', '')}" for x in secs for i in x.get("items") or [] if isinstance(i, dict)]
        except Exception as e:  # noqa: BLE001 — 한 묶음이 실패해도 나머지는 보냄
            print(f"업종 묶음 {group} 실패: {e}", file=sys.stderr)
    return rep


def ref_links(refs, arts, calls, names):
    out = []
    for r in refs or []:
        m = re.match(r"([AC])(\d+)$", str(r).strip())
        if not m:
            continue
        k = int(m.group(2)) - 1
        if m.group(1) == "A" and 0 <= k < len(arts):
            out.append(f'<a href="{html_escape(arts[k]["link"])}">{html_escape(arts[k]["source"] or "기사")}</a>')
        elif m.group(1) == "C" and 0 <= k < len(calls):
            c = calls[k]
            out.append(f'<a href="{html_escape(c["url"])}">{c["ticker"]} 콜</a>')
    out = list(dict.fromkeys(out))
    return f" ({', '.join(out[:3])})" if out else ""


def linkify(text, arts, calls, names):
    """본문에 섞여 들어간 [A12][C3] 같은 자료 번호를 떼어 끝에 출처 링크로 붙임."""
    refs = re.findall(r"\[([AC]\d+)\]", text)
    body = re.sub(r"\s*\[[AC]\d+\](?:\s*\[[AC]\d+\])*", "", text).strip()
    return html_escape(body) + ref_links(refs, arts, calls, names)


ICON = {"원유·OSP·유조선": "🛢", "정유·석유제품": "⛽", "석유서비스·해양시추": "🛠", "석탄": "⚫",
        "금·은": "🥇", "비철금속": "🔩", "비료·황": "🌾", "운송·경기": "🚂"}


def send_blocks(blocks, limit=3800):
    cur = ""
    for b in blocks:
        if cur and len(cur) + len(b) + 2 > limit:
            send_message(cur, limit=None)
            time.sleep(1.2)
            cur = ""
        while len(b) > limit:  # 한 블록이 너무 길면 줄 단위로 나눔
            cut = b.rfind("\n", 0, limit)
            cut = cut if cut > 0 else limit
            send_message(b[:cut], limit=None)
            time.sleep(1.2)
            b = b[cut:].lstrip("\n")
        cur = (cur + "\n\n" + b) if cur else b
    if cur:
        send_message(cur, limit=None)


def main():
    cfg = load_config()["commodities"]
    st = load_state("commodities")
    now = dt.datetime.now(KST)
    last = st.get("last_sent")
    if "--now" not in sys.argv and "--force" not in sys.argv and last and \
            (now.date() - dt.date.fromisoformat(last)).days < cfg.get("every_days", 14) - 1:
        print(f"직전 발송 {last} → 격주가 안 돼 건너뜀")
        return
    if not llm_available():
        print("ANTHROPIC_API_KEY 없음 → 중단")
        return
    since = last if last and (now.date() - dt.date.fromisoformat(last)).days <= 21 else ago(14)
    hours = min(21, max(14, (now.date() - dt.date.fromisoformat(since)).days)) * 24
    names = {c["t"]: c["name"] for c in cfg["companies"]}
    try:
        prices = price_table(cfg, since)
        items = collect_articles(cfg, hours)
        arts = pick_articles(items, cfg.get("pick_model"), cfg.get("max_articles", 45))
        with ThreadPoolExecutor(6) as ex:
            for x, t in zip(arts, ex.map(lambda x: article_text(x["link"]), arts)):
                x["text"] = t
        # 본문이 없고 제목·요약에 숫자도 없는 기사는 수치 사실을 뽑을 수 없으니 뺌
        arts = [x for x in arts if x.get("text") or re.search(r"\d", x["title"] + " " + (x.get("desc") or ""))]
        calls = company_calls(cfg, st, cfg.get("model"))
        save_state("commodities", st)
        for c in calls:
            c["new"] = c["date"] > since
        order_t = [c["t"] for c in cfg["companies"]]
        calls.sort(key=lambda c: order_t.index(c["ticker"]) if c["ticker"] in order_t else 99)
        stx = stocks(cfg, since)
        rep = synthesize(prices, arts, calls, stx, st.get("prev_summary", ""), cfg.get("model"), names, since)
    except Exception as e:
        notify_error_once("원자재 격주 정리", e)
        raise

    # ---- 메시지 1: 업황 (업종별 사실만, 내용 없는 업종은 생략) ----
    blocks = [f"🌐 <b>원자재 수급 사실 (격주)</b> — {dt.date.fromisoformat(since):%m/%d}~{now:%m/%d}\n"
              "<i>🔼 가격 위로 작용할 수 있는 사실 · 🔽 아래로 · • 중립</i>"]
    mark = {"위로": "🔼", "아래로": "🔽"}
    by_title = {x["title"]: x for x in rep.get("sections", []) if isinstance(x, dict)}
    for t in TOPICS:   # 칸은 항상 그대로, 쓸 사실이 없으면 '특이사항 없음'
        xs = [x for x in (by_title.get(t) or {}).get("items") or [] if isinstance(x, dict) and x.get("text")]
        lines = [f"{mark.get(x.get('side'), '•')} {linkify(x['text'] + ''.join(f'[{r}]' for r in (x.get('refs') or [])), arts, calls, names)}"
                 for x in xs] or ["특이사항 없음"]
        blocks.append(f"{ICON.get(t, '•')} <b>{html_escape(t)}</b>\n" + "\n".join(lines))
    send_blocks(blocks)

    # ---- 메시지 2: 관련 기업 주가 · 저항대 ----
    time.sleep(1.5)
    groups = {}
    for s in stx:
        groups.setdefault(s["group"], []).append(s)
    lines = [f"📊 <b>관련 기업 주가 (2주)</b> — {dt.date.fromisoformat(since):%m/%d}~{stx[0]['a'][-1]['d'][5:].replace('-', '/') if stx else ''}"]
    for g, lst in groups.items():
        lines.append(f"<b>{html_escape(g)}</b> " + " · ".join(f"{s['t']} {s['w2']:+.1f}%" for s in lst))
    broke = [s for s in stx if s.get("broke")]
    near = [s for s in stx if s.get("near")]
    lines.append("")
    if broke:
        lines.append(f"🚀 <b>저항대 돌파 {len(broke)}개</b>")
        for s in broke:
            z = s["broke"]
            what = (f"{z['n']}번 막혔던 저항대 {fmt_num(z['low'])}~{fmt_num(z['top'])}" if z["n"] >= 2
                    else f"52주 고점 {fmt_num(z['top'])}")
            vol = f", 거래량 평소의 {z['vol']:.1f}배" if z.get("vol") else ""
            hi = " · 52주 신고가" if z.get("hi52") and z["n"] >= 2 else ""
            lines.append(f"• <b>{s['t']}</b> {html_escape(s['name'])}: {what} 돌파, 현재 {fmt_num(s['a'][-1]['c'])} "
                         f"(저항대 위 {z['over']:+.1f}%{vol}{hi})")
    else:
        lines.append("🚀 <b>저항대 돌파 없음</b>")
    if near:
        lines.append("⏳ 저항대 3% 안쪽 접근: " + ", ".join(
            f"{s['t']}({fmt_num(s['near']['top'])}까지 {s['near']['gap']:.1f}%)" for s in near))
    lines.append("<i>저항대: 최근 2년간 3주 넘는 간격으로 2번 이상 막혔고 그 뒤 한 번도 뚫린 적 없는 고점대(2.5% 범위), 또는 52주 고점. 종가가 1% 넘게 올라서면 돌파.</i>")
    send_message("\n".join(lines), limit=None)
    if broke:
        imgs = []
        for s in broke[:10]:
            z = s["broke"]
            p = OUT_DIR / f"bo_{s['t']}.png"
            bo_chart(s["a"], f"{s['t']} {s['name']} — 저항대 {fmt_num(z['top'])} 돌파", z["top"], p)
            imgs.append((str(p), f"{s['t']} {html_escape(s['name'])}"))
        try:
            send_media_group(imgs, silent=True)
        except Exception as e:  # noqa: BLE001
            print(f"차트 전송 실패: {e}", file=sys.stderr)

    st["prev_summary"] = "\n".join(f"[{x['title']}] {i.get('text', '')}" for x in rep.get("sections", [])
                                   for i in x.get("items") or [] if isinstance(i, dict))[:8000]
    st["last_sent"] = now.date().isoformat()
    save_state("commodities", st)


if __name__ == "__main__":
    main()
