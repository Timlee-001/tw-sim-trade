"""補一個已經過去的交易日（沒有即時記錄的日子），格式和 recorder.py 相同，給「盤勢重播練習」用。

用法：python backfill.py 2026-12-24
  - 選股、日K、隔日沖標記：和 recorder.py 同一套，用前一交易日盤後資料
  - 1 分 K：Yahoo Finance（約只留最近 30 天）；60 分 K：Yahoo 5 分 K 合成（前 20 個交易日）
  - 開盤價、收盤價、成交量以證交所／櫃買中心當日盤後資料校正。Yahoo 常漏掉開盤與收盤撮合的量，
    差額補在 09:00 與 13:30（估算）
  - 五檔事後查不到：q 全部是空的，並標 nobook = true，不用假數字
輸出 data/YYYYMMDD.json、data/index.json、reports/backfill/YYYYMMDD.json（核對結果）
"""
import datetime as dt
import json
import math
import statistics
import sys
import time

import requests

import recorder as R


def tick(p):
    return 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1 if p < 1000 else 5


def limits(y):
    """漲停、跌停：參考價 ±10%，往參考價方向取到升降單位"""
    a, b = round(y * 1.1, 6), round(y * 0.9, 6)
    return round(math.floor(a / tick(a) + 1e-6) * tick(a), 2), round(math.ceil(b / tick(b) - 1e-6) * tick(b), 2)


YUA = {"User-Agent": "Mozilla/5.0"}   # 和 tw-margin-report 每天存 5 分 K 的 k5daily.py 相同
blocked = 0


