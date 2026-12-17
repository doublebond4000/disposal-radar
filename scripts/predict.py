# -*- coding: utf-8 -*-
"""
下個交易日注意預測：第 1~14 款的觸發價／觸發量

依據：
  證交所「公布或通知注意交易資訊暨處置作業要點第四條異常標準之詳細數據及除外情形」(115.08.03；115.12.17 修正第 2 條第 1 項)
  櫃買中心同名規定（115.12.17 證櫃視字第11512066551號，修正條文對照表列出新舊門檻全文）
  兩者新制都自 115.12.18 起實施；判定日 < 12/18 用 PARAMS（舊制），≥ 12/18 用 PARAMS_NEW（上櫃與上市門檻一致）

做法：
  1. 抓近 ~95 個交易日的全市場行情、融資券、當沖、借券、本益比，快取在 cache/（不進 git）
  2. 對每檔風險股，把明天的收盤價從跌停到漲停逐檔（tick）代入各款條件 → 觸發價區間
  3. 有成交量條件的款次，用二分搜尋求最低觸發量
  4. 第 7、12、13 款只看「今天」的資料（作業要點寫「當日之前一個營業日」），今晚就能確定
  5. 全市場／同類股平均值用今天的值近似明天

單獨執行：python scripts/predict.py --backtest 15   用過去 15 個交易日的實際公告驗證各款
          加 --live-avg：平均值改用「前一晚所知」的近似（模擬實際預測時的資訊）
"""
import json
import math
import re
import sys
from datetime import date

from common import ROOT, get_json, log, num

CACHE = ROOT / "cache"
FLAT_TOMORROW = True   # False＝舊做法（沿用今天的 6 日視窗），僅供回測比較
COMMON_RE = re.compile(r"^[1-9]\d{3}$")          # 普通股（含 TDR 91xx）
KEEP_RE = re.compile(r"^(?:[1-9]\d{3}[A-Z]?|00\d{2,4}[A-Z]?)$")

NEW_RULE_DATE = date(2026, 12, 18)   # 新制第一個判定日
LAST_OLD_DAY = date(2026, 12, 17)    # 舊制最後一個交易日（資料日到這天時，「明天」就適用新制）

# 舊制（115/12/17 以前）。c1diff＝第一款與全體、同類股的差幅；diff＝第 3~7 款的差幅
PARAMS = {
    "TWSE": dict(
        c1=0.32, c1alt=0.25, gap1=50, c1diff=0.20, diff=0.20, px=0.25, minpx=5, pe_sec=60,
        c2=[(30, 1.00, 0.85), (60, 1.30, 1.10), (90, 1.60, 1.35)], c2x=0.25,
        c3k=5, c3d=4, c3_turn=0.001, c3_vol=500,
        c4t=0.10, c4d=0.05,
        c5r=0.25, c5v=500,
        c6pe=60, c6pb=6, c6t=0.05, c6v=3000, c6ind=4,
        c7cr=0.20, c7mu=0.25, c7su=0.15, c7x=4,
        c9k=5, c9d=4, c9_turn=0.001, c9_vol=500, c9_val=3e7,
        c10cum=0.50, c10cd=0.40, c10t=0.10, c10td=0.05, c10_val=5e8,
        c12r=0.12, c12x=5, c12_turn=0.003, c12_vol=500, c12_sbl=100,
        c13r=0.60, c13_turn=0.05, c13_val=5e8, c13_dt=5000,
        pe_none_neg=True,   # 本益比顯示「-」＝虧損，類股規定不適用
        estimated=[],
    ),
    "TPEx": dict(
        c1=0.30, c1alt=0.23, gap1=40, c1diff=0.20, diff=0.20, px=0.27, minpx=5, pe_sec=65,
        c2=[(30, 1.00, 0.85), (60, 1.30, 1.10), (90, 1.60, 1.35)], c2x=0.27,
        c3k=5, c3d=4, c3_turn=0.01, c3_vol=300,
        c4t=0.05, c4d=0.03,
        c5r=0.25, c5v=500,
        c6pe=65, c6pb=4, c6t=0.05, c6v=2000, c6ind=2,
        c7cr=0.20, c7mu=0.20, c7su=0.10, c7x=4,
        c9k=5, c9d=4, c9_turn=0.01, c9_vol=300, c9_val=2e7,
        c10cum=0.80, c10cd=0.40, c10t=0.05, c10td=0.03, c10_val=2e8,
        c12r=0.09, c12x=4, c12_turn=0.003, c12_vol=500, c12_sbl=100,
        c13r=0.60, c13_turn=0.05, c13_val=2e8, c13_dt=2000,
        pe_none_neg=True,   # 視為負值：召回 95%／精確 88%；不視為負值：92%／91%，預警取召回高者
        estimated=[2, 10],
    ),
}
# 新制（115/12/18 起）：第一款 35%、差幅 30%，刪除「25%＋價差 50 元」（上櫃 23%＋40 元）；
# 上市其餘款次不變，上櫃全部改為與上市相同
_NEW = {**PARAMS["TWSE"], "c1": 0.35, "c1diff": 0.30, "c1alt": None, "gap1": None}
PARAMS_NEW = {"TWSE": _NEW, "TPEx": dict(_NEW)}


def params_for(name, days, t):
    """判定日 days[t] 適用的門檻；t==len(days) 代表下一個交易日"""
    new = days[t] >= NEW_RULE_DATE if t < len(days) else days[-1] >= LAST_OLD_DAY
    return (PARAMS_NEW if new else PARAMS)[name]

CLAUSE_NAMES = {
    1: "累積漲跌幅異常", 2: "中長期漲跌幅異常", 3: "漲跌異常＋成交量放大", 4: "漲跌異常＋週轉率過高",
    5: "漲跌異常＋券商成交集中", 6: "本益比/股淨比異常＋週轉率", 7: "漲跌異常＋券資比放大",
    8: "存託憑證溢折價異常", 9: "成交量明顯放大", 10: "累積週轉率過高", 11: "收盤價價差異常",
    12: "借券賣出占比過高", 13: "當日沖銷占比過高", 14: "其他會報決議",
}


