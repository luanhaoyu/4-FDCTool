# -*- coding: utf-8 -*-
"""
外部数据源抓取层（纯标准库 urllib.request，服务器零第三方依赖）。
包含：蛋卷估值历史、东财实时行情与前复权日K、天天基金净值/申购状态/基金概况/基金搜索、交易日判断。
"""
from __future__ import annotations

import concurrent.futures
import datetime
import json
import re
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
CN_TZ = datetime.timezone(datetime.timedelta(hours=8), name="CST")


class FetchError(Exception):
    pass


# 国内行情/估值/基金接口强制直连，避免系统代理或环境变量代理导致绕行超时
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_get_text(url: str, referer: str = "", timeout: int = 15, retries: int = 2, encoding: str = "utf-8", ua: Optional[str] = None) -> str:
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            headers = {"User-Agent": ua or UA, "Accept": "*/*"}
            if referer:
                headers["Referer"] = referer
            req = urllib.request.Request(url, headers=headers)
            with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read()
            return raw.decode(encoding, errors="replace")
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                time.sleep(0.8 + attempt * 0.8)
    raise FetchError(f"请求失败 {url}: {last_err}")


def http_get_json(url: str, referer: str = "", timeout: int = 15, retries: int = 2, ua: Optional[str] = None) -> Any:
    text = http_get_text(url, referer=referer, timeout=timeout, retries=retries, encoding="utf-8", ua=ua)
    try:
        return json.loads(text)
    except Exception as e:  # noqa: BLE001
        raise FetchError(f"JSON 解析失败 {url}: {e}; 前120字: {text[:120]}")


# ---------------- 蛋卷估值 ----------------

def fetch_valuation_history(index_code: str, kind: str) -> List[Tuple[int, float]]:
    """kind: 'PE' or 'PB'，返回 [(ts_ms, value), ...]"""
    kind_l = kind.lower()
    url = f"https://danjuanfunds.com/djapi/index_eva/{kind_l}_history/{index_code}?day=all"
    data = http_get_json(url, referer="https://danjuanfunds.com/", timeout=15, retries=2)
    payload = (data or {}).get("data") or {}
    key = f"index_eva_{kind_l}_growths"
    arr = payload.get(key)
    if arr is None:
        for k, v in payload.items():
            if "growths" in k and isinstance(v, list):
                arr = v
                break
    if not isinstance(arr, list) or not arr:
        raise FetchError(f"未获取到 {index_code} 的 {kind} 历史序列: {str(data)[:120]}")
    out = []
    for item in arr:
        v = item.get(kind_l)
        t = item.get("ts")
        if v is not None and t is not None and float(v) > 0:
            out.append((int(t), float(v)))
    if not out:
        raise FetchError(f"{index_code} {kind} 历史有效点为空")
    return out


# ---------------- 东财实时行情与K线 ----------------

def _parse_tx_time(t_str: str) -> str:
    s = (t_str or "").strip().replace("/", "").replace("-", "")
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


