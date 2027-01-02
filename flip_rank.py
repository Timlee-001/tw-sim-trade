"""每月重算隔日沖分點名單（data/flip_brokers.json）

和 tw-margin-report 的 flip.py --rank 同一套算法、同一天（每月 2 日 03:17）執行；
因為 tw-margin-report 是私人倉庫、這裡讀不到，所以把那段程式搬過來自己算。
（tw-margin-report 那邊如果改了算法，這裡不會自動跟著改。）

算法：
  1. 最近 60 個交易日，每天的漲停股（漲幅 ≥ 9.5%、成交 ≥ 1,000 張、成交值 ≥ 1 億、收盤 ≥ 10 元；
     當天漲停超過 60 檔的全面大漲日不算），查個股主力進出，找出常在漲停日大買、隔天賣掉的分點當候選
     （另外加上舊名單的分點）
  2. 候選分點逐日抓買賣超：「大買」＝單一股票買超 ≥ 1,000 萬元而且當天賣出 ≤ 買進三成；
     「倒貨」＝之後淨賣出 ≥ 買超七成。算漲停日大買後隔天倒貨率、3 天內倒貨率
  3. 入選：漲停日大買 ≥ 14 次、隔天倒貨 ≥ 45%、3 天內 ≥ 65%；符合的少於 8 個或抓不到的超過 5 個就保留舊名單
資料來源：富邦證券網站公開頁面（MoneyDJ 系統）；每日行情用 data/daily/ 快取（不夠的會先補抓）

用法：python flip_rank.py           重算並更新名單
      python flip_rank.py --test    只用最近 15 個交易日試算，寫到 reports/flip_rank_test.json，不動名單
輸出：data/flip_brokers.json、reports/flip_rank_run.txt（第 1 行時間、第 2 行 OK／ERROR）
"""
import collections
import datetime as dt
import json
import pathlib
import re
import sys
import time
import traceback

import requests

import recorder

ROOT = pathlib.Path(__file__).resolve().parent
LIST, REP = ROOT / "data" / "flip_brokers.json", ROOT / "reports"
# MoneyDJ 系統的券商網站（內容相同）；目前這個不能用時自動換下一個（和 tw-margin-report 的 flip.py 相同）
HOSTS = ["https://fubon-ebrokerdj.fbs.com.tw", "https://jdata.yuanta.com.tw", "https://kgieworld.moneydj.com",
         "https://concords.moneydj.com", "https://newjust.masterlink.com.tw", "https://stock.capital.com.tw"]
_HI = [0]
H = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"}
TZ = dt.timezone(dt.timedelta(hours=8))
AMT, SELL, DUMP = 10000, 0.3, 0.7     # 仟元、賣÷買、倒貨比例
WIN, BROAD = 60, 60                   # 看幾個交易日；當天漲停超過幾檔就不列入（全面大漲）
R_N, R_D1, R_D3 = 14, 45, 65          # 入選：漲停日大買 ≥ 14 次、隔天倒貨 ≥ 45%、3 天內 ≥ 65%
STOCK = re.compile(r"[1-9]\d{3}")
N1 = r"[^>]*>\s*(-?[\d,]+)\s*</td>\s*"
RE_ZG = re.compile(r"(?:GenLink2stk\('(?:AS)?([^']+)'|Link2Stk\('([^']+)'\))(?:(?!</td>).)*</td>\s*<td" + N1 + "<td" + N1 + "<td", re.S | re.I)
RE_ZC = re.compile(r"zco0\.djhtm\?a=\d+&b=(\w+)&BHID=(\w+)\"[^>]*>([^<]+)</a></td>\s*<td" + N1 + "<td" + N1 + "<td" + N1 + r"<td[^>]*>\s*([\d.]+)%", re.I)
S = requests.Session()


def iv(x):
    return int(x.replace(",", ""))


def q(D):
    return f"{D[:4]}-{int(D[4:6])}-{int(D[6:])}"


def get(path):
    for k in range(3 + len(HOSTS)):
        try:
            r = S.get(HOSTS[_HI[0]] + path, headers=H, timeout=15)
            if r.status_code == 200:
                time.sleep(0.5)
                return r.content.decode("big5", "ignore")
            if r.status_code in (403, 404, 410) and _HI[0] < len(HOSTS) - 1:   # 這個網站不能用了：換下一個
                print("換網站：", HOSTS[_HI[0]], r.status_code, flush=True)
                _HI[0] += 1
                continue
        except requests.RequestException:
            pass
        time.sleep(3 * (k % 3 + 1))
    return None


def branch_day(b, D):
    """分點 b 在 D 當天 {代號: (買仟元, 賣仟元)}；抓不到回傳 None"""
    t = get(f"/z/zg/zgb/zgb0.djhtm?a={b['a']}&b={b['b']}&c=B&e={q(D)}&f={q(D)}")
    if t is None or "資料日期" not in t:
        return None
    out = {}
    for m in RE_ZG.finditer(t):
        c = m.group(1) or m.group(2)
        if STOCK.fullmatch(c):
            out[c] = (iv(m.group(3)), iv(m.group(4)))
    return out


def big(o):
    return {c: B - Z for c, (B, Z) in o.items() if B - Z >= AMT and Z <= SELL * B}


def status(line, name="flip_rank_run.txt"):
    REP.mkdir(parents=True, exist_ok=True)
    (REP / name).write_text(f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M:%S}\n{line}\n", "utf-8")
    print(line, flush=True)


_DAY = {}


def day_rows(D):
    if D not in _DAY:
        d = dt.date(int(D[:4]), int(D[4:6]), int(D[6:]))
        q = recorder.load_cache(d) or {}
        if q and not any(r.get("amt") is not None for r in q.values()):   # 舊快取沒有成交值：重抓一次
            q2 = recorder.fetch_day(d, shares=any(r.get("lots") for r in q.values() if r["mkt"] == "市"))
            if q2:
                recorder.save_cache(d, q2)
                q = q2
        _DAY[D] = q
    return _DAY[D]