# ================================================================ 資料抓取（逐日快取）
def _keep(c):
    return bool(KEEP_RE.match(c))


def f_twq(d):
    j = get_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d:%Y%m%d}&type=ALLBUT0999&response=json")
    out = {}
    for t in j.get("tables") or []:
        f = t.get("fields") or []
        if "證券代號" in f and "收盤價" in f:
            for r in t["data"]:
                c = r[0].strip()
                if _keep(c):
                    out[c] = [num(r[8]), num(r[2]) or 0, num(r[4]) or 0]
    return out


def f_tpq(d):
    j = get_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={d:%Y/%m/%d}&type=EW&response=json")
    out = {}
    for t in j.get("tables") or []:
        for r in t.get("data") or []:
            c = str(r[0]).strip()
            if _keep(c):
                out[c] = [num(r[2]), num(r[8]) or 0, num(r[9]) or 0, num(r[15]), num(r[16])]
    return out


def f_twm(d):
    j = get_json(f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={d:%Y%m%d}&selectType=ALL&response=json")
    for t in j.get("tables") or []:
        if len(t.get("fields") or []) >= 14 and t.get("data"):
            return {r[0].strip(): [num(r[6]), num(r[7]), num(r[12]), num(r[13])]
                    for r in t["data"] if _keep(r[0].strip())}
    return {}


def f_tpm(d):
    j = get_json(f"https://www.tpex.org.tw/www/zh-tw/margin/balance?date={d:%Y/%m/%d}&response=json")
    for t in j.get("tables") or []:
        if t.get("data"):
            return {str(r[0]).strip(): [num(r[6]), num(r[9]), num(r[14]), num(r[17])]
                    for r in t["data"] if _keep(str(r[0]).strip())}
    return {}


def _dt_table(j):
    for t in j.get("tables") or []:
        f = t.get("fields") or []
        if "當日沖銷交易成交股數" in f and t.get("data"):
            i = f.index("當日沖銷交易成交股數")
            return {str(r[0]).strip(): num(r[i]) or 0 for r in t["data"] if _keep(str(r[0]).strip())}
    return {}


def f_twd(d):
    return _dt_table(get_json(f"https://www.twse.com.tw/rwd/zh/dayTrading/TWTB4U?date={d:%Y%m%d}&selectType=All&response=json"))


def f_tpd(d):
    return _dt_table(get_json(f"https://www.tpex.org.tw/www/zh-tw/intraday/stat?date={d:%Y/%m/%d}&type=Daily&response=json"))


def f_tws(d):
    j = get_json(f"https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date={d:%Y%m%d}&response=json")
    return {r[0].strip(): num(r[9]) or 0 for r in j.get("data") or [] if _keep(r[0].strip())}


def f_tps(d):
    j = get_json(f"https://www.tpex.org.tw/www/zh-tw/margin/sbl?date={d:%Y/%m/%d}&response=json")
    for t in j.get("tables") or []:
        if t.get("data"):
            return {str(r[0]).strip(): num(r[9]) or 0 for r in t["data"] if _keep(str(r[0]).strip())}
    return {}


def f_twpe(d):
    j = get_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date={d:%Y%m%d}&selectType=ALL&response=json")
    return {r[0].strip(): [num(r[5]), num(r[6])] for r in j.get("data") or [] if _keep(r[0].strip())}


def f_tppe(d):
    j = get_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate?date={d:%Y/%m/%d}&response=json")
    for t in j.get("tables") or []:
        if t.get("data"):
            return {str(r[0]).strip(): [num(r[2]), num(r[6])] for r in t["data"] if _keep(str(r[0]).strip())}
    return {}


FETCH = {"twq": f_twq, "tpq": f_tpq, "twm": f_twm, "tpm": f_tpm, "twd": f_twd, "tpd": f_tpd,
         "tws": f_tws, "tps": f_tps, "twpe": f_twpe, "tppe": f_tppe}


def cached(src, d):
    p = CACHE / src / f"{d:%Y%m%d}.json"
    if p.exists():
        return json.loads(p.read_text("utf-8"))
    try:
        data = FETCH[src](d)
    except Exception as e:  # noqa: BLE001
        log(f"  [{src} {d}] 抓取失敗：{e}")
        return None
    if data:  # 空資料（尚未公布）不快取，下次再抓
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, separators=(",", ":")), "utf-8")
        return data
    return None


def load_info(today):
    p = CACHE / "info" / f"{today:%Y%m%d}.json"
    if p.exists():
        return json.loads(p.read_text("utf-8"))
    out = {}
    try:
        for r in get_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"):
            out[r["公司代號"].strip()] = [r.get("產業別", "").strip(), num(r.get("已發行普通股數或TDR原股發行股數"))]
    except Exception as e:  # noqa: BLE001
        log(f"  上市基本資料失敗：{e}")
    try:
        for r in get_json("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"):
            out[r["SecuritiesCompanyCode"].strip()] = [r.get("SecuritiesIndustryCode", "").strip(), None]
    except Exception as e:  # noqa: BLE001
        log(f"  上櫃基本資料失敗：{e}")
    if out:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), "utf-8")
    return out


def load_twse_exright(start, end):
    """證交所除權息：{code: [(date, factor)]}"""
    p = CACHE / "twexr" / f"{start:%Y%m%d}_{end:%Y%m%d}.json"
    if p.exists():
        raw = json.loads(p.read_text("utf-8"))
    else:
        try:
            j = get_json(f"https://www.twse.com.tw/rwd/zh/exRight/TWT49U?startDate={start:%Y%m%d}&endDate={end:%Y%m%d}&response=json")
        except Exception as e:  # noqa: BLE001
            log(f"  除權息資料失敗：{e}")
            return {}
        raw = []
        for r in j.get("data") or []:
            m = re.findall(r"\d+", r[0])
            if len(m) == 3:
                raw.append([f"{int(m[0]) + 1911}-{int(m[1]):02d}-{int(m[2]):02d}", r[1].strip(), num(r[3]), num(r[4])])
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(raw), "utf-8")
    out = {}
    for ds, c, prev, ref in raw:
        if prev and ref:
            out.setdefault(c, []).append((date.fromisoformat(ds), ref / prev))
    return out


