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
        "아래는 최근 2주 원자재·에너지·해운·비료·금속·화물운송·물가 기사 목록이다. 경기·물가와 원자재 수급(산업별 수요, 공급 차질, 재고, "
        "수급 부족·과잉 전망, 가격 움직임의 원인, 지역별 교역 흐름, 운임, 설비 증설·폐쇄)을 판단하는 데 가장 도움이 되는 기사를 "
        f"최대 {n}개 골라라. 구체적 수치가 있거나 원인·결과를 설명하는 기사를 우선하고, 주가 전망·광고·중복은 빼라. "
        "주제가 한쪽으로 쏠리지 않게 원유·정유·유조선·석유서비스·석탄·금은·비철·비료·황·운송을 고루 담아라.\n\n" + "\n".join(lines),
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
        "경영진의 업황 전망과 근거, 업계 전체에 시사점이 있는 회사 계획(증산·감산·투자 축소 등).\n"
        "규칙: 각 항목 1~2문장, 수치가 있으면 반드시 포함(bp는 %p로: 110bp=1.1%p), 발언자 직책을 앞에 적기(예: 'CEO:'), "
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
        if e["url"] not in calls:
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
                calls[e["url"]] = {"ticker": e["ticker"], "date": e["date"], "q": e["q"], **d}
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
SYSTEM = """너는 원자재 수급으로 경기와 물가를 읽는 시니어 매크로·원자재 애널리스트다. 2주마다 정리한다.
목표는 종목 발굴이 아니라, 독자가 다음을 이해하게 하는 것이다:
- 지금 경기가 어떤 국면인가 (원자재 수요로 본 실물 경기: 확장·둔화·바닥 다지기 등과 근거)
- 물가·인플레이션에 어떤 압력이 있는가 (에너지·금속·비료·운임이 소비자·생산자 물가로 번지는 경로, 압력이 커지는지 줄어드는지)
- 원자재별로 수요가 늘고 있는가, 늘고 있다면 어느 산업(데이터센터·전력망·전기차·건설·철강·농업·석유화학 등)에서인가
- 공급이 꼬이고 있는가 (광산 사고·품위 하락·제련 병목·수출통제·제재·정유설비 피해·증설 지연 등)
- 그래서 수급 균형은 부족인가 과잉인가, 어느 정도 규모인가 (재고·부족분 추정치 등 수치로)
- 최근 가격 움직임의 '진짜 원인'은 무엇인가. 흔히 말하는 설명(예: '전방 수요 부진')이 맞는지 자료로 검증하라.
  수요 말고도 달러·금리, 투기 포지션 정리, 관세 차익거래로 쌓였던 재고 풀림, 중국 재고 조정, 계절성, 공급 회복 등 다른 원인이 있는지 따져라.
- 그 움직임이 일시적인지 구조적인지, 판단 근거와 앞으로 무엇을 보면 확인할 수 있는지
- 원자재 가격이 다시 산업(원가·마진·투자)과 경기에 어떤 영향을 주는가

예시(이런 깊이를 원함):
"구리 가격이 오를 때는 데이터센터 전선·전력망 투자로 수요가 는다는 설명이 많았는데, 최근 가격이 내리자 전방 수요 부진 우려가 나온다.
자료를 보면 ①중국 실수요 지표(가공업체 가동률, 재고 감소 속도)는 어떤지 ②미국 관세를 앞두고 COMEX로 몰렸던 재고가 풀린 영향은 없는지
③광산 공급 차질(정광 부족, 제련 수수료 TC/RC 하락)은 여전한지를 나눠 봐야 한다. 정광 수수료가 여전히 바닥이라면 공급 쪽 긴장은 그대로이고,
하락은 수요 붕괴보다 재고 이동·포지션 정리에 가까울 수 있다(해석)."
원유·정유 예시: 사우디 OSP가 낮은데도 운임 때문에 아시아 도착 원가가 싸지 않았고, 유럽은 정유설비 부족으로 제품을 수입하며,
러시아 정유설비 손상이 단기간에 복구되지 않는다는 콜 발언 — 이런 지역 간 흐름과 설비 상황을 엮어 '제품 공급 부족 → 정제마진·물가 압력'으로 연결해라.

규칙:
- 수치·사실은 제공된 자료(가격표, 기사, 콜 발언)에 있는 것만 쓴다. 지어내지 마라. 자료끼리 연결한 해석은 '(해석)'으로 표시하라.
- 각 항목 근거 자료 번호(A3, C5 등)를 refs에 넣어라. 가격표 수치는 refs 없이 써도 된다.
- 기업 이야기는 업황 증거(콜에서 말한 수요·재고·가동률·설비 계획)로만 쓰고, 어느 주식이 유리하다는 식의 투자 판단은 쓰지 마라.
- bp는 %p로 바꿔라(110bp = 1.1%p). 비교 대상(2주 전, 직전 분기, 전년)이 있으면 괄호로.
- 자료가 없는 주제는 '이번 2주 새 자료 없음' 한 줄만. 자료가 부족해 판단이 어려우면 그렇다고 솔직히 써라.
- 쉬운 한국어, 짧은 문장. 약어는 처음 한 번 풀어 써라(OSP=공식판매가격, TC/RC=제련 수수료 등).

시점·기준 표기 (독자가 '언제, 무엇 대비'를 헷갈리지 않게):
- 월·분기를 쓸 때는 반드시 연도를 붙여라: '2027년 1월 선적분 OSP', '2026년 11월 철도 물동량', '2026년 3분기 콜'.
- 근거의 시점을 항목 끝에 대괄호로 붙여라: [2026년 10~11월 기업 콜], [12/8 기사], [가격표 12/11 종가].
  그러면 '콜은 오래된 자료' 같은 별도 주의 문구는 쓰지 마라.
- 증감률에는 기준을 반드시 붙여라: '11월 한 달, 전년 같은 달 대비 +7.7%', '1~9월 누적, 전년 대비 -3%', '전월 대비', '전 분기 대비'.
  자료에 기준이 없으면 '(기준 미표기)'라고 써라.
- 누적 수치만 있으면 최근 3개월·최근 1개월 흐름도 자료에서 찾아 붙이고, 없으면 '최근 월별 흐름은 자료 없음'이라고 써라.
- 운임·가격·수수료 같은 수준 수치는 가능하면 직전 분기·전년 같은 때와 비교해 변화 방향과 폭을 함께 써라.
- 가격 변화는 이 정리가 격주라는 점에 맞춰 '2주 변화'를 기본으로 써라. 3개월·연초 대비는 지금 가격 수준을 설명할 때만,
  '참고로'처럼 구분해서 짧게.
- 가격 수준을 말할 때는 가격표의 1년 전 값, 52주 고점·저점, 2년 평균을 써서 '예년·올해 중 어느 수준인지'를 알려라.
- 특정 인물·회사의 발언이나 주장은 문장 끝 괄호에 누가 했는지 적어라: '(프론트라인 CEO, 2026년 3분기 콜)', '(로이터 12/9 기사)'.
- 판단(예: '수요 붕괴보다 재고·포지션 요인')을 쓸 때는 그 근거 자료를 구체적으로 나열하고, 반대 증거도 함께 적어라.
  근거가 약하면 '판단하기에 자료 부족'이라고 써라. 한두 개 수치로 단정하지 마라.
- 본문 문장 안에 [A12] 같은 자료 번호를 쓰지 마라. 자료 번호는 refs에만.

구성:
- headline·macro(요약)는 결론과 핵심 수치만 짧게 쓰되, 각 수치의 시점·기준(언제, 무엇 대비)은 꼭 붙여라. 세부 맥락은 넣지 마라.
- sections(세부)에서 흐름을 충분히 설명하라: 이 사실이 왜 중요한지, 이전과 비교해 얼마나 달라졌는지, 수급·가격에 어떤 의미인지.
  사실을 나열만 하지 말고 '무엇이 → 어떻게 → 그래서 무엇을 뜻하는지'로 이어서 써라."""

