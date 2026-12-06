"""限载道路送货路径求解器（纯计算，不依赖数据库 / FastAPI）。

业务模型
--------
调度员凭已开出的出车单创建“送货行程”：

* 车辆与箱位几何（空车前后轴荷、轴距、各箱位距前轴距离）取自配载表请求；
* 每箱**实装箱位**取出车单 ``actual_loading_json``（报装时已与配载表分配逐箱核对），
  箱重取配载表录入重量；
* 每个卸货站次（``unload_stop``）映射到一个路口节点，道路为**有向边**，
  每条道路标注行驶分钟与前/后轴荷**上限**；
* 送货顺序可任意调整；两点之间的最短路径允许路过其它卸货站路口而不卸箱。

轴荷核算沿用配载求解器的力矩模型：箱重 ``w`` 位于距前轴 ``d`` 的箱位，
对前/后轴的附加轴荷分别为 ``w*(L-d)/L``、``w*d/L``。
某条道路是否可走，取决于通过该路当时的在车箱集合（已收货站的箱已卸；
拒收站的箱不补送、随车回仓，始终计入）。

精确求解
--------
两次卸货事件之间在车箱集合不变，因此对每个“已卸站集合 mask”预先在
**只保留满足该载重状态限值的有向边**的图上做全源 Dijkstra（按分钟，
同分钟取少跳/低道路号，结果确定）。顶层用 Held-Karp 子集 DP 枚举卸货次序
（卸货站 ≤ 箱数 ≤ 8，``2^K·K^2``），得到从当前路口出发、遍历全部待送站、
最后返回始发路口的最短用时线路，并回溯出每段实际经过的道路。
另外枚举全部 ``K!`` 个站序给出候选排序与可行站序数，供 API 回包展示。
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass
from itertools import permutations
from typing import Any, Iterable, Sequence

TOL_KG = 1e-6  # 轴荷浮点容差（kg）
TOL_MIN = 1e-9  # 分钟浮点容差


def r2(value: float, ndigits: int = 2) -> float:
    """四舍五入到 0.01，避免 JSON 浮点长尾。"""
    return round(float(value) + 0.0, ndigits)


# ---------------------------------------------------------------- 领域对象

@dataclass(frozen=True)
class Road:
    road_no: int          # 提交列表中的 1 起序号（稳定内部标识）
    road_id: str          # 调度员填写的 road_id，缺省为 R{road_no}
    frm: str
    to: str
    minutes: float
    front_limit: float
    rear_limit: float
    name: str | None = None


@dataclass(frozen=True)
class CargoBox:
    code: str
    weight_kg: float
    slot_no: int
    distance_m: float
    stop_no: int
    front_contrib: float
    rear_contrib: float


class CargoModel:
    """由配载表车辆/箱位/箱重 + 出车单实装箱位构造的在车轴荷模型。"""

    def __init__(
        self,
        vehicle: dict[str, Any],
        slots: Sequence[dict[str, Any]],
        boxes: Sequence[dict[str, Any]],
        actual_slot: dict[str, int],
    ) -> None:
        self.empty_front = float(vehicle["empty_front_axle_kg"])
        self.empty_rear = float(vehicle["empty_rear_axle_kg"])
        wheelbase = float(vehicle["wheelbase_m"])
        slot_distance = {int(s["slot_no"]): float(s["distance_from_front_m"]) for s in slots}

        self.boxes: dict[str, CargoBox] = {}
        for b in boxes:
            code = str(b["box_code"])
            if code not in actual_slot:
                raise ValueError(f"出车单实装箱位缺少箱 {code} 的位置")
            slot_no = int(actual_slot[code])
            if slot_no not in slot_distance:
                raise ValueError(f"箱 {code} 的实装箱位 {slot_no} 不在配载表箱位中")
            distance = slot_distance[slot_no]
            weight = float(b["weight_kg"])
            self.boxes[code] = CargoBox(
                code=code,
                weight_kg=weight,
                slot_no=slot_no,
                distance_m=distance,
                stop_no=int(b["unload_stop"]),
                front_contrib=weight * (wheelbase - distance) / wheelbase,
                rear_contrib=weight * distance / wheelbase,
            )

    def axle_loads(self, aboard_codes: Iterable[str]) -> tuple[float, float]:
        front = self.empty_front
        rear = self.empty_rear
        for code in aboard_codes:
            box = self.boxes[code]
            front += box.front_contrib
            rear += box.rear_contrib
        return front, rear

    def check_road(self, road: Road, front: float, rear: float) -> dict[str, Any]:
        """按给定在车轴荷核对一条道路的前/后轴上限。"""
        violations: list[dict[str, Any]] = []
        if front > road.front_limit + TOL_KG:
            violations.append(
                {
                    "axle": "front",
                    "axle_name": "前轴",
                    "load_kg": r2(front),
                    "limit_kg": r2(road.front_limit),
                    "kind": "above_road_limit",
                    "deviation_kg": r2(front - road.front_limit),
                }
            )
        if rear > road.rear_limit + TOL_KG:
            violations.append(
                {
                    "axle": "rear",
                    "axle_name": "后轴",
                    "load_kg": r2(rear),
                    "limit_kg": r2(road.rear_limit),
                    "kind": "above_road_limit",
                    "deviation_kg": r2(rear - road.rear_limit),
                }
            )
        return {
            "within_limits": not violations,
            "front_axle_kg": r2(front),
            "rear_axle_kg": r2(rear),
            "front_limit_kg": r2(road.front_limit),
            "rear_limit_kg": r2(road.rear_limit),
            "front_margin_kg": r2(road.front_limit - front),
            "rear_margin_kg": r2(road.rear_limit - rear),
            "violations": violations,
        }


# ---------------------------------------------------------------- 最短路

@dataclass
class PathTable:
    """某一载重状态下的全源最短路表（含回溯父节点/父边）。"""

    node_index: dict[str, int]
    dist: list[list[float]]
    parent_node: list[list[int]]
    parent_edge: list[list[int]]

    def chain(self, source: str, target: str) -> tuple[list[int], list[int]] | None:
        """返回 (节点下标链 源→目标, 道路序号链 按行驶顺序)；不可达返回 None。"""
        s = self.node_index[source]
        t = self.node_index[target]
        if math.isinf(self.dist[s][t]):
            return None
        node_chain_rev = [t]
        edge_chain_rev: list[int] = []
        cur = t
        guard = 0
        while cur != s:
            guard += 1
            if guard > len(self.node_index) + 2:  # 防御性：父链不应成环
                return None
            edge_no = self.parent_edge[s][cur]
            prev = self.parent_node[s][cur]
            if edge_no < 0 or prev < 0:
                return None
            edge_chain_rev.append(edge_no)
            node_chain_rev.append(prev)
            cur = prev
        node_chain = list(reversed(node_chain_rev))
        edge_chain = list(reversed(edge_chain_rev))
        return node_chain, edge_chain


def all_pairs_shortest(
    node_index: dict[str, int],
    roads: Sequence[Road],
    adjacency: Sequence[Sequence[tuple[int, int]]],
    feasible_edges: set[int],
) -> PathTable:
    node_count = len(node_index)
    inf = math.inf
    dist = [[inf] * node_count for _ in range(node_count)]
    parent_node = [[-1] * node_count for _ in range(node_count)]
    parent_edge = [[-1] * node_count for _ in range(node_count)]

    for source in range(node_count):
        d = [inf] * node_count
        hops = [0] * node_count
        d[source] = 0.0
        heap: list[tuple[float, int, int]] = [(0.0, 0, source)]
        while heap:
            cur_dist, cur_hops, u = heapq.heappop(heap)
            if cur_dist > d[u] + TOL_MIN:
                continue
            for v, edge_no in adjacency[u]:
                if edge_no not in feasible_edges:
                    continue
                nd = cur_dist + roads[edge_no].minutes
                nh = cur_hops + 1
                better = nd < d[v] - TOL_MIN or (
                    abs(nd - d[v]) <= TOL_MIN and nh < hops[v]
                )
                if better:
                    d[v] = nd
                    hops[v] = nh
                    parent_node[source][v] = u
                    parent_edge[source][v] = edge_no
                    heapq.heappush(heap, (nd, nh, v))
        dist[source] = d
    return PathTable(
        node_index=node_index,
        dist=dist,
        parent_node=parent_node,
        parent_edge=parent_edge,
    )


# ---------------------------------------------------------------- 主规划

def _road_view(road: Road, check: dict[str, Any], minutes: float) -> dict[str, Any]:
    return {
        "road_no": road.road_no,
        "road_id": road.road_id,
        "name": road.name,
        "from_node": road.frm,
        "to_node": road.to,
        "minutes": r2(minutes),
        "front_axle_limit_kg": r2(road.front_limit),
        "rear_axle_limit_kg": r2(road.rear_limit),
        "front_axle_kg": check["front_axle_kg"],
        "rear_axle_kg": check["rear_axle_kg"],
        "front_margin_kg": check["front_margin_kg"],
        "rear_margin_kg": check["rear_margin_kg"],
        "within_limits": check["within_limits"],
        "violations": check["violations"],
    }


def plan_delivery(
    *,
    network: dict[str, Any],
    model: CargoModel,
    start_node: str,
    home_node: str,
    pending_stops: Sequence[int],
    fixed_aboard: Iterable[str] = (),
    candidate_top_n: int = 5,
) -> dict[str, Any]:
    """求最短用时送货环线。

    参数
    ----
    network: 规范化路网 ``{origin_node, stations:[{stop_no,node_id,name}],
             roads:[{road_no,road_id,from_node,to_node,minutes,
             front_axle_limit_kg,rear_axle_limit_kg,name}]}``
    start_node: 当前车辆所在路口（建行程时=始发路口；司机报完某站后=该站路口）。
    home_node: 最终必须返回的始发路口。
    pending_stops: 尚未处理、需要安排卸货的站次（已收货/已拒收的站不在其中）。
    fixed_aboard: 无论后续如何都随车的箱号（拒收站的箱）。
    """
    roads = []
    for index, r in enumerate(network["roads"], start=1):
        road_no = int(r.get("road_no") or index)
        roads.append(
            Road(
                road_no=road_no,
                road_id=str(r.get("road_id") or f"R{road_no}"),
                frm=str(r["from_node"]),
                to=str(r["to_node"]),
                minutes=float(r["minutes"]),
                front_limit=float(r["front_axle_limit_kg"]),
                rear_limit=float(r["rear_axle_limit_kg"]),
                name=r.get("name"),
            )
        )
    station_node = {int(s["stop_no"]): str(s["node_id"]) for s in network["stations"]}
    station_name = {int(s["stop_no"]): s.get("name") for s in network["stations"]}

    pending = [int(s) for s in pending_stops]
    fixed_codes = tuple(sorted({str(c) for c in fixed_aboard}))

    node_names = {start_node, home_node}
    node_names.update(station_node.values())
    for rd in roads:
        node_names.add(rd.frm)
        node_names.add(rd.to)
    nodes = sorted(node_names)
    node_index = {n: i for i, n in enumerate(nodes)}
    n_nodes = len(nodes)

    # 邻接表的边标识统一使用 roads 列表的 0 基下标（对外回包再用 Road.road_no）
    adjacency: list[list[tuple[int, int]]] = [[] for _ in range(n_nodes)]
    for edge_idx, rd in enumerate(roads):  # roads 按提交顺序，邻接自然有序
        adjacency[node_index[rd.frm]].append((node_index[rd.to], edge_idx))

    boxes_by_stop: dict[int, list[str]] = {
        stop: [code for code, box in model.boxes.items() if box.stop_no == stop]
        for stop in pending
    }

    k = len(pending)
    full_mask = (1 << k) - 1

    # 每个“已卸集合 mask”对应一种在车状态，预计算可行边最短路表与载重核对。
    tables: list[PathTable] = []
    aboard_by_mask: list[list[str]] = []
    load_by_mask: list[tuple[float, float]] = []
    blocked_records: list[dict[str, Any]] = []

    for mask in range(1 << k):
        aboard = list(fixed_codes)
        for j, stop in enumerate(pending):
            if not (mask & (1 << j)):
                aboard.extend(boxes_by_stop.get(stop, []))
        front, rear = model.axle_loads(aboard)
        aboard_sorted = sorted(aboard)
        aboard_by_mask.append(aboard_sorted)
        load_by_mask.append((front, rear))

        feasible_edges: set[int] = set()
        for edge_idx, rd in enumerate(roads):
            check = model.check_road(rd, front, rear)
            if check["within_limits"]:
                feasible_edges.add(edge_idx)
            else:
                blocked_records.append(
                    {
                        "mask": mask,
                        "aboard_box_codes": aboard_sorted,
                        "front_axle_kg": r2(front),
                        "rear_axle_kg": r2(rear),
                        "road_no": rd.road_no,
                        "road_id": rd.road_id,
                        "road_name": rd.name,
                        "from_node": rd.frm,
                        "to_node": rd.to,
                        "minutes": r2(rd.minutes),
                        **{
                            key: check[key]
                            for key in ("front_limit_kg", "rear_limit_kg", "violations")
                        },
                    }
                )
        tables.append(
            all_pairs_shortest(node_index, roads, adjacency, feasible_edges)
        )

    def build_leg(
        leg_no: int,
        phase: str,
        mask: int,
        source: str,
        target: str,
        arrives_stop: int | None = None,
    ) -> dict[str, Any] | None:
        """按指定载重状态的最短路回溯构造一个行车段视图。"""
        chain = tables[mask].chain(source, target)
        if chain is None:
            return None
        node_idxs, edge_nos = chain
        front, rear = load_by_mask[mask]
        road_views: list[dict[str, Any]] = []
        total_minutes = 0.0
        for edge_idx in edge_nos:
            rd = roads[edge_idx]
            check = model.check_road(rd, front, rear)
            total_minutes += rd.minutes
            road_views.append(_road_view(rd, check, rd.minutes))
        return {
            "leg_no": leg_no,
            "phase": phase,  # to_stop | return
            "arrives_stop_no": arrives_stop,
            "from_node": source,
            "to_node": target,
            "path_nodes": [nodes[i] for i in node_idxs],
            "road_count": len(road_views),
            "roads": road_views,
            "minutes": r2(total_minutes),
            "aboard_box_codes": aboard_by_mask[mask],
            "front_axle_kg": r2(front),
            "rear_axle_kg": r2(rear),
            "within_limits": all(rv["within_limits"] for rv in road_views),
        }

    summary = {
        "node_count": n_nodes,
        "road_count": len(roads),
        "station_count": k,
        "permutation_count": math.factorial(k) if k else 1,
    }

    # ---------------- K=0：没有待送站，只剩返回始发路口 ----------------
    if k == 0:
        leg = build_leg(1, "return", 0, start_node, home_node, None)
        if leg is None:
            return _infeasible_result(
                start_node=start_node,
                home_node=home_node,
                pending=pending,
                station_node=station_node,
                nodes=nodes,
                tables=tables,
                blocked_records=blocked_records,
                load_by_mask=load_by_mask,
                aboard_by_mask=aboard_by_mask,
                summary=summary,
                reason_hint="当前没有待卸货站，但车辆无法从当前路口返回始发路口",
            )
        route = _assemble_route(
            legs=[leg],
            order=[],
            stop_visits=[],
            total_minutes=leg["minutes"],
            candidates=[],
            feasible_order_count=1,
            summary=summary,
            model=model,
        )
        route["message"] = (
            f"无待送站点；按在车 {len(leg['aboard_box_codes'])} 箱核算，"
            f"返回 {home_node} 最短用时 {leg['minutes']:g} 分钟。"
        )
        return route

    # ---------------- Held-Karp 子集 DP ----------------
    inf = math.inf
    dp: list[list[float]] = [[inf] * k for _ in range(1 << k)]
    prev_task: list[list[int]] = [[-1] * k for _ in range(1 << k)]
    arrival_leg: dict[tuple[int, int], dict[str, Any]] = {}

    start_idx = node_index[start_node]
    for i, stop in enumerate(pending):
        node = station_node[stop]
        cost = tables[0].dist[start_idx][node_index[node]]
        if math.isinf(cost):
            continue
        mask = 1 << i
        dp[mask][i] = cost
        leg = build_leg(1, "to_stop", 0, start_node, node, arrives_stop=stop)
        if leg is not None:
            arrival_leg[(mask, i)] = leg

    for mask in range(1 << k):
        for i in range(k):
            if not (mask & (1 << i)) or math.isinf(dp[mask][i]):
                continue
            from_node = station_node[pending[i]]
            for j in range(k):
                if mask & (1 << j):
                    continue
                to_node = station_node[pending[j]]
                leg_cost = tables[mask].dist[node_index[from_node]][node_index[to_node]]
                if math.isinf(leg_cost):
                    continue
                new_mask = mask | (1 << j)
                candidate = dp[mask][i] + leg_cost
                if candidate < dp[new_mask][j] - TOL_MIN:
                    dp[new_mask][j] = candidate
                    prev_task[new_mask][j] = i
                    leg = build_leg(
                        0, "to_stop", mask, from_node, to_node, arrives_stop=pending[j]
                    )
                    if leg is not None:
                        arrival_leg[(new_mask, j)] = leg

    # 收尾：全部卸完后空/残余载重返回始发路口
    best_total = inf
    best_last = -1
    return_leg_by_last: dict[int, dict[str, Any]] = {}
    for i, stop in enumerate(pending):
        if math.isinf(dp[full_mask][i]):
            continue
        last_node = station_node[stop]
        ret_cost = tables[full_mask].dist[node_index[last_node]][node_index[home_node]]
        if math.isinf(ret_cost):
            continue
        total = dp[full_mask][i] + ret_cost
        if total < best_total - TOL_MIN:
            best_total = total
            best_last = i
            leg = build_leg(
                0, "return", full_mask, last_node, home_node, arrives_stop=None
            )
            if leg is not None:
                return_leg_by_last[i] = leg

    # ---------------- 枚举全部站序给出候选 ----------------
    candidates: list[dict[str, Any]] = []
    feasible_order_count = 0
    for perm in permutations(range(k)):
        total = tables[0].dist[start_idx][node_index[station_node[pending[perm[0]]]]]
        if math.isinf(total):
            continue
        mask = 0
        for pos in range(1, k):
            prev_i = perm[pos - 1]
            cur_i = perm[pos]
            mask |= 1 << prev_i
            seg = tables[mask].dist[
                node_index[station_node[pending[prev_i]]]
            ][node_index[station_node[pending[cur_i]]]]
            if math.isinf(seg):
                total = inf
                break
            total += seg
        if math.isinf(total):
            continue
        total += tables[full_mask].dist[
            node_index[station_node[pending[perm[-1]]]]
        ][node_index[home_node]]
        if math.isinf(total):
            continue
        feasible_order_count += 1
        candidates.append(
            {
                "unload_order": [pending[idx] for idx in perm],
                "total_minutes": r2(total),
                "feasible": True,
            }
        )
    candidates.sort(key=lambda c: (c["total_minutes"], tuple(c["unload_order"])))
    top_candidates = candidates[:candidate_top_n]

    if best_last < 0 or not return_leg_by_last:
        return _infeasible_result(
            start_node=start_node,
            home_node=home_node,
            pending=pending,
            station_node=station_node,
            nodes=nodes,
            tables=tables,
            blocked_records=blocked_records,
            load_by_mask=load_by_mask,
            aboard_by_mask=aboard_by_mask,
            summary={**summary, "feasible_order_count": feasible_order_count},
            reason_hint="枚举了全部卸货次序与有向道路，仍不存在满足各段道路轴荷上限的完整环线",
            candidates=top_candidates,
        )

    # ---------------- 回溯最优线路 ----------------
    order_indices_rev: list[int] = []
    legs_rev: list[dict[str, Any]] = []
    cur_mask = full_mask
    cur_i = best_last
    while cur_i >= 0:
        order_indices_rev.append(cur_i)
        leg = arrival_leg.get((cur_mask, cur_i))
        if leg is None:  # 理论上不会发生
            return _infeasible_result(
                start_node=start_node, home_node=home_node, pending=pending,
                station_node=station_node, nodes=nodes, tables=tables,
                blocked_records=blocked_records, load_by_mask=load_by_mask,
                aboard_by_mask=aboard_by_mask, summary=summary,
                reason_hint="最优线路回溯失败（内部错误）",
            )
        legs_rev.append(leg)
        prev_i = prev_task[cur_mask][cur_i]
        if prev_i < 0:
            break
        cur_mask ^= 1 << cur_i
        cur_i = prev_i

    order_indices = list(reversed(order_indices_rev))
    arrival_legs = list(reversed(legs_rev))
    unload_order = [pending[i] for i in order_indices]

    return_leg = return_leg_by_last[best_last]
    all_legs: list[dict[str, Any]] = []
    for no, leg in enumerate(arrival_legs, start=1):
        leg["leg_no"] = no
        all_legs.append(leg)
    return_leg["leg_no"] = len(arrival_legs) + 1
    all_legs.append(return_leg)

    stop_visits = [
        {
            "order": pos + 1,
            "stop_no": stop,
            "node_id": station_node[stop],
            "node_name": station_name.get(stop),
            "arrival_leg_no": pos + 1,
            "unload_box_codes": boxes_by_stop.get(stop, []),
            "unload_box_count": len(boxes_by_stop.get(stop, [])),
        }
        for pos, stop in enumerate(unload_order)
    ]

    total_minutes = r2(sum(leg["minutes"] for leg in all_legs))
    route = _assemble_route(
        legs=all_legs,
        order=unload_order,
        stop_visits=stop_visits,
        total_minutes=total_minutes,
        candidates=top_candidates,
        feasible_order_count=feasible_order_count,
        summary=summary,
        model=model,
    )
    route["message"] = (
        f"最短用时线路：卸货次序 {'→'.join(f'第{s}站' for s in unload_order)}，"
        f"全程 {total_minutes:g} 分钟，经过 {sum(l['road_count'] for l in all_legs)} 个有向路段，"
        "各段在车轴荷均满足道路上限。"
    )
    return route


def _assemble_route(
    *,
    legs: list[dict[str, Any]],
    order: list[int],
    stop_visits: list[dict[str, Any]],
    total_minutes: float,
    candidates: list[dict[str, Any]],
    feasible_order_count: int,
    summary: dict[str, Any],
    model: CargoModel,
) -> dict[str, Any]:
    road_sequence = [
        {
            "leg_no": leg["leg_no"],
            "phase": leg["phase"],
            **{k: rv[k] for k in (
                "road_no", "road_id", "name", "from_node", "to_node", "minutes",
                "front_axle_limit_kg", "rear_axle_limit_kg",
                "front_axle_kg", "rear_axle_kg", "within_limits",
            )},
        }
        for leg in legs for rv in leg["roads"]
    ]
    return {
        "feasible": True,
        "total_minutes": total_minutes,
        "unload_order": order,
        "stop_visits": stop_visits,
        "legs": legs,
        "road_sequence": road_sequence,
        "order_candidates": candidates,
        "summary": {**summary, "feasible_order_count": feasible_order_count},
        "model": {
            "empty_front_axle_kg": r2(model.empty_front),
            "empty_rear_axle_kg": r2(model.empty_rear),
            "box_count": len(model.boxes),
        },
    }


def _infeasible_result(
    *,
    start_node: str,
    home_node: str,
    pending: Sequence[int],
    station_node: dict[int, str],
    nodes: Sequence[str],
    tables: Sequence[PathTable],
    blocked_records: Sequence[dict[str, Any]],
    load_by_mask: Sequence[tuple[float, float]],
    aboard_by_mask: Sequence[list[str]],
    summary: dict[str, Any],
    reason_hint: str,
    candidates: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """构造不可行回包与中文诊断（仍由调用方落库/记录现场结果）。"""
    initial = tables[0]
    start_idx = initial.node_index[start_node]
    required_nodes = {station_node[s] for s in pending} | {home_node}
    unreachable = [
        n for n in nodes
        if n in required_nodes and math.isinf(initial.dist[start_idx][initial.node_index[n]])
    ]

    current_blocked = [b for b in blocked_records if b["mask"] == 0]
    current_blocked.sort(
        key=lambda b: max(
            (v["deviation_kg"] for v in b["violations"]), default=0.0
        ),
        reverse=True,
    )
    # 其它载重状态下的堵点（去重展示）
    seen_keys = {(b["road_no"], tuple(b["aboard_box_codes"])) for b in current_blocked}
    other_blocked: list[dict[str, Any]] = []
    for b in blocked_records:
        key = (b["road_no"], tuple(b["aboard_box_codes"]))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        other_blocked.append(b)

    diagnostics_blocked = (current_blocked + other_blocked)[:12]
    front0, rear0 = load_by_mask[0]
    parts: list[str] = [
        f"当前位于路口 {start_node}，按在车 {len(aboard_by_mask[0])} 箱核算"
        f"（前轴 {r2(front0):g}kg、后轴 {r2(rear0):g}kg）"
    ]
    if unreachable:
        parts.append("目标路口 " + "、".join(unreachable) + " 在满足道路限值的有向图中不可达")
    if current_blocked:
        b = current_blocked[0]
        v = b["violations"][0]
        parts.append(
            f"最直接堵点为道路 {b['road_id']}（{b['from_node']}→{b['to_node']}"
            f"{('，' + b['road_name']) if b.get('road_name') else ''}）："
            f"{v['axle_name']}荷 {v['load_kg']:g}kg 超过上限 {v['limit_kg']:g}kg"
            f"（偏差 {v['deviation_kg']:g}kg），该路当前不能通行"
        )
    reason = reason_hint + "；" + "；".join(parts) + "。无法给出可执行续程线路。"

    return {
        "feasible": False,
        "message": reason,
        "reason": reason,
        "total_minutes": None,
        "unload_order": [],
        "stop_visits": [],
        "legs": [],
        "road_sequence": [],
        "order_candidates": candidates or [],
        "summary": summary,
        "diagnostics": {
            "start_node": start_node,
            "home_node": home_node,
            "unreachable_target_nodes": unreachable,
            "blocked_roads": diagnostics_blocked,
            "blocked_road_count": len(blocked_records),
        },
    }