# ================================================================ 市場資料結構
def trunc_pct(x):
    """每日漲跌幅取到百分比小數 2 位、無條件捨去（向 0）。
    官方累積漲跌幅＝這些截位後的每日漲跌幅加總（2026-09~12 共 500+ 筆注意公告比對，除權息減資日外全數吻合；
    未截位加總只吻合不到一成，邊界價會差一檔，例 6245 立端 12/9 第一款 107 vs 107.5）"""
    v = math.trunc(x * 10000 + (1e-7 if x > 0 else -1e-7))
    return v / 10000


def tick(p, etf=False):
    if etf:
        return 0.01 if p < 50 else 0.05
    return 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1.0 if p < 1000 else 5.0


def price_ticks(lo, hi, etf=False):
    out, p = [], round(lo, 2)
    while p <= hi + 1e-9:
        out.append(p)
        p = round(p + tick(p, etf), 2)
    return out


def limit_prices(ref, etf=False):
    up_raw, dn_raw = ref * 1.1, ref * 0.9
    t = tick(up_raw, etf)
    up = math.floor(up_raw / t + 1e-9) * t
    t = tick(dn_raw, etf)
    dn = math.ceil(dn_raw / t - 1e-9) * t
    return round(dn, 2), round(up, 2)


class Market:
    def __init__(self, name, days, quotes, info, exr, side):
        """days: 交易日（舊→新，最後一天＝T）；quotes: 每日行情 dict；side: 其他逐日資料 {src: [dict per day]}"""
        self.name, self.days, self.n = name, days, len(days)
        self.idx = {d: i for i, d in enumerate(days)}
        n = self.n
        codes = set()
        for q in quotes:
            codes.update((q or {}).keys())
        self.raw, self.cl, self.vol, self.val, self.cf, self.sh, self.ind = {}, {}, {}, {}, {}, {}, {}
        self.next_ref = {}
        for c in codes:
            raw = [((q or {}).get(c) or [None])[0] for q in quotes]
            vol = [(((q or {}).get(c) or [None, 0])[1]) or 0 for q in quotes]
            val = [(((q or {}).get(c) or [None, 0, 0])[2]) or 0 for q in quotes]
            filled, last = [], None
            for x in raw:
                last = x if x else last
                filled.append(last)
            fac = [1.0] * (n + 1)
            if name == "TWSE":
                for d, f in exr.get(c, []):
                    if d in self.idx:
                        fac[self.idx[d]] *= f
            else:
                for i, q in enumerate(quotes):
                    r = (q or {}).get(c)
                    if r and r[0] and len(r) > 4 and r[4] and abs(r[4] - r[0]) > 1e-6:
                        fac[i + 1] *= r[4] / r[0]
                    if i == n - 1 and r and len(r) > 4 and r[4]:
                        self.next_ref[c] = r[4]
            cf, acc = [], 1.0
            for f in fac:
                acc *= f
                cf.append(acc)
            self.raw[c], self.cl[c], self.vol[c], self.val[c], self.cf[c] = raw, filled, vol, val, cf
            inf = info.get(c) or [None, None]
            self.ind[c] = inf[0] or None
            sh = inf[1]
            if not sh:
                for q in reversed(quotes):
                    r = (q or {}).get(c)
                    if r and len(r) > 3 and r[3]:
                        sh = r[3]
                        break
            self.sh[c] = sh
        self.side = side  # {"m": [...], "dt": [...], "sbl": [...], "pe": [...]}
        self._avg = {}
        self.live_avg = False   # 回測時設 True：每一天都用「前一天收盤後所知」的近似平均（模擬實際預測情境）

    # ---- 基本取值
    def px(self, c, i, t):
        """第 i 天收盤（已依除權息還原到第 t 天的基準）"""
        if i < 0:
            return None
        p = self.cl[c][i]
        if p is None:
            return None
        return p * self.cf[c][t] / self.cf[c][i]

    def side_at(self, key, c, i):
        if i < 0 or i >= self.n:
            return None
        d = self.side.get(key, [None] * self.n)[i]
        return None if d is None else d.get(c)

    def has_side(self, key, i):
        return 0 <= i < self.n and self.side.get(key, [None] * self.n)[i] is not None

    # ---- 各項指標（t 為判定日；P、V 為該日收盤價與成交股數）
    def traded_before(self, c, t, k):
        """第 t 天之前、該股有成交的最近 k 天（舊→新）"""
        out, raw = [], self.raw[c]
        i = min(t, self.n) - 1
        while i >= 0 and len(out) < k and t - i <= 40:
            if raw[i] is not None:
                out.append(i)
            i -= 1
        return out[::-1]

    def metrics(self, c, t, P, V):
        m = {}
        # 累積收盤價漲跌百分比＝最近 6 個有成交營業日（含當日）每日漲跌幅（各自截位到 0.01%）「加總」，
        # 不是頭尾收盤價相比（已用公告數字驗證，如 3491 昇達科 11/16 加總 27.23% 與公告一致）
        tr = self.traded_before(c, t, 6)
        if len(tr) == 6 and t - tr[0] <= 8:   # 長期停牌、新上市不足 6 日者不計
            raw, cf = self.raw[c], self.cf[c]
            chg = [raw[tr[k]] / (raw[tr[k - 1]] * cf[tr[k]] / cf[tr[k - 1]]) - 1 for k in range(1, 6)]
            chg.append(P / (raw[tr[5]] * cf[t] / cf[tr[5]]) - 1)
            m["cum6"] = sum(trunc_pct(x) for x in chg)
            m["start6"] = self.px(c, tr[1], t)           # 起迄兩個營業日的「起」
            prev = [self.px(c, i, t) for i in tr[1:]]
            m["max5"], m["min5"] = max(prev), min(prev)
        for span in (30, 60, 90):
            s = self.px(c, t - (span - 1), t)
            if s and t - (span - 1) >= 0:
                m[f"chg{span}"] = P / s - 1
        vol = self.vol[c]
        if t >= 59:
            s59 = sum(vol[t - 59:t])
            avg60 = (s59 + V) / 60
            if avg60 > 0:
                m["vm"] = V / avg60
                m["v6m"] = ((sum(vol[t - 5:t]) + V) / 6) / avg60
        sh = self.sh.get(c)
        if sh:
            m["turn"] = V / sh
            m["cturn6"] = (sum(vol[t - 5:t]) + V) / sh
        return m

    def averages(self, t):
        """第 t 天全市場與同類股平均值。
        預測明天（t==n，或回測的 live_avg 模式）時還不知道當天行情：
        - 價格類（累積漲跌幅、30/60/90 日漲跌幅）假設全市場明日「平盤」，視窗正確地往前滑一天
          （舊做法直接沿用今天的 6 日視窗，會把明天就滑出的最舊一天算進去；大盤單日 ±6% 時誤差可達 6 個百分點）
        - 量類（量比、週轉率）沿用今天數值"""
        live = t >= self.n or self.live_avg
        t = min(t, self.n)
        b = t - 1 if live else t          # 實際有資料的最後一天
        if (t, live) in self._avg:
            return self._avg[(t, live)]
        keys = ["cum6", "chg30", "chg60", "chg90", "vm", "v6m", "turn", "cturn6"]
        tot = {k: [] for k in keys}
        sec = {}
        for c in self.cl:
            if not COMMON_RE.match(c) or b < 0 or self.raw[c][b] is None:
                continue
            m = self.metrics(c, b, self.raw[c][b], self.vol[c][b])
            if live and FLAT_TOMORROW:
                ref = self.px(c, b, t)
                mp = self.metrics(c, t, ref, 0) if ref else {}
                for k in ("cum6", "chg30", "chg60", "chg90"):
                    if k in mp:
                        m[k] = mp[k]
                    else:
                        m.pop(k, None)
            for k in keys:
                if k in m:
                    tot[k].append(m[k])
                    if self.ind.get(c):
                        sec.setdefault(self.ind[c], {}).setdefault(k, []).append(m[k])
        avg = {k: (sum(v) / len(v) if v else 0.0) for k, v in tot.items()}
        savg = {ind: {k: (sum(v) / len(v), len(v)) for k, v in d.items()} for ind, d in sec.items()}
        # 依發行股數加權的本益比、股價淨值比平均值（全市場、同產業）
        pe = self.side["pe"][b] if self.side.get("pe") else None
        pe_avg = pb_avg = None
        ind_pb = {}
        if pe:
            # 依發行股數加權＝總市值 ÷ 總盈餘（總淨值），即一般所稱的市場本益比、股價淨值比
            mv_e = e_sum = mv_b = b_sum = 0.0
            acc = {}
            for c, (pe_v, pb_v) in pe.items():
                sh, p = self.sh.get(c), (self.cl.get(c) or [None] * (b + 1))[b]
                if not sh or not p or not COMMON_RE.match(c):
                    continue
                mv = sh * p
                if pe_v and pe_v > 0:
                    mv_e += mv
                    e_sum += mv / pe_v
                if pb_v and pb_v > 0:
                    mv_b += mv
                    b_sum += mv / pb_v
                    if self.ind.get(c):
                        x = acc.setdefault(self.ind[c], [0.0, 0.0])
                        x[0] += mv
                        x[1] += mv / pb_v
            pe_avg = mv_e / e_sum if e_sum else None
            pb_avg = mv_b / b_sum if b_sum else None
            ind_pb = {k: v[0] / v[1] for k, v in acc.items() if v[1]}
        self._avg[(t, live)] = {"all": avg, "sec": savg, "pe": pe_avg, "pb": pb_avg, "indpb": ind_pb}
        return self._avg[(t, live)]


