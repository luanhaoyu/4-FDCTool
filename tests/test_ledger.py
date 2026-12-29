# -*- coding: utf-8 -*-
import copy
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import core, ledger as L


def cfg_two_funds():
    return {
        "drop_pct": 0.04, "buy_max_percentile": 50, "tp_percentile": 80, "tp_batches": 3,
        "default_tranche_amount": 1000, "default_max_tranches": 10,
        "funds": [
            {"index_code": "F1", "name": "标的1", "group": "G1", "group_name": "组1", "priority": 1, "enabled": True,
             "signal_ready": True, "valuation_type": "PE", "fund_code": "111111", "fund_name": "基金1A", "tranche_amount": 1000, "max_tranches": 10,
             "quote_secid": "1.510300"},
            {"index_code": "F2", "name": "标的2", "group": "G1", "group_name": "组1", "priority": 2, "enabled": True,
             "signal_ready": True, "valuation_type": "PE", "fund_code": "222222", "fund_name": "基金2A", "tranche_amount": 1000, "max_tranches": 10},
        ],
    }


class TestLedgerReplayAndSettle(unittest.TestCase):
    def test_pending_buy_settle_and_qdii(self):
        lg = L.new_ledger()
        t = L.add_trade(lg, "BUY", "F1", "111111", "基金1A", amount=1000, shares=500, confirm_nav_date="2026-12-28",
                        order_date="2026-12-28", order_time="14:40", status="PENDING_NAV")
        st = L.rebuild_derived(cfg_two_funds(), lg)["F1"]
        self.assertEqual(st["tranches_used"], 1)  # pending 预占份数

        # 模拟 QDII：12-28 净值延迟到 12-30 才公布，但 FSRQ 为 2026-12-28，单位净值 1.6
        def fake_nav(fc):
            return {"latest_nav": 1.6, "latest_nav_date": "2026-12-28", "sg_status": "开放申购",
                    "rows": [{"date": "2026-12-28", "nav": 1.6, "sg_status": "开放申购"}]}

        res = L.settle_pending_trades(lg, fake_nav, lambda qs, dt: 3.5, cfg_two_funds())
        self.assertEqual(len(res["settled"]), 1)
        st2 = L.rebuild_derived(cfg_two_funds(), lg)["F1"]
        self.assertAlmostEqual(st2["shares"], 1000 / 1.6, places=3)
        self.assertEqual(st2["last_buy_nav"], 1.6)
        self.assertEqual(st2["last_buy_ref_price"], 3.5)
        self.assertEqual(lg["trades"][0]["status"], "SETTLED")

    def test_idempotency_key_dedup(self):
        lg = L.new_ledger()
        L.add_trade(lg, "BUY", "F1", "111111", "基金1A", 1000, 600, "2026-12-28", status="PENDING_NAV", idempotency_key="abc")
        L.add_trade(lg, "BUY", "F1", "111111", "基金1A", 1000, 600, "2026-12-28", status="PENDING_NAV", idempotency_key="abc")
        self.assertEqual(len(lg["trades"]), 1)

    def test_replay_sell_and_undo(self):
        lg = L.new_ledger()
        L.add_trade(lg, "BUY", "F1", "111111", "基金1A", 1000, 1000, "2026-01-01", nav=1.0, status="SETTLED", anchor_ref_price=100.0)
        L.add_trade(lg, "BUY", "F1", "111111", "基金1A", 1000, 1000 / 0.96, "2026-01-10", nav=0.96, status="SETTLED", anchor_ref_price=96.0)
        st1 = L.rebuild_derived(cfg_two_funds(), lg)["F1"]
        self.assertEqual(st1["tranches_used"], 2)
        self.assertAlmostEqual(st1["last_buy_nav"], 0.96)
        self.assertAlmostEqual(st1["last_buy_ref_price"], 96.0)

        # 止盈卖出一半（1000份）advance_tp=True
        lg["signal_state"]["F1"] = L.default_sig_state()
        lg["signal_state"]["F1"]["tp_active"] = True
        s = L.add_trade(lg, "SELL", "F1", "111111", "基金1A", amount=2000, shares=1000, confirm_nav_date="2026-03-01",
                        nav=2.0, status="SETTLED", advance_tp=True, is_tp=True)
        st2 = L.rebuild_derived(cfg_two_funds(), lg)["F1"]
        # 总成本 2000，原总份额约 2041.6667，卖 1000 份结转成本约 980.40，盈利约 1019.60
        self.assertGreater(st2["realized_pnl"], 1000)
        self.assertEqual(lg["signal_state"]["F1"]["tp_batches_confirmed"], 1)

        # 撤销这笔卖出 -> 份额、成本、份数与止盈批次全部回滚正确
        L.delete_trade(lg, s["trade_id"])
        st3 = L.rebuild_derived(cfg_two_funds(), lg)["F1"]
        self.assertEqual(st3["shares"], st1["shares"])
        self.assertEqual(st3["cost"], st1["cost"])
        self.assertEqual(st3["tranches_used"], 2)
        self.assertEqual(lg["signal_state"]["F1"]["tp_batches_confirmed"], 0)

    def test_full_sell_resets_round(self):
        lg = L.new_ledger()
        L.add_trade(lg, "BUY", "F1", "111111", "基金1A", 1000, 1000, "2026-01-01", nav=1.0, status="SETTLED")
        L.add_trade(lg, "SELL", "F1", "111111", "基金1A", 1100, 1000, "2026-03-01", nav=1.1, status="SETTLED")
        lg["signal_state"]["F1"] = L.default_sig_state()
        lg["signal_state"]["F1"]["pending_signal"] = {"type": "SELL_TP", "is_first_buy": False}
        lg["signal_state"]["F1"]["tp_active"] = True
        derived_all = L.rebuild_derived(cfg_two_funds(), lg)
        st = derived_all["F1"]
        L.reconcile_states(lg, derived_all)
        self.assertEqual(st["shares"], 0)
        self.assertEqual(st["tranches_used"], 0)
        self.assertEqual(st["round_id"], 2)
        self.assertFalse(lg["signal_state"]["F1"]["tp_active"])
        self.assertIsNone(lg["signal_state"]["F1"]["pending_signal"])

    def test_calibration(self):
        lg = L.new_ledger()
        L.add_calibration(lg, "F1", "111111", "基金1A", target_shares=5000, target_avg_cost=1.2, anchor_nav=1.1, anchor_ref_price=100.0)
        st = L.rebuild_derived(cfg_two_funds(), lg)["F1"]
        self.assertEqual(st["shares"], 5000)
        self.assertAlmostEqual(st["cost"], 6000)
        self.assertEqual(st["tranches_used"], 1)
        self.assertEqual(st["last_buy_nav"], 1.1)


