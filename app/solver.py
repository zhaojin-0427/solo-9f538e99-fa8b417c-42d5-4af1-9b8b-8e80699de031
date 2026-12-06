"""单车多站配载求解器。

物理模型
--------
设轴距为 L，箱位 j 距前轴 d_j（0 <= d_j <= L），箱重 w。
由力矩平衡，该箱对前/后轴的附加轴荷为::

    前轴附加 = w * (L - d_j) / L
    后轴附加 = w * d_j / L

行车段按卸货站次自动生成：把所有不同的卸货站次排序为 s_1 < ... < s_K，
第 k 段为“驶往第 s_k 站”的路段，段内仍在车上的是卸货站次 >= s_k 的箱
（在 s_k 站卸下的箱在到达该站前仍占轴荷）。

决策
----
n 个箱位（<=8）、m 个箱（<=n），每位一箱。对“箱 -> 互不相同箱位”的全部
分配做枚举（最多 P(8,8)=40320 种），逐段核算前后轴荷与余量。

目标
----
* ``min_moves``：先最少化相对“现位”的挪箱数，同数时取全程最小余量最大者；
* ``max_margin``：先最大化全程（所有段、两轴）最小轴荷余量，同值时取挪箱少者。

余量定义为轴荷到上/下限的最小距离 ``min(x-lo, hi-x)``，为负即越界。
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import permutations
from typing import Any, Iterable, Sequence

TOL_KG = 1e-6  # 浮点比较容差（kg）


@dataclass(frozen=True)
class Vehicle:
    empty_front_kg: float
    empty_rear_kg: float
    wheelbase_m: float
    front_min_kg: float
    front_max_kg: float
    rear_min_kg: float
    rear_max_kg: float


@dataclass(frozen=True)
class Slot:
    slot_no: int
    distance_m: float


@dataclass(frozen=True)
class Box:
    box_code: str
    weight_kg: float
    current_slot_no: int | None
    unload_stop: int


@dataclass(frozen=True)
class Leg:
    leg_no: int
    endpoint_stop: int
    aboard_indices: tuple[int, ...]
    label: str


def _round(value: float, ndigits: int = 2) -> float:
    """四舍五入到 0.01 kg / 0.01 m，避免 JSON 出现浮点长尾。"""
    return round(float(value) + 0.0, ndigits)


def build_legs(boxes: Sequence[Box]) -> list[Leg]:
    """按卸货站次生成行车段。"""
    stops = sorted({b.unload_stop for b in boxes})
    legs: list[Leg] = []
    for leg_no, stop in enumerate(stops, start=1):
        aboard = tuple(i for i, b in enumerate(boxes) if b.unload_stop >= stop)
        if leg_no == 1:
            label = f"发车段：始发地 → 第{stop}站"
        else:
            label = f"行车段：第{stops[leg_no - 2]}站 → 第{stop}站"
        legs.append(Leg(leg_no=leg_no, endpoint_stop=stop, aboard_indices=aboard, label=label))
    return legs


def _leg_loads(
    vehicle: Vehicle,
    slots: Sequence[Slot],
    boxes: Sequence[Box],
    assign: Sequence[int],
    leg: Leg,
    front_contrib: Sequence[Sequence[float]],
    rear_contrib: Sequence[Sequence[float]],
) -> dict[str, Any]:
    """计算某分配在某段上的轴荷与余量。"""
    front = vehicle.empty_front_kg
    rear = vehicle.empty_rear_kg
    codes: list[str] = []
    for bi in leg.aboard_indices:
        sj = assign[bi]
        front += front_contrib[bi][sj]
        rear += rear_contrib[bi][sj]
        codes.append(boxes[bi].box_code)

    f_lower_slack = front - vehicle.front_min_kg
    f_upper_slack = vehicle.front_max_kg - front
    r_lower_slack = rear - vehicle.rear_min_kg
    r_upper_slack = vehicle.rear_max_kg - rear

    f_margin = min(f_lower_slack, f_upper_slack)
    r_margin = min(r_lower_slack, r_upper_slack)
    leg_margin = min(f_margin, r_margin)

    violations: list[dict[str, Any]] = []

    def _violation(axle: str, axle_name: str, load: float, kind: str, deviation: float) -> dict[str, Any]:
        return {
            "leg_no": leg.leg_no,
            "leg_label": leg.label,
            "axle": axle,
            "axle_name": axle_name,
            "load_kg": _round(load),
            "limit_min_kg": vehicle.front_min_kg if axle == "front" else vehicle.rear_min_kg,
            "limit_max_kg": vehicle.front_max_kg if axle == "front" else vehicle.rear_max_kg,
            "kind": kind,
            "deviation_kg": _round(deviation),
        }

    if front < vehicle.front_min_kg - TOL_KG:
        violations.append(
            _violation("front", "前轴", front, "below_min", vehicle.front_min_kg - front)
        )
    if front > vehicle.front_max_kg + TOL_KG:
        violations.append(
            _violation("front", "前轴", front, "above_max", front - vehicle.front_max_kg)
        )
    if rear < vehicle.rear_min_kg - TOL_KG:
        violations.append(
            _violation("rear", "后轴", rear, "below_min", vehicle.rear_min_kg - rear)
        )
    if rear > vehicle.rear_max_kg + TOL_KG:
        violations.append(
            _violation("rear", "后轴", rear, "above_max", rear - vehicle.rear_max_kg)
        )

    return {
        "leg_no": leg.leg_no,
        "label": leg.label,
        "endpoint_stop": leg.endpoint_stop,
        "aboard_box_codes": codes,
        "front_axle_kg": _round(front),
        "rear_axle_kg": _round(rear),
        "front_lower_slack_kg": _round(f_lower_slack),
        "front_upper_slack_kg": _round(f_upper_slack),
        "rear_lower_slack_kg": _round(r_lower_slack),
        "rear_upper_slack_kg": _round(r_upper_slack),
        "front_margin_kg": _round(f_margin),
        "rear_margin_kg": _round(r_margin),
        "leg_min_margin_kg": _round(leg_margin),
        "within_limits": not violations,
        "violations": violations,
    }


def evaluate_assignment(
    vehicle: Vehicle,
    slots: Sequence[Slot],
    boxes: Sequence[Box],
    assign: Sequence[int],
    legs: Sequence[Leg] | None = None,
    front_contrib: Sequence[Sequence[float]] | None = None,
    rear_contrib: Sequence[Sequence[float]] | None = None,
) -> dict[str, Any]:
    """评估一个完整分配（assign[i] 为第 i 个箱占用的槽下标）。"""
    if legs is None:
        legs = build_legs(boxes)
    n = len(slots)
    L = vehicle.wheelbase_m
    if front_contrib is None:
        front_contrib = [
            [b.weight_kg * (L - slots[j].distance_m) / L for j in range(n)] for b in boxes
        ]
    if rear_contrib is None:
        rear_contrib = [
            [b.weight_kg * slots[j].distance_m / L for j in range(n)] for b in boxes
        ]

    leg_results = [
        _leg_loads(
            vehicle, slots, boxes, assign, leg, front_contrib, rear_contrib
        )
        for leg in legs
    ]
    min_margin = min(lr["leg_min_margin_kg"] for lr in leg_results) if leg_results else float("inf")
    feasible = all(lr["within_limits"] for lr in leg_results)
    moved = 0
    for i, b in enumerate(boxes):
        if b.current_slot_no is None:
            moved += 1
        else:
            current_index = next(j for j, s in enumerate(slots) if s.slot_no == b.current_slot_no)
            if assign[i] != current_index:
                moved += 1
    return {
        "legs": leg_results,
        "min_margin_kg": min_margin if min_margin != float("inf") else None,
        "feasible": feasible,
        "moved_count": moved,
    }


def _assignment_view(
    vehicle: Vehicle,
    slots: Sequence[Slot],
    boxes: Sequence[Box],
    assign: Sequence[int],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """生成 assignments / slot_layout / moved_boxes 三种视图。"""
    slot_by_index = list(slots)
    assignments: list[dict[str, Any]] = []
    moved_boxes: list[dict[str, Any]] = []
    occupied: dict[int, str] = {}

    for i, b in enumerate(boxes):
        sj = assign[i]
        slot = slot_by_index[sj]
        occupied[sj] = b.box_code
        current_index: int | None = None
        if b.current_slot_no is not None:
            current_index = next(j for j, s in enumerate(slots) if s.slot_no == b.current_slot_no)
        moved = current_index is None or current_index != sj
        assignments.append(
            {
                "box_code": b.box_code,
                "weight_kg": _round(b.weight_kg),
                "unload_stop": b.unload_stop,
                "current_slot_no": b.current_slot_no,
                "assigned_slot_no": slot.slot_no,
                "distance_from_front_m": _round(slot.distance_m, 3),
                "moved": moved,
            }
        )
        if moved:
            moved_boxes.append(
                {
                    "box_code": b.box_code,
                    "weight_kg": _round(b.weight_kg),
                    "from_slot_no": b.current_slot_no,
                    "to_slot_no": slot.slot_no,
                    "distance_from_front_m": _round(slot.distance_m, 3),
                }
            )

    slot_layout = [
        {
            "slot_no": s.slot_no,
            "distance_from_front_m": _round(s.distance_m, 3),
            "box_code": occupied.get(j),
        }
        for j, s in enumerate(slots)
    ]
    return assignments, slot_layout, moved_boxes


def solve(
    vehicle: Vehicle,
    slots: Sequence[Slot],
    boxes: Sequence[Box],
    objective: str = "min_moves",
) -> dict[str, Any]:
    """枚举全部箱位分配并按目标选优，返回完整结果字典。"""
    if objective not in ("min_moves", "max_margin"):
        raise ValueError(f"未知目标: {objective}")

    n = len(slots)
    m = len(boxes)
    L = vehicle.wheelbase_m

    front_contrib = [
        [b.weight_kg * (L - slots[j].distance_m) / L for j in range(n)] for b in boxes
    ]
    rear_contrib = [
        [b.weight_kg * slots[j].distance_m / L for j in range(n)] for b in boxes
    ]
    legs = build_legs(boxes)

    total_assignments = 0
    feasible_count = 0
    best_feasible: dict[str, Any] | None = None
    # 无解时取“最接近可行”的分配（全程最小余量最大，通常为负）做诊断
    best_effort: dict[str, Any] | None = None

    for perm in permutations(range(n), m):
        assign = tuple(perm)
        total_assignments += 1
        ev = evaluate_assignment(
            vehicle, slots, boxes, assign, legs, front_contrib, rear_contrib
        )
        cand = {"assign": assign, "eval": ev}

        if ev["feasible"]:
            feasible_count += 1
            margin = ev["min_margin_kg"] or 0.0
            moved = ev["moved_count"]
            if objective == "min_moves":
                key = (moved, -margin)
                cur_key = (
                    (best_feasible["eval"]["moved_count"], -(best_feasible["eval"]["min_margin_kg"] or 0.0))
                    if best_feasible
                    else None
                )
            else:
                key = (-margin, moved)
                cur_key = (
                    (-(best_feasible["eval"]["min_margin_kg"] or 0.0), best_feasible["eval"]["moved_count"])
                    if best_feasible
                    else None
                )
            if cur_key is None or key < cur_key:
                best_feasible = cand

        margin = ev["min_margin_kg"] if ev["min_margin_kg"] is not None else float("-inf")
        if best_effort is None or margin > (
            best_effort["eval"]["min_margin_kg"]
            if best_effort["eval"]["min_margin_kg"] is not None
            else float("-inf")
        ):
            best_effort = cand

    # 当前（现位）布局自身的校验，用于讲清“第一站卸箱后前轴不够”的故事
    current_assign: list[int] | None = []
    current_ok_input = True
    for b in boxes:
        if b.current_slot_no is None:
            current_assign = None
            break
        try:
            current_assign.append(next(j for j, s in enumerate(slots) if s.slot_no == b.current_slot_no))
        except StopIteration:
            current_ok_input = False
            current_assign = None
            break

    current_layout: dict[str, Any] | None = None
    if current_assign is not None and current_ok_input:
        cur_ev = evaluate_assignment(
            vehicle, slots, boxes, tuple(current_assign), legs, front_contrib, rear_contrib
        )
        current_layout = {
            "feasible": cur_ev["feasible"],
            "moved_count": 0,
            "min_margin_kg": cur_ev["min_margin_kg"],
            "legs": cur_ev["legs"],
            "violations": [v for lr in cur_ev["legs"] for v in lr["violations"]],
        }

    base = {
        "objective": objective,
        "wheelbase_m": _round(L, 3),
        "vehicle": {
            "empty_front_axle_kg": _round(vehicle.empty_front_kg),
            "empty_rear_axle_kg": _round(vehicle.empty_rear_kg),
            "front_axle_range_kg": [vehicle.front_min_kg, vehicle.front_max_kg],
            "rear_axle_range_kg": [vehicle.rear_min_kg, vehicle.rear_max_kg],
        },
        "legs_definition": [
            {
                "leg_no": lg.leg_no,
                "label": lg.label,
                "endpoint_stop": lg.endpoint_stop,
                "aboard_box_codes": [boxes[i].box_code for i in lg.aboard_indices],
            }
            for lg in legs
        ],
        "current_layout": current_layout,
        "summary": {
            "slot_count": n,
            "box_count": m,
            "assignment_count": total_assignments,
            "feasible_assignment_count": feasible_count,
        },
    }

    if best_feasible is None:
        effort_ev = best_effort["eval"] if best_effort else None
        violations: list[dict[str, Any]] = []
        effort_legs: list[dict[str, Any]] = []
        if effort_ev is not None:
            effort_legs = effort_ev["legs"]
            violations = [v for lr in effort_legs for v in lr["violations"]]
        reason = (
            f"无解：枚举了全部 {total_assignments} 种箱位分配，没有任何一种能让各行车段的"
            "前/后轴荷同时落在允许范围内。"
        )
        if violations:
            parts = []
            for v in violations[:6]:
                cmp_text = "低于下限" if v["kind"] == "below_min" else "高于上限"
                parts.append(
                    f"第{v['leg_no']}段{v['axle_name']} {v['load_kg']:g}kg {cmp_text}"
                    f"（限值 {v['limit_min_kg']:g}~{v['limit_max_kg']:g}，偏差 {v['deviation_kg']:g}kg）"
                )
            reason += "最接近的方案仍有越界：" + "；".join(parts) + "。"
        reason += "建议：放宽轴荷范围、增加/调整箱位、减轻箱重或改变卸货站次后重算。"
        return {
            **base,
            "feasible": False,
            "message": reason,
            "reason": reason,
            "selected": None,
            "assignments": [],
            "slot_layout": [
                {"slot_no": s.slot_no, "distance_from_front_m": _round(s.distance_m, 3), "box_code": None}
                for s in slots
            ],
            "moved_boxes": [],
            "legs": effort_legs,
            "worst_min_margin_kg": effort_ev["min_margin_kg"] if effort_ev else None,
            "diagnostics": {
                "best_effort_assignment": (
                    _assignment_view(vehicle, slots, boxes, best_effort["assign"])[0]
                    if best_effort
                    else []
                ),
                "violations": violations,
            },
        }

    assign = best_feasible["assign"]
    ev = best_feasible["eval"]
    assignments, slot_layout, moved_boxes = _assignment_view(vehicle, slots, boxes, assign)
    worst = ev["min_margin_kg"]

    if objective == "min_moves":
        head = f"找到可行配载：{feasible_count}/{total_assignments} 种分配满足各段约束，最少需挪动 {ev['moved_count']} 箱"
        if moved_boxes:
            head += "（" + "、".join(f"{mb['box_code']} {mb['from_slot_no']}→{mb['to_slot_no']}号位" for mb in moved_boxes) + "）"
        head += f"；该挪箱数下全程最小轴荷余量 {worst:g}kg。"
    else:
        head = (
            f"找到余量最优配载：{feasible_count}/{total_assignments} 种分配可行，"
            f"全程最小轴荷余量提升到 {worst:g}kg（该方案需挪动 {ev['moved_count']} 箱）。"
        )

    return {
        **base,
        "feasible": True,
        "message": head,
        "reason": None,
        "selected": {
            "objective": objective,
            "moved_count": ev["moved_count"],
            "worst_min_margin_kg": _round(worst),
        },
        "assignments": assignments,
        "slot_layout": slot_layout,
        "moved_boxes": moved_boxes,
        "legs": ev["legs"],
        "worst_min_margin_kg": _round(worst),
        "diagnostics": None,
    }


def solve_request(payload: dict[str, Any]) -> dict[str, Any]:
    """从 API 请求字典构造领域对象并求解（供路由与脚本复用）。"""
    v = payload["vehicle"]
    vehicle = Vehicle(
        empty_front_kg=float(v["empty_front_axle_kg"]),
        empty_rear_kg=float(v["empty_rear_axle_kg"]),
        wheelbase_m=float(v["wheelbase_m"]),
        front_min_kg=float(v["front_axle_min_kg"]),
        front_max_kg=float(v["front_axle_max_kg"]),
        rear_min_kg=float(v["rear_axle_min_kg"]),
        rear_max_kg=float(v["rear_axle_max_kg"]),
    )
    slots = [Slot(slot_no=int(s["slot_no"]), distance_m=float(s["distance_from_front_m"])) for s in payload["slots"]]
    boxes = [
        Box(
            box_code=str(b["box_code"]),
            weight_kg=float(b["weight_kg"]),
            current_slot_no=(None if b.get("current_slot_no") is None else int(b["current_slot_no"])),
            unload_stop=int(b["unload_stop"]),
        )
        for b in payload["boxes"]
    ]
    objective = payload.get("objective", "min_moves")
    return solve(vehicle, slots, boxes, objective)