# ================================================================ 各款判定
class Clauses:
    """對單一股票、判定日 t 建立各款的價格條件 px(P) 與量條件 vol(V, P)。"""

    def __init__(self, mk, c, t, notices):
        self.mk, self.c, self.t = mk, c, t
        self.P = params_for(mk.name, mk.days, t)
        self.etf = c.startswith("00")
        self.common = bool(COMMON_RE.match(c))
        self.av = mk.averages(t)
        self.ind = mk.ind.get(c)
        self.notices = notices  # {date: set(clauses)}
        self.ref = mk.px(c, t - 1, t)
        # 本益比（判定日的前一天，明天依價格等比例換算）
        pe = mk.side_at("pe", c, t - 1) if t >= mk.n else mk.side_at("pe", c, t)
        self.pe_raw = pe
        self.base_close = mk.cl[c][t - 1] if t >= 1 else None

    def noticed(self, k, lo, hi):
        """第 lo~hi 天（含）是否曾因第 k 款公布注意"""
        days = self.mk.days
        for i in range(max(lo, 0), min(hi, self.mk.n - 1) + 1):
            if k in self.notices.get(days[i], ()):
                return True
        return False

    def m(self, P, V=0):
        return self.mk.metrics(self.c, self.t, P, V)

    def sector_ok(self, key, val, need, sign, P):
        """同類股差幅條件；本益比為負或過高、同類不足 5 檔時不適用（視為通過）"""
        pe = self.pe_at(P)
        if (pe is None and self.P["pe_none_neg"]) or (pe is not None and (pe < 0 or pe >= self.P["pe_sec"])):
            return True
        s = self.av["sec"].get(self.ind, {}).get(key)
        if not s or s[1] < 5:
            return True
        return (val - s[0]) * sign >= need

    def pe_at(self, P):
        if not self.pe_raw or self.pe_raw[0] is None or not self.base_close:
            return None
        return self.pe_raw[0] * P / self.base_close if self.t >= self.mk.n else self.pe_raw[0]

    def pb_at(self, P):
        if not self.pe_raw or self.pe_raw[1] is None or not self.base_close:
            return None
        return self.pe_raw[1] * P / self.base_close if self.t >= self.mk.n else self.pe_raw[1]

    def px_part(self, P, thr, diff=None):
        diff = self.P["diff"] if diff is None else diff
        m = self.m(P)
        x = m.get("cum6")
        if x is None or abs(x) <= thr:
            return False
        sign = 1 if x > 0 else -1
        if (x - self.av["all"]["cum6"]) * sign < diff:
            return False
        return self.sector_ok("cum6", x, diff, sign, P)

    # ---- 第一款
    def c1(self):
        P = self.P
        if self.etf:
            return {"state": "na", "note": "ETF 前一日溢折價未超過 10% 時不適用（無溢折價資料）"}

        def px(p):
            if p < P["minpx"]:
                return False
            if self.px_part(p, P["c1"], P["c1diff"]):
                return True
            if P["c1alt"] and self.px_part(p, P["c1alt"], P["c1diff"]):
                s = self.m(p).get("start6")
                return s is not None and abs(p - s) >= P["gap1"]
            return False
        return {"px": px}

    # ---- 第二款
    def c2(self):
        P = self.P
        if self.etf:
            return {"state": "na", "note": "ETF 等不適用"}
        had1 = self.noticed(1, self.t - 29, self.t - 1)

        def px(p):
            if self.ref is None or p <= self.ref:
                return False
            m = self.m(p)
            for span, thr, d in P["c2"]:
                x = m.get(f"chg{span}")
                if x is None or x <= thr:
                    continue
                if x - self.av["all"].get(f"chg{span}", 0) < d:
                    continue
                if not self.sector_ok(f"chg{span}", x, d, 1, p):
                    continue
                if had1 and not (m.get("cum6", 0) > 0 and self.px_part(p, P["c2x"])):
                    continue
                return True
            return False
        return {"px": px}

    def _no_etf(self):
        return {"state": "na", "note": "ETF、ETN 等不適用"} if self.etf else None

    # ---- 第三款
    def c3(self):
        if self._no_etf():
            return self._no_etf()
        P, av = self.P, self.av["all"]
        k = max(P["c3k"], av["vm"] + P["c3d"])

        def vol(v, p):
            m = self.m(p, v)
            return (m.get("vm", 0) >= k and m.get("turn", 1) >= P["c3_turn"] and v >= P["c3_vol"] * 1000)
        return {"px": lambda p: self.px_part(p, P["px"]), "vol": vol}

    # ---- 第四款
    def c4(self):
        if self._no_etf():
            return self._no_etf()
        P, av = self.P, self.av["all"]
        if not self.mk.sh.get(self.c):
            return {"state": "nodata", "note": "缺發行股數"}
        need = max(P["c4t"], av["turn"] + P["c4d"])
        return {"px": lambda p: self.px_part(p, P["px"]),
                "vol": lambda v, p: self.m(p, v).get("turn", 0) >= need}

    # ---- 第五款（缺券商資料，只算價格條件）
    def c5(self):
        P = self.P
        return {"px": lambda p: self.px_part(p, P["px"]), "partial": True,
                "note": f"另需單一券商買或賣占當日成交量 >{P['c5r']:.0%} 且 >{P['c5v']} 張（無公開即時資料）"}

    # ---- 第六款
    def c6(self):
        P = self.P
        if not self.common:
            return {"state": "na", "note": "非普通股不適用"}
        if self.pe_raw is None:
            return {"state": "nodata", "note": "缺本益比資料"}
        av = self.av
        if not av["pe"] or not av["pb"]:
            return {"state": "nodata", "note": "缺全市場本益比平均"}
        indpb = av["indpb"].get(self.ind)

        def pe_ok(p):
            pe = self.pe_at(p)
            return pe is None or pe < 0 or (pe >= P["c6pe"] and pe >= 2 * av["pe"])

        def px(p):
            pb = self.pb_at(p)
            return pe_ok(p) and pb is not None and pb >= P["c6pb"] and pb >= 2 * av["pb"]

        def vol(v, p):
            m = self.m(p, v)
            return m.get("turn", 0) >= P["c6t"] and v >= P["c6v"] * 1000
        out = {"px": px, "vol": vol}
        # 第四項三擇一：產業股價淨值比 4 倍可算；券商、單一投資人集中無資料
        out["px_full"] = lambda p: px(p) and indpb and (self.pb_at(p) or 0) >= P["c6ind"] * indpb
        out["note"] = "若未達產業股價淨值比 4 倍，另需單一券商或投資人買賣占比 ≥10% 且 ≥1 億元（無資料）"
        return out

    # ---- 第七款（券資比看今天的資料，今晚可確定）
    def c7(self):
        P, mk, c = self.P, self.mk, self.c
        p0 = self.t - 1
        rows = [mk.side_at("m", c, i) for i in range(p0 - 5, p0 + 1)]
        if not mk.has_side("m", p0) or not mk.has_side("m", p0 - 1):
            return {"state": "nodata", "note": "融資融券資料尚未公布"}
        cur = rows[-1]
        if not cur or not cur[0] or not cur[1] or not cur[3]:
            return {"state": "na", "note": "非信用交易標的或無融資餘額"}

        def cr(r):
            return (r[2] or 0) / r[0] if r and r[0] else None
        crs = [cr(r) for r in rows if r]
        crs = [x for x in crs if x is not None]
        now, prev = cr(cur), cr(rows[-2])
        mu, su = cur[0] / cur[1], (cur[2] or 0) / cur[3]
        ok = (now >= P["c7cr"] and mu >= P["c7mu"] and su >= P["c7su"]
              and crs and now >= P["c7x"] * min(crs) and not (prev is not None and now < prev))
        basis = f"券資比 {now:.1%}、融資使用率 {mu:.1%}、融券使用率 {su:.1%}"
        if not ok:
            return {"state": "fixed", "value": False, "note": basis + "，信用條件未達"}
        return {"px": lambda p: self.px_part(p, P["px"]), "note": basis + "，信用條件已達"}

    # ---- 第八款
    def c8(self):
        if self.c.startswith("91"):
            return {"state": "nodata", "note": "需公開資訊觀測站 TDR 溢折價資料"}
        return {"state": "na", "note": "僅適用存託憑證"}

    # ---- 第九款
    def c9(self):
        if self._no_etf():
            return self._no_etf()
        P, av, t = self.P, self.av["all"], self.t
        if self.noticed(3, t - 5, t - 1):
            return {"state": "na", "note": "近 6 日已因第三款公布，不適用"}
        k1 = max(P["c9k"], av["v6m"] + P["c9d"])
        k2 = max(P["c9k"], av["vm"] + P["c9d"])
        rep = self.noticed(9, t - 5, t - 1)
        vmax = max(self.mk.vol[self.c][t - 5:t] or [0])
        a6, a1 = self.dt_adj()
        c3 = self.c3()

        def vol(v, p):
            m = self.m(p, v)
            if m.get("turn", 1) <= P["c9_turn"] or v <= P["c9_vol"] * 1000 or v * p <= P["c9_val"]:
                return False
            if rep and (v <= vmax or m.get("v6m", 0) <= k1 * a6 or m.get("vm", 0) <= k2 * a1):
                return False
            if c3["px"](p) and c3["vol"](v, p):   # 同日達第三款者不適用第九款
                return False
            return m.get("v6m", 0) >= k1 and m.get("vm", 0) >= k2
        return {"vol": vol, "note": "前 5 日已公布第九款，門檻依當沖比例放大且需量創 5 日新高" if rep else None}

    def dt_adj(self):
        """重複公布的除外條件：(1 + 前 6 日當沖量 ÷ 非當沖量)、(1 + 前 1 日當沖量 ÷ 非當沖量)"""
        mk, c, t = self.mk, self.c, self.t
        dt6 = [mk.side_at("dt", c, i) or 0 for i in range(t - 6, t)]
        v6 = mk.vol[c][t - 6:t]
        nd6 = sum(v6) - sum(dt6)
        a6 = 1 + sum(dt6) / nd6 if nd6 > 0 else 1
        nd1 = v6[-1] - dt6[-1] if v6 else 0
        a1 = 1 + dt6[-1] / nd1 if nd1 > 0 else 1
        return a6, a1

    # ---- 第十款
    def c10(self):
        if self._no_etf():
            return self._no_etf()
        P, av, t = self.P, self.av["all"], self.t
        if not self.mk.sh.get(self.c):
            return {"state": "nodata", "note": "缺發行股數"}
        if self.noticed(4, t - 5, t - 1):
            return {"state": "na", "note": "近 6 日已因第四款公布，不適用"}
        rep = self.noticed(10, t - 5, t - 1)
        vmax = max(self.mk.vol[self.c][t - 5:t] or [0])
        a6, a1 = self.dt_adj()
        c4 = self.c4()

        def vol(v, p):
            m = self.m(p, v)
            if v * p < P["c10_val"]:
                return False
            ct, tr = m.get("cturn6", 0), m.get("turn", 0)
            if rep and (v <= vmax or ct <= P["c10cum"] * a6 or tr <= P["c10t"] * a1):
                return False
            if c4.get("px") and c4["px"](p) and c4["vol"](v, p):   # 同日達第四款者不適用第十款
                return False
            return (ct > P["c10cum"] and ct - av["cturn6"] >= P["c10cd"]
                    and tr >= P["c10t"] and tr - av["turn"] >= P["c10td"])
        return {"vol": vol, "note": "前 5 日已公布第十款，門檻依當沖比例放大且需量創 5 日新高" if rep else None}

    # ---- 第十一款
    def c11(self):
        t = self.t
        if self.noticed(11, t - 5, t - 1):
            return {"state": "na", "note": "前 5 日已因第十一款公布，不適用"}

        def gap(p):
            return None if p <= 1000 else 300 + 150 * max(0, math.ceil((p - 2000) / 1000))

        def px(p):
            g = gap(p)
            if g is None:
                return False
            m = self.m(p)
            s = m.get("start6")
            if s is None:
                return False
            return (p - s >= g and p >= m["max5"]) or (s - p >= g and p <= m["min5"])
        return {"px": px}

    # ---- 第十二款（看今天的借券賣出，今晚可確定）
    def c12(self):
        P, mk, c = self.P, self.mk, self.c
        p0 = self.t - 1
        if self.etf:
            return {"state": "na", "note": "ETF 不適用"}
        if not mk.has_side("sbl", p0):
            return {"state": "nodata", "note": "借券賣出資料尚未公布"}
        sb = [mk.side_at("sbl", c, i) or 0 for i in range(p0 - 59, p0 + 1)]
        have = sum(1 for i in range(p0 - 59, p0 + 1) if mk.has_side("sbl", i))
        vol = mk.vol[c]
        v6 = sum(vol[p0 - 5:p0 + 1])
        s6 = sum(sb[-6:])
        sh = mk.sh.get(c)
        today, vt = sb[-1], vol[p0]
        if (sh and vt / sh <= P["c12_turn"]) or vt <= P["c12_vol"] * 1000 or today <= P["c12_sbl"] * 1000:
            return {"state": "fixed", "value": False,
                    "note": f"今日借券賣出 {today / 1000:,.0f} 張，未達門檻（量或借券賣出過小）"}
        avg = sum(sb) / len(sb)
        r6 = s6 / v6 if v6 else 0
        mult = today / avg if avg else 0
        ok = r6 >= P["c12r"] and mult >= P["c12x"]
        note = f"近 6 日借券賣出占比 {r6:.1%}、今日為 60 日均量 {mult:.1f} 倍" + ("" if have >= 55 else "（歷史資料不足）")
        return {"state": "fixed", "value": ok, "note": note}

    # ---- 第十三款（看今天的當沖，今晚可確定）
    def c13(self):
        P, mk, c, t = self.P, self.mk, self.c, self.t
        p0 = t - 1
        if self.etf:
            return {"state": "na", "note": "ETF 不適用"}
        if not mk.has_side("dt", p0):
            return {"state": "nodata", "note": "當沖資料尚未公布"}
        dt = [mk.side_at("dt", c, i) or 0 for i in range(p0 - 5, p0 + 1)]
        vol = mk.vol[c][p0 - 5:p0 + 1]
        sh, vt, dtt, val = mk.sh.get(c), vol[-1], dt[-1], mk.val[c][p0]
        r6 = sum(dt) / sum(vol) if sum(vol) else 0
        r1 = dtt / vt if vt else 0
        note = f"近 6 日當沖比 {r6:.1%}、今日 {r1:.1%}"
        if (sh and vt / sh <= P["c13_turn"]) or val <= P["c13_val"] or dtt <= P["c13_dt"] * 1000:
            return {"state": "fixed", "value": False, "note": note + "（週轉率、成交金額或當沖量未達適用門檻）"}
        if self.noticed(13, t - 5, t - 1):
            prev = [mk.side_at("dt", c, i) or 0 for i in range(p0 - 5, p0)]
            if dtt <= max(prev):
                return {"state": "fixed", "value": False, "note": note + "（前 5 日已公布，今日當沖量未創 5 日新高）"}
        return {"state": "fixed", "value": r6 > P["c13r"] and r1 > P["c13r"], "note": note}

    def c14(self):
        return {"state": "na", "note": "由監視業務督導會報個案決議，無法預測"}

    def all(self):
        return {k: getattr(self, f"c{k}")() for k in range(1, 15)}


