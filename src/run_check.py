# -*- coding: utf-8 -*-
"""
检查与信号执行引擎（CLI + 供 Web 调用）。
职责：先回填确认净值 → 拉估值/行情/申购状态 → 计算信号 → 更新待处理状态 → 推送 PushPlus → 保存报告与快照。
"""
from __future__ import annotations

import datetime
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import core, datasources, ledger as ledger_mod, notify

CN_TZ = core.CN_TZ


def load_config(base_dir: str) -> Dict[str, Any]:
    path = os.path.join(base_dir, "config.json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(base_dir: str, config: Dict[str, Any]) -> None:
    path = os.path.join(base_dir, "config.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_secrets(base_dir: str) -> Dict[str, Any]:
    path = os.path.join(base_dir, "secrets.json")
    data = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    # 环境变量优先（方便 Docker / 本地服务跨平台注入，无需改文件）
    if os.environ.get("PUSHPLUS_TOKEN"):
        data["pushplus_token"] = os.environ["PUSHPLUS_TOKEN"]
    return data


def _read_valuation_cache(cache_dir: str, index_code: str, kind: str) -> Optional[Dict[str, Any]]:
    p = os.path.join(cache_dir, f"{index_code}_{kind.lower()}.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def _write_valuation_cache(cache_dir: str, index_code: str, kind: str, stats: Dict[str, Any]) -> None:
    os.makedirs(cache_dir, exist_ok=True)
    p = os.path.join(cache_dir, f"{index_code}_{kind.lower()}.json")
    payload = dict(stats)
    payload["fetched_at"] = core.now_cn_str()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, p)


def get_valuation_cached(base_dir: str, fund_cfg: Dict[str, Any], refresh: bool = True, ttl_hours: int = 20) -> Dict[str, Any]:
    """优先读缓存（TTL 内），否则拉蛋卷并更新缓存。返回 stats 或抛出异常。"""
    cache_dir = os.path.join(base_dir, "data", "valuation_cache")
    index_code = fund_cfg["index_code"]
    kind = fund_cfg.get("valuation_type", "PE")
    cached = _read_valuation_cache(cache_dir, index_code, kind)
    if cached and not refresh:
        return cached
    if cached and cached.get("fetched_at"):
        try:
            ft = datetime.datetime.strptime(cached["fetched_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=CN_TZ)
            age_h = (datetime.datetime.now(tz=CN_TZ) - ft).total_seconds() / 3600.0
            if age_h < ttl_hours:
                return cached
        except Exception:  # noqa: BLE001
            pass
    points = datasources.fetch_valuation_history(index_code, kind)
    stats = core.calc_valuation_stats(points)
    _write_valuation_cache(cache_dir, index_code, kind, stats)
    return stats


def _resolve_ref_price_now(quote: Dict[str, Any], klines: List[Tuple[str, float]], today_str: str) -> float:
    if not klines:
        return float(quote["price"])
    kdate, kclose = klines[-1]
    if kdate >= today_str:
        return float(kclose)
    # 最新日K早于今日（盘中K线尚未落库）：用昨收 × (实时价/昨收) 对齐前复权比例
    return float(kclose) * (1.0 + float(quote.get("today_chg_ratio", 0.0)))


def build_market_one(
    base_dir: str,
    fund_cfg: Dict[str, Any],
    refresh_valuation: bool = True,
    kline_days: int = 1150,
    need_alt: bool = True,
    preloaded_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    today_str = core.today_cn_str()
    kind = fund_cfg.get("valuation_type", "PE")
    out: Dict[str, Any] = {
        "valuation_ok": False,
        "valuation_stale": False,
        "val_val": None,
        "val_pct": None,
        "q20": None, "q50": None, "q80": None,
        "val_date": None,
        "history_years": None,
        "ref_price_now": None,
        "today_chg_ratio": None,
        "fund_nav_latest": None,
        "fund_nav_date": None,
        "sg_status": "未知",
        "alt_suggestion": None,
        "error_msgs": [],
    }

    # 1. 估值
    try:
        st = get_valuation_cached(base_dir, fund_cfg, refresh=refresh_valuation)
        val_date = st.get("val_date")
        stale = False
        if val_date:
            try:
                vd = datetime.datetime.strptime(val_date, "%Y-%m-%d").date()
                td = datetime.datetime.strptime(today_str, "%Y-%m-%d").date()
                if (td - vd).days > int(fund_cfg.get("stale_valuation_days") or 10):
                    stale = True
            except Exception:  # noqa: BLE001
                pass
        out.update({
            "valuation_ok": True,
            "valuation_stale": stale,
            "val_val": st.get("val"),
            "val_pct": st.get("pct"),
            "q20": st.get("q20"), "q50": st.get("q50"), "q80": st.get("q80"),
            "val_date": val_date,
            "history_years": st.get("history_years"),
        })
    except Exception as e:  # noqa: BLE001
        # 兜底尝试直接读本地缓存
        cached = _read_valuation_cache(os.path.join(base_dir, "data", "valuation_cache"), fund_cfg["index_code"], kind)
        if cached:
            val_date = cached.get("val_date")
            stale = True
            try:
                vd = datetime.datetime.strptime(val_date, "%Y-%m-%d").date()
                td = datetime.datetime.strptime(today_str, "%Y-%m-%d").date()
                stale = (td - vd).days > 10
            except Exception:  # noqa: BLE001
                stale = True
            out.update({
                "valuation_ok": not stale,
                "valuation_stale": stale,
                "val_val": cached.get("val"), "val_pct": cached.get("pct"),
                "q20": cached.get("q20"), "q50": cached.get("q50"), "q80": cached.get("q80"),
                "val_date": val_date, "history_years": cached.get("history_years"),
            })
        else:
            out["valuation_ok"] = False
            out["error_msgs"].append(f"估值获取失败: {e}")

    # 2. 参照实时行情（腾讯 qt.gtimg.cn 优先、东财 push2 兜底，用于盘中估算当日净值）
    q_date = None
    q_chg = None
    try:
        tx_sym = fund_cfg.get("quote_tx_symbol", "")
        if preloaded_quotes is not None and tx_sym in preloaded_quotes:
            q = preloaded_quotes[tx_sym]
        else:
            q = datasources.fetch_realtime_quote_auto(tx_sym, fund_cfg.get("quote_secid", ""))
        q_date = q.get("quote_date")
        q_chg = q.get("today_chg_ratio")
        out["quote_date"] = q_date
    except Exception as e:  # noqa: BLE001
        out["error_msgs"].append(f"参照实时行情获取失败: {e}")

    # 3. 基金最新净值与申购状态（含分红历史，用于估算净值与分红因子）
    fcode = fund_cfg.get("fund_code")
    if fcode:
        try:
            nd = datasources.fetch_fund_nav_and_status(fcode, page_size=40)
            out["fund_nav_latest"] = nd["latest_nav"]
            out["fund_nav_date"] = nd["latest_nav_date"]
            out["sg_status"] = nd["sg_status"]
            out["_rows"] = nd.get("rows", [])
        except Exception as e:  # noqa: BLE001
            out["sg_status"] = "查询失败"
            out["error_msgs"].append(f"基金净值/申购状态获取失败: {e}")

    # 对齐净值日期与行情日期计算估算当前净值 est_nav_now
    fnav = out.get("fund_nav_latest")
    fdate = out.get("fund_nav_date")
    est_nav = fnav
    if fnav is not None and q_chg is not None and q_date and fdate and fdate < q_date:
        # 基金最新净值还停在上一交易日，用今日参照实时涨跌推算当日估算净值
        est_nav = fnav * (1.0 + float(q_chg))
    out["est_nav_now"] = round(est_nav, 4) if est_nav else None

    # 若主选暂停申购，查备选基金
    if need_alt and ("暂停" in str(out["sg_status"])) and fund_cfg.get("alt_fund_codes"):
        alt_names = fund_cfg.get("alt_fund_names") or {}
        for ac in fund_cfg["alt_fund_codes"]:
            try:
                ad = datasources.fetch_fund_nav_and_status(ac)
                if "暂停" not in str(ad["sg_status"]):
                    aname = alt_names.get(ac)
                    if not aname:
                        try:
                            aname = datasources.fetch_fund_track_target(ac).get("fund_name") or ac
                        except Exception:  # noqa: BLE001
                            aname = ac
                    out["alt_suggestion"] = {"fund_code": ac, "fund_name": aname, "sg_status": ad["sg_status"]}
                    break
            except Exception:  # noqa: BLE001
                continue
    return out


def settle_with_live_data(store: ledger_mod.LedgerStore, config: Dict[str, Any]) -> Dict[str, Any]:
    """拉有 pending 交易的基金净值，回填份额与锚点。"""
    ledger = store.load()
    pending_codes = list({t["fund_code"] for t in ledger["trades"] if t.get("status") == "PENDING_NAV" and t.get("fund_code")})
    if not pending_codes:
        return {"settled": [], "still_pending": []}

    fund_map = {f["index_code"]: f for f in config.get("funds", [])}
    kline_cache: Dict[str, List[Tuple[str, float]]] = {}

    def fetch_ref_close(quote_secid: Optional[str], target_date: str) -> Optional[float]:
        return None

    pre_nav_cache: Dict[str, Any] = {}
    for fc in pending_codes:
        try:
            pre_nav_cache[fc] = datasources.fetch_fund_nav_and_status(fc, page_size=40)
        except Exception as e:  # noqa: BLE001
            pre_nav_cache[fc] = e

    def do_update_fast(lg):
        def nav_fn(code: str):
            v = pre_nav_cache.get(code)
            if isinstance(v, Exception) or v is None:
                return datasources.fetch_fund_nav_and_status(code)
            return v
        return ledger_mod.settle_pending_trades(lg, nav_fn, fetch_ref_close, config)

    return store.update(do_update_fast, make_backup=False)


def _build_evaluated_list(
    config: Dict[str, Any],
    ledger: Dict[str, Any],
    markets: Dict[str, Dict[str, Any]],
    today_str: str,
) -> List[Dict[str, Any]]:
    derived = ledger_mod.rebuild_derived(config, ledger)
    # 若校准建仓时没指定 anchor_nav，默认取该基金最新正式净值作为锚点
    for key, st in derived.items():
        m = markets.get(key) or {}
        if st["shares"] > 0 and not st.get("last_buy_nav") and m.get("fund_nav_latest"):
            st["last_buy_nav"] = m["fund_nav_latest"]
            st["last_buy_confirm_date"] = m.get("fund_nav_date") or today_str

    held_names_by_group: Dict[str, List[str]] = {}
    name_map = {f["index_code"]: f["name"] for f in config.get("funds", [])}
    for f in config.get("funds", []):
        st = derived.get(f["index_code"], {})
        if st.get("shares", 0) > 1e-6:
            held_names_by_group.setdefault(f["group"], []).append(name_map.get(f["index_code"], f["index_code"]))

    evaluated = []
    for f in config.get("funds", []):
        k = f["index_code"]
        sig = ledger_mod._ensure_sig(ledger, k)  # type: ignore[attr-defined]
        m = dict(markets.get(k) or {})
        if sig.get("dismiss_anchor_nav"):
            anchor_date_for_div = sig.get("dismiss_anchor_date") or today_str
        else:
            anchor_date_for_div = derived.get(k, {}).get("last_buy_confirm_date")
        m["div_factor"] = core.calc_div_factor_since(m.get("_rows") or [], anchor_date_for_div)
        group_holders = held_names_by_group.get(f["group"], [])
        same_group_held = [] if (derived.get(k, {}).get("shares", 0) > 1e-6) else group_holders
        item = core.evaluate_one(f, derived.get(k, {}), sig, m, config, today_str, same_group_held)
        item["pending_signal"] = ledger["signal_state"].get(k, {}).get("pending_signal")
        evaluated.append(item)

    return core.group_members_for_selection(evaluated, config)


def _save_snapshot(base_dir: str, snapshot: Dict[str, Any]) -> None:
    data_dir = os.path.join(base_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    p = os.path.join(data_dir, "latest_snapshot.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False)
    os.replace(tmp, p)


def load_snapshot(base_dir: str) -> Optional[Dict[str, Any]]:
    p = os.path.join(base_dir, "data", "latest_snapshot.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def rebuild_snapshot_local(base_dir: str) -> Dict[str, Any]:
    """
    纯本地重算快照（零网络请求，毫秒级完成）。
    用于记账/忽略/撤销/校准/改配置等本地状态变更后：复用最近快照里的估值与申购状态数据，
    结合最新账本重新计算持仓、成本、浮盈亏、状态文字与同组优先级，立即刷新页面。
    """
    config = load_config(base_dir)
    store = ledger_mod.LedgerStore(base_dir)
    ledger = store.load()
    old_snap = load_snapshot(base_dir) or {}
    today_str = core.today_cn_str()
    now_str = core.now_cn_str()

    # 用旧快照中各标的已有估值/净值字段构造本地 markets（不发起任何网络请求）
    markets: Dict[str, Dict[str, Any]] = {}
    for x in old_snap.get("funds", []):
        markets[x["index_code"]] = {
            "valuation_ok": x.get("valuation_ok", x.get("val_pct") is not None),
            "valuation_stale": x.get("valuation_stale", False),
            "val_val": x.get("val_val"),
            "val_pct": x.get("val_pct"),
            "q20": x.get("q20"), "q50": x.get("q50"), "q80": x.get("q80"),
            "val_date": x.get("val_date"),
            "history_years": x.get("history_years"),
            "est_nav_now": x.get("est_nav"),
            "today_chg_ratio": None,
            "fund_nav_latest": x.get("fund_nav_latest"),
            "fund_nav_date": x.get("fund_nav_date"),
            "sg_status": x.get("sg_status") or "未知",
            "alt_suggestion": x.get("alt_suggestion"),
            "div_factor": 1.0,
        }

    derived = ledger_mod.rebuild_derived(config, ledger)
    ledger_mod.reconcile_states(ledger, derived)
    evaluated = _build_evaluated_list(config, ledger, markets, today_str)
    # 持仓为0时清理旧忽略锚点残留导致的展示异常（_build_evaluated_list 已按 sig 计算，reconcile 已重置）
    summary = core.summarize_portfolio(evaluated)

    snapshot = {
        "generated_at": now_str,
        "today": today_str,
        "mode": old_snap.get("mode") or "local_update",
        "last_local_update_at": now_str,
        "last_market_snapshot_at": old_snap.get("generated_at"),
        "is_trading_day": old_snap.get("is_trading_day", True),
        "trade_day_reason": old_snap.get("trade_day_reason", ""),
        "summary": summary,
        "funds": evaluated,
        "config_view": old_snap.get("config_view") or {
            "drop_pct": config.get("drop_pct", 0.04),
            "buy_max_percentile": config.get("buy_max_percentile", 50),
            "tp_percentile": config.get("tp_percentile", 80),
            "check_time": config.get("check_time", "14:30"),
            "default_tranche_amount": config.get("default_tranche_amount", 1000),
            "default_max_tranches": config.get("default_max_tranches", 10),
            "repeat_unconfirmed_daily": config.get("repeat_unconfirmed_daily", False),
            "pushplus_enabled": config.get("pushplus_enabled", True),
            "tp_batches": config.get("tp_batches", 3),
        },
        "pending_nav_count": sum(1 for t in ledger.get("trades", []) if t.get("status") == "PENDING_NAV"),
    }
    _save_snapshot(base_dir, snapshot)
    return snapshot


def refresh_snapshot(
    base_dir: str,
    refresh_valuation: bool = False,
    check_trading_day: bool = False,
) -> Dict[str, Any]:
    """
    只刷新行情估值与持仓展示快照（不修改 signal_state、不推送），供网页立即刷新或晚间净值回填后调用。
    """
    config = load_config(base_dir)
    store = ledger_mod.LedgerStore(base_dir)
    now_str = core.now_cn_str()
    today_str = core.today_cn_str()

    is_td, td_reason = datasources.is_trading_day_today(today_str) if check_trading_day else (True, "手动刷新")

    # 先尝试净值回填（更新最新持仓成本/份额），但不改信号状态
    try:
        settle_with_live_data(store, config)
    except Exception:  # noqa: BLE001
        pass

    ledger = store.load()
    funds = config.get("funds", [])
    # 只对启用的或持仓中的标的拉实时行情，其余用估值缓存 + 净值（加速页面刷新）
    markets: Dict[str, Dict[str, Any]] = {}
    tasks = list(funds)
    try:
        preloaded = datasources.fetch_tx_quotes_batch([f.get("quote_tx_symbol", "") for f in tasks])
    except Exception:  # noqa: BLE001
        preloaded = {}

    def job(fc):
        m = build_market_one(base_dir, fc, refresh_valuation=refresh_valuation, preloaded_quotes=preloaded)
        return fc["index_code"], m

    results = datasources.parallel_map(job, tasks, max_workers=4)
    failed_tasks = []
    for t, r in zip(tasks, results):
        if isinstance(r, Exception):
            failed_tasks.append((t, r))
        else:
            k, m = r
            markets[k] = m
    # 对失败的标的串行补拉一次，避免瞬时网络/并发抖动导致估值或净值为空
    import time as _time
    for t, err_obj in failed_tasks:
        _time.sleep(0.3)
        try:
            k, m = job(t)
            markets[k] = m
        except Exception:  # noqa: BLE001
            pass

    evaluated = _build_evaluated_list(config, ledger, markets, today_str)
    summary = core.summarize_portfolio(evaluated)
    snapshot = {
        "generated_at": now_str,
        "today": today_str,
        "mode": "refresh",
        "is_trading_day": is_td,
        "trade_day_reason": td_reason,
        "summary": summary,
        "funds": evaluated,
        "config_view": {
            "drop_pct": config.get("drop_pct", 0.04),
            "buy_max_percentile": config.get("buy_max_percentile", 50),
            "tp_percentile": config.get("tp_percentile", 80),
            "check_time": config.get("check_time", "14:30"),
            "default_tranche_amount": config.get("default_tranche_amount", 1000),
            "default_max_tranches": config.get("default_max_tranches", 10),
            "repeat_unconfirmed_daily": config.get("repeat_unconfirmed_daily", False),
            "pushplus_enabled": config.get("pushplus_enabled", True),
            "tp_batches": config.get("tp_batches", 3),
        },
    }
    _save_snapshot(base_dir, snapshot)
    return snapshot


def run_once(
    base_dir: str,
    mode: str = "auto",
    push: bool = True,
    dry_run: bool = False,
    refresh_valuation: bool = True,
) -> Dict[str, Any]:
    """
    执行正式信号检查（跨平台非阻塞文件锁防并发重复）。
    mode='auto'（定时调度默认）：周末/节假日非交易日跳过；同日已正式检查过则跳过。
    mode='manual' / 'baseline'：手动或基线检查，不跳过同日限制（仍受信号去重逻辑约束）。
    """
    if dry_run:
        return _run_once_body(base_dir, mode, push, dry_run, refresh_valuation)
    with ledger_mod.NonBlockingFileLock(os.path.join(base_dir, "data", "run_check.lock")) as chk_lock:
        if not chk_lock.acquired:
            return {"skipped": True, "reason": "另一个检查任务正在执行中（文件锁占用），本次跳过", "date": core.today_cn_str()}
        return _run_once_body(base_dir, mode, push, dry_run, refresh_valuation)


def _run_once_body(
    base_dir: str,
    mode: str,
    push: bool,
    dry_run: bool,
    refresh_valuation: bool,
) -> Dict[str, Any]:
    config = load_config(base_dir)
    store = ledger_mod.LedgerStore(base_dir)
    now_str = core.now_cn_str()
    today_str = core.today_cn_str()

    is_td, td_reason = datasources.is_trading_day_today(today_str)
    if mode == "auto":
        if not is_td:
            return {"skipped": True, "reason": td_reason, "date": today_str}
        lg0 = store.load()
        if lg0.get("meta", {}).get("last_check_date") == today_str:
            return {"skipped": True, "reason": f"今日（{today_str}）已完成正式检查，跳过重复执行", "date": today_str}

    # 1. 先回填已公布净值的 pending 交易（更新买入锚点）
    settle_info = settle_with_live_data(store, config)
    ledger = store.load()
    if dry_run:
        ledger = json.loads(json.dumps(ledger, ensure_ascii=False))

    # 2. 并发拉取所有标的估值与行情（估值刷新）
    markets: Dict[str, Dict[str, Any]] = {}
    try:
        preloaded_q = datasources.fetch_tx_quotes_batch([f.get("quote_tx_symbol", "") for f in config.get("funds", [])])
    except Exception:  # noqa: BLE001
        preloaded_q = {}
    results = datasources.parallel_map(
        lambda fc: (fc["index_code"], build_market_one(base_dir, fc, refresh_valuation=refresh_valuation, preloaded_quotes=preloaded_q)),
        config.get("funds", []), max_workers=4,
    )
    for r in results:
        if not isinstance(r, Exception):
            k, m = r
            markets[k] = m

    # 3. 计算信号并更新待处理状态
    evaluated = _build_evaluated_list(config, ledger, markets, today_str)
    upd = ledger_mod.apply_signal_updates(config, ledger, evaluated, now_str, today_str)

    summary = core.summarize_portfolio(evaluated)
    summary["new_signals_today"] = len(upd["to_notify"])
    snapshot = {
        "generated_at": now_str,
        "today": today_str,
        "mode": mode,
        "is_trading_day": is_td,
        "trade_day_reason": td_reason,
        "summary": summary,
        "funds": evaluated,
        "expired_signals": upd["expired"],
        "config_view": {
            "drop_pct": config.get("drop_pct", 0.04),
            "buy_max_percentile": config.get("buy_max_percentile", 50),
            "tp_percentile": config.get("tp_percentile", 80),
            "check_time": config.get("check_time", "14:30"),
            "default_tranche_amount": config.get("default_tranche_amount", 1000),
            "default_max_tranches": config.get("default_max_tranches", 10),
            "repeat_unconfirmed_daily": config.get("repeat_unconfirmed_daily", False),
            "pushplus_enabled": config.get("pushplus_enabled", True),
            "tp_batches": config.get("tp_batches", 3),
        },
    }

    push_result = None
    to_notify = upd["to_notify"]
    should_push = push and (bool(to_notify) or (mode == "baseline" and bool(settle_info or evaluated)))
    if dry_run:
        should_push = False

    if should_push and config.get("pushplus_enabled", True):
        secrets = load_secrets(base_dir)
        token = secrets.get("pushplus_token", "")
        md = notify.build_signals_markdown(to_notify, upd["expired"], evaluated, now_str, base_url=config.get("public_url") or "")
        if mode == "baseline" and not to_notify:
            title = f"【4%定投】系统已上线 · 基线状态报告"
            ct = config.get("check_time", "14:30")
            md = f"> 4% 定投自动跟踪系统已部署成功！\n\n当前处于盘后基线检查（{now_str}），暂无立即执行的新买卖信号。自下一交易日起，每个交易日 {ct} 自动检查，达到买卖条件才推送提醒（无信号不打扰）。\n\n" + md
        else:
            nb = sum(1 for x in to_notify if x["type"] == "BUY")
            ns = sum(1 for x in to_notify if x["type"] == "SELL_TP")
            parts = []
            if nb:
                parts.append(f"{nb}笔买入")
            if ns:
                parts.append(f"{ns}笔止盈")
            prefix = "盘后基线 · " if mode == "baseline" else ("重复提醒 · " if all(x.get("is_repeat") for x in to_notify) and to_notify else "")
            title = f"【4%定投{prefix}提醒】{' + '.join(parts) or '信号更新'}"
        push_result = notify.send_pushplus(token, title, md)
        if push_result.get("ok"):
            # 直接在内存账本中标记已通知，随后统一一次落盘
            for k, ss_item in ledger.get("signal_state", {}).items():
                ps = ss_item.get("pending_signal")
                if ps and any(x["fund_key"] == k for x in to_notify):
                    ps["notified"] = True
                    ps["last_notified_date"] = today_str
                    for it in evaluated:
                        if it["index_code"] == k:
                            it["pending_signal"] = json.loads(json.dumps(ps, ensure_ascii=False))
        snapshot["push_result"] = push_result
    elif not push:
        snapshot["push_result"] = {"ok": None, "msg": "按参数跳过推送（push=False）"}

    # 4. 持久化账本与快照、报告
    if not dry_run:
        def save_check_state(lg):
            # 用刚计算好的 signal_state（含新 pending_signal）覆盖同步回带锁的最新账本，但要保留 update 内其他新成交
            # 重新基于最新 lg 计算 signal_state 以避免并发覆盖：简单安全起见采用合并（只对本次无新成交的标的写回 pending）
            current_derived = ledger_mod.rebuild_derived(config, lg)
            lg["meta"]["last_check_date"] = today_str
            lg["meta"]["last_check_at"] = now_str
            # 若 lg 在检查期间未发生新成交（trade_id 集合一致），采用本次计算后的 signal_state（含推送标记）
            if {t.get("trade_id") for t in lg.get("trades", [])} == {t.get("trade_id") for t in ledger.get("trades", [])}:
                lg["signal_state"] = ledger["signal_state"]
            ledger_mod.reconcile_states(lg, current_derived)
        store.update(save_check_state, make_backup=False)

        reports_dir = os.path.join(base_dir, "reports")
        os.makedirs(reports_dir, exist_ok=True)
        report_path = os.path.join(reports_dir, f"{today_str}.md")
        md_report = _build_local_report_md(snapshot, settle_info, to_notify, upd["expired"])
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(md_report)

        _save_snapshot(base_dir, snapshot)

    snapshot["skipped"] = False
    snapshot["settle_info"] = settle_info
    snapshot["new_signals"] = to_notify
    return snapshot


def _build_local_report_md(snapshot: Dict[str, Any], settle_info: Dict[str, Any], to_notify: List[Dict[str, Any]], expired: List[Dict[str, Any]]) -> str:
    lines = [
        f"# 4% 定投每日检查报告（{snapshot['today']}）",
        "",
        f"- 生成时间：{snapshot['generated_at']}",
        f"- 交易日判定：{'是' if snapshot['is_trading_day'] else '否'}（{snapshot['trade_day_reason']}）",
        f"- 本次模式：{snapshot['mode']}",
        f"- 净值回填：本次回填 {len(settle_info.get('settled', []))} 笔，仍待确认 {len(settle_info.get('still_pending', []))} 笔",
        f"- 组合概况：持仓 {snapshot['summary']['holding_funds_count']} 只，占用赛道组 {snapshot['summary']['occupied_groups_count']}/{snapshot['summary']['enabled_groups_count']}，估算市值 {snapshot['summary']['total_market_value_est']} 元，浮盈亏 {snapshot['summary']['total_pnl_est']} 元，已实现盈亏 {snapshot['summary']['total_realized_pnl']} 元",
        "",
        f"## 本次新增推送信号（{len(to_notify)}）",
        "",
    ]
    if to_notify:
        for x in to_notify:
            if x["type"] == "BUY":
                lines.append(f"- 买入：**{x['index_name']}（{x['suggest_fund_code']}）** 买 {x['amount']} 元 —— {x['reason']}")
            else:
                lines.append(f"- 止盈：**{x['index_name']}（{x['suggest_fund_code']}）** 卖 {x['suggested_shares']} 份（第{x['batch_no']}/{x['tp_batches']}批） —— {x['reason']}")
    else:
        lines.append("（无新增信号，按设定不推送或仅展示）")
    if expired:
        lines.append("")
        lines.append("## 失效信号提醒")
        for e in expired:
            lines.append(f"- {e['name']}：{e['reason']}")

    lines.append("")
    lines.append("## 全部标的估值与状态一览")
    lines.append("")
    lines.append("| 赛道组 | 指数 | 基金代码 | PE/PB分位 | 区间 | 已用份数 | 浮盈亏% | 状态 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for x in snapshot["funds"]:
        pct_str = f"{x['val_pct']}%" if x.get("val_pct") is not None else "-"
        pnl_str = f"{x['pnl_pct_est']}%" if x.get("pnl_pct_est") is not None else "-"
        lines.append(f"| {x['group_name']} | {x['name']} | {x['fund_code']} | {pct_str} | {x['val_zone']} | {x['tranches_used']}/{x['max_tranches']} | {pnl_str} | {x['status_text']} |")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="4%定投检查引擎")
    parser.add_argument("--base-dir", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--mode", default="auto", choices=["auto", "manual", "baseline"])
    parser.add_argument("--settle-only", action="store_true", help="仅回填确认净值并刷新页面快照，不发推送")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    os.chdir(args.base_dir)
    if args.settle_only:
        try:
            settle_with_live_data(ledger_mod.LedgerStore(args.base_dir), load_config(args.base_dir))
        except Exception as e:  # noqa: BLE001
            print(f"净值回填异常（继续刷新快照）: {e}", file=sys.stderr)
        snap = refresh_snapshot(args.base_dir, refresh_valuation=False)
        print(f"[{snap['generated_at']}] settle-only 完成，持仓 {snap['summary']['holding_funds_count']} 只")
        return 0

    snap = run_once(args.base_dir, mode=args.mode, push=not args.no_push, dry_run=args.dry_run)
    if snap.get("skipped"):
        print(f"[{core.now_cn_str()}] 跳过检查：{snap.get('reason')}")
        return 0
    pr = snap.get("push_result")
    print(f"[{snap['generated_at']}] 检查完成（模式 {args.mode}），新增信号 {len(snap.get('new_signals', []))} 个，推送结果: {pr}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
