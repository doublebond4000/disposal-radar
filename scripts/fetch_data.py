# -*- coding: utf-8 -*-
"""
注意處置雷達 — 資料抓取與計算

資料來源（皆為官方公開資料）：
  證交所  注意股  https://www.twse.com.tw/rwd/zh/announcement/notice
          處置股  https://www.twse.com.tw/rwd/zh/announcement/punish
          交易日  https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK
          收盤價  https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX
  櫃買中心 注意股 https://www.tpex.org.tw/www/zh-tw/bulletin/attention
          處置股  https://www.tpex.org.tw/www/zh-tw/bulletin/disposal
          收盤價  https://www.tpex.org.tw/www/zh-tw/afterTrading/otc

處置條件（第 1~8 款計入，第 9~14 款不計入）：
  條件1 連續 3 個營業日達第一款
  條件2 連續 5 個營業日達第 1~8 款
  條件3 最近 10 個營業日內有 6 日達第 1~8 款
  條件4 最近 30 個營業日內有 12 日達第 1~8 款
最近一次處置「公布日」當天及之前的注意紀錄，不計入下一次處置條件。

只用標準函式庫，GitHub Actions 不需安裝套件。
輸出：data/risk.json
"""
import json
import re
from datetime import datetime, timedelta

from common import (ROOT, TPE, clean_text, get_json, is_stock_code, log, num,
                    parse_clauses, parse_period, roc_to_date)

OUT = ROOT / "data" / "risk.json"

NOTICE_WINDOW = 30   # 條件4 的視窗
RECORD_DAYS = 60     # 處置紀錄顯示天數（營業日）

# ---------------------------------------------------------------- 交易日曆
def trading_days(now, months=6):
    """本月往前 months 個月的交易日（6 個月約 120 天，足夠注意預測的 90 日視窗）。
    過去月份快取在 cache/fmtqik/，當月每次重抓。"""
    days = set()
    y, m = now.year, now.month
    for i in range(months):
        p = ROOT / "cache" / "fmtqik" / f"{y}{m:02d}.json"
        if i > 0 and p.exists():
            d = json.loads(p.read_text("utf-8"))
        else:
            url = f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={y}{m:02d}01&response=json"
            d = get_json(url)
            if i > 0 and d.get("data"):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
        for row in d.get("data") or []:
            days.add(roc_to_date(row[0]))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return sorted(days)


# ---------------------------------------------------------------- 注意股
def fetch_notices(start, end):
    out = []
    # 證交所
    url = ("https://www.twse.com.tw/rwd/zh/announcement/notice?querytype=1&stockNo=&selectType="
           f"&startDate={start:%Y%m%d}&endDate={end:%Y%m%d}&sortKind=STKNO&response=json")
    d = get_json(url)
    for r in d.get("data") or []:
        code = str(r[1]).strip()
        if not is_stock_code(code):
            continue
        out.append({"market": "TWSE", "code": code, "name": str(r[2]).strip(),
                    "date": roc_to_date(r[5]), "text": clean_text(r[4])})
    log(f"  證交所注意 {len(out)} 筆")
    # 櫃買中心
    n0 = len(out)
    url = ("https://www.tpex.org.tw/www/zh-tw/bulletin/attention"
           f"?startDate={start:%Y/%m/%d}&endDate={end:%Y/%m/%d}&response=json")
    d = get_json(url)
    for t in d.get("tables") or []:
        for r in t.get("data") or []:
            code = str(r[1]).strip()
            if not is_stock_code(code):
                continue
            out.append({"market": "TPEx", "code": code, "name": str(r[2]).strip(),
                        "date": roc_to_date(r[5]), "text": clean_text(r[4])})
    log(f"  櫃買注意 {len(out) - n0} 筆")
    for n in out:
        n["clauses"] = parse_clauses(n["text"])
    return out


# ---------------------------------------------------------------- 處置股
def fetch_dispositions(start, end):
    out = []
    url = (f"https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={start:%Y%m%d}"
           f"&endDate={end:%Y%m%d}&queryType=3&stockNo=&response=json")
    d = get_json(url)
    for r in d.get("data") or []:
        code = str(r[2]).strip()
        if not is_stock_code(code):
            continue
        s, e = parse_period(str(r[6]))
        if not s:
            continue
        out.append({"market": "TWSE", "code": code, "name": str(r[3]).strip(),
                    "announce": roc_to_date(r[1]), "start": s, "end": e,
                    "reason": clean_text(r[5]), "type": clean_text(r[7]),
                    "detail": clean_text(r[8])})
    n0 = len(out)
    log(f"  證交所處置 {n0} 筆")
    url = ("https://www.tpex.org.tw/www/zh-tw/bulletin/disposal"
           f"?startDate={start:%Y/%m/%d}&endDate={end:%Y/%m/%d}&response=json")
    d = get_json(url)
    for t in d.get("tables") or []:
        for r in t.get("data") or []:
            code = str(r[2]).strip()
            if not is_stock_code(code):
                continue
            s, e = parse_period(str(r[5]))
            if not s:
                continue
            name = re.sub(r"\(.*$", "", str(r[3])).strip()
            out.append({"market": "TPEx", "code": code, "name": name,
                        "announce": roc_to_date(r[1]), "start": s, "end": e,
                        "reason": clean_text(r[6]), "type": clean_text(r[7]),
                        "detail": clean_text(r[8])})
    log(f"  櫃買處置 {len(out) - n0} 筆")
    return out


