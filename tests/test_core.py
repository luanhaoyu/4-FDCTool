# -*- coding: utf-8 -*-
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import core


def make_fund(code="T1", group="G01", priority=1, enabled=True, ready=True, val_type="PE", obs=False, tranche=1000, max_t=10):
    return {
        "index_code": code, "name": f"指数{code}", "group": group, "group_name": f"组{group}",
        "priority": priority, "enabled": enabled, "signal_ready": ready, "valuation_type": val_type,
        "history_relaxed": False, "observation_group": obs, "tranche_amount": tranche, "max_tranches": max_t,
        "fund_code": "110020", "fund_name": "测试基金A", "alt_fund_codes": [],
    }


def make_derived(shares=0, cost=0, tranches=0, nav=None, ref=None, realized=0.0):
    return {
        "shares": shares, "cost": cost, "tranches_used": tranches,
        "last_buy_nav": nav, "last_buy_ref_price": ref, "last_buy_confirm_date": "2026-01-01" if nav else None,
        "realized_pnl": realized,
    }


def make_mkt(pct, nav_now=1.0, sg="开放申购"):
    return {
        "valuation_ok": True, "valuation_stale": False, "val_val": 12.0, "val_pct": pct,
        "q20": 11.0, "q50": 13.0, "q80": 15.0, "val_date": "2026-12-28", "history_years": 9.9,
        "est_nav_now": nav_now, "today_chg_ratio": -0.01, "fund_nav_latest": 1.0, "fund_nav_date": "2026-12-28",
        "sg_status": sg, "alt_suggestion": None,
    }


class TestValuationStats(unittest.TestCase):
    def test_percentile_and_quantiles(self):
        # 1..100 共100个值，最新值是 100 -> 分位 100%
        pts = [(1700000000000 + i * 86400000, float(i + 1)) for i in range(100)]
        st = core.calc_valuation_stats(pts)
        self.assertEqual(st["val"], 100.0)
        self.assertAlmostEqual(st["pct"], 100.0)
        self.assertAlmostEqual(st["q20"], 20.8, places=2)
        self.assertAlmostEqual(st["q50"], 50.5, places=2)
        self.assertAlmostEqual(st["q80"], 80.2, places=2)

    def test_zone_boundaries(self):
        self.assertEqual(core.valuation_zone(19.99, 50, 80)[0], "低估")
        self.assertEqual(core.valuation_zone(20.0, 50, 80)[0], "合理偏低")
        self.assertEqual(core.valuation_zone(50.0, 50, 80)[0], "合理偏低")
        self.assertEqual(core.valuation_zone(50.01, 50, 80)[0], "合理偏高")
        self.assertEqual(core.valuation_zone(80.0, 50, 80)[0], "合理偏高")
        self.assertEqual(core.valuation_zone(80.01, 50, 80)[0], "高估")


