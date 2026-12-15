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

# ===== 籌碼面：三大法人買賣超（近5日）＋外資連買/連賣天數＋融資餘額增減 =====
# 資料公布時間比收盤行情晚（法人約傍晚、融資更晚），15:40 掃描時當日籌碼
# 常還沒出，所以各市場取「最近已公布」的資料並標日期，不假裝是當日。

def _code_ok(code):
    return bool(re.fullmatch(r"[0-9]{4}", code)) and not code.startswith("0")

def twse_insti(d):
    """上市三大法人買賣超日報 T86，單位股。回 {code:(外資,投信,自營商,合計)}"""
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={d:%Y%m%d}&selectType=ALLBUT0999&response=json"
    payload = fetch_json(url)
    fields = payload.get("fields") or []
    def idx(name): return fields.index(name) if name in fields else None
    fi = idx("外陸資買賣超股數(不含外資自營商)"); fd = idx("外資自營商買賣超股數")
    ti = idx("投信買賣超股數"); di = idx("自營商買賣超股數"); ai = idx("三大法人買賣超股數")
    if fi is None or ti is None or di is None: return {}
    out = {}
    for row in payload.get("data") or []:
        code = str(row[0]).strip()
        if not _code_ok(code): continue
        foreign = (num(row[fi]) or 0) + ((num(row[fd]) or 0) if fd is not None else 0)
        trust = num(row[ti]) or 0; dealer = num(row[di]) or 0
        total = (num(row[ai]) if ai is not None else None)
        out[code] = (foreign, trust, dealer, total if total is not None else foreign + trust + dealer)
    return out

def tpex_insti(d):
    """上櫃三大法人買賣明細，單位股。欄位為 7 組買/賣/超：
    外資及陸資、外資自營商、外資合計、投信、自營商自行、自營商避險、自營商合計，
    最後一欄三大法人合計（已以加總關係驗證分組）。"""
    url = f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?date={d:%Y/%m/%d}&type=Daily&sect=EW&response=json"
    payload = fetch_json(url)
    out = {}
    for t in payload.get("tables") or []:
        fields = t.get("fields") or []
        if len(fields) < 24 or fields[0] != "代號": continue
        for row in t.get("data") or []:
            if len(row) < 24: continue
            code = str(row[0]).strip()
            if not _code_ok(code): continue
            out[code] = (num(row[10]) or 0, num(row[13]) or 0,
                         num(row[22]) or 0, num(row[23]) or 0)
    return out

def twse_margin(d):
    """上市融資融券彙總 MI_MARGN，單位張。回 {code:(融資餘額,融資增減,融券餘額,融券增減)}"""
    url = f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={d:%Y%m%d}&selectType=ALL&response=json"
    payload = fetch_json(url)
    out = {}
    for t in payload.get("tables") or []:
        fields = t.get("fields") or []
        # 個股表：代號,名稱,融資買進/賣出/現金償還/前日餘額/今日餘額/限額,融券...(同序),資券互抵,註記
        if len(fields) < 16 or fields[0] != "代號" or fields[5] != "前日餘額": continue
        for row in t.get("data") or []:
            code = str(row[0]).strip()
            if not _code_ok(code): continue
            mb, mp = num(row[6]), num(row[5]); sb, sp = num(row[12]), num(row[11])
            if mb is None: continue
            out[code] = (mb, mb - (mp or mb), sb, (sb - sp) if sb is not None and sp is not None else None)
    return out

def tpex_margin(d):
    """上櫃融資融券餘額，單位張。"""
    url = f"https://www.tpex.org.tw/www/zh-tw/margin/balance?date={d:%Y/%m/%d}&response=json"
    payload = fetch_json(url)
    out = {}
    for t in payload.get("tables") or []:
        fields = t.get("fields") or []
        if "資餘額" not in fields or "前資餘額(張)" not in fields: continue
        ci = fields.index("代號"); mp = fields.index("前資餘額(張)"); mb = fields.index("資餘額")
        sp = fields.index("前券餘額(張)") if "前券餘額(張)" in fields else None
        sb = fields.index("券餘額") if "券餘額" in fields else None
        for row in t.get("data") or []:
            code = str(row[ci]).strip()
            if not _code_ok(code): continue
            bal, prev = num(row[mb]), num(row[mp])
            if bal is None: continue
            sbal = num(row[sb]) if sb is not None else None
            sprev = num(row[sp]) if sp is not None else None
            out[code] = (bal, bal - (prev if prev is not None else bal), sbal,
                         (sbal - sprev) if sbal is not None and sprev is not None else None)
    return out

def _fetch_retry(fn, d):
    for attempt in (1, 2):
        try: return d, fn(d)
        except Exception as e:
            print(d, fn.__name__, "fail", attempt, e, flush=True)
            if attempt == 1: time.sleep(2)
    return d, {}

