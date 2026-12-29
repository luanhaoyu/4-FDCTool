# -*- coding: utf-8 -*-
import datetime
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import ledger as L, webapp


class TestCrossPlatformSupport(unittest.TestCase):
    def test_ensure_secrets_auto_init_and_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 场景1：完全没有任何 secrets.json 时自动生成初始随机密码
            pw1 = webapp.ensure_secrets_initialized(tmp)
            self.assertIsNotNone(pw1)
            auth = webapp.AuthManager(tmp)
            self.assertTrue(auth.verify_password(pw1))
            self.assertFalse(auth.verify_password("wrong-password"))
            # 再次调用不覆盖密码
            pw2 = webapp.ensure_secrets_initialized(tmp)
            self.assertIsNone(pw2)
            self.assertTrue(auth.verify_password(pw1))
            with open(os.path.join(tmp, "secrets.json"), encoding="utf-8") as f:
                perm_check = json.load(f)
            self.assertTrue(bool(perm_check.get("session_secret")))

        # 场景2：支持环境变量 FUND_ADMIN_PASSWORD 指定初始密码
        with tempfile.TemporaryDirectory() as tmp2:
            with mock.patch.dict(os.environ, {"FUND_ADMIN_PASSWORD": "MyCustomPass123"}):
                pw = webapp.ensure_secrets_initialized(tmp2)
                self.assertEqual(pw, "MyCustomPass123")
                self.assertTrue(webapp.AuthManager(tmp2).verify_password("MyCustomPass123"))

    def test_builtin_scheduler_due_key_logic(self):
        sched = webapp.BuiltinScheduler("/tmp/unused")
        d1 = datetime.datetime(2026, 12, 29, 14, 29, 0)  # 14:29 未到 14:30
        self.assertIsNone(sched.due_key(d1, "14:30", "check"))
        d2 = datetime.datetime(2026, 12, 29, 14, 30, 0)
        k1 = sched.due_key(d2, "14:30", "check")
        self.assertIsNotNone(k1)
        d3 = datetime.datetime(2026, 12, 29, 14, 59, 59)
        k2 = sched.due_key(d3, "14:30", "check")
        # 同一天同一目标时间点产生的 key 必须相同，保证一天只触发一次
        self.assertEqual(k1, k2)
        # 次日 key 不同，可再次触发
        d4 = datetime.datetime(2026, 12, 30, 14, 31, 0)
        self.assertNotEqual(k1, sched.due_key(d4, "14:30", "check"))
        # 非法时间格式返回 None
        self.assertIsNone(sched.due_key(d1, "25:99", "check"))

    def test_non_blocking_file_lock_mutex(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "test.lock")
            with L.NonBlockingFileLock(p) as l1:
                self.assertTrue(l1.acquired)
                with L.NonBlockingFileLock(p) as l2:
                    self.assertFalse(l2.acquired, "同一路径锁未释放时第二个非阻塞锁不应获取成功")
            # 释放后可重新获取
            with L.NonBlockingFileLock(p) as l3:
                self.assertTrue(l3.acquired)


if __name__ == "__main__":
    unittest.main()
