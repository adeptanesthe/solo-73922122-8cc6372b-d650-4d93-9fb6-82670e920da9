"""更正重算与差额办款测试：两次更正、重算中办款、旧表单退回、失败回滚、旧库迁移。

运行：python3 -I tests/test_recompute.py
（依赖仅标准库；运行时把仓库根目录加入 sys.path）
"""
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db as dbmod          # noqa: E402
from app import service              # noqa: E402


def _confirmed_day(conn, orders, base=12345, adj=12, threshold=50):
    """建日、录单、封单、定价、出单，返回 (day_id, 出单结果)。

    单位均为整数 micro/份额：base 基础净值、adj 每份调价额、threshold 净份额门槛。
    """
    day = service.ensure_first_day(conn, "2026-12-01")
    day_id = day["day_id"]
    for no, kind, sh in orders:
        service.submit_order(conn, no, kind, str(sh))
    service.close_day(conn, day_id)
    service.save_pricing(conn, day_id, base, adj, threshold)
    result = service.confirm_day(conn, day_id)
    return day_id, result


class RecomputeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.conn = dbmod.connect(self.db_path)
        dbmod.init_db(self.conn)
        # 申购 100+120，赎回 60：净申购 160 >= 门槛 50 -> 上调
        self.day_id, self.v1 = _confirmed_day(
            self.conn,
            [("1001", "sub", 100), ("1002", "sub", 120), ("2001", "red", 60)])

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def reopen(self):
        self.conn.close()
        self.conn = dbmod.connect(self.db_path)
        return self.conn

    def _amap(self, result):
        return {r["order_no"]: r["amount_cents"] for r in result["allocations"]}

    def test_01_two_corrections_and_due_formula(self):
        # v1：base 1.2345 + adj 0.0012 = 1.2357
        v1 = self._amap(self.v1)
        # 1001: 100*12357=1235700 micro -> 12357 分；2001: 60*12357=741420 -> 7414 分
        self.assertEqual(v1["1001"], 12357)
        self.assertEqual(v1["2001"], 7414)

        # 第一次更正：基础净值 1.2300，沿用调价额/门槛/份额 -> 1.2312
        r2 = service.recompute_pricing(self.conn, self.day_id, 12300)
        self.assertEqual(r2["version"], 2)
        self.assertEqual(r2["final_nav"], 12312)
        day = service.get_day(self.conn, self.day_id)
        self.assertEqual(day["status"], "recomputing")   # 新款尚未生效
        # 待生效期间对外仍是第 1 版
        view = service.get_order_counter(self.conn, "1001")
        self.assertEqual(view["active_version"], 1)
        self.assertEqual(view["active_amount_cents"], 12357)
        self.assertEqual(view["pending_amount_cents"],
                         self._amap(r2)["1001"])

        # 整日新款一起生效
        a2 = service.activate_recompute(self.conn, self.day_id)
        self.assertEqual(a2["version"], 2)
        day = service.get_day(self.conn, self.day_id)
        self.assertEqual(day["status"], "confirmed")
        self.assertEqual(day["pricing_version"], 2)
        self.assertEqual(day["base_nav"], 12300)

        # 待办 = 重算款 − 原确认款（申购为正）；1001: 100*12312=1231200 -> 12312
        view = service.get_order_counter(self.conn, "1001")
        self.assertEqual(view["active_amount_cents"], 12312)
        self.assertEqual(view["due_cents"], 12312 - 12357)   # -45：基金应退 0.45 元
        # 赎回 2001：60*12312=738720 -> 7387 分；赎回为负
        view_r = service.get_order_counter(self.conn, "2001")
        self.assertEqual(view_r["due_cents"], -(7387 - 7414))  # +27：柜台补 0.27 元

        # 第二次更正：基础净值 1.2400 -> 1.2412
        r3 = service.recompute_pricing(self.conn, self.day_id, 12400)
        service.activate_recompute(self.conn, self.day_id)
        day = service.get_day(self.conn, self.day_id)
        self.assertEqual(day["pricing_version"], 3)
        self.assertEqual(day["final_nav"], 12412)
        # 原确认款始终是第 1 版；待办仍以原确认款为基准
        view = service.get_order_counter(self.conn, "1001")
        # 100*12412=1241200 -> 12412 分
        self.assertEqual(view["original_amount_cents"], 12357)
        self.assertEqual(view["active_amount_cents"], 12412)
        self.assertEqual(view["due_cents"], 12412 - 12357)   # +55

        # 版本留痕：3 个版本，状态正确
        versions = service.list_pricing_versions(self.conn, self.day_id)
        self.assertEqual([v["version"] for v in versions], [1, 2, 3])
        self.assertEqual([v["status"] for v in versions],
                         ["superseded", "superseded", "active"])
        # 原确认单照常可查（version=1 行仍在）
        c1 = service.list_confirmations(self.conn, self.day_id, version=1)
        self.assertEqual(len(c1), 3)
        self.assertTrue(all(c["version"] == 1 for c in c1))
        allc = service.list_confirmations(self.conn, self.day_id)
        self.assertEqual(len(allc), 9)

    def test_02_settle_during_recompute_merges_into_new_balance(self):
        # v1 出单后立刻第二次版本（先不生效）
        r2 = service.recompute_pricing(self.conn, self.day_id, 12300)
        new_1001 = self._amap(r2)["1001"]   # 12312

        # 重算待生效期间：待办按上一版（v1）计算 -> 差额为 0，不能办款
        view = service.get_order_counter(self.conn, "1001")
        self.assertEqual(view["due_cents"], 0)
        with self.assertRaises(service.ServiceError):
            service.settle_order(self.conn, "1001", 100)

        # 生效后待办为 -45（基金付款 0.45）；先办一笔 -30（基金先付 0.30）
        service.activate_recompute(self.conn, self.day_id)
        s = service.settle_order(self.conn, "1001", -30)
        self.assertEqual(s["due_after_cents"], -45 - (-30))   # -15

        # 第二次更正（v3 更高净值 1.2400 -> 1.2412，1001 新额 12412），待生效期间
        r3 = service.recompute_pricing(self.conn, self.day_id, 12400)
        self.assertEqual(self._amap(r3)["1001"], 12412)
        # 待生效：仍按 v2 款 12312 计待办 = -45 -(-30) = -15，上一版差额可继续办
        view = service.get_order_counter(self.conn, "1001")
        self.assertEqual(view["active_version"], 2)
        self.assertEqual(view["due_cents"], -15)
        service.settle_order(self.conn, "1001", -15)           # 办清上一版
        view = service.get_order_counter(self.conn, "1001")
        self.assertEqual(view["due_cents"], 0)

        # 生效 v3：先入账的两笔自动并入新余额
        service.activate_recompute(self.conn, self.day_id)
        view = service.get_order_counter(self.conn, "1001")
        # 待办 = 12412 − 12357（原确认）− (-45 已办) = 55 + 45 = 100
        self.assertEqual(view["settled_sum_cents"], -45)
        self.assertEqual(view["due_cents"], 12412 - 12357 - (-45))
        self.assertEqual(view["due_cents"], 100)

        # 办清后再办被拒收；重送同号同内容也退回并显示余额
        service.settle_order(self.conn, "1001", 100)
        view = service.get_order_counter(self.conn, "1001")
        self.assertEqual(view["due_cents"], 0)
        with self.assertRaises(service.ServiceError):
            service.settle_order(self.conn, "1001", 1)
        with self.assertRaises(service.Rejected):
            service.submit_order(self.conn, "1001", "sub", "100")

    def test_03_resend_after_correction_rejected_even_if_same_amount(self):
        # 未更正（第 1 版）出单后，同号同内容重送仍按原规则幂等，不退回
        row, note = service.submit_order(self.conn, "1001", "sub", "100")
        self.assertEqual(row["order_no"], "1001")
        self.assertIn("重复报送", note)

        # 选一个重算后金额恰好不变的单：再更正回原净值 1.2345
        service.recompute_pricing(self.conn, self.day_id, 12300)
        service.activate_recompute(self.conn, self.day_id)
        service.recompute_pricing(self.conn, self.day_id, 12345)
        service.activate_recompute(self.conn, self.day_id)
        view = service.get_order_counter(self.conn, "1002")
        self.assertEqual(view["active_amount_cents"],
                         view["original_amount_cents"])   # 金额恰好相同
        # 即使金额相同，生效版本 > 1，旧表单重送仍退回
        with self.assertRaises(service.Rejected) as ctx:
            service.submit_order(self.conn, "1002", "sub", "120")
        self.assertIn("退回", str(ctx.exception))
        self.assertIn("当前确认金额", str(ctx.exception))

    def test_04_failed_recompute_rolls_back_keeps_previous_version(self):
        # 非法更正（非正数）：页面/API 由 parse_price 拦截，服务层直接调也须拒绝
        with self.assertRaises(service.ServiceError):
            service.recompute_pricing(self.conn, self.day_id, -100)
        with self.assertRaises(service.ServiceError):
            service.recompute_pricing(self.conn, self.day_id, 0)

        # 下调后非正的护栏：另建净赎回、向下摆动的一日，调价额大于新基础净值
        conn2 = dbmod.connect(os.path.join(self.tmp.name, "down.db"))
        dbmod.init_db(conn2)
        did2, _ = _confirmed_day(
            conn2, [("3001", "sub", 10), ("3002", "red", 80)],
            base=12345, adj=200, threshold=50)   # 净赎回 70 -> 下调 0.02 元
        with self.assertRaises(service.ServiceError):
            service.recompute_pricing(conn2, did2, 100)  # 100-200 <= 0
        day2 = service.get_day(conn2, did2)
        self.assertEqual(day2["status"], "confirmed")
        self.assertEqual(day2["pricing_version"], 1)
        conn2.close()

        # 原日数据未受影响
        day = service.get_day(self.conn, self.day_id)
        self.assertEqual(day["status"], "confirmed")
        self.assertEqual(day["pricing_version"], 1)
        self.assertEqual(day["base_nav"], 12345)
        self.assertEqual(len(service.list_pricing_versions(self.conn, self.day_id)), 1)
        # 确认单仍只有第 1 版
        self.assertEqual(len(service.list_confirmations(self.conn, self.day_id)), 3)

        # 注入崩溃：pending 行与 v2 确认单写入后、提交前抛错 -> 整体回滚
        def boom(*_a):
            raise RuntimeError("simulated crash during recompute")

        with self.assertRaises(RuntimeError):
            service.recompute_pricing(self.conn, self.day_id, 12300, crash_hook=boom)
        day = service.get_day(self.conn, self.day_id)
        self.assertEqual(day["status"], "confirmed")
        self.assertEqual(day["pricing_version"], 1)
        self.assertEqual(len(service.list_pricing_versions(self.conn, self.day_id)), 1)
        self.assertEqual(len(service.list_confirmations(self.conn, self.day_id)), 3)

        # 重开连接（模拟重启）后可正常重算并生效
        conn2 = self.reopen()
        r = service.recompute_pricing(conn2, self.day_id, 12300)
        self.assertEqual(r["version"], 2)
        # 待生效期间不允许再发更正（必须先生效或回滚）
        with self.assertRaises(service.ServiceError):
            service.recompute_pricing(conn2, self.day_id, 12400)
        service.activate_recompute(conn2, self.day_id)
        self.assertEqual(service.get_day(conn2, self.day_id)["pricing_version"], 2)
        # 生效后可发起下一次更正（版本号递增为 3）
        r3 = service.recompute_pricing(conn2, self.day_id, 12400)
        self.assertEqual(r3["version"], 3)
        self.assertEqual(service.get_day(conn2, self.day_id)["status"], "recomputing")

    def test_05_activation_crash_rolls_back(self):
        service.recompute_pricing(self.conn, self.day_id, 12300)

        def boom(*_a):
            raise RuntimeError("simulated crash during activation")

        with self.assertRaises(RuntimeError):
            service.activate_recompute(self.conn, self.day_id, crash_hook=boom)
        day = service.get_day(self.conn, self.day_id)
        self.assertEqual(day["status"], "recomputing")     # 未生效
        self.assertEqual(day["pricing_version"], 1)
        versions = service.list_pricing_versions(self.conn, self.day_id)
        self.assertEqual([v["status"] for v in versions], ["active", "pending"])
        # 重新生效成功
        service.activate_recompute(self.conn, self.day_id)
        day = service.get_day(self.conn, self.day_id)
        self.assertEqual(day["status"], "confirmed")
        self.assertEqual(day["pricing_version"], 2)

    def test_06_settlement_signs_and_parse(self):
        service.recompute_pricing(self.conn, self.day_id, 12400)  # 1.2412
        service.activate_recompute(self.conn, self.day_id)
        # 1001 待办 +55（收款）；金额解析：2 位小数、带符号、拒收 0/超精度
        self.assertEqual(service.parse_signed_money("0.55", "x"), 55)
        self.assertEqual(service.parse_signed_money("-0.27", "x"), -27)
        for bad in ("0", "0.000", "1.234", "abc", "1e2"):
            with self.assertRaises(service.ServiceError):
                service.parse_signed_money(bad, "x")
        s = service.settle_order(self.conn, "1001", 55)
        self.assertEqual(s["due_after_cents"], 0)
        rec = self.conn.execute(
            "SELECT * FROM settlements WHERE order_no='1001'").fetchone()
        self.assertEqual(rec["amount_cents"], 55)
        self.assertEqual(rec["pricing_version"], 2)
        self.assertIn("收款", rec["note"])

    def test_07_legacy_schema_migration(self):
        """旧版无版本表的 SQLite 账：迁移后原确认单可查、可继续更正办款。"""
        legacy = os.path.join(self.tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.executescript("""
        CREATE TABLE days (
            day_id INTEGER PRIMARY KEY AUTOINCREMENT, day_date TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL, base_nav INTEGER, adjustment INTEGER,
            threshold INTEGER, final_nav INTEGER, swing_direction TEXT,
            net_sub_shares INTEGER, created_at TEXT NOT NULL);
        CREATE TABLE orders (
            order_id INTEGER PRIMARY KEY AUTOINCREMENT, order_no TEXT NOT NULL UNIQUE,
            day_id INTEGER NOT NULL, kind TEXT NOT NULL, shares INTEGER NOT NULL,
            created_at TEXT NOT NULL);
        CREATE TABLE confirmations (
            order_id INTEGER PRIMARY KEY, day_id INTEGER NOT NULL, final_nav INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL, raw_micros INTEGER NOT NULL, confirmed_at TEXT NOT NULL);
        INSERT INTO days VALUES (1,'2026-12-01','confirmed',12345,12,50,12357,'up',160,'2026-12-01T10:00:00');
        INSERT INTO orders VALUES (1,'1001',1,'sub',100,'2026-12-01T09:00:00');
        INSERT INTO orders VALUES (2,'2001',1,'red',60,'2026-12-01T09:05:00');
        INSERT INTO confirmations VALUES (1,1,12357,12357,1235700,'2026-12-01T10:00:00');
        INSERT INTO confirmations VALUES (2,1,12357,7414,741420,'2026-12-01T10:00:00');
        """)
        conn.commit()
        conn.close()

        c = dbmod.connect(legacy)
        dbmod.init_db(c)   # 触发迁移
        # 迁移幂等
        dbmod.init_db(c)
        day = service.get_day(c, 1)
        self.assertEqual(day["pricing_version"], 1)
        self.assertEqual(day["status"], "confirmed")
        versions = service.list_pricing_versions(c, 1)
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["status"], "active")
        confirms = service.list_confirmations(c, 1)
        self.assertEqual(len(confirms), 2)
        self.assertTrue(all(r["version"] == 1 for r in confirms))
        # 旧账可继续走更正流程
        r = service.recompute_pricing(c, 1, 12300)
        self.assertEqual(r["version"], 2)
        service.activate_recompute(c, 1)
        view = service.get_order_counter(c, "1001")
        self.assertEqual(view["original_amount_cents"], 12357)
        self.assertEqual(view["active_amount_cents"], 12312)
        self.assertEqual(view["due_cents"], -45)
        c.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
