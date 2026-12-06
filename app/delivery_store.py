"""限载送货行程的 SQLite 仓储与状态流转。

状态机
------
* ``delivery_trips.status``：
  ``planned``（建单未报）→ ``in_progress``（已有停靠回报且余程可行）→
  ``completed``（全部卸货站均已收货/拒收，且可返回始发路口）；
  任意时刻重算发现余程无路可走 → ``blocked``（现场回报仍落库，响应提示无法续送）。
* ``delivery_stop_reports`` 以 ``(trip_no, stop_no)`` 唯一：同一停靠的重复回报
  直接返回首次上报时保存的余程快照（幂等取原结果）。
* 行程表保存建单时的路网与“出车单 + 配载表”来源快照（实装箱位、箱重、车辆几何），
  因此重启进程后仅凭原 SQLite 卷即可 ``GET`` 续办；之后即使旧配载表被复秤失效，
  已建行程仍按建单时沿用的箱重推进（新行程则要求出车单仍为 issued）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import _write_lock, connect
from .road_routing import CargoModel, plan_delivery, r2
from .storage import ApiError, _new_no, get_order

TRIP_PREFIX = "TR"
RESULT_RECEIVED = "received"
RESULT_REJECTED = "rejected"


# ---------------------------------------------------------------- 行解析

def _parse_json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return default
    return value if value is not None else default


def _trip_from_row(row: sqlite3.Row) -> dict[str, Any]:
    trip = dict(row)
    trip["network"] = _parse_json(trip.pop("network_json", None), {})
    trip["source_snapshot"] = _parse_json(trip.pop("source_snapshot_json", None), {})
    trip["initial_route"] = _parse_json(trip.pop("initial_route_json", None), None)
    trip["current_route"] = _parse_json(trip.pop("current_route_json", None), None)
    return trip


def _report_from_row(row: sqlite3.Row) -> dict[str, Any]:
    report = dict(row)
    report["route_snapshot"] = _parse_json(report.pop("route_snapshot_json", None), None)
    return report


# ---------------------------------------------------------------- 路网/来源

def _normalize_network(network: dict[str, Any]) -> dict[str, Any]:
    roads: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for index, road in enumerate(network["roads"], start=1):
        road_id = str(road.get("road_id") or f"R{index}")
        if road_id in used_ids:
            raise ApiError(422, f"道路编号 road_id 重复：{road_id}")
        used_ids.add(road_id)
        roads.append(
            {
                "road_no": index,
                "road_id": road_id,
                "from_node": str(road["from_node"]),
                "to_node": str(road["to_node"]),
                "minutes": float(road["minutes"]),
                "front_axle_limit_kg": float(road["front_axle_limit_kg"]),
                "rear_axle_limit_kg": float(road["rear_axle_limit_kg"]),
                "name": road.get("name"),
            }
        )
    stations = [
        {
            "stop_no": int(s["stop_no"]),
            "node_id": str(s["node_id"]),
            "name": s.get("name"),
        }
        for s in network["stations"]
    ]
    return {
        "origin_node": str(network["origin_node"]),
        "stations": sorted(stations, key=lambda s: s["stop_no"]),
        "roads": roads,
    }


def _load_order_context(order_no: str) -> dict[str, Any]:
    """取出车单 + 配载表请求，并校验可用于建行程。"""
    order = get_order(order_no)  # 不存在时抛 404
    if order.get("status") != "issued" or order.get("plan_status") != "valid":
        raise ApiError(
            409,
            f"出车单 {order_no} 已失效（单状态={order.get('status')}，"
            f"配载表状态={order.get('plan_status')}），不能据此创建送货行程；"
            "请按最新配载重新报装开出车单",
            {
                "order_no": order_no,
                "order_status": order.get("status"),
                "plan_status": order.get("plan_status"),
                "invalid_reason_detail": order.get("invalid_reason_detail"),
                "action": "重新创建配载表并报实装开单后再建行程",
            },
        )

    conn = connect()
    try:
        row = conn.execute(
            "SELECT request_json FROM stowage_plans WHERE plan_no=?",
            (order["plan_no"],),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise ApiError(409, f"出车单 {order_no} 关联的配载表 {order['plan_no']} 不存在")

    request = _parse_json(row["request_json"], {})
    actual_loading = order.get("actual_loading_json")
    if not isinstance(actual_loading, list):
        actual_loading = _parse_json(actual_loading, [])
    actual_slot = {
        str(p["box_code"]): int(p["slot_no"]) for p in actual_loading
    }
    for box in request.get("boxes", []):
        code = str(box["box_code"])
        if code not in actual_slot:
            raise ApiError(
                409,
                f"出车单 {order_no} 的实装箱位缺少箱 {code}，无法沿用实装位置规划",
                {"missing_box_code": code},
            )
    return {"order": order, "request": request, "actual_slot": actual_slot}


def _build_model(trip: dict[str, Any]) -> CargoModel:
    snap = trip["source_snapshot"]
    return CargoModel(
        vehicle=snap["vehicle"],
        slots=snap["slots"],
        boxes=snap["boxes"],
        actual_slot={str(k): int(v) for k, v in snap["actual_slot"].items()},
    )


# ---------------------------------------------------------------- 状态重算

def _compute_state(trip: dict[str, Any], reports: list[dict[str, Any]]) -> dict[str, Any]:
    """根据行程路网、来源快照与全部回报，计算当前位置/在车箱与余程线路。"""
    network = trip["network"]
    snap = trip["source_snapshot"]
    model = _build_model(trip)

    station_by_stop = {int(s["stop_no"]): s for s in network["stations"]}
    all_stops = sorted(station_by_stop)
    result_by_stop = {int(r["stop_no"]): r["result"] for r in reports}

    pending = [s for s in all_stops if s not in result_by_stop]
    received = [s for s in all_stops if result_by_stop.get(s) == RESULT_RECEIVED]
    rejected = [s for s in all_stops if result_by_stop.get(s) == RESULT_REJECTED]
    rejected_stop_set = set(rejected)
    received_stop_set = set(received)

    last_report = reports[-1] if reports else None
    current_node = (
        str(last_report["station_node"]) if last_report else str(trip["origin_node"])
    )

    rejected_codes = [
        str(b["box_code"])
        for b in snap["boxes"]
        if int(b["unload_stop"]) in rejected_stop_set
    ]
    # 收货站的箱已卸；拒收站与未报站的箱仍在车
    aboard_codes = [
        str(b["box_code"])
        for b in snap["boxes"]
        if int(b["unload_stop"]) not in received_stop_set
    ]
    front, rear = model.axle_loads(aboard_codes)

    continuation = plan_delivery(
        network=network,
        model=model,
        start_node=current_node,
        home_node=str(trip["origin_node"]),
        pending_stops=pending,
        fixed_aboard=rejected_codes,
    )

    if not reports:
        status = "planned"
    elif not pending:
        status = "completed" if continuation["feasible"] else "blocked"
    else:
        status = "in_progress" if continuation["feasible"] else "blocked"

    next_stop = None
    if continuation["feasible"] and pending:
        next_stop = int(continuation["unload_order"][0])

    return {
        "status": status,
        "current_node": current_node,
        "pending_stops": pending,
        "received_stops": received,
        "rejected_stops": rejected,
        "aboard_codes": aboard_codes,
        "current_load": {
            "aboard_box_codes": aboard_codes,
            "front_axle_kg": r2(front),
            "rear_axle_kg": r2(rear),
        },
        "continuation": continuation,
        "next_stop_no": next_stop,
    }


def _source_view(trip: dict[str, Any]) -> dict[str, Any]:
    snap = trip["source_snapshot"]
    slot_distance = {
        int(s["slot_no"]): float(s["distance_from_front_m"]) for s in snap["slots"]
    }
    boxes_view = []
    for b in snap["boxes"]:
        slot_no = int(snap["actual_slot"][str(b["box_code"])])
        boxes_view.append(
            {
                "box_code": str(b["box_code"]),
                "weight_kg": float(b["weight_kg"]),
                "unload_stop": int(b["unload_stop"]),
                "actual_slot_no": slot_no,
                "distance_from_front_m": r2(slot_distance.get(slot_no, 0.0), 3),
            }
        )
    return {
        "order_no": snap["order_no"],
        "plan_no": snap["plan_no"],
        "vehicle": snap["vehicle"],
        "slots": snap["slots"],
        "boxes": boxes_view,
        "actual_loading": [
            {"box_code": str(code), "slot_no": int(slot)}
            for code, slot in snap["actual_slot"].items()
        ],
    }


def get_trip_detail(trip_no: str) -> dict[str, Any]:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT * FROM delivery_trips WHERE trip_no=?", (trip_no,)
        ).fetchone()
        if row is None:
            raise ApiError(404, f"送货行程 {trip_no} 不存在，请核对行程号")
        report_rows = conn.execute(
            "SELECT * FROM delivery_stop_reports WHERE trip_no=? ORDER BY id ASC",
            (trip_no,),
        ).fetchall()
    finally:
        conn.close()

    trip = _trip_from_row(row)
    reports = [_report_from_row(r) for r in report_rows]
    state = _compute_state(trip, reports)
    station_by_stop = {int(s["stop_no"]): s for s in trip["network"]["stations"]}
    result_by_stop = {int(r["stop_no"]): r["result"] for r in reports}

    return {
        "trip_no": trip["trip_no"],
        "order_no": trip["order_no"],
        "plan_no": trip["source_snapshot"].get("plan_no"),
        "created_at": trip["created_at"],
        "status": state["status"],
        "stored_status": trip["status"],
        "dispatcher": trip.get("dispatcher"),
        "note": trip.get("note"),
        "origin_node": trip["origin_node"],
        "current_node": state["current_node"],
        "network": trip["network"],
        "source": _source_view(trip),
        "reports": reports,
        "report_count": len(reports),
        "stop_states": [
            {
                "stop_no": stop,
                "node_id": station_by_stop[stop]["node_id"],
                "node_name": station_by_stop[stop].get("name"),
                "state": result_by_stop.get(stop, "pending"),
                "result": result_by_stop.get(stop),
                "reported_at": next(
                    (r["created_at"] for r in reports if int(r["stop_no"]) == stop), None
                ),
                "reporter": next(
                    (r.get("reporter") for r in reports if int(r["stop_no"]) == stop), None
                ),
            }
            for stop in sorted(station_by_stop)
        ],
        "current_load": state["current_load"],
        "initial_route": trip.get("initial_route"),
        "continuation": state["continuation"],
        "route": state["continuation"],
        "next_stop_no": state["next_stop_no"],
        "can_continue": bool(state["continuation"].get("feasible")),
        "message": state["continuation"].get("message"),
    }


def list_trips(limit: int = 100) -> list[dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute(
            """
            SELECT t.trip_no, t.order_no, t.created_at, t.status, t.dispatcher,
                   t.origin_node, t.current_node, t.note,
                   (SELECT COUNT(*) FROM delivery_stop_reports r WHERE r.trip_no=t.trip_no) AS report_count,
                   (SELECT COUNT(*) FROM delivery_stop_reports r
                      WHERE r.trip_no=t.trip_no AND r.result='rejected') AS rejected_count
            FROM delivery_trips t
            ORDER BY t.rowid DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------------------------------------------------------- 创建行程

