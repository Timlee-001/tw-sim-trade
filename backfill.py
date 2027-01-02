"""補一個已經過去的交易日（沒有即時記錄的日子），格式和 recorder.py 相同，給「盤勢重播練習」用。

用法：python backfill.py 2026-12-24 [更多日期…]
  - 已有即時記錄而且完整（recorder.good）的日子不覆蓋；空的或不完整的會改用這裡的資料，
    但保留當時錄到的五檔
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
OPEN_CAP = 0.15    # 估算的開盤量最多占全天幾成


def yahoo(code, mkt, interval, start, end):
    """回傳 [(日期, HH:MM, 開, 高, 低, 收, 股數)]"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.{'TW' if mkt == '市' else 'TWO'}"
    global blocked
    for i in range(3):
        if blocked >= 4:
            raise RuntimeError("Yahoo 連續回覆 429（請求太多），先停止，不再重試")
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


def clean(vols, f5, total):
    """修掉 Yahoo 的錯誤成交量：有些分鐘會變成「當天累計量」。用同一天的 5 分 K 逐段比對，
    1 分 K 加總比 5 分 K 多的那一段，把最大的那一分鐘改成差額。vols、f5 單位都是張。回傳修了哪些分鐘。"""
    fixed = []
    for b in sorted(f5):
        if b == "09:00":
            continue
        h, m = b.split(":")
        ms = [t for t in (f"{h}:{int(m) + i:02d}" for i in range(5)) if t in vols]
        if ms and sum(vols[t] for t in ms) > f5[b] * 1.05 + 5:
            t = max(ms, key=vols.get)
            new = max(0.0, f5[b] - sum(vols[x] for x in ms if x != t))
            fixed.append([t, round(vols[t]), round(new)])
            vols[t] = new
    while sum(vols.values()) > total * 1.005:      # 還是超過全天量：把最突出的那一分鐘改成前後 10 分鐘的中位數
        t = max(vols, key=vols.get)
        ts = sorted(vols)
        i = ts.index(t)
        new = statistics.median([vols[x] for x in ts[max(0, i - 10):i + 11] if x != t])
        if new >= vols[t]:
            break
        fixed.append([t, round(vols[t]), round(new)])
        vols[t] = new
    return fixed


def fix_hours(h60, dk):
    """60 分 K：某天加總比官方全天量多（Yahoo 的累計量錯誤）時，把最大那根改成官方量減掉其他根。"""
    day_vol = {b[0]: b[5] for b in dk}
    for d in {b[0] for b in h60} & set(day_vol):
        bs = [b for b in h60 if b[0] == d]
        if sum(b[6] for b in bs) > day_vol[d] * 1.03 + 5:
            x = max(bs, key=lambda b: (b[6], b[1]))
            x[6] = max(0, day_vol[d] - sum(b[6] for b in bs if b is not x))
    return h60


class NotReady(Exception):
    """當天盤後資料還沒公布"""


