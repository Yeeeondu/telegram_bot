"""관심 기업 분기 실적 정리 (AI 활용 여부와 관계없이 매 분기).

미국: 모틀리풀 어닝콜 원문(어닝콜 체크가 모아 둔 목록) + SEC 실적 보도자료(8-K) + 나스닥 EPS 예상치
일본: TDnet 결산단신·설명자료 PDF (+ 리크루트는 회사가 올리는 영문 콜 원문으로 질의응답까지)
홍콩: HKEX 실적·영업 업데이트 공시 (팝마트)

python src/watch_calls.py --us     # 미국 (아침)
python src/watch_calls.py --asia   # 일본·홍콩 (오후 4시 이후, 일본 장 마감 뒤)
"""
import datetime as dt
import html as _html
import io
import re
import sys
import time

import requests

from common import UA, html_escape, load_config, load_state, notify_error_once, save_state, send_message
from news import ask_claude_schema, google_news, llm_available

H = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9,ja;q=0.8"}
KST = dt.timezone(dt.timedelta(hours=9))
JST = KST
HKT = dt.timezone(dt.timedelta(hours=8))


def today():
    return dt.datetime.now(KST).date()


def clean(s):
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def pdf_text(url, cap=40000):
    r = requests.get(url, headers=H, timeout=60)
    r.raise_for_status()
    try:
        from pypdf import PdfReader
        rd = PdfReader(io.BytesIO(r.content))
        txt = "\n".join((p.extract_text() or "") for p in rd.pages[:60])
    except Exception as e:  # noqa: BLE001
        print(f"pypdf 실패 {url}: {e}", file=sys.stderr)
        import subprocess
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
            f.write(r.content)
            f.flush()
            txt = subprocess.run(["pdftotext", "-layout", f.name, "-"], capture_output=True, text=True).stdout
    txt = re.sub(r"[ \t　]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n", txt)
    return txt[:cap]


def yahoo_bars(sym):
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                     params={"range": "6mo", "interval": "1d"}, headers=H, timeout=30)
    res = r.json()["chart"]["result"][0]
    off = res["meta"].get("gmtoffset", 0)
    q = res["indicators"]["quote"][0]
    return [(dt.datetime.utcfromtimestamp(t + off).date().isoformat(), c)
            for t, c in zip(res["timestamp"], q["close"]) if c is not None]


def move(sym, react_day):
    """react_day 종가 / 직전 거래일 종가. 아직 그날 종가가 없으면 None."""
    bars = yahoo_bars(sym)
    days = [d for d, _ in bars]
    if react_day not in days:
        later = [d for d in days if d > react_day]
        if not later:
            return None
        react_day = later[0]
    i = days.index(react_day)
    if i == 0:
        return None
    return 100 * (bars[i][1] / bars[i - 1][1] - 1), react_day


def next_bday(d):
    d = dt.date.fromisoformat(d) + dt.timedelta(days=1)
    while d.weekday() >= 5:
        d += dt.timedelta(days=1)
    return d.isoformat()


# ───────────────────────── 정리 (공통) ─────────────────────────
SYSTEM = """너는 기업 실적을 한국 개인투자자에게 정리해 주는 애널리스트다. 제공된 자료(실적 발표문·결산 자료·콜 원문·예상치·기사)만 근거로,
지정된 형식의 항목을 한국어로 채운다.

규칙:
- 숫자는 자료에 있는 것만. 지어내지 마라. 없으면 그 항목을 빼거나 '미공시'라고 써라.
- 컨센서스(시장 예상치)는 제공된 예상치·기사에 명시된 것만 쓰고, 실제와의 차이(%)를 계산해 붙여라. 없으면 비교하지 말고
  일본 회사는 회사 계획(가이던스) 대비 진척률·달성률을 대신 적어라.
- 전년 동기 대비(YoY), 직전 분기 대비(QoQ)는 자료에 있거나 계산 가능할 때 붙여라. bp는 %p로(110bp=1.1%p).
- 금액 표기: 미국은 $35.44B·$120M 형식, 일본은 억엔(예: 1,215.5억엔), 중국·홍콩은 억위안.
- 조정(Non-GAAP) 수치와 GAAP 수치를 구분해 표시하라.
- 질의응답(qa)이 이 정리의 가장 중요한 부분이다. 자료에 질의응답이 있으면 의미 있는 문답을 최대한 많이(보통 8~15개, 원문 문답 수만큼까지) 담아라. 질문자 이름(소속)과 답변자 직책을 who에 적어라.
  질문(q)과 답변(a)은 요약하거나 '~라고 했습니다/답했습니다' 식으로 옮겨 쓰지 말고, 원문에서 핵심 문장을 골라 그대로 직역하라.
  말한 사람의 1인칭 그대로("저희는 ~로 보고 있습니다", "~입니까?")여야 한다. 원문에 없는 말을 덧붙이지 말고,
  문장을 건너뛴 곳은 '…'로 표시하라. 질문은 1~3문장, 답변은 핵심 문장 4~8개로 충분히 길게. 답을 피했으면 피한 그 말을 그대로 옮겨라.
  일본어·영어 원문 모두 같은 방식. 질의응답 자료가 없으면 빈 배열.
- message(경영진 핵심 메시지)도 경영진 발언 원문에서 가장 중요한 1~3문장을 그대로 직역해 따옴표로 묶어라. 발언 원문이 없으면 자료 내용을 짧게 정리.
- quality_score: 1~10. 예상치 대비 매출·이익, 가이던스 방향, 핵심 지표 추세, 이익률 변화를 종합한 실적의 질.
- 쉬운 한국어, 짧은 문장."""

