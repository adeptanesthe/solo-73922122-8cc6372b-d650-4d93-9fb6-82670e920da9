"""领域服务：封单、留单、摆动定价、四舍五入分单、确认、更正重算、差额办款。

线程/事务约定：每个业务操作独立取连接、独立事务；确认（出单）、重算、生效
均在单事务内完成，任何一步异常整体回滚：
- 已生效的确认单/版本不会丢，原确认单（version=1）永久可查；
- 更正失败整体回滚，沿用上一版；
- 整日新款一起生效，生效前外部仍只读到上一版金额。
"""
from __future__ import annotations

import datetime as _dt
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Optional

from . import db


# ----------------------------------------------------------------------
# 异常
# ----------------------------------------------------------------------
class ServiceError(Exception):
    """所有可预期的业务校验错误。"""


class Rejected(ServiceError):
    """同号改内容 / 更正生效后旧表单重送 / 已办清重送：退回。"""


# ----------------------------------------------------------------------
# 数值与展示
# ----------------------------------------------------------------------
def parse_price(text: str, field: str) -> int:
    """把页面输入的元/份净值解析为 micro 整数（1 micro = 0.01 分 = 1e-4 元）。

    用 Decimal 精确解析，只接受精确到 0.01 分的正数（小数位最多 4 位），
    超出精度或非正数一律拒绝；不接受科学计数法等非定点写法。
    """
    s = str(text).strip()
    if not s or any(ch in s for ch in "eE"):
        raise ServiceError(f"{field}必须是定点数字")
    try:
        value = Decimal(s)
    except (InvalidOperation, ValueError):
        raise ServiceError(f"{field}必须是数字")
    if not value.is_finite() or value <= 0:
        raise ServiceError(f"{field}必须为正数")
    if "." in s:
        decimals = len(s.split(".", 1)[1])
        if decimals > 4:
            raise ServiceError(f"{field}只能精确到 0.01 分（最多 4 位小数）")
    micros = int(value * 10000)
    if micros <= 0:
        raise ServiceError(f"{field}必须为正数")
    return micros


def parse_signed_money(text: str, field: str) -> int:
    """把页面输入的带符号元金额解析为分整数（1 cent = 0.01 元）。

    收款（柜台交给基金）记正、付款（基金交给柜台）记负；最多 2 位小数，
    不接受 0 与科学计数法。
    """
    s = str(text).strip()
    if not s or any(ch in s for ch in "eE"):
        raise ServiceError(f"{field}必须是定点数字")
    try:
        value = Decimal(s)
    except (InvalidOperation, ValueError):
        raise ServiceError(f"{field}必须是数字")
    if not value.is_finite() or value == 0:
        raise ServiceError(f"{field}不能为 0")
    if "." in s and len(s.split(".", 1)[1]) > 2:
        raise ServiceError(f"{field}只能精确到分（最多 2 位小数）")
    cents = int(value * 100)
    if cents == 0:
        raise ServiceError(f"{field}不能为 0")
    return cents


def parse_positive_int(text: str, field: str) -> int:
    try:
        s = str(text).strip()
        if not s or not s.isdigit():
            raise ValueError
        n = int(s)
    except (TypeError, ValueError):
        raise ServiceError(f"{field}必须是正整数")
    if n <= 0:
        raise ServiceError(f"{field}必须是正整数")
    return n


def parse_order_no(text: str) -> str:
    """柜台只接受数字单号，保留前导零但统一为字符串比较。"""
    s = str(text).strip()
    if not s or not s.isdigit():
        raise ServiceError("单号必须是数字")
    return s


def price_text(micros: Optional[int]) -> str:
    """micro -> 元，保留 4 位小数（精确到 0.01 分）。"""
    if micros is None:
        return "—"
    return f"{micros / 10000:.4f}"


def money_text(cents: Optional[int]) -> str:
    """分 -> 元，保留 2 位小数；None 显示占位。"""
    if cents is None:
        return "—"
    return f"{cents / 100:.2f}"


def signed_money_text(cents: int) -> str:
    """带符号分金额 -> 带符号元字符串，正号显式标出表示收款。"""
    return f"{cents / 100:+.2f}"