# ---------------------------------------------------------------- 行情
def fetch_quotes(data_date):
    q = {}
    try:
        d = get_json("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
                     f"?date={data_date:%Y%m%d}&type=ALLBUT0999&response=json")
        for t in d.get("tables") or []:
            f = t.get("fields") or []
            if "證券代號" in f and "收盤價" in f:
                for r in t["data"]:
                    close = num(r[8])
                    diff = num(r[10])
                    sign = -1 if "-" in str(r[9]) else 1
                    chg = None if diff is None else sign * diff
                    q[r[0].strip()] = {"price": close, "change": chg, "name": str(r[1]).strip(), "market": "TWSE",
                                       "volume": round((num(r[2]) or 0) / 1000)}
    except Exception as e:  # noqa: BLE001
        log(f"  證交所行情失敗：{e}")
    try:
        d = get_json("https://www.tpex.org.tw/www/zh-tw/afterTrading/otc"
                     f"?date={data_date:%Y/%m/%d}&type=EW&response=json")
        for t in d.get("tables") or []:
            for r in t.get("data") or []:
                # 代號, 名稱, 收盤, 漲跌, 開盤, 最高, 最低, 成交股數, ...
                q[str(r[0]).strip()] = {"price": num(r[2]), "change": num(r[3]), "name": str(r[1]).strip(), "market": "TPEx",
                                        "volume": round((num(r[7]) or 0) / 1000)}
    except Exception as e:  # noqa: BLE001
        log(f"  櫃買行情失敗：{e}")
    for v in q.values():
        p, c = v["price"], v["change"]
        v["changePct"] = round(c / (p - c) * 100, 2) if p and c is not None and p - c else None
    return q


# ---------------------------------------------------------------- 核心計算
def analyse(code, notices, disps, tdays, data_date):
    """回傳單一股票的處置條件分析。tdays 為截至 data_date 的交易日（舊→新）。"""
    win30 = tdays[-NOTICE_WINDOW:]
    win30_start = win30[0]
    last_disp = max((d for d in disps if d["announce"] <= data_date),
                    key=lambda d: d["announce"], default=None)
    reset_date = last_disp["announce"] if last_disp else None

    by_day = {}
    for n in notices:
        by_day.setdefault(n["date"], []).append(n)

    def counted(day):
        """該日是否有『計入』的注意（第1~8款，且在最近一次處置公布日之後）"""
        if reset_date and day <= reset_date:
            return False, False
        cls = set()
        for n in by_day.get(day, []):
            cls.update(n["clauses"])
        return bool(cls & set(range(1, 9))), (1 in cls)

    flags = [counted(d) for d in win30]
    any18 = [f[0] for f in flags]
    c1flag = [f[1] for f in flags]

    def trailing(arr):
        k = 0
        for v in reversed(arr):
            if not v:
                break
            k += 1
        return k

    # 顯示的是「帶進下一個交易日的進度」：下一交易日判定時，10 日視窗＝最近 9 天＋明天，
    # 30 日視窗＝最近 29 天＋明天。所以 c3/c4 只數最近 9/29 天（與處置大師的數字一致）。
    c1 = trailing(c1flag)
    c2 = trailing(any18)
    c3 = sum(any18[-9:])
    c4 = sum(any18[-29:])

    # 最快幾個營業日後可能處置：假設之後每天都被公布注意，模擬視窗滑動
    fastest = None
    for d in range(1, 13):
        hit = (c1 + d >= 3 or c2 + d >= 5
               or d + (sum(any18[-(10 - d):]) if d < 10 else 0) >= 6
               or d + sum(any18[-(30 - d):]) >= 12)
        if hit:
            fastest = d
            break

    # 下一交易日的 30 日視窗起點（最近 29 天）
    carry_start = tdays[-(NOTICE_WINDOW - 1)]
    # 首次／再次：下一交易日回看 30 個營業日內是否曾公布處置
    recent_disp = any(d["announce"] >= carry_start for d in disps if d["announce"] <= data_date)
    # 計算基數期間曾因第十三款（當沖）公布注意 -> 處置期間 7 日
    has13 = any(13 in n["clauses"] for n in notices
                if n["date"] >= carry_start and (not reset_date or n["date"] > reset_date))

    # 處置中 / 即將處置
    active = None
    for d in sorted(disps, key=lambda x: x["start"], reverse=True):
        if d["end"] > data_date:
            active = d
            break

    note_list = []
    for n in sorted(notices, key=lambda x: x["date"], reverse=True):
        if n["date"] < win30_start:
            continue
        if reset_date and n["date"] <= reset_date:
            st = "reset"       # 最近一次處置公布日（含）以前，不計入下次
        elif not set(n["clauses"]) & set(range(1, 9)):
            st = "clause"      # 只有第 9~14 款，不計入處置
        elif n["date"] < carry_start:
            st = "expired"     # 明天起滑出 30 日視窗
        else:
            st = "counted"
        note_list.append({"date": n["date"].isoformat(), "clauses": n["clauses"],
                          "text": n["text"], "status": st})

    return {
        "c1": c1, "c2": c2, "c3": c3, "c4": c4,
        "fastest": fastest,
        "nextType": "再次" if recent_disp else "首次",
        "nextPeriod": 7 if has13 else 5,
        "resetDate": reset_date.isoformat() if reset_date else None,
        "active": None if not active else {
            "start": active["start"].isoformat(), "end": active["end"].isoformat(),
            "type": active["type"], "reason": active["reason"],
            "upcoming": active["start"] > data_date,
        },
        "notices": note_list,
        "days30": [int(a) + int(b) for a, b in zip(any18, c1flag)],  # 0無 1第1~8款 2含第一款
    }


