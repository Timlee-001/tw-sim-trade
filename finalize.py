"""收盤後檢查最近 5 個交易日的盤勢，不完整的自動補，給「盤勢重播練習」每天更新用。

由 Claude 排程每個交易日 15:10 左右觸發（sched.py finalize）。
  - 當天即時記錄完整（recorder.good）→ 直接用
  - 沒錄到或不完整 → backfill.py 用 Yahoo 1 分 K 補（保留已錄到的五檔）
結果寫在 reports/finalize/last_run.txt：OK／HOLIDAY／NOT_READY／ERROR
用法：python finalize.py
"""
import datetime as dt
import json
import traceback

import backfill as B
import recorder as R

KEEP = 5
OUT = R.ROOT / "reports" / "finalize" / "last_run.txt"


def recent(n=KEEP):
    d, out = R.now().date(), []
    if R.now().time() < dt.time(14, 0):
        d -= dt.timedelta(days=1)
    while len(out) < n:
        if R.is_trading(d):
            out.append(d)
        d -= dt.timedelta(days=1)
    return out


def main():
    notes, state = [], "OK"
    days = recent()
    today = R.now().date()
    if not R.is_trading(today) and all((R.DATA / f"{d:%Y%m%d}.json").exists() and usable(d) for d in days):
        state = "HOLIDAY"
    else:
        for d in reversed(days):
            if usable(d):
                continue
            try:
                if B.run(d):
                    notes.append(f"{d:%m/%d} 用 Yahoo 補")
                else:
                    state = "ERROR"
                    notes.append(f"{d:%m/%d} 補不齊")
            except B.NotReady as e:
                state = "NOT_READY" if state == "OK" else state
                notes.append(str(e))
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                state = "ERROR"
                notes.append(f"{d:%m/%d} {type(e).__name__}：{str(e)[:80]}")
    R.update_index()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    text = f"{state} 最近 5 天 {'、'.join(f'{d:%m/%d}' for d in days)}｜{'；'.join(notes) or '都是完整的'}"
    OUT.write_text(f"{R.now():%Y-%m-%d %H:%M:%S}\n{text}\n", "utf-8")
    print(text, flush=True)


def usable(d):
    p = R.DATA / f"{d:%Y%m%d}.json"
    if not p.exists():
        return False
    js = json.loads(p.read_text("utf-8"))
    return R.good(js)


if __name__ == "__main__":
    main()
