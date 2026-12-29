# -*- coding: utf-8 -*-
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import webapp


class TestWebApp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base_dir = cls.tmp.name
        cfg = {
            "check_time": "14:30", "drop_pct": 0.04, "buy_max_percentile": 50, "tp_percentile": 80, "tp_batches": 3,
            "default_tranche_amount": 1000, "default_max_tranches": 10, "repeat_unconfirmed_daily": False,
            "pushplus_enabled": False, "base_port": 0,
            "funds": [
                {"index_code": "SH000300", "name": "沪深300", "group": "G01", "group_name": "大盘蓝筹宽基", "priority": 1,
                 "enabled": True, "signal_ready": True, "valuation_type": "PE", "history_relaxed": False,
                 "fund_code": "110020", "fund_name": "测试沪深300联接A", "track_target": "沪深300指数", "fund_track_keywords": ["沪深300指数"],
                 "quote_secid": "1.510300", "tranche_amount": 1000, "max_tranches": 10, "alt_fund_codes": []}
            ],
        }
        with open(os.path.join(cls.base_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False)
        salt, ph = webapp.make_password_entry("test-password-123")
        sec = {"password_salt": salt, "password_hash": ph, "session_secret": "a" * 64, "pushplus_token": "dummy"}
        with open(os.path.join(cls.base_dir, "secrets.json"), "w", encoding="utf-8") as f:
            json.dump(sec, f)

        # 用极小市场数据生成初始快照，避免测试依赖网络
        from src import run_check
        snap = {
            "generated_at": "2026-12-29 15:30:00", "today": "2026-12-29", "mode": "test",
            "summary": {"total_market_value_est": 0, "holding_funds_count": 0, "occupied_groups_count": 0, "enabled_groups_count": 1},
            "funds": [{"index_code": "SH000300", "name": "沪深300", "group": "G01", "group_name": "大盘蓝筹宽基", "priority": 1,
                       "enabled": True, "signal_ready": True, "valuation_type": "PE", "history_relaxed": False,
                       "pending_signal": None, "shares": 0, "cost": 0, "tranches_used": 0, "max_tranches": 10, "tranche_amount": 1000,
                       "est_nav": 1.5, "fund_nav_latest": 1.5, "fund_nav_date": "2026-12-28", "sg_status": "开放申购",
                       "val_pct": 40, "val_zone": "合理偏低", "zone_color": "lightgreen", "valuation_ok": True, "valuation_stale": False}],
            "config_view": {"buy_max_percentile": 50, "tp_percentile": 80, "drop_pct": 0.04, "check_time": "14:30", "default_tranche_amount": 1000, "default_max_tranches": 10},
        }
        run_check._save_snapshot(cls.base_dir, snap)

        cls.ctx = webapp.AppContext(cls.base_dir)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), webapp.make_handler(cls.ctx))
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.th = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, cookie=None, csrf=None, xrw=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        if csrf:
            headers["X-CSRF-Token"] = csrf
        if xrw:
            headers["X-Requested-With"] = "XMLHttpRequest"
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        hdrs = dict(resp.getheaders())
        conn.close()
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            data = raw
        return resp.status, hdrs, data

    def login(self, prefix=""):
        st, hd, data = self.req("POST", prefix + "/api/login", {"password": "test-password-123"})
        self.assertEqual(st, 200)
        ck = hd.get("Set-Cookie") or hd.get("set-cookie")
        cookie_pair = ck.split(";")[0]
        return cookie_pair, data["csrf_token"], ck

    def test_auth_and_csrf_and_prefix(self):
        # 静态页面与双前缀
        st, _, body = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("4%".encode("utf-8"), body if isinstance(body, bytes) else str(body).encode("utf-8"))
        st, _, _ = self.req("GET", "/dingtou/")
        self.assertEqual(st, 200)
        st, _, _ = self.req("GET", "/dingtou/app.js")
        self.assertEqual(st, 200)
        st, _, _ = self.req("GET", "/dingtou/style.css")
        self.assertEqual(st, 200)

        # 未登录 401
        st, _, _ = self.req("GET", "/api/overview")
        self.assertEqual(st, 401)
        st, _, _ = self.req("GET", "/dingtou/api/overview")
        self.assertEqual(st, 401)

        # 错误密码 401
        st, _, _ = self.req("POST", "/api/login", {"password": "wrong"})
        self.assertEqual(st, 401)

        # 正确登录：根路径 Cookie Path=/，/dingtou 前缀 Cookie Path=/dingtou/
        cookie_root, csrf_root, raw_ck = self.login("")
        self.assertIn("Path=/", raw_ck)
        cookie_d, csrf_d, raw_ck_d = self.login("/dingtou")
        self.assertIn("Path=/dingtou/", raw_ck_d)

        # 无 CSRF -> 403
        st, _, _ = self.req("POST", "/api/config", {"global": {}}, cookie=cookie_root, csrf=None)
        self.assertEqual(st, 403)
        # 有 CSRF 无 X-Requested-With -> 403
        st, _, _ = self.req("POST", "/api/config", {"global": {}}, cookie=cookie_root, csrf=csrf_root, xrw=False)
        self.assertEqual(st, 403)

        # 正常带 CSRF 读取概览（两个前缀都通）
        st, _, r1 = self.req("GET", "/api/overview", cookie=cookie_root)
        self.assertEqual(st, 200)
        self.assertTrue(r1["ok"])
        st, _, r2 = self.req("GET", "/dingtou/api/overview", cookie=cookie_d)
        self.assertEqual(st, 200)
        self.assertTrue(r2["ok"])

    def test_trade_confirm_delete_and_config(self):
        cookie, csrf, _ = self.login("")
        # 确认一笔买入（不填净值 -> PENDING_NAV）
        st, _, r = self.req("POST", "/api/signals/confirm", {
            "fund_key": "SH000300", "trade_kind": "BUY", "amount": 1000, "order_time": "14:40",
            "order_date": "2026-12-29", "idempotency_key": "web-test-1",
        }, cookie=cookie, csrf=csrf)
        self.assertEqual(st, 200, r)
        tid = r["trade"]["trade_id"]
        self.assertEqual(r["trade"]["status"], "PENDING_NAV")

        # 重复幂等键再提交不重复记账
        st, _, r2 = self.req("POST", "/api/signals/confirm", {
            "fund_key": "SH000300", "trade_kind": "BUY", "amount": 1000, "idempotency_key": "web-test-1",
        }, cookie=cookie, csrf=csrf)
        self.assertEqual(r2["trade"]["trade_id"], tid)

        st, _, tl = self.req("GET", "/api/trades", cookie=cookie)
        self.assertEqual(len(tl["trades"]), 1)

        # 撤销后为空
        st, _, d = self.req("POST", "/api/trades/delete", {"trade_id": tid}, cookie=cookie, csrf=csrf)
        self.assertTrue(d["ok"])
        st, _, tl2 = self.req("GET", "/api/trades", cookie=cookie)
        self.assertEqual(len(tl2["trades"]), 0)

        # 修改全局配置（本地 Windows 无 crontab，仅保存配置）
        st, _, c = self.req("POST", "/api/config", {"global": {"default_tranche_amount": 1500, "check_time": "14:35"}}, cookie=cookie, csrf=csrf)
        self.assertTrue(c["ok"], c)
        st, _, cfg = self.req("GET", "/api/config", cookie=cookie)
        self.assertEqual(cfg["config"]["default_tranche_amount"], 1500)
        self.assertEqual(cfg["config"]["check_time"], "14:35")

        # 导出 CSV
        st, hd, raw = self.req("GET", "/api/export.csv?type=positions", cookie=cookie)
        self.assertEqual(st, 200)

    def test_dismiss_fast_and_no_network(self):
        import time
        from src import datasources
        # 禁止任何网络请求：一旦写接口内部发起基金净值/估值网络请求立即报错
        orig_nav = datasources.fetch_fund_nav_and_status
        orig_val = datasources.fetch_valuation_history
        orig_q = datasources.fetch_quote
        def forbid(*a, **kw):
            raise AssertionError("写接口不应触发网络行情/净值请求！")
        datasources.fetch_fund_nav_and_status = forbid
        datasources.fetch_valuation_history = forbid
        datasources.fetch_quote = forbid
        try:
            # 先在账本里放入一条首仓 pending_signal
            cookie, csrf, _ = self.login("")
            from src import ledger as L
            store = self.ctx.store
            def seed(lg):
                lg.setdefault("signal_state", {}).setdefault("SH000300", L.default_sig_state())
                lg["signal_state"]["SH000300"]["pending_signal"] = {
                    "type": "BUY", "is_first_buy": True, "amount": 1000, "signal_date": "2026-12-29",
                    "reason": "测试首仓信号", "suggest_fund_code": "110020", "suggest_fund_name": "测试沪深300联接A",
                }
            store.update(seed, make_backup=False)
            run_check_mod = __import__("src.run_check", fromlist=["rebuild_snapshot_local"])
            run_check_mod.rebuild_snapshot_local(self.base_dir)

            t0 = time.time()
            st, _, r = self.req("POST", "/api/signals/dismiss", {"fund_key": "SH000300"}, cookie=cookie, csrf=csrf)
            dt = time.time() - t0
            self.assertEqual(st, 200, r)
            self.assertTrue(r.get("ok", True))
            self.assertLess(dt, 1.0, f"忽略接口耗时过长({dt:.2f}s)，疑似仍含网络阻塞")

            st, _, ov = self.req("GET", "/api/overview", cookie=cookie)
            item = [x for x in ov["snapshot"]["funds"] if x["index_code"] == "SH000300"][0]
            self.assertIsNone(item["pending_signal"])
            self.assertIn("冷却", item["status_text"])
        finally:
            datasources.fetch_fund_nav_and_status = orig_nav
            datasources.fetch_valuation_history = orig_val
            datasources.fetch_quote = orig_q

    def test_crontab_line_replacement_pure(self):
        lines = [
            "0 2 * * * /bin/bash /home/sking/podman/pingyan/backup/backup.sh",
            "# >>> fund-4pct-dingtou >>>",
            "30 14 * * 1-5 cd /home/sking/fund-dingtou && /usr/bin/python3 src/run_check.py >> logs/check.log 2>&1",
            "30 21 * * 1-5 cd /home/sking/fund-dingtou && /usr/bin/python3 src/run_check.py --settle-only >> logs/settle.log 2>&1",
            "# <<< fund-4pct-dingtou <<<",
        ]
        out = webapp.update_crontab_time_in_lines(lines, "14:45")
        self.assertEqual(out[0], lines[0])
        self.assertTrue(out[2].startswith("45 14 * * 1-5 cd "))
        self.assertEqual(out[3], lines[3])  # 晚间回填行不受影响
        self.assertEqual(out[4], lines[4])


if __name__ == "__main__":
    unittest.main()