SCHEMA = {"type": "object", "properties": {
    "quarter": {"type": "string", "description": "예: '2026년 3분기' 또는 '2027년 3월기 2분기(4~9월 누적)'"},
    "about": {"type": "string", "description": "기업 개요 1~2문장"},
    "quality_score": {"type": "integer"},
    "results": {"type": "array", "items": {"type": "object", "properties": {
        "label": {"type": "string", "description": "예: 'EPS (Non-GAAP)', '매출', '영업이익', '영업이익률'"},
        "value": {"type": "string", "description": "예: '$3.91 (예상 $3.83, +2.09%)' 또는 '$35.44B (예상 $34.89B, +1.58%, YoY +96.67%)'"}},
        "required": ["label", "value"]}},
    "message": {"type": "string", "description": "경영진 발언 원문에서 고른 1~3문장의 직역 (따옴표, 말한 사람 직책 표시)"},
    "kpis": {"type": "array", "items": {"type": "string"},
             "description": "서프라이즈·핵심 KPI 3~6개. 형식 '[짧은 제목]: 내용' (제목 없이 써도 됨)"},
    "reaction_reason": {"type": "string", "description": "주가 반응이 주어졌을 때만: 그 원인 1~2문장"},
    "guidance": {"type": "string", "description": "다음 분기·연간 가이던스와 변화 (없으면 '가이던스 미제시')"},
    "qa": {"type": "array", "items": {"type": "object", "properties": {
        "who": {"type": "string"}, "q": {"type": "string"}, "a": {"type": "string"}},
        "required": ["who", "q", "a"]}},
    "kpi_values": {"type": "array", "items": {"type": "object", "properties": {
        "metric": {"type": "string", "description": "지표 이름 (예: '분기 판매 대수', '유료 이용자 수', 'ARPU'). 기존 지표 목록이 주어지면 그 이름을 그대로"},
        "value": {"type": "string", "description": "이번 분기 값과 단위 (예: '21.7만 대', '$27.15', '1.4백만 명')"}},
        "required": ["metric", "value"]},
        "description": "이 회사의 핵심 사업 지표(재무 숫자 말고 사업 KPI) 3~5개의 이번 분기 값"},
}, "required": ["quarter", "about", "quality_score", "results", "message", "kpis", "guidance", "qa"]}

def summarize(name, label, material, reaction_txt, model, metrics=None):
    prompt = (f"회사: {name} ({label})\n" + (f"발표 후 주가 반응: {reaction_txt}\n" if reaction_txt else "주가 반응: 아직 없음\n") +
              (f"기존에 추적하는 핵심 지표(이 이름 그대로 kpi_values에): {', '.join(metrics)}\n" if metrics else "") +
              "\n" + material + "\n\n위 자료로 실적 정리를 작성하라.")
    return ask_claude_schema(prompt, SCHEMA, system=SYSTEM, max_tokens=16000, model=model, name="report")


# ───────────────────────── 핵심 지표 흐름 (과거 콜 원문에서) ─────────────────────────
def qlabel(q):
    """'Q3 2026' → '3Q26'."""
    m = re.match(r"Q(\d) (\d{4})", q or "")
    return f"{m.group(1)}Q{m.group(2)[2:]}" if m else (q or "")