def half_up_div(total_micros: int) -> int:
    """总款（micro，1e-4 元）四舍五入到分（1e-2 元），正整数半进位。"""
    return (total_micros + 50) // 100


# ----------------------------------------------------------------------
# 时间
# ----------------------------------------------------------------------
def _now() -> str:
    return _dt.datetime.now().replace(microsecond=0).isoformat()


def _next_day(day_date: str) -> str:
    d = _dt.date.fromisoformat(day_date)
    return (d + _dt.timedelta(days=1)).isoformat()


def _kind_sign(kind: str) -> int:
    """基金视角的金额符号：申购收款为正，赎回付款为负。"""
    return 1 if kind == "sub" else -1


def _status_cn(status: str) -> str:
    return {"open": "开放中", "closed": "已封单", "confirmed": "已出单",
            "recomputing": "更正待生效"}[status]


def _kind_cn(kind: str) -> str:
    return "申购" if kind == "sub" else "赎回"


def due_wording(due_cents: int) -> str:
    """待办金额的收/付文案。"""
    if due_cents > 0:
        return f"还应收 {money_text(due_cents)} 元（柜台向基金付款）"
    if due_cents < 0:
        return f"还应付 {money_text(-due_cents)} 元（基金向柜台付款）"
    return "本单已办清，余额 0.00 元"


