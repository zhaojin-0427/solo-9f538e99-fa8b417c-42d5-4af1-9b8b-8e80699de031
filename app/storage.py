"""仓储与业务编排：配载表 / 称重 / 出车单的 SQLite 读写与状态流转。

状态机
------
* 配载表 ``stowage_plans.status``：``valid``（当前有效）→ ``invalid``
  （关联箱复秤改重后级联失效）；求解无解的表 ``feasible=0``，不能报装开单。
* 出车单 ``dispatch_orders.status``：``issued``（已开出、可出车）→ ``invalid``
  （随对应配载表因复秤改重而失效）。
* 报实装箱位只有在“表有效 + 求解可行 + 实装与表内分配逐箱一致”时才开单；
  否则退回并给出差异原因。
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any

from .db import _write_lock, connect


class ApiError(Exception):
    """业务错误，携带 HTTP 状态码与附加详情。"""

    def __init__(self, status_code: int, message: str, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.extra = extra or {}


def _new_no(prefix: str) -> str:
    return f"{prefix}{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def _parse_json_fields(row: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    out = dict(row)
    for f in fields:
        if f in out and isinstance(out[f], str):
            try:
                out[f] = json.loads(out[f])
            except (json.JSONDecodeError, TypeError):
                pass
    return out


# ---------------------------------------------------------------- 称重

def insert_weighing(
    box_code: str,
    weight_kg: float,
    source: str = "manual",
    plan_no: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    conn = connect()
    try:
        cur = conn.execute(
            "INSERT INTO weighings (box_code, weight_kg, source, plan_no, note) "
            "VALUES (?, ?, ?, ?, ?)",
            (box_code, float(weight_kg), source, plan_no, note),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM weighings WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def list_weighings(box_code: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    conn = connect()
    try:
        if box_code:
            rows = conn.execute(
                "SELECT * FROM weighings WHERE box_code=? ORDER BY id DESC LIMIT ?",
                (box_code, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM weighings ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def record_reweigh(box_code: str, weight_kg: float, note: str | None) -> dict[str, Any]:
    """录入复秤；若相对该箱最近一次称重发生改重，级联失效旧表与旧出车单。"""
    with _write_lock:
        conn = connect()
        try:
            with conn:
                prev = conn.execute(
                    "SELECT weight_kg FROM weighings WHERE box_code=? ORDER BY id DESC LIMIT 1",
                    (box_code,),
                ).fetchone()
                prev_weight = float(prev["weight_kg"]) if prev else None
                changed = prev_weight is not None and abs(prev_weight - float(weight_kg)) > 1e-6

                cur = conn.execute(
                    "INSERT INTO weighings (box_code, weight_kg, source, note) "
                    "VALUES (?, ?, 'reweigh', ?)",
                    (box_code, float(weight_kg), note),
                )
                weighing_id = cur.lastrowid

                invalidated_plans: list[str] = []
                invalidated_orders: list[str] = []
                reason: str | None = None
                if changed:
                    reason = (
                        f"箱 {box_code} 复秤改重（{prev_weight:g}kg → {float(weight_kg):g}kg），"
                        "关联配载表及出车单一并失效"
                    )
                    plan_rows = conn.execute(
                        "SELECT plan_no, box_codes_json FROM stowage_plans WHERE status='valid'"
                    ).fetchall()
                    for pr in plan_rows:
                        codes = json.loads(pr["box_codes_json"])
                        if box_code in codes:
                            conn.execute(
                                "UPDATE stowage_plans SET status='invalid', invalid_reason=? "
                                "WHERE plan_no=?",
                                (reason, pr["plan_no"]),
                            )
                            invalidated_plans.append(pr["plan_no"])
                            order_rows = conn.execute(
                                "SELECT order_no FROM dispatch_orders "
                                "WHERE plan_no=? AND status='issued'",
                                (pr["plan_no"],),
                            ).fetchall()
                            for orow in order_rows:
                                conn.execute(
                                    "UPDATE dispatch_orders SET status='invalid', invalid_reason=? "
                                    "WHERE order_no=?",
                                    (reason, orow["order_no"]),
                                )
                                invalidated_orders.append(orow["order_no"])

            weighing = dict(
                conn.execute("SELECT * FROM weighings WHERE id=?", (weighing_id,)).fetchone()
            )
            return {
                "weighing": weighing,
                "box_code": box_code,
                "previous_weight_kg": prev_weight,
                "changed": changed,
                "invalid_reason": reason,
                "invalidated_plan_nos": invalidated_plans,
                "invalidated_order_nos": invalidated_orders,
                "message": (
                    f"复秤重量已更新；{len(invalidated_plans)} 张旧配载表、"
                    f"{len(invalidated_orders)} 张出车单已失效。"
                    if changed
                    else "复秤重量与最近一次称重一致，未触发失效。"
                ),
            }
        finally:
            conn.close()


# ---------------------------------------------------------------- 配载表

def create_plan(payload: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """保存配载表，并把录入重量登记为称重记录（source=plan_input）。"""
    plan_no = _new_no("PL")
    box_codes = [b["box_code"] for b in payload["boxes"]]
    weights = {b["box_code"]: float(b["weight_kg"]) for b in payload["boxes"]}
    moved_count = (
        int(result["selected"].get("moved_count", 0)) if result.get("feasible") and result.get("selected") else 0
    )
    worst = result.get("worst_min_margin_kg")

    with _write_lock:
        conn = connect()
        try:
            for attempt in range(5):
                try:
                    with conn:
                        conn.execute(
                            "INSERT INTO stowage_plans (plan_no, objective, feasible, status, "
                            "request_json, result_json, box_codes_json, weights_json, "
                            "moved_count, worst_margin_kg, message) "
                            "VALUES (?, ?, ?, 'valid', ?, ?, ?, ?, ?, ?, ?)",
                            (
                                plan_no,
                                payload.get("objective", "min_moves"),
                                1 if result.get("feasible") else 0,
                                json.dumps(payload, ensure_ascii=False),
                                json.dumps(result, ensure_ascii=False),
                                json.dumps(box_codes, ensure_ascii=False),
                                json.dumps(weights, ensure_ascii=False),
                                moved_count,
                                worst,
                                result.get("message"),
                            ),
                        )
                        for b in payload["boxes"]:
                            conn.execute(
                                "INSERT INTO weighings (box_code, weight_kg, source, plan_no, note) "
                                "VALUES (?, ?, 'plan_input', ?, '配载表录入实称重量')",
                                (b["box_code"], float(b["weight_kg"]), plan_no),
                            )
                    break
                except Exception as exc:  # 单号极小概率冲突，换号重试
                    if "UNIQUE" in str(exc) and attempt < 4:
                        plan_no = _new_no("PL")
                        continue
                    raise
        finally:
            conn.close()
    plan = get_plan(plan_no)
    assert plan is not None
    return plan


def get_plan(plan_no: str) -> dict[str, Any] | None:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM stowage_plans WHERE plan_no=?", (plan_no,)).fetchone()
        if row is None:
            return None
        plan = _parse_json_fields(row, ("request_json", "result_json", "box_codes_json", "weights_json"))
        order = conn.execute(
            "SELECT order_no, status FROM dispatch_orders WHERE plan_no=?", (plan_no,)
        ).fetchone()
        plan["dispatch_order_no"] = order["order_no"] if order else None
        plan["dispatch_status"] = order["status"] if order else None
        return plan
    finally:
        conn.close()


def require_plan(plan_no: str) -> dict[str, Any]:
    plan = get_plan(plan_no)
    if plan is None:
        raise ApiError(404, f"配载表 {plan_no} 不存在，请核对表号")
    return plan


def list_plans(limit: int = 100) -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute(
            """
            SELECT p.plan_no, p.created_at, p.objective, p.feasible, p.status,
                   p.invalid_reason, p.moved_count, p.worst_margin_kg, p.message,
                   p.box_codes_json, o.order_no AS dispatch_order_no, o.status AS dispatch_status
            FROM stowage_plans p
            LEFT JOIN dispatch_orders o ON o.plan_no = p.plan_no
            ORDER BY p.rowid DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["box_codes"] = json.loads(item.pop("box_codes_json"))
            item["feasible"] = bool(item["feasible"])
            out.append(item)
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------- 出车单