# ================================================================ 歷史資料組裝
def build_markets(days, need_side=6, need_sbl=61, need_pe=1, today=None):
    """days: 交易日（舊→新）。回傳 {"TWSE": Market, "TPEx": Market}"""
    n = len(days)
    info = load_info(today or days[-1])
    exr = load_twse_exright(days[0], days[-1])
    log(f"  載入歷史行情 {n} 天（快取於 cache/）…")
    out = {}
    for name, q, m, d, s, pe in (("TWSE", "twq", "twm", "twd", "tws", "twpe"), ("TPEx", "tpq", "tpm", "tpd", "tps", "tppe")):
        quotes = [cached(q, x) for x in days]

        def series(src, k):
            return [cached(src, x) if i >= n - k else None for i, x in enumerate(days)]
        side = {"m": series(m, need_side + 1), "dt": series(d, need_side + 1),
                "sbl": series(s, need_sbl), "pe": series(pe, need_pe)}
        out[name] = Market(name, days, quotes, info, exr if name == "TWSE" else {}, side)
        miss = sum(1 for x in quotes if not x)
        if miss:
            log(f"  {name} 行情缺 {miss} 天")
    return out


def notice_map(notices):
    """[{code, date, clauses}] -> {code: {date: set}}"""
    out = {}
    for x in notices:
        out.setdefault(x["code"], {}).setdefault(x["date"], set()).update(x["clauses"])
    return out


