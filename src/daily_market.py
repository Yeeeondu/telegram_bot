"""장 마감 후 매일 시장 정리.

python src/daily_market.py --us   # 미국 (07:03 KST): 시장 정리 + 시총 상위 50 상승·하락 Top 10 + 테마 ETF
python src/daily_market.py --kr   # 한국 (16:33 KST): 전종목(보통주) 스캔 리포트
"""
import datetime as dt
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from common import UA, html_escape, load_config, load_state, save_state, notify_error_once, send_message
from news import ask_claude, google_news, llm_available, send_long

H = {"User-Agent": UA}
KST = dt.timezone(dt.timedelta(hours=9))


# ───────────────────────── 공통: 일봉 ─────────────────────────
def yahoo(sym, rng="1y"):
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
                     params={"range": rng, "interval": "1d"}, headers=H, timeout=30)
    res = r.json()["chart"]["result"][0]
    q, off = res["indicators"]["quote"][0], res["meta"].get("gmtoffset", 0)
    out = []
    for i, t in enumerate(res.get("timestamp") or []):
        if q["close"][i] is None:
            continue
        out.append({"d": dt.datetime.utcfromtimestamp(t + off).date().isoformat(), "o": q["open"][i],
                    "h": q["high"][i], "l": q["low"][i], "c": q["close"][i], "v": q["volume"][i] or 0})
    return out


def spark(symbols):
    """야후 묶음 조회(한 번에 20개): {심볼: (날짜, 당일 등락률%)}. 등락률은 야후가 직접 계산한 값이라 일봉 빈칸 영향 없음."""
    out = {}
    for i in range(0, len(symbols), 20):
        chunk = symbols[i:i + 20]
        try:
            r = requests.get("https://query1.finance.yahoo.com/v7/finance/spark",
                             params={"symbols": ",".join(chunk), "range": "5d", "interval": "1d"}, headers=H, timeout=30)
            for x in r.json()["spark"]["result"]:
                m = x["response"][0]["meta"]
                ch, ts = m.get("regularMarketChangePercent"), m.get("regularMarketTime")
                if ch is None or not ts:
                    continue
                d = dt.datetime.utcfromtimestamp(ts + m.get("gmtoffset", 0)).date().isoformat()
                out[x["symbol"]] = (d, float(ch))
        except Exception as e:  # noqa: BLE001
            print(f"야후 묶음 조회 실패 ({chunk[0]}…): {e}", file=sys.stderr)
        time.sleep(0.4)
    return out


def yahoo_checked(sym, day, prev, rng="1y", tries=3):
    """일봉을 받되 '마지막 날=day, 그 전날=prev'인지 확인. 빈칸이 있으면 잠시 뒤 다시. 끝내 안 맞으면 None."""
    for k in range(tries):
        try:
            a = yahoo(sym, rng)
            if len(a) >= 2 and a[-1]["d"] == day and a[-2]["d"] == prev:
                return a
            print(f"{sym} 일봉 날짜 이상 ({a[-2]['d'] if len(a) > 1 else '-'}→{a[-1]['d'] if a else '-'}, 기대 {prev}→{day})", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"{sym} 실패: {e}", file=sys.stderr)
        if k < tries - 1:
            time.sleep(20)
    return None


def sma(a, n, end=None):
    end = len(a) if end is None else end
    return sum(x["c"] for x in a[end - n:end]) / n if end >= n else None


def pct(a, b):
    return 100 * (a / b - 1) if b else 0.0


def ytd_base(a):
    y = a[-1]["d"][:4]
    prev = [x for x in a if x["d"][:4] < y]
    return prev[-1]["c"] if prev else a[0]["c"]


# ───────────────────────── 미국 ─────────────────────────
INDEXES = [("나스닥", "^IXIC"), ("S&P500", "^GSPC"), ("다우", "^DJI"), ("러셀2000", "^RUT"), ("미 10년물 금리", "^TNX")]
SECTORS = [("기술", "XLK"), ("반도체", "SMH"), ("소프트웨어", "IGV"), ("헬스케어", "XLV"), ("유틸리티", "XLU"),
           ("필수소비재", "XLP"), ("임의소비재", "XLY"), ("에너지", "XLE"), ("금융", "XLF"), ("산업재", "XLI"),
           ("커뮤니케이션", "XLC"), ("소재", "XLB"), ("부동산", "XLRE"),
           # 금융 세부 업종
           ("은행", "KBE"), ("지역은행", "KRE"), ("보험", "KIE"), ("증권·자산운용", "IAI")]