def main():
    now = datetime.now(TPE)
    log(f"執行時間 {now:%Y-%m-%d %H:%M} (台北)")
    tdays_all = trading_days(now.date())
    today = now.date()
    past = [d for d in tdays_all if d <= today]
    data_date = past[-1]
    n_start = past[-(NOTICE_WINDOW + 15)]
    notices = fetch_notices(n_start, data_date)
    # 當日公告尚未齊全時（兩個市場都還沒出現今天的注意股，且未過晚間），用前一個交易日
    if data_date == today and now.hour + now.minute / 60 < 19:
        mk = {n["market"] for n in notices if n["date"] == today}
        if mk != {"TWSE", "TPEx"}:
            log(f"  今日公告尚未齊全（已出現：{mk or '無'}），改用前一交易日")
            data_date = past[-2]
            notices = [n for n in notices if n["date"] <= data_date]
    tdays = [d for d in tdays_all if d <= data_date]
    log(f"資料日 {data_date}，可用交易日 {len(tdays)} 天")

    d_start = tdays[-RECORD_DAYS]
    disps = fetch_dispositions(d_start - timedelta(days=10), data_date + timedelta(days=1))
    quotes = fetch_quotes(data_date)

    win30_start = tdays[-NOTICE_WINDOW]
    codes = {}
    for n in notices:
        if n["date"] >= win30_start and n["date"] <= data_date:
            codes.setdefault(n["code"], (n["market"], n["name"]))
    for d in disps:
        if d["end"] > data_date:
            codes.setdefault(d["code"], (d["market"], d["name"]))

    stocks = []
    for code, (market, name) in codes.items():
        ns = [n for n in notices if n["code"] == code and n["date"] <= data_date]
        ds = [d for d in disps if d["code"] == code]
        a = analyse(code, ns, ds, tdays, data_date)
        q = quotes.get(code, {})
        a.update({
            "code": code, "name": name, "market": market,
            "price": q.get("price"), "change": q.get("change"),
            "changePct": q.get("changePct"), "volume": q.get("volume"),
            "dispositions": [{
                "announce": d["announce"].isoformat(), "start": d["start"].isoformat(),
                "end": d["end"].isoformat(), "type": d["type"], "reason": d["reason"],
            } for d in sorted(ds, key=lambda x: x["announce"], reverse=True)
                if d["announce"] >= d_start],
        })
        stocks.append(a)

    stocks.sort(key=lambda s: (s["active"] is None, s["fastest"] or 99, -s["c3"], -s["c4"], s["code"]))

    # 下個交易日注意預測（第 1~14 款觸發價／量）；失敗不影響主資料
    try:
        import predict
        preds = predict.predict_all(stocks, notices, tdays, today=today)
        for s in stocks:
            s["predict"] = preds.get(s["code"])
        log(f"  注意預測 {len(preds)} 檔")
    except Exception as e:  # noqa: BLE001
        log(f"  注意預測失敗：{e}")

    out = {
        "updated": now.isoformat(timespec="minutes"),
        "dataDate": data_date.isoformat(),
        "tradingDays": [d.isoformat() for d in tdays[-RECORD_DAYS:]],
        "stocks": stocks,
        # 全市場股票清單（自選股搜尋與「無注意紀錄」股票的價格）：[代號, 名稱, 0=上市/1=上櫃, 收盤, 漲跌%]
        "all": [[c, v.get("name", ""), 0 if v.get("market") == "TWSE" else 1, v.get("price"), v.get("changePct")]
                for c, v in sorted(quotes.items()) if is_stock_code(c) and v.get("name")],
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"完成：{len(stocks)} 檔（處置中 {sum(1 for s in stocks if s['active'])}）→ {OUT}")


if __name__ == "__main__":
    main()