class TestBuySellRules(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "drop_pct": 0.04, "buy_max_percentile": 50, "tp_percentile": 80, "tp_batches": 3,
            "default_tranche_amount": 1000, "default_max_tranches": 10,
        }

    def ev(self, pct, derived=None, sig=None, m=None, fc=None, held=None):
        d = derived or make_derived()
        s = sig or {}
        mm = m or make_mkt(pct, nav_now=1.0)
        ff = fc or make_fund()
        return core.evaluate_one(ff, d, s, mm, self.cfg, "2026-12-29", held or [])

    def test_first_buy_under_50(self):
        r = self.ev(48.5)
        self.assertIsNotNone(r["candidate_signal"])
        self.assertTrue(r["candidate_signal"]["is_first_buy"])
        self.assertEqual(r["candidate_signal"]["amount"], 1000)

    def test_no_buy_above_50_even_drop4(self):
        d = make_derived(shares=1000, cost=1000, tranches=1, nav=1.0, ref=100.0)
        r = self.ev(50.01, derived=d, m=make_mkt(50.01, nav_now=0.94))
        self.assertIsNone(r["candidate_signal"])
        self.assertIn("纪律不买", r["status_text"])

    def test_add_position_exact_4pct_threshold(self):
        d = make_derived(shares=1000, cost=1000, tranches=1, nav=1.0, ref=100.0)
        # 跌 3.99% 不买（锚点净值 1.0，当前估算 0.9601）
        r1 = self.ev(40.0, derived=d, m=make_mkt(40.0, nav_now=0.9601))
        self.assertIsNone(r1["candidate_signal"])
        # 恰好 -4.00% 买（估算净值 0.96）
        r2 = self.ev(40.0, derived=d, m=make_mkt(40.0, nav_now=0.96))
        self.assertIsNotNone(r2["candidate_signal"])
        self.assertFalse(r2["candidate_signal"]["is_first_buy"])

    def test_cash_dividend_does_not_trigger_fake_drop(self):
        # 锚点净值 1.0，现金分红 0.06 后净值 0.94（名义跌了 6%，但分红因子 0.94 把锚点调为 0.94，实际跌幅 0% 不买）
        d = make_derived(shares=1000, cost=1000, tranches=1, nav=1.0, ref=100.0)
        m = make_mkt(40.0, nav_now=0.94)
        m["div_factor"] = core.calc_div_factor_since(
            [{"date": "2026-01-01", "nav": 1.0, "div": 0.0}, {"date": "2026-01-02", "nav": 0.94, "div": 0.06}],
            "2026-01-01",
        )
        r = self.ev(40.0, derived=d, m=m)
        self.assertAlmostEqual(r["anchor_nav"], 0.94, places=4)
        self.assertIsNone(r["candidate_signal"])

    def test_gap_down_only_one_tranche(self):
        d = make_derived(shares=1000, cost=1000, tranches=1, nav=1.0, ref=100.0)
        r = self.ev(35.0, derived=d, m=make_mkt(35.0, nav_now=0.88))
        self.assertIsNotNone(r["candidate_signal"])
        self.assertEqual(r["candidate_signal"]["amount"], 1000)

    def test_max_tranches_stop(self):
        d = make_derived(shares=5000, cost=5000, tranches=10, nav=1.0, ref=100.0)
        r = self.ev(10.0, derived=d, m=make_mkt(10.0, nav_now=0.50))
        self.assertIsNone(r["candidate_signal"])
        self.assertIn("上限", r["status_text"])

    def test_group_mutex_lock(self):
        # 同组已有其他标的持仓 -> 空仓本标的不发首仓
        r = self.ev(15.0, held=["同组持仓A"])
        self.assertIsNone(r["candidate_signal"])
        self.assertIn("互斥锁定", r["status_text"])

    def test_tp_batches_progression_and_no_buy_during_tp(self):
        # 第1批：shares=300 -> 100份；且即使跌很多也不发买入
        d = make_derived(shares=300, cost=300, tranches=2, nav=1.0, ref=100.0)
        r1 = self.ev(85.0, derived=d, m=make_mkt(85.0, nav_now=0.6))
        self.assertEqual(r1["candidate_signal"]["type"], "SELL_TP")
        self.assertEqual(r1["candidate_signal"]["suggested_shares"], 100)

        # 第2批：已确认1批，剩200份 -> rem=2 -> 100份
        s2 = {"tp_active": True, "tp_batches_confirmed": 1}
        r2 = self.ev(78.0, derived=make_derived(shares=200, cost=200, tranches=2, nav=1, ref=100), sig=s2, m=make_mkt(78.0, nav_now=0.9))
        self.assertTrue(r2["tp_active"])
        self.assertEqual(r2["candidate_signal"]["type"], "SELL_TP")
        self.assertEqual(r2["candidate_signal"]["suggested_shares"], 100)

        # 第3批：已确认2批，剩100份 -> rem=1 -> 剩余全部100份
        s3 = {"tp_active": True, "tp_batches_confirmed": 2}
        r3 = self.ev(65.0, derived=make_derived(shares=100, cost=100, tranches=2, nav=1, ref=100), sig=s3, m=make_mkt(65.0, nav_now=0.85))
        self.assertEqual(r3["candidate_signal"]["suggested_shares"], 100)

    def test_stale_valuation_blocks_buy(self):
        m = make_mkt(10.0)
        m["valuation_stale"] = True
        r = self.ev(10.0, m=m)
        self.assertIsNone(r["candidate_signal"])

    def test_paused_sg_switch_to_alt(self):
        fc = make_fund()
        m = make_mkt(10.0, sg="暂停申购")
        m["alt_suggestion"] = {"fund_code": "999999", "fund_name": "备选联接A", "sg_status": "开放申购"}
        r = self.ev(10.0, m=m, fc=fc)
        self.assertIsNotNone(r["candidate_signal"])
        self.assertEqual(r["candidate_signal"]["suggest_fund_code"], "999999")

    def test_same_group_dedup_and_priority_fallback(self):
        f1 = make_fund("A", "G01", priority=1)
        f2 = make_fund("B", "G01", priority=2)
        f3 = make_fund("C", "G02", priority=1)
        # A 估值超标(60%)不满足，B(30%)与C(20%)满足 -> B 与 C 各组代表保留，A 无候选
        rA = core.evaluate_one(f1, make_derived(), {}, make_mkt(60.0), self.cfg, "2026-12-29", [])
        rB = core.evaluate_one(f2, make_derived(), {}, make_mkt(30.0), self.cfg, "2026-12-29", [])
        rC = core.evaluate_one(f3, make_derived(), {}, make_mkt(20.0), self.cfg, "2026-12-29", [])
        res = core.group_members_for_selection([rA, rB, rC], self.cfg)
        self.assertIsNone(res[0]["candidate_signal"])
        self.assertIsNotNone(res[1]["candidate_signal"])  # B 作为满足条件的优先代表
        self.assertIsNotNone(res[2]["candidate_signal"])  # C 属于不同组不受影响

        # A 与 B 都满足（30% vs 20%），按 priority A 优先，B 被标记同组备选
        rA2 = core.evaluate_one(f1, make_derived(), {}, make_mkt(30.0), self.cfg, "2026-12-29", [])
        res2 = core.group_members_for_selection([rA2, rB], self.cfg)
        self.assertIsNotNone(res2[0]["candidate_signal"])
        self.assertIsNone(res2[1]["candidate_signal"])
        self.assertTrue(res2[1]["suppressed_by_group"])


if __name__ == "__main__":
    unittest.main()