FIN = ("금융(XLF)", "은행(KBE)", "지역은행(KRE)", "보험(KIE)", "증권·자산운용(IAI)")


def tech_facts(a):
    c, p = a[-1]["c"], a[-2]["c"]
    f = {"종가": round(c, 2), "등락%": round(pct(c, p), 2)}
    for n in (21, 50, 200):
        m, pm = sma(a, n), sma(a, n, len(a) - 1)
        if m:
            f[f"{n}일선 대비%"] = round(pct(c, m), 2)
            if p < pm and c >= m:
                f[f"{n}일선"] = "오늘 돌파"
            elif p > pm and c <= m:
                f[f"{n}일선"] = "오늘 이탈"
    for n, label in ((5, "5일 등락%"), (20, "20일 등락%")):   # 하루 말고 흐름도 (최근 1주·1달)
        if len(a) > n:
            f[label] = round(pct(c, a[-1 - n]["c"]), 2)
    streak, k = 0, len(a) - 1
    sign = 1 if c >= p else -1
    while k > 0 and (a[k]["c"] - a[k - 1]["c"]) * sign > 0:
        streak += 1
        k -= 1
    if streak >= 2:
        f["연속"] = f"{streak}일 연속 {'상승' if sign > 0 else '하락'}"
    hi, lo, pc = a[-1]["h"], a[-1]["l"], a[-2]
    if hi <= pc["h"] and lo >= pc["l"]:
        f["캔들"] = "인사이드 데이 (전일 범위 안)"
    return f


def nasdaq_screener():
    r = requests.get("https://api.nasdaq.com/api/screener/stocks",
                     params={"tableonly": "true", "limit": 10000, "offset": 0, "download": "true"},
                     headers={"User-Agent": UA, "Accept": "application/json"}, timeout=60)
    rows = r.json()["data"]["rows"]
    out = []
    for x in rows:
        try:
            mc = float(x.get("marketCap") or 0)
            ch = float((x.get("pctchange") or "0").replace("%", "") or 0)
        except ValueError:
            continue
        sym, nm = x["symbol"], x["name"]
        if mc <= 0 or "^" in sym or "." in sym or ("/" in sym and sym != "BRK/B"):
            continue
        if re.search(r"Depositary Shares represent|ZONES|Warrant|Units? each|Corporate Units|Preferred|Notes due|Rights", nm, re.I):
            continue
        out.append({"t": sym.replace("/", "."), "name": nm, "mc": mc, "chg": ch, "sector": x.get("sector", "")})
    return out


def base_name(n):
    n = re.sub(r"\s+(Class [A-Z]|Common Stock|Ordinary Shares|American Depositary Shares?|ADS|Capital Stock).*$", "", n, flags=re.I)
    return re.sub(r"[,.]?\s+(Inc|Corp|Corporation|Ltd|Limited|plc|N\.V|Holdings?)\.?$", "", n.strip(), flags=re.I).strip()


def yahoo_change(t):
    """야후 일봉으로 마지막 거래일 등락 (나스닥 종목표의 등락은 하루 늦게 갱신될 때가 있어 쓰지 않음)."""
    try:
        a = yahoo(t.replace(".", "-"), "5d")
        if len(a) >= 2:
            return a[-1]["d"], pct(a[-1]["c"], a[-2]["c"])
    except Exception:  # noqa: BLE001
        pass
    return None, None


