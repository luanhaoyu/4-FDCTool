# -*- coding: utf-8 -*-
"""
账本与状态管理：成交流水事件溯源重放、信号去重/防失效、净值回填、原子写与备份、跨平台文件锁。
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import shutil
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional

try:
    import fcntl  # type: ignore
except ImportError:  # Windows 本地测试环境无 fcntl
    fcntl = None

try:
    import msvcrt  # type: ignore
except ImportError:
    msvcrt = None


class NonBlockingFileLock:
    """
    跨平台非阻塞排他文件锁：用于防止 crontab 与内置调度器、手动触发之间并发执行正式检查。
    获取不到锁时 acquired=False 立即返回，不阻塞。
    """

    def __init__(self, path: str):
        self.path = path
        self.fh = None
        self.acquired = False

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fh = open(self.path, "a+b")
        try:
            if fcntl is not None:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.acquired = True
            elif msvcrt is not None:
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
                self.acquired = True
            else:
                self.acquired = True
        except (OSError, IOError):
            self.acquired = False
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.fh is not None:
            if self.acquired:
                try:
                    if fcntl is not None:
                        fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        self.fh.seek(0)
                        msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
            self.fh.close()
            self.fh = None

from .core import now_cn_str, today_cn_str

CN_TZ = datetime.timezone(datetime.timedelta(hours=8), name="CST")
_THREAD_LOCK = threading.RLock()


def default_sig_state() -> Dict[str, Any]:
    return {
        "pending_signal": None,
        "dismiss_anchor_nav": None,
        "dismiss_anchor_ref_price": None,
        "dismiss_anchor_date": None,
        "first_buy_snooze_until": None,
        "first_buy_snooze_pct": None,
        "tp_active": False,
        "tp_batches_confirmed": 0,
    }


def new_ledger() -> Dict[str, Any]:
    return {
        "version": 1,
        "trades": [],
        "signal_state": {},
        "meta": {
            "created_at": now_cn_str(),
            "last_check_date": None,
            "last_check_at": None,
        },
    }


def _ensure_sig(ledger: Dict[str, Any], fund_key: str) -> Dict[str, Any]:
    ss = ledger.setdefault("signal_state", {})
    if fund_key not in ss or not isinstance(ss[fund_key], dict):
        ss[fund_key] = default_sig_state()
    else:
        for k, v in default_sig_state().items():
            ss[fund_key].setdefault(k, v)
    return ss[fund_key]


def _reset_round_state(st: Dict[str, Any]) -> None:
    st["shares"] = 0.0
    st["cost"] = 0.0
    st["tranches_used"] = 0
    st["last_buy_nav"] = None
    st["last_buy_confirm_date"] = None
    st["last_buy_ref_price"] = None


def rebuild_derived(config: Dict[str, Any], ledger: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """按 seq 顺序重放成交流水，重算每个标的的持仓、成本、份数、锚点与已实现盈亏。"""
    keys = [f["index_code"] for f in config.get("funds", [])]
    for t in ledger.get("trades", []):
        k = t.get("fund_key")
        if k and k not in keys:
            keys.append(k)

    states: Dict[str, Dict[str, Any]] = {}
    for k in keys:
        states[k] = {
            "shares": 0.0,
            "cost": 0.0,
            "tranches_used": 0,
            "last_buy_nav": None,
            "last_buy_confirm_date": None,
            "last_buy_ref_price": None,
            "realized_pnl": 0.0,
            "round_id": 1,
            "pending_buy_amount": 0.0,
            "total_buy_amount": 0.0,
        }

    trades = sorted(ledger.get("trades", []), key=lambda t: (t.get("seq", 0), t.get("trade_id", "")))
    for t in trades:
        k = t.get("fund_key")
        if not k:
            continue
        st = states.setdefault(k, {
            "shares": 0.0, "cost": 0.0, "tranches_used": 0,
            "last_buy_nav": None, "last_buy_confirm_date": None, "last_buy_ref_price": None,
            "realized_pnl": 0.0, "round_id": 1, "pending_buy_amount": 0.0, "total_buy_amount": 0.0,
        })
        kind = t.get("kind")
        if kind == "BUY":
            s = float(t.get("shares") or 0.0)
            amt = float(t.get("amount") or 0.0)
            st["shares"] += s
            st["cost"] += amt
            st["tranches_used"] += 1
            st["total_buy_amount"] += amt
            if t.get("status") != "SETTLED":
                st["pending_buy_amount"] += amt
            if t.get("status") == "SETTLED" and t.get("nav"):
                st["last_buy_nav"] = float(t["nav"])
                st["last_buy_confirm_date"] = t.get("confirm_nav_date") or t.get("order_date")
                st["last_buy_ref_price"] = t.get("anchor_ref_price")
        elif kind == "SELL":
            if st["shares"] <= 1e-9:
                continue
            s_req = float(t.get("shares") or 0.0)
            s = min(s_req, st["shares"])
            avg_cost = st["cost"] / st["shares"] if st["shares"] > 0 else 0.0
            amt = t.get("amount")
            amt_f = float(amt) if amt is not None else s * float(t.get("nav") or avg_cost)
            st["realized_pnl"] += (amt_f - s * avg_cost)
            st["shares"] -= s
            st["cost"] = max(0.0, st["cost"] - s * avg_cost)
            if st["shares"] < 0.01:
                st["round_id"] += 1
                _reset_round_state(st)
        elif kind == "CALIBRATE":
            target_shares = float(t.get("target_shares") or 0.0)
            target_cost = float(t.get("target_cost") or 0.0)
            had_pos = st["shares"] > 1e-6 or st["tranches_used"] > 0
            if target_shares <= 1e-6:
                if had_pos:
                    st["round_id"] += 1
                _reset_round_state(st)
            else:
                if not had_pos:
                    st["tranches_used"] = int(t.get("tranches_override") or 1)
                if t.get("tranches_override") is not None:
                    st["tranches_used"] = int(t["tranches_override"])
                st["shares"] = target_shares
                st["cost"] = max(0.0, target_cost)
                if t.get("anchor_nav"):
                    st["last_buy_nav"] = float(t["anchor_nav"])
                    st["last_buy_confirm_date"] = t.get("confirm_nav_date") or t.get("order_date")
                    if t.get("anchor_ref_price"):
                        st["last_buy_ref_price"] = float(t["anchor_ref_price"])
                if st["last_buy_nav"] is None:
                    avg_cost = st["cost"] / st["shares"] if st["shares"] > 0 else 0.0
                    st["last_buy_nav"] = round(avg_cost, 4) if avg_cost else None
                    st["last_buy_confirm_date"] = t.get("confirm_nav_date") or t.get("order_date")

    for k, st in states.items():
        st["shares"] = round(st["shares"], 4) if abs(st["shares"]) > 1e-9 else 0.0
        st["cost"] = round(st["cost"], 2)
        st["realized_pnl"] = round(st["realized_pnl"], 2)
        st["avg_cost"] = round(st["cost"] / st["shares"], 4) if st["shares"] > 0 else 0.0
        if st["shares"] > 0 and not st["last_buy_nav"]:
            st["last_buy_nav"] = st["avg_cost"]
    return states


def reconcile_states(ledger: Dict[str, Any], derived: Dict[str, Dict[str, Any]]) -> None:
    """让 signal_state 与实际持仓保持一致（如清仓自动结束止盈）。"""
    for k, st in derived.items():
        sig = _ensure_sig(ledger, k)
        if st["shares"] <= 1e-6:
            sig["tp_active"] = False
            sig["tp_batches_confirmed"] = 0
            sig["dismiss_anchor_nav"] = None
            sig["dismiss_anchor_ref_price"] = None
            sig["dismiss_anchor_date"] = None
            ps = sig.get("pending_signal")
            if ps and (ps.get("type") == "SELL_TP" or not ps.get("is_first_buy")):
                sig["pending_signal"] = None


def apply_signal_updates(
    config: Dict[str, Any],
    ledger: Dict[str, Any],
    evaluated: List[Dict[str, Any]],
    now_str: str,
    today_str: str,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    根据本次纯函数计算出的 candidate_signal 更新 signal_state（pending_signal、tp_active 等），
    返回 {"to_notify": [...], "expired": [...]}：
      - 新出现且未通知过的信号进入 to_notify；
      - 已存在但未处理的信号默认不重复通知（由 config.repeat_unconfirmed_daily 控制是否重复提醒）；
      - 买入信号若条件已失效（价格回升或估值超标）自动清理并放入 expired 提示。
    """
    repeat_daily = bool(config.get("repeat_unconfirmed_daily", False))
    to_notify: List[Dict[str, Any]] = []
    expired: List[Dict[str, Any]] = []

    for item in evaluated:
        key = item["index_code"]
        sig = _ensure_sig(ledger, key)
        cand = item.get("candidate_signal")
        old = sig.get("pending_signal")

        # 同步止盈激活状态
        if item.get("shares", 0) > 1e-6 and item.get("tp_active"):
            if not sig.get("tp_active"):
                sig["tp_active"] = True
                sig["tp_batches_confirmed"] = 0
        elif item.get("shares", 0) <= 1e-6:
            sig["tp_active"] = False
            sig["tp_batches_confirmed"] = 0

        # 停用或未配基金：清空待处理信号，不推提醒
        if not item.get("enabled") or not item.get("signal_ready"):
            sig["pending_signal"] = None
            continue

        # 清理已失效的旧买入信号（如价格回升不满足4%跌幅、估值升破50%、或互斥规则已变化）
        if old and old.get("type") == "BUY" and not cand:
            # 如果候选仍存在但被同组去重抑制，保留原 pending 还是清掉？
            # 若 suppressed_by_group=True 说明同组有优先标的在推，为避免混乱也清理未处理的备选信号
            expired.append({
                "index_code": key, "name": item["name"], "fund_name": item.get("fund_name"),
                "type": "BUY", "reason": "当前已不再满足买入条件（价格回升或估值升高），原买入建议自动失效，请勿追高",
                "signal_date": old.get("signal_date"),
            })
            sig["pending_signal"] = None
            old = None
        elif old and old.get("type") == "SELL_TP" and not item.get("tp_active"):
            sig["pending_signal"] = None
            old = None

        if cand:
            # 给候选信号附上基金代码名称（优先使用候选推荐的交易基金）
            cand_fund_code = cand.get("suggest_fund_code") or item.get("fund_code")
            cand_fund_name = cand.get("suggest_fund_name") or item.get("fund_name")
            if old and old.get("type") == cand["type"]:
                # 沿用原有 pending 状态，更新最新建议份额与参考价
                old["suggested_shares"] = cand.get("suggested_shares", old.get("suggested_shares"))
                old["amount_est"] = cand.get("amount_est", old.get("amount_est"))
                old["amount"] = cand.get("amount", old.get("amount"))
                old["batch_no"] = cand.get("batch_no", old.get("batch_no"))
                old["reason"] = cand.get("reason", old.get("reason"))
                old["cur_ref_price"] = item.get("ref_price_now")
                old["cur_est_nav"] = item.get("est_nav")
                old["last_seen_at"] = now_str
                old["suggest_fund_code"] = cand_fund_code
                old["suggest_fund_name"] = cand_fund_name
                item["pending_signal"] = copy.deepcopy(old)
                if repeat_daily and old.get("last_notified_date") != today_str:
                    to_notify.append(_notify_view(item, old, is_repeat=True))
                continue
            else:
                ps = copy.deepcopy(cand)
                ps.update({
                    "signal_date": today_str,
                    "created_at": now_str,
                    "last_seen_at": now_str,
                    "notified": False,
                    "ref_nav": item.get("est_nav"),
                    "ref_price": item.get("ref_price_now"),
                    "suggest_fund_code": cand_fund_code,
                    "suggest_fund_name": cand_fund_name,
                    "fund_key": key,
                    "fund_name": cand_fund_name,
                    "index_name": item["name"],
                    "val_pct": item.get("val_pct"),
                    "val_zone": item.get("val_zone"),
                    "valuation_type": item.get("valuation_type"),
                    "drop_since_anchor_pct": item.get("drop_since_anchor_pct"),
                })
                sig["pending_signal"] = ps
                item["pending_signal"] = copy.deepcopy(ps)
                to_notify.append(_notify_view(item, ps, is_repeat=False))
                continue

        item["pending_signal"] = copy.deepcopy(sig.get("pending_signal"))

    return {"to_notify": to_notify, "expired": expired}


