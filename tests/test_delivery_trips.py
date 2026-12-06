"""限载道路送货行程 API 全流程测试。

覆盖：建行程（沿用出车单实装箱位/配载表箱重）→ 最短线路“先卸货再过限载桥”
→ 逐站收货重算 → 幂等重发 → 拒收改线 → 拒收停走（现场落库 + 无法续送）
→ 映射/校验错误 → 同库重启后续办。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.delivery_demo import (
    EXPECTED_AFTER_STOP1_FRONT,
    EXPECTED_OPTIMAL_MINUTES,
    EXPECTED_OPTIMAL_ORDER,
    EXPECTED_REJECT1_REROUTE_MINUTES,
    EXPECTED_REJECT1_REROUTE_ORDER,
    NETWORK_BLOCKED,
    NETWORK_REROUTE,
)


def _issue_order(client: TestClient, payload: dict) -> tuple[str, list[dict]]:
    """建 min_moves 配载表并按选中箱位报装开单，返回 (order_no, 正确报装位)。"""
    r = client.post("/api/stowage-plans", json={**payload, "objective": "min_moves"})
    assert r.status_code == 201, r.text
    plan = r.json()
    positions = [
        {"box_code": a["box_code"], "slot_no": a["assigned_slot_no"]}
        for a in plan["assignments"]
    ]
    r = client.post(
        f"/api/stowage-plans/{plan['plan_no']}/loading-report",
        json={"positions": positions, "reporter": "测试装车员"},
    )
    assert r.status_code == 200, r.text
    order_no = r.json()["order"]["order_no"]
    return order_no, positions


def _create_trip(client: TestClient, order_no: str, network: dict, dispatcher: str = "测试调度"):
    r = client.post(
        "/api/delivery-trips",
        json={"order_no": order_no, "network": network, "dispatcher": dispatcher},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _road_by_id(route: dict, road_id: str) -> dict:
    for leg in route["legs"]:
        for rv in leg["roads"]:
            if rv["road_id"] == road_id:
                return rv
    raise AssertionError(f"道路 {road_id} 未出现在线路中: {[rv['road_id'] for l in route['legs'] for rv in l['roads']]}")


# ---------------------------------------------------------------- 文档与演示包

def test_docs_expose_delivery_endpoints(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for required in [
        "/api/delivery-trips",
        "/api/delivery-trips/{trip_no}",
        "/api/delivery-trips/{trip_no}/stop-reports",
        "/api/demo/delivery-scenario",
    ]:
        assert required in paths, required
    r = client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()

    r = client.get("/api/demo/delivery-scenario")
    assert r.status_code == 200
    scenario = r.json()
    assert set(scenario["networks"]) == {"reroute", "blocked"}
    # 演示包给出的报装位与 min_moves 求解一致（B05 在 1 号位）
    b05 = next(p for p in scenario["loading_positions"] if p["box_code"] == "B05")
    assert b05["slot_no"] == 1


# ---------------------------------------------------------------- 建行程与最优线路

def test_create_trip_route_unloads_first_then_limited_road(client, demo_payload):
    order_no, _ = _issue_order(client, demo_payload)
    detail = _create_trip(client, order_no, NETWORK_REROUTE)

    assert detail["trip_no"].startswith("TR")
    assert detail["order_no"] == order_no
    assert detail["status"] == "planned"
    route = detail["continuation"]
    assert route["feasible"] is True, route.get("reason")
    assert route["unload_order"] == EXPECTED_OPTIMAL_ORDER
    assert route["total_minutes"] == EXPECTED_OPTIMAL_MINUTES

    # 经过的道路与顺序
    road_ids = [rv["road_id"] for rv in route["road_sequence"]]
    assert road_ids == ["RD-01", "LR-BRIDGE", "G-J2", "J2-J3", "J3-O"]

    # 限载桥所在段是“第 1 站卸完 B01/B02 后”的 J1→J2 段
    lr = _road_by_id(route, "LR-BRIDGE")
    assert lr["within_limits"] is True
    assert lr["front_axle_kg"] == pytest.approx(EXPECTED_AFTER_STOP1_FRONT, abs=0.01)
    assert lr["rear_axle_kg"] == pytest.approx(2477.0, abs=0.01)
    lr_leg = next(l for l in route["legs"] if any(rv["road_id"] == "LR-BRIDGE" for rv in l["roads"]))
    assert {"B01", "B02"}.isdisjoint(lr_leg["aboard_box_codes"])
    assert {"B03", "B04", "B05", "B06"} <= set(lr_leg["aboard_box_codes"])

    # 第一段全车在车，限载桥不在第一段（第一段只走 RD-01）
    first_leg = route["legs"][0]
    assert first_leg["from_node"] == "O" and first_leg["to_node"] == "J1"
    assert first_leg["front_axle_kg"] == pytest.approx(2514.25, abs=0.01)
    assert first_leg["rear_axle_kg"] == pytest.approx(2675.75, abs=0.01)

    # 卸货次序视图
    visits = {v["stop_no"]: v for v in route["stop_visits"]}
    assert [v["stop_no"] for v in route["stop_visits"]] == [1, 2, 3]
    assert visits[1]["node_id"] == "J1"
    assert visits[1]["unload_box_codes"] == ["B01", "B02"]
    assert visits[3]["unload_box_codes"] == ["B05", "B06"]

    # 站序候选包含最优且给出枚举计数
    assert route["summary"]["permutation_count"] == 6
    assert route["order_candidates"][0]["unload_order"] == [1, 2, 3]


def test_create_trip_unknown_order_404(client):
    r = client.post(
        "/api/delivery-trips",
        json={"order_no": "DC-NOPE", "network": NETWORK_REROUTE},
    )
    assert r.status_code == 404


def test_create_trip_mapping_mismatch_400(client, demo_payload):
    order_no, _ = _issue_order(client, demo_payload)
    bad_network = {
        **NETWORK_REROUTE,
        "stations": [
            {"stop_no": 1, "node_id": "J1"},
            {"stop_no": 2, "node_id": "J2"},
            # 缺少第 3 站映射，却多填一个 9 站
            {"stop_no": 9, "node_id": "J9"},
        ],
    }
    r = client.post(
        "/api/delivery-trips", json={"order_no": order_no, "network": bad_network}
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "不一致" in detail["message"]
    assert detail["missing_stop_nos"] == [3]
    assert detail["extra_stop_nos"] == [9]


def test_create_trip_validation_422(client, demo_payload):
    order_no, _ = _issue_order(client, demo_payload)
    # 道路自环
    bad = {
        "origin_node": "O",
        "stations": NETWORK_REROUTE["stations"],
        "roads": [{"from_node": "O", "to_node": "O", "minutes": 5,
                   "front_axle_limit_kg": 5000, "rear_axle_limit_kg": 5000}],
    }
    r = client.post("/api/delivery-trips", json={"order_no": order_no, "network": bad})
    assert r.status_code == 422
    # 重复站次
    bad2 = {
        **NETWORK_REROUTE,
        "stations": [{"stop_no": 1, "node_id": "J1"}, {"stop_no": 1, "node_id": "JX"}],
    }
    r = client.post("/api/delivery-trips", json={"order_no": order_no, "network": bad2})
    assert r.status_code == 422
    # 不存在的行程号查询
    assert client.get("/api/delivery-trips/TR-NOPE").status_code == 404


def test_trip_from_invalidated_order_rejected(client, demo_payload):
    order_no, _ = _issue_order(client, demo_payload)
    # 复秤 B05 改重 → 出车单级联 invalid
    r = client.post("/api/weighings", json={"box_code": "B05", "weight_kg": 460.0})
    assert r.status_code == 201 and r.json()["changed"] is True
    r = client.post(
        "/api/delivery-trips",
        json={"order_no": order_no, "network": NETWORK_REROUTE},
    )
    assert r.status_code == 409
    assert "失效" in r.json()["detail"]["message"]


# ---------------------------------------------------------------- 收货全流程 + 幂等

def test_happy_path_receive_sequence_and_idempotent_resend(client, demo_payload):
    order_no, _ = _issue_order(client, demo_payload)
    trip = _create_trip(client, order_no, NETWORK_REROUTE)
    trip_no = trip["trip_no"]

    # 司机在建议下一站（第 1 站 J1）报整站收货
    r = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 1, "result": "received", "reporter": "司机-老李", "note": "完好"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["idempotent"] is False
    assert body["can_continue"] is True
    assert body["suggested_next_stop_no"] == 2
    cont = body["continuation"]
    assert cont["unload_order"] == [2, 3]
    assert cont["total_minutes"] == 28.0
    # 收货后限载桥仍被使用，且桥段轴荷已降到 1863
    lr = _road_by_id(cont, "LR-BRIDGE")
    assert lr["within_limits"] and lr["front_axle_kg"] == pytest.approx(1863.0, abs=0.01)
    assert body["trip_status"] == "in_progress"
    assert body["current_node"] == "J1"
    assert set(body["current_load"]["aboard_box_codes"]) == {
        "B03", "B04", "B05", "B06"
    }

    # 同一停靠重发 → 幂等返回首次原结果（快照仍是 [2,3]/28 分钟）
    r2 = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 1, "result": "received", "reporter": "司机-老李"},
    )
    assert r2.status_code == 200
    dup = r2.json()
    assert dup["idempotent"] is True and dup["duplicate"] is True
    assert dup["report"]["result"] == "received"
    assert dup["continuation"]["total_minutes"] == 28.0
    assert dup["continuation"]["unload_order"] == [2, 3]

    # 第 2 站收货
    r = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 2, "result": "received", "reporter": "司机-老李"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["suggested_next_stop_no"] == 3
    assert body["continuation"]["unload_order"] == [3]
    assert body["current_node"] == "J2"
    assert set(body["current_load"]["aboard_box_codes"]) == {"B05", "B06"}

    # 第 3 站收货 → 全部处理完，余程 J3→O 空车返回，行程 completed
    r = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 3, "result": "received", "reporter": "司机-老李"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["trip_status"] == "completed"
    assert body["next_stop_no"] is None
    assert body["can_continue"] is True
    ret = body["continuation"]["legs"][0]
    assert ret["phase"] == "return" and ret["from_node"] == "J3" and ret["to_node"] == "O"
    assert ret["aboard_box_codes"] == []
    assert ret["minutes"] == 12.0

    # 详情与列表可查，回报 3 条
    detail = client.get(f"/api/delivery-trips/{trip_no}").json()
    assert detail["report_count"] == 3
    assert all(rep["result"] == "received" for rep in detail["reports"])
    listed = client.get("/api/delivery-trips").json()
    assert any(t["trip_no"] == trip_no and t["report_count"] == 3 for t in listed)


# ---------------------------------------------------------------- 拒收改线

def test_rejection_reroutes_via_bypass_and_rejected_boxes_return(client, demo_payload):
    order_no, _ = _issue_order(client, demo_payload)
    trip_no = _create_trip(client, order_no, NETWORK_REROUTE)["trip_no"]

    # 第 1 站拒收：B01/B02 随车，限载桥在全车重量下不可用 → 改走绕行，次序 2→3
    r = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 1, "result": "rejected", "reporter": "司机-老王", "note": "整站包装破损拒收"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["idempotent"] is False
    assert body["can_continue"] is True
    assert body["trip_status"] == "in_progress"
    cont = body["continuation"]
    assert cont["feasible"] is True
    assert cont["unload_order"] == EXPECTED_REJECT1_REROUTE_ORDER
    assert cont["total_minutes"] == EXPECTED_REJECT1_REROUTE_MINUTES
    road_ids = [rv["road_id"] for rv in cont["road_sequence"]]
    assert "BYPASS-W" in road_ids and "BYPASS-E" in road_ids
    assert "LR-BRIDGE" not in road_ids
    # 当前在车仍是全部 6 箱（拒收不卸）
    assert set(body["current_load"]["aboard_box_codes"]) == {
        "B01", "B02", "B03", "B04", "B05", "B06"
    }
    assert body["current_load"]["front_axle_kg"] == pytest.approx(2514.25, abs=0.01)
    assert "拒收" in body["message"] and "不再补送" in body["message"]

    # 拒收回报重发取原结果
    dup = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 1, "result": "rejected"},
    ).json()
    assert dup["idempotent"] is True
    assert dup["report"]["note"] == "整站包装破损拒收"  # 首次备注被保留

    # 第 2、3 站正常收货
    r = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 2, "result": "received"},
    )
    assert r.json()["suggested_next_stop_no"] == 3
    r = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 3, "result": "received"},
    )
    body = r.json()
    assert body["trip_status"] == "completed"
    # 最后返回段仍载着拒收站的 B01/B02 随车回仓
    ret = body["continuation"]["legs"][-1]
    assert ret["phase"] == "return"
    assert sorted(ret["aboard_box_codes"]) == ["B01", "B02"]
    assert ret["front_axle_kg"] == pytest.approx(1851.25, abs=0.01)

    detail = client.get(f"/api/delivery-trips/{trip_no}").json()
    states = {s["stop_no"]: s["state"] for s in detail["stop_states"]}
    assert states == {1: "rejected", 2: "received", 3: "received"}


# ---------------------------------------------------------------- 拒收停走

def test_rejection_without_route_records_result_and_blocks(client, demo_payload):
    order_no, _ = _issue_order(client, demo_payload)
    trip_no = _create_trip(client, order_no, NETWORK_BLOCKED)["trip_no"]

    r = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 1, "result": "rejected", "reporter": "司机-老王", "note": "桥限重无法绕行"},
    )
    assert r.status_code == 200, r.text  # 现场结果必须记录，不因无路可走而 5xx
    body = r.json()
    assert body["can_continue"] is False
    assert body["trip_status"] == "blocked"
    assert "无法续送" in body["message"]
    cont = body["continuation"]
    assert cont["feasible"] is False
    assert cont["diagnostics"]["unreachable_target_nodes"] == ["J2", "J3", "O"]
    blocked_ids = {b["road_id"] for b in cont["diagnostics"]["blocked_roads"]}
    assert "LR-BRIDGE" in blocked_ids
    lr = cont["diagnostics"]["blocked_roads"][0]
    assert any(v["axle"] == "front" and v["load_kg"] == 2514.25 for v in lr["violations"])

    # 详情中现场回报与 blocked 状态已持久化
    detail = client.get(f"/api/delivery-trips/{trip_no}").json()
    assert detail["status"] == "blocked"
    assert detail["report_count"] == 1
    assert detail["reports"][0]["result"] == "rejected"
    assert detail["reports"][0]["note"] == "桥限重无法绕行"
    assert detail["can_continue"] is False
    assert detail["next_stop_no"] is None

    # 同一停靠重发 → 原始 blocked 快照（仍是无法续送）
    dup = client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 1, "result": "rejected"},
    ).json()
    assert dup["idempotent"] is True
    assert dup["can_continue"] is False
    assert dup["continuation"]["feasible"] is False
    assert "无法续送" in dup["message"]

    # 向不存在的行程回报 → 404
    r = client.post(
        "/api/delivery-trips/TR-MISSING/stop-reports",
        json={"stop_no": 1, "result": "received"},
    )
    assert r.status_code == 404


# ---------------------------------------------------------------- 重启续办

def test_trip_resumable_after_app_restart_same_sqlite(client, demo_payload, tmp_path, monkeypatch):
    order_no, _ = _issue_order(client, demo_payload)
    trip_no = _create_trip(client, order_no, NETWORK_REROUTE)["trip_no"]
    client.post(
        f"/api/delivery-trips/{trip_no}/stop-reports",
        json={"stop_no": 1, "result": "received", "reporter": "司机-老李"},
    )

    # 模拟进程重启：新建 TestClient 并重新执行 lifespan（init_db 幂等），
    # 底层仍是 conftest 注入的同一个 SQLite 文件。
    from app.main import app

    with TestClient(app) as restarted:
        r = restarted.get(f"/api/delivery-trips/{trip_no}")
        assert r.status_code == 200, r.text
        detail = r.json()
        assert detail["report_count"] == 1
        assert detail["reports"][0]["result"] == "received"
        assert detail["current_node"] == "J1"
        assert detail["next_stop_no"] == 2
        assert detail["continuation"]["unload_order"] == [2, 3]
        # 重启后仍可继续回报第 2 站
        r = restarted.post(
            f"/api/delivery-trips/{trip_no}/stop-reports",
            json={"stop_no": 2, "result": "received"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["suggested_next_stop_no"] == 3

    # 原 client 也能看到重启后写入的回报（同一数据库卷）
    detail = client.get(f"/api/delivery-trips/{trip_no}").json()
    assert detail["report_count"] == 2