class TestSignalDedupAndDismiss(unittest.TestCase):
    def test_apply_updates_dedup_and_expire(self):
        cfg = cfg_two_funds()
        lg = L.new_ledger()
        m = {"valuation_ok": True, "valuation_stale": False, "val_val": 12, "val_pct": 30, "q20": 11, "q50": 13, "q80": 15,
             "val_date": "2026-12-28", "history_years": 9.9, "ref_price_now": 100.0, "today_chg_ratio": 0, "fund_nav_latest": 1, "fund_nav_date": "2026-12-28", "sg_status": "开放申购", "alt_suggestion": None}
        ev1 = [core.evaluate_one(cfg["funds"][0], L.rebuild_derived(cfg, lg)["F1"], {}, m, cfg, "2026-12-29", [])]
        ev1 = core.group_members_for_selection(ev1, cfg)
        u1 = L.apply_signal_updates(cfg, lg, ev1, "2026-12-29 14:30:00", "2026-12-29")
        self.assertEqual(len(u1["to_notify"]), 1)
        self.assertIsNotNone(lg["signal_state"]["F1"]["pending_signal"])

        # 第二次检查同样满足，但默认不重复推
        lg2 = copy.deepcopy(lg)
        ev2 = [core.evaluate_one(cfg["funds"][0], L.rebuild_derived(cfg, lg2)["F1"], lg2["signal_state"]["F1"], m, cfg, "2026-12-30", [])]
        ev2 = core.group_members_for_selection(ev2, cfg)
        u2 = L.apply_signal_updates(cfg, lg2, ev2, "2026-12-30 14:30:00", "2026-12-30")
        self.assertEqual(len(u2["to_notify"]), 0)

        # 若开启 repeat_unconfirmed_daily 且今日未通知 -> 重复推
        cfg_rep = dict(cfg, repeat_unconfirmed_daily=True)
        lg3 = copy.deepcopy(lg)
        ev3 = [core.evaluate_one(cfg_rep["funds"][0], L.rebuild_derived(cfg_rep, lg3)["F1"], lg3["signal_state"]["F1"], m, cfg_rep, "2026-12-30", [])]
        u3 = L.apply_signal_updates(cfg_rep, lg3, ev3, "2026-12-30 14:30:00", "2026-12-30")
        self.assertEqual(len(u3["to_notify"]), 1)
        self.assertTrue(u3["to_notify"][0]["is_repeat"])

        # 若估值升到 60% 不再满足买入 -> 原 pending 清理并进入 expired
        m_high = dict(m, val_pct=60.0)
        lg4 = copy.deepcopy(lg)
        ev4 = [core.evaluate_one(cfg["funds"][0], L.rebuild_derived(cfg, lg4)["F1"], lg4["signal_state"]["F1"], m_high, cfg, "2026-12-30", [])]
        u4 = L.apply_signal_updates(cfg, lg4, ev4, "2026-12-30 14:30:00", "2026-12-30")
        self.assertIsNone(lg4["signal_state"]["F1"]["pending_signal"])
        self.assertEqual(len(u4["expired"]), 1)

    def test_dismiss_first_and_add_anchor(self):
        cfg = cfg_two_funds()
        lg = L.new_ledger()
        m_low = {"valuation_ok": True, "valuation_stale": False, "val_val": 10, "val_pct": 30, "val_date": "2026-12-29",
                 "ref_price_now": 100.0, "today_chg_ratio": 0, "fund_nav_latest": 1.0, "sg_status": "开放申购"}
        ev = [core.evaluate_one(cfg["funds"][0], L.rebuild_derived(cfg, lg)["F1"], {}, m_low, cfg, "2026-12-29", [])]
        L.apply_signal_updates(cfg, lg, ev, "2026-12-29 14:30:00", "2026-12-29")
        # 忽略首仓 -> 进入 7 天冷却
        r = L.dismiss_pending_signal(lg, "F1", 1.0, 100.0, 30.0, "2026-12-29")
        self.assertTrue(r["ok"])
        self.assertIsNotNone(lg["signal_state"]["F1"]["first_buy_snooze_until"])
        # 次日估值仍在30% -> 冷却期内不发信号
        m_next = dict(m_low, val_pct=30.0)
        ev2 = core.evaluate_one(cfg["funds"][0], L.rebuild_derived(cfg, lg)["F1"], lg["signal_state"]["F1"], m_next, cfg, "2026-12-30", [])
        self.assertIsNone(ev2["candidate_signal"])
        # 估值分位再降 >=5%（到 25%）-> 提前解除冷却发信号
        m_drop = dict(m_low, val_pct=25.0)
        ev3 = core.evaluate_one(cfg["funds"][0], L.rebuild_derived(cfg, lg)["F1"], lg["signal_state"]["F1"], m_drop, cfg, "2026-12-30", [])
        self.assertIsNotNone(ev3["candidate_signal"])

        # 持仓加仓忽略：忽略时 ref=90，下次 ref=87（较90只跌3.3%）不发，ref=86.4（跌4%）发
        lg2 = L.new_ledger()
        L.add_trade(lg2, "BUY", "F1", "111111", "基金1A", 1000, 1000, "2026-01-01", nav=1.0, status="SETTLED", anchor_ref_price=100)
        sig0 = L.default_sig_state()
        m88 = dict(m_low, val_pct=30, est_nav_now=0.88, fund_nav_latest=0.88)  # 估算净值跌到0.88，较1.0跌12%触发加仓
        ev_a = core.evaluate_one(cfg["funds"][0], L.rebuild_derived(cfg, lg2)["F1"], sig0, m88, cfg, "2026-12-29", [])
        L.apply_signal_updates(cfg, lg2, [ev_a], "2026-12-29 14:30:00", "2026-12-29")
        L.dismiss_pending_signal(lg2, "F1", 0.88, None, 30.0, "2026-12-29")  # 忽略时锚点移到正式净值 0.88
        m87 = dict(m_low, val_pct=30, est_nav_now=0.85, fund_nav_latest=0.85)  # 较0.88跌3.4% <4%
        st2 = L.rebuild_derived(cfg, lg2)["F1"]
        ev_b = core.evaluate_one(cfg["funds"][0], st2, lg2["signal_state"]["F1"], m87, cfg, "2026-12-30", [])
        self.assertIsNone(ev_b["candidate_signal"])
        m8448 = dict(m_low, val_pct=30, est_nav_now=0.8448, fund_nav_latest=0.8448)  # 较0.88恰好跌4%
        ev_c = core.evaluate_one(cfg["funds"][0], st2, lg2["signal_state"]["F1"], m8448, cfg, "2026-12-30", [])
        self.assertIsNotNone(ev_c["candidate_signal"])


class TestConcurrentStore(unittest.TestCase):
    def test_concurrent_updates_no_lost_trade(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = L.LedgerStore(tmp)
            def worker(i):
                def fn(lg):
                    L.add_trade(lg, "BUY", "F1", "111111", "基金1A", 100, 100, "2026-12-28",
                                idempotency_key=f"key-{i}", status="SETTLED", nav=1.0)
                store.update(fn, make_backup=False)
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
            for t in threads: t.start()
            for t in threads: t.join()
            lg = store.load()
            self.assertEqual(len(lg["trades"]), 20)


if __name__ == "__main__":
    unittest.main()