# ----------------------------------------------------------------------
# 工作日
# ----------------------------------------------------------------------
def list_days(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM days ORDER BY day_date DESC"))


def get_day(conn: sqlite3.Connection, day_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM days WHERE day_id = ?", (day_id,)).fetchone()
    if row is None:
        raise ServiceError("工作日不存在")
    return row


def get_open_day(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM days WHERE status = 'open' ORDER BY day_date LIMIT 1"
    ).fetchone()


def ensure_first_day(conn: sqlite3.Connection, day_date: Optional[str] = None) -> sqlite3.Row:
    """取当前开放日；没有任何工作日时按 day_date（默认今天）建一个。"""
    row = get_open_day(conn)
    if row is not None:
        return row
    day_date = day_date or _dt.date.today().isoformat()
    cur = conn.execute(
        "INSERT INTO days(day_date, status, created_at) VALUES (?, 'open', ?)",
        (day_date, _now()))
    conn.commit()
    return get_day(conn, cur.lastrowid)


def close_day(conn: sqlite3.Connection, day_id: int) -> None:
    """封单：open -> closed，并自动创建次日开放日承接新申请。"""
    with conn:
        day = get_day(conn, day_id)
        if day["status"] != "open":
            raise ServiceError(f"该日状态为{_status_cn(day['status'])}，不能封单")
        conn.execute("UPDATE days SET status='closed' WHERE day_id=?", (day_id,))
        nxt = _next_day(day["day_date"])
        conn.execute(
            "INSERT OR IGNORE INTO days(day_date, status, created_at) "
            "VALUES (?, 'open', ?)", (nxt, _now()))


def save_pricing(conn: sqlite3.Connection, day_id: int,
                 base_nav: int, adjustment: int, threshold: int) -> None:
    """财务录入基础净值/每份调价额/门槛；仅封单日可录，定价须为正。"""
    with conn:
        day = get_day(conn, day_id)
        if day["status"] == "open":
            raise ServiceError("尚未封单，不能录入定价参数")
        if day["status"] == "confirmed":
            raise ServiceError("当日已出单，定价参数不可更改")
        if day["status"] == "recomputing":
            raise ServiceError("该日有更正待生效，不能改定价参数")
        if adjustment < 0:
            raise ServiceError("每份调价额不能为负")
        if base_nav - adjustment <= 0:
            raise ServiceError("下调后净值必须为正（基础净值须大于调价额）")
        conn.execute(
            "UPDATE days SET base_nav=?, adjustment=?, threshold=? WHERE day_id=?",
            (base_nav, adjustment, threshold, day_id))


# ----------------------------------------------------------------------
# 留单
# ----------------------------------------------------------------------
def submit_order(conn: sqlite3.Connection, order_no: str, kind: str,
                 shares_text: str) -> tuple[sqlite3.Row, str]:
    """柜台录入。返回 (order_row, note)。

    - 同号同内容：未出单或仍为第 1 版时幂等返回原记录（原规则不变）；
    - 同号改内容：退回；
    - 更正生效后（生效版本 > 1）的旧表单重送，即使金额恰好相同也退回，
      并显示当前金额与待办；本单已办清（待办为 0）时重送，同样退回并显示余额。
    """
    order_no = parse_order_no(order_no)
    if kind not in ("sub", "red"):
        raise ServiceError("类型只能是申购或赎回")
    shares = parse_positive_int(shares_text, "份额")

    with conn:
        day = ensure_first_day(conn)
        existing = conn.execute(
            "SELECT o.*, d.day_date, d.status AS day_status, d.pricing_version "
            "FROM orders o JOIN days d ON d.day_id=o.day_id "
            "WHERE o.order_no=?", (order_no,)).fetchone()
        if existing is not None:
            if existing["kind"] != kind or existing["shares"] != shares:
                raise Rejected(
                    f"单号 {order_no} 已在 {existing['day_date']} 存在"
                    f"（{_kind_cn(existing['kind'])} {existing['shares']} 份），内容不一致，退回")
            # 同号同内容
            if existing["day_status"] in ("confirmed", "recomputing") \
                    and existing["pricing_version"] > 1:
                # 更正生效后旧表单一律退回；已办清时显示余额，否则显示当前金额与待办
                view = get_order_counter(conn, order_no)
                if view["due_cents"] == 0:
                    raise Rejected(
                        f"单号 {order_no} 已办清，重送退回。"
                        f"当前确认金额 {money_text(view['active_amount_cents'])} 元，余额 0.00 元")
                raise Rejected(
                    f"单号 {order_no} 为已更正旧表单，退回请勿重送。"
                    f"当前确认金额 {money_text(view['active_amount_cents'])} 元"
                    f"（{_kind_cn(existing['kind'])} {existing['shares']} 份）；"
                    f"{due_wording(view['due_cents'])}")
            # 未出单或仍为第 1 版：同号同内容幂等，只算原日一笔
            return existing, f"单号 {order_no} 已于 {existing['day_date']} 受理，重复报送不重复入账"
        cur = conn.execute(
            "INSERT INTO orders(order_no, day_id, kind, shares, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (order_no, day["day_id"], kind, shares, _now()))
        row = conn.execute(
            "SELECT o.*, d.day_date FROM orders o JOIN days d ON d.day_id=o.day_id "
            "WHERE o.order_id=?", (cur.lastrowid,)).fetchone()
        return row, f"已受理，归属开放日 {day['day_date']}"


def list_orders(conn: sqlite3.Connection, day_id: Optional[int] = None) -> list[sqlite3.Row]:
    if day_id is None:
        return list(conn.execute(
            "SELECT o.*, d.day_date FROM orders o JOIN days d ON d.day_id=o.day_id "
            "ORDER BY o.order_id"))
    return list(conn.execute(
        "SELECT o.*, d.day_date FROM orders o JOIN days d ON d.day_id=o.day_id "
        "WHERE o.day_id=? ORDER BY o.order_id", (day_id,)))


def get_order(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT o.*, d.day_date, d.status AS day_status, d.pricing_version "
        "FROM orders o JOIN days d ON d.day_id=o.day_id WHERE o.order_no=?",
        (order_no,)).fetchone()
    if row is None:
        raise ServiceError(f"单号 {order_no} 不存在")
    return row


# ----------------------------------------------------------------------
# 出单（确认）
# ----------------------------------------------------------------------
def _allocate(items: list[sqlite3.Row], final_nav: int) -> list[dict]:
    """一类单据（申购或赎回）按总款四舍五入到分，逐单先舍尾、余分按
    尾数从大到小补，同尾数按单号升序。items 已按单号升序取数。
    """
    results = []
    total_micros = 0
    for o in items:
        raw = o["shares"] * final_nav
        total_micros += raw
        results.append({
            "order_id": o["order_id"],
            "order_no": o["order_no"],
            "kind": o["kind"],
            "shares": o["shares"],
            "raw_micros": raw,
            "floor_cents": raw // 100,
            "remainder": raw % 100,
        })
    total_cents = half_up_div(total_micros)
    leftover = total_cents - sum(r["floor_cents"] for r in results)
    if leftover < 0:
        raise ServiceError("分单内部错误：舍尾总额超过四舍五入总额")
    # 尾数大者先补；同尾数单号升序（results 本身单号升序，稳定排序即可）
    ranked = sorted(results, key=lambda r: (-r["remainder"], int(r["order_no"])))
    for r in ranked[:leftover]:
        r["extra"] = 1
    for r in results:
        r.setdefault("extra", 0)
        r["amount_cents"] = r["floor_cents"] + r["extra"]
    if sum(r["amount_cents"] for r in results) != total_cents:
        raise ServiceError("分单内部错误：分配合计与四舍五入总额不一致")
    return results


def _allocations_for_day(conn: sqlite3.Connection, day_id: int,
                         final_nav: int) -> list[dict]:
    orders = list(conn.execute(
        "SELECT * FROM orders WHERE day_id=? ORDER BY CAST(order_no AS INTEGER)",
        (day_id,)).fetchall())
    allocations = []
    for kind in ("sub", "red"):
        kind_items = [o for o in orders if o["kind"] == kind]
        if kind_items:
            allocations.extend(_allocate(kind_items, final_nav))
    return allocations


def _swing_nav(base_nav: int, adjustment: int, threshold: int,
               net_sub: int) -> tuple[int, Optional[str]]:
    if net_sub >= threshold:
        return base_nav + adjustment, "up"
    if -net_sub >= threshold:
        return base_nav - adjustment, "down"
    return base_nav, None


def confirm_day(conn: sqlite3.Connection, day_id: int,
                crash_hook=None) -> dict:
    """封单日出单（版本 1）。单事务：未生效的确认单整体回滚，重办幂等。

    crash_hook: 测试钩子，在确认单写入后、提交前调用；抛异常即模拟出单中断。
    """
    with conn:
        day = get_day(conn, day_id)
        if day["status"] == "open":
            raise ServiceError("尚未封单，不能出单")
        if day["status"] == "confirmed":
            return {"day_id": day_id, "replayed": True,
                    "message": "当日已出单，确认单照旧，未重复入账"}
        if day["status"] == "recomputing":
            return {"day_id": day_id, "replayed": True,
                    "message": "该日有更正待生效，原确认单照旧，未重复入账"}
        if day["base_nav"] is None or day["adjustment"] is None or day["threshold"] is None:
            raise ServiceError("财务尚未录齐基础净值、调价额和门槛")

        orders = list(conn.execute(
            "SELECT * FROM orders WHERE day_id=? ORDER BY CAST(order_no AS INTEGER)",
            (day_id,)).fetchall())
        sub_shares = sum(o["shares"] for o in orders if o["kind"] == "sub")
        red_shares = sum(o["shares"] for o in orders if o["kind"] == "red")
        net_sub = sub_shares - red_shares

        final_nav, direction = _swing_nav(
            day["base_nav"], day["adjustment"], day["threshold"], net_sub)
        if final_nav <= 0:
            raise ServiceError("出单净值非正，拒绝出单")

        allocations = []
        for kind in ("sub", "red"):
            kind_items = [o for o in orders if o["kind"] == kind]
            if kind_items:
                allocations.extend(_allocate(kind_items, final_nav))

        now = _now()
        conn.execute(
            "INSERT INTO pricing_versions(version, day_id, base_nav, adjustment, "
            "threshold, final_nav, swing_direction, net_sub_shares, status, "
            "created_at, activated_at) VALUES (1, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)",
            (day_id, day["base_nav"], day["adjustment"], day["threshold"],
             final_nav, direction, net_sub, now, now))
        for r in allocations:
            conn.execute(
                "INSERT INTO confirmations"
                "(order_id, day_id, version, final_nav, amount_cents, raw_micros, confirmed_at) "
                "VALUES (?, ?, 1, ?, ?, ?, ?)",
                (r["order_id"], day_id, final_nav, r["amount_cents"],
                 r["raw_micros"], now))
        conn.execute(
            "UPDATE days SET status='confirmed', final_nav=?, swing_direction=?, "
            "net_sub_shares=?, pricing_version=1 WHERE day_id=?",
            (final_nav, direction, net_sub, day_id))

        if crash_hook is not None:
            crash_hook(day_id, allocations)

    return {
        "day_id": day_id,
        "replayed": False,
        "version": 1,
        "final_nav": final_nav,
        "direction": direction,
        "net_sub": net_sub,
        "allocations": allocations,
    }


# ----------------------------------------------------------------------
# 更正重算（基础净值录错）
# ----------------------------------------------------------------------
def recompute_pricing(conn: sqlite3.Connection, day_id: int, base_nav: int,
                      crash_hook=None) -> dict:
    """已出单日更正基础净值：沿用原份额、调价额、门槛重算，生成待生效新版本。

    整日新款一起生效：本事务只把日置为 recomputing 并写 pending 版本，
    生效前外部读到的仍是上一版；任何异常整体回滚，沿用上一版。
    重算期间上一版的差额办款照常进行，先入账的款自动计入新余额。
    """
    with conn:
        day = get_day(conn, day_id)
        if day["status"] == "recomputing":
            raise ServiceError("该日已有待生效的更正，请先生效或待失败回滚后再办")
        if day["status"] != "confirmed":
            raise ServiceError("仅已出单的工作日可更正基础净值")
        if base_nav <= 0:
            raise ServiceError("基础净值必须为正数，更正失败沿用上一版")
        adjustment, threshold = day["adjustment"], day["threshold"]
        if adjustment is None or threshold is None:
            raise ServiceError("原定价参数不完整，无法重算")
        if adjustment < 0 or base_nav - adjustment <= 0:
            raise ServiceError("下调后净值必须为正（基础净值须大于调价额）")

        net_sub = day["net_sub_shares"]
        final_nav, direction = _swing_nav(base_nav, adjustment, threshold, net_sub)
        if final_nav <= 0:
            raise ServiceError("重算净值非正，拒绝更正")

        new_version = day["pricing_version"] + 1
        now = _now()
        conn.execute(
            "INSERT INTO pricing_versions(version, day_id, base_nav, adjustment, "
            "threshold, final_nav, swing_direction, net_sub_shares, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (new_version, day_id, base_nav, adjustment, threshold, final_nav,
             direction, net_sub, now))

        allocations = _allocations_for_day(conn, day_id, final_nav)
        for r in allocations:
            conn.execute(
                "INSERT INTO confirmations"
                "(order_id, day_id, version, final_nav, amount_cents, raw_micros, confirmed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (r["order_id"], day_id, new_version, final_nav,
                 r["amount_cents"], r["raw_micros"], now))
        conn.execute(
            "UPDATE days SET status='recomputing' WHERE day_id=?", (day_id,))

        if crash_hook is not None:
            crash_hook(day_id, new_version, allocations)

    return {
        "day_id": day_id,
        "version": new_version,
        "final_nav": final_nav,
        "direction": direction,
        "net_sub": net_sub,
        "allocations": allocations,
        "message": "重算完成，新款待生效；生效前仍沿用上一版金额",
    }


def activate_recompute(conn: sqlite3.Connection, day_id: int,
                       crash_hook=None) -> dict:
    """整日新款一起生效：pending 版本转 active，旧 active 版本置 superseded。

    单事务原子提交；异常整体回滚，继续沿用上一版。
    """
    with conn:
        day = get_day(conn, day_id)
        if day["status"] != "recomputing":
            raise ServiceError("该日没有待生效的更正")
        pending = conn.execute(
            "SELECT * FROM pricing_versions WHERE day_id=? AND status='pending'",
            (day_id,)).fetchone()
        if pending is None:
            raise ServiceError("未找到待生效版本，内部状态不一致")
        now = _now()
        conn.execute(
            "UPDATE pricing_versions SET status='superseded' "
            "WHERE day_id=? AND status='active'", (day_id,))
        conn.execute(
            "UPDATE pricing_versions SET status='active', activated_at=? "
            "WHERE day_id=? AND version=?", (now, day_id, pending["version"]))
        conn.execute(
            "UPDATE days SET status='confirmed', base_nav=?, final_nav=?, "
            "swing_direction=?, net_sub_shares=?, pricing_version=? WHERE day_id=?",
            (pending["base_nav"], pending["final_nav"], pending["swing_direction"],
             pending["net_sub_shares"], pending["version"], day_id))

        if crash_hook is not None:
            crash_hook(day_id, pending["version"])

    return {
        "day_id": day_id,
        "version": pending["version"],
        "final_nav": pending["final_nav"],
        "direction": pending["swing_direction"],
        "message": f"整日新款已一起生效，当前为第 {pending['version']} 版；旧表单一律退回",
    }


def list_pricing_versions(conn: sqlite3.Connection, day_id: int) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM pricing_versions WHERE day_id=? ORDER BY version", (day_id,)))


def list_confirmations(conn: sqlite3.Connection, day_id: int,
                       version: Optional[int] = None) -> list[sqlite3.Row]:
    """确认单留痕；version 给定时只取该版，否则返回全部版本（原确认单照常可查）。"""
    sql = ("SELECT c.*, o.order_no, o.kind, o.shares "
           "FROM confirmations c JOIN orders o ON o.order_id=c.order_id "
           "WHERE c.day_id=?")
    params: list = [day_id]
    if version is not None:
        sql += " AND c.version=?"
        params.append(version)
    sql += " ORDER BY c.version, CAST(o.order_no AS INTEGER)"
    return list(conn.execute(sql, params))


# ----------------------------------------------------------------------
# 柜台办款（补差）与单号查询
# ----------------------------------------------------------------------
def _confirmation(conn: sqlite3.Connection, order_id: int,
                  version: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM confirmations WHERE order_id=? AND version=?",
        (order_id, version)).fetchone()


def list_settlements(conn: sqlite3.Connection,
                     order_no: Optional[str] = None) -> list[sqlite3.Row]:
    if order_no is None:
        return list(conn.execute(
            "SELECT * FROM settlements ORDER BY settlement_id"))
    return list(conn.execute(
        "SELECT * FROM settlements WHERE order_no=? ORDER BY settlement_id",
        (order_no,)))


def get_order_counter(conn: sqlite3.Connection, order_no: str) -> dict:
    """柜台按单号查看：原确认款、当前款、待生效款、历次办款与待办余额。

    待办金额（基金视角，收款正、付款负）：
        待办 = 重算款 − 原确认款 − 历次已办补差款
    其中“重算款”取当前生效版本；重算待生效期间仍取上一版，
    先入账的补差款因计入历次已办而自动并入新余额。
    """
    order = get_order(conn, order_no)
    if order["day_status"] not in ("confirmed", "recomputing"):
        raise ServiceError(f"单号 {order_no} 所属工作日尚未出单，暂无确认款与差额")

    day_id = order["day_id"]
    active_version = order["pricing_version"]
    sign = _kind_sign(order["kind"])

    original = _confirmation(conn, order["order_id"], 1)
    active = _confirmation(conn, order["order_id"], active_version)
    pending = None
    if order["day_status"] == "recomputing":
        pending = _confirmation(conn, order["order_id"], active_version + 1)

    settlements = list_settlements(conn, order_no)
    settled_sum = sum(s["amount_cents"] for s in settlements)

    # 带符号：申购为正、赎回为负
    original_signed = sign * original["amount_cents"]
    active_signed = sign * active["amount_cents"]
    due_cents = active_signed - original_signed - settled_sum

    return {
        "order": dict(order),
        "day": dict(get_day(conn, day_id)),
        "active_version": active_version,
        "original_amount_cents": original["amount_cents"],
        "original_signed_cents": original_signed,
        "active_amount_cents": active["amount_cents"],
        "active_signed_cents": active_signed,
        "pending_amount_cents": None if pending is None else pending["amount_cents"],
        "pending_version": None if pending is None else pending["version"],
        "settled_sum_cents": settled_sum,
        "due_cents": due_cents,
        "settlements": [dict(s) for s in settlements],
    }


def settle_order(conn: sqlite3.Connection, order_no: str,
                 amount_cents: int) -> dict:
    """柜台按页面金额办清差额：收款记正、付款记负，逐笔留痕。

    重算待生效期间继续受理上一版差额；待办为 0 时无款可办，拒收。
    办理后待办 = 办理前待办 − 本次办款（多办形成的余额照常显示）。
    """
    order_no = parse_order_no(order_no)
    with conn:
        view = get_order_counter(conn, order_no)
        due_before = view["due_cents"]
        if due_before == 0:
            raise ServiceError("本单当前无待办差额，无需办款（余额 0.00 元）")
        due_after = due_before - amount_cents
        word = "收款" if amount_cents > 0 else "付款"
        note = (f"{word} {money_text(abs(amount_cents))} 元，"
                f"办理前待办 {signed_money_text(due_before)} 元")
        cur = conn.execute(
            "INSERT INTO settlements(order_no, day_id, amount_cents, due_before_cents, "
            "due_after_cents, pricing_version, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (order_no, view["order"]["day_id"], amount_cents, due_before,
             due_after, view["active_version"], note, _now()))
        row = conn.execute(
            "SELECT * FROM settlements WHERE settlement_id=?", (cur.lastrowid,)
        ).fetchone()
        return {"settlement": dict(row), "due_after_cents": due_after}