def create_trip(payload: dict[str, Any]) -> dict[str, Any]:
    order_no = str(payload["order_no"])
    ctx = _load_order_context(order_no)
    request = ctx["request"]
    network = _normalize_network(payload["network"])

    plan_stops = sorted({int(b["unload_stop"]) for b in request["boxes"]})
    mapped_stops = {int(s["stop_no"]) for s in network["stations"]}
    missing = sorted(set(plan_stops) - mapped_stops)
    extra = sorted(mapped_stops - set(plan_stops))
    if missing or extra:
        raise ApiError(
            400,
            "卸货站路口映射与出车单箱货的卸货站次不一致："
            f"出车单含站次 {plan_stops}，路网填报 {sorted(mapped_stops)}"
            + (f"；缺少映射的站次 {missing}" if missing else "")
            + (f"；多出的站次 {extra}" if extra else "")
            + "。请为每个卸货站次填写对应路口。",
            {
                "order_no": order_no,
                "plan_stop_nos": plan_stops,
                "mapped_stop_nos": sorted(mapped_stops),
                "missing_stop_nos": missing,
                "extra_stop_nos": extra,
            },
        )

    model = CargoModel(
        vehicle=request["vehicle"],
        slots=request["slots"],
        boxes=request["boxes"],
        actual_slot=ctx["actual_slot"],
    )
    route = plan_delivery(
        network=network,
        model=model,
        start_node=network["origin_node"],
        home_node=network["origin_node"],
        pending_stops=plan_stops,
        fixed_aboard=(),
    )

    snapshot = {
        "order_no": order_no,
        "plan_no": ctx["order"]["plan_no"],
        "vehicle": request["vehicle"],
        "slots": request["slots"],
        "boxes": [
            {
                "box_code": str(b["box_code"]),
                "weight_kg": float(b["weight_kg"]),
                "unload_stop": int(b["unload_stop"]),
            }
            for b in request["boxes"]
        ],
        "actual_slot": {k: int(v) for k, v in ctx["actual_slot"].items()},
    }

    trip_no = _new_no(TRIP_PREFIX)
    with _write_lock:
        conn = connect()
        try:
            for attempt in range(5):
                try:
                    with conn:
                        conn.execute(
                            "INSERT INTO delivery_trips "
                            "(trip_no, order_no, status, dispatcher, note, origin_node, "
                            " current_node, network_json, source_snapshot_json, "
                            " initial_route_json, current_route_json, message) "
                            "VALUES (?, ?, 'planned', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                trip_no,
                                order_no,
                                payload.get("dispatcher"),
                                payload.get("note"),
                                network["origin_node"],
                                network["origin_node"],
                                json.dumps(network, ensure_ascii=False),
                                json.dumps(snapshot, ensure_ascii=False),
                                json.dumps(route, ensure_ascii=False),
                                json.dumps(route, ensure_ascii=False),
                                route.get("message"),
                            ),
                        )
                    break
                except sqlite3.IntegrityError as exc:  # 行程号极小概率冲突，换号重试
                    if "UNIQUE" in str(exc) and attempt < 4:
                        trip_no = _new_no(TRIP_PREFIX)
                        continue
                    raise
        finally:
            conn.close()

    detail = get_trip_detail(trip_no)
    detail["message"] = (
        f"行程 {trip_no} 已凭出车单 {order_no} 创建。" + (route.get("message") or "")
    )
    # route 为“当前建议线路”的顶层别名（建单时即初始最优环线）
    detail["route"] = detail["continuation"]
    return detail