def qorder(lbl):
    m = re.match(r"(\d)Q(\d\d)", lbl)
    return (int(m.group(2)), int(m.group(1))) if m else (0, 0)


def past_calls(st, tickers, months_back=27):
    """모틀리풀 월별 목록에서 관심 회사들의 지난 2년여 원문 주소를 찾아 둠 (새 회사가 생기면 그 회사만 다시)."""
    from earnings import BASE, get, months, parse_list
    hi = st.setdefault("hist_index", {})
    todo = [t for t in tickers if t not in hi]
    if not todo:
        return hi
    start = (today().replace(day=1) - dt.timedelta(days=31 * months_back)).isoformat()
    for y, m in months(start):
        try:
            for e in parse_list(get(f"{BASE}/sitemap/{y}/{m:02d}")):
                if e["ticker"] in todo:
                    hi.setdefault(e["ticker"], [])
                    if e["url"] not in [x["url"] for x in hi[e["ticker"]]]:
                        hi[e["ticker"]].append(e)
        except Exception as err:  # noqa: BLE001
            print(f"사이트맵 {y}-{m:02d} 실패: {err}", file=sys.stderr)
        time.sleep(0.5)
    for t in todo:
        hi.setdefault(t, [])
    return hi


KPI_SCHEMA = {"type": "object", "properties": {"values": {"type": "array", "items": {"type": "object", "properties": {
    "metric": {"type": "string"}, "value": {"type": "string"}}, "required": ["metric", "value"]}}}, "required": ["values"]}


def backfill_kpis(st, ticker, metrics, current_url, limit=8):
    """지난 분기 콜 원문(최대 8개)에서 같은 지표의 그 분기 값을 뽑아 기록 (회사당 한 번)."""
    from earnings import read_transcript
    kp = st.setdefault("kpi", {}).setdefault(ticker, {"vals": {}})
    done = set(kp.setdefault("backfilled", []))
    entries = sorted([e for e in past_calls(st, [ticker]).get(ticker, []) if e["url"] != current_url],
                     key=lambda e: e["date"], reverse=True)[:limit]
    for e in entries:
        if e["url"] in done:
            continue
        try:
            tr = read_transcript(e["url"])
            body = "\n".join(f"{p['speaker']}: {p['text']}" for p in tr["paras"])[:45000]
            res = ask_claude_schema(
                f"{ticker} {e['q']} 어닝콜 원문이다. 아래 지표들의 '이 분기({e['q']})' 값을 원문에서 찾아라. "
                "원문에 그 분기 값이 명시돼 있을 때만 (전년 비교용으로 언급된 다른 분기 값은 넣지 마라). 없으면 빼라.\n"
                f"지표: {', '.join(metrics)}\n\n{body}",
                KPI_SCHEMA, max_tokens=1500, model="claude-haiku-5-5", name="kpi")
            for v in res.get("values", []):
                if v.get("metric") in metrics and v.get("value"):
                    kp["vals"].setdefault(v["metric"], {}).setdefault(qlabel(e["q"]), v["value"])
        except Exception as err:  # noqa: BLE001
            print(f"  지표 과거값 실패 {e['url']}: {err}", file=sys.stderr)
        kp["backfilled"].append(e["url"])
        save_state("watch_calls", st)


def kpi_history(st, ticker, rep, q):
    """이번 분기 값 기록 + '지표: 1Q25 x → … → 3Q26 y' 줄 만들기."""
    kp = st.setdefault("kpi", {}).setdefault(ticker, {"vals": {}})
    lbl = qlabel(q)
    for v in rep.get("kpi_values") or []:
        if isinstance(v, dict) and v.get("metric") and v.get("value"):
            kp["vals"].setdefault(v["metric"], {})[lbl] = v["value"]
    lines = []
    for metric in [v["metric"] for v in rep.get("kpi_values") or [] if isinstance(v, dict) and v.get("metric")]:
        hist = kp["vals"].get(metric, {})
        qs = sorted(hist, key=qorder)[-8:]
        if len(qs) >= 2:
            lines.append(f"- {metric}: " + " → ".join(f"{k} {hist[k]}" for k in qs))
    return lines


def badge(s):
    return "🟢" if s >= 8 else "🟡" if s >= 5 else "🔴"