def _notify_view(item: Dict[str, Any], ps: Dict[str, Any], is_repeat: bool) -> Dict[str, Any]:
    return {
        "fund_key": item["index_code"],
        "index_name": item["name"],
        "type": ps["type"],
        "is_repeat": is_repeat,
        "signal_date": ps.get("signal_date"),
        "amount": ps.get("amount"),
        "suggested_shares": ps.get("suggested_shares"),
        "amount_est": ps.get("amount_est"),
        "batch_no": ps.get("batch_no"),
        "tp_batches": ps.get("tp_batches"),
        "suggest_fund_code": ps.get("suggest_fund_code") or item.get("fund_code"),
        "suggest_fund_name": ps.get("suggest_fund_name") or item.get("fund_name"),
        "val_pct": item.get("val_pct"),
        "val_zone": item.get("val_zone"),
        "valuation_type": item.get("valuation_type"),
        "est_nav": item.get("est_nav"),
        "drop_since_anchor_pct": item.get("drop_since_anchor_pct"),
        "sg_status": item.get("sg_status"),
        "reason": ps.get("reason"),
        "is_first_buy": ps.get("is_first_buy"),
    }


def add_trade(
    ledger: Dict[str, Any],
    kind: str,
    fund_key: str,
    fund_code: str,
    fund_name: str,
    amount: float,
    shares: float,
    confirm_nav_date: str,
    order_date: Optional[str] = None,
    order_time: Optional[str] = None,
    nav: Optional[float] = None,
    shares_locked: bool = False,
    anchor_ref_price: Optional[float] = None,
    status: str = "SETTLED",
    advance_tp: bool = False,
    is_tp: bool = False,
    idempotency_key: Optional[str] = None,
    note: str = "",
) -> Dict[str, Any]:
    if idempotency_key:
        for t in ledger["trades"]:
            if t.get("idempotency_key") == idempotency_key:
                return t  # 幂等去重：直接返回原记录
    max_seq = max([int(t.get("seq", 0)) for t in ledger["trades"]] or [0])
    now_str = now_cn_str()
    t = {
        "trade_id": uuid.uuid4().hex,
        "idempotency_key": idempotency_key or uuid.uuid4().hex,
        "seq": max_seq + 1,
        "kind": kind,
        "fund_key": fund_key,
        "fund_code": fund_code,
        "fund_name": fund_name,
        "amount": round(float(amount), 2),
        "shares": float(shares) if shares is not None else 0.0,
        "shares_locked": bool(shares_locked),
        "nav": float(nav) if nav is not None else None,
        "status": status,
        "order_date": order_date or now_str[:10],
        "order_time": order_time or now_str[11:16],
        "confirm_nav_date": confirm_nav_date,
        "anchor_ref_price": anchor_ref_price,
        "advance_tp": bool(advance_tp),
        "is_tp": bool(is_tp),
        "created_at": now_str,
        "note": note or "",
    }
    ledger["trades"].append(t)

    sig = _ensure_sig(ledger, fund_key)
    sig["pending_signal"] = None
    sig["dismiss_anchor_nav"] = None
    sig["dismiss_anchor_ref_price"] = None
    sig["dismiss_anchor_date"] = None
    sig["first_buy_snooze_until"] = None
    sig["first_buy_snooze_pct"] = None
    if kind == "SELL" and advance_tp:
        sig["tp_active"] = True
        sig["tp_batches_confirmed"] = int(sig.get("tp_batches_confirmed", 0)) + 1
    derived = rebuild_derived({}, ledger)
    reconcile_states(ledger, derived)
    return t


