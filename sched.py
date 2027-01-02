"""Claude 排程用的小工具（GitHub 自己的定時常常晚好幾個小時，所以改由 Claude 排程觸發）

  python3 sched.py record      開盤前：觸發錄製，等到 09:05 左右確認真的有錄到
  python3 sched.py finalize    收盤後：觸發檢查與補資料，等結果
  python3 sched.py page 資料夾  把最近 5 個交易日的檔案和 index.json 放進資料夾，印出要發布、要移除的檔案
    record、finalize 可加 --no-trigger（繼續等同一次）、--wait 分鐘（最多等多久）
最後一行印出 RESULT 狀態：OK／RECORDING／HOLIDAY／NOT_READY／WAITING（還在等，再執行一次加 --no-trigger）／ERROR／TIMEOUT
"""
import datetime as dt
import json
import pathlib
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent
TZ = dt.timezone(dt.timedelta(hours=8))
KEEP = 5
JOBS = {"record": ("record_trigger/run.txt", "reports/record/last_run.txt", "盤中記錄"),
        "finalize": ("finalize_trigger/run.txt", "reports/finalize/last_run.txt", "收盤檢查")}


def now():
    return dt.datetime.now(TZ)


def git(*a, check=True):
    r = subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, timeout=300)
    if check and r.returncode:
        raise RuntimeError(f"git {a[0]}：{(r.stderr or r.stdout).strip()[-300:]}")
    return r


def holiday(d):
    """休市日清單（證交所公布的備用表）；沒有那一年就只看週末"""
    if d.weekday() >= 5:
        return True
    try:
        return d.isoformat() in json.loads((ROOT / "data/holidays.json").read_text("utf-8")).get(str(d.year), [])
    except Exception:  # noqa: BLE001
        return False


def trigger(job):
    trig, _, label = JOBS[job]
    git("config", "user.name", "claude-scheduler")
    git("config", "user.email", "noreply@anthropic.com")
    git("pull", "--rebase", "--autostash", "origin", "main")
    since = now().strftime("%Y-%m-%d %H:%M:%S")
    p = ROOT / trig
    p.parent.mkdir(exist_ok=True)
    p.write_text(f"由 Claude 排程寫入以觸發{label}\n{since}\n", "utf-8")
    git("add", trig)
    git("commit", "-m", f"觸發{label} {since[:16]}")
    for k in range(5):
        if git("-c", "push.negotiate=true", "push", "origin", "HEAD:main", check=False).returncode == 0:
            break
        git("pull", "--rebase", "--autostash", "origin", "main", check=False)
        time.sleep(2 + k)
    else:
        raise RuntimeError("push 失敗")
    (ROOT / ".git" / f"since_{job}").write_text(since, "utf-8")
    print(f"已觸發{label} {since}", flush=True)
    return since


def wait(job, since, minutes):
    res = JOBS[job][1]
    end, seen = time.time() + minutes * 60, ""
    while time.time() < end:
        time.sleep(10)
        if git("fetch", "-q", "origin", "main", check=False).returncode:
            continue
        t = git("show", f"origin/main:{res}", check=False).stdout.splitlines()
        if len(t) >= 2 and t[0][:19] > since:
            if t[1].startswith("READY"):
                if seen != t[1]:
                    seen = t[1]
                    print(t[0], t[1], flush=True)
                continue
            git("pull", "--rebase", "--autostash", "origin", "main")
            print("RESULT " + t[1])
            return
    if job == "record" and (seen or now().time() < dt.time(9, 8)):
        if now().time() < dt.time(9, 15):
            print("RESULT WAITING 已啟動，等開盤" if seen else "RESULT WAITING 還沒看到啟動")
            return
    print(f"RESULT TIMEOUT 等了 {minutes:g} 分鐘沒有結果")


def page(out):
    """最近 KEEP 天 → 資料夾；只放 index.json 列出的日子"""
    days = json.loads((ROOT / "data/index.json").read_text("utf-8"))["days"]
    days = sorted(days, key=lambda d: d["date"])[-KEEP:]
    out = pathlib.Path(out)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    for d in days:
        js = json.loads((ROOT / "data" / d["file"]).read_text("utf-8"))
        if js["date"] != d["date"] or sum(1 for s in js["stocks"] for b in s["k"] if b[5]) < 500:
            raise RuntimeError(f"{d['date']} 的檔案不對或是空的")
        shutil.copy(ROOT / "data" / d["file"], out / d["file"])
    (out / "index.json").write_text(json.dumps(dict(days=days), ensure_ascii=False, indent=1), "utf-8")
    print("要發布：" + " ".join(f"data/{d['file']}" for d in days) + " data/index.json")
    print("其他 data/2*.json 都要從網頁移除")
    print("RESULT OK 最新 " + days[-1]["date"])


def main():
    a = sys.argv[1:]
    try:
        if a[:1] == ["page"]:
            return page(a[1])
        job = a[0]
        if job not in JOBS:
            raise RuntimeError("沒有這個項目：" + job)
        if holiday(now().date()) and "--force" not in a:
            print("RESULT HOLIDAY 今天休市")
            return
        mins = float(a[a.index("--wait") + 1]) if "--wait" in a else 9
        m = ROOT / ".git" / f"since_{job}"
        since = m.read_text("utf-8").strip() if "--no-trigger" in a and m.exists() else trigger(job)
        wait(job, since, mins)
    except Exception as e:  # noqa: BLE001
        print(f"RESULT ERROR {type(e).__name__}: {e}"[:400])


if __name__ == "__main__":
    main()
