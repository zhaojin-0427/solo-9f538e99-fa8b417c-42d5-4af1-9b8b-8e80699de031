"""限载送货的内置演示场景与预期结果。

故事线（与需求逐条对应）
----------------------
沿用 ``demo_scenario.DEMO_REQUEST`` 的 6 箱 8 位、3 个卸货站，并用 min_moves
求解选中的实装箱位（B05 已由 7 号位移到 1 号前位）开出出车单。

轴荷快照（实装箱位下，力矩模型）：

* 全车在车：前轴 2514.25kg / 后轴 2675.75kg；
* 第 1 站卸下 B01(450kg@2号位)、B02(400kg@3号位) 后：
  前轴 1863.00kg / 后轴 2477.00kg；
* 第 2 站再卸 B03/B04 后：前轴 1621.50kg / 后轴 2098.50kg；
* 第 3 站卸完：空车 1200/1800kg。

路网里的关键有向路 ``LR-BRIDGE``（J1→G，6 分钟）限值为
**前轴 ≤2000kg、后轴 ≤2600kg**：全车时前后轴都超限（2514.25>2000、
2675.75>2600），而在第 1 站卸完 B01/B02 后即满足（1863≤2000、2477≤2600）。
因此最优环线必须“先到 J1 卸第 1 站，再过限载桥”，最优次序 1→2→3、
全程 36 分钟。

两套路网：

* ``NETWORK_REROUTE``：另有 J1→H→G 绕行便道（共 20 分钟、无限载）。
  第 1 站**拒收**时 B01/B02 随车、全车重量仍压在 J1，限载桥不可用，
  余程自动改走绕行便道，次序改为 2→3，最后载着拒收箱回仓（改线分支）。
* ``NETWORK_BLOCKED``：J1 只有限载桥一条出段、无绕行。第 1 站拒收后
  现场结果照常落库，但重算无可行续程，返回 ``can_continue=false`` 与
  “无法续送”诊断（停走分支）。
"""

from __future__ import annotations

from typing import Any

from .demo_scenario import DEMO_REQUEST
from .solver import solve_request

LIMITED_ROAD_ID = "LR-BRIDGE"
LIMITED_ROAD_NO = 2
EXPECTED_OPTIMAL_ORDER = [1, 2, 3]
EXPECTED_OPTIMAL_MINUTES = 36.0
EXPECTED_FULL_FRONT = 2514.25
EXPECTED_FULL_REAR = 2675.75
EXPECTED_AFTER_STOP1_FRONT = 1863.0
EXPECTED_AFTER_STOP1_REAR = 2477.0
EXPECTED_REJECT1_REROUTE_ORDER = [2, 3]
EXPECTED_REJECT1_REROUTE_MINUTES = 42.0

# 含绕行便道的路网：支撑“先卸货过限载路” happy path 与“拒收后改线”
NETWORK_REROUTE: dict[str, Any] = {
    "origin_node": "O",
    "stations": [
        {"stop_no": 1, "node_id": "J1", "name": "一号卸货站路口（限载桥桥头）"},
        {"stop_no": 2, "node_id": "J2", "name": "二号卸货站路口（城东）"},
        {"stop_no": 3, "node_id": "J3", "name": "三号卸货站路口（城南）"},
    ],
    "roads": [
        {
            "road_id": "RD-01", "from_node": "O", "to_node": "J1", "minutes": 8,
            "front_axle_limit_kg": 6000.0, "rear_axle_limit_kg": 6000.0,
            "name": "仓门大道（始发→一号站）",
        },
        {
            "road_id": "LR-BRIDGE", "from_node": "J1", "to_node": "G", "minutes": 6,
            "front_axle_limit_kg": 2000.0, "rear_axle_limit_kg": 2600.0,
            "name": "限载桥（前轴≤2000 / 后轴≤2600）",
        },
        {
            "road_id": "BYPASS-W", "from_node": "J1", "to_node": "H", "minutes": 10,
            "front_axle_limit_kg": 6000.0, "rear_axle_limit_kg": 6000.0,
            "name": "绕行便道西段（无限载）",
        },
        {
            "road_id": "BYPASS-E", "from_node": "H", "to_node": "G", "minutes": 10,
            "front_axle_limit_kg": 6000.0, "rear_axle_limit_kg": 6000.0,
            "name": "绕行便道东段（无限载）",
        },
        {
            "road_id": "G-J2", "from_node": "G", "to_node": "J2", "minutes": 4,
            "front_axle_limit_kg": 6000.0, "rear_axle_limit_kg": 6000.0,
            "name": "桥头→二号站",
        },
        {
            "road_id": "G-J3", "from_node": "G", "to_node": "J3", "minutes": 8,
            "front_axle_limit_kg": 6000.0, "rear_axle_limit_kg": 6000.0,
            "name": "桥头→三号站",
        },
        {
            "road_id": "J2-J3", "from_node": "J2", "to_node": "J3", "minutes": 6,
            "front_axle_limit_kg": 6000.0, "rear_axle_limit_kg": 6000.0,
            "name": "二号站→三号站",
        },
        {
            "road_id": "J3-O", "from_node": "J3", "to_node": "O", "minutes": 12,
            "front_axle_limit_kg": 6000.0, "rear_axle_limit_kg": 6000.0,
            "name": "三号站→仓门（返回）",
        },
        {
            "road_id": "J2-O", "from_node": "J2", "to_node": "O", "minutes": 15,
            "front_axle_limit_kg": 6000.0, "rear_axle_limit_kg": 6000.0,
            "name": "二号站→仓门（备用返回）",
        },
    ],
}