def refresh_changes(rows, day, n=500):
    """시가총액 상위 n개의 '그날'(day) 등락. ①야후 묶음 조회(당일 등락률) ②빠진 것만 다시 ③그래도 빠진 건
    나스닥 종목표 등락으로 채우되, 나스닥 값이 그날 것인지 야후 값과 대조해 맞을 때만."""
    top = sorted(rows, key=lambda r: -r["mc"])[:n]
    ysym = {r["t"]: r["t"].replace(".", "-") for r in top}
    got = {}
    for k in range(3):
        need = [ysym[r["t"]] for r in top if r["t"] not in got]
        if not need:
            break
        res = spark(need)
        for r in top:
            v = res.get(ysym[r["t"]])
            if v and v[0] == day:
                got[r["t"]] = v[1]
        print(f"야후 등락 {len(got)}/{len(top)}개 ({k + 1}차)")
        if len(got) < len(top) * 0.97 and k < 2:
            time.sleep(25)
    miss = [r for r in top if r["t"] not in got]
    if miss:
        both = [r for r in top if r["t"] in got]
        agree = sum(1 for r in both if abs(r["chg"] - got[r["t"]]) <= 0.15)
        if both and agree / len(both) >= 0.9:   # 나스닥 표가 그날 값으로 갱신돼 있음 → 빈 곳 채움
            for r in miss:
                got[r["t"]] = r["chg"]
            print(f"나스닥 표로 {len(miss)}개 보충 (일치율 {agree / len(both):.0%})")
        else:
            print(f"나스닥 표가 그날 값이 아님 (일치율 {agree / max(1, len(both)):.0%}) → {len(miss)}개 제외", file=sys.stderr)
    return [r | {"chg": got[r["t"]]} for r in top if r["t"] in got]


def top50(rows):
    seen, out = set(), []
    for x in sorted(rows, key=lambda r: -r["mc"]):
        b = base_name(x["name"]).lower()
        if b in seen:
            continue  # GOOGL/GOOG 같은 같은 회사 다른 주식은 하나만
        seen.add(b)
        out.append(x)
        if len(out) == 50:
            break
    return out


def short(x, names):
    return names.get(x["t"]) or base_name(x["name"])