def foreign_streak(days, code):
    """外資連買/連賣天數：從最近已公布一日往回數，連續買超（>0）或賣超（<0）的天數。
    回 (signed, more)：signed 正=連買天數、負=-連賣天數、0=最新一日持平；
    more=True 表示數到抓取範圍最舊一日還沒斷，實際天數可能更長（顯示「X天以上」）。
    某日查無此股視為中斷；最新一日查無此股回 (None, False)（前端顯示無資料）。"""
    vals = []
    for d, rows in reversed(days):
        if code not in rows: break
        vals.append(rows[code][0])
    if not vals: return None, False
    if vals[0] == 0: return 0, False
    sign = 1 if vals[0] > 0 else -1
    n = 0
    for v in vals:
        if (v > 0) == (sign > 0) and v != 0: n += 1
        else: break
    return sign * n, n == len(days)

def fetch_chip(trading_dates):
    """法人：各市場取最近已公布的 5 個交易日加總，並以近12個已公布交易日
    計算外資連買/連賣天數；融資：各市場取最近已公布一日。
    回 (insti, margin)，值皆為 dict，抓不到的股票不在 dict 裡（前端顯示無資料）。"""
    insti, margin = {}, {}
    if not trading_dates: return insti, margin
    insti_dates = trading_dates[-14:]   # 連買/連賣要看近10日以上，最新一日可能未公布，多抓備用
    margin_dates = trading_dates[-3:]
    jobs = ([(twse_insti, d) for d in insti_dates] + [(tpex_insti, d) for d in insti_dates] +
            [(twse_margin, d) for d in margin_dates] + [(tpex_margin, d) for d in margin_dates])
    results = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = {ex.submit(_fetch_retry, fn, d): (fn.__name__, d) for fn, d in jobs}
        for fut in as_completed(futures):
            name, _ = futures[fut]
            d, rows = fut.result()
            results.setdefault(name, []).append((d, rows))
    for name in ("twse_insti", "tpex_insti"):
        all_days = sorted([(d, r) for d, r in results.get(name, []) if len(r) > 200])
        days = all_days[-5:]            # 近5日加總
        streak_days = all_days[-12:]    # 外資連買/連賣往回數的範圍
        if not days:
            print(name, "no data"); continue
        print(name, "days", [str(d) for d, _ in days],
              "streak range", [str(d) for d, _ in streak_days], flush=True)
        sums = {}
        for d, rows in days:
            for code, vals in rows.items():
                s = sums.setdefault(code, [0, 0, 0, 0])
                for i in range(4): s[i] += vals[i]
        for code, s in sums.items():
            streak, streak_more = foreign_streak(streak_days, code)
            insti[code] = {"foreign5": round(s[0] / 1000), "trust5": round(s[1] / 1000),
                           "dealer5": round(s[2] / 1000), "total5": round(s[3] / 1000),
                           "foreignStreak": streak, "foreignStreakMore": streak_more,
                           "date": days[-1][0].isoformat(), "days": len(days)}
    for name in ("twse_margin", "tpex_margin"):
        days = sorted([(d, r) for d, r in results.get(name, []) if len(r) > 200])
        if not days:
            print(name, "no data"); continue
        d, rows = days[-1]
        print(name, "date", d, "rows", len(rows), flush=True)
        for code, (bal, chg, sbal, schg) in rows.items():
            margin[code] = {"balance": round(bal), "change": round(chg),
                            "shortBalance": round(sbal) if sbal is not None else None,
                            "shortChange": round(schg) if schg is not None else None,
                            "date": d.isoformat()}
    return insti, margin

# ===== 基本面：本益比/殖利率（賺錢能力）＋月營收年增 =====
# 上市 BWIBBU_d、櫃買 peratio openapi；本益比顯示「-」/「N/A」代表近四季
# EPS<=0（公司虧錢），標 epsNeg 讓前端扣分並警示價值陷阱。
# 月營收：證交所/櫃買 openapi t187ap05，取當月營收去年同月增減(%)。

def _roc_date(s):
    """1151215 -> 2026-12-15；失敗回 None"""
    s=str(s).strip()
    if len(s)==7 and s.isdigit():
        return f"{int(s[:3])+1911}-{s[3:5]}-{s[5:7]}"
    return None

