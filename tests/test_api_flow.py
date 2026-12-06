"""API 全流程测试：建表 → 错报退回 → 正确开单 → 查单 → 复秤级联失效 → 重建。"""

from __future__ import annotations

import pytest


def test_health_docs_and_demo_scenario(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"

    r = client.get("/docs")
    assert r.status_code == 200 and "swagger" in r.text.lower()

    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for required in [
        "/api/solve",
        "/api/stowage-plans",
        "/api/weighings",
        "/api/dispatch-orders/{order_no}",
        "/api/stowage-plans/{plan_no}/loading-report",
    ]:
        assert required in paths

    r = client.get("/api/demo/scenario")
    assert r.status_code == 200
    assert len(r.json()["request"]["slots"]) == 8


def test_solve_endpoint_and_validation(client, demo_payload):
    r = client.post("/api/solve", json={**demo_payload, "objective": "min_moves"})
    assert r.status_code == 201 or r.status_code == 200
    data = r.json()
    assert data["feasible"] is True
    assert data["moved_boxes"][0]["box_code"] == "B05"

    # 箱数超过箱位
    bad = {**demo_payload, "slots": demo_payload["slots"][:2]}
    r = client.post("/api/solve", json=bad)
    assert r.status_code == 422

    # 箱位距离超过轴距
    bad = {
        **demo_payload,
        "slots": [{"slot_no": 1, "distance_from_front_m": 9.9}],
        "boxes": demo_payload["boxes"][:1],
    }
    r = client.post("/api/solve", json=bad)
    assert r.status_code == 422

    # 重复箱号
    bad = {
        **demo_payload,
        "boxes": [
            {"box_code": "DUP", "weight_kg": 100, "current_slot_no": 1, "unload_stop": 1},
            {"box_code": "DUP", "weight_kg": 100, "current_slot_no": 2, "unload_stop": 1},
        ],
    }
    r = client.post("/api/solve", json=bad)
    assert r.status_code == 422

    # 轴荷范围 min>=max
    bad = {**demo_payload, "vehicle": {**demo_payload["vehicle"], "front_axle_min_kg": 9999}}
    r = client.post("/api/solve", json=bad)
    assert r.status_code == 422


def test_full_dispatch_lifecycle_with_reweigh(client, demo_payload):
    # 1) 建表
    r = client.post("/api/stowage-plans", json={**demo_payload, "objective": "min_moves"})
    assert r.status_code == 201, r.text
    plan = r.json()
    plan_no = plan["plan_no"]
    assert plan_no.startswith("PL") and plan["feasible"] is True
    assert plan["dispatch_order_no"] is None

    # 表详情
    r = client.get(f"/api/stowage-plans/{plan_no}")
    assert r.status_code == 200 and r.json()["plan_no"] == plan_no

    # 不存在的表
    assert client.get("/api/stowage-plans/PL-NOPE").status_code == 404

    correct = [
        {"box_code": a["box_code"], "slot_no": a["assigned_slot_no"]}
        for a in plan["assignments"]
    ]

    # 2) 错报：B05/B01 错位 → 409 + mismatches，且不开单
    wrong = [dict(p) for p in correct]
    for p in wrong:
        if p["box_code"] == "B05":
            p["slot_no"] = 2
        if p["box_code"] == "B01":
            p["slot_no"] = 1
    r = client.post(f"/api/stowage-plans/{plan_no}/loading-report",
                    json={"positions": wrong, "reporter": "tester"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "不一致" in detail["message"]
    codes = {m["box_code"] for m in detail["mismatches"]}
    assert {"B05", "B01"} <= codes
    assert client.get("/api/dispatch-orders").json() == []

    # 3) 缺箱上报 → 409 missing
    r = client.post(f"/api/stowage-plans/{plan_no}/loading-report",
                    json={"positions": correct[:-1]})
    assert r.status_code == 409
    assert "missing_box_codes" in r.json()["detail"]

    # 4) 正确报装 → 开单
    r = client.post(f"/api/stowage-plans/{plan_no}/loading-report",
                    json={"positions": correct, "reporter": "装车员"})
    assert r.status_code == 200, r.text
    body = r.json()
    order = body["order"]
    order_no = order["order_no"]
    assert order_no.startswith("DC")
    assert order["departable"] is True
    assert order["actual_loading_json"] if isinstance(order["actual_loading_json"], list) else True

    # 5) 幂等：重复正确上报返回原单
    r2 = client.post(f"/api/stowage-plans/{plan_no}/loading-report",
                     json={"positions": correct})
    assert r2.status_code == 200
    assert r2.json()["order"]["order_no"] == order_no
    assert r2.json()["order"]["already_issued"] is True

    # 6) 凭单号查询
    r = client.get(f"/api/dispatch-orders/{order_no}")
    assert r.status_code == 200
    assert r.json()["departable"] is True
    assert client.get("/api/dispatch-orders/DC-MISSING").status_code == 404

    # 7) 复秤改重 B05 420→460 → 级联失效
    r = client.post("/api/weighings",
                    json={"box_code": "B05", "weight_kg": 460.0, "note": "复秤"})
    assert r.status_code == 201
    rw = r.json()
    assert rw["changed"] is True
    assert plan_no in rw["invalidated_plan_nos"]
    assert order_no in rw["invalidated_order_nos"]

    # 8) 旧单不可出车，旧表 invalid，旧表报装被拒
    o = client.get(f"/api/dispatch-orders/{order_no}").json()
    assert o["departable"] is False
    assert "复秤" in o["invalid_reason_detail"]

    p = client.get(f"/api/stowage-plans/{plan_no}").json()
    assert p["status"] == "invalid" and p["invalid_reason"]

    r = client.post(f"/api/stowage-plans/{plan_no}/loading-report",
                    json={"positions": correct})
    assert r.status_code == 409
    assert "失效" in r.json()["detail"]["message"]

    # 9) 同重量复秤不失效
    r = client.post("/api/weighings", json={"box_code": "B05", "weight_kg": 460.0})
    assert r.json()["changed"] is False

    # 10) 改重后重建新表 + 新单
    new_payload = {**demo_payload, "objective": "min_moves"}
    new_payload["boxes"] = [
        {**b, "weight_kg": 460.0} if b["box_code"] == "B05" else dict(b)
        for b in demo_payload["boxes"]
    ]
    r = client.post("/api/stowage-plans", json=new_payload)
    assert r.status_code == 201, r.text
    plan2 = r.json()
    assert plan2["feasible"] is True
    new_positions = [
        {"box_code": a["box_code"], "slot_no": a["assigned_slot_no"]}
        for a in plan2["assignments"]
    ]
    r = client.post(f"/api/stowage-plans/{plan2['plan_no']}/loading-report",
                    json={"positions": new_positions})
    assert r.status_code == 200
    order2 = r.json()["order"]
    assert order2["departable"] is True
    assert order2["order_no"] != order_no

    # 11) 列表与称重落库
    plans = client.get("/api/stowage-plans").json()
    orders = client.get("/api/dispatch-orders").json()
    weighings = client.get("/api/weighings", params={"box_code": "B05"}).json()
    assert {p["plan_no"] for p in plans} >= {plan_no, plan2["plan_no"]}
    assert {o["order_no"] for o in orders} >= {order_no, order2["order_no"]}
    assert any(w["source"] == "reweigh" and w["weight_kg"] == 460.0 for w in weighings)
    assert any(w["source"] == "plan_input" for w in weighings)


def test_infeasible_plan_cannot_issue_order(client):
    payload = {
        "objective": "min_moves",
        "vehicle": {
            "empty_front_axle_kg": 100.0,
            "empty_rear_axle_kg": 100.0,
            "wheelbase_m": 4.0,
            "front_axle_min_kg": 50.0,
            "front_axle_max_kg": 300.0,
            "rear_axle_min_kg": 50.0,
            "rear_axle_max_kg": 5000.0,
        },
        "slots": [{"slot_no": 1, "distance_from_front_m": 0.0}],
        "boxes": [
            {"box_code": "X1", "weight_kg": 1000.0, "current_slot_no": 1, "unload_stop": 1}
        ],
    }
    r = client.post("/api/stowage-plans", json=payload)
    assert r.status_code == 201
    plan = r.json()
    assert plan["feasible"] is False
    r = client.post(f"/api/stowage-plans/{plan['plan_no']}/loading-report",
                    json={"positions": [{"box_code": "X1", "slot_no": 1}]})
    assert r.status_code == 409
    assert "无解" in r.json()["detail"]["message"]
    assert client.get("/api/dispatch-orders").json() == []
