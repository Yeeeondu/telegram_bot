"""시간이 중요한 작업을 '정해진 시간대 안에서 하루 한 번' 실행.

GitHub 예약 실행(cron)은 몇 시간씩 늦거나 아예 건너뛰는 날이 있어서, 외부 예약 서비스(cron-job.org)가
매일 07:00(미국장 정리 등 아침 작업)과 16:00(한국장 정리) 한국 시각에 이 스크립트를 부른다.
GitHub 예약도 예비로 07:30·09:00·16:30·18:00에 부른다. 지금 시간대에 해야 할 작업 중 오늘 아직 안 한 것만 실행.

python src/scheduler.py          # 지금 할 일 실행
python src/scheduler.py --list   # 오늘 상태만 보기
"""
import datetime as dt
import os
import subprocess
import sys

from common import load_state, save_state, notify_error_once

KST = dt.timezone(dt.timedelta(hours=9))
MON, TUE, WED, THU, FRI, SAT, SUN = range(7)
WEEKDAYS = {MON, TUE, WED, THU, FRI}
US_DAYS = {TUE, WED, THU, FRI, SAT}       # 미국장 마감 다음 날 아침 (한국 시각)
EVERYDAY = set(range(7))

# (이름, 요일, 시작, 마감, 명령) — 시작~마감 사이에 처음 불렸을 때 실행. 오래 걸리는 어닝콜은 맨 뒤.
TASKS = [
    # 아침 작업: 예비 실행이 몇 시간 늦어도 빠지지 않게 밤까지 (미국 다음 장 열리기 전)
    ("인물브리핑", EVERYDAY, "06:30", "22:00", ["people.py"]),
    ("pv매거진", EVERYDAY, "06:30", "22:00", ["pvmag.py"]),
    ("이평선미국", US_DAYS, "06:50", "22:00", ["ma_alert.py", "--us"]),
    ("시장정리미국", US_DAYS, "07:00", "22:00", ["daily_market.py", "--us"]),
    ("자금조달계획", EVERYDAY, "06:30", "22:00", ["funding.py", "--plans"]),
    ("ETF출시", EVERYDAY, "06:30", "22:00", ["etf_watch.py"]),
    ("시장정리한국", WEEKDAYS, "15:50", "22:00", ["daily_market.py", "--kr"]),
    ("이평선국내", WEEKDAYS, "15:50", "22:00", ["ma_alert.py", "--kr"]),
    ("이용료보고", {SUN}, "15:50", "23:00", ["costs.py"]),
    ("원자재업황", {SAT}, "06:30", "14:00", ["commodities.py"]),   # 격주: 직전 발송 13일 전이면 스스로 건너뜀
    ("어닝콜", EVERYDAY, "06:30", "14:00", ["earnings.py"]),
    ("관심기업미국", EVERYDAY, "06:30", "14:00", ["watch_calls.py", "--us"]),     # 어닝콜 목록이 갱신된 뒤
    ("관심기업아시아", WEEKDAYS, "15:50", "22:00", ["watch_calls.py", "--asia"]),  # 일본 장 마감 뒤
]


def due(now, st):
    today, hm = now.date().isoformat(), now.strftime("%H:%M")
    out = []
    for name, days, start, end, cmd in TASKS:
        rec = st.get(name, {})
        if now.weekday() not in days or not (start <= hm <= end):
            continue
        if rec.get("done") == today:
            continue
        if rec.get("day") == today and rec.get("tries", 0) >= 3:
            continue  # 오늘 3번 실패하면 그만 (오류 알림은 각 작업이 보냄)
        out.append((name, cmd))
    return out


def push_state(label):
    """작업 하나가 끝날 때마다 state/를 바로 저장소에 올림 (GitHub 실행에서만).
    실행이 중간에 끊기거나 마지막 저장이 실패해도 '보냈음' 기록이 남게 해 중복 발송을 막음."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def git(*a):
        return subprocess.run(["git", "-c", "user.name=tracker-bot", "-c", "user.email=tracker-bot@users.noreply.github.com", *a],
                              cwd=root, capture_output=True, text=True)
    try:
        git("add", "state")
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        git("commit", "-q", "-m", f"state 업데이트 ({label})")
        for i in range(4):
            if git("pull", "--rebase", "-X", "theirs", "-q").returncode != 0:
                git("rebase", "--abort")
                git("pull", "--no-rebase", "-X", "ours", "-q", "--no-edit")
            if git("push", "-q").returncode == 0:
                print(f"  state 저장 완료 ({label})")
                return
            import time
            time.sleep(5 * (i + 1))
        print(f"  state 중간 저장 실패 ({label}) — 마지막 단계에서 다시 시도", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"  state 중간 저장 오류: {e}", file=sys.stderr)


def main():
    now = dt.datetime.now(KST)
    st = load_state("auto")
    if "--list" in sys.argv:
        for name, *_ in TASKS:
            print(name, st.get(name))
        return
    todo = due(now, st)
    print(f"{now:%Y-%m-%d %H:%M} KST — 할 일: {[n for n, _ in todo] or '없음'}")
    here = os.path.dirname(os.path.abspath(__file__))
    env = dict(os.environ, EARNINGS_BUDGET_MIN=os.environ.get("EARNINGS_BUDGET_MIN", "40"))
    for name, cmd in todo:
        today = now.date().isoformat()
        rec = st.setdefault(name, {})
        if rec.get("day") != today:
            rec.update(day=today, tries=0)
        rec["tries"] += 1
        print(f"\n===== {name}: {' '.join(cmd)} =====", flush=True)
        try:
            code = subprocess.run([sys.executable, "-u", os.path.join(here, cmd[0]), *cmd[1:]],
                                  env=env, timeout=100 * 60).returncode
        except subprocess.TimeoutExpired:
            code = -1
        if code == 0:
            rec["done"] = today
        else:
            print(f"{name} 실패 (코드 {code})", file=sys.stderr)
            if rec["tries"] >= 3:
                notify_error_once(f"{name} (자동 실행)", f"오늘 3번 실패 (마지막 코드 {code})")
        save_state("auto", st)
        push_state(name)


if __name__ == "__main__":
    main()