def summarize(spec, cl, ref, etf, mk, c):
    """把 px/vol 條件轉成觸發價區間與最低觸發量"""
    st = spec.get("state")
    note = spec.get("note")
    if st == "na":
        return {"status": "na", "note": note}
    if st == "nodata":
        return {"status": "nodata", "note": note}
    if st == "fixed":
        return {"status": "certain" if spec["value"] else "impossible", "note": note}
    lo, hi = limit_prices(ref, etf)
    ticks = price_ticks(lo, hi, etf)
    pxf = spec.get("px")
    ok = [p for p in ticks if (pxf(p) if pxf else True)]
    if not ok:
        return {"status": "impossible", "note": note}
    # 連續區間
    iv, start, prev = [], None, None
    okset = set(ok)
    for p in ticks:
        if p in okset:
            start = p if start is None else start
            prev = p
        elif start is not None:
            iv.append([start, prev])
            start = None
    if start is not None:
        iv.append([start, prev])
    out = {"status": "certain" if len(ok) == len(ticks) else "possible", "ranges": iv, "note": note}
    if spec.get("partial"):
        out["status"] = "partial"
    full = spec.get("px_full")
    if full is not None and not any(full(p) for p in ok):
        out["status"] = "partial"
    volf = spec.get("vol")
    if volf:
        rep = min(ok, key=lambda p: abs(p - ref))
        sh = mk.sh.get(c) or 0
        hi_v = max(sh, 60 * max(mk.vol[c][-60:] or [0]), 1e6)
        if not volf(hi_v, rep):
            return {"status": "impossible", "note": (note or "") + "（量的條件不可能達成）"}
        a, b = 0.0, hi_v
        for _ in range(40):
            mid = (a + b) / 2
            if volf(mid, rep):
                b = mid
            else:
                a = mid
        lots = math.ceil(b / 1000 - 1e-6)   # 二分搜尋收斂誤差會讓剛好 2000 張變 2001
        out["volume"] = lots if volf(lots * 1000, rep) else lots + 1
        if out["status"] == "certain":
            out["status"] = "possible"
        vmax60 = max(mk.vol[c][-60:] or [0])
        if vmax60 and b > 2 * vmax60:
            out["status"] = "unlikely"
            out["note"] = ((note + "；") if note else "") + f"所需量為近 60 日最大量 {b / vmax60:.1f} 倍"
    return out


