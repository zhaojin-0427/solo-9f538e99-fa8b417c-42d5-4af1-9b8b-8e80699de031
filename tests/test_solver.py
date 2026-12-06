"""求解器核心行为测试。"""

from __future__ import annotations

import pytest

from app.demo_scenario import DEMO_REQUEST, revised_demo_request
from app.solver import solve_request


def _solve(objective: str = "min_moves", payload: dict | None = None) -> dict:
    return solve_request({**(payload or DEMO_REQUEST), "objective": objective})


def test_demo_current_layout_fails_right_after_first_stop():
    r = _solve("min_moves")
    assert r["feasible"] is True
    cur = r["current_layout"]
    assert cur is not None and cur["feasible"] is False
    # 第 2 段 = 第一站卸完 B01/B02 后驶往第 2 站
    leg2 = cur["legs"][1]
    assert leg2["leg_no"] == 2
    assert leg2["endpoint_stop"] == 2
    assert leg2["front_axle_kg"] == pytest.approx(1548.0, abs=0.01)
    assert any(
        v["axle"] == "front" and v["kind"] == "below_min" for v in leg2["violations"]
    )


def test_min_moves_only_one_box_and_it_is_b05_to_slot_1():
    r = _solve("min_moves")
    assert r["selected"]["moved_count"] == 1
    assert len(r["moved_boxes"]) == 1
    move = r["moved_boxes"][0]
    assert move["box_code"] == "B05"
    assert move["from_slot_no"] == 7
    assert move["to_slot_no"] == 1
    for leg in r["legs"]:
        assert leg["within_limits"], leg
        assert leg["leg_min_margin_kg"] >= -1e-6


def test_selected_assignment_is_one_box_per_slot():
    r = _solve("min_moves")
    assigned = [a["assigned_slot_no"] for a in r["assignments"]]
    assert len(assigned) == len(set(assigned)) == 6
    layout_codes = [s["box_code"] for s in r["slot_layout"] if s["box_code"]]
    assert sorted(layout_codes) == sorted(b["box_code"] for b in DEMO_REQUEST["boxes"])
    # 8 个箱位全部回包，且距离与输入一致
    assert [s["slot_no"] for s in r["slot_layout"]] == [1, 2, 3, 4, 5, 6, 7, 8]


def test_max_margin_beats_or_equals_min_moves_margin():
    rm = _solve("min_moves")
    rx = _solve("max_margin")
    assert rx["feasible"] and rm["feasible"]
    assert rx["worst_min_margin_kg"] >= rm["worst_min_margin_kg"] - 1e-6
    # 余量优先方案通常愿意多挪箱
    assert rx["selected"]["moved_count"] >= rm["selected"]["moved_count"]
    assert rx["worst_min_margin_kg"] >= 200  # 演示场景下应显著改善


def test_enumeration_count_is_permutations():
    r = _solve("min_moves")
    # 8 个箱位选 6 个排列 = P(8,6)=20160
    assert r["summary"]["assignment_count"] == 8 * 7 * 6 * 5 * 4 * 3
    assert r["summary"]["feasible_assignment_count"] > 0


def test_infeasible_returns_reason_and_diagnostics():
    impossible = {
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
    r = solve_request(impossible)
    assert r["feasible"] is False
    assert "无解" in r["message"]
    assert r["reason"] == r["message"]
    assert r["diagnostics"] and r["diagnostics"]["violations"]
    assert r["assignments"] == [] and r["moved_boxes"] == []


def test_reweighed_scenario_still_feasible():
    r = solve_request(revised_demo_request(460.0, "min_moves"))
    assert r["feasible"] is True, r.get("message")
    for leg in r["legs"]:
        assert leg["within_limits"]


def test_all_boxes_unload_same_stop_single_leg():
    payload = {
        "objective": "min_moves",
        "vehicle": {
            "empty_front_axle_kg": 1000.0,
            "empty_rear_axle_kg": 1000.0,
            "wheelbase_m": 4.0,
            "front_axle_min_kg": 800.0,
            "front_axle_max_kg": 4000.0,
            "rear_axle_min_kg": 800.0,
            "rear_axle_max_kg": 4000.0,
        },
        "slots": [
            {"slot_no": 1, "distance_from_front_m": 0.5},
            {"slot_no": 2, "distance_from_front_m": 3.5},
        ],
        "boxes": [
            {"box_code": "A", "weight_kg": 200.0, "current_slot_no": 1, "unload_stop": 1},
            {"box_code": "B", "weight_kg": 200.0, "current_slot_no": 2, "unload_stop": 1},
        ],
    }
    r = solve_request(payload)
    assert r["feasible"] is True
    assert len(r["legs"]) == 1
    assert r["legs"][0]["aboard_box_codes"] == ["A", "B"]


def test_unknown_objective_raises():
    with pytest.raises(ValueError):
        solve_request({**DEMO_REQUEST, "objective": "whatever"})