def us():
    cfg = load_config().get("daily_market", {})
    names = cfg.get("us_names", {})
    facts = {"지수": {}, "섹터": {}}
    last_day = prev_day = None
    for nm, s in INDEXES:
        try:
            a = yahoo(s)
            tf = tech_facts(a)
            if s == "^TNX":  # 금리는 이동평균선 얘기 없이 수준·변화만
                tf = {"금리%": tf["종가"], "변화%p": round(a[-1]["c"] - a[-2]["c"], 3)}
            facts["지수"][nm] = tf
            if not last_day:
                last_day, prev_day = a[-1]["d"], a[-2]["d"]
        except Exception as e:  # noqa: BLE001
            print(f"{s} 실패: {e}", file=sys.stderr)
        time.sleep(0.3)
    sec_chg = spark([s for _, s in SECTORS]) if last_day else {}
    for nm, s in SECTORS:
        a = yahoo_checked(s, last_day, prev_day) if last_day else None
        ch = sec_chg.get(s)
        if a:
            tf = tech_facts(a)
            if ch and ch[0] == last_day:
                tf["등락%"] = round(ch[1], 2)
            facts["섹터"][f"{nm}({s})"] = tf
        elif ch and ch[0] == last_day:   # 일봉에 빈칸이 있으면 이평선 정보 없이 등락만
            facts["섹터"][f"{nm}({s})"] = {"등락%": round(ch[1], 2)}
        else:
            print(f"{s} 제외 (그날 시세 없음)", file=sys.stderr)
        time.sleep(0.3)
    st = load_state("daily_market")
    if st.get("us_last") == last_day and "--force" not in sys.argv:
        print(f"{last_day} 이미 보냄")
        return

    rows = []
    try:
        rows = refresh_changes(nasdaq_screener(), last_day)  # 순위는 시가총액(나스닥 표), 등락은 야후
    except Exception as e:  # noqa: BLE001
        print(f"나스닥 종목표 실패: {e}", file=sys.stderr)
    short_rows = 0 < len(rows) < 300   # 그래도 시세가 모자라면 순위표는 빼고 보냄 (엉터리 순위 방지)
    big = [x for x in rows if x["mc"] >= 10e9 and abs(x["chg"]) >= 5]
    big.sort(key=lambda x: -abs(x["chg"]))
    facts["큰 폭 움직인 대형주(시총 100억달러+)"] = [f"{x['t']} {short(x, names)} {x['chg']:+.1f}% ({x['sector']})" for x in big[:20]]
    news = []
    for q in ("stock market today", "stocks close Nasdaq S&P 500 Dow", "after-hours earnings stock moves", "Fed rate odds FOMC"):
        try:
            news += [f"{i['title']} ({i['source']})" for i in google_news(q, "en", hours=20)[:12]]
        except Exception as e:  # noqa: BLE001
            print(f"뉴스 실패 {q}: {e}", file=sys.stderr)
        time.sleep(1.5)
    news = list(dict.fromkeys(news))[:45]

    # 1) 시장 정리 (Claude가 숫자는 facts에서만)
    if llm_available():
        d = dt.date.fromisoformat(last_day)
        wk = "월화수목금토일"[d.weekday()]
        prompt = (
            f"{last_day} ({wk}) 미국 증시 마감 정리를 한국어로 써라. 아래 [데이터]와 [뉴스 제목]만 근거로 쓰고, "
            "데이터에 없는 숫자는 쓰지 마라. 뉴스 제목에서 확인되지 않는 원인·전망은 지어내지 마라.\n"
            "형식 (각 항목은 '• '로 시작하는 1~2문장, 문체는 '~함/~임'):\n"
            f"🌎{d.year}-{d.month}-{d.day} ({wk}) 미국시장정리\n\n"
            "✅ 시장 상황 개요 및 주요 지수 동향  (나스닥·S&P500·다우·러셀2000: 등락, 이동평균선 위치·돌파, 연속 상승/하락, 캔들)\n"
            "✅ 거시 경제 지표 및 금리 상황  (10년물 금리, 연준·경제지표 — 뉴스에 있을 때만)\n"
            "✅ 주요 섹터 동향 및 테마  (가장 많이 오른/내린 섹터 ETF 3~4개, 선 돌파·이탈)\n"
            "✅ 금융 업종  (매일 반드시: " + "·".join(FIN) + "의 당일·5일·20일 등락, 이동평균선 위치, 연속 상승/하락. 수치만)\n"
            "✅ 주요 종목 분석 및 실적 관련  (큰 폭 움직인 대형주와 실적 발표 종목 5~9개, 이유는 뉴스에 있을 때만)\n"
            "✅ 시장 내러티브의 인과 관계 및 분석  (위 내용을 잇는 2~3개 문장, 데이터·뉴스로 뒷받침되는 것만)\n\n"
            f"[데이터]\n{json.dumps(facts, ensure_ascii=False)}\n\n[뉴스 제목]\n" + "\n".join(news))
        try:
            send_long(html_escape(ask_claude(prompt, max_tokens=8000).strip()))
        except Exception as e:  # noqa: BLE001
            notify_error_once("미국시장정리", e)

    # 2) 시총 상위 50 상승·하락 Top 10 + 3) 테마 ETF
    lines = []
    if short_rows:
        lines.append(f"📊 시총 상위 50개 상승/하락: 시세가 {len(rows)}/500개만 들어와 이번엔 생략")
    elif rows:
        t50 = top50(rows)
        up = sorted(t50, key=lambda x: -x["chg"])[:10]
        dn = sorted(t50, key=lambda x: x["chg"])[:10]
        lines.append("📊 <b>시총 상위 50개 중 상승/하락 Top 10</b>\n(티커ㅣ당일)\n\n<b>상승률 Top 10</b>")
        lines += [f"{x['t']}({html_escape(short(x, names))})ㅣ{x['chg']:+.1f}%" for x in up]
        lines.append("\n<b>하락률 Top 10</b>")
        lines += [f"{x['t']}({html_escape(short(x, names))})ㅣ{x['chg']:+.1f}%" for x in dn]
    themes = []
    th = cfg.get("themes") or {}
    th_chg = spark(list(th)) if th else {}
    for t, label in th.items():
        try:
            ch = th_chg.get(t)
            if not ch or ch[0] != last_day:
                print(f"테마 {t}: 그날 시세 없음 → 제외", file=sys.stderr)
                continue
            a = yahoo(t)
            themes.append((t, label, ch[1], pct(a[-1]["c"], ytd_base(a))))
        except Exception as e:  # noqa: BLE001
            print(f"테마 {t} 실패: {e}", file=sys.stderr)
        time.sleep(0.3)
    if themes:
        themes.sort(key=lambda x: -x[2])
        d = dt.date.fromisoformat(last_day)
        lines.append(f"\n🧩 <b>테마 데일리({d.month}/{d.day})</b>\n(티커ㅣ당일ㅣ연초대비)")
        lines += [f"{t}({html_escape(lb)})ㅣ{d1:+.1f}%ㅣ{y:+.1f}%" for t, lb, d1, y in themes]
    if lines:
        send_long("\n".join(lines))
    st["us_last"] = last_day
    save_state("daily_market", st)


