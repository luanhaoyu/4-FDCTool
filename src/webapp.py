# -*- coding: utf-8 -*-
"""
Web 服务（纯标准库 http.server）：
- 响应式单页应用（原生 HTML/CSS/JS，无外部 CDN 依赖）
- 无状态 HMAC 签名 Cookie Session + CSRF 双重校验 + 登录限速 + 密码 scrypt 加盐哈希
- 路由自适应 / 与 /dingtou 两种前缀（支持内网直连与腾讯云 Nginx 子路径反代共用）
"""
from __future__ import annotations

import base64
import csv
import datetime
import hashlib
import hmac
import io
import json
import os
import re
import secrets as pysecrets
import stat
import subprocess
import threading
import time
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from . import core, datasources, ledger as ledger_mod, notify, run_check

CN_TZ = core.CN_TZ
SESSION_COOKIE = "fd_session"
SESSION_TTL = 30 * 24 * 3600  # 30 天


def hash_password(password: str, salt_hex: str) -> str:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt_hex.encode("utf-8"), n=16384, r=8, p=1, dklen=64).hex()


def make_password_entry(password: str) -> Tuple[str, str]:
    salt = pysecrets.token_hex(16)
    return salt, hash_password(password, salt)


class AuthManager:
    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        self.secrets_path = os.path.join(base_dir, "secrets.json")
        self._lock = threading.Lock()
        self._fails: Dict[str, List[float]] = {}

    def load_secrets(self) -> Dict[str, Any]:
        return run_check.load_secrets(self.base_dir)

    def save_secrets(self, s: Dict[str, Any]) -> None:
        # 若环境变量注入的 token 存在，不要把环境变量值意外固化覆盖其它文件字段逻辑保持一致即可
        s = dict(s)
        s.pop("_env_token_only", None)
        tmp = self.secrets_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.secrets_path)
        try:
            os.chmod(self.secrets_path, stat.S_IRUSR | stat.S_IWUSR)  # 0600
        except OSError:
            pass

    def _key(self) -> bytes:
        s = self.load_secrets()
        sec = s.get("session_secret") or "default-secret-change-me"
        return sec.encode("utf-8")

    def verify_password(self, password: str) -> bool:
        s = self.load_secrets()
        salt = s.get("password_salt")
        expected = s.get("password_hash")
        if not salt or not expected:
            return False
        got = hash_password(password, salt)
        return hmac.compare_digest(got, expected)

    def change_password(self, old_pw: str, new_pw: str) -> Tuple[bool, str]:
        if not self.verify_password(old_pw):
            return False, "原密码不正确"
        if len(new_pw) < 8:
            return False, "新密码长度至少 8 位"
        salt, h = make_password_entry(new_pw)
        s = self.load_secrets()
        s["password_salt"] = salt
        s["password_hash"] = h
        self.save_secrets(s)
        return True, "密码修改成功"

    def issue_session(self) -> Tuple[str, str]:
        csrf = pysecrets.token_hex(16)
        payload = {"exp": int(time.time()) + SESSION_TTL, "csrf": csrf}
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = hmac.new(self._key(), b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{b64}.{sig}", csrf

    def parse_session(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token or "." not in token:
            return None
        b64, sig = token.rsplit(".", 1)
        expected = hmac.new(self._key(), b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            pad = "=" * (-len(b64) % 4)
            payload = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload

    def check_rate_limit(self, ip: str) -> bool:
        now = time.time()
        with self._lock:
            arr = [t for t in self._fails.get(ip, []) if now - t < 600]
            self._fails[ip] = arr
            return len(arr) < 5

    def record_fail(self, ip: str) -> None:
        now = time.time()
        with self._lock:
            self._fails.setdefault(ip, []).append(now)


def infer_confirm_nav_date(order_date: str, order_time: str) -> str:
    """按场外基金规则推算确认净值日：15:00前交易日当天，否则下一工作日（长假容错在 settle 里处理）。"""
    d = datetime.datetime.strptime(order_date, "%Y-%m-%d").date()
    if order_time >= "15:00":
        d = d + datetime.timedelta(days=1)
    while d.weekday() >= 5:
        d = d + datetime.timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def get_crontab_lines() -> List[str]:
    try:
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return []
        return r.stdout.splitlines()
    except Exception:  # noqa: BLE001
        return []


def write_crontab_lines(lines: List[str]) -> bool:
    try:
        content = "\n".join(lines).rstrip("\n") + "\n"
        p = subprocess.run(["crontab", "-"], input=content, text=True, capture_output=True, timeout=10)
        return p.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def update_crontab_time_in_lines(lines: List[str], hhmm: str, expected_base_dir: Optional[str] = None) -> List[str]:
    m = re.match(r"^(\d{1,2}):(\d{2})$", hhmm.strip())
    if not m:
        raise ValueError("时间格式应为 HH:MM")
    hh = int(m.group(1))
    mm = int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError("时间超出合法范围")
    start_tag = "# >>> fund-4pct-dingtou >>>"
    end_tag = "# <<< fund-4pct-dingtou <<<"
    out = []
    in_block = False
    replaced = False
    for line in lines:
        if line.strip() == start_tag:
            in_block = True
            out.append(line)
            continue
        if line.strip() == end_tag:
            in_block = False
            out.append(line)
            continue
        if in_block and not replaced and ("src/run_check.py" in line or "src.run_check" in line) and "--settle-only" not in line and not line.strip().startswith("#"):
            if expected_base_dir and expected_base_dir not in line:
                # 非本实例目录的定时行不改动（保护线上 crontab 不被测试实例误改）
                out.append(line)
                continue
            out.append(f"{mm:02d} {hh:02d} * * 1-5 cd " + line.split("cd ", 1)[1])
            replaced = True
            continue
        out.append(line)
    return out


def ensure_secrets_initialized(base_dir: str) -> Optional[str]:
    """
    确保 secrets.json 完整可用（跨平台首次启动免手工配置）。
    若首次创建，返回生成的初始明文密码（供启动日志展示一次）；若已存在完整密钥则返回 None。
    支持通过环境变量 FUND_ADMIN_PASSWORD 指定初始密码、PUSHPLUS_TOKEN 指定推送 token。
    """
    os.makedirs(base_dir, exist_ok=True)
    path = os.path.join(base_dir, "secrets.json")
    s = run_check.load_secrets(base_dir)
    changed = False
    created_pw = None
    if not s.get("password_hash") or not s.get("password_salt"):
        pw = os.environ.get("FUND_ADMIN_PASSWORD") or pysecrets.token_urlsafe(9)
        salt, ph = make_password_entry(pw)
        s["password_salt"] = salt
        s["password_hash"] = ph
        created_pw = pw
        changed = True
    if not s.get("session_secret"):
        s["session_secret"] = pysecrets.token_hex(32)
        changed = True
    if not s.get("pushplus_token"):
        s["pushplus_token"] = os.environ.get("PUSHPLUS_TOKEN", "")
        changed = True
    if changed or not os.path.exists(path):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # 0600（Windows 忽略）
        except OSError:
            pass
    return created_pw


class BuiltinScheduler:
    """
    跨平台内置定时调度器（纯标准库后台线程）：
    不依赖 Linux crontab，在 Windows / macOS / Docker / Linux 本地服务下均可自动定时：
      - 每个交易日 check_time（默认 14:30）自动执行 run_once(mode='auto')（内部校验 A股交易日与当天幂等，外加文件锁防并发）
      - 每天 settle_time（默认 21:30）静默回填基金确认净值并本地重算快照
    """

    def __init__(self, base_dir: str, tick_seconds: float = 20.0):
        self.base_dir = base_dir
        self.tick_seconds = tick_seconds
        self._stop = threading.Event()
        self._fired_keys: Dict[str, str] = {}
        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def due_key(now_dt: datetime.datetime, target_hhmm: str, prefix: str) -> Optional[str]:
        m = re.match(r"^(\d{1,2}):(\d{2})$", (target_hhmm or "").strip())
        if not m:
            return None
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        target_minutes = hh * 60 + mm
        cur_minutes = now_dt.hour * 60 + now_dt.minute
        if cur_minutes >= target_minutes:
            return f"{prefix}:{now_dt.strftime('%Y-%m-%d')}@{hh:02d}:{mm:02d}"
        return None

    def tick_once(self, now_dt: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        now_dt = now_dt or datetime.datetime.now(tz=CN_TZ)
        cfg = run_check.load_config(self.base_dir)
        if cfg.get("builtin_scheduler", True) is False:
            return {"skipped": "builtin_scheduler disabled"}
        did = {}
        ck = self.due_key(now_dt, cfg.get("check_time", "14:30"), "check")
        if ck and self._fired_keys.get("check") != ck:
            self._fired_keys["check"] = ck
            try:
                res = run_check.run_once(self.base_dir, mode="auto", push=True)
                did["check"] = res.get("reason") if res.get("skipped") else f"executed, new_signals={len(res.get('new_signals', []))}"
            except Exception as e:  # noqa: BLE001
                did["check_error"] = str(e)
        sk = self.due_key(now_dt, cfg.get("settle_time", "21:30"), "settle")
        if sk and self._fired_keys.get("settle") != sk:
            self._fired_keys["settle"] = sk
            try:
                run_check.settle_with_live_data(self.store_or_new(), cfg)
                run_check.rebuild_snapshot_local(self.base_dir)
                did["settle"] = "done"
            except Exception as e:  # noqa: BLE001
                did["settle_error"] = str(e)
        return did

    def store_or_new(self) -> ledger_mod.LedgerStore:
        return ledger_mod.LedgerStore(self.base_dir)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick_once()
            except Exception:
                pass
            self._stop.wait(self.tick_seconds)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="builtin-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


class AppContext:
    def __init__(self, base_dir: str):
        self.base_dir = os.path.abspath(base_dir)
        ensure_secrets_initialized(self.base_dir)
        self.auth = AuthManager(self.base_dir)
        self.store = ledger_mod.LedgerStore(self.base_dir)
        self.static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
        self._op_lock = threading.RLock()

    def config(self) -> Dict[str, Any]:
        return run_check.load_config(self.base_dir)

    # ---------- 交易与信号业务操作（带锁与幂等） ----------

    def _get_fund_cfg(self, fund_key: str) -> Dict[str, Any]:
        cfg = self.config()
        for f in cfg["funds"]:
            if f["index_code"] == fund_key or f.get("fund_code") == fund_key:
                return f
        raise ValueError(f"未找到标的 {fund_key}")

    def _latest_market_for_fund(self, fund_key: str) -> Dict[str, Any]:
        snap = run_check.load_snapshot(self.base_dir) or {}
        for item in snap.get("funds", []):
            if item["index_code"] == fund_key:
                return item
        return {}

    def _ensure_realtime_ref(self, fund_cfg: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
        """返回（最新正式单位净值用于锚点/忽略基准, None），估值份额优先用最新正式净值。"""
        m = self._latest_market_for_fund(fund_cfg["index_code"])
        nav_latest = m.get("fund_nav_latest")
        if not nav_latest and fund_cfg.get("fund_code"):
            try:
                nd = datasources.fetch_fund_nav_and_status(fund_cfg["fund_code"], page_size=5)
                nav_latest = nd.get("latest_nav")
            except Exception:  # noqa: BLE001
                pass
        return (float(nav_latest) if nav_latest else m.get("est_nav"), None)

    def confirm_signal(self, body: Dict[str, Any]) -> Dict[str, Any]:
        with self._op_lock:
            fund_key = body.get("fund_key")
            if not fund_key:
                return {"ok": False, "msg": "缺少 fund_key"}
            fc = self._get_fund_cfg(fund_key)
            ledger = self.store.load()
            sig = ledger.get("signal_state", {}).get(fc["index_code"], {})
            ps = sig.get("pending_signal") or {}

            kind = body.get("trade_kind") or ps.get("type")
            if kind == "SELL_TP":
                kind = "SELL"
            if kind not in ("BUY", "SELL"):
                return {"ok": False, "msg": "无效交易方向"}
            trade_kind = kind

            now_dt = datetime.datetime.now(tz=CN_TZ)
            order_date = body.get("order_date") or now_dt.strftime("%Y-%m-%d")
            order_time = body.get("order_time") or now_dt.strftime("%H:%M")
            confirm_date = body.get("confirm_nav_date") or infer_confirm_nav_date(order_date, order_time)

            nav_given = body.get("nav")
            nav_val = float(nav_given) if nav_given not in (None, "") else None
            m_info = self._latest_market_for_fund(fc["index_code"])
            est_nav_now, ref_now = self._ensure_realtime_ref(fc)
            if est_nav_now is None:
                est_nav_now = m_info.get("est_nav") or m_info.get("fund_nav_latest")

            is_tp_sell = False
            advance_tp = False
            if trade_kind == "BUY":
                amt = body.get("amount")
                amount = float(amt) if amt not in (None, "") else float(ps.get("amount") or fc.get("tranche_amount") or 1000.0)
                shares_given = body.get("shares")
                if shares_given not in (None, ""):
                    shares_val = float(shares_given)
                    shares_locked = True
                elif nav_val:
                    shares_val = round(amount / nav_val, 4)
                    shares_locked = False
                else:
                    shares_val = round(amount / est_nav_now, 4) if est_nav_now else 0.0
                    shares_locked = False
            else:
                shares_given = body.get("shares")
                amt = body.get("amount")
                ratio = body.get("ratio")
                cur_shares = float(m_info.get("shares") or 0.0)
                # 若最新快照份额可能滞后，直接重放当前账本获取实时份额
                derived_all = ledger_mod.rebuild_derived(self.config(), ledger)
                cur_shares = float(derived_all.get(fc["index_code"], {}).get("shares", 0.0))
                if shares_given not in (None, ""):
                    shares_val = float(shares_given)
                    shares_locked = True
                    amount = round(shares_val * (nav_val or est_nav_now or 0.0), 2)
                elif ratio not in (None, ""):
                    shares_val = round(cur_shares * float(ratio), 2)
                    shares_locked = True
                    amount = round(shares_val * (nav_val or est_nav_now or 0.0), 2)
                elif amt not in (None, ""):
                    amount = float(amt)
                    shares_val = (float(amt) / (nav_val or est_nav_now)) if (nav_val or est_nav_now) else 0.0
                    shares_locked = False
                elif ps.get("suggested_shares"):
                    shares_val = float(ps["suggested_shares"])
                    shares_locked = True
                    amount = round(shares_val * (nav_val or est_nav_now or 0.0), 2)
                else:
                    shares_val = cur_shares
                    shares_locked = True
                    amount = round(shares_val * (nav_val or est_nav_now or 0.0), 2)

                if ps.get("type") == "SELL_TP" or body.get("advance_tp"):
                    is_tp_sell = True
                    advance_tp = True

            status = "SETTLED" if nav_val else "PENDING_NAV"
            note = str(body.get("note") or ("按信号确认" if ps else "手动确认"))
            idem = body.get("idempotency_key") or None
            f_code_to_use = str(body.get("fund_code") or ps.get("suggest_fund_code") or fc["fund_code"])
            f_name_to_use = str(body.get("fund_name") or ps.get("suggest_fund_name") or fc["fund_name"])

            # 纯净值锚点模型：买入确认后直接使用确认净值 nav 作为锚点，无需外部 K 线
            anchor_ref = None

            created = {}

            def do_it(lg):
                t = ledger_mod.add_trade(
                    lg, trade_kind, fc["index_code"], f_code_to_use, f_name_to_use,
                    amount=amount, shares=shares_val, confirm_nav_date=confirm_date,
                    order_date=order_date, order_time=order_time, nav=nav_val,
                    shares_locked=shares_locked, anchor_ref_price=anchor_ref,
                    status=status, advance_tp=advance_tp, is_tp=is_tp_sell,
                    idempotency_key=idem, note=note,
                )
                created["t"] = t
                derived = ledger_mod.rebuild_derived(self.config(), lg)
                ledger_mod.reconcile_states(lg, derived)
                # 若使用备选基金成交，把该标的 fund_code 更新为实际买入基金？不改主配置基金，仅在成交记录里保留实际代码
                return t

            self.store.update(do_it, make_backup=True)
            try:
                run_check.rebuild_snapshot_local(self.base_dir)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": True, "msg": "已记录成交！当晚净值公布后系统会自动回填确认份额与买入锚点。" if status == "PENDING_NAV" else "已记录并确认成交，持仓与锚点已更新", "trade": created.get("t")}

    def manual_trade(self, body: Dict[str, Any]) -> Dict[str, Any]:
        body2 = dict(body)
        body2.setdefault("trade_kind", body.get("kind") or "BUY")
        return self.confirm_signal(body2)

    def dismiss_signal(self, body: Dict[str, Any]) -> Dict[str, Any]:
        fund_key = body.get("fund_key")
        fc = self._get_fund_cfg(fund_key)
        m = self._latest_market_for_fund(fc["index_code"])
        est_nav = m.get("fund_nav_latest") or m.get("est_nav")
        ref_now = None
        val_pct = m.get("val_pct")
        today_str = core.today_cn_str()
        result = {}

        def do_it(lg):
            r = ledger_mod.dismiss_pending_signal(lg, fc["index_code"], est_nav, ref_now, val_pct, today_str, snooze_days=int(body.get("snooze_days") or 7))
            result.update(r)
            return r

        self.store.update(do_it, make_backup=False)
        try:
            run_check.rebuild_snapshot_local(self.base_dir)
        except Exception:  # noqa: BLE001
            pass
        return result

    def delete_trade(self, body: Dict[str, Any]) -> Dict[str, Any]:
        tid = body.get("trade_id")
        if not tid:
            return {"ok": False, "msg": "缺少 trade_id"}
        res = {}
        def do_it(lg):
            r = ledger_mod.delete_trade(lg, tid)
            res.update(r)
        self.store.update(do_it, make_backup=True)
        try:
            run_check.rebuild_snapshot_local(self.base_dir)
        except Exception:  # noqa: BLE001
            pass
        return res

    def calibrate(self, body: Dict[str, Any]) -> Dict[str, Any]:
        fund_key = body.get("fund_key")
        fc = self._get_fund_cfg(fund_key)
        ts = float(body.get("target_shares"))
        tc = float(body.get("target_avg_cost"))
        tranches_override = body.get("tranches_override")
        if tranches_override in (None, ""):
            tranches_override = None
        else:
            tranches_override = int(tranches_override)
        _nav_now, ref_now = self._ensure_realtime_ref(fc)
        m = self._latest_market_for_fund(fc["index_code"])
        anchor_nav = body.get("anchor_nav") or m.get("fund_nav_latest") or _nav_now
        if not anchor_nav and tc:
            anchor_nav = tc
        # 查找当前净值日期
        nav_date = m.get("fund_nav_date") or core.today_cn_str()
        order_date = body.get("order_date") or core.today_cn_str()
        res = {}
        def do_it(lg):
            t = ledger_mod.add_calibration(
                lg, fc["index_code"], fc["fund_code"], fc["fund_name"],
                target_shares=ts, target_avg_cost=tc,
                anchor_nav=float(anchor_nav) if anchor_nav else None,
                anchor_ref_price=ref_now, tranches_override=tranches_override,
                order_date=order_date, note=str(body.get("note") or "网页持仓校准"),
            )
            t["confirm_nav_date"] = nav_date
            t["order_date"] = order_date
            derived = ledger_mod.rebuild_derived(self.config(), lg)
            ledger_mod.reconcile_states(lg, derived)
            res["trade"] = t
        self.store.update(do_it, make_backup=True)
        try:
            run_check.rebuild_snapshot_local(self.base_dir)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True, "msg": "持仓校准已保存，后续买卖将基于校准后的持仓与锚点跟踪", "trade": res.get("trade")}

    def update_config(self, body: Dict[str, Any]) -> Dict[str, Any]:
        with self._op_lock:
            cfg = self.config()
            changed_time = False
            if "global" in body and isinstance(body["global"], dict):
                g = body["global"]
                if "check_time" in g:
                    val = str(g["check_time"]).strip()
                    if not re.match(r"^\d{1,2}:\d{2}$", val):
                        return {"ok": False, "msg": "检查时间格式应为 HH:MM，如 14:30"}
                    hh, mm = [int(x) for x in val.split(":")]
                    if not (0 <= hh <= 23 and 0 <= mm <= 59):
                        return {"ok": False, "msg": "检查时间超出范围"}
                    new_time = f"{hh:02d}:{mm:02d}"
                    if new_time != cfg.get("check_time"):
                        cfg["check_time"] = new_time
                        changed_time = True
                float_fields = {
                    "drop_pct": (0.005, 0.2), "buy_max_percentile": (5, 80), "tp_percentile": (50, 100),
                    "default_tranche_amount": (1, 10000000), "default_max_tranches": (1, 100),
                }
                for k, (lo, hi) in float_fields.items():
                    if k in g:
                        v = float(g[k])
                        if not (lo <= v <= hi):
                            return {"ok": False, "msg": f"参数 {k} 超出合理范围 [{lo}, {hi}]"}
                        if k in ("default_max_tranches",):
                            v = int(v)
                        cfg[k] = v
                for k in ("repeat_unconfirmed_daily", "pushplus_enabled", "builtin_scheduler"):
                    if k in g:
                        cfg[k] = bool(g[k])
                if "settle_time" in g:
                    val = str(g["settle_time"]).strip()
                    if re.match(r"^\d{1,2}:\d{2}$", val):
                        hh, mm = [int(x) for x in val.split(":")]
                        if 0 <= hh <= 23 and 0 <= mm <= 59:
                            cfg["settle_time"] = f"{hh:02d}:{mm:02d}"
                if "public_url" in g:
                    cfg["public_url"] = str(g["public_url"]).strip()[:300]

            msg_extra = ""
            if changed_time:
                lines = get_crontab_lines()
                if lines or os.path.exists("/etc/crontab"):
                    try:
                        new_lines = update_crontab_time_in_lines(lines, cfg["check_time"], expected_base_dir=self.base_dir)
                        if write_crontab_lines(new_lines):
                            msg_extra = "，服务器定时任务时间已同步更新"
                        else:
                            msg_extra = "（警告：配置已保存，但写入 crontab 失败，请手动检查服务器 crontab）"
                    except Exception as e:  # noqa: BLE001
                        msg_extra = f"（警告：同步 crontab 异常 {e}）"

            if "funds" in body and isinstance(body["funds"], list):
                fmap = {f["index_code"]: f for f in cfg["funds"]}
                for u in body["funds"]:
                    k = u.get("index_code")
                    fc = fmap.get(k)
                    if not fc:
                        continue
                    if "enabled" in u:
                        fc["enabled"] = bool(u["enabled"])
                    if "tranche_amount" in u:
                        v = float(u["tranche_amount"])
                        if v < 1 or v > 10000000:
                            return {"ok": False, "msg": f"{fc['name']} 每份金额不合理"}
                        fc["tranche_amount"] = round(v, 2)
                    if "max_tranches" in u:
                        v = int(u["max_tranches"])
                        if v < 1 or v > 200:
                            return {"ok": False, "msg": f"{fc['name']} 最大份数不合理"}
                        fc["max_tranches"] = v
                    if "priority" in u:
                        fc["priority"] = int(u["priority"])
                    if "fund_code" in u and u["fund_code"] and str(u["fund_code"]) != str(fc.get("fund_code")):
                        new_code = str(u["fund_code"]).strip()
                        try:
                            info = datasources.fetch_fund_track_target(new_code)
                        except Exception as e:  # noqa: BLE001
                            return {"ok": False, "msg": f"查询基金 {new_code} 信息失败：{e}"}
                        target = info.get("track_target") or ""
                        ic_new = str(info.get("track_index_code") or "").upper()
                        keywords = fc.get("fund_track_keywords") or [fc["name"]]
                        excludes = fc.get("fund_track_excludes") or []
                        ok_match = (any(kw in target for kw in keywords) or (ic_new and ic_new == str(fc.get("track_index_code") or "").upper()))
                        if excludes and any(ex in target for ex in excludes):
                            ok_match = False
                        if not target and not ic_new:
                            ok_match = False
                        if not ok_match:
                            return {"ok": False, "msg": f"基金 {new_code}（{info.get('fund_name')}）的跟踪标的为「{target or '未获取到'}」，与「{fc['name']}」不匹配，已拒绝保存！"}
                        fc["fund_code"] = new_code
                        fc["fund_name"] = info.get("fund_name") or new_code
                        fc["track_target"] = target
                        fc["fund_track_verified"] = True
                        fc["signal_ready"] = True

            if "priority_order" in body and isinstance(body["priority_order"], dict):
                # {"G01": ["SH000300", "SH000170", ...]}
                for gkey, ordered_codes in body["priority_order"].items():
                    for idx, code in enumerate(ordered_codes, 1):
                        for fc in cfg["funds"]:
                            if fc["index_code"] == code and fc["group"] == gkey:
                                fc["priority"] = idx

            run_check.save_config(self.base_dir, cfg)
            try:
                run_check.rebuild_snapshot_local(self.base_dir)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": True, "msg": "参数已保存并即时生效" + msg_extra}

    def export_csv(self, kind: str = "trades") -> str:
        buf = io.StringIO()
        w = csv.writer(buf)
        ledger = self.store.load()
        if kind == "positions":
            snap = run_check.load_snapshot(self.base_dir) or {}
            w.writerow(["赛道组", "指数名称", "指数代码", "估值类型", "当前分位%", "估值区间", "基金代码", "基金名称",
                        "持仓份额", "平均成本", "参考净值(估)", "持仓市值(估)", "浮动盈亏(估)", "浮动盈亏%", "已用份数", "最大份数", "累计已实现盈亏", "状态"])
            for x in snap.get("funds", []):
                w.writerow([x.get("group_name"), x.get("name"), x.get("index_code"), x.get("valuation_type"), x.get("val_pct"),
                            x.get("val_zone"), x.get("fund_code"), x.get("fund_name"), x.get("shares"), x.get("avg_cost"),
                            x.get("est_nav"), x.get("market_value_est"), x.get("pnl_est"), x.get("pnl_pct_est"),
                            x.get("tranches_used"), x.get("max_tranches"), x.get("realized_pnl"), x.get("status_text")])
        else:
            w.writerow(["序号", "时间", "类型", "标的名称", "基金代码", "基金名称", "金额", "份额", "净值", "状态", "申购日期", "确认净值日", "备注"])
            kind_cn = {"BUY": "买入", "SELL": "卖出", "CALIBRATE": "校准"}
            st_cn = {"SETTLED": "已确认净值", "PENDING_NAV": "待净值回填"}
            trades = sorted(ledger.get("trades", []), key=lambda t: t.get("seq", 0), reverse=True)
            for t in trades:
                w.writerow([t.get("seq"), t.get("created_at"), kind_cn.get(t.get("kind"), t.get("kind")), t.get("fund_key"),
                            t.get("fund_code"), t.get("fund_name"), t.get("amount"), t.get("shares"), t.get("nav") or "",
                            st_cn.get(t.get("status"), t.get("status")), t.get("order_date"), t.get("confirm_nav_date"), t.get("note")])
        return "\ufeff" + buf.getvalue()


def make_handler(ctx: AppContext):
    class Handler(BaseHTTPRequestHandler):
        server_version = "FundDingtou/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # noqa: D401
            # 写入本地日志文件，避免 stdout 缓冲堆积
            try:
                log_dir = os.path.join(ctx.base_dir, "logs")
                os.makedirs(log_dir, exist_ok=True)
                line = f"{core.now_cn_str()} {self.client_address[0]} {fmt % args}\n"
                with open(os.path.join(log_dir, "web_access.log"), "a", encoding="utf-8") as f:
                    f.write(line)
            except Exception:  # noqa: BLE001
                pass

        # ---------- 基础工具 ----------
        def _split_prefix(self) -> Tuple[str, str]:
            raw_path = urllib.parse.urlsplit(self.path).path
            if raw_path == "/dingtou":
                return "/dingtou", "/dingtou"
            if raw_path.startswith("/dingtou/"):
                return raw_path[len("/dingtou"):], "/dingtou"
            return raw_path, ""

        def _send_bytes(self, code: int, content_type: str, body: bytes, extra_headers: Optional[List[Tuple[str, str]]] = None) -> None:
            self.close_connection = True
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            if "text/html" in content_type or "application/json" in content_type:
                self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or []):
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass

        def _send_json(self, code: int, obj: Dict[str, Any], extra_headers: Optional[List[Tuple[str, str]]] = None) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, "application/json; charset=utf-8", body, extra_headers)

        def _read_raw_body(self) -> bytes:
            if getattr(self, "_raw_body", None) is not None:
                return self._raw_body
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                self._raw_body = b""
                return self._raw_body
            if length > 2 * 1024 * 1024:
                raise ValueError("请求体过大")
            self._raw_body = self.rfile.read(length)
            return self._raw_body

        def _read_json_body(self) -> Dict[str, Any]:
            raw = self._read_raw_body()
            if not raw:
                return {}
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def _get_cookie_token(self) -> Optional[str]:
            c = self.headers.get("Cookie")
            if not c:
                return None
            try:
                jar = cookies.SimpleCookie()
                jar.load(c)
                if SESSION_COOKIE in jar:
                    return jar[SESSION_COOKIE].value
            except Exception:  # noqa: BLE001
                pass
            return None

        def _session(self) -> Optional[Dict[str, Any]]:
            return ctx.auth.parse_session(self._get_cookie_token())

        def _client_ip(self) -> str:
            xff = self.headers.get("X-Forwarded-For")
            if xff:
                return xff.split(",")[0].strip()
            return self.client_address[0]

        # ---------- 路由分发 ----------
        def do_GET(self) -> None:  # noqa: N802
            route_path, base_prefix = self._split_prefix()
            if route_path == "/dingtou":
                self.send_response(301)
                self.send_header("Location", "/dingtou/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                self._handle_get(route_path, base_prefix)
            except BrokenPipeError:
                pass
            except Exception as e:  # noqa: BLE001
                self._send_json(500, {"ok": False, "msg": f"服务器内部错误：{e}"})

        def do_POST(self) -> None:  # noqa: N802
            route_path, base_prefix = self._split_prefix()
            try:
                self._read_raw_body()
                self._handle_post(route_path, base_prefix)
            except json.JSONDecodeError:
                self._send_json(400, {"ok": False, "msg": "JSON 格式错误"})
            except BrokenPipeError:
                pass
            except Exception as e:  # noqa: BLE001
                self._send_json(500, {"ok": False, "msg": f"服务器内部错误：{e}"})

        def _handle_get(self, route_path: str, base_prefix: str) -> None:
            if route_path == "/dingtou":
                self._send_bytes(302, "text/plain; charset=utf-8", b"", [("Location", "/dingtou/")])
                return
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)

            if route_path in ("/", "/index.html"):
                p = os.path.join(ctx.static_dir, "index.html")
                with open(p, "r", encoding="utf-8") as f:
                    html = f.read()
                html = html.replace("__BASE_PREFIX__", base_prefix)
                self._send_bytes(200, "text/html; charset=utf-8", html.encode("utf-8"))
                return

            if route_path in ("/app.js", "/style.css"):
                allowed = {"/app.js": ("app.js", "application/javascript; charset=utf-8"),
                           "/style.css": ("style.css", "text/css; charset=utf-8")}
                fname, ctype = allowed[route_path]
                with open(os.path.join(ctx.static_dir, fname), "rb") as f:
                    data = f.read()
                self._send_bytes(200, ctype, data, [("Cache-Control", "no-cache")])
                return

            if route_path == "/api/session":
                sess = self._session()
                if sess:
                    self._send_json(200, {"ok": True, "logged_in": True, "csrf_token": sess["csrf"]})
                else:
                    self._send_json(200, {"ok": True, "logged_in": False})
                return

            # 以下接口均需登录
            sess = self._session()
            if not sess:
                self._send_json(401, {"ok": False, "msg": "未登录或登录已过期", "need_login": True})
                return

            if route_path == "/api/overview":
                refresh = (query.get("refresh") or ["0"])[0] == "1"
                snap = run_check.load_snapshot(ctx.base_dir)
                if refresh or not snap:
                    snap = run_check.refresh_snapshot(ctx.base_dir, refresh_valuation=refresh)
                lg = ctx.store.load()
                snap = dict(snap)
                snap["pending_nav_count"] = sum(1 for t in lg.get("trades", []) if t.get("status") == "PENDING_NAV")
                self._send_json(200, {"ok": True, "snapshot": snap})
                return

            if route_path == "/api/config":
                self._send_json(200, {"ok": True, "config": ctx.config()})
                return

            if route_path == "/api/trades":
                lg = ctx.store.load()
                derived = ledger_mod.rebuild_derived(ctx.config(), lg)
                trades = sorted(lg.get("trades", []), key=lambda t: t.get("seq", 0), reverse=True)
                self._send_json(200, {"ok": True, "trades": trades, "derived": derived})
                return

            if route_path == "/api/history_chart":
                key = (query.get("fund_key") or [""])[0]
                cfg = ctx.config()
                fc = next((x for x in cfg["funds"] if x["index_code"] == key), None)
                if not fc:
                    self._send_json(404, {"ok": False, "msg": "标的未找到"})
                    return
                st = run_check.get_valuation_cached(ctx.base_dir, fc, refresh=False) if fc.get("valuation_type") else None
                lg = ctx.store.load()
                trades = [t for t in lg.get("trades", []) if t.get("fund_key") == key and t.get("kind") in ("BUY", "SELL")]
                self._send_json(200, {
                    "ok": True,
                    "name": fc["name"],
                    "kind": fc.get("valuation_type", "PE"),
                    "series": (st or {}).get("series") or [],
                    "q20": (st or {}).get("q20"), "q50": (st or {}).get("q50"), "q80": (st or {}).get("q80"),
                    "trades": trades,
                })
                return

            if route_path == "/api/export.csv":
                kind = (query.get("type") or ["trades"])[0]
                csv_text = ctx.export_csv(kind)
                fname = "positions.csv" if kind == "positions" else "trades.csv"
                body = csv_text.encode("utf-8")
                self._send_bytes(200, "text/csv; charset=utf-8", body, [
                    ("Content-Disposition", f'attachment; filename="{fname}"'),
                ])
                return

            self._send_json(404, {"ok": False, "msg": "接口不存在"})

        def _handle_post(self, route_path: str, base_prefix: str) -> None:
            # 登录接口本身不要求 session/CSRF
            if route_path == "/api/login":
                ip = self._client_ip()
                if not ctx.auth.check_rate_limit(ip):
                    self._send_json(429, {"ok": False, "msg": "密码错误次数过多，请 10 分钟后再试"})
                    return
                body = self._read_json_body()
                pw = str(body.get("password") or "")
                if not ctx.auth.verify_password(pw):
                    ctx.auth.record_fail(ip)
                    self._send_json(401, {"ok": False, "msg": "密码错误"})
                    return
                token, csrf = ctx.auth.issue_session()
                cookie_path = (base_prefix + "/") if base_prefix else "/"
                cookie_val = f"{SESSION_COOKIE}={token}; Path={cookie_path}; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}"
                self._send_json(200, {"ok": True, "csrf_token": csrf, "msg": "登录成功"}, [("Set-Cookie", cookie_val)])
                return

            # 其余 POST 均需登录 + CSRF 校验
            sess = self._session()
            if not sess:
                self._send_json(401, {"ok": False, "msg": "未登录或登录已过期", "need_login": True})
                return
            csrf_header = self.headers.get("X-CSRF-Token") or ""
            xrw = self.headers.get("X-Requested-With") or ""
            if not hmac.compare_digest(csrf_header, str(sess.get("csrf") or "")) or xrw != "XMLHttpRequest":
                self._send_json(403, {"ok": False, "msg": "CSRF 校验失败，请刷新页面重试"})
                return

            body = self._read_json_body()

            if route_path == "/api/logout":
                cookie_path = (base_prefix + "/") if base_prefix else "/"
                cookie_val = f"{SESSION_COOKIE}=; Path={cookie_path}; HttpOnly; SameSite=Lax; Max-Age=0"
                self._send_json(200, {"ok": True, "msg": "已退出"}, [("Set-Cookie", cookie_val)])
                return

            if route_path == "/api/refresh":
                snap = run_check.refresh_snapshot(ctx.base_dir, refresh_valuation=bool(body.get("refresh_valuation", True)))
                lg = ctx.store.load()
                snap["pending_nav_count"] = sum(1 for t in lg.get("trades", []) if t.get("status") == "PENDING_NAV")
                self._send_json(200, {"ok": True, "snapshot": snap, "msg": "已拉取最新估值与行情快照（未改动待处理信号）"})
                return

            if route_path == "/api/check_now":
                snap = run_check.run_once(ctx.base_dir, mode="manual", push=bool(body.get("push", False)), refresh_valuation=True)
                self._send_json(200, {"ok": True, "snapshot": snap, "msg": f"正式信号检查完成，新增待处理信号 {len(snap.get('new_signals', []))} 个"})
                return

            if route_path == "/api/signals/confirm":
                res = ctx.confirm_signal(body)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if route_path == "/api/trades":
                res = ctx.manual_trade(body)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if route_path == "/api/trades/delete":
                res = ctx.delete_trade(body)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if route_path == "/api/signals/dismiss":
                res = ctx.dismiss_signal(body)
                self._send_json(200 if res.get("ok", True) else 400, res)
                return

            if route_path == "/api/settle":
                info = run_check.settle_with_live_data(ctx.store, ctx.config())
                snap = run_check.refresh_snapshot(ctx.base_dir, refresh_valuation=False)
                self._send_json(200, {"ok": True, "settle": info, "snapshot": snap, "msg": f"净值回填完成：回填 {len(info.get('settled', []))} 笔，待回填 {len(info.get('still_pending', []))} 笔"})
                return

            if route_path == "/api/calibrate":
                res = ctx.calibrate(body)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if route_path == "/api/config":
                res = ctx.update_config(body)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if route_path == "/api/push/test":
                secrets = run_check.load_secrets(ctx.base_dir)
                pub = ctx.config().get("public_url") or ""
                extra_link = f"\n\n[点此打开定投跟踪页面]({pub})" if pub else ""
                r = notify.send_pushplus(secrets.get("pushplus_token", ""), "【4%定投】PushPlus 推送测试",
                                         f"推送测试成功！\n\n时间：{core.now_cn_str()}\n\n您的 4% 定投提醒通道已正常工作。{extra_link}")
                self._send_json(200 if r.get("ok") else 400, {"ok": r.get("ok", False), "msg": r.get("msg", "")})
                return

            if route_path == "/api/push/send-current":
                snap = run_check.load_snapshot(ctx.base_dir) or {}
                items = [x for x in snap.get("funds", []) if x.get("pending_signal")]
                to_notify = [ledger_mod._notify_view(x, x["pending_signal"], False) for x in items]  # type: ignore[attr-defined]
                secrets = ctx.auth.load_secrets()
                if not to_notify:
                    self._send_json(200, {"ok": True, "msg": "当前没有待处理信号，无需推送"})
                    return
                md = notify.build_signals_markdown(to_notify, [], snap.get("funds", []), core.now_cn_str(), base_url=ctx.config().get("public_url") or "")
                r = notify.send_pushplus(secrets.get("pushplus_token", ""), f"【4%定投】当前待办信号提醒（{len(to_notify)}笔）", md)
                self._send_json(200 if r.get("ok") else 400, {"ok": r.get("ok", False), "msg": r.get("msg", "")})
                return

            if route_path == "/api/password":
                ok, msg = ctx.auth.change_password(str(body.get("old_password") or ""), str(body.get("new_password") or ""))
                self._send_json(200 if ok else 400, {"ok": ok, "msg": msg})
                return

            self._send_json(404, {"ok": False, "msg": "接口不存在"})

    return Handler


def serve(base_dir: str, host: str = "0.0.0.0", port: Optional[int] = None) -> None:
    initial_pw = ensure_secrets_initialized(base_dir)
    if initial_pw:
        print("=" * 60, flush=True)
        print(f"首次启动已生成登录密码：{initial_pw}", flush=True)
        print("（请登录 Web 后在【策略与推送设置】修改密码；也可通过环境变量 FUND_ADMIN_PASSWORD 指定）", flush=True)
        print("=" * 60, flush=True)
    ctx = AppContext(base_dir)
    if port is None:
        try:
            port = int(ctx.config().get("base_port", 18080))
        except Exception:  # noqa: BLE001
            port = 18080
    handler_cls = make_handler(ctx)
    httpd = ThreadingHTTPServer((host, int(port)), handler_cls)
    httpd.daemon_threads = True
    scheduler = BuiltinScheduler(ctx.base_dir)
    scheduler.start()
    print(f"[{core.now_cn_str()}] 4%定投 Web 服务已启动，监听 {host}:{port}，目录 {ctx.base_dir}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        scheduler.stop()
        httpd.server_close()


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    default_base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = argparse.ArgumentParser(description="4%定投 Web 服务")
    p.add_argument("--base-dir", default=default_base)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=None)
    args = p.parse_args(argv)
    serve(args.base_dir, args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