# 无绕行路网：第 1 站拒收后在 J1 无路可走，用于“停走 / 无法续送”演示
NETWORK_BLOCKED: dict[str, Any] = {
    "origin_node": "O",
    "stations": NETWORK_REROUTE["stations"],
    "roads": [
        rd for rd in NETWORK_REROUTE["roads"]
        if rd["road_id"] not in ("BYPASS-W", "BYPASS-E")
    ],
}


def loading_positions_for_demo() -> list[dict[str, Any]]:
    """min_moves 方案的逐箱实装箱位（报装时须逐箱一致才能开出车单）。"""
    result = solve_request({**DEMO_REQUEST, "objective": "min_moves"})
    if not result.get("feasible"):  # pragma: no cover - 演示场景必须可行
        raise RuntimeError("内置演示配载场景求解失败")
    return [
        {"box_code": a["box_code"], "slot_no": a["assigned_slot_no"]}
        for a in result["assignments"]
    ]


def delivery_demo_scenario() -> dict[str, Any]:
    """GET /api/demo/delivery-scenario 的完整演示包。"""
    positions = loading_positions_for_demo()
    return {
        "title": "限载道路送货 · 演示场景",
        "story": (
            "凭 min_moves 出车单（B05 已移到 1 号前位）创建行程；"
            "关键路 LR-BRIDGE 前轴上限 2000kg：全车 2514.25kg 不能过，"
            "第 1 站卸 B01/B02 后前轴 1863kg 即可过——最优线路先卸第 1 站再过桥，"
            "次序 1→2→3、36 分钟。第 1 站拒收时箱随车，限载桥仍不可过："
            "有绕行路网改走便道（次序 2→3，42 分钟）；无绕行路网则记录现场结果并提示无法续送。"
        ),
        "stowage_request": {**DEMO_REQUEST, "objective": "min_moves"},
        "loading_positions": positions,
        "correct_loading_report": {"reporter": "装车员-演示", "positions": positions},
        "networks": {
            "reroute": {
                "name": "含绕行便道（先卸货过限载路 + 拒收改线）",
                "network": NETWORK_REROUTE,
                "expected_initial": {
                    "feasible": True,
                    "unload_order": EXPECTED_OPTIMAL_ORDER,
                    "total_minutes": EXPECTED_OPTIMAL_MINUTES,
                    "limited_road_id": LIMITED_ROAD_ID,
                    "limited_road_after_stop_front_kg": EXPECTED_AFTER_STOP1_FRONT,
                    "limited_road_after_stop_rear_kg": EXPECTED_AFTER_STOP1_REAR,
                },
                "expected_reject_stop1": {
                    "can_continue": True,
                    "unload_order": EXPECTED_REJECT1_REROUTE_ORDER,
                    "total_minutes": EXPECTED_REJECT1_REROUTE_MINUTES,
                    "uses_road_ids": ["BYPASS-W", "BYPASS-E"],
                    "avoids_road_ids": [LIMITED_ROAD_ID],
                },
            },
            "blocked": {
                "name": "无绕行（拒收后停走 / 无法续送）",
                "network": NETWORK_BLOCKED,
                "expected_initial": {
                    "feasible": True,
                    "unload_order": EXPECTED_OPTIMAL_ORDER,
                    "total_minutes": EXPECTED_OPTIMAL_MINUTES,
                },
                "expected_reject_stop1": {
                    "can_continue": False,
                    "message_contains": "无法续送",
                    "blocked_road_id": LIMITED_ROAD_ID,
                },
            },
        },
        "walkthrough": [
            "1) POST /api/stowage-plans，body 取 stowage_request，建配载表；",
            "2) POST /api/stowage-plans/{plan_no}/loading-report，"
            "body 用 correct_loading_report，取得 order.order_no（DC-…）；",
            "3) POST /api/delivery-trips，body="
            '{"order_no":"<DC单号>","network": networks.reroute.network}，'
            "回包 initial_route / 顶层 continuation 即最短线路：次序 1→2→3、36 分钟，"
            "road_sequence 含 LR-BRIDGE，且该路所在段在车箱已不含 B01/B02；",
            "4) POST /api/delivery-trips/{trip_no}/stop-reports，"
            '{"stop_no":1,"result":"received","reporter":"司机-老李"}：'
            "收货才卸箱，回包 continuation 仍走 LR-BRIDGE，suggested_next_stop_no=2；",
            "5) 依次回报第 2、3 站 received，末站后 trip_status=completed，"
            "continuation 为 J3→O 空车返回；重复 POST 同一 stop_no 返回 idempotent=true 原结果；",
            "6) 用 networks.blocked.network 再建一张行程，第 1 站报 rejected："
            "现场结果落库，can_continue=false 且 message 含“无法续送”，trip_status=blocked；",
            "7) 用 networks.reroute.network 再建一张行程，第 1 站报 rejected："
            "B01/B02 随车，余程改走 BYPASS-W/BYPASS-E，次序 2→3（42 分钟）；"
            "再报 2、3 站收货，最终返回段仍载着拒收箱 B01/B02 回仓；",
            "8) 重启服务后 GET /api/delivery-trips/{trip_no} 可凭原 SQLite 库继续查看/续办。",
        ],
    }