def render(head, session, rep, reaction_txt, foot, links, history=None):
    b1 = [f"📊 <b>{html_escape(head)}</b> 실적발표 ({html_escape(rep.get('quarter', ''))})"]
    if session:
        b1.append(f"세션: {html_escape(session)}")
    b1.append("")
    sc = int(rep.get("quality_score") or 0)
    if sc:
        b1.append(f"🎯 실적 퀄리티: {sc}/10 {badge(sc)}")
    b1.append(f"주가 반응: {html_escape(reaction_txt or '아직 반영 전')}")
    b1 += ["", "📮 <b>기업 개요</b>", html_escape(rep.get("about", "")), "", "📊 <b>핵심 실적 vs 컨센서스</b>"]
    b1 += [f"- {html_escape(r['label'])}: {html_escape(r.get('value', ''))}" if r.get("label") else f"- {html_escape(r.get('value', ''))}"
           for r in rep.get("results", []) if isinstance(r, dict)]
    if foot:
        b1.append(f"<i>* {html_escape(foot)}</i>")
    b1 += ["", "🗣 <b>경영진 핵심 메시지</b>", html_escape(rep.get("message", "")), "", "🔥 <b>서프라이즈 & 핵심 KPI</b>"]
    if history:
        b1 += ["📈 <i>핵심 지표 흐름 (지난 콜 원문 기준)</i>"] + [html_escape(h) for h in history] + [""]
    b1 += [f"- {html_escape(k)}" for k in rep.get("kpis", [])]
    if rep.get("reaction_reason") and reaction_txt:
        b1.append(f"- 주가 반응 원인: {html_escape(rep['reaction_reason'])}")
    b1 += ["", "🚀 <b>가이던스</b>", html_escape(rep.get("guidance", ""))]
    blocks = ["\n".join(b1)]
    qa = [x for x in rep.get("qa", []) if isinstance(x, dict) and x.get("q")]
    if qa:
        blocks.append(render_qa(qa))
    if links:
        blocks.append(" · ".join(f'<a href="{html_escape(u)}">{html_escape(t)}</a>' for t, u in links))
    return blocks


def render_qa(qa, title=None):
    out = [title or f"📞 <b>Q&A 요약 ({len(qa)}개)</b>"]
    for i, x in enumerate(qa, 1):
        out += [f"Q{i}: {html_escape(x.get('who', ''))}", f"- 질문: {html_escape(x.get('q', ''))}", f"- 답변: {html_escape(x.get('a', ''))}", ""]
    return "\n".join(out).rstrip()


def send_blocks(blocks, silent=False, limit=3900):
    cur = ""
    for b in blocks:
        parts = [b]
        if len(b) > limit:  # Q&A가 길면 문항 단위로 자름
            parts, piece = [], ""
            for chunk in re.split(r"\n\n(?=Q\d+:)", b):
                if piece and len(piece) + len(chunk) + 2 > limit:
                    parts.append(piece)
                    piece = ""
                piece = (piece + "\n\n" + chunk) if piece else chunk
            parts.append(piece)
        for p in parts:
            if cur and len(cur) + len(p) + 2 > limit:
                send_message(cur, silent=silent, limit=None)
                time.sleep(1.2)
                cur = ""
            cur = (cur + "\n\n" + p) if cur else p
    if cur:
        send_message(cur, silent=silent, limit=None)


def consensus_news(query, lang, around, hours=96):
    try:
        items = google_news(query, lang, hours=hours)
    except Exception as e:  # noqa: BLE001
        print(f"기사 실패 {query}: {e}", file=sys.stderr)
        return ""
    lines = [f"- ({i['source']}, {i['date']:%m/%d}) {i['title']} — {i['desc'][:300]}" for i in items[:12] if i.get("date")]
    return "\n".join(lines)


# ───────────────────────── 미국 ─────────────────────────
def sec_json(url):
    from earnings import sec_get
    return sec_get(url)


def press_release(ticker, call_date):
    """SEC 8-K(Item 2.02) 실적 보도자료(EX-99.1) 본문."""
    from earnings import cik_for
    import os
    cik = cik_for(ticker)
    if not cik:
        return "", ""
    sub = sec_json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")["filings"]["recent"]
    cd = dt.date.fromisoformat(call_date)
    ua = os.environ.get("SEC_USER_AGENT") or "data-tracker contact@example.com"
    for form, items, fdate, acc, doc in zip(sub["form"], sub.get("items", [""] * len(sub["form"])),
                                           sub["filingDate"], sub["accessionNumber"], sub["primaryDocument"]):
        if form != "8-K" or "2.02" not in (items or ""):
            continue
        if abs((dt.date.fromisoformat(fdate) - cd).days) > 4:
            continue
        base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/"
        idx = requests.get(base + "index.json", headers={"User-Agent": ua}, timeout=30).json()
        names = [x["name"] for x in idx["directory"]["item"] if x["name"].lower().endswith((".htm", ".html"))]
        ex = sorted([n for n in names if re.search(r"ex[-_]?99[-_.]?0?1|ex99|ex-99", n, re.I)], key=len)
        if not ex:
            continue
        r = requests.get(base + ex[0], headers={"User-Agent": ua}, timeout=60)
        return clean(r.text)[:30000], base + ex[0]
    return "", ""


