"""台股模擬交易練習：每天記錄 60 檔熱門股的 1 分 K 與五檔

每個交易日由 GitHub Actions 定時啟動（08:20，08:40 備援），步驟：
  1. 開盤前選股（前一交易日資料，上市＋上櫃個股，不含 ETF，收盤 ≥ 10 元、成交 ≥ 1,000 張）：
     - 週轉率前 20：前一日成交張數 ÷ 發行張數
     - 均量比前 20：前一日成交張數 ÷ 再往前 5 個交易日平均量；
       另需再往前 10 個交易日平均量 ≥ 1,000 張（和每日盤勢彙整「均量比」同一套股票池）
     - 爆大量前 20：和每日盤勢彙整「爆量」同條件（漲幅 > 5%、成交 > 1,500 張、
       量 ≥ 前 5 日均量 1.5 倍、收盤 < 500 元），依量比排序
     - 依序選：週轉率 → 均量比 → 爆大量，前面選過的往下補，每天固定 60 檔；
       爆大量符合條件的不夠時，用均量比名單接著往下補（標「爆大量補位」）
  2. 09:00～13:30 每 10 秒向證交所基本市況報導網站（mis.twse.com.tw）抓即時報價（每次分兩批，各 30 檔），
     合成 1 分 K（開高低收、成交張數），並記下每分鐘最後一刻的五檔買賣價量
  3. 存到 data/YYYYMMDD.json，並更新 data/index.json；盤中每 30 分鐘存回 GitHub 一次

用法：python recorder.py            正式記錄（非交易日直接結束）
      python recorder.py --test     測試：不檢查交易日，只選股並抓 1 分鐘，寫 data/test.json
      python recorder.py --pick     只選股，印出名單
"""
import datetime as dt
import json
import pathlib
import re
import subprocess
import sys
import time
import traceback

import requests

TZ = dt.timezone(dt.timedelta(hours=8))
ROOT = pathlib.Path(__file__).resolve().parent
DATA = ROOT / "data"
HOL_FILE = DATA / "holidays.json"
STOCK = re.compile(r"^[1-9]\d{3}$")   # 四碼個股（00 開頭的 ETF 不算）
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
      "Accept": "application/json, text/plain, */*"}
MIS_UA = dict(UA, Referer="https://mis.twse.com.tw/stock/index.jsp")
TOP = 20            # 每份名單幾檔
SURGE_PCT, SURGE_VOL, SURGE_RATIO, SURGE_PMAX = 5.0, 1500, 1.5, 500  # 爆大量：和每日盤勢彙整「爆量」同條件
MIN_CLOSE = 10      # 收盤價下限（元）
MIN_VOL = 1000      # 週轉率、爆大量名單：前一日成交張數下限
MIN_AVG10 = 1000    # 均量比名單：再往前 10 日均量下限
POLL = 10           # 幾秒抓一次
PUSH_EVERY = 30     # 盤中幾分鐘存回 GitHub 一次
START, END = dt.time(9, 0), dt.time(13, 30)
STOP_AT = dt.time(13, 32)   # 收盤價 13:30 撮合後才出來，多等一下


def now():
    return dt.datetime.now(TZ)


def num(s):
    try:
        return float(str(s).replace(",", "").strip())
    except (TypeError, ValueError):
        return float("nan")


def fnum(s):
    try:
        v = float(str(s).replace(",", "").strip())
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def get(url):
    last = None
    for i in range(4):
        try:
            r = requests.get(url, headers=UA, timeout=40)
            r.raise_for_status()
            time.sleep(1.5)  # 避免太密集被擋
            return r.json()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"抓取失敗：{url}\n{last}")


# ---------- 交易日（和 tw-margin-report 的 news.py 同一套） ----------
def holidays_online(year):
    try:
        js = get(f"https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?response=json&date={year}0101")
        m = re.search(r"(\d{2,4})\s*年", str(js.get("title", "")))
        if not m or int(m.group(1)) + (1911 if int(m.group(1)) < 1000 else 0) != year:
            return None
        out = set()
        for row in js.get("data", []):
            d, name = str(row[0]), " ".join(str(x) for x in row[1:])
            if "開始交易" in name or "最後交易" in name:
                continue
            m = re.match(r"(\d{2,4})[-/](\d{1,2})[-/](\d{1,2})", d)
            if not m:
                continue
            y = int(m.group(1))
            y = y + 1911 if y < 1000 else y
            if y == year:
                out.add(dt.date(y, int(m.group(2)), int(m.group(3))))
        return out or None
    except Exception:  # noqa: BLE001
        return None