# ---------------------------------------------------------------- 司机回报

def _idempotent_payload(
    trip_no: str, stop_no: int, report: dict[str, Any], trip_status: str
) -> dict[str, Any]:
    """同一停靠重发：返回首次上报保存的原结果（含当时余程快照）。"""
    snapshot = report.get("route_snapshot") or {}
    if snapshot.get("feasible"):
        message = (
            f"第 {stop_no} 站的回报已存在（{report.get('result')}），"
            "重发取首次上报的原始结果，不重复卸箱/改算"
        )
    else:
        message = (
            f"第 {stop_no} 站的回报已存在（{report.get('result')}）；"
            "首次上报时余程即判定无路可走、无法续送，重发返回原始现场结果与诊断快照"
        )
    return {
        "trip_no": trip_no,
        "idempotent": True,
        "duplicate": True,
        "message": message,
        "report": report,
        "trip_status": trip_status,
        "can_continue": bool(snapshot.get("feasible")),
        "suggested_next_stop_no": (
            int(snapshot["unload_order"][0])
            if snapshot.get("feasible") and snapshot.get("unload_order")
            else None
        ),
        "continuation": snapshot,
        "route": snapshot,
    }


def submit_stop_report(
    trip_no: str, stop_no: int, result: str, reporter: str | None, note: str | None
) -> dict[str, Any]:
    with _write_lock:
        conn = connect()
        try:
            trip_row = conn.execute(
                "SELECT * FROM delivery_trips WHERE trip_no=?", (trip_no,)
            ).fetchone()
            if trip_row is None:
                raise ApiError(404, f"送货行程 {trip_no} 不存在，请核对行程号")

            existing = conn.execute(
                "SELECT * FROM delivery_stop_reports WHERE trip_no=? AND stop_no=?",
                (trip_no, stop_no),
            ).fetchone()
            if existing is not None:
                report = _report_from_row(existing)
                return _idempotent_payload(
                    trip_no, stop_no, report, dict(trip_row)["status"]
                )

            trip = _trip_from_row(trip_row)
            station = next(
                (s for s in trip["network"]["stations"] if int(s["stop_no"]) == stop_no),
                None,
            )
            if station is None:
                valid = [int(s["stop_no"]) for s in trip["network"]["stations"]]
                raise ApiError(
                    400,
                    f"行程 {trip_no} 没有第 {stop_no} 个卸货站；本行程停靠站次为 {valid}",
                    {"trip_no": trip_no, "stop_no": stop_no, "valid_stop_nos": valid},
                )

            report_rows = [
                _report_from_row(r)
                for r in conn.execute(
                    "SELECT * FROM delivery_stop_reports WHERE trip_no=? ORDER BY id ASC",
                    (trip_no,),
                ).fetchall()
            ]
            pending_report = {
                "stop_no": stop_no,
                "result": result,
                "station_node": station["node_id"],
                "reporter": reporter,
                "note": note,
            }
            state = _compute_state(trip, report_rows + [pending_report])
            continuation = state["continuation"]

            try:
                with conn:
                    cur = conn.execute(
                        "INSERT INTO delivery_stop_reports "
                        "(trip_no, stop_no, station_node, result, reporter, note, route_snapshot_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            trip_no,
                            stop_no,
                            station["node_id"],
                            result,
                            reporter,
                            note,
                            json.dumps(continuation, ensure_ascii=False),
                        ),
                    )
                    new_report_id = cur.lastrowid
                    conn.execute(
                        "UPDATE delivery_trips SET status=?, current_node=?, "
                        "current_route_json=?, message=? WHERE trip_no=?",
                        (
                            state["status"],
                            state["current_node"],
                            json.dumps(continuation, ensure_ascii=False),
                            continuation.get("message"),
                            trip_no,
                        ),
                    )
            except sqlite3.IntegrityError:
                # 并发下同一停靠已被其它连接写入：幂等返回原结果
                row = conn.execute(
                    "SELECT * FROM delivery_stop_reports WHERE trip_no=? AND stop_no=?",
                    (trip_no, stop_no),
                ).fetchone()
                report = _report_from_row(row)
                return _idempotent_payload(
                    trip_no, stop_no, report, dict(trip_row)["status"]
                )
        finally:
            conn.close()

    detail = get_trip_detail(trip_no)
    report_view = next(
        (r for r in detail["reports"] if int(r["stop_no"]) == stop_no), None
    )
    station = next(
        s for s in detail["network"]["stations"] if int(s["stop_no"]) == stop_no
    )
    stop_codes = [
        b["box_code"] for b in detail["source"]["boxes"] if b["unload_stop"] == stop_no
    ]
    if result == RESULT_RECEIVED:
        headline = (
            f"第 {stop_no} 站（路口 {station['node_id']}）整站收货已记录："
            f"{('、'.join(stop_codes) if stop_codes else '该站箱')} 已卸车。"
        )
    else:
        headline = (
            f"第 {stop_no} 站（路口 {station['node_id']}）整站拒收已记录："
            f"{('、'.join(stop_codes) if stop_codes else '该站箱')} 不再补送，"
            "箱随车回仓并继续计入在车轴荷。"
        )
    if detail["can_continue"]:
        if detail["next_stop_no"] is not None:
            tail = (
                f"已按实际位置 {detail['current_node']} 与在车箱重算余程，"
                f"建议下一站为第 {detail['next_stop_no']} 站；"
                f"余程最短 {detail['continuation']['total_minutes']:g} 分钟。"
            )
        else:
            tail = (
                f"全部停靠已处理，余程为返回始发路口 {detail['origin_node']}，"
                f"最短 {detail['continuation']['total_minutes']:g} 分钟。"
            )
    else:
        tail = (
            "现场结果已落库，但按当前在车箱核对后余程无路可走，"
            f"无法续送（诊断：{detail['continuation'].get('reason', '')}）"
        )
    return {
        "trip_no": trip_no,
        "idempotent": False,
        "duplicate": False,
        "message": headline + tail,
        "report": report_view,
        "report_id": new_report_id,
        "trip_status": detail["status"],
        "current_node": detail["current_node"],
        "current_load": detail["current_load"],
        "suggested_next_stop_no": detail["next_stop_no"],
        "next_stop_no": detail["next_stop_no"],
        "can_continue": detail["can_continue"],
        "continuation": detail["continuation"],
        "route": detail["continuation"],
        "trip": detail,
    }
