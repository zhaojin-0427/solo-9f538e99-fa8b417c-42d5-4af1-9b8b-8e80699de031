"""官方演示场景：巡展车六箱八站位、三站卸货。

故事线（与题目描述对应）
----------------------
* 空车：前轴 1200kg / 后轴 1800kg，轴距 4.0m；
* 轴荷允许范围：前轴 1600~2700kg、后轴 1300~3300kg；
* 8 个箱位（距前轴 0.2~3.7m），车上 6 箱，1、4 号位暂空；
* 现位把第 1 站要卸的 B01/B02 放在靠前的 2、3 号位——第一站卸下后，
  驶往第 2 站的行车段前轴荷只有 1548kg，低于前轴下限 1600kg（欠载 52kg）；
  第 2 站再卸 B03/B04 后，第 3 段前轴仅 1306.5kg；
* 少挪箱目标：只需把全程在车的重箱 B05（第 3 站卸）从 7 号后位移到空的
  1 号前位，三段即全部合格（最紧余量 21.5kg）；
* 最大余量目标：多挪 2 箱（共 3 箱），全程最小余量可提高到约 246.5kg。

复秤演示：B05 由 420kg 复秤为 460kg，旧配载表与出车单立即失效。
"""

from __future__ import annotations

import copy

DEMO_REQUEST: dict = {
    "objective": "min_moves",
    "vehicle": {
        "empty_front_axle_kg": 1200.0,
        "empty_rear_axle_kg": 1800.0,
        "wheelbase_m": 4.0,
        "front_axle_min_kg": 1600.0,
        "front_axle_max_kg": 2700.0,
        "rear_axle_min_kg": 1300.0,
        "rear_axle_max_kg": 3300.0,
    },
    "slots": [
        {"slot_no": 1, "distance_from_front_m": 0.2},
        {"slot_no": 2, "distance_from_front_m": 0.7},
        {"slot_no": 3, "distance_from_front_m": 1.2},
        {"slot_no": 4, "distance_from_front_m": 1.7},
        {"slot_no": 5, "distance_from_front_m": 2.2},
        {"slot_no": 6, "distance_from_front_m": 2.7},
        {"slot_no": 7, "distance_from_front_m": 3.2},
        {"slot_no": 8, "distance_from_front_m": 3.7},
    ],
    "boxes": [
        {"box_code": "B01", "weight_kg": 450.0, "current_slot_no": 2, "unload_stop": 1},
        {"box_code": "B02", "weight_kg": 400.0, "current_slot_no": 3, "unload_stop": 1},
        {"box_code": "B03", "weight_kg": 320.0, "current_slot_no": 5, "unload_stop": 2},
        {"box_code": "B04", "weight_kg": 300.0, "current_slot_no": 6, "unload_stop": 2},
        {"box_code": "B05", "weight_kg": 420.0, "current_slot_no": 7, "unload_stop": 3},
        {"box_code": "B06", "weight_kg": 300.0, "current_slot_no": 8, "unload_stop": 3},
    ],
}

# 复秤改重演示：关键箱 B05 420 -> 460 kg
REWEIGH_DEMO: dict = {
    "box_code": "B05",
    "weight_kg": 460.0,
    "note": "复秤：B05 实重 460kg（原录入 420kg）",
}
REWEIGH_BOX_CODE = "B05"
REWEIGH_NEW_WEIGHT = 460.0


def revised_demo_request(new_weight_b05: float = REWEIGH_NEW_WEIGHT, objective: str = "min_moves") -> dict:
    """复秤改重后重新配载的请求（深拷贝，避免污染常量）。"""
    payload = copy.deepcopy(DEMO_REQUEST)
    payload["objective"] = objective
    for box in payload["boxes"]:
        if box["box_code"] == REWEIGH_BOX_CODE:
            box["weight_kg"] = new_weight_b05
    return payload
