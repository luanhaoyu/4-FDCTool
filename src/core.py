# -*- coding: utf-8 -*-
"""
纯函数策略核心：估值分位计算、区间判断、4% 定投买卖与互斥信号评估。
不访问网络、不读写文件，便于单元测试与回测复用。
"""
from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional, Tuple

CN_TZ = datetime.timezone(datetime.timedelta(hours=8), name="CST")


def ts_to_date(ts_ms: int) -> str:
    return datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=CN_TZ).strftime("%Y-%m-%d")


def now_cn_str() -> str:
    return datetime.datetime.now(tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def today_cn_str() -> str:
    return datetime.datetime.now(tz=CN_TZ).strftime("%Y-%m-%d")


def calc_div_factor_since(rows: List[Dict[str, Any]], anchor_date: Optional[str]) -> float:
    """
    根据净值历史（含 div 分红金额与相邻日净值）计算自 anchor_date 之后的现金分红除息复权因子。
    例如 1.0 元分红 0.05 后净值 0.95：因子 = 0.95/1.0 = 0.95，将原锚点 1.0 调整为 0.95，避免现金分红造成假跌 4%。
    rows: [{"date": "YYYY-MM-DD", "nav": float, "div": float}, ...] 任意顺序。
    """
    if not anchor_date or not rows:
        return 1.0
    sr = sorted(rows, key=lambda r: r["date"])
    factor = 1.0
    for i, r in enumerate(sr):
        if r["date"] <= anchor_date:
            continue
        div = float(r.get("div") or 0.0)
        if div <= 0:
            continue
        if i > 0 and sr[i - 1]["nav"] > 0:
            pre_nav = float(sr[i - 1]["nav"])
            ratio = (pre_nav - div) / pre_nav
            if 0.3 < ratio < 1.0:
                factor *= ratio
    return round(factor, 8)


def quantile(sorted_vals: List[float], q: float) -> float:
    """线性插值分位数，q in [0, 1]。"""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def calc_valuation_stats(points: List[Tuple[int, float]]) -> Dict[str, Any]:
    """
    points: [(ts_ms, val), ...] 估值历史序列。
    返回最新估值、近窗口分位、20/50/80 分位线数值、样本点数与年数、最新数据日期。
    """
    clean = sorted([(int(t), float(v)) for t, v in points if v is not None and float(v) > 0], key=lambda x: x[0])
    if not clean:
        raise ValueError("估值历史序列为空")
    vals = [v for _, v in clean]
    svals = sorted(vals)
    last = vals[-1]
    n = len(vals)
    pct = sum(1 for v in vals if v <= last) / n * 100.0
    # 历史年数：优先用首尾时间跨度（精确反映时间窗口），点数/52 作为辅助
    span_days = max(0.0, (clean[-1][0] - clean[0][0]) / 86400000.0)
    years_by_span = span_days / 365.25 if span_days > 30 else n / 52.0
    return {
        "val": round(last, 4),
        "pct": round(pct, 2),
        "q20": round(quantile(svals, 0.20), 4),
        "q50": round(quantile(svals, 0.50), 4),
        "q80": round(quantile(svals, 0.80), 4),
        "n": n,
        "history_years": round(years_by_span, 2),
        "val_date": ts_to_date(clean[-1][0]),
        "series": [[ts_to_date(t), v] for t, v in clean],
    }


def valuation_zone(pct: Optional[float], buy_max: float, tp_pct: float) -> Tuple[str, str]:
    """返回 (区间中文名, 颜色标识 green/lightgreen/orange/red/gray)。"""
    if pct is None:
        return ("未知", "gray")
    if pct < 20.0:
        return ("低估", "green")
    if pct <= buy_max:
        return ("合理偏低", "lightgreen")
    if pct <= tp_pct:
        return ("合理偏高", "orange")
    return ("高估", "red")


def _fmt_nav(v: Optional[float]) -> str:
    return f"{v:.4f}" if v is not None else "-"


def evaluate_one(
    cfg_fund: Dict[str, Any],
    derived: Dict[str, Any],
    sig: Dict[str, Any],
    m: Dict[str, Any],
    global_cfg: Dict[str, Any],
    today_str: str,
    same_group_held_names: List[str],
) -> Dict[str, Any]:
    drop_pct = float(global_cfg.get("drop_pct", 0.04))
    buy_max = float(global_cfg.get("buy_max_percentile", 50.0))
    tp_pct = float(global_cfg.get("tp_percentile", 80.0))
    tp_batches = int(global_cfg.get("tp_batches", 3))

    tranche_amount = float(cfg_fund.get("tranche_amount") or global_cfg.get("default_tranche_amount", 1000))
    max_tranches = int(cfg_fund.get("max_tranches") or global_cfg.get("default_max_tranches", 10))

    val_ok = bool(m.get("valuation_ok", False)) and not m.get("valuation_stale", False)
    val_pct = m.get("val_pct") if m.get("val_pct") is not None else None
    zone, zone_color = valuation_zone(val_pct, buy_max, tp_pct)

    shares = float(derived.get("shares", 0.0))
    cost = float(derived.get("cost", 0.0))
    avg_cost = (cost / shares) if shares > 1e-9 else 0.0
    tranches_used = int(derived.get("tranches_used", 0))
    realized_pnl = float(derived.get("realized_pnl", 0.0))

    ref_now = m.get("ref_price_now")
    ref_chg_today = m.get("today_chg_ratio")
    fund_nav_latest = m.get("fund_nav_latest")

    # 有效观察锚点：纯净值锚点（忽略信号后采用忽略时估算净值，否则采用上次确认买入净值）
    div_factor = float(m.get("div_factor") or 1.0)
    if sig.get("dismiss_anchor_nav"):
        base_anchor_nav = float(sig["dismiss_anchor_nav"])
    else:
        base_anchor_nav = float(derived["last_buy_nav"]) if derived.get("last_buy_nav") else None
    eff_anchor_nav = (base_anchor_nav * div_factor) if base_anchor_nav else None

    # 估算当前净值：m 中已按净值日期与行情日期对齐处理（若同日则不重复乘今日涨跌）
    est_nav = m.get("est_nav_now") or (float(fund_nav_latest) if fund_nav_latest else None)
    if not est_nav and eff_anchor_nav:
        est_nav = eff_anchor_nav

    drop_since_anchor = None
    next_buy_trigger_nav = None
    if eff_anchor_nav and est_nav:
        drop_since_anchor = (est_nav / float(eff_anchor_nav)) - 1.0
        next_buy_trigger_nav = float(eff_anchor_nav) * (1.0 - drop_pct)

    mv_est = (shares * est_nav) if (shares > 0 and est_nav) else (cost if shares > 0 else 0.0)
    pnl_est = (mv_est - cost) if shares > 0 else 0.0
    pnl_pct_est = ((est_nav / avg_cost) - 1.0) if (avg_cost > 0 and est_nav) else None

    sg_status = m.get("sg_status") or "未知"
    sg_paused = "暂停" in sg_status
    alt = m.get("alt_suggestion")  # {"fund_code":..,"fund_name":..,"sg_status":..} or None

    suggest_fund_code = cfg_fund.get("fund_code") or ""
    suggest_fund_name = cfg_fund.get("fund_name") or ""
    switch_note = ""
    if sg_paused:
        if alt and alt.get("fund_code") and "暂停" not in (alt.get("sg_status") or "暂停"):
            suggest_fund_code = alt["fund_code"]
            suggest_fund_name = alt.get("fund_name") or suggest_fund_name
            switch_note = f"（主选基金{sg_status}，已自动切换至备选基金）"
        else:
            suggest_fund_code = cfg_fund.get("fund_code") or ""

    pending_signal = sig.get("pending_signal")
    enabled = bool(cfg_fund.get("enabled", True))
    signal_ready = bool(cfg_fund.get("signal_ready", False))
    observation_group = bool(cfg_fund.get("observation_group", False))

    candidate = None
    status_text = ""
    effective_tp_active = False
    batch_no = 0

    if not enabled:
        status_text = "观察池·未开启提醒" if observation_group else "已停用提醒"
    elif not signal_ready:
        status_text = "仅展示估值·未配置核验基金"
    else:
        tp_active_saved = bool(sig.get("tp_active"))
        if shares > 1e-6 and (tp_active_saved or (val_ok and val_pct is not None and val_pct > tp_pct)):
            effective_tp_active = True
            done_batches = int(sig.get("tp_batches_confirmed", 0))
            batch_no = done_batches + 1
            rem = tp_batches - done_batches
            if rem <= 1:
                sug_shares = round(shares, 2)
            else:
                sug_shares = round(shares / rem, 2)
                if sug_shares <= 0:
                    sug_shares = round(shares, 2)
            pct_str = f"{val_pct:.2f}%" if val_pct is not None else "未知"
            if not tp_active_saved:
                reason = f"估值分位 {pct_str} 突破 {tp_pct:.0f}% 红线，启动分 {tp_batches} 批止盈（第 1 批）"
                status_text = f"触发高估止盈 · 第 1/{tp_batches} 批"
            else:
                reason = f"分批止盈计划执行中，当前第 {batch_no} 批（估值分位 {pct_str}）"
                status_text = f"止盈进行中 · 第 {batch_no} 批"
            candidate = {
                "type": "SELL_TP",
                "suggested_shares": sug_shares,
                "amount_est": round(sug_shares * (est_nav or 0.0), 2),
                "batch_no": batch_no,
                "tp_batches": tp_batches,
                "is_first_batch": not tp_active_saved,
                "suggest_fund_code": cfg_fund.get("fund_code") or "",
                "suggest_fund_name": cfg_fund.get("fund_name") or "",
                "reason": reason,
            }
        elif shares <= 1e-6:
            # 空仓：首仓判断（份数展示归零）
            tranches_used = 0
            if same_group_held_names:
                status_text = f"互斥锁定·同组已持 {'、'.join(same_group_held_names)}"
            else:
                snooze_until = sig.get("first_buy_snooze_until") or ""
                snooze_pct = sig.get("first_buy_snooze_pct")
                in_snooze = False
                if snooze_until and today_str < snooze_until:
                    in_snooze = True
                    # 若估值分位比忽略时又大幅下降（>=5个百分点），提前解除冷静期
                    if val_ok and snooze_pct is not None and val_pct <= float(snooze_pct) - 5.0:
                        in_snooze = False
                if in_snooze:
                    status_text = f"首仓信号已忽略·冷却至 {snooze_until}（或估值再降5%）"
                elif not val_ok:
                    status_text = "估值数据异常/陈旧·暂停首仓信号"
                elif val_pct is not None and val_pct <= buy_max:
                    if sg_paused and not switch_note:
                        status_text = f"估值达标但基金暂停申购（{sg_status}）"
                    else:
                        status_text = f"满足首仓条件（{zone}）"
                        if sg_status == "查询失败":
                            sg_warn = "（申购状态暂未查到，下单前请在天天基金确认）"
                        elif sg_status != "开放申购":
                            sg_warn = f"（申购提示：{sg_status}，注意单日限额）"
                        else:
                            sg_warn = ""
                        candidate = {
                            "type": "BUY",
                            "is_first_buy": True,
                            "amount": tranche_amount,
                            "suggested_shares": 0,
                            "suggest_fund_code": suggest_fund_code,
                            "suggest_fund_name": suggest_fund_name,
                            "reason": f"估值处于{zone}（分位 {val_pct:.2f}% ≤ {buy_max:.0f}%），开启第 1 份建仓{switch_note}{sg_warn}",
                        }
                else:
                    status_text = f"{zone}（{val_pct:.2f}%）·等待估值回到 {buy_max:.0f}% 以下"
        else:
            # 持仓中：加仓判断
            if tranches_used >= max_tranches:
                status_text = f"已达 {max_tranches} 份上限·持有等止盈"
            elif not val_ok:
                status_text = "估值数据异常/陈旧·暂停加仓信号"
            elif val_pct is not None and val_pct > buy_max:
                if drop_since_anchor is not None and drop_since_anchor <= -drop_pct + 1e-9:
                    status_text = "跌幅已达标但估值超灰线·纪律不买"
                else:
                    status_text = f"{zone}·只持有不买"
            else:
                if drop_since_anchor is not None and drop_since_anchor <= -drop_pct + 1e-9:
                    if sg_paused and not switch_note:
                        status_text = "跌幅达标但基金暂停申购"
                    else:
                        status_text = "满足 4% 加仓条件"
                        if sg_status == "查询失败":
                            sg_warn = "（申购状态暂未查到，下单前请在天天基金确认）"
                        elif sg_status != "开放申购":
                            sg_warn = f"（申购提示：{sg_status}，注意单日限额）"
                        else:
                            sg_warn = ""
                        candidate = {
                            "type": "BUY",
                            "is_first_buy": False,
                            "amount": tranche_amount,
                            "suggested_shares": 0,
                            "drop_since_anchor": drop_since_anchor,
                            "suggest_fund_code": suggest_fund_code,
                            "suggest_fund_name": suggest_fund_name,
                            "reason": f"较买入锚点累计跌幅 {abs(drop_since_anchor) * 100:.2f}%（≥4%），估值{zone}（{val_pct:.2f}%）{switch_note}{sg_warn}",
                        }
                else:
                    more_pct = None
                    if drop_since_anchor is not None and (1 + drop_since_anchor) > 0:
                        more_pct = abs(((1.0 - drop_pct) / (1.0 + drop_since_anchor)) - 1.0) * 100.0
                    if more_pct is not None:
                        status_text = f"持有等待·较现价再跌 {more_pct:.2f}% 触发加仓（{zone}）"
                    else:
                        status_text = f"{zone}·持有等待"

    out = {
        "index_code": cfg_fund["index_code"],
        "name": cfg_fund["name"],
        "group": cfg_fund["group"],
        "group_name": cfg_fund.get("group_name", ""),
        "priority": cfg_fund.get("priority", 99),
        "enabled": enabled,
        "signal_ready": signal_ready,
        "observation_group": observation_group,
        "valuation_type": cfg_fund.get("valuation_type", "PE"),
        "val_val": m.get("val_val"),
        "val_pct": val_pct,
        "val_zone": zone,
        "zone_color": zone_color,
        "q20": m.get("q20"),
        "q50": m.get("q50"),
        "q80": m.get("q80"),
        "val_date": m.get("val_date"),
        "history_years": m.get("history_years"),
        "history_relaxed": bool(cfg_fund.get("history_relaxed", False)),
        "valuation_ok": val_ok,
        "valuation_stale": bool(m.get("valuation_stale", False)),
        "ref_price_now": ref_now,
        "shares": round(shares, 4),
        "avg_cost": round(avg_cost, 4) if avg_cost else 0,
        "cost": round(cost, 2),
        "est_nav": round(est_nav, 4) if est_nav else None,
        "fund_nav_latest": fund_nav_latest,
        "fund_nav_date": m.get("fund_nav_date"),
        "market_value_est": round(mv_est, 2),
        "pnl_est": round(pnl_est, 2) if shares > 0 else 0.0,
        "pnl_pct_est": round(pnl_pct_est * 100, 2) if pnl_pct_est is not None else None,
        "realized_pnl": round(realized_pnl, 2),
        "tranches_used": tranches_used,
        "max_tranches": max_tranches,
        "tranche_amount": tranche_amount,
        "last_buy_nav": derived.get("last_buy_nav"),
        "last_buy_confirm_date": derived.get("last_buy_confirm_date"),
        "anchor_nav": round(eff_anchor_nav, 4) if eff_anchor_nav else None,
        "anchor_ref_price": None,
        "drop_since_anchor_pct": round(drop_since_anchor * 100, 2) if drop_since_anchor is not None else None,
        "next_buy_trigger_nav": round(next_buy_trigger_nav, 4) if next_buy_trigger_nav else None,
        "tp_active": effective_tp_active or (shares > 1e-6 and bool(sig.get("tp_active"))),
        "tp_batches_done": int(sig.get("tp_batches_confirmed", 0)),
        "tp_batches_total": tp_batches,
        "fund_code": cfg_fund.get("fund_code") or "",
        "fund_name": cfg_fund.get("fund_name") or "",
        "alt_fund_codes": cfg_fund.get("alt_fund_codes") or [],
        "sg_status": sg_status,
        "alt_suggestion": alt,
        "status_text": status_text,
        "candidate_signal": candidate,
        "pending_signal": pending_signal,
        "quote_secid": cfg_fund.get("quote_secid"),
        "track_target": cfg_fund.get("track_target", ""),
    }
    return out


def group_members_for_selection(evaluated: List[Dict[str, Any]], global_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    对候选建仓信号做「同赛道组只推荐 1 只代表」去重。
    - 加仓信号（已有持仓）不参与组内互斥去重（本来就是持仓标的自身触发）。
    - 新建仓信号（is_first_buy=True）：同组多只满足时只保留 priority 最小的 1 只，其余标记 suppressed_by_group=True。
    """
    best_new_by_group: Dict[str, Dict[str, Any]] = {}
    for item in evaluated:
        cand = item.get("candidate_signal")
        if cand and cand["type"] == "BUY" and cand.get("is_first_buy"):
            g = item["group"]
            cur_best = best_new_by_group.get(g)
            if cur_best is None or (item.get("priority", 99), item["index_code"]) < (cur_best.get("priority", 99), cur_best["index_code"]):
                best_new_by_group[g] = item

    for item in evaluated:
        item["suppressed_by_group"] = False
        cand = item.get("candidate_signal")
        if cand and cand["type"] == "BUY" and cand.get("is_first_buy"):
            best = best_new_by_group.get(item["group"])
            if best is not None and best["index_code"] != item["index_code"]:
                # 同组已有更优先代表，不重复发新建仓信号（仅展示为同组备选）
                item["suppressed_by_group"] = True
                item["status_text"] = f"同组备选（优先推荐 {best['name']}）"
                item["candidate_signal"] = None
    return evaluated


def summarize_portfolio(evaluated: List[Dict[str, Any]]) -> Dict[str, Any]:
    holding_items = [x for x in evaluated if x["shares"] > 1e-6]
    total_mv = round(sum(x["market_value_est"] for x in holding_items), 2)
    total_cost = round(sum(x["cost"] for x in holding_items), 2)
    total_pnl = round(sum(x["pnl_est"] for x in holding_items), 2)
    total_realized = round(sum(x["realized_pnl"] for x in evaluated), 2)
    occupied_groups = sorted({x["group"] for x in holding_items})
    enabled_groups = sorted({x["group"] for x in evaluated if x["enabled"]})
    pending_count = sum(1 for x in evaluated if x.get("pending_signal"))
    return {
        "total_market_value_est": total_mv,
        "total_cost": total_cost,
        "total_pnl_est": total_pnl,
        "total_pnl_pct_est": round(total_pnl / total_cost * 100, 2) if total_cost > 0 else None,
        "total_realized_pnl": total_realized,
        "holding_funds_count": len(holding_items),
        "occupied_groups_count": len(occupied_groups),
        "occupied_groups": occupied_groups,
        "enabled_groups_count": len(enabled_groups),
        "pending_signals_count": pending_count,
        "enabled_funds_count": sum(1 for x in evaluated if x["enabled"]),
        "ready_funds_count": sum(1 for x in evaluated if x["signal_ready"]),
        "total_funds_count": len(evaluated),
    }