def _order_from_row(row: Any) -> dict[str, Any]:
    order = _parse_json_fields(row, ("actual_loading_json", "snapshot_json"))
    plan_status = order.pop("plan_status", None)
    plan_invalid_reason = order.pop("plan_invalid_reason", None)
    departable = order["status"] == "issued" and plan_status == "valid"
    order["plan_status"] = plan_status
    order["departable"] = departable
    order["can_depart"] = departable
    order["valid_for_dispatch"] = departable
    order["invalid_reason_detail"] = (
        None if departable else (order.get("invalid_reason") or plan_invalid_reason or "出车单已失效")
    )
    return order


def report_loading_and_issue(
    plan_no: str, positions: list[dict[str, Any]], reporter: str | None
) -> dict[str, Any]:
    """上报实装箱位；校验通过则开出车单（重复上报幂等返回原单）。"""
    plan = require_plan(plan_no)
    result = plan["result_json"]
    if not isinstance(result, dict):
        result = json.loads(result)
    request = plan["request_json"]
    if not isinstance(request, dict):
        request = json.loads(request)

    if plan["status"] != "valid":
        raise ApiError(
            409,
            f"配载表 {plan_no} 已失效，不能凭此表开出车单",
            {
                "plan_status": plan["status"],
                "invalid_reason": plan.get("invalid_reason"),
                "action": "请按最新称重重新求解并创建新配载表",
            },
        )

    if not result.get("feasible"):
        raise ApiError(
            409,
            f"配载表 {plan_no} 求解结果为无解，不存在可执行的箱位方案，不能开单",
            {"plan_status": plan["status"], "reason": result.get("reason")},
        )

    expected: dict[str, int] = {
        a["box_code"]: int(a["assigned_slot_no"]) for a in result["assignments"]
    }
    valid_slot_nos = {int(s["slot_no"]) for s in request["slots"]}

    reported: dict[str, int] = {}
    duplicates: list[str] = []
    invalid_slots: list[dict[str, Any]] = []
    for p in positions:
        code = p["box_code"]
        slot_no = int(p["slot_no"])
        if code in reported:
            duplicates.append(code)
        reported[code] = slot_no
        if slot_no not in valid_slot_nos:
            invalid_slots.append(
                {"box_code": code, "slot_no": slot_no, "valid_slot_numbers": sorted(valid_slot_nos)}
            )

    mismatches: list[dict[str, Any]] = []
    for code, expected_slot in expected.items():
        actual_slot = reported.get(code)
        if actual_slot is not None and actual_slot != expected_slot:
            mismatches.append(
                {"box_code": code, "expected_slot_no": expected_slot, "actual_slot_no": actual_slot}
            )
    missing = sorted(set(expected) - set(reported))
    extra = sorted(set(reported) - set(expected))

    problems: dict[str, Any] = {}
    if duplicates:
        problems["duplicate_box_codes"] = duplicates
    if invalid_slots:
        problems["invalid_slots"] = invalid_slots
    if mismatches:
        problems["mismatches"] = mismatches
    if missing:
        problems["missing_box_codes"] = missing
    if extra:
        problems["extra_box_codes"] = extra

    if problems:
        raise ApiError(
            409,
            "实装箱位与配载表不一致，退回且不予开出车单；请按配载表的 assigned_slot_no 重新装车后再次上报",
            {"plan_no": plan_no, "expected_positions": expected, **problems},
        )

    conn = connect()
    try:
        existing = conn.execute(
            "SELECT order_no FROM dispatch_orders WHERE plan_no=? ORDER BY rowid DESC LIMIT 1",
            (plan_no,),
        ).fetchone()
        if existing is not None:
            row = conn.execute(
                """
                SELECT o.*, p.status AS plan_status, p.invalid_reason AS plan_invalid_reason
                FROM dispatch_orders o JOIN stowage_plans p ON p.plan_no=o.plan_no
                WHERE o.order_no=?
                """,
                (existing["order_no"],),
            ).fetchone()
            order = _order_from_row(row)
            order["already_issued"] = True
            order["message"] = "该配载表已开过出车单，返回原单（重复上报幂等）"
            return order

        order_no = _new_no("DC")
        snapshot = {
            "objective": result.get("objective"),
            "worst_min_margin_kg": result.get("worst_min_margin_kg"),
            "moved_count": (result.get("selected") or {}).get("moved_count"),
            "segments": [
                {
                    "leg_no": lg["leg_no"],
                    "label": lg["label"],
                    "front_axle_kg": lg["front_axle_kg"],
                    "rear_axle_kg": lg["rear_axle_kg"],
                    "leg_min_margin_kg": lg["leg_min_margin_kg"],
                    "within_limits": lg["within_limits"],
                }
                for lg in result.get("legs", [])
            ],
        }
        with conn:
            for attempt in range(5):
                try:
                    conn.execute(
                        "INSERT INTO dispatch_orders "
                        "(order_no, plan_no, status, actual_loading_json, reporter, snapshot_json) "
                        "VALUES (?, ?, 'issued', ?, ?, ?)",
                        (
                            order_no,
                            plan_no,
                            json.dumps(positions, ensure_ascii=False),
                            reporter,
                            json.dumps(snapshot, ensure_ascii=False),
                        ),
                    )
                    break
                except Exception as exc:  # 单号极小概率冲突，换号重试
                    if "UNIQUE" in str(exc) and attempt < 4:
                        order_no = _new_no("DC")
                        continue
                    raise

        row = conn.execute(
            """
            SELECT o.*, p.status AS plan_status, p.invalid_reason AS plan_invalid_reason
            FROM dispatch_orders o JOIN stowage_plans p ON p.plan_no=o.plan_no
            WHERE o.order_no=?
            """,
            (order_no,),
        ).fetchone()
        order = _order_from_row(row)
        order["already_issued"] = False
        order["message"] = "实装与配载表一致，出车单已开出，可凭单号出车"
        return order
    finally:
        conn.close()


def get_order(order_no: str) -> dict[str, Any]:
    conn = connect()
    try:
        row = conn.execute(
            """
            SELECT o.*, p.status AS plan_status, p.invalid_reason AS plan_invalid_reason
            FROM dispatch_orders o
            JOIN stowage_plans p ON p.plan_no = o.plan_no
            WHERE o.order_no=?
            """,
            (order_no,),
        ).fetchone()
        if row is None:
            raise ApiError(404, f"出车单 {order_no} 不存在，请核对单号")
        return _order_from_row(row)
    finally:
        conn.close()


def list_orders(limit: int = 100) -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute(
            """
            SELECT o.order_no, o.plan_no, o.created_at, o.status, o.invalid_reason,
                   o.reporter, p.status AS plan_status
            FROM dispatch_orders o JOIN stowage_plans p ON p.plan_no=o.plan_no
            ORDER BY o.rowid DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["departable"] = item["status"] == "issued" and item["plan_status"] == "valid"
            out.append(item)
        return out
    finally:
        conn.close()