def dates():
    return sorted(p.stem for p in recorder.DAILY.glob("2*.json"))


def limitups(D):
    """漲停（漲幅 ≥ 9.5%）、成交 ≥ 1,000 張、成交值 ≥ 1 億、收盤 ≥ 10 元"""
    out = set()
    for c, r in day_rows(D).items():
        cl, d, v = r.get("close"), r.get("diff"), r.get("vol")
        if None in (cl, d, v) or cl != cl or d != d or v != v:
            continue
        w = r.get("amt")
        if w is None or w != w:
            w = cl * v / 1e5   # 舊快取沒有成交值：用收盤價 × 張數估算（億元）
        if STOCK.fullmatch(c) and cl - d > 0 and d / (cl - d) >= .095 and v >= 1000 and w >= 1 and cl >= 10:
            out.add(c)
    return out


def rank(test=False):
    recorder.history(dt.datetime.now(TZ).date(), need=WIN + 1)   # 先把每日行情補齊到昨天
    ds = dates()[-(15 if test else WIN):]
    LU = {d: limitups(d) for d in ds}
    LU = {d: s for d, s in LU.items() if len(s) < BROAD}
    # 1) 從漲停股反查買超分點，找出候選（總公司、外資不列入：客戶太多，看不出是誰）
    cnt, code, cache = collections.defaultdict(lambda: [0, 0]), {}, {}

    def zco(c, D):
        if (c, D) not in cache:
            t = get(f"/z/zc/zco/zco.djhtm?a={c}&e={q(D)}&f={q(D)}") or ""
            o = {}
            for m in RE_ZC.finditer(t):
                b, a, nm, x, y, _, p = m.groups()
                o[nm] = (iv(x), iv(y), float(p))
                code[nm] = (a, b)
            cache[c, D] = o
        return cache[c, D]

    for i, D in enumerate(ds[:-1]):
        for c in sorted(LU.get(D, ())):
            a, z = zco(c, D), zco(c, ds[i + 1])
            for nm, (x, y, p) in a.items():
                if x > y and p >= 1 and y <= SELL * x and code[nm][0] != code[nm][1]:
                    cnt[nm][0] += 1
                    w = z.get(nm)
                    cnt[nm][1] += bool(w and (w[1] - w[0]) >= DUMP * (x - y))
        print(D, len(cache), flush=True)
    old = json.loads(LIST.read_text("utf-8")) if LIST.exists() else {"list": []}
    cand = {n for n, (k, f) in cnt.items() if k >= 8 and f >= .4 * k}
    cand |= {b["name"] for b in old["list"]}
    code.update({b["name"]: (b["a"], b["b"]) for b in old["list"] if b["name"] not in code})
    print("候選", len(cand), sorted(cand), flush=True)
    # 2) 候選分點逐日抓買賣超，算漲停日／非漲停日大買之後的倒貨率
    res, miss = [], 0
    for nm in sorted(cand):
        b = dict(name=nm, a=code[nm][0], b=code[nm][1])
        P = {D: branch_day(b, D) for D in ds}
        if sum(v is None for v in P.values()) > 6:
            miss += 1
            continue
        k = {True: [0, 0, 0], False: [0, 0, 0]}
        for i, D in enumerate(ds[:-1]):
            if D not in LU or not P[D] or P[ds[i + 1]] is None:
                continue
            for c, n in big(P[D]).items():
                x, cum, d1, d3 = k[c in LU[D]], 0, 0, 0
                for j in (1, 2, 3):
                    if i + j < len(ds) and P[ds[i + j]]:
                        y = P[ds[i + j]].get(c)
                        cum += (y[1] - y[0]) if y else 0
                    if cum >= DUMP * n:
                        d3 = 1
                        d1 = d1 or j == 1
                x[0], x[1], x[2] = x[0] + 1, x[1] + d1, x[2] + d3
        u, o = k[True], k[False]
        pc = lambda v, n: round(v / n * 100) if n else None  # noqa: E731
        b.update(n=u[0], d1=pc(u[1], u[0]), d3=pc(u[2], u[0]), on=o[0], o1=pc(o[1], o[0]))
        res.append(b)
        print(b, flush=True)
    if test:
        REP.mkdir(parents=True, exist_ok=True)
        (REP / "flip_rank_test.json").write_text(json.dumps({"days": ds, "miss": miss, "res": res}, ensure_ascii=False), "utf-8")
        return status(f"OK 試算 {len(res)} 個分點、{miss} 個抓不到")
    new = sorted([b for b in res if b["n"] >= R_N and b["d1"] >= R_D1 and b["d3"] >= R_D3], key=lambda b: -b["d1"])
    if len(new) < 8 or miss > 5:
        raise RuntimeError(f"只有 {len(new)} 個分點符合、{miss} 個抓不到，保留舊名單")
    was, now = {b["name"] for b in old["list"]}, {b["name"] for b in new}
    LIST.write_text(json.dumps({"made": dt.datetime.now(TZ).strftime("%Y-%m-%d"), "from": ds[0], "to": ds[-1], "add": sorted(now - was),
                                "drop": sorted(was - now), "list": new}, ensure_ascii=False, indent=1), "utf-8")
    status(f"OK {len(new)} 個分點；新增 {'、'.join(sorted(now - was)) or '無'}；移除 {'、'.join(sorted(was - now)) or '無'}")


if __name__ == "__main__":
    try:
        rank("--test" in sys.argv)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        status(f"ERROR {str(e)[:120]}")
        sys.exit(1)