# ----------------------------------------------------------------------
# 汇总（页面用）
# ----------------------------------------------------------------------
def day_summary(conn: sqlite3.Connection, day: sqlite3.Row) -> dict:
    orders = list_orders(conn, day["day_id"])
    sub = sum(o["shares"] for o in orders if o["kind"] == "sub")
    red = sum(o["shares"] for o in orders if o["kind"] == "red")
    return {
        "sub_shares": sub,
        "red_shares": red,
        "net_sub": sub - red,
        "order_count": len(orders),
        "orders": [dict(o) for o in orders],
    }


def day_correction(conn: sqlite3.Connection, day: sqlite3.Row) -> dict:
    """工作日页的更正/办款视图：版本列表 + 每单当前待办。"""
    versions = [dict(v) for v in list_pricing_versions(conn, day["day_id"])]
    per_order = []
    if day["status"] in ("confirmed", "recomputing"):
        for o in list_orders(conn, day["day_id"]):
            view = get_order_counter(conn, o["order_no"])
            per_order.append({
                "order_no": o["order_no"],
                "kind": o["kind"],
                "shares": o["shares"],
                "original_cents": view["original_amount_cents"],
                "active_cents": view["active_amount_cents"],
                "pending_cents": view["pending_amount_cents"],
                "settled_sum_cents": view["settled_sum_cents"],
                "due_cents": view["due_cents"],
            })
    pending_version = next((v for v in versions if v["status"] == "pending"), None)
    return {"versions": versions, "per_order": per_order,
            "pending_version": pending_version}