def add_calibration(
    ledger: Dict[str, Any],
    fund_key: str,
    fund_code: str,
    fund_name: str,
    target_shares: float,
    target_avg_cost: float,
    anchor_nav: Optional[float] = None,
    anchor_ref_price: Optional[float] = None,
    tranches_override: Optional[int] = None,
    order_date: Optional[str] = None,
    note: str = "",
) -> Dict[str, Any]:
    max_seq = max([int(t.get("seq", 0)) for t in ledger["trades"]] or [0])
    now_str = now_cn_str()
    t = {
        "trade_id": uuid.uuid4().hex,
        "idempotency_key": uuid.uuid4().hex,
        "seq": max_seq + 1,
        "kind": "CALIBRATE",
        "fund_key": fund_key,
        "fund_code": fund_code,
        "fund_name": fund_name,
        "target_shares": float(target_shares),
        "target_cost": round(float(target_shares) * float(target_avg_cost), 2),
        "target_avg_cost": float(target_avg_cost),
        "amount": round(float(target_shares) * float(target_avg_cost), 2),
        "shares": float(target_shares),
        "nav": float(target_avg_cost),
        "anchor_nav": float(anchor_nav) if anchor_nav else None,
        "anchor_ref_price": float(anchor_ref_price) if anchor_ref_price else None,
        "tranches_override": tranches_override,
        "status": "SETTLED",
        "order_date": order_date or now_str[:10],
        "order_time": now_str[11:16],
        "confirm_nav_date": order_date or now_str[:10],
        "created_at": now_str,
        "note": note or "持仓校准",
    }
    ledger["trades"].append(t)
    sig = _ensure_sig(ledger, fund_key)
    sig["pending_signal"] = None
    sig["dismiss_anchor_nav"] = None
    sig["dismiss_anchor_ref_price"] = None
    if target_shares <= 1e-6:
        sig["tp_active"] = False
        sig["tp_batches_confirmed"] = 0
    return t


