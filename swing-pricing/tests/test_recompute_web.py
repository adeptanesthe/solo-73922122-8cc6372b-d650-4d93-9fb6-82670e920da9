"""HTTP 端到端测试：基础净值更正重算、整日生效、柜台按单号办差额、旧表单退回。

运行：python3 tests/test_recompute_web.py
（需 Flask；用 PYTHONPATH 指向依赖目录）
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.web import create_app          # noqa: E402


class RecomputeWebCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "web.db")
        self.app = create_app(self.db_path)
        self.client = self.app.test_client()
        days = self.client.get("/api/days").get_json()
        self.d1 = next(d for d in days if d["day_date"] == "2026-12-01")
        self.did = self.d1["day_id"]
        # 封单 + 定价 + 出单：净申购 255 >= 50 -> 上调到 1.2357
        self.assertTrue(self.client.post(
            f"/api/days/{self.did}/close").get_json()["ok"])
        self.assertTrue(self.client.post(
            f"/api/days/{self.did}/pricing",
            json={"base_nav": "1.2345", "adjustment": "0.0012",
                  "threshold": "50"}).get_json()["ok"])
        r = self.client.post(f"/api/days/{self.did}/confirm").get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["final_nav"], 12357)

    def tearDown(self):
        self.tmp.cleanup()

    def test_correction_settlement_and_rejection_flow(self):
        # 单号 1001（申购 100 份）：v1 确认 12357 分
        v1 = self.client.get("/api/orders/1001").get_json()
        self.assertEqual(v1["original_amount_cents"], 12357)
        self.assertEqual(v1["due_cents"], 0)

        # 第一次更正：1.2300 -> 统一净值 1.2312，待生效
        r = self.client.post(f"/api/days/{self.did}/recompute",
                             json={"base_nav": "1.2300"}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["version"], 2)
        detail = self.client.get(f"/api/days/{self.did}").get_json()
        self.assertEqual(detail["status"], "recomputing")
        # 待生效期间柜台读到的仍是 v1
        view = self.client.get("/api/orders/1001").get_json()
        self.assertEqual(view["active_version"], 1)
        self.assertEqual(view["active_amount_cents"], 12357)
        self.assertIsNotNone(view["pending_amount_cents"])
        # 上一版差额为 0 时办款被拒
        r = self.client.post("/api/orders/1001/settle", json={"amount": "1.00"})
        self.assertEqual(r.status_code, 409)

        # 整日生效
        r = self.client.post(f"/api/days/{self.did}/activate").get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["version"], 2)
        view = self.client.get("/api/orders/1001").get_json()
        # 100*12312=1231200 -> 12312 分；待办 = 12312-12357 = -45（基金付 0.45）
        self.assertEqual(view["active_amount_cents"], 12312)
        self.assertEqual(view["due_cents"], -45)

        # 第二次更正：1.2400 -> 1.2412，待生效期间继续办上一版（v2）差额
        r = self.client.post(f"/api/days/{self.did}/recompute",
                             json={"base_nav": "1.2400"}).get_json()
        self.assertEqual(r["version"], 3)
        view = self.client.get("/api/orders/1001").get_json()
        self.assertEqual(view["active_version"], 2)
        self.assertEqual(view["due_cents"], -45)
        # 先入账一笔 -0.30（基金付款）
        r = self.client.post("/api/orders/1001/settle",
                             json={"amount": "-0.30"}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["due_after_cents"], -15)
        # 再把上一版办清
        r = self.client.post("/api/orders/1001/settle",
                             json={"amount": "-0.15"}).get_json()
        self.assertEqual(r["due_after_cents"], 0)

        # 生效 v3：先入账的款自动并入新余额。100*12412=1241200 -> 12412
        self.client.post(f"/api/days/{self.did}/activate")
        view = self.client.get("/api/orders/1001").get_json()
        self.assertEqual(view["active_amount_cents"], 12412)
        self.assertEqual(view["settled_sum_cents"], -45)
        # 待办 = 12412 − 12357（原确认）− (-45) = 100
        self.assertEqual(view["due_cents"], 100)

        # 办清新版本差额（收款 1.00 元）
        r = self.client.post("/api/orders/1001/settle",
                             json={"amount": "1.00"}).get_json()
        self.assertEqual(r["due_after_cents"], 0)
        # 已办清再办被拒
        r = self.client.post("/api/orders/1001/settle", json={"amount": "0.01"})
        self.assertEqual(r.status_code, 409)

        # 旧表单重送：即使金额场景相同也退回；先构造金额恰好相同的第 4 版
        self.client.post(f"/api/days/{self.did}/recompute",
                         json={"base_nav": "1.2345"})
        self.client.post(f"/api/days/{self.did}/activate")
        view = self.client.get("/api/orders/1001").get_json()
        self.assertEqual(view["active_amount_cents"],
                         view["original_amount_cents"])
        r = self.client.post("/api/orders",
                             json={"order_no": "1001", "kind": "sub", "shares": "100"})
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.get_json()["rejected"])
        # 本单已办清时重送同样退回并显示余额
        r = self.client.post("/api/orders",
                             json={"order_no": "1001", "kind": "sub", "shares": "100"})
        body = r.get_json()
        self.assertIn("退回", body["error"])

        # 原确认单照常查询：v1 行仍在，共 4 个版本 × 6 笔
        detail = self.client.get(f"/api/days/{self.did}").get_json()
        versions = [v["version"] for v in detail["pricing_versions"]]
        self.assertEqual(versions, [1, 2, 3, 4])
        self.assertEqual(len(detail["confirmations"]), 24)
        v1_rows = [c for c in detail["confirmations"] if c["version"] == 1]
        self.assertEqual(len(v1_rows), 6)

    def test_failed_correction_keeps_previous(self):
        # 非法基础净值（0 / 超精度）-> 409，状态保持 confirmed、仍为 v1
        r = self.client.post(f"/api/days/{self.did}/recompute",
                             json={"base_nav": "0"})
        self.assertEqual(r.status_code, 409)
        r = self.client.post(f"/api/days/{self.did}/recompute",
                             json={"base_nav": "1.00005"})
        self.assertEqual(r.status_code, 409)
        detail = self.client.get(f"/api/days/{self.did}").get_json()
        self.assertEqual(detail["status"], "confirmed")
        self.assertEqual(detail["pricing_version"], 1)
        self.assertEqual(len(detail["pricing_versions"]), 1)

        # 没有待生效版本时调用生效 -> 409 且沿用上一版
        r = self.client.post(f"/api/days/{self.did}/activate")
        self.assertEqual(r.status_code, 409)

    def test_html_pages_render(self):
        # 工作日页、柜台页均可渲染
        r = self.client.get(f"/days/{self.did}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("财务更正基础净值", r.get_data(as_text=True))
        r = self.client.get("/orders/1001")
        self.assertEqual(r.status_code, 200)
        self.assertIn("待办余额", r.get_data(as_text=True))
        # 单号查询表单 PRG
        r = self.client.post("/orders/lookup", data={"order_no": "1001"})
        self.assertEqual(r.status_code, 302)
        self.assertIn("/orders/1001", r.headers["Location"])
        # 办款表单 PRG
        self.client.post(f"/api/days/{self.did}/recompute",
                         json={"base_nav": "1.2300"})
        self.client.post(f"/api/days/{self.did}/activate")
        r = self.client.post("/orders/1001/settle",
                             data={"amount": "-0.45"}, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        # 不存在单号 -> 404（API）
        r = self.client.get("/api/orders/999999")
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