OUT_SCHEMA = {"type": "object", "properties": {
    "headline": {"type": "array", "items": {"type": "string"}, "description": "한눈에 보기 3~6줄: 결론+핵심 수치(시점·기준 포함), 세부 맥락 없이"},
    "macro": {"type": "object", "properties": {
        "economy": {"type": "array", "items": {"type": "string"}, "description": "원자재 수요로 본 경기 국면과 근거 2~4줄 (수치마다 시점·기준: 예 '2026년 11월 한 달, 전년 대비')"},
        "inflation": {"type": "array", "items": {"type": "string"}, "description": "물가 압력 방향(커짐/줄어듦)과 경로 2~4줄"},
        "demand_by_industry": {"type": "array", "items": {"type": "string"}, "description": "수요가 늘거나 줄고 있는 산업과 해당 원자재"},
        "supply_stress": {"type": "array", "items": {"type": "string"}, "description": "공급이 꼬인 곳과 수급 불균형 규모"}},
        "required": ["economy", "inflation"]},
    "indicators": {"type": "array", "items": {"type": "object", "properties": {
        "name": {"type": "string"}, "value": {"type": "string"}, "change": {"type": "string"},
        "as_of": {"type": "string"}, "ref": {"type": "string"}}, "required": ["name", "value", "ref"]},
        "description": "가격표에 없는 지표 중 기사에 수치가 있는 것 (OSP, VLCC 운임, 정제마진, DAP·요소·칼륨, 황, 텅스텐 APT, 아연, 제철탄, 철광석 등)"},
    "sections": {"type": "array", "items": {"type": "object", "properties": {
        "title": {"type": "string", "enum": TOPICS},
        "verdict": {"type": "string", "description": "한 줄 진단: 수급(부족/균형/과잉)·가격 움직임의 주된 원인·일시적인지 구조적인지"},
        "points": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"}, "refs": {"type": "array", "items": {"type": "string"}}},
            "required": ["text"]}}}, "required": ["title", "points"]}},
    "changes": {"type": "array", "items": {"type": "string"}, "description": "2주 전 정리와 달라진 점"},
    "watch": {"type": "array", "items": {"type": "string"}, "description": "판단을 확인할 다음 2주 지표·이벤트"},
}, "required": ["headline", "sections"]}