def fetch_fundamentals(trading_dates):
    fund={}
    # 上市本益比：取最近已公布一日
    for d in reversed(trading_dates[-3:]):
        try:
            payload=fetch_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date={d:%Y%m%d}&selectType=ALL&response=json")
            rows=payload.get("data") or []
            if len(rows)<500: continue
            for r in rows:
                code=str(r[0]).strip()
                if not _code_ok(code): continue
                fund[code]={"pe":num(r[5]),"epsNeg":str(r[5]).strip()=="-",
                            "divYield":num(r[3]),"pb":num(r[6]),"fundDate":d.isoformat()}
            print("twse BWIBBU",d,len(rows),flush=True); break
        except Exception as e:
            print("twse BWIBBU fail",d,e,flush=True)
    # 櫃買本益比（openapi 只給最新一日）
    try:
        rows=fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis")
        for r in rows:
            code=str(r.get("SecuritiesCompanyCode","")).strip()
            if not _code_ok(code): continue
            v=str(r.get("PriceEarningRatio","")).strip()
            fund[code]={"pe":num(v),"epsNeg":v=="N/A","divYield":num(r.get("YieldRatio")),
                        "pb":num(r.get("PriceBookRatio")),"fundDate":_roc_date(r.get("Date"))}
        print("tpex peratio",len(rows),flush=True)
    except Exception as e:
        print("tpex peratio fail",e,flush=True)
    # 月營收年增（上市+上櫃 openapi）
    for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
                "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"):
        try:
            rows=fetch_json(url)
            for r in rows:
                code=str(r.get("公司代號","")).strip()
                if not _code_ok(code): continue
                ym=str(r.get("資料年月","")).strip()  # 例 11511 = 2026-11
                rev_month=f"{int(ym[:3])+1911}-{ym[3:5]}" if len(ym)==5 and ym.isdigit() else None
                f=fund.setdefault(code,{})
                f["revYoY"]=num(r.get("營業收入-去年同月增減(%)"))
                f["revCumYoY"]=num(r.get("累計營業收入-前期比較增減(%)"))
                f["revMonth"]=rev_month
            print("revenue",url.rsplit("/",1)[-1],len(rows),flush=True)
        except Exception as e:
            print("revenue fail",url,e,flush=True)
    return fund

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
    trading_dates = []
    for d in dates:
        day_rows = results.get(d) or {}
        if len(day_rows) < 500:  # 非交易日或資料未出
            continue
        got_days += 1
        trading_dates.append(d)
        for code, r in day_rows.items():
            s = series.setdefault(code, {"name": r["name"], "rows": []})
            s["name"] = r["name"]
            s["rows"].append([d.isoformat(), r["close"], r["low"] or r["close"],
                              r["high"] or r["close"], r["volume"] or 0, r["value"] or 0])
    print("trading days:", got_days, "stocks:", len(series))
    if got_days < 25:
        print("資料不足，不覆寫 data.json"); return 1
    insti, margin = fetch_chip(trading_dates)
    print("chip insti:", len(insti), "margin:", len(margin), flush=True)
    fund = fetch_fundamentals(trading_dates)
    print("fundamentals:", len(fund), flush=True)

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
        # 轉強訊號用：近10日小高點 = 今天之前 10 個交易日的最高價（不含今天）
        high10_prev = max(highs[-11:-1]) if len(highs) >= 11 else None
        # 綜合分數改由前端依「賺錢機率原則」統一計算（基本面＋籌碼＋量價＋流動性，
        # 卡片顯示加分扣分由來）；score 欄位保留舊公式值僅供舊版相容，畫面不使用。
        score = round(max(0, 40 - dist_low * 3) + min(30, drawdown) +
                      max(0, 20 - vol_ratio * 20) + min(10, no_new_low), 1)
        chip = insti.get(code) or {}
        marg = margin.get(code) or {}
        fu = fund.get(code) or {}
        stocks.append({
            "code": code, "name": s["name"], "close": last, "date": rows[-1][0],
            "distLow": round(dist_low, 2), "drawdown": round(drawdown, 2),
            "volRatio": round(vol_ratio, 3), "noNewLow": no_new_low,
            "avgValue20": round(val20), "avgVolume20": round(v20), "score": score,
            # 轉強訊號：5日均量（股）＋近10日小高點；前端判定
            # 量比 1.0–2.0（溫和放大、不過熱）且收盤站上小高點
            "avgVolume5": round(v5),
            "high10Prev": round(high10_prev, 2) if high10_prev else None,
            "closes": [round(c, 2) for c in closes],
            # 籌碼面：法人近5日買賣超（張）、外資連買/連賣（正=連買天數、負=-連賣天數）、
            # 融資餘額/增減（張）；無資料為 None
            "instiForeign5": chip.get("foreign5"), "instiTrust5": chip.get("trust5"),
            "foreignStreak": chip.get("foreignStreak"),
            "foreignStreakMore": chip.get("foreignStreakMore"),
            "instiDealer5": chip.get("dealer5"), "instiTotal5": chip.get("total5"),
            "chipDate": chip.get("date"), "chipDays": chip.get("days"),
            "marginBalance": marg.get("balance"), "marginChange": marg.get("change"),
            "shortBalance": marg.get("shortBalance"), "shortChange": marg.get("shortChange"),
            "marginDate": marg.get("date"),
            # 基本面：本益比（epsNeg=True 代表近四季虧錢、本益比無法計算）、
            # 殖利率、股價淨值比、月營收年增(%)/累計年增(%)；無資料為 None
            "pe": fu.get("pe"), "epsNeg": fu.get("epsNeg"),
            "divYield": fu.get("divYield"), "pb": fu.get("pb"),
            "revYoY": round(fu["revYoY"],1) if fu.get("revYoY") is not None else None,
            "revCumYoY": round(fu["revCumYoY"],1) if fu.get("revCumYoY") is not None else None,
            "revMonth": fu.get("revMonth"), "fundDate": fu.get("fundDate"),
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
