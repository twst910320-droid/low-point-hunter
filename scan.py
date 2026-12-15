#!/usr/bin/env python3
"""低點獵手：抓 TWSE/TPEx 官方全市場日行情，算量縮不再破低指標，寫 data.json。
用法: python3 scan.py [往回抓的日曆天數，預設 100]
"""
import json, re, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta, datetime, timezone

HEADERS = {"User-Agent": "Mozilla/5.0 (low-point-hunter scan)"}

def fetch_json(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=45) as r:
        return json.loads(r.read().decode("utf-8", "replace"))

def num(s):
    if s is None: return None
    s = str(s).replace(",", "").replace("+", "").strip()
    if s in ("", "--", "---", "除權息", "除息", "除權"): return None
    try: return float(s)
    except ValueError: return None

def parse_tables(payload, code_keys, name_keys, close_keys, low_keys, high_keys, vol_keys, val_keys):
    """在 payload 的 tables 裡找含證券代號欄位的表，逐列解析。"""
    out = {}
    tables = payload.get("tables") or []
    for t in tables:
        fields = t.get("fields") or []
        def idx(keys):
            for k in keys:
                if k in fields: return fields.index(k)
            return None
        ci, ni, cli, loi, hii, vi, vai = (idx(code_keys), idx(name_keys), idx(close_keys),
                                          idx(low_keys), idx(high_keys), idx(vol_keys), idx(val_keys))
        if ci is None or cli is None: continue
        for row in t.get("data") or []:
            code = str(row[ci]).strip()
            if not re.fullmatch(r"[0-9]{4}", code) or code.startswith("0"): continue
            close = num(row[cli])
            if not close: continue
            out[code] = {
                "name": str(row[ni]).strip() if ni is not None else code,
                "close": close,
                "low": num(row[loi]) if loi is not None else close,
                "high": num(row[hii]) if hii is not None else close,
                "volume": num(row[vi]) if vi is not None else 0,
                "value": num(row[vai]) if vai is not None else 0,
            }
    return out

def twse_day(d):
    url = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d:%Y%m%d}&type=ALLBUT0999&response=json"
    return parse_tables(fetch_json(url),
        ["證券代號"], ["證券名稱"], ["收盤價"], ["最低價"], ["最高價"],
        ["成交股數"], ["成交金額"])

def tpex_day(d):
    roc = f"{d.year-1911}/{d.month:02d}/{d.day:02d}"
    url = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={roc}&type=EW&response=json"
    return parse_tables(fetch_json(url),
        ["代號"], ["名稱"], ["收盤"], ["最低"], ["最高"],
        ["成交股數"], ["成交金額(元)", "成交金額"])

def fetch_day(d):
    """抓單日上市+上櫃；TPEx 單日約需 30 秒，必須平行抓各日。"""
    day_rows = {}
    for fn in (twse_day, tpex_day):
        for attempt in (1, 2):
            try:
                day_rows.update(fn(d)); break
            except Exception as e:
                print(d, fn.__name__, "fail", attempt, e, flush=True)
                if attempt == 1: time.sleep(2)
    return d, day_rows

def main():
    days_back = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    series = {}   # code -> {name, rows:[(date, close, low, high, volume, value)]}
    today = date.today()
    dates = [today - timedelta(days=i) for i in range(days_back, -1, -1)
             if (today - timedelta(days=i)).weekday() < 5]
    results = {}
    done = 0
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = [ex.submit(fetch_day, d) for d in dates]
        for fut in as_completed(futures):
            d, day_rows = fut.result()
            results[d] = day_rows
            done += 1
            if done % 10 == 0 or done == len(dates):
                print(f"fetched {done}/{len(dates)} days", flush=True)
    got_days = 0
    for d in dates:
        day_rows = results.get(d) or {}
        if len(day_rows) < 500:  # 非交易日或資料未出
            continue
        got_days += 1
        for code, r in day_rows.items():
            s = series.setdefault(code, {"name": r["name"], "rows": []})
            s["name"] = r["name"]
            s["rows"].append([d.isoformat(), r["close"], r["low"] or r["close"],
                              r["high"] or r["close"], r["volume"] or 0, r["value"] or 0])
    print("trading days:", got_days, "stocks:", len(series))
    if got_days < 25:
        print("資料不足，不覆寫 data.json"); return 1

    stocks = []
    for code, s in series.items():
        rows = s["rows"][-60:]
        if len(rows) < 25: continue
        closes = [r[1] for r in rows]; lows = [r[2] for r in rows]
        highs = [r[3] for r in rows]; vols = [r[4] for r in rows]; vals = [r[5] for r in rows]
        last = closes[-1]; lo60 = min(lows); hi60 = max(highs)
        # 未破低天數：從最後一天往回，低點未低於 60 日低點的天數（低點日之後）
        lo_idx = max(i for i, v in enumerate(lows) if v == lo60)
        no_new_low = len(rows) - 1 - lo_idx
        v5 = sum(vols[-5:]) / min(5, len(vols))
        v20 = sum(vols[-20:]) / min(20, len(vols))
        val20 = sum(vals[-20:]) / min(20, len(vals))
        dist_low = (last / lo60 - 1) * 100 if lo60 else 999
        drawdown = (1 - last / hi60) * 100 if hi60 else 0
        vol_ratio = v5 / v20 if v20 else 9
        score = round(max(0, 40 - dist_low * 3) + min(30, drawdown) +
                      max(0, 20 - vol_ratio * 20) + min(10, no_new_low), 1)
        stocks.append({
            "code": code, "name": s["name"], "close": last, "date": rows[-1][0],
            "distLow": round(dist_low, 2), "drawdown": round(drawdown, 2),
            "volRatio": round(vol_ratio, 3), "noNewLow": no_new_low,
            "avgValue20": round(val20), "avgVolume20": round(v20), "score": score,
            "closes": [round(c, 2) for c in closes],
        })
    stocks.sort(key=lambda x: -x["score"])
    data = {"generated_at": datetime.now(timezone.utc).isoformat(),
            "trading_days": got_days, "stocks": stocks}
    with open("data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print("wrote data.json stocks:", len(stocks))
    return 0

if __name__ == "__main__":
    sys.exit(main())