def yahoo(code, mkt, interval, start, end):
    """回傳 [(日期, HH:MM, 開, 高, 低, 收, 股數)]"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.{'TW' if mkt == '市' else 'TWO'}"
    global blocked
    for i in range(3):
        if blocked >= 4:
            raise SystemExit("Yahoo 連續回覆 429（請求太多），先停止，不再重試")
        try:
            time.sleep(0.4)
            r = requests.get(url, headers=YUA, timeout=30,
                             params={"interval": interval, "period1": int(start.timestamp()), "period2": int(end.timestamp())})
            blocked = blocked + 1 if r.status_code == 429 else 0
            r.raise_for_status()
            res = r.json()["chart"]["result"][0]
            q, out = res["indicators"]["quote"][0], []
            for k, t in enumerate(res.get("timestamp") or []):
                v = [q[x][k] for x in ("open", "high", "low", "close")]
                if None in v:
                    continue
                d = dt.datetime.fromtimestamp(t, R.TZ)
                out.append((d.date().isoformat(), f"{d:%H:%M}", *[round(x, 2) for x in v], int(q["volume"][k] or 0)))
            return out
        except Exception as e:  # noqa: BLE001
            print(code, interval, i, e, flush=True)
            time.sleep(10 * (i + 1))
    return []


def main():
    day = dt.date.fromisoformat(sys.argv[1])
    if not R.is_trading(day) or day >= R.now().date():
        raise SystemExit(f"{day} 不是已經過去的交易日")
    path = R.DATA / f"{day:%Y%m%d}.json"
    if path.exists() and not json.loads(path.read_text("utf-8")).get("backfill"):
        raise SystemExit("這一天已有即時記錄，不覆蓋")
    hist = R.history(day)
    real = R.load_cache(day) or R.fetch_day(day, shares=True)
    stocks, info = R.pick(hist)
    codes = [s["code"] for s in stocks]
    try:
        marks, info["flip"] = R.flip_marks(hist[0][0], codes, hist)
    except Exception as e:  # noqa: BLE001
        marks, info["flip"] = {}, f"隔日沖資料抓取失敗：{e}"
    t0 = dt.datetime.combine(day, dt.time(), R.TZ)
    past = {d.isoformat() for d, _ in hist[:20]}

    def grab(s):
        m1 = yahoo(s["code"], s["mkt"], "1m", t0, t0 + dt.timedelta(days=1))
        m5 = yahoo(s["code"], s["mkt"], "5m", t0 - dt.timedelta(days=32), t0)
        return [x for x in m1 if x[0] == day.isoformat()], m5

    got = [grab(s) for s in stocks]

    # 收盤撮合大約占全天多少：用 Yahoo 有給 09:00 成交量的股票估
    share = []
    for s, (m1, _) in zip(stocks, got):
        r = real.get(s["code"])
        by = {x[1]: x for x in m1}
        if r and r["vol"] and by.get("09:00", (0,) * 7)[6] > 0:
            share.append(max(0.0, 1 - sum(x[6] for x in m1 if "09:00" <= x[1] <= "13:24") / 1000 / r["vol"]))
    med = statistics.median(share) if share else 0.05

    out, rep = [], []
    for s, (m1, m5) in zip(stocks, got):
        c, r = s["code"], real.get(s["code"])
        by = {x[1]: x for x in m1 if "09:00" <= x[1] <= "13:24"}   # 13:25 起是收盤集合競價，13:30 用官方收盤價
        row = dict(code=c, name=s["name"], n=len(by), y1=by.get("09:00"), tail=[x for x in m1 if x[1] > "13:24"])
        rep.append(row)
        if not r or r["close"] != r["close"] or r["o"] != r["o"] or len(by) < 30:
            row["err"] = "沒有足夠的 1 分 K 或當天沒有成交"
            continue
        y = round(r["close"] - r["diff"], 2) if r["diff"] == r["diff"] else hist[0][1][c]["close"]
        u, w = limits(y)
        if r["h"] > u + 1e-6 or r["l"] < w - 1e-6:
            u = w = None     # 沒有漲跌幅限制的股票
        total = round(r["vol"])
        vols = {t: x[6] / 1000 for t, x in by.items()}
        gap = total - sum(vols.values())
        v0 = vols.get("09:00", 0)
        if v0 > 0:
            add0, add1 = 0, max(0, gap)
        else:
            add1 = min(max(0, gap), med * total)
            add0 = max(0, gap - add1)
        k, last, cum, done = [], y, 0.0, 0
        for t in R.MINUTES:
            x = by.get(t)
            if t == "09:00" and add0 > 0 and not x:
                x = (day.isoformat(), t, r["o"], r["o"], r["o"], r["o"], 0)
            if t == "13:30":
                x = (day.isoformat(), t, *[r["close"]] * 4, 0)
            v = vols.get(t, 0) + (add0 if t == "09:00" else add1 if t == "13:30" else 0)
            cum += v
            iv = max(0, round(cum) - done)
            done += iv
            if x:
                o, h, l, cl = x[2:6]
                last = cl
            else:
                o = h = l = cl = last
            k.append([t, o, h, l, cl, iv])
        if by.get("09:00") and k[0][1] != r["o"]:
            row["open_fix"] = [k[0][1], r["o"]]
            k[0][1] = r["o"]
            k[0][2], k[0][3] = max(k[0][2], r["o"]), min(k[0][3], r["o"])
        hi, lo = max(b[2] for b in k), min(b[3] for b in k)
        row.update(y=y, real=[r["o"], r["h"], r["l"], r["close"], total], got=[k[0][1], hi, lo, k[-1][4], done],
                   gap=round(gap / total * 100, 1) if total else None, add0=round(add0), add1=round(add1),
                   ratio=round(max(abs(b[4] / a[4] - 1) for a, b in zip(k, k[1:])) * 100, 2))
        h60 = []
        for d in sorted({x[0] for x in m5} & past):
            h60 += [[d] + b for b in R.hour_bars([[x[1], *x[2:6], round(x[6] / 1000)] for x in m5 if x[0] == d])]
        s = dict(s, flip=marks.get(c, []), dk=R.daily_k(c, hist), h60=h60, y=y, u=u, w=w, k=k, q=[])
        row["h60"], row["dk"] = len(h60), len(s["dk"])
        out.append(s)

    info["close_share"] = round(med * 100, 1)
    js = dict(date=day.isoformat(), picked=info, sample=False, backfill=True, nobook=True,
              note="事後補的資料：1 分 K 來自 Yahoo 財經，開盤價、收盤價和全天成交量以證交所、櫃買中心當日資料校正；"
                   "開盤和收盤那兩分鐘的成交量含估算。",
              upto="13:30", done=True, saved=R.now().strftime("%Y-%m-%d %H:%M:%S"), stocks=out)
    if len(out) >= 40:
        path.write_text(json.dumps(js, ensure_ascii=False, separators=(",", ":")), "utf-8")
        R.update_index()
    rd = R.ROOT / "reports" / "backfill"
    rd.mkdir(parents=True, exist_ok=True)
    (rd / f"{day:%Y%m%d}.json").write_text(json.dumps(dict(info=info, ok=len(out), rows=rep), ensure_ascii=False, indent=0), "utf-8")
    print("完成", len(out), "檔", info)


if __name__ == "__main__":
    main()