def holidays_backup(year):
    try:
        days = json.loads(HOL_FILE.read_text("utf-8")).get(str(year))
        return {dt.date.fromisoformat(x) for x in days} if days else None
    except Exception:  # noqa: BLE001
        return None


_HOL = {}


def is_trading(d):
    if d.weekday() >= 5:
        return False
    if d.year not in _HOL:
        h = holidays_online(d.year)
        _HOL[d.year] = h if h is not None else holidays_backup(d.year)
    h = _HOL[d.year]
    return True if h is None else d not in h


# ---------- 盤後資料（選股用） ----------
def idx(fields, name):
    clean = [re.sub(r"<[^>]+>", "", f).strip() for f in fields]
    return clean.index(name)


def fetch_day(d, shares=False):
    """某交易日上市＋上櫃個股 {代號: dict(mkt, name, close, vol(張), lots(發行張數))}；沒資料回傳 None。"""
    D, DS, RD = d.strftime("%Y%m%d"), d.strftime("%Y/%m/%d"), f"{d.year - 1911}/{d:%m/%d}"
    m = get(f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={D}&type=ALLBUT0999&response=json")
    if m.get("stat") != "OK":
        return None
    o = get(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={DS}&type=EW&response=json")
    if not o.get("tables") or o["tables"][0].get("date") != RD or not o["tables"][0].get("data"):
        return None
    sh = {}
    if shares:
        q = get(f"https://www.twse.com.tw/rwd/zh/fund/MI_QFIIS?date={D}&selectType=ALLBUT0999&response=json")
        qdata = q.get("data") or (q.get("tables") or [{}])[0].get("data") or []
        sh = {r[0].strip(): num(r[3]) / 1000 for r in qdata}
    out = {}
    vt = next(t for t in m["tables"] if "證券代號" in t.get("fields", []) and "成交股數" in t.get("fields", []))
    F = lambda n: idx(vt["fields"], n)  # noqa: E731
    for r in vt["data"]:
        c = r[0].strip()
        if STOCK.match(c):
            sign = re.sub(r"<[^>]+>", "", r[F("漲跌(+/-)")] or "").strip()
            out[c] = dict(mkt="市", name=r[1].strip(), close=num(r[F("收盤價")]),
                          o=num(r[F("開盤價")]), h=num(r[F("最高價")]), l=num(r[F("最低價")]),
                          diff=num(r[F("漲跌價差")]) * (-1 if sign == "-" else 1),
                          vol=num(r[F("成交股數")]) / 1000, lots=sh.get(c), amt=num(r[F("成交金額")]) / 1e8)
    ot = o["tables"][0]
    G = lambda n: idx(ot["fields"], n)  # noqa: E731
    for r in ot["data"]:
        c = r[0].strip()
        if STOCK.match(c):
            out[c] = dict(mkt="櫃", name=r[1].strip(), close=num(r[G("收盤")]),
                          o=num(r[G("開盤")]), h=num(r[G("最高")]), l=num(r[G("最低")]),
                          diff=num(str(r[G("漲跌")]).replace(" ", "")),
                          vol=num(r[G("成交股數")]) / 1000, lots=num(r[G("發行股數")]) / 1000,
                          amt=num(r[G("成交金額(元)")]) / 1e8)
    return out


DAILY = DATA / "daily"   # 盤後資料快取（每天一個檔，留最近 KEEP_DAILY 個交易日）
KEEP_DAILY = 90
FIELDS = ["mkt", "name", "o", "h", "l", "close", "diff", "vol", "lots", "amt"]   # amt：成交值（億元）


def _clean(v):
    return None if isinstance(v, float) and v != v else v


def load_cache(d):
    p = DAILY / f"{d:%Y%m%d}.json"
    if not p.exists():
        return None
    try:
        rows = json.loads(p.read_text("utf-8"))["rows"]
        return {c: {k: (float("nan") if v is None and k not in ("lots", "amt") else v) for k, v in zip(FIELDS, r)}
                for c, r in rows.items()}
    except Exception:  # noqa: BLE001
        return None


def save_cache(d, q):
    DAILY.mkdir(parents=True, exist_ok=True)
    rows = {c: [_clean(r.get(k)) for k in FIELDS] for c, r in q.items()}
    (DAILY / f"{d:%Y%m%d}.json").write_text(json.dumps(dict(date=d.isoformat(), rows=rows), ensure_ascii=False,
                                                         separators=(",", ":")), "utf-8")
    for p in sorted(DAILY.glob("2*.json"))[:-KEEP_DAILY]:
        p.unlink()


def history(today, need=61):
    """today 之前 need 個交易日的盤後資料，由近到遠 [(日期, 資料)]。
    先讀 data/daily/ 快取，沒有的才上網抓（第一次約需幾分鐘）；最近一天需有發行張數（算週轉率）。"""
    res, day = [], today
    for _ in range(need * 2 + 20):
        day -= dt.timedelta(days=1)
        if not is_trading(day):
            continue
        first = not res
        q = load_cache(day)
        if q is None or (first and not any(r.get("lots") for r in q.values() if r["mkt"] == "市")):
            q = fetch_day(day, shares=first)
            if q:
                save_cache(day, q)
        if q:
            res.append((day, q))
            if len(res) >= need:
                break
    return res


# ---------- 隔日沖分點（和 tw-margin-report 的 flip.py 同一個資料來源與條件） ----------
# MoneyDJ 系統的券商網站（內容相同）；目前這個不能用時自動換下一個（和 tw-margin-report 的 flip.py 相同）
FLIP_HOSTS = ["https://fubon-ebrokerdj.fbs.com.tw", "https://jdata.yuanta.com.tw", "https://kgieworld.moneydj.com",
              "https://concords.moneydj.com", "https://newjust.masterlink.com.tw", "https://stock.capital.com.tw"]
_HI = [0]
FLIP_AMT, FLIP_SELL = 10000, 0.3      # 大買：單一股票買超 ≥ 1,000 萬元（仟元），當天賣出 ≤ 買進三成
FLIP_SHARE, FLIP_VOLA, FLIP_LU = 1.0, 4.0, 9.5   # 每日盤勢彙整「隔日沖大戶」：買超占成交量 ≥ 1%、波動率 ≥ 4%（漲停不限）
RE_ZG = re.compile(r"(?:GenLink2stk\('(?:AS)?([^']+)'|Link2Stk\('([^']+)'\))(?:(?!</td>).)*</td>\s*<td"
                   r"[^>]*>\s*(-?[\d,]+)\s*</td>\s*<td[^>]*>\s*(-?[\d,]+)\s*</td>\s*<td", re.S | re.I)


def flip_get(path):
    for k in range(3 + len(FLIP_HOSTS)):
        try:
            r = requests.get(FLIP_HOSTS[_HI[0]] + path, headers=UA, timeout=15)
            if r.status_code == 200:
                time.sleep(0.5)
                return r.content.decode("big5", "ignore")
            if r.status_code in (403, 404, 410) and _HI[0] < len(FLIP_HOSTS) - 1:   # 這個網站不能用了：換下一個
                print("換網站：", FLIP_HOSTS[_HI[0]], r.status_code, flush=True)
                _HI[0] += 1
                continue
        except requests.RequestException:
            pass
        time.sleep(3 * (k % 3 + 1))
    return None


def flip_marks(d1, codes, hist):
    """前一交易日，隔日沖分點名單（data/flip_brokers.json）大買了 codes 裡的哪些股票。
    回傳 ({代號: [dict(br, amt(萬元), lots(約), sh(占成交量%))]}, 說明)"""
    try:
        B = json.loads((DATA / "flip_brokers.json").read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}, "沒有分點名單"
    q1 = hist[0][1]
    qd = f"{d1.year}-{d1.month}-{d1.day}"
    out, ok = {}, 0
    want = set(codes)
    for b in B.get("list", []):
        t = flip_get(f"/z/zg/zgb/zgb0.djhtm?a={b['a']}&b={b['b']}&c=B&e={qd}&f={qd}")
        if t is None or "資料日期" not in t:
            continue
        ok += 1
        for m in RE_ZG.finditer(t):
            c = m.group(1) or m.group(2)
            if c not in want:
                continue
            buy, sell = int(m.group(3).replace(",", "")), int(m.group(4).replace(",", ""))
            net = buy - sell
            if net < FLIP_AMT or sell > FLIP_SELL * buy:
                continue
            r = q1.get(c)
            if not r or not (r["close"] == r["close"]) or not r["vol"]:
                continue
            lots = net / r["close"]          # 仟元 ÷ 元 ＝ 張（約）
            sh = lots / r["vol"] * 100
            base = r["close"] - (r["diff"] if r["diff"] == r["diff"] else 0)
            pct = r["diff"] / base * 100 if base > 0 and r["diff"] == r["diff"] else None
            va = []
            for _, q in hist[:20]:
                x = q.get(c)
                if x and x["h"] == x["h"] and x["l"] == x["l"] and x["diff"] == x["diff"] and x["close"] - x["diff"] > 0:
                    va.append((x["h"] - x["l"]) / (x["close"] - x["diff"]) * 100)
            vola = sum(va) / len(va) if len(va) >= 10 else None
            lu = pct is not None and pct >= FLIP_LU
            if sh < FLIP_SHARE or (not lu and vola is not None and vola < FLIP_VOLA):
                continue
            out.setdefault(c, []).append(dict(br=b["name"], amt=round(net / 10), lots=round(lots), sh=round(sh, 1)))
    for v in out.values():
        v.sort(key=lambda x: -x["amt"])
    return out, f"{len(B.get('list', []))} 個分點抓到 {ok} 個（名單 {B.get('made', '?')} 版）"


def daily_k(code, hist, n=60):
    out = []
    for d, q in reversed(hist[:n]):
        r = q.get(code)
        if r and r["close"] == r["close"] and r["o"] == r["o"]:
            out.append([d.isoformat(), r["o"], r["h"], r["l"], r["close"], round(r["vol"])])
    return out


def hour_bars(k):
    """1 分 K → 60 分 K（09、10、11、12、13 點開始，13:30 併入 13 點那根）"""
    out = {}
    for t, o, h, l, c, v in k:
        if o is None or not v:
            continue
        hh = t[:2]
        b = out.get(hh)
        if b is None:
            out[hh] = [f"{hh}:00", o, h, l, c, v]
        else:
            b[2], b[3], b[4], b[5] = max(b[2], h), min(b[3], l), c, b[5] + v
    return [out[h] for h in sorted(out)]


def past_hours(today, codes, days=20):
    """之前記錄過的日子（data/YYYYMMDD.json），每檔的 60 分 K：{代號: [[日期, 時間, o, h, l, c, v]…]}"""
    res = {c: [] for c in codes}
    files = [p for p in sorted(DATA.glob("2*.json")) if p.stem < f"{today:%Y%m%d}"][-days:]
    for p in files:
        try:
            js = json.loads(p.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for s in js.get("stocks", []):
            if s.get("code") in res:
                res[s["code"]] += [[js["date"]] + b for b in hour_bars(s.get("k", []))]
    return res


def pick(hist):
    """hist：由近到遠的 [(日期, {代號: dict})]，至少 11 天。回傳 (股票清單, 說明)。
    三份名單各取前 20：週轉率 → 均量比 → 爆大量，前面已選過的往下補，固定 60 檔。
    爆大量符合條件的不夠 20 檔時，用均量比名單接著往下補（標「補位」）。"""
    d1, q1 = hist[0]
    prev5 = [q for _, q in hist[1:6]]
    prev10 = [q for _, q in hist[1:11]]

    def avg(c, days):
        v = [q[c]["vol"] for q in days if c in q and q[c]["vol"] == q[c]["vol"]]
        return sum(v) / len(v) if len(v) == len(days) else None

    turn, ratio, surge = [], [], []
    for c, r in q1.items():
        if not (r["close"] == r["close"] and r["close"] >= MIN_CLOSE and r["vol"] == r["vol"]):
            continue
        a5, a10 = avg(c, prev5), avg(c, prev10)
        if r.get("lots") and r["lots"] > 0 and r["vol"] >= MIN_VOL:
            turn.append((r["vol"] / r["lots"] * 100, c))
        if a5 and a10 and a10 >= MIN_AVG10:
            ratio.append((r["vol"] / a5, c))
        base = r["close"] - (r.get("diff") if r.get("diff") == r.get("diff") else float("nan"))
        if a5 and base == base and base > 0 and r["vol"] >= MIN_VOL:
            pct = r["diff"] / base * 100
            if pct > SURGE_PCT and r["vol"] > SURGE_VOL and r["vol"] >= SURGE_RATIO * a5 and r["close"] < SURGE_PMAX:
                surge.append((r["vol"] / a5, c))
    for x in (turn, ratio, surge):
        x.sort(reverse=True)
    T = {c: (i, v) for i, (v, c) in enumerate(turn, 1)}
    R = {c: (i, v) for i, (v, c) in enumerate(ratio, 1)}
    U = {c: (i, v) for i, (v, c) in enumerate(surge, 1)}

    chosen, lists = [], {}

    def take(ranked, name, fill=None):
        got = []
        for _, c in ranked:
            if len(got) >= TOP:
                break
            if c not in chosen:
                got.append(c)
                chosen.append(c)
                lists[c] = name
        if fill and len(got) < TOP:
            for _, c in fill:
                if len(got) >= TOP:
                    break
                if c not in chosen:
                    got.append(c)
                    chosen.append(c)
                    lists[c] = name
        return got

    take(turn, "turnover")
    take(ratio, "volratio")
    take(surge, "surge", fill=ratio)
    stocks = []
    for c in chosen:
        r = q1[c]
        src = []
        if c in T and (T[c][0] <= TOP or lists[c] == "turnover"):
            src.append(f"週轉率第{T[c][0]}名")
        if c in R and (R[c][0] <= TOP or lists[c] == "volratio"):
            src.append(f"均量比第{R[c][0]}名")
        if c in U and (U[c][0] <= TOP or lists[c] == "surge"):
            src.append(f"爆大量第{U[c][0]}名")
        if lists[c] == "surge" and c not in U:
            src.append("爆大量補位")
        stocks.append(dict(code=c, name=r["name"], mkt=r["mkt"], src=src, list=lists[c],
                           pvol=round(r["vol"]), pclose=r["close"],
                           turn=round(T[c][1], 2) if c in T else None,
                           ratio=round(R[c][1], 2) if c in R else None))
    info = dict(base=d1.isoformat(), turn_pool=len(turn), ratio_pool=len(ratio), surge_pool=len(surge))
    return stocks, info


# ---------- 盤中記錄 ----------
def split5(s, f=fnum):
    parts = [x for x in str(s or "").split("_") if x != ""]
    out = [f(x) for x in parts[:5]]
    return out + [None] * (5 - len(out))


BATCH = 30   # 一次抓幾檔（60 檔分兩次）


def mis(sess, stocks):
    out = []
    for i in range(0, len(stocks), BATCH):
        ex = "|".join(f"{'tse' if s['mkt'] == '市' else 'otc'}_{s['code']}.tw" for s in stocks[i:i + BATCH])
        url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?json=1&delay=0&ex_ch={ex}&_={int(time.time() * 1000)}"
        try:
            r = sess.get(url, headers=MIS_UA, timeout=(5, 8))
            r.raise_for_status()
            out += r.json().get("msgArray", [])
        except Exception as e:  # noqa: BLE001
            print(f"{now():%H:%M:%S} 第 {i // BATCH + 1} 批抓取失敗：{e}", flush=True)
    if not out:
        raise RuntimeError("全部批次都失敗")
    return out


def minute_list():
    out, t = [], dt.datetime(2000, 1, 1, START.hour, START.minute)
    while t.time() <= END:
        out.append(t.strftime("%H:%M"))
        t += dt.timedelta(minutes=1)
    return out


MINUTES = minute_list()   # 09:00 … 13:30，共 271 分鐘


class Rec:
    """一檔股票的盤中紀錄"""

    def __init__(self, s):
        self.s = s
        self.bars = {}     # "HH:MM": [o, h, l, c, 累計量]
        self.book = {}     # "HH:MM": [買價5, 買量5, 賣價5, 賣量5]
        self.dh = self.dl = None
        self.y = self.u = self.w = None
        self.lastv = None  # 上一次看到的當日累計量
        self.lastp = None

    def feed(self, m):
        t = str(m.get("t") or "")[:5]
        if t < "09:00" or t > "13:30":
            return
        self.y = fnum(m.get("y")) or self.y
        self.u = fnum(m.get("u")) or self.u
        self.w = fnum(m.get("w")) or self.w
        z, v = fnum(m.get("z")), fnum(m.get("v"))
        dh, dl = fnum(m.get("h")), fnum(m.get("l"))
        bp, ap = split5(m.get("b")), split5(m.get("a"))
        bv, av = split5(m.get("g"), lambda x: int(num(x)) if num(x) == num(x) else None), \
            split5(m.get("f"), lambda x: int(num(x)) if num(x) == num(x) else None)
        if any(bp) or any(ap):
            self.book[t] = bp + bv + ap + av
        traded = bool(v) and (self.lastv is None or v > self.lastv)
        if v:
            self.lastv = max(self.lastv or 0, v)
        if z is None:
            # 即時報價常常不給成交價（z 是「-」）。累計量有增加就代表剛剛有成交，要記在這一分鐘，
            # 不然成交量會全部擠到下一次有成交價的那一分鐘。價格用最近撮合價 pz；沒有就用上一筆價格，
            # 並限制在當時的買一、賣一之間
            if not traded:
                return
            z = fnum(m.get("pz")) or self.lastp or fnum(m.get("o"))
            if z and not fnum(m.get("pz")):
                z = max(z, bp[0]) if bp[0] else z
                z = min(z, ap[0]) if ap[0] else z
            z = z or bp[0] or ap[0]
            if z is None:
                return
        self.lastp = z
        b = self.bars.get(t)
        if b is None:
            b = self.bars[t] = [z, z, z, z, v or 0]
        b[1], b[2], b[3] = max(b[1], z), min(b[2], z), z
        # 兩次抓取之間的新高／新低：當日最高、最低有變，就算在這一分鐘
        if dh and (self.dh is None or dh > self.dh):
            if self.dh is not None or t == "09:00":
                b[1] = max(b[1], dh)
            self.dh = dh
        if dl and (self.dl is None or dl < self.dl):
            if self.dl is not None or t == "09:00":
                b[2] = min(b[2], dl)
            self.dl = dl
        if v:
            b[4] = max(b[4], v)

    def load(self, old):
        """接續之前存過的紀錄（同一天第二次啟動時）"""
        cum = 0
        for t, o, h, l, c, vol in old.get("k", []):
            if o is None:
                continue
            cum += vol or 0
            self.bars[t] = [o, h, l, c, cum]
            self.dh = h if self.dh is None else max(self.dh, h)
            self.dl = l if self.dl is None else min(self.dl, l)
            self.lastp = c
        self.lastv = cum or None
        for t, q in zip(MINUTES, old.get("q", [])):
            if q:
                self.book[t] = q
        self.y, self.u, self.w = old.get("y"), old.get("u"), old.get("w")

    def out(self, upto):
        """補齊沒成交的分鐘（價格延續、量 0），只輸出到 upto 這一分鐘"""
        k, q, last, cum = [], [], self.y, 0
        lastq = None
        for t in MINUTES:
            if t > upto:
                break
            b = self.bars.get(t)
            if b:
                vol = max(0, round(b[4] - cum))
                cum = max(cum, b[4])
                k.append([t, round(b[0], 2), round(b[1], 2), round(b[2], 2), round(b[3], 2), vol])
                last = b[3]
            else:
                k.append([t, last, last, last, last, 0])
            lastq = self.book.get(t, lastq)
            q.append(lastq)
        d = dict(self.s, y=self.y, u=self.u, w=self.w, k=k, q=q)
        return d


def save(path, meta, recs, upto, done):
    stocks = [r.out(upto) for r in recs]
    js = dict(meta, upto=upto, done=done, saved=now().strftime("%Y-%m-%d %H:%M:%S"), stocks=stocks)
    path.write_text(json.dumps(js, ensure_ascii=False, separators=(",", ":")), "utf-8")


def quality(js):
    """一天的資料好不好：minutes＝60 檔合計有成交的分鐘數，first＝第一個有成交的分鐘，live＝有成交的股票數"""
    ss = js.get("stocks", [])
    ms = [[b[0] for b in s.get("k", []) if b[5]] for s in ss]
    return dict(minutes=sum(map(len, ms)), first=min((m[0] for m in ms if m), default=None),
                last=max((m[-1] for m in ms if m), default=None), live=sum(1 for m in ms if m), n=len(ss))


GOOD_MINUTES = 6000    # 正常一天 60 檔合計約 1 萬 4 千；低於這個數字代表錄得不完整


def good(js):
    """開盤就開始錄、錄到收盤、大部分股票都有成交，才算完整"""
    q = quality(js)
    return bool(js.get("done") and q["first"] and q["first"] <= "09:01" and q["last"] >= "13:24"
                and q["minutes"] >= GOOD_MINUTES and q["live"] >= q["n"] * 0.9 and q["n"] >= 40)


STATUS = ROOT / "reports" / "record" / "last_run.txt"


def status(text):
    """給 Claude 排程看的狀態：第一行時間，第二行狀態"""
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    STATUS.write_text(f"{now():%Y-%m-%d %H:%M:%S}\n{text}\n", "utf-8")


def update_index():
    days = []
    for p in sorted(DATA.glob("2*.json")):
        try:
            js = json.loads(p.read_text("utf-8"))
            if not quality(js)["minutes"]:
                continue      # 沒有錄到任何成交，不列出來
            days.append(dict(date=js["date"], file=p.name, done=js.get("done", False), upto=js.get("upto"),
                             n=len(js.get("stocks", []))))
        except Exception:  # noqa: BLE001
            pass
    (DATA / "index.json").write_text(json.dumps(dict(days=days), ensure_ascii=False, indent=1), "utf-8")


def push(msg):
    try:
        subprocess.run(["git", "add", "-A", "data", "reports"], cwd=ROOT, check=True)
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode == 0:
            return
        subprocess.run(["git", "commit", "-q", "-m", msg], cwd=ROOT, check=True)
        for _ in range(5):
            if subprocess.run(["git", "pull", "--rebase", "-X", "theirs", "-q"], cwd=ROOT).returncode == 0 and \
                    subprocess.run(["git", "push", "-q"], cwd=ROOT).returncode == 0:
                return
            subprocess.run(["git", "rebase", "--abort"], cwd=ROOT, capture_output=True)
            time.sleep(3)
        print("存回 GitHub 失敗", flush=True)
    except Exception as e:  # noqa: BLE001
        print("存回 GitHub 失敗：", e, flush=True)


def record(today, stocks, meta, path, test=False):
    recs = [Rec(s) for s in stocks]
    if path.exists() and not test:
        try:
            old = json.loads(path.read_text("utf-8"))
            if old.get("done"):
                print("今天已經記錄完成，不再重跑", flush=True)
                return
            by = {s["code"]: s for s in old.get("stocks", [])}
            if [s["code"] for s in old.get("stocks", [])] == [s["code"] for s in stocks]:
                for r in recs:
                    r.load(by[r.s["code"]])
                print("接續早上已存的紀錄", flush=True)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    D = today.strftime("%Y%m%d")
    sess = requests.Session()
    try:
        sess.get("https://mis.twse.com.tw/stock/index.jsp", headers=MIS_UA, timeout=10)
    except Exception:  # noqa: BLE001
        pass
    if not test:
        begin = dt.datetime.combine(today, dt.time(8, 59, 50), TZ)
        while now() < begin:
            time.sleep(min(30, max(1, (begin - now()).total_seconds())))
    stop = now() + dt.timedelta(seconds=70) if test else dt.datetime.combine(today, STOP_AT, TZ)
    last_push, n, errs, checked = time.time(), 0, 0, test
    while now() < stop:
        t0 = time.time()
        try:
            got = mis(sess, stocks)
            by = {m.get("c"): m for m in got if test or m.get("d") == D}
            if test and got:
                meta["raw"] = got[0]     # 測試時留一筆原始回覆，方便核對欄位
            for r in recs:
                if r.s["code"] in by:
                    r.feed(by[r.s["code"]])
            n += 1
        except Exception as e:  # noqa: BLE001
            errs += 1
            print(f"{now():%H:%M:%S} 抓取失敗：{e}", flush=True)
            if errs % 10 == 0:   # 連線可能壞了，重開
                sess = requests.Session()
        if n and n % 6 == 0:
            upto = min(now().strftime("%H:%M"), "13:30") if not test else "13:30"
            save(path, meta, recs, upto, False)
        if not checked and now().time() >= dt.time(9, 4):   # 開盤 4 分鐘：回報有沒有真的錄到
            checked = True
            live = sum(1 for r in recs if any(b[4] for b in r.bars.values()))
            status(f"RECORDING 已錄到 {live}/{len(recs)} 檔" if live >= len(recs) / 2 else
                   f"ERROR 開盤後只錄到 {live}/{len(recs)} 檔（抓取成功 {n} 次、失敗 {errs} 次）")
            save(path, meta, recs, min(now().strftime("%H:%M"), "13:30"), False)
            update_index()
            push(f"盤中記錄 {now():%Y-%m-%d %H:%M}")
            last_push = time.time()
        if not test and time.time() - last_push > PUSH_EVERY * 60:
            update_index()
            push(f"盤中記錄 {now():%Y-%m-%d %H:%M}")
            last_push = time.time()
        time.sleep(max(0.5, POLL - (time.time() - t0)))
    save(path, meta, recs, "13:30", not test)
    print(f"完成：抓了 {n} 次、失敗 {errs} 次", flush=True)
    if not test:
        q = quality(json.loads(path.read_text("utf-8")))
        if not q["minutes"]:
            path.unlink()     # 什麼都沒錄到：不留空檔案，收盤後由 finalize.py 補
            status("ERROR 整天沒有錄到任何成交")
        else:
            status(f"DONE 有成交 {q['minutes']} 分鐘、{q['first']}～{q['last']}")


def main():
    test, only_pick = "--test" in sys.argv, "--pick" in sys.argv
    today = now().date()
    if not test and not only_pick and not is_trading(today):
        print(f"{today} 不是交易日，結束", flush=True)
        return
    if not test and not only_pick and now().time() >= STOP_AT:
        print("已經收盤，來不及錄；不寫任何檔案（收盤後由 finalize.py 補）", flush=True)
        return
    path = DATA / ("test.json" if test else f"{today:%Y%m%d}.json")
    if path.exists() and not test:
        try:
            if json.loads(path.read_text("utf-8")).get("done"):
                print("今天已經記錄完成", flush=True)
                return
        except Exception:  # noqa: BLE001
            pass
    hist = history(today)
    if len(hist) < 11:
        raise RuntimeError(f"盤後資料只抓到 {len(hist)} 天，不夠選股")
    stocks, info = pick(hist)
    codes = [s["code"] for s in stocks]
    try:
        marks, finfo = flip_marks(hist[0][0], codes, hist)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        marks, finfo = {}, f"隔日沖資料抓取失敗：{e}"
    info["flip"] = finfo
    print("隔日沖：", finfo, {c: len(v) for c, v in marks.items()}, flush=True)
    ph = past_hours(today, codes)
    for s in stocks:
        s["flip"] = marks.get(s["code"], [])
        s["dk"] = daily_k(s["code"], hist)
        s["h60"] = ph.get(s["code"], [])
    for s in stocks:
        print(s["code"], s["name"], s["mkt"], "、".join(s["src"]), f"週轉率 {s['turn']}%", f"均量比 {s['ratio']}",
              flush=True)
    if only_pick:
        return
    meta = dict(date=today.isoformat(), picked=info, sample=False,
                note="1分K 由每 10 秒的即時報價合成；五檔為每分鐘最後一次抓到的買賣價量。")
    if not test:
        status("READY 選好 60 檔，等開盤" if now().time() < START else "READY 已開盤才啟動，馬上開始錄")
        push(f"盤中記錄準備好 {now():%Y-%m-%d %H:%M}")
    record(today, stocks, meta, path, test)
    if not test:
        update_index()


if __name__ == "__main__":
    main()