MKT_SHIFT = 0.02   # 第一款敏感度：大盤（全體／同類平均）明日 ±2%


def shifted_av(av, d):
    """把全市場與同類股的累積漲跌幅平均整體平移 d（模擬明日大盤漲跌 d）"""
    a = {**av, "all": {**av["all"]}, "sec": {}}
    a["all"]["cum6"] = av["all"].get("cum6", 0.0) + d
    for ind, s in av["sec"].items():
        a["sec"][ind] = {**s}
        if "cum6" in s:
            a["sec"][ind]["cum6"] = (s["cum6"][0] + d, s["cum6"][1])
    return a


def predict_all(stocks, notices, days, today=None):
    """stocks: [{code, market}]；days: 截至資料日的交易日（需 ≥ 92 天）。回傳 {code: prediction}"""
    mks = build_markets(days[-95:], today=today)
    nmap = notice_map(notices)
    out = {}
    for s in stocks:
        code, mk = s["code"], mks.get(s["market"])
        if not mk or code not in mk.cl or mk.cl[code][-1] is None:
            continue
        etf = code.startswith("00")
        t = mk.n  # 明天
        ref = mk.next_ref.get(code) or mk.cl[code][-1]
        lo, hi = limit_prices(ref, etf)
        try:
            cls = Clauses(mk, code, t, nmap.get(code, {}))
            specs = cls.all()
        except Exception as e:  # noqa: BLE001
            log(f"  {code} 預測失敗：{e}")
            continue
        res = {}
        for k, spec in specs.items():
            try:
                res[k] = summarize(spec, cls, ref, etf, mk, code)
            except Exception as e:  # noqa: BLE001
                res[k] = {"status": "nodata", "note": f"計算失敗：{e}"}
        # 第一款對大盤的敏感度：明日大盤 +2%／−2% 時的觸發價區間
        if res.get(1, {}).get("status") in ("possible", "certain", "impossible"):
            sens, orig = {}, cls.av
            for tag, d in (("up", MKT_SHIFT), ("dn", -MKT_SHIFT)):
                try:
                    cls.av = shifted_av(orig, d)
                    r = summarize(cls.c1(), cls, ref, etf, mk, code)
                    sens[tag] = r.get("ranges") or []
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    cls.av = orig
            res[1]["mkt"] = sens
        base = mk.px(code, mk.traded_before(code, t, 1)[0], t) if mk.traded_before(code, t, 1) else None
        m5 = mk.metrics(code, t, base, 0) if base else {}   # 明日漲跌 0% 時的累積＝前 5 日加總
        vol5 = mk.vol[code][-5:]
        out[code] = {
            "ref": ref, "limitUp": hi, "limitDown": lo,
            "cum5": round(m5["cum6"] * 100, 2) if "cum6" in m5 else None,
            "start6": round(m5["start6"], 2) if m5.get("start6") else None,
            "avgVol5": round(sum(vol5) / len(vol5) / 1000) if vol5 else None,
            "estimated": cls.P["estimated"],
            "rule1": [cls.P["c1"], cls.P["c1diff"], cls.P["c1alt"], cls.P["gap1"]],   # 第一款門檻：累積、差幅、次門檻、價差
            "clauses": {str(k): v for k, v in res.items()},
        }
    return out