def eps_consensus(ticker):
    try:
        r = requests.get(f"https://api.nasdaq.com/api/company/{ticker}/earnings-surprise",
                         headers={"User-Agent": UA, "Accept": "application/json"}, timeout=30)
        rows = ((r.json().get("data") or {}).get("earningsSurpriseTable") or {}).get("rows") or []
        return "\n".join(f"- {x.get('fiscalQtrEnd')} 발표 {x.get('dateReported')}: 실제 EPS {x.get('eps')}, "
                         f"예상 EPS {x.get('consensusForecast')}, 차이 {x.get('percentageSurprise')}%" for x in rows[:2])
    except Exception as e:  # noqa: BLE001
        print(f"EPS 예상치 실패 {ticker}: {e}", file=sys.stderr)
        return ""


def us_session(ticker, tr, call):
    """(세션 이름, 반응 기준일). earnings.reaction과 같은 판단."""
    from earnings import nasdaq_timing, yahoo_closes
    days = [d for d, _ in yahoo_closes(ticker)]
    release, after = call, None
    tm = nasdaq_timing(ticker, call)
    if tm in ("pre", "after"):
        after = tm == "after"
    elif tm == "missing":
        prev = [d for d in days if d < call][-1:]
        if prev and nasdaq_timing(ticker, prev[0]) == "after":
            release, after = prev[0], True
    if after is None:
        g = tr.get("greet", "")
        after = False if "good morning" in g else True if ("good afternoon" in g or "good evening" in g) else None
    if after is None:
        return "", None
    react = next_bday(release) if after else release
    return ("장후 실적 발표" if after else "장전 실적 발표"), react


def run_us(cfg, st, model):
    from earnings import read_transcript
    idx = load_state("earnings").get("index", {})
    sent = st.setdefault("sent", {})
    since = (today() - dt.timedelta(days=cfg.get("backfill_days", 100))).isoformat()
    first = not st.get("us_started")
    for c in cfg["us"]:
        lst = [e for e in idx.get(c["t"], []) if e["date"] >= since]
        if not lst:
            continue
        e = lst[-1]
        key = f"US:{c['t']}:{e['q']}"
        if key in sent:
            continue
        try:
            tr = read_transcript(e["url"])
            call = tr.get("call_date") or e["date"]
            session, react = us_session(c["t"], tr, call)
            mv = move(c["t"].replace(".", "-"), react) if react else None
            if react and mv is None and (today() - dt.date.fromisoformat(react)).days < 4:
                print(f"{c['t']}: 반응일 {react} 종가 대기")
                continue
            rx = (f"{mv[0]:+.2f}% ({'발표 다음날' if react > call or session.startswith('장후') else '발표 당일'} 종가 기준)"
                  if mv else "")
            pr, pr_url = press_release(c["t"], call)
            body = "\n".join(f"{p['speaker']}: {p['text']}" for p in tr["paras"])[:70000]
            news = consensus_news(f"{c['en']} earnings revenue estimate", "en", call, hours=24 * 6)
            material = (f"# 나스닥(Zacks 기준) EPS 예상치 — 정의가 회사 조정 EPS와 다를 수 있으니 실제 EPS 값이 회사 발표와 맞을 때만 비교에 써라\n{eps_consensus(c['t'])}\n\n# 관련 기사(예상치 확인용)\n{news}\n\n"
                        f"# 실적 보도자료 (SEC 8-K)\n{pr or '(못 찾음)'}\n\n# 어닝콜 원문 ({call})\n{body}")
            metrics = list((st.get("kpi", {}).get(c["t"], {}).get("vals") or {}).keys()) or None
            rep = summarize(c["name"], c["t"], material, rx, model, metrics)
            names = [v["metric"] for v in rep.get("kpi_values") or [] if isinstance(v, dict) and v.get("metric")]
            if names:
                backfill_kpis(st, c["t"], names, e["url"])
            history = kpi_history(st, c["t"], rep, e["q"])
            links = [("콜 원문", e["url"])] + ([("보도자료", pr_url)] if pr_url else [])
            blocks = render(f"{c['t']} {c['name']}", session, rep, rx,
                            "컨센서스: 나스닥 EPS 예상치·기사 / 실적: 보도자료·콜 원문 LLM 추출", links, history)
            send_blocks(blocks, silent=first or e["date"] < (today() - dt.timedelta(days=5)).isoformat())
            sent[key] = today().isoformat()
            save_state("watch_calls", st)
            print(f"  ✔ {c['t']} {e['q']}")
        except Exception as err:  # noqa: BLE001
            print(f"  ✘ {c['t']}: {err}", file=sys.stderr)
            fails = st.setdefault("fail", {})
            fails[key] = fails.get(key, 0) + 1
            if fails[key] >= 3:
                sent[key] = "fail"
                notify_error_once(f"관심기업 실적 {c['t']}", err)
    st["us_started"] = True


