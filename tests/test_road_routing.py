"""限载道路路径求解器的纯计算测试。"""

from __future__ import annotations

import pytest

from app.delivery_demo import NETWORK_BLOCKED, NETWORK_REROUTE, loading_positions_for_demo
from app.demo_scenario import DEMO_REQUEST
from app.road_routing import CargoModel, Road, all_pairs_shortest, plan_delivery


@pytest.fixture
def model() -> CargoModel:
    positions = {p["box_code"]: p["slot_no"] for p in loading_positions_for_demo()}
    return CargoModel(DEMO_REQUEST["vehicle"], DEMO_REQUEST["slots"], DEMO_REQUEST["boxes"], positions)


def test_axle_loads_match_hand_calculation(model):
    all_codes = [b["box_code"] for b in DEMO_REQUEST["boxes"]]
    f, r = model.axle_loads(all_codes)
    assert f == pytest.approx(2514.25, abs=0.01)
    assert r == pytest.approx(2675.75, abs=0.01)
    f1, r1 = model.axle_loads(["B03", "B04", "B05", "B06"])
    assert (f1, r1) == pytest.approx((1863.0, 2477.0), abs=0.01)


def test_optimal_tour_unloads_first_before_limited_road(model):
    route = plan_delivery(
        network=NETWORK_REROUTE, model=model,
        start_node="O", home_node="O", pending_stops=[1, 2, 3],
    )
    assert route["feasible"] is True
    assert route["unload_order"] == [1, 2, 3]
    assert route["total_minutes"] == 36.0
    # 最优线路是一个闭合环线：O 出发、回 O
    assert route["legs"][0]["from_node"] == "O"
    assert route["legs"][-1]["to_node"] == "O"
    # 每条道路都有逐段轴荷核对且全部合格
    for leg in route["legs"]:
        assert leg["within_limits"]
        for rv in leg["roads"]:
            assert rv["within_limits"]


def test_shortest_path_chain_reconstructs_all_intermediate_nodes():
    """Dijkstra 回溯链应包含途经的全部路口与道路（路过节点不产生卸货事件）。"""
    names = ["O", "A", "B", "C"]
    index = {n: i for i, n in enumerate(names)}
    roads = [
        Road(1, "e1", "O", "A", 1.0, 9999, 9999),
        Road(2, "e2", "A", "B", 1.0, 9999, 9999),
        Road(3, "e3", "B", "C", 1.0, 9999, 9999),
    ]
    adjacency = [[(1, 0)], [(2, 1)], [(3, 2)], []]
    table = all_pairs_shortest(index, roads, adjacency, {0, 1, 2})
    chain = table.chain("O", "C")
    assert chain is not None
    node_idxs, edge_idxs = chain
    assert [names[i] for i in node_idxs] == ["O", "A", "B", "C"]
    assert edge_idxs == [0, 1, 2]


def test_unload_at_station_makes_limited_return_road_pass(model):
    """单站场景：返回路前轴上限 1500kg，载该站 B01/B02 时 F=1851.25 不可过；
    卸货后空车 F=1200 即可过——求解器应给出 O→A 收货→A→O 的环线。"""
    net = {
        "origin_node": "O",
        "stations": [{"stop_no": 1, "node_id": "A"}],
        "roads": [
            {"road_id": "in", "from_node": "O", "to_node": "A", "minutes": 5,
             "front_axle_limit_kg": 9999, "rear_axle_limit_kg": 9999},
            {"road_id": "out", "from_node": "A", "to_node": "O", "minutes": 5,
             "front_axle_limit_kg": 1500.0, "rear_axle_limit_kg": 9999},
        ],
    }
    route = plan_delivery(network=net, model=model, start_node="O", home_node="O",
                          pending_stops=[1])
    assert route["feasible"] is True, route.get("reason")
    assert route["unload_order"] == [1]
    assert route["total_minutes"] == 10.0
    return_leg = route["legs"][-1]
    assert return_leg["phase"] == "return"
    assert return_leg["aboard_box_codes"] == []
    out_road = return_leg["roads"][0]
    assert out_road["road_id"] == "out" and out_road["within_limits"]


def test_limited_arrival_road_blocks_when_loaded(model):
    """驶入站的限载路在在车轴荷超限时直接不可达 → 整体无解并给堵点诊断。"""
    net = {
        "origin_node": "O",
        "stations": [{"stop_no": 1, "node_id": "A"}],
        "roads": [
            {"road_id": "in", "from_node": "O", "to_node": "A", "minutes": 5,
             "front_axle_limit_kg": 1700.0, "rear_axle_limit_kg": 9999},
            {"road_id": "out", "from_node": "A", "to_node": "O", "minutes": 5,
             "front_axle_limit_kg": 9999, "rear_axle_limit_kg": 9999},
        ],
    }
    route = plan_delivery(network=net, model=model, start_node="O", home_node="O",
                          pending_stops=[1])
    assert route["feasible"] is False
    assert any(b["road_id"] == "in" for b in route["diagnostics"]["blocked_roads"])
    blocked_in = next(b for b in route["diagnostics"]["blocked_roads"] if b["road_id"] == "in")
    front_violation = next(v for v in blocked_in["violations"] if v["axle"] == "front")
    assert front_violation["load_kg"] == pytest.approx(1851.25, abs=0.01)
    assert front_violation["deviation_kg"] == pytest.approx(151.25, abs=0.01)


def test_blocked_network_reject_diagnostics(model):
    route = plan_delivery(
        network=NETWORK_BLOCKED, model=model,
        start_node="J1", home_node="O", pending_stops=[2, 3], fixed_aboard=["B01", "B02"],
    )
    assert route["feasible"] is False
    assert "无法给出可执行续程线路" in route["reason"]
    assert route["diagnostics"]["unreachable_target_nodes"] == ["J2", "J3", "O"]
    first_block = route["diagnostics"]["blocked_roads"][0]
    assert first_block["road_id"] == "LR-BRIDGE"
    assert first_block["violations"][0]["deviation_kg"] == pytest.approx(514.25, abs=0.01)


def test_k0_returns_fixed_aboard_load(model):
    route = plan_delivery(
        network=NETWORK_REROUTE, model=model,
        start_node="J3", home_node="O", pending_stops=[], fixed_aboard=["B01", "B02"],
    )
    assert route["feasible"] is True
    assert route["unload_order"] == []
    assert route["legs"][0]["phase"] == "return"
    assert route["legs"][0]["aboard_box_codes"] == ["B01", "B02"]
    assert route["total_minutes"] == 12.0


def test_no_route_when_station_disconnected(model):
    net = {
        "origin_node": "O",
        "stations": [{"stop_no": 1, "node_id": "A"}],
        "roads": [
            {"road_id": "r1", "from_node": "O", "to_node": "B", "minutes": 3,
             "front_axle_limit_kg": 9999, "rear_axle_limit_kg": 9999},
        ],
    }
    route = plan_delivery(network=net, model=model, start_node="O", home_node="O",
                          pending_stops=[1])
    assert route["feasible"] is False
    assert "A" in route["diagnostics"]["unreachable_target_nodes"]