def dismiss_pending_signal(
    ledger: Dict[str, Any],
    fund_key: str,
    est_nav_now: Optional[float],
    ref_price_now: Optional[float],
    val_pct_now: Optional[float],
    today_str: str,
    snooze_days: int = 7,
) -> Dict[str, Any]:
    sig = _ensure_sig(ledger, fund_key)
    ps = sig.get("pending_signal")
    if not ps:
        return {"ok": False, "msg": "当前没有待处理的信号"}
    if ps.get("type") == "BUY":
        if ps.get("is_first_buy"):
            until = (datetime.datetime.strptime(today_str, "%Y-%m-%d").date() + datetime.timedelta(days=snooze_days)).strftime("%Y-%m-%d")
            sig["first_buy_snooze_until"] = until
            sig["first_buy_snooze_pct"] = val_pct_now
            sig["pending_signal"] = None
            return {"ok": True, "msg": f"已忽略本次首仓建议，冷却至 {until}（或估值分位再降5%提前恢复）"}
        else:
            if est_nav_now is not None:
                sig["dismiss_anchor_nav"] = est_nav_now
                sig["dismiss_anchor_date"] = today_str
            sig["dismiss_anchor_ref_price"] = None
            sig["pending_signal"] = None
            return {"ok": True, "msg": "已忽略本次加仓建议，后续从新净值锚点再跌4%才会再次提醒"}
    else:
        # 止盈信号暂缓：清除当前卡片，但保留 tp_active，后续检查仍会继续提示剩余批次
        sig["pending_signal"] = None
        return {"ok": True, "msg": "已暂缓本次止盈提醒（止盈计划保留，下次检查如仍在执行期会继续提示）"}