# ───────────────────────── 일본 (TDnet) ─────────────────────────
TD = "https://www.release.tdnet.info/inbs/"
ROW = re.compile(r'kjTime"[^>]*>([\d:]+)</td>\s*<td[^>]*kjCode"[^>]*>(\w+)</td>\s*<td[^>]*kjName"[^>]*>(.*?)</td>\s*'
                 r'<td[^>]*kjTitle"[^>]*>\s*<a href="([^"]+)"[^>]*>(.*?)</a>', re.S)


def tdnet_day(day):
    out, page = [], 1
    while page <= 40:
        r = requests.get(f"{TD}I_list_{page:03d}_{day.replace('-', '')}.html", headers=H, timeout=30)
        if r.status_code != 200:
            break
        r.encoding = "utf-8"
        rows = ROW.findall(r.text)
        if not rows:
            break
        for tm, code, name, href, title in rows:
            out.append({"day": day, "time": tm, "code": code[:4], "name": clean(name), "url": TD + href, "title": clean(title)})
        page += 1
        time.sleep(0.3)
    return out


def kind(title):
    if "決算短信" in title:
        return "tanshin"
    if re.search(r"質疑応答|Q&A|ＱＡ|Ｑ＆Ａ|書き起こし", title):
        return "qa"
    if re.search(r"決算説明|決算補足|説明資料|プレゼンテーション|Presentation|決算概要", title):
        return "deck"
    if re.search(r"業績予想|配当予想", title):
        return "extra"
    return None


def fy_label(title):
    m = re.search(r"(\d{4})年\s*([0-9０-９]{1,2})月期\s*(?:第\s*([0-9０-９])\s*四半期)?", title)
    if not m:
        return None, None
    z = str.maketrans("０１２３４５６７８９", "0123456789")
    y, mo = int(m.group(1)), int(m.group(2).translate(z))
    q = int(m.group(3).translate(z)) if m.group(3) else 4
    return f"{y}{mo:02d}", q


def jp_react_day(day, tm):
    # 도쿄 장: 09:00~15:30 (점심 11:30~12:30). 장 마감 후면 다음 거래일, 장 전·장중이면 당일 종가
    return next_bday(day) if tm >= "15:30" else day


def recruit_transcript(fy, q):
    url = f"https://file.recruit-holdings.com/files/en/Recruit_{fy}Q{q}_call-transcript_en.pdf"
    try:
        return pdf_text(url, cap=60000), url
    except Exception:  # noqa: BLE001
        return "", ""