# ───────────────────────── 한국: 전종목 스캔 ─────────────────────────
NAVER = "https://finance.naver.com"
SKIP_NAME = re.compile(r"스팩|우$|우B$|우C$|\d우[B]?$|\(전환\)|ETN|KODEX|TIGER|KBSTAR|ARIRANG|HANARO|KOSEF|ACE |SOL |RISE |PLUS |TIMEFOLIO|1Q ", re.I)


def _universe_mobile():
    """네이버 증권 모바일 API (JSON)."""
    out = {}
    for mkt in ("KOSPI", "KOSDAQ"):
        for page in range(1, 40):
            r = requests.get(f"https://m.stock.naver.com/api/stocks/marketValue/{mkt}",
                             params={"page": page, "pageSize": 100}, headers=H, timeout=30)
            if page == 1:
                print(f"모바일 API {mkt} HTTP {r.status_code}: {r.text[:150]!r}")
            try:
                rows = r.json().get("stocks") or []
            except ValueError:
                break
            if not rows:
                break
            for x in rows:
                code, name = x.get("itemCode", ""), (x.get("stockName") or "").strip()
                if re.fullmatch(r"\d{6}", code) and x.get("stockEndType", "stock") == "stock" and not SKIP_NAME.search(name):
                    out[code] = name
            time.sleep(0.2)
    return out


def _universe_desktop():
    """네이버 금융 시가총액 페이지 (HTML)."""
    out = {}
    for sosok in (0, 1):
        for page in range(1, 60):
            r = requests.get(f"{NAVER}/sise/sise_market_sum.naver", params={"sosok": sosok, "page": page},
                             headers={**H, "Referer": NAVER + "/"}, timeout=30)
            r.encoding = "euc-kr"
            if page == 1:
                print(f"시총 페이지 {sosok} HTTP {r.status_code}, 길이 {len(r.text)}: {r.text[:150]!r}")
            found = re.findall(r'code=(\d{6})"[^>]*>([^<]+)</a>', r.text)
            new = [(c, n.strip()) for c, n in found if c not in out and n.strip()]
            if not new:
                break
            for c, n in new:
                if not SKIP_NAME.search(n):
                    out[c] = n
            time.sleep(0.2)
    return out


def kr_universe():
    for fn in (_universe_mobile, _universe_desktop):
        try:
            out = fn()
        except Exception as e:  # noqa: BLE001
            print(f"{fn.__name__} 실패: {e}", file=sys.stderr)
            out = {}
        print(f"{fn.__name__}: {len(out)}개")
        if len(out) >= 1000:
            return out
    return out


def fchart(code, count):
    r = requests.get("https://fchart.stock.naver.com/sise.nhn",
                     params={"symbol": code, "timeframe": "day", "count": count, "requestType": 0}, headers=H, timeout=30)
    out = []
    for d, o, h, lo, c, v in re.findall(r'data="(\d{8})\|([\d.]+)\|([\d.]+)\|([\d.]+)\|([\d.]+)\|(\d*)"', r.text):
        c = float(c)
        if c <= 0:
            continue  # 거래정지 등 값이 0인 날은 뺌
        o, h, lo = (float(o) or c), (float(h) or c), (float(lo) or c)  # 시가·고가·저가가 0으로 온 날은 종가로 채움
        out.append({"d": f"{d[:4]}-{d[4:6]}-{d[6:]}", "o": o, "h": max(h, c), "l": min(lo, c), "c": c,
                    "v": float(v or 0)})
    return out


