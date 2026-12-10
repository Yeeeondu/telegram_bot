"""지난 7일 Claude 이용료를 기능별로 정리해 텔레그램으로 (매주 일요일)."""
import datetime as dt

from common import load_state, send_message

NAMES = {"earnings": "어닝콜 AI 체크", "commodities": "원자재 업황(격주)", "pvmag": "pv magazine 제목 번역", "watch_calls--us": "관심기업 실적(미국)", "watch_calls--asia": "관심기업 실적(일본·홍콩)", "commodities--now": "원자재 업황(수동)", "people": "투자 거물 발언", "funding--plans": "자금 조달 계획 언급",
         "funding": "자금 조달 정리", "daily_market--us": "미국 시장정리", "youtube--weekly": "유튜브 주간 요약",
         "youtube": "유튜브 요약(수동)", "blog_collect": "블로그 학습·기사", "briacell": "브리아셀",
         "thirteenf": "13F", "macro--only=ism_pmi": "ISM", "macro--only=jp_machine_tool": "공작기계"}


def main():
    st = load_state("costs")
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
    days = [(today - dt.timedelta(days=i)).isoformat() for i in range(7)]
    tot = {}
    for d in days:
        for k, v in (st.get(d) or {}).items():
            tot[k] = tot.get(k, 0) + v
    if not tot:
        return
    month = today.strftime("%Y-%m")
    mtot = sum(v for d, x in st.items() if d.startswith(month) for v in x.values())
    lines = [f"💸 <b>Claude 이용료 (지난 7일)</b> 합계 ${sum(tot.values()):.2f} · 이번 달 ${mtot:.2f}"]
    for k, v in sorted(tot.items(), key=lambda x: -x[1]):
        lines.append(f"• {NAMES.get(k, k)}: ${v:.2f}")
    send_message("\n".join(lines), silent=True)


if __name__ == "__main__":
    main()