def run_jp(cfg, st, model):
    sent, pend = st.setdefault("sent", {}), st.setdefault("jp_pending", {})
    codes = {c["code"]: c for c in cfg["jp"]}
    last = st.get("tdnet_scanned")
    start = dt.date.fromisoformat(last) if last else today() - dt.timedelta(days=30)
    rows, d = [], start
    while d <= today():
        if d.weekday() < 5:
            try:
                rows += [x for x in tdnet_day(d.isoformat()) if x["code"] in codes and kind(x["title"])]
            except Exception as e:  # noqa: BLE001
                print(f"TDnet {d} 실패: {e}", file=sys.stderr)
        d += dt.timedelta(days=1)
    for x in rows:   # 1) 결산단신으로 이벤트 만들기
        fy, q = fy_label(x["title"])
        if kind(x["title"]) == "tanshin" and fy:
            ek = f"JP:{x['code']}:{fy}Q{q}"
            if ek not in sent:
                pend.setdefault(ek, {"code": x["code"], "fy": fy, "q": q, "day": x["day"], "time": x["time"], "docs": []})
    for x in rows:   # 2) 같은 회사 3일 안의 자료 붙이기
        for ev in pend.values():
            if ev["code"] == x["code"] and abs((dt.date.fromisoformat(ev["day"]) - dt.date.fromisoformat(x["day"])).days) <= 3 \
                    and x["url"] not in [dd["url"] for dd in ev["docs"]]:
                ev["docs"].append({"kind": kind(x["title"]), "title": x["title"], "url": x["url"]})
    st["tdnet_scanned"] = (today() - dt.timedelta(days=1)).isoformat()
    save_state("watch_calls", st)

    first = not st.get("jp_started")
    for ek, ev in list(pend.items()):
        c = codes[ev["code"]]
        react = jp_react_day(ev["day"], ev["time"])
        if react > today().isoformat():
            continue
        try:
            mv = move(f"{ev['code']}.T", react)
            if mv is None and (today() - dt.date.fromisoformat(react)).days < 4:
                continue
            rx = f"{mv[0]:+.2f}% ({'발표 다음 거래일' if react > ev['day'] else '발표 당일'} 종가 기준)" if mv else ""
            parts, links = [], []
            for doc in sorted(ev["docs"], key=lambda z: ["tanshin", "deck", "qa", "extra"].index(z["kind"])):
                try:
                    cap = 22000 if doc["kind"] == "tanshin" else 30000
                    parts.append(f"# {doc['title']}\n{pdf_text(doc['url'], cap)}")
                    links.append(({"tanshin": "결산단신", "deck": "설명자료", "qa": "질의응답", "extra": "공시"}[doc["kind"]], doc["url"]))
                except Exception as e:  # noqa: BLE001
                    print(f"PDF 실패 {doc['url']}: {e}", file=sys.stderr)
            qa_found = False
            if c.get("recruit"):
                t, u = recruit_transcript(ev["fy"], ev["q"])
                if t:
                    parts.append(f"# 어닝콜 원문(영문)\n{t}")
                    links.append(("콜 원문", u))
                    qa_found = True
            news = consensus_news(f"{c['ja']} 決算 市場予想", "ja", ev["day"], hours=24 * 5)
            material = ("# 정리 지침: 결산단신·설명자료의 주요 내용을 충실히 담아라. kpis에는 4~8개로 부문별 실적과 그 이유, "
                        "회사가 강조한 핵심 지표(이용자·점포·IP·상품별 수치 등), 계획 대비 진척률, 실적·배당 전망 수정, 주주환원, "
                        "다음 분기 이후 계획을 넣어라. 질의응답 원문이 없으면 qa는 빈 배열.\n"
                        f"# 결산 발표: {ev['day']} {ev['time']} (도쿄 시각)\n\n# 관련 기사(시장 예상치 확인용)\n{news}\n\n" + "\n\n".join(parts))
            rep = summarize(c["name"], f"{ev['code']}.T", material, rx, model)
            session = f"{'장 마감 후' if ev['time'] >= '15:30' else '장중' if ev['time'] >= '09:00' else '장 전'} 발표 ({ev['day'][5:].replace('-', '/')} {ev['time']} 도쿄)"
            blocks = render(f"{c['name']} ({ev['code']})", session, rep, rx,
                            "실적: TDnet 결산 자료 LLM 추출 / 예상치: 기사에 명시된 경우만", links)
            send_blocks(blocks, silent=first or ev["day"] < (today() - dt.timedelta(days=5)).isoformat())
            sent[ek] = today().isoformat()
            pend.pop(ek)
            save_state("watch_calls", st)
        except Exception as err:  # noqa: BLE001
            print(f"  ✘ {ek}: {err}", file=sys.stderr)
            fails = st.setdefault("fail", {})
            fails[ek] = fails.get(ek, 0) + 1
            if fails[ek] >= 3:
                pend.pop(ek, None)
                sent[ek] = "fail"
                notify_error_once(f"관심기업 실적 {c['name']}", err)
    st["jp_started"] = True



# ───────────────────────── 홍콩 (HKEX) ─────────────────────────
HKEX = "https://www1.hkexnews.hk"
HK_KEEP = re.compile(r"RESULTS|BUSINESS UPDATE", re.I)
HK_SKIP = re.compile(r"DATE OF BOARD MEETING|NOTICE OF BOARD|CLOSURE OF REGISTER|ANNUAL REPORT|INTERIM REPORT", re.I)