# ----------------------------------------------------------------------
# 合成单据
# ----------------------------------------------------------------------
SYNTHETIC = [
    # day_date, 单号, 类型, 份额
    ("2026-12-01", "1001", "sub", 100),
    ("2026-12-01", "1002", "sub", 120),
    ("2026-12-01", "1003", "sub", 80),
    ("2026-12-01", "1004", "sub", 55),
    ("2026-12-01", "2001", "red", 60),
    ("2026-12-01", "2002", "red", 40),
]


def seed_if_empty(conn: sqlite3.Connection) -> bool:
    """空库时写入内置合成单据与对应开放日；已有数据则不动。"""
    existing = conn.execute("SELECT COUNT(*) AS n FROM days").fetchone()["n"]
    if existing:
        return False
    with conn:
        for day_date, *_ in SYNTHETIC:
            conn.execute(
                "INSERT OR IGNORE INTO days(day_date, status, created_at) "
                "VALUES (?, 'open', ?)", (day_date, _now()))
        for day_date, order_no, kind, shares in SYNTHETIC:
            day_id = conn.execute(
                "SELECT day_id FROM days WHERE day_date=?", (day_date,)
            ).fetchone()["day_id"]
            conn.execute(
                "INSERT INTO orders(order_no, day_id, kind, shares, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (order_no, day_id, kind, shares, _now()))
    return True