# ================================================================ 回測
def backtest(ndays, live_avg=False):
    from fetch_data import fetch_notices, trading_days
    from common import TPE
    from datetime import datetime
    now = datetime.now(TPE)
    tdays = [d for d in trading_days(now.date(), months=8) if d <= now.date()]
    # 確保最後一天資料已公布
    while tdays and not cached("twq", tdays[-1]):
        tdays.pop()
    days = tdays[-(95 + ndays):]
    log(f"回測 {days[-ndays]} ~ {days[-1]}")
    mks = build_markets(days, need_side=ndays + 7, need_sbl=ndays + 61, need_pe=ndays + 1)
    for mk in mks.values():
        mk.live_avg = live_avg
    notices = fetch_notices(days[-(ndays + 35)], days[-1])
    nmap = notice_map(notices)
    stats = {}
    misses = {}
    for name, mk in mks.items():
        for t in range(mk.n - ndays, mk.n):
            day = mk.days[t]
            for c in mk.cl:
                if mk.raw[c][t] is None or t < 60:
                    continue
                actual = nmap.get(c, {}).get(day, set())
                try:
                    specs = Clauses(mk, c, t, nmap.get(c, {})).all()
                except Exception:  # noqa: BLE001
                    continue
                P, V = mk.raw[c][t], mk.vol[c][t]
                for k, sp in specs.items():
                    if sp.get("state") in ("na", "nodata") or k in (5, 8, 14):
                        continue
                    if sp.get("state") == "fixed":
                        hit = sp["value"]
                    else:
                        hit = (sp["px"](P) if sp.get("px") else True) and (sp["vol"](V, P) if sp.get("vol") else True)
                        if k == 6 and hit and sp.get("px_full"):
                            hit = hit  # 第六款券商路徑無法判斷，視為命中
                    a = k in actual
                    key = (name, k)
                    st = stats.setdefault(key, [0, 0, 0])
                    if hit and a:
                        st[0] += 1
                    elif hit and not a:
                        st[1] += 1
                        misses.setdefault(key, {"fp": [], "fn": []})["fp"].append(f"{c}@{day:%m/%d}")
                    elif a and not hit:
                        st[2] += 1
                        misses.setdefault(key, {"fp": [], "fn": []})["fn"].append(f"{c}@{day:%m/%d}")
    print("市場 款  命中 誤報 漏報  命中率(召回)")
    for (name, k), (tp, fp, fn) in sorted(stats.items()):
        if tp + fp + fn == 0:
            continue
        rec = tp / (tp + fn) if tp + fn else 1
        prec = tp / (tp + fp) if tp + fp else 1
        mm = misses.get((name, k), {})
        print(f"{name:4} {k:2}  {tp:4} {fp:4} {fn:4}  召回 {rec:.0%} 精確 {prec:.0%}"
              f"  FN:{' '.join(mm.get('fn', [])[:6])}  FP:{' '.join(mm.get('fp', [])[:6])}")


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--backtest":
        FLAT_TOMORROW = "--old-avg" not in sys.argv
        backtest(int(sys.argv[2]), live_avg="--live-avg" in sys.argv)
    else:
        print(__doc__)
