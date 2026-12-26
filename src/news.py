"""구글 뉴스 RSS, 일반 RSS 수집과 Claude API 호출 공통 함수."""
import datetime as dt
import email.utils
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET

import requests

from common import UA, html_escape, send_message


def _parse_date(s):
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:  # noqa: BLE001
        pass
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return None


def _strip(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def fetch_rss(url, timeout=30):
    """RSS/Atom → [{title, link, date(datetime|None), desc, source}]"""
    for attempt in range(3):  # 구글 뉴스가 연속 요청을 잠시 막을 때(429) 쉬었다가 다시
        r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
        if r.status_code != 429:
            break
        time.sleep(15 * (attempt + 1))
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out = []
    for it in root.iter("item"):
        src = it.find("source")
        out.append({
            "title": (it.findtext("title") or "").strip(),
            "link": (it.findtext("link") or "").strip(),
            "date": _parse_date(it.findtext("pubDate")),
            "desc": _strip(it.findtext("description"))[:400],
            "source": (src.text if src is not None else "") or "",
        })
    ns = "{http://www.w3.org/2005/Atom}"
    for it in root.iter(f"{ns}entry"):
        link = it.find(f"{ns}link")
        out.append({
            "title": (it.findtext(f"{ns}title") or "").strip(),
            "link": link.get("href") if link is not None else "",
            "date": _parse_date(it.findtext(f"{ns}updated") or it.findtext(f"{ns}published")),
            "desc": _strip(it.findtext(f"{ns}summary") or it.findtext(f"{ns}content"))[:400],
            "source": "",
        })
    return out


def google_news(query, lang="en", hours=26):
    """구글 뉴스 검색 RSS. 최근 hours 시간 이내 기사만 (hours=None이면 기간 제한 없이)."""
    if lang == "ko":
        hl, gl, ceid = "ko", "KR", "KR:ko"
    elif lang == "ja":
        hl, gl, ceid = "ja", "JP", "JP:ja"
    else:
        hl, gl, ceid = "en-US", "US", "US:en"
    q = urllib.parse.quote(f"{query} when:{max(1, round(hours / 24))}d" if hours else query)
    url = f"https://news.google.com/rss/search?q={q}&hl={hl}&gl={gl}&ceid={ceid}"
    items = fetch_rss(url)
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours) if hours else None
    res = []
    for i in items:
        if cutoff and i["date"] and i["date"] < cutoff:
            continue
        # 제목 끝의 ' - 매체명' 분리
        m = re.match(r"^(.*)\s+-\s+([^-]+)$", i["title"])
        if m and not i["source"]:
            i["title"], i["source"] = m.group(1).strip(), m.group(2).strip()
        elif m and m.group(2).strip() == i["source"].strip():
            i["title"] = m.group(1).strip()
        res.append(i)
    return res


def dedupe(items):
    seen, out = set(), []
    for i in items:
        k = re.sub(r"\W+", "", i["title"].lower())[:80]
        if k and k not in seen:
            seen.add(k)
            out.append(i)
    return out


# ---------- Claude API ----------
def llm_available():
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


USAGE = {}  # 모델별 사용 토큰 {model: [입력, 출력]}
PRICE = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0)}  # 달러 / 100만 토큰


def _log_cost():
    """실행이 끝날 때 이 기능이 쓴 Claude 이용료를 state/costs/에 실행별 파일로 남김.
    (여러 실행이 동시에 같은 파일을 고치면 저장 단계에서 충돌이 나 다른 기록까지 날아가므로 파일을 나눔)"""
    if not USAGE:
        return
    try:
        import datetime as _dt
        import json as _json
        cost = sum(i / 1e6 * PRICE.get(m, (3, 15))[0] + o / 1e6 * PRICE.get(m, (3, 15))[1] for m, (i, o) in USAGE.items())
        name = os.path.basename(sys.argv[0]).replace(".py", "") + "".join(a for a in sys.argv[1:2] if a.startswith("--"))
        day = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=9))).date().isoformat()
        here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "costs")
        os.makedirs(here, exist_ok=True)
        fn = os.path.join(here, f"{day}_{os.environ.get('GITHUB_RUN_ID', 'local')}_{os.getpid()}_{name.replace('=', '-')}.json")
        with open(fn, "w") as f:
            _json.dump({"day": day, "name": name, "usd": round(cost, 4)}, f)
        print(f"Claude 이용료 이번 실행 약 ${cost:.3f}")
    except Exception as e:  # noqa: BLE001
        print(f"이용료 기록 실패: {e}", file=sys.stderr)


import atexit as _atexit  # noqa: E402
_atexit.register(_log_cost)