def delete_trade(ledger: Dict[str, Any], trade_id: str) -> Dict[str, Any]:
    found = None
    kept = []
    for t in ledger.get("trades", []):
        if t.get("trade_id") == trade_id:
            found = t
        else:
            kept.append(t)
    if not found:
        return {"ok": False, "msg": "未找到该成交记录"}
    ledger["trades"] = kept
    fk = found.get("fund_key")
    sig = _ensure_sig(ledger, fk)
    if found.get("kind") == "SELL" and found.get("advance_tp"):
        sig["tp_batches_confirmed"] = max(0, int(sig.get("tp_batches_confirmed", 0)) - 1)
    # 清理该标的 pending_signal，让系统基于最新持仓重新生成准确建议
    sig["pending_signal"] = None
    return {"ok": True, "msg": "已撤销该笔成交，持仓、成本与锚点已自动重算", "trade": found}


def settle_pending_trades(
    ledger: Dict[str, Any],
    fetch_nav_fn: Callable[[str], Dict[str, Any]],
    fetch_ref_close_fn: Callable[[str, str], Optional[float]],
    config: Dict[str, Any],
) -> Dict[str, Any]:
    """回填所有 PENDING_NAV 交易的确认净值与份额。"""
    fund_map = {f["index_code"]: f for f in config.get("funds", [])}
    settled = []
    still_pending = []
    nav_cache: Dict[str, Any] = {}

    for t in ledger.get("trades", []):
        if t.get("status") != "PENDING_NAV":
            continue
        fcode = t.get("fund_code")
        target_date = t.get("confirm_nav_date")
        if not fcode or not target_date:
            continue
        if fcode not in nav_cache:
            try:
                nav_cache[fcode] = fetch_nav_fn(fcode)
            except Exception as e:  # noqa: BLE001
                nav_cache[fcode] = e
        data = nav_cache[fcode]
        if isinstance(data, Exception):
            still_pending.append({"trade_id": t["trade_id"], "reason": str(data)})
            continue
        nav_val = None
        for r in data.get("rows", []):
            if r["date"] == target_date:
                nav_val = float(r["nav"])
                break
        if nav_val is None:
            # 容错：若推算的目标确认日落在法定长假（无当日净值），且已过去超过2天，取 >= target_date 的首个净值日
            try:
                tdate_obj = datetime.datetime.strptime(target_date, "%Y-%m-%d").date()
                today_obj = datetime.datetime.now(tz=CN_TZ).date()
                if (today_obj - tdate_obj).days > 2:
                    later = [r for r in data.get("rows", []) if r["date"] >= target_date]
                    if later:
                        later.sort(key=lambda r: r["date"])
                        t["confirm_nav_date"] = later[0]["date"]
                        target_date = later[0]["date"]
                        nav_val = float(later[0]["nav"])
            except Exception:  # noqa: BLE001
                pass
        if nav_val is None:
            still_pending.append({"trade_id": t["trade_id"], "confirm_nav_date": target_date, "reason": "目标日期净值尚未公布"})
            continue

        t["nav"] = nav_val
        fk = t.get("fund_key")
        fcfg = fund_map.get(fk, {})
        quote_secid = fcfg.get("quote_secid")
        if t.get("kind") == "BUY":
            if not t.get("shares_locked"):
                t["shares"] = round(t["amount"] / nav_val, 4)
            try:
                ref_c = fetch_ref_close_fn(quote_secid, target_date) if quote_secid else None
            except Exception:  # noqa: BLE001
                ref_c = None
            t["anchor_ref_price"] = ref_c
        elif t.get("kind") == "SELL":
            if t.get("shares_locked"):
                t["amount"] = round(float(t["shares"]) * nav_val, 2)
            else:
                t["shares"] = float(t["amount"]) / nav_val
        t["status"] = "SETTLED"
        settled.append({"trade_id": t["trade_id"], "fund_key": fk, "kind": t["kind"], "nav": nav_val, "date": target_date})

    derived = rebuild_derived(config, ledger)
    reconcile_states(ledger, derived)
    return {"settled": settled, "still_pending": still_pending}