def scan_one(a, ath_prev, rule):
    """한 종목의 오늘 신호들. a: 일봉(오늘 포함), ath_prev: 어제까지의 역사적 최고가."""
    if len(a) < 25 or a[-1]["v"] <= 0:
        return {}
    x, p = a[-1], a[-2]
    c, chg = x["c"], pct(x["c"], p["c"])
    val = x["c"] * x["v"]                     # 거래대금(추정) = 종가 × 거래량
    vals = [y["c"] * y["v"] for y in a]
    ytd = pct(c, ytd_base(a))
    hi250 = max(y["h"] for y in a[-251:-1])
    avg20 = sum(vals[-21:-1]) / 20
    sig = {}
    liquid = val >= rule["min_value"]
    if ath_prev and c > ath_prev and liquid:
        sig["ath"] = (chg, ytd)
    elif c > hi250 and liquid:
        sig["hi52"] = (chg, ytd)
    m20, pm20 = sma(a, 20), sma(a, 20, len(a) - 1)
    v5 = sum(y["v"] for y in a[-6:-1]) / 5
    if m20 and p["c"] < pm20 and c > m20 and v5 and x["v"] >= 2 * v5 and liquid:
        sig["ma20"] = (chg, pct(c, m20))
    if len(a) >= 251 and val >= max(vals[-251:-1]) and chg > 0 and val >= rule["min_value_big"]:
        sig["val52"] = (chg, ytd)
    elif val > max(vals[-21:-1]) and chg > 0 and val >= rule["min_value_big"]:
        sig["val20"] = (chg, ytd)
    # VCP 돌파 시도: 최근 60일 변동 폭이 3구간 연속 줄었고, 오늘 최근 15일 고점 돌파 + 거래량 증가
    if len(a) >= 61 and liquid:
        seg = [a[-61:-41], a[-41:-21], a[-21:-1]]
        rng = [(max(y["h"] for y in s) / min(y["l"] for y in s) - 1) for s in seg]
        hi15 = max(y["h"] for y in a[-16:-1])
        if rng[0] > rng[1] > rng[2] and rng[2] < 0.15 and c > hi15 and x["v"] >= 1.5 * v5:
            sig["vcp"] = (chg, pct(c, hi15))
    # R/S Flip: 60~20일 전 저항(고점)을 최근 20일 안에 넘었고, 오늘 그 선까지 내려왔다가 지지받고 양봉
    if len(a) >= 61 and liquid:
        res = max(y["h"] for y in a[-61:-21])
        broke = any(y["c"] > res * 1.02 for y in a[-20:-1])
        if broke and x["l"] <= res * 1.02 and c > res and c > x["o"]:
            sig["rsflip"] = (chg, pct(c, res))
    # 신고가 근접: 52주(또는 역사적) 고점의 3% 이내, 오늘 상승, 돌파는 아님
    if "ath" not in sig and "hi52" not in sig and c >= hi250 * 0.97 and chg > 0 and liquid:
        sig["near"] = (chg, pct(c, hi250))
    # 상대강도(5일) 계산용
    if len(a) >= 6 and avg20 >= rule["min_value_rs"]:
        sig["_rs5"] = pct(c, a[-6]["c"])
        sig["_rs_today"] = (chg, ytd)
    return sig


SECTIONS = [("ath", "역사적 신고가 돌파", "연초대비수익률"),
            ("hi52", "52주 신고가 돌파", "연초대비수익률"),
            ("ma20", "20일선 돌파 (5일 평균거래량 100%+)", "기준대비 수익률"),
            ("val52", "52주 최고거래대금", "연초대비수익률"),
            ("val20", "20영업일 최고거래대금 돌파", "연초대비수익률"),
            ("vcp", "VCP 구간 돌파시도", "기준대비 수익률"),
            ("rsflip", "R/S Flip (저항의 지지 전환)", "기준대비 수익률"),
            ("rs5", "상대강도 상위(5일)", "연초대비수익률"),
            ("near", "역사적, 52주 신고가 근접", "기준대비 수익률")]