def ask_claude(prompt, system="", max_tokens=3000, model=None, tool=None):
    """tool={"name","description","input_schema"}를 주면 그 형식으로만 답하게 강제하고 dict를 돌려줌 (JSON 깨짐 없음)."""
    model = model or os.environ.get("CLAUDE_MODEL") or "claude-sonnet-5-5"
    prompt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", " ", prompt)   # 요청을 깨뜨리는 제어문자 제거
    body = {"model": model, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    if system:
        body["system"] = system
    if tool:
        # 이 모델은 도구 강제 선택(tool_choice=tool)을 지원하지 않아 auto로 두고, 도구로 제출하라고 지시
        body["tools"] = [tool]
        body["tool_choice"] = {"type": "auto"}
        body["system"] = ((system + "\n\n") if system else "") + \
            f"결과는 반드시 '{tool['name']}' 도구를 한 번 호출해서 제출하라. 일반 글로 답하지 마라."
    for attempt in range(4):
        r = requests.post("https://api.anthropic.com/v1/messages", json=body, timeout=300, headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        })
        if r.ok:
            j = r.json()
            u = USAGE.setdefault(model, [0, 0])
            u[0] += j.get("usage", {}).get("input_tokens", 0)
            u[1] += j.get("usage", {}).get("output_tokens", 0)
            if tool:
                for b in j["content"]:
                    if b.get("type") == "tool_use" and j.get("stop_reason") != "max_tokens":
                        return b.get("input") or {}
                if j.get("stop_reason") == "max_tokens" and attempt < 3 and body["max_tokens"] < 32000:
                    print(f"형식 답이 잘림 (max_tokens={body['max_tokens']}) → 한도 늘려 다시", file=sys.stderr)
                    body["max_tokens"] = min(body["max_tokens"] * 2, 32000)
                    continue
                if j.get("stop_reason") == "max_tokens":
                    raise RuntimeError(f"답이 너무 길어 응답 한도({body['max_tokens']}토큰)에서 잘림")
                text = "".join(b.get("text", "") for b in j["content"])
                try:  # 도구 대신 글로 답했으면 JSON으로 읽어 봄
                    return _parse_json(text)
                except Exception:  # noqa: BLE001
                    raise RuntimeError(f"형식에 맞는 답이 없음: {text[:300]}")
            text = "".join(b.get("text", "") for b in j["content"])
            if text.strip() and j.get("stop_reason") == "max_tokens" and attempt < 3 and body["max_tokens"] < 32000:
                # 답이 중간에 잘림: 한도를 늘려 다시
                print(f"답이 잘림 (max_tokens={body['max_tokens']}) → 한도 늘려 다시", file=sys.stderr)
                body["max_tokens"] = min(body["max_tokens"] * 2 + 2000, 32000)
                continue
            if not text.strip() and attempt < 3:
                # 모델이 생각(thinking)에 토큰을 다 써서 답이 비는 경우: 한도를 늘려 다시
                kinds = [b.get("type") for b in j["content"]]
                print(f"빈 답 (stop_reason={j.get('stop_reason')}, 블록={kinds}) → 토큰 한도 늘려 다시", file=sys.stderr)
                body["max_tokens"] = min(body["max_tokens"] * 2 + 2000, 32000)
                continue
            return text
        print(f"claude error {r.status_code}: {r.text[:300]}", file=sys.stderr)
        if r.status_code in (429, 500, 502, 503, 529):
            time.sleep(20 * (attempt + 1))
            continue
        break
    try:
        why = r.json().get("error", {}).get("message", "")
    except Exception:  # noqa: BLE001
        why = r.text[:200]
    raise RuntimeError(f"Claude API {r.status_code}: {why}")


def _escape_inner_quotes(raw):
    """문자열 안에 그대로 들어간 큰따옴표를 \\" 로 고침.
    문자열을 닫는 따옴표 뒤에는 , : } ] 중 하나가 와야 한다는 점으로 구분."""
    out, in_str, i, n = [], False, 0, len(raw)
    while i < n:
        c = raw[i]
        if c == "\\" and in_str:
            out.append(raw[i:i + 2])
            i += 2
            continue
        if c == '"':
            if not in_str:
                in_str = True
            else:
                j = i + 1
                while j < n and raw[j] in " \t\r\n":
                    j += 1
                if j >= n or raw[j] in ",:}]":
                    in_str = False
                else:
                    out.append('\\"')
                    i += 1
                    continue
        out.append(c)
        i += 1
    return "".join(out)


def _parse_json(text):
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M)
    m = re.search(r"[\[{].*[\]}]", text, re.S)
    raw = m.group(0) if m else text
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # 흔한 형식 실수(끝 쉼표, 줄바꿈 문자, 문자열 안 큰따옴표) 보정 후 재시도
        fixed = re.sub(r",\s*([\]}])", r"\1", raw).replace("\n", " ")
        try:
            return json.loads(fixed)
        except json.JSONDecodeError:
            return json.loads(_escape_inner_quotes(fixed))