class LedgerStore:
    """账本持久化封装：文件锁、自动备份、原子替换。"""

    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        self.data_dir = os.path.join(base_dir, "data")
        self.backup_dir = os.path.join(self.data_dir, "backups")
        self.ledger_path = os.path.join(self.data_dir, "ledger.json")
        self.lock_path = os.path.join(self.data_dir, "ledger.lock")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.backup_dir, exist_ok=True)

    def _acquire(self, fh):
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        else:
            _THREAD_LOCK.acquire()

    def _release(self, fh):
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        else:
            _THREAD_LOCK.release()

    def load(self) -> Dict[str, Any]:
        with _THREAD_LOCK:
            if not os.path.exists(self.ledger_path):
                return new_ledger()
            try:
                with open(self.ledger_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except json.JSONDecodeError:
                # 尝试从最近备份恢复
                baks = sorted([p for p in os.listdir(self.backup_dir) if p.endswith(".json")], reverse=True)
                for b in baks[:5]:
                    try:
                        with open(os.path.join(self.backup_dir, b), "r", encoding="utf-8") as bf:
                            data = json.load(bf)
                        return data
                    except Exception:  # noqa: BLE001
                        continue
                return new_ledger()
            data.setdefault("version", 1)
            data.setdefault("trades", [])
            data.setdefault("signal_state", {})
            data.setdefault("meta", {})
            return data

    def save(self, ledger: Dict[str, Any], make_backup: bool = True) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        with open(self.lock_path, "a+", encoding="utf-8") as lf:
            self._acquire(lf)
            try:
                if make_backup and os.path.exists(self.ledger_path):
                    ts = datetime.datetime.now(tz=CN_TZ).strftime("%Y%m%d_%H%M%S_%f")
                    shutil.copy2(self.ledger_path, os.path.join(self.backup_dir, f"ledger_{ts}.json"))
                    baks = sorted([p for p in os.listdir(self.backup_dir) if p.startswith("ledger_") and p.endswith(".json")], reverse=True)
                    for old in baks[60:]:
                        try:
                            os.remove(os.path.join(self.backup_dir, old))
                        except OSError:
                            pass
                tmp_path = self.ledger_path + ".tmp"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(ledger, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.ledger_path)
            finally:
                self._release(lf)

    def update(self, fn: Callable[[Dict[str, Any]], Any], make_backup: bool = True) -> Any:
        """在排他锁内：加载最新账本 → 执行 fn(ledger) → 保存 → 返回 fn 的返回值。"""
        with open(self.lock_path, "a+", encoding="utf-8") as lf:
            self._acquire(lf)
            try:
                # 内部直接读文件避免嵌套死锁（同进程 RLock 与 flock 组合）
                if os.path.exists(self.ledger_path):
                    try:
                        with open(self.ledger_path, "r", encoding="utf-8") as f:
                            ledger = json.load(f)
                    except Exception:  # noqa: BLE001
                        ledger = self.load()
                else:
                    ledger = new_ledger()
                ledger.setdefault("trades", [])
                ledger.setdefault("signal_state", {})
                ledger.setdefault("meta", {})

                result = fn(ledger)

                if make_backup and os.path.exists(self.ledger_path):
                    ts = datetime.datetime.now(tz=CN_TZ).strftime("%Y%m%d_%H%M%S_%f")
                    shutil.copy2(self.ledger_path, os.path.join(self.backup_dir, f"ledger_{ts}.json"))
                    baks = sorted([p for p in os.listdir(self.backup_dir) if p.startswith("ledger_") and p.endswith(".json")], reverse=True)
                    for old in baks[60:]:
                        try:
                            os.remove(os.path.join(self.backup_dir, old))
                        except OSError:
                            pass
                tmp_path = self.ledger_path + ".tmp"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(ledger, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.ledger_path)
                return result
            finally:
                self._release(lf)