def run_hk(cfg, st, model):
    import json
    sent = st.setdefault("sent", {})
    first = not st.get("hk_started")
    since = today() - dt.timedelta(days=cfg.get("backfill_days", 100) if first else 14)
    for c in cfg["hk"]:
        try:
            r = requests.get(f"{HKEX}/search/titleSearchServlet.do", headers=H, timeout=30, params={
                "sortDir": 0, "sortByOptions": "DateTime", "category": 0, "market": "SEHK", "stockId": c["stock_id"],
                "documentType": -1, "fromDate": since.strftime("%Y%m%d"), "toDate": today().strftime("%Y%m%d"),
                "title": "", "searchType": 0, "t1code": -2, "t2Gcode": -2, "t2code": -2, "rowRange": 100, "lang": "E"})
            rows = json.loads(r.json()["result"] or "[]")
        except Exception as e:  # noqa: BLE001
            print(f"HKEX 실패 {c['name']}: {e}", file=sys.stderr)
            continue
        docs = [x for x in rows if HK_KEEP.search(x["TITLE"]) and not HK_SKIP.search(x["TITLE"])]
        if first and docs:
            docs = docs[:1]   # 처음엔 가장 최근 것 하나만
        for x in reversed(docs):
            key = f"HK:{c['code']}:{x['FILE_LINK']}"
            if key in sent:
                continue
            ts = dt.datetime.strptime(x["DATE_TIME"], "%d/%m/%Y %H:%M")
            day, tm = ts.date().isoformat(), ts.strftime("%H:%M")
            react = next_bday(day) if tm >= "12:00" else day   # 홍콩 장 09:30~16:00, 오후 공시는 다음 거래일 반영으로 봄
            if react >= today().isoformat():
                continue  # 오후 4시(한국) 실행 때 홍콩 장이 아직 열려 있음 → 반응일 다음 날 처리
            try:
                mv = move(f"{c['code'].lstrip('0')}.HK".zfill(7), react)
                rx = f"{mv[0]:+.2f}% ({'공시 다음 거래일' if react > day else '공시 당일'} 종가 기준)" if mv else ""
                url = HKEX + x["FILE_LINK"]
                text = pdf_text(url, 45000)
                news = consensus_news(f"{c['en']} results estimates", "en", day, hours=24 * 5)
                material = (f"# 공시: {x['TITLE']} ({day} {tm} 홍콩 시각)\n\n# 관련 기사(예상치 확인용)\n{news}\n\n# 공시 본문\n{text}")
                rep = summarize(c["name"], f"{c['code']}.HK", material, rx, model)
                session = f"{'장 마감 후' if tm >= '16:00' else '장중' if tm >= '09:30' else '장 전'} 공시 ({day[5:].replace('-', '/')} {tm} 홍콩)"
                blocks = render(f"{c['name']} ({c['code']}.HK)", session, rep, rx,
                                "실적: HKEX 공시 LLM 추출 / 예상치: 기사에 명시된 경우만", [("공시 원문", url)])
                send_blocks(blocks, silent=first)
                sent[key] = today().isoformat()
                save_state("watch_calls", st)
            except Exception as err:  # noqa: BLE001
                print(f"  ✘ {key}: {err}", file=sys.stderr)
    st["hk_started"] = True


def main():
    cfg = load_config()["watch_calls"]
    if not llm_available():
        print("ANTHROPIC_API_KEY 없음 → 중단")
        return
    st = load_state("watch_calls")
    model = cfg.get("model")
    if not st.get("retry_fail_v2"):   # 오류로 실패 처리된 것 다시 시도
        bad = [k for k, v in st.get("sent", {}).items() if v == "fail"]
        for k in bad:
            st["sent"].pop(k)
            st.get("fail", {}).pop(k, None)
        if any(k.startswith("JP:") for k in bad):
            st["tdnet_scanned"] = (today() - dt.timedelta(days=30)).isoformat()   # TDnet 다시 훑어 이벤트 복구
        st["retry_fail_v2"] = True
    try:
        if "--us" in sys.argv or "--all" in sys.argv:
            run_us(cfg, st, model)
        if "--asia" in sys.argv or "--all" in sys.argv:
            run_jp(cfg, st, model)
            run_hk(cfg, st, model)
    finally:
        save_state("watch_calls", st)


if __name__ == "__main__":
    main()