def _fit(v, sch):
    """모델이 목록·객체를 JSON 글자로 감싸 보내는 경우가 있어 스키마에 맞게 되돌림."""
    t = (sch or {}).get("type")
    if isinstance(v, str) and t in ("array", "object"):
        try:
            v = _parse_json(v)
        except Exception:  # noqa: BLE001
            return [v] if t == "array" else v   # 그냥 글이면 그대로 두고 아래에서 감쌈
    if t == "array":
        if isinstance(v, dict):
            v = [v]
        if not isinstance(v, list):
            return []
        item = sch.get("items") or {}
        out = []
        for x in v:
            x = _fit(x, item)
            if item.get("type") == "object" and not isinstance(x, dict):
                req = item.get("required") or list((item.get("properties") or {}).keys())
                x = {req[-1]: str(x)} if req else {}
            out.append(x)
        return out
    if t == "object":
        if not isinstance(v, dict):
            return v
        props = sch.get("properties") or {}
        return {k: (_fit(x, props[k]) if k in props else x) for k, x in v.items()}
    if t == "string" and v is not None and not isinstance(v, str):
        return json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else str(v)
    if t == "integer" and isinstance(v, str):
        m = re.search(r"-?\d+", v)
        return int(m.group()) if m else 0
    return v


def ask_claude_schema(prompt, schema, system="", max_tokens=3000, model=None, name="answer"):
    """정해진 형식(JSON 스키마)으로 답받기. 모델이 형식을 살짝 어겨도 스키마에 맞게 고쳐서 돌려줌."""
    res = ask_claude(prompt, system, max_tokens, model=model,
                     tool={"name": name, "description": "결과를 이 형식으로 제출", "input_schema": schema})
    return _fit(res, schema)


def ask_claude_json(prompt, system="", max_tokens=3000, model=None):
    """JSON으로 답받기. 형식이 깨지면 최대 2번 다시 요청."""
    ask = prompt + "\n\n반드시 올바른 JSON만 출력하세요. 코드블록 표시 없이. 문자열 안의 큰따옴표는 \\\" 로 쓰세요."
    last = None
    for attempt in range(3):
        text = ask_claude(ask, system, max_tokens, model=model)
        try:
            return _parse_json(text)
        except json.JSONDecodeError as e:
            last = e
            print(f"JSON 형식 오류({attempt + 1}회): {e} — 받은 글 앞부분: {text[:300]!r}", file=sys.stderr)
            ask = (prompt + "\n\n앞선 답이 JSON 형식 오류였습니다. 이번에는 문법이 올바른 JSON만, 설명 없이 출력하세요. "
                   "문자열 안에 큰따옴표를 쓰지 말고 작은따옴표나 「」를 쓰세요.")
    raise last


# ---------- 긴 메시지 나눠 보내기 ----------
def send_long(text, silent=False, limit=3800):
    """긴 메시지를 줄 단위로 나눠 보냄 (HTML 태그가 중간에 잘리지 않도록)."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur.rstrip("\n"))
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur.rstrip("\n"))
    for c in chunks:
        send_message(c, silent=silent, limit=None)
        time.sleep(1)


def link(title, url):
    return f'<a href="{html_escape(url)}">{html_escape(title)}</a>'


def translate_titles(titles, model="claude-haiku-5-5"):
    """기사 제목 목록을 한국어로 (순서·개수 그대로). 이미 한국어인 제목은 그대로. 실패하면 원문 그대로."""
    idx = [i for i, t in enumerate(titles) if t and not re.search(r"[가-힣]", t)]
    out = list(titles)
    if not idx or not llm_available():
        return out
    try:
        res = ask_claude_schema(
            "뉴스 기사 제목들을 자연스러운 한국어 제목으로 옮겨라. 인명·회사명·제품명은 원어 그대로 두고(필요하면 한글 병기), "
            "숫자·단위는 유지. 번호를 붙이지 말고 순서와 개수를 그대로.\n\n" + "\n".join(f"{k}. {titles[i]}" for k, i in enumerate(idx)),
            {"type": "object", "properties": {"ko": {"type": "array", "items": {"type": "string"}}}, "required": ["ko"]},
            max_tokens=4000, model=model, name="translate")
        ko = [re.sub(r"^\s*\d+\s*[.)]\s*", "", k).strip() for k in res.get("ko", [])]
        if len(ko) == len(idx):
            for i, k in zip(idx, ko):
                out[i] = k or titles[i]
    except Exception as e:  # noqa: BLE001
        print(f"제목 번역 실패: {e}", file=sys.stderr)
    return out


def link_ko(title, ko, url, extra=""):
    """한국어 제목에 링크, 원문 제목은 아래 줄에 작게 (같으면 한 줄)."""
    head = f"{link(ko[:120], url)}{extra}"
    return head if ko == title else f"{head}\n    <i>{html_escape(title[:140])}</i>"
