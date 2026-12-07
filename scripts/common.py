# -*- coding: utf-8 -*-
"""共用工具：HTTP 抓取（節流＋重試）、民國日期、款次解析。"""
import json
import re
import ssl
import sys
import time
import urllib.request
from datetime import date, timedelta, timezone
from pathlib import Path

TPE = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
UA = "Mozilla/5.0 (compatible; disposal-radar/1.0)"

CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
          "八": 8, "九": 9, "十": 10}


# ---------------------------------------------------------------- 工具函式
def log(*a):
    print(*a, file=sys.stderr, flush=True)


_ctx = ssl.create_default_context()
# 證交所憑證缺 Subject Key Identifier，Python 3.13+ 的嚴格模式會拒絕；仍驗證憑證鏈，只關嚴格檢查
if hasattr(ssl, "VERIFY_X509_STRICT"):
    _ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
_last_call = {"t": 0.0}


def get_json(url, retries=5):
    """GET JSON，自動節流（官方網站對頻繁請求會擋）。失敗等待 5、10、20、40 秒再試（12/2 曾連 3 次失敗導致整次更新中斷）。"""
    for i in range(retries):
        wait = 2.0 - (time.time() - _last_call["t"])
        if wait > 0:
            time.sleep(wait)
        _last_call["t"] = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=40, context=_ctx) as r:
                raw = r.read()
            return json.loads(raw.decode("utf-8-sig"))
        except Exception as e:  # noqa: BLE001
            log(f"  [重試 {i + 1}/{retries}] {url} -> {e}")
            if i < retries - 1:
                time.sleep(5 * 2 ** i)
    raise RuntimeError(f"抓取失敗：{url}")


def roc_to_date(s):
    """'115/11/05'、'115.11.05'、'1151105' -> date"""
    s = re.sub(r"^[^\d]+|[^\d]+$", "", s.strip())   # 去掉前後註記符號，如櫃買的「*115/12/01」
    m = re.match(r"^(\d{2,3})[./](\d{1,2})[./](\d{1,2})$", s)
    if m:
        y, mo, d = (int(x) for x in m.groups())
    else:
        m = re.match(r"^(\d{3})(\d{2})(\d{2})$", s)
        if not m:
            raise ValueError(f"無法解析日期：{s}")
        y, mo, d = (int(x) for x in m.groups())
    return date(y + 1911, mo, d)


def parse_period(s):
    """'115/11/05～115/11/11' -> (date, date)"""
    parts = re.split(r"[～~]", s.replace(" ", ""))
    if len(parts) != 2:
        return None, None
    try:
        return roc_to_date(parts[0]), roc_to_date(parts[1])
    except ValueError:
        return None, None


def cn_to_int(s):
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + CN_NUM[s[1]]
    if "十" in s:
        a, b = s.split("十")
        return CN_NUM[a] * 10 + (CN_NUM[b] if b else 0)
    return CN_NUM[s]


def parse_clauses(text):
    found = re.findall(r"第([一二三四五六七八九十]+)款", text)
    out = []
    for f in found:
        try:
            n = cn_to_int(f)
        except KeyError:
            continue
        if n not in out:
            out.append(n)
    return sorted(out)


def clean_text(s):
    s = re.sub(r"<br\s*/?>", "\n", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return s.strip()


def is_stock_code(code):
    """排除權證（6 碼）、可轉債（5 碼）等非 00 開頭的純數字代號，保留股票、ETF、TDR。"""
    code = code.strip()
    if not code:
        return False
    if re.fullmatch(r"\d{5,6}", code) and not code.startswith("00"):
        return False
    return bool(re.fullmatch(r"[0-9A-Z]{4,6}", code))


def num(s):
    try:
        return float(str(s).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