def run(day):
    n = R.now()
    if not R.is_trading(day) or day > n.date() or (day == n.date() and n.time() < dt.time(14, 0)):
        raise ValueError(f"{day} 不是已經收盤的交易日")
    path, old = R.DATA / f"{day:%Y%m%d}.json", {}
    if path.exists():
        old = json.loads(path.read_text("utf-8"))
        if not old.get("backfill") and R.good(old):
            print(f"{day} 已有完整的即時記錄，不覆蓋")
            return True
    books = {s["code"]: s["q"] for s in old.get("stocks", []) if sum(1 for q in s.get("q") or [] if q) >= 30}
    hist = R.history(day)
    real = R.load_cache(day)
    if not real:
        real = R.fetch_day(day, shares=True)
        if not real:
            raise NotReady(f"{day} 盤後資料還沒公布")
        R.save_cache(day, real)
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
        m5 = yahoo(s["code"], s["mkt"], "5m", t0 - dt.timedelta(days=32), t0 + dt.timedelta(days=1))
        return [x for x in m1 if x[0] == day.isoformat()], m5

    got = [grab(s) for s in stocks]

    # 整理每檔的成交量；收盤撮合大約占全天多少：用 5 分 K 有給開盤量的股票估
    vol, share = {}, []
    for s, (m1, m5) in zip(stocks, got):
        r = real.get(s["code"])
        v = {x[1]: x[6] / 1000 for x in m1 if "09:00" <= x[1] <= "13:24"}
        f5 = {x[1]: x[6] / 1000 for x in m5 if x[0] == day.isoformat() and "09:00" <= x[1] <= "13:20"}
        if not r or not r["vol"]:
            continue
        fixed = clean(v, f5, r["vol"])
        op = f5.get("09:00", 0) - sum(v.get(f"09:0{i}", 0) for i in range(5)) if f5.get("09:00") else 0
        op = op if 0 < op <= r["vol"] - sum(v.values()) + 1 else 0
        vol[s["code"]] = (v, op, fixed)
        if op:
            share.append(max(0.0, r["vol"] - sum(v.values()) - op) / r["vol"])
    med = statistics.median(share) if share else 0.04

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
        vols, op, row["fixed"] = vol[c]
        gap = max(0, total - sum(vols.values()))
        if op:
            add0, add1 = op, max(0, gap - op)
        else:
            add1 = min(gap, med * total)
            add0 = min(gap - add1, OPEN_CAP * total)     # 缺太多時不硬塞在開盤，剩下的標成 miss
        miss = gap - add0 - add1
        first = min(by)      # 開盤那一分鐘：Yahoo 少了 09:00 而且開盤價對不上，就補一根 09:00
        ot = "09:00" if first == "09:00" or by[first][2] != r["o"] else first
        if vols.get(ot, 0) + add0 < 1:     # 開盤一定有成交，至少算 1 張
            add0, add1 = 1, max(0, add1 - 1)
        k, last, cum, done = [], y, 0.0, 0
        for t in R.MINUTES:
            x = by.get(t)
            if t == ot and not x:
                x = (day.isoformat(), t, r["o"], r["o"], r["o"], r["o"], 0)
            if t == "13:30":
                x = (day.isoformat(), t, *[r["close"]] * 4, 0)
            v = vols.get(t, 0) + (add0 if t == ot else add1 if t == "13:30" else 0)
            cum += v
            iv = max(0, round(cum) - done)
            done += iv
            if x:
                o, h, l, cl = x[2:6]
                last = cl
            else:
                o = h = l = cl = last
            # 第一筆成交之前（延後開盤）：沒有價格
            k.append([t, o, h, l, cl, iv] if t >= ot else [t, None, None, None, None, 0])
        if by.get("09:00") and k[0][1] != r["o"]:
            row["open_fix"] = [k[0][1], r["o"]]
            k[0][1] = r["o"]
            k[0][2], k[0][3] = max(k[0][2], r["o"]), min(k[0][3], r["o"])
        kk = [b for b in k if b[1] is not None]
        hi, lo = max(b[2] for b in kk), min(b[3] for b in kk)
        row.update(y=y, real=[r["o"], r["h"], r["l"], r["close"], total], got=[kk[0][1], hi, lo, k[-1][4], done],
                   gap=round(gap / total * 100, 1) if total else None, add0=round(add0), add1=round(add1),
                   op=round(op), ot=ot, miss=round(miss / total * 100, 1), ratio=round(max(abs(b[4] / a[4] - 1) for a, b in zip(kk, kk[1:])) * 100, 2))
        h60 = []
        for d in sorted({x[0] for x in m5} & past):
            h60 += [[d] + b for b in R.hour_bars([[x[1], *x[2:6], round(x[6] / 1000)] for x in m5 if x[0] == d])]
        s = dict(s, flip=marks.get(c, []), dk=R.daily_k(c, hist), h60=fix_hours(h60, R.daily_k(c, hist)), miss=round(miss / total * 100), y=y, u=u, w=w, k=k, q=books.get(c, []))
        row["h60"], row["dk"] = len(h60), len(s["dk"])
        out.append(s)

    info["close_share"] = round(med * 100, 1)
    nb = sum(1 for s in out if s["q"])
    js = dict(date=day.isoformat(), picked=info, sample=False, backfill=True, nobook=nb < len(out) / 2,
              note="事後補的資料：1 分 K 來自 Yahoo 財經，開盤價、收盤價和全天成交量以證交所、櫃買中心當日資料校正；"
                   "Yahoo 少算的成交量補在開盤和收盤那兩分鐘，是估算。"
                   + ("五檔是盤中錄到的，沒錄到的時段是空的。" if nb >= len(out) / 2 else ""),
              upto="13:30", done=True, saved=R.now().strftime("%Y-%m-%d %H:%M:%S"), stocks=out)
    if len(out) >= 40:
        path.write_text(json.dumps(js, ensure_ascii=False, separators=(",", ":")), "utf-8")
        R.update_index()
    rd = R.ROOT / "reports" / "backfill"
    rd.mkdir(parents=True, exist_ok=True)
    (rd / f"{day:%Y%m%d}.json").write_text(json.dumps(dict(info=info, ok=len(out), rows=rep), ensure_ascii=False, indent=0), "utf-8")
    print("完成", day, len(out), "檔", info, flush=True)
    return len(out) >= 40


def main():
    for a in sys.argv[1:]:
        run(dt.date.fromisoformat(a))


if __name__ == "__main__":
    main()
