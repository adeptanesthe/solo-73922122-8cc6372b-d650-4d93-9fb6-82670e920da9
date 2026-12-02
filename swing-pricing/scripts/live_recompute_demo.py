#!/usr/bin/env python3
"""更正重算实机演练：对运行中的网页打真实 HTTP 请求。

覆盖（对应交付要求的“试做两次更正和重算中办款”）：
  0. 前置：封单、定价、出单（若当日已出单则复用现状，脚本可重复运行）
  1. 第一次更正：重算 -> 待生效期间仍显示上一版金额 -> 整日生效
  2. 第二次更正：待生效期间继续办理上一版差额，先入账的款并入新余额
  3. 生效后按单号查看收/付与金额，办清差额
  4. 更正失败沿用上一版（非法净值 409）
  5. 旧表单重送退回（即使金额恰好相同）、已办清重送退回并显示余额
  6. 原确认单（v1）照常查询

用法：python3 scripts/live_recompute_demo.py [base_url]
仅依赖标准库。
"""
import json
import sys
import urllib.request
import urllib.error

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def show(title, status, body):
    print(f"\n== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2)[:1600])


def money(cents):
    return f"{cents / 100:.2f}"


def main():
    days = call("GET", "/api/days")[1]
    d1 = next(d for d in days if d["day_date"] == "2026-12-01")
    did = d1["day_id"]
    print(f"起始：{d1['day_date']} 状态={d1['status']} 单数={d1['summary']['order_count']} "
          f"生效版本={d1.get('pricing_version')}")

    # 0) 前置：确保已出单
    if d1["status"] == "open":
        show("封单", *call("POST", f"/api/days/{did}/close"))
    detail = call("GET", f"/api/days/{did}")[1]
    if detail["status"] in ("open", "closed"):
        if detail["status"] == "closed" and not detail["pricing_versions"]:
            show("录入定价 1.2345/0.0012/50",
                 *call("POST", f"/api/days/{did}/pricing",
                       {"base_nav": "1.2345", "adjustment": "0.0012",
                        "threshold": "50"}))
        show("出单确认", *call("POST", f"/api/days/{did}/confirm"))
        detail = call("GET", f"/api/days/{did}")[1]
    if detail["status"] == "recomputing":
        print("检测到残留的待生效更正，先使其生效以便演练")
        call("POST", f"/api/days/{did}/activate")
        detail = call("GET", f"/api/days/{did}")[1]

    order_no = "1001"
    v0 = call("GET", f"/api/orders/{order_no}")[1]
    print(f"\n单号 {order_no}（{v0['order']['kind']} {v0['order']['shares']} 份）"
          f"原确认款={money(v0['original_amount_cents'])} 元，"
          f"当前第 {v0['active_version']} 版款={money(v0['active_amount_cents'])} 元，"
          f"待办={v0['due_cents']} 分")

    # 1) 第一次更正：基础净值 1.2345 -> 1.2300（调价额/门槛/份额不变）
    show("第一次更正重算 base=1.2300",
         *call("POST", f"/api/days/{did}/recompute", {"base_nav": "1.2300"}))
    pending_view = call("GET", f"/api/orders/{order_no}")[1]
    print(f"待生效期间：当前款仍={money(pending_view['active_amount_cents'])} 元（上一版），"
          f"待生效新款={money(pending_view['pending_amount_cents'])} 元，"
          f"待办={pending_view['due_cents']}（按上一版，无差额则 0）")
    show("整日新款一起生效", *call("POST", f"/api/days/{did}/activate"))
    v2 = call("GET", f"/api/orders/{order_no}")[1]
    print(f"生效后：当前款={money(v2['active_amount_cents'])} 元，待办={v2['due_cents']} 分"
          f"（{'应收' if v2['due_cents'] > 0 else '应付' if v2['due_cents'] < 0 else '已清'}）")

    # 2) 第二次更正：重算中继续办上一版差额
    show("第二次更正重算 base=1.2400",
         *call("POST", f"/api/days/{did}/recompute", {"base_nav": "1.2400"}))
    mid = call("GET", f"/api/orders/{order_no}")[1]
    print(f"重算待生效：仍按第 {mid['active_version']} 版计待办={mid['due_cents']} 分")
    if mid["due_cents"] != 0:
        # 按页面金额办一半（同号金额，取整到分）
        half = mid["due_cents"] // 2
        if half == 0:
            half = mid["due_cents"]
        show(f"重算中办上一版差额 {half} 分",
             *call("POST", f"/api/orders/{order_no}/settle",
                   {"amount": f"{half / 100:.2f}"}))
    show("第二次新款生效", *call("POST", f"/api/days/{did}/activate"))
    v3 = call("GET", f"/api/orders/{order_no}")[1]
    print(f"生效后：当前款={money(v3['active_amount_cents'])} 元，"
          f"已办补差={v3['settled_sum_cents']} 分，待办={v3['due_cents']} 分（先入账已并入）")

    # 3) 办清剩余差额
    if v3["due_cents"] != 0:
        show(f"办清剩余差额 {v3['due_cents']} 分",
             *call("POST", f"/api/orders/{order_no}/settle",
                   {"amount": f"{v3['due_cents'] / 100:.2f}"}))
    done = call("GET", f"/api/orders/{order_no}")[1]
    print(f"办清后待办={done['due_cents']}；办款流水 {len(done['settlements'])} 笔")
    show("已办清再办（应 409 拒收）",
         *call("POST", f"/api/orders/{order_no}/settle", {"amount": "0.01"}))

    # 4) 更正失败沿用上一版
    show("非法更正 base=0（应 409，沿用上一版）",
         *call("POST", f"/api/days/{did}/recompute", {"base_nav": "0"}))
    detail = call("GET", f"/api/days/{did}")[1]
    print(f"失败后状态={detail['status']} 生效版本={detail['pricing_version']}（未变）")

    # 5) 旧表单重送退回：再更正回原净值，使金额恰好相同
    call("POST", f"/api/days/{did}/recompute", {"base_nav": "1.2345"})
    call("POST", f"/api/days/{did}/activate")
    same = call("GET", f"/api/orders/{order_no}")[1]
    print(f"再更正后当前款={money(same['active_amount_cents'])} 元，"
          f"原确认款={money(same['original_amount_cents'])} 元，"
          f"恰好相同={same['active_amount_cents'] == same['original_amount_cents']}")
    show("旧表单同号同内容重送（应 409 退回并显示当前金额）",
         *call("POST", "/api/orders",
               {"order_no": order_no, "kind": "sub", "shares": "100"}))

    # 6) 原确认单照常查询
    detail = call("GET", f"/api/days/{did}")[1]
    print("\n版本留痕：", [(v["version"], v["status"], v["final_nav"])
                          for v in detail["pricing_versions"]])
    v1_rows = [c for c in detail["confirmations"] if c["version"] == 1]
    print(f"原确认单 v1 仍可查：{len(v1_rows)} 笔，"
          f"示例 单号{v1_rows[0]['order_no']} 金额={money(v1_rows[0]['amount_cents'])} 元；"
          f"全部版本确认行 {len(detail['confirmations'])} 条")
    print("\n演练完成。可在浏览器打开",
          f"{BASE}/orders/{order_no} 查看柜台页与流水。")


if __name__ == "__main__":
    main()