def synthesize(prices, arts, calls, stocks_, prev, model, names):
    def lvl(r):
        if "y1v" not in r:
            return ""
        return (f", 1년 전 {fmt_num(r['y1v'])}, 52주 범위 {fmt_num(r['lo52'])}~{fmt_num(r['hi52'])}, "
                f"2년 평균 {fmt_num(r['avg2y'])}")
    p_lines = [f"{r['name']}: {fmt_num(r['last'])} {r['unit']} ({r['d']} 종가) 2주 {r['w2']:+.2f}{'' if r.get('abs') else '%'}, "
               f"3개월 {r['m3']:+.2f}{'' if r.get('abs') else '%'}, 연초 {r['ytd']:+.2f}{'' if r.get('abs') else '%'}{lvl(r)}"
               for r in prices]
    a_lines = []
    for i, x in enumerate(arts):
        body = x.get("text") or x.get("desc") or ""
        a_lines.append(f"[A{i + 1}] ({x['source']}, {x['date']:%m/%d} 게시) {x['title']}\n{body}" if x.get("date")
                       else f"[A{i + 1}] ({x['source']}) {x['title']}\n{body}")
    c_lines = []
    for j, c in enumerate(calls):
        pts = "\n".join(f"  - [{p['topic']}] {p['text']}" for p in c["points"])
        c_lines.append(f"[C{j + 1}] {names.get(c['ticker'], c['ticker'])}({c['ticker']}) {c['q']} 콜 (콜 날짜 {c['date']}, 근거 표기 예: [{c['date'][:4]}년 {int(c['date'][5:7])}월 콜])"
                       f"{' ← 지난 정리 이후 새 콜' if c.get('new') else ''}\n{pts}")
    s_lines = [f"{s['t']} {s['name']}({s['group']}): 2주 {s['w2']:+.1f}%, 연초 {s['ytd']:+.1f}%" for s in stocks_]
    prompt = ("# 가격표 (야후 선물 종가)\n" + "\n".join(p_lines) +
              "\n\n# 관련 기업 주가\n" + "\n".join(s_lines) +
              "\n\n# 최근 2주 기사\n" + "\n\n".join(a_lines) +
              "\n\n# 관련 기업 최근 어닝콜 업황 발언\n" + "\n\n".join(c_lines) +
              ("\n\n# 2주 전 정리의 요점 (달라진 점 비교용)\n" + prev if prev else "") +
              "\n\n위 자료로 격주 원자재·경기 업황 정리를 작성하라. sections는 " + ", ".join(TOPICS) +
              " 순서로 모두 넣고, 섹션마다 verdict 한 줄과 3~7개 항목. 각 섹션 항목은 ①가격 움직임 ②원인 진단(수요·공급·재고·금융/투기·정책 중 무엇이 주인지, 통념 검증) "
              "③수급 균형과 규모 ④일시적/구조적 판단 근거 ⑤산업·물가로의 파급 순서로 써라. "
              "원유·정유는 OSP, 아시아 조달처 변화, 운임, 정제마진, 지역별 정유설비 증설·폐쇄, 러시아 설비 피해를 엮어라.")
    return ask_claude_schema(prompt, OUT_SCHEMA, system=SYSTEM, max_tokens=14000, model=model, name="report")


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
        calls = company_calls(cfg, st, cfg.get("model"))
        save_state("commodities", st)
        for c in calls:
            c["new"] = c["date"] > since
        order_t = [c["t"] for c in cfg["companies"]]
        calls.sort(key=lambda c: order_t.index(c["ticker"]) if c["ticker"] in order_t else 99)
        stx = stocks(cfg, since)
        rep = synthesize(prices, arts, calls, stx, st.get("prev_summary", ""), cfg.get("model"), names)
    except Exception as e:
        notify_error_once("원자재 격주 정리", e)
        raise

    # ---- 메시지 1: 업황 ----
    blocks = [f"🌐 <b>원자재·경기 업황 (격주)</b> — {dt.date.fromisoformat(since):%m/%d}~{now:%m/%d}"]
    if rep.get("headline"):
        blocks.append("<b>한눈에 보기</b>\n" + "\n".join(f"• {linkify(h, arts, calls, names)}" for h in rep["headline"]))
    mac = rep.get("macro") or {}
    for key, title in (("economy", "🏭 경기"), ("inflation", "💸 물가 압력"),
                       ("demand_by_industry", "📦 산업별 원자재 수요"), ("supply_stress", "⚠️ 공급 차질·수급 불균형")):
        if mac.get(key):
            blocks.append(f"<b>{title}</b>\n" + "\n".join(f"• {linkify(h, arts, calls, names)}" for h in mac[key]))
    if rep.get("changes"):
        blocks.append("<b>2주 전과 달라진 점</b>\n" + "\n".join(f"• {linkify(h, arts, calls, names)}" for h in rep["changes"]))
    blocks.append("<b>📈 가격</b> (선물 종가)\n" + "\n".join(render_prices(prices)))
    if rep.get("indicators"):
        il = []
        for x in rep["indicators"]:
            extra = " · ".join(v for v in (x.get("change"), x.get("as_of")) if v)
            il.append(f"• {html_escape(x['name'])} <b>{html_escape(x['value'])}</b>"
                      f"{' (' + html_escape(extra) + ')' if extra else ''}{ref_links([x.get('ref')], arts, calls, names)}")
        blocks.append("<b>📰 기사로 확인한 지표</b>\n" + "\n".join(il))
    order = {t: i for i, t in enumerate(TOPICS)}
    for sec in sorted(rep.get("sections", []), key=lambda s: order.get(s["title"], 99)):
        pts = [f"• {linkify(p['text'] + ''.join(f'[{r}]' for r in (p.get('refs') or [])), arts, calls, names)}" for p in sec["points"]]
        vd = f"\n<i>진단: {linkify(sec['verdict'], arts, calls, names)}</i>" if sec.get("verdict") else ""
        blocks.append(f"{ICON.get(sec['title'], '•')} <b>{html_escape(sec['title'])}</b>{vd}\n" + "\n".join(pts))
    if rep.get("watch"):
        blocks.append("<b>👀 다음 2주 확인할 것</b>\n" + "\n".join(f"• {linkify(h, arts, calls, names)}" for h in rep["watch"]))
    new_calls = [c for c in calls if c.get("new")]
    if new_calls:
        blocks.append("🎙 이번에 새로 반영한 콜: " + ", ".join(
            f'<a href="{html_escape(c["url"])}">{c["ticker"]} {c["q"]}</a>' for c in new_calls))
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

    st["prev_summary"] = "\n".join(rep.get("headline", []) + (rep.get("macro") or {}).get("economy", []) +
                                   (rep.get("macro") or {}).get("inflation", []) + [
        f"[{s['title']} 진단] {s.get('verdict', '')}" for s in rep.get("sections", [])] + [
        f"[{s['title']}] " + " / ".join(p["text"] for p in s["points"][:3]) for s in rep.get("sections", [])])[:6000]
    st["last_sent"] = now.date().isoformat()
    save_state("commodities", st)


if __name__ == "__main__":
    main()