def fetch_tx_quotes_batch(tx_symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    """腾讯实时行情批量接口（一次最多约80个代码），返回 {symbol: {price, pre_close, today_chg_ratio, quote_date, name}}。"""
    out: Dict[str, Dict[str, Any]] = {}
    if not tx_symbols:
        return out
    # 去重保持顺序，分批每批 50 个
    uniq = []
    for s in tx_symbols:
        if s and s not in uniq:
            uniq.append(s)
    for i in range(0, len(uniq), 50):
        batch = uniq[i:i + 50]
        url = "https://qt.gtimg.cn/q=" + ",".join(batch)
        raw = http_get_text(url, referer="https://gu.qq.com/", timeout=8, retries=1, encoding="gbk")
        for line in raw.split(";"):
            line = line.strip()
            if not line or "=" not in line:
                continue
            k, v = line.split("=", 1)
            var_name = k.strip()
            sym = var_name[2:] if var_name.startswith("v_") else var_name
            parts = v.strip('"').split("~")
            if len(parts) < 31:
                continue
            try:
                price = float(parts[3])
                pre = float(parts[4])
            except ValueError:
                continue
            if price <= 0 or pre <= 0:
                continue
            t_str = parts[30] if len(parts) > 30 else ""
            out[sym] = {
                "secid": "",
                "code": parts[2] if len(parts) > 2 else sym,
                "name": parts[1],
                "price": price,
                "pre_close": pre,
                "today_chg_ratio": (price / pre) - 1.0,
                "quote_date": _parse_tx_time(t_str),
                "quote_ts": 0,
            }
    return out


def fetch_realtime_quote_auto(quote_tx_symbol: str, quote_secid: str) -> Dict[str, Any]:
    """优先腾讯实时行情，失败回退东财 push2 实时行情。"""
    if quote_tx_symbol:
        try:
            batch = fetch_tx_quotes_batch([quote_tx_symbol])
            if quote_tx_symbol in batch:
                return batch[quote_tx_symbol]
        except Exception:
            pass
    return fetch_quote(quote_secid)


def fetch_quote(secid: str) -> Dict[str, Any]:
    """获取东财实时行情，返回缩放校正后的价格、昨收、行情日期等。"""
    url = (
        "https://push2.eastmoney.com/api/qt/stock/get?"
        + urllib.parse.urlencode({"secid": secid, "fields": "f43,f57,f58,f60,f86,f170"})
    )
    data = http_get_json(url, referer="https://quote.eastmoney.com/", timeout=12, retries=2)
    d = (data or {}).get("data")
    if not d or not d.get("f43") or not d.get("f60"):
        raise FetchError(f"行情为空 secid={secid}: {str(data)[:120]}")
    f43 = float(d["f43"])
    f60 = float(d["f60"])
    f86 = int(d.get("f86") or 0)
    qdate = ""
    if f86 > 0:
        qdate = datetime.datetime.fromtimestamp(f86, tz=CN_TZ).strftime("%Y-%m-%d")
    ratio = f43 / f60 if f60 else 1.0
    # 还原实际价格：指数一般缩放100倍，ETF/LOF缩放1000倍；结合 secid 代码判断或直接用 ratio 与 K线对齐
    code = str(d.get("f57") or "")
    scale = 1000.0 if (code.startswith(("5", "1")) and len(code) == 6) else 100.0
    price_now = f43 / scale
    pre_close = f60 / scale
    return {
        "secid": secid,
        "code": code,
        "name": d.get("f58") or "",
        "price": round(price_now, 4),
        "pre_close": round(pre_close, 4),
        "today_chg_ratio": ratio - 1.0,
        "quote_date": qdate,
        "quote_ts": f86,
    }


def fetch_kline_qfq(secid: str, beg_yyyymmdd: str, end_yyyymmdd: str, limit_days: int = 0) -> List[Tuple[str, float]]:
    """东财前复权日K [(date_str, close_float)]（字段需齐全，否则部分节点报 rc:102）。"""
    params = {
        "secid": secid,
        "klt": "101",
        "fqt": "1",
        "beg": beg_yyyymmdd,
        "end": end_yyyymmdd,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56",
    }
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get?" + urllib.parse.urlencode(params)
    data = http_get_json(url, referer="https://quote.eastmoney.com/", timeout=8, retries=1)
    d = (data or {}).get("data")
    if not d or not d.get("klines"):
        raise FetchError(f"K线为空 secid={secid}")
    out = []
    for line in d["klines"]:
        parts = line.split(",")
        if len(parts) >= 3:
            out.append((parts[0], float(parts[2])))
    out.sort(key=lambda x: x[0])
    if limit_days > 0 and len(out) > limit_days:
        out = out[-limit_days:]
    return out


def secid_to_tx_symbol(secid: str) -> str:
    """东财 secid 转腾讯代码：1.000300->sh000300, 0.159920->sz159920, 100.HSI->hkHSI（H/93 中证代码腾讯不支持返回空）。"""
    if not secid or "." not in secid:
        return ""
    mkt, code = secid.split(".", 1)
    if mkt == "100":
        return "hk" + code
    if mkt == "1" and code.startswith(("0", "5")):
        return "sh" + code
    if mkt == "0" and code.startswith(("3", "1")):
        return "sz" + code
    return ""


def fetch_tx_kline_qfq(tx_symbol: str, limit: int = 800) -> List[Tuple[str, float]]:
    """腾讯前复权日K：param={tx},day,,,{limit},qfq，返回 [(date_str, close_float)]。"""
    if not tx_symbol:
        raise FetchError("空 tx_symbol")
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={tx_symbol},day,,,{limit},qfq"
    data = http_get_json(url, referer="https://gu.qq.com/", timeout=8, retries=1)
    node = ((data or {}).get("data") or {}).get(tx_symbol) or {}
    arr = node.get("qfqday") or node.get("day") or []
    out = []
    for row in arr:
        if len(row) >= 3:
            try:
                out.append((str(row[0]), float(row[2])))
            except (TypeError, ValueError):
                continue
    out.sort(key=lambda x: x[0])
    return out


def fetch_ref_klines(quote_tx_code: str, quote_secid: str, beg_yyyymmdd: str = "", end_yyyymmdd: str = "") -> List[Tuple[str, float]]:
    """统一拉取参照标的日K：优先腾讯前复权日K，失败再回退东财 push2his。"""
    tx_sym = quote_tx_code or secid_to_tx_symbol(quote_secid)
    err1 = None
    if tx_sym:
        try:
            out = fetch_tx_kline_qfq(tx_sym, limit=800)
            if beg_yyyymmdd and end_yyyymmdd and out:
                # 若 beg 早于最早点且锚点可能更早，补充按日期拉取一次
                filtered = [(d, c) for (d, c) in out if beg_yyyymmdd <= d.replace("-", "") <= end_yyyymmdd]
                if filtered:
                    return filtered
            return out
        except Exception as e:  # noqa: BLE001
            err1 = e
    try:
        b = beg_yyyymmdd or "20230101"
        e = end_yyyymmdd or datetime.datetime.now(tz=CN_TZ).strftime("%Y%m%d")
        return fetch_kline_qfq(quote_secid, b, e)
    except Exception as e2:  # noqa: BLE001
        raise FetchError(f"K线获取失败(腾讯:{err1}; 东财:{e2})")


def resolve_ref_close_on_or_before(klines: List[Tuple[str, float]], target_date: str) -> Optional[float]:
    best = None
    for d, c in klines:
        if d <= target_date:
            best = c
        else:
            break
    return best


# ---------------- 天天基金净值 / 申购状态 / 基金概况 ----------------

def fetch_fund_nav_and_status(fund_code: str, page_size: int = 40) -> Dict[str, Any]:
    """
    天天基金 lsjz 接口分页拉取净值与申购状态。
    注意：服务端单页最多返回 20 条，pageSize 过大（如 >=300）会直接返回 Data=null；因此固定每页 20 条按页拉取。
    """
    want_pages = max(1, min(5, (int(page_size) + 19) // 20))
    rows = []
    first_raw_err = None
    for pi in range(1, want_pages + 1):
        params = urllib.parse.urlencode({"fundCode": fund_code, "pageIndex": pi, "pageSize": 20})
        url = f"https://api.fund.eastmoney.com/f10/lsjz?{params}"
        try:
            data = http_get_json(url, referer="https://fundf10.eastmoney.com/", timeout=8, retries=1)
        except Exception as e:
            if pi == 1:
                raise FetchError(f"基金 {fund_code} 净值接口请求失败: {e}")
            first_raw_err = e
            break
        lst = ((data or {}).get("Data") or {}).get("LSJZList") or []
        if pi == 1 and not lst:
            raise FetchError(f"基金 {fund_code} 第1页无净值记录 (ErrCode={data.get('ErrCode')})")
        for r in lst:
            try:
                nav = float(r.get("DWJZ"))
            except (TypeError, ValueError):
                continue
            div_val = 0.0
            fh = str(r.get("FHFCZ") or "").strip()
            if fh:
                m = re.search(r"([\d.]+)", fh)
                if m:
                    try:
                        div_val = float(m.group(1))
                    except ValueError:
                        div_val = 0.0
            rows.append({
                "date": r.get("FSRQ") or "",
                "nav": nav,
                "sg_status": r.get("SGZT") or "未知",
                "sh_status": r.get("SHZT") or "",
                "div": div_val,
            })
        if len(lst) < 20:
            break
    rows.sort(key=lambda r: r["date"], reverse=True)
    if not rows:
        raise FetchError(f"基金 {fund_code} 无净值记录 {first_raw_err or ''}")
    return {
        "latest_nav": rows[0]["nav"],
        "latest_nav_date": rows[0]["date"],
        "sg_status": rows[0]["sg_status"],
        "rows": rows,
    }


def find_nav_for_date(fund_data: Dict[str, Any], target_date: str) -> Optional[float]:
    for r in fund_data.get("rows", []):
        if r["date"] == target_date:
            return r["nav"]
    return None


def fetch_fund_track_target(fund_code: str) -> Dict[str, Any]:
    """优先用天天基金移动端 JSON 接口获取基金概况（含 INDEXCODE 跟踪指数代码、INDEXNAME、规模、管理费），失败回退 F10。"""
    url = (
        "https://fundmobapi.eastmoney.com/FundMNewApi/FundMNDetailInformation?"
        + urllib.parse.urlencode({
            "FCODE": fund_code, "deviceid": "Wap", "plat": "Wap", "product": "EFund", "version": "2.0.0",
        })
    )
    try:
        data = http_get_json(url, referer="", timeout=8, retries=1, ua="Eastmoney/6.5.5 Android")
        d = (data or {}).get("Datas")
        if d and d.get("SHORTNAME"):
            idx_name = d.get("INDEXNAME") or ""
            if idx_name == "--":
                idx_name = ""
            mgrexp = d.get("MGREXP") or ""
            mgmt_fee = mgrexp if "%" in str(mgrexp) else (f"{mgrexp}%" if mgrexp else "")
            try:
                scale_yi = round(float(d.get("ENDNAV") or 0) / 1e8, 2)
            except (TypeError, ValueError):
                scale_yi = 0.0
            return {
                "fund_code": fund_code,
                "fund_name": d.get("SHORTNAME") or "",
                "full_name": d.get("FULLNAME") or "",
                "track_target": idx_name,
                "track_index_code": str(d.get("INDEXCODE") or "").strip(),
                "mgmt_fee": mgmt_fee,
                "fund_type": d.get("FTYPE") or "",
                "scale_yi": scale_yi,
                "estab_date": d.get("ESTABDATE") or "",
            }
    except Exception:
        pass

    html = http_get_text(f"https://fundf10.eastmoney.com/jbgk_{fund_code}.html", referer="https://fundf10.eastmoney.com/", timeout=10, retries=1)
    def grab(label: str) -> str:
        m = re.search(label + r"</th>\s*<td[^>]*>(.*?)</td>", html, re.S)
        if not m:
            return ""
        return re.sub(r"<[^>]+>", "", m.group(1)).strip()

    name_m = re.search(r"<th>基金简称</th>\s*<td[^>]*>(.*?)</td>", html, re.S)
    name = re.sub(r"<[^>]+>", "", name_m.group(1)).strip() if name_m else ""
    return {
        "fund_code": fund_code,
        "fund_name": name,
        "track_target": grab("跟踪标的"),
        "track_index_code": "",
        "mgmt_fee": grab("管理费率"),
        "fund_type": grab("基金类型"),
        "scale_yi": 0.0,
        "estab_date": "",
    }


def search_funds(keyword: str, limit: int = 15) -> List[Dict[str, str]]:
    url = "https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?" + urllib.parse.urlencode({"m": 1, "key": keyword})
    data = http_get_json(url, referer="https://fund.eastmoney.com/", timeout=12, retries=2)
    out = []
    for d in (data or {}).get("Datas") or []:
        code = str(d.get("CODE") or "")
        name = str(d.get("NAME") or "")
        if code and name:
            out.append({"fund_code": code, "fund_name": name})
            if len(out) >= limit:
                break
    return out


def search_quote_secid(keyword: str, prefer_index: bool = True) -> Optional[Dict[str, str]]:
    url = "https://searchapi.eastmoney.com/api/suggest/get?" + urllib.parse.urlencode({
        "input": keyword, "type": 14, "token": "D43BF722C8E33BDC906FB0160C6D930F", "count": 8,
    })
    data = http_get_json(url, referer="https://quote.eastmoney.com/", timeout=10, retries=1)
    arr = ((data or {}).get("QuotationCodeTable") or {}).get("Data") or []
    items = []
    for x in arr:
        secid = x.get("QuoteID")
        name = x.get("Name")
        if secid and name:
            items.append({"secid": secid, "name": name})
    if prefer_index:
        for it in items:
            if it["secid"].split(".")[-1].startswith(("0", "3", "H", "9")) and ("ETF" not in it["name"] and "LOF" not in it["name"]):
                return it
    return items[0] if items else None


# ---------------- 交易日判断 ----------------

def is_trading_day_today(today_str: Optional[str] = None) -> Tuple[bool, str]:
    """
    判断今天是否为 A 股交易日：
    1. 周六周日直接 False；
    2. 沪深300 指数实时行情时间戳日期 == 今天（交易时段行情活跃）或 前复权日K含今日 → True；
    休市日行情日期停留在上一交易日 → False。
    """
    now = datetime.datetime.now(tz=CN_TZ)
    today_str = today_str or now.strftime("%Y-%m-%d")
    if now.weekday() >= 5:
        return False, f"今天 {today_str} 为周末，不检查"
    try:
        q = fetch_realtime_quote_auto("sh000300", "1.000300")
        if q.get("quote_date") == today_str:
            return True, f"沪深300行情日期为今日（{today_str}），交易日确认"
    except Exception:
        pass
    try:
        kl = fetch_tx_kline_qfq("sh000300", limit=10)
        if kl and kl[-1][0] == today_str:
            return True, f"沪深300日K含今日（{today_str}），交易日确认"
    except Exception as e:  # noqa: BLE001
        return False, f"交易日校验数据异常，保守跳过：{e}"
    return False, f"沪深300行情日期非今日（{today_str}），今日应为A股休市日"


def parallel_map(fn, items: List[Any], max_workers: int = 6) -> List[Any]:
    results = [None] * len(items)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        fut_map = {ex.submit(fn, it): i for i, it in enumerate(items)}
        for fut, idx in fut_map.items():
            try:
                results[idx] = fut.result()
            except Exception as e:  # noqa: BLE001
                results[idx] = e
    return results