def kr():
    cfg = load_config().get("daily_market", {})
    rule = {"min_value": 10e8, "min_value_big": 30e8, "min_value_rs": 50e8, "max_per_section": 25, "rs_top": 20} | \
        (cfg.get("kr_rules") or {})
    st = load_state("daily_market")
    ath = st.setdefault("kr_ath", {})
    first = not ath
    uni = kr_universe()
    print(f"종목 {len(uni)}개 (처음 실행: {first})")
    if len(uni) < 1000:
        notify_error_once("한국 스캔", f"종목 목록을 {len(uni)}개만 받음")
        return
    count = 2500 if first else 300

    def work(code):
        try:
            a = fchart(code, count)
        except Exception:  # noqa: BLE001
            try:
                time.sleep(2)
                a = fchart(code, count)
            except Exception as e:  # noqa: BLE001
                return code, None, str(e)
        return code, a, None

    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(work, uni))
    ok = [(c, a) for c, a, e in results if a]
    print(f"시세 받음 {len(ok)}/{len(uni)}")
    if len(ok) < len(uni) * 0.7:
        notify_error_once("한국 스캔", f"시세를 {len(ok)}/{len(uni)}개만 받음")
        return
    day = max(a[-1]["d"] for _, a in ok)
    if st.get("kr_last") == day:
        if "--force" not in sys.argv:
            print(f"{day} 이미 보냄")
            return
        ath = dict(st.get("kr_ath_prev") or ath)  # 같은 날 다시 돌릴 때는 전날까지의 기록으로 판정
    else:
        st["kr_ath_prev"] = dict(ath)
    hits = {k: [] for k, _, _ in SECTIONS}
    rs = []
    for code, a in ok:
        if a[-1]["d"] != day:
            continue  # 거래정지 등
        prev_ath = ath.get(code) or (max(y["h"] for y in a[:-1]) if first else None)
        try:
            s = scan_one(a, prev_ath if not first else None, rule)  # 처음 실행 때는 역사적 신고가 판정 안 함 (기록 쌓는 중)
        except Exception as e:  # noqa: BLE001  한 종목 오류로 전체가 멈추지 않게
            print(f"{code} 계산 실패: {e}", file=sys.stderr)
            s = {}
        ath[code] = max(prev_ath or 0, max(y["h"] for y in a[-1:]))
        for k, v in s.items():
            if k == "_rs5":
                rs.append((v, code, s["_rs_today"]))
            elif not k.startswith("_"):
                hits[k].append((code, v))
    rs.sort(reverse=True)
    hits["rs5"] = [(code, today) for _, code, today in rs[:rule["rs_top"]]]
    d = dt.date.fromisoformat(day)
    lines = [f"🇰🇷 <b>한국 증시 전종목(보통주) 스캔 리포트</b> ({d.month}/{d.day})"]
    for k, title, col in SECTIONS:
        items = hits[k]
        if not items:
            continue
        if k != "rs5":
            items.sort(key=lambda z: -z[1][0])
        lines.append(f"\n<b>{title}</b>\n(종목명 / 당일수익률 / {col})")
        for code, (chg, other) in items[:rule["max_per_section"]]:
            lines.append(f'<a href="{NAVER}/item/main.naver?code={code}">{html_escape(uni[code])}</a> / {chg:+.1f}% / {other:+.1f}%')
    if first:
        lines.append("\n<i>※ 첫 실행이라 '역사적 신고가'는 다음 거래일부터 판정해요 (최근 약 10년 고점 기록을 쌓는 중).</i>")
    send_long("\n".join(lines))
    st["kr_last"] = day
    st["kr_ath"] = ath
    save_state("daily_market", st)


if __name__ == "__main__":
    if "--kr" in sys.argv:
        kr()
    else:
        us()
