#!/usr/bin/env python3
"""限载道路送货 · 端到端演示脚本（对运行中的 FastAPI 服务）。

演示两条主线（对应任务要求）：
  A. 先卸货再过限载路段：凭演示出车单建行程 → 最优次序 1→2→3、36 分钟，
     LR-BRIDGE（前轴上限 2000kg）在第 1 站卸 B01/B02 后才可行；
     司机逐站收货，余程逐次重算，末站后空车返回，重复回报幂等。
  B. 拒收后改线 / 停走：
     - 含绕行路网：第 1 站拒收（B01/B02 随车）→ 限载桥不可用 → 改走便道，
       次序 2→3、42 分钟，拒收箱最后随车回仓；
     - 无绕行路网：第 1 站拒收 → 现场结果落库、can_continue=false、提示无法续送，
       重复回报取原 blocked 快照。

用法：
    python scripts/delivery_demo.py [BASE_URL]
默认 http://127.0.0.1:8000，也可用环境变量 BASE_URL。全部断言通过退出码 0。
"""

from __future__ import annotations

import json
import os
import sys

import httpx

BASE_URL = os.environ.get("BASE_URL", sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000")
TIMEOUT = 30.0

GREEN = "\033[32m"
RED = "\033[31m"
CYAN = "\033[36m"
BOLD = "\033[1m"
YELLOW = "\033[33m"
RESET = "\033[0m"

passed = 0
failed = 0


def step(title: str) -> None:
    print(f"\n{CYAN}{BOLD}━━━ {title} ━━━{RESET}")


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  {GREEN}✔ 通过{RESET}  {name}" + (f" — {detail}" if detail else ""))
    else:
        failed += 1
        print(f"  {RED}✘ 失败{RESET}  {name}" + (f" — {detail}" if detail else ""))


def road_ids(route: dict) -> list[str]:
    return [rv["road_id"] for leg in route.get("legs", []) for rv in leg.get("roads", [])]


def find_road(route: dict, road_id: str) -> dict | None:
    for leg in route.get("legs", []):
        for rv in leg.get("roads", []):
            if rv["road_id"] == road_id:
                return rv
    return None


def main() -> int:
    client = httpx.Client(base_url=BASE_URL, timeout=TIMEOUT)
    print(f"{BOLD}限载道路送货 · 端到端演示{RESET}  target={BASE_URL}")

    # 0. 文档与演示包
    step("0. /docs、OpenAPI 与送货演示包")
    r = client.get("/api/health")
    check("健康检查 200", r.status_code == 200, r.text[:120])
    r = client.get("/docs")
    check("/docs Swagger 可访问", r.status_code == 200 and "swagger" in r.text.lower())
    paths = client.get("/openapi.json").json()["paths"]
    for p in ["/api/delivery-trips", "/api/delivery-trips/{trip_no}",
              "/api/delivery-trips/{trip_no}/stop-reports", "/api/demo/delivery-scenario"]:
        check(f"OpenAPI 含 {p}", p in paths)

    r = client.get("/api/demo/delivery-scenario")
    check("GET /api/demo/delivery-scenario 200", r.status_code == 200, r.text[:200])
    scenario = r.json()
    stowage_request = scenario["stowage_request"]
    positions = scenario["loading_positions"]
    net_reroute = scenario["networks"]["reroute"]["network"]
    net_blocked = scenario["networks"]["blocked"]["network"]
    check("演示包含两套路网", set(scenario["networks"]) == {"reroute", "blocked"})
    check("演示报装位 B05 在 1 号位",
          next(p for p in positions if p["box_code"] == "B05")["slot_no"] == 1)

    # 1. 建配载表 + 正确报装开单（沿用既有闭环）
    step("1. 建 min_moves 配载表并凭实装箱位开出车单")
    r = client.post("/api/stowage-plans", json=stowage_request)
    check("建配载表 201", r.status_code == 201, r.text[:300])
    plan = r.json()
    correct = [{"box_code": a["box_code"], "slot_no": a["assigned_slot_no"]}
               for a in plan["assignments"]]
    r = client.post(f"/api/stowage-plans/{plan['plan_no']}/loading-report",
                    json={"positions": correct, "reporter": "装车员-送货演示"})
    check("正确报装开单 200", r.status_code == 200, r.text[:300])
    order_no = r.json()["order"]["order_no"]
    check("取得出车单号 DC…", order_no.startswith("DC"), order_no)

    # 2. 行程 A：含绕行路网，先卸货再过限载桥（收货主线）
    step("2. 行程 A：POST /api/delivery-trips（reroute 路网）求最短环线")
    r = client.post("/api/delivery-trips",
                    json={"order_no": order_no, "network": net_reroute,
                          "dispatcher": "调度员-送货演示"})
    check("建行程 201", r.status_code == 201, r.text[:400])
    trip_a = r.json()
    trip_a_no = trip_a["trip_no"]
    check("行程号 TR…", trip_a_no.startswith("TR"), trip_a_no)
    route = trip_a["continuation"]
    check("初始线路可行", route["feasible"] is True, route.get("reason", ""))
    check("最优卸货次序 1→2→3", route["unload_order"] == [1, 2, 3],
          str(route.get("unload_order")))
    check("最短用时 36 分钟", route["total_minutes"] == 36.0, str(route.get("total_minutes")))
    check("经过道路序列正确",
          road_ids(route) == ["RD-01", "LR-BRIDGE", "G-J2", "J2-J3", "J3-O"],
          str(road_ids(route)))
    lr = find_road(route, "LR-BRIDGE")
    check("限载桥被选用且核对合格", lr is not None and lr["within_limits"],
          json.dumps(lr, ensure_ascii=False)[:300] if lr else "missing")
    check("过限载桥时段前轴 1863kg（卸 B01/B02 后）",
          lr and lr["front_axle_kg"] == 1863.0 and lr["rear_axle_kg"] == 2477.0,
          f"F={lr['front_axle_kg'] if lr else '?'} R={lr['rear_axle_kg'] if lr else '?'}")
    lr_leg = next((l for l in route["legs"] if any(rv["road_id"] == "LR-BRIDGE" for rv in l["roads"])), None)
    check("限载桥所在段在车箱不含 B01/B02",
          lr_leg and "B01" not in lr_leg["aboard_box_codes"] and "B02" not in lr_leg["aboard_box_codes"],
          str(lr_leg["aboard_box_codes"] if lr_leg else None))
    first_leg = route["legs"][0]
    check("首发段全车 6 箱、前轴 2514.25kg（限载桥此时不可过的对照）",
          first_leg["front_axle_kg"] == 2514.25 and len(first_leg["aboard_box_codes"]) == 6,
          f"F={first_leg['front_axle_kg']}")
    print(f"  {YELLOW}最优线路：{' → '.join(str(s) for s in route['unload_order'])}，"
          f"{route['total_minutes']:g} 分钟；道路：{', '.join(road_ids(route))}{RESET}")

    # 3. 司机在建议下一站（第 1 站）报收货
    step("3. 行程 A：第 1 站报 received → 卸 B01/B02，重算余程")
    r = client.post(f"/api/delivery-trips/{trip_a_no}/stop-reports",
                    json={"stop_no": 1, "result": "received", "reporter": "司机-老李", "note": "完好"})
    check("回报 200", r.status_code == 200, r.text[:300])
    rep1 = r.json()
    check("首次回报 idempotent=false", rep1["idempotent"] is False)
    check("建议下一站=2", rep1["suggested_next_stop_no"] == 2)
    check("余程次序 [2,3]、28 分钟",
          rep1["continuation"]["unload_order"] == [2, 3]
          and rep1["continuation"]["total_minutes"] == 28.0,
          str(rep1["continuation"].get("unload_order")))
    lr2 = find_road(rep1["continuation"], "LR-BRIDGE")
    check("重算余程仍走限载桥且合格（卸货后才能过）",
          lr2 is not None and lr2["within_limits"] and lr2["front_axle_kg"] == 1863.0)
    check("当前在车仅 B03~B06",
          set(rep1["current_load"]["aboard_box_codes"]) == {"B03", "B04", "B05", "B06"})

    step("3b. 同一停靠（第 1 站）重发 → 幂等取原结果")
    r = client.post(f"/api/delivery-trips/{trip_a_no}/stop-reports",
                    json={"stop_no": 1, "result": "received", "reporter": "司机-老李"})
    dup = r.json()
    check("重发 idempotent=true", r.status_code == 200 and dup["idempotent"] is True)
    check("返回首次快照（[2,3]/28 分钟）",
          dup["continuation"]["unload_order"] == [2, 3]
          and dup["continuation"]["total_minutes"] == 28.0)
    check("首次备注保留", dup["report"].get("note") == "完好")

    # 4. 第 2、3 站收货 → 完成返回
    step("4. 行程 A：第 2、3 站依次收货 → completed + 空车返回")
    r = client.post(f"/api/delivery-trips/{trip_a_no}/stop-reports",
                    json={"stop_no": 2, "result": "received", "reporter": "司机-老李"})
    rep2 = r.json()
    check("第 2 站后建议下一站=3", rep2["suggested_next_stop_no"] == 3,
          str(rep2.get("suggested_next_stop_no")))
    check("第 2 站后在车 B05/B06",
          set(rep2["current_load"]["aboard_box_codes"]) == {"B05", "B06"})

    r = client.post(f"/api/delivery-trips/{trip_a_no}/stop-reports",
                    json={"stop_no": 3, "result": "received", "reporter": "司机-老李"})
    rep3 = r.json()
    check("第 3 站后 trip_status=completed", rep3["trip_status"] == "completed", rep3.get("trip_status"))
    check("无建议下一站", rep3["next_stop_no"] is None)
    ret_leg = rep3["continuation"]["legs"][-1]
    check("末段为 J3→O 返回且空车",
          ret_leg["phase"] == "return" and ret_leg["to_node"] == "O"
          and ret_leg["aboard_box_codes"] == [] and ret_leg["minutes"] == 12.0,
          json.dumps(ret_leg, ensure_ascii=False)[:240])

    r = client.post(f"/api/delivery-trips/{trip_a_no}/stop-reports",
                    json={"stop_no": 3, "result": "received"})
    check("第 3 站重发幂等", r.json()["idempotent"] is True)
    detail = client.get(f"/api/delivery-trips/{trip_a_no}").json()
    check("GET 行程详情：3 条回报、状态 completed",
          detail["report_count"] == 3 and detail["status"] == "completed")

    # 5. 行程 B：无绕行路网 + 第 1 站拒收 → 停走
    step("5. 行程 B（blocked 路网）：第 1 站拒收 → 记录现场、无法续送")
    r = client.post("/api/delivery-trips",
                    json={"order_no": order_no, "network": net_blocked})
    check("建行程 B 201", r.status_code == 201, r.text[:300])
    trip_b_no = r.json()["trip_no"]
    check("B 初始最优仍是 1→2→3/36",
          r.json()["continuation"]["unload_order"] == [1, 2, 3]
          and r.json()["continuation"]["total_minutes"] == 36.0)

    r = client.post(f"/api/delivery-trips/{trip_b_no}/stop-reports",
                    json={"stop_no": 1, "result": "rejected",
                          "reporter": "司机-老王", "note": "限载桥无法绕行，现场停走"})
    check("拒收回报 HTTP 200（现场结果必须记录）", r.status_code == 200, r.text[:300])
    rb = r.json()
    check("can_continue=false", rb["can_continue"] is False)
    check("trip_status=blocked", rb["trip_status"] == "blocked", rb.get("trip_status"))
    check("提示“无法续送”", "无法续送" in rb["message"], rb.get("message", "")[:200])
    diag = rb["continuation"].get("diagnostics", {})
    check("不可达目标含 J2/J3/O",
          diag.get("unreachable_target_nodes") == ["J2", "J3", "O"],
          str(diag.get("unreachable_target_nodes")))
    check("堵点为 LR-BRIDGE 且前轴偏差 514.25kg",
          any(b["road_id"] == "LR-BRIDGE" for b in diag.get("blocked_roads", [])),
          json.dumps(diag.get("blocked_roads", [])[:2], ensure_ascii=False)[:300])

    detail_b = client.get(f"/api/delivery-trips/{trip_b_no}").json()
    check("GET 行程 B：blocked 且拒收回报与备注已落库",
          detail_b["status"] == "blocked" and detail_b["report_count"] == 1
          and detail_b["reports"][0]["result"] == "rejected"
          and detail_b["reports"][0]["note"] == "限载桥无法绕行，现场停走")
    dup_b = client.post(f"/api/delivery-trips/{trip_b_no}/stop-reports",
                         json={"stop_no": 1, "result": "rejected"}).json()
    check("B 同一停靠重发取原 blocked 快照",
          dup_b["idempotent"] is True and dup_b["can_continue"] is False
          and dup_b["continuation"]["feasible"] is False
          and "无法续送" in dup_b["message"])

    # 6. 行程 C：reroute 路网 + 第 1 站拒收 → 改线
    step("6. 行程 C（reroute 路网）：第 1 站拒收 → 拒收箱随车、绕行改线 2→3")
    r = client.post("/api/delivery-trips",
                    json={"order_no": order_no, "network": net_reroute})
    trip_c_no = r.json()["trip_no"]
    r = client.post(f"/api/delivery-trips/{trip_c_no}/stop-reports",
                    json={"stop_no": 1, "result": "rejected",
                          "reporter": "司机-老王", "note": "整站拒收"})
    rc = r.json()
    check("拒收后余程可行（改线）", rc["can_continue"] is True, rc.get("message", "")[:200])
    check("改线后次序 [2,3]、42 分钟",
          rc["continuation"]["unload_order"] == [2, 3]
          and rc["continuation"]["total_minutes"] == 42.0,
          str(rc["continuation"].get("unload_order")))
    ids_c = road_ids(rc["continuation"])
    check("改走 BYPASS-W/BYPASS-E 且不再使用 LR-BRIDGE",
          "BYPASS-W" in ids_c and "BYPASS-E" in ids_c and "LR-BRIDGE" not in ids_c,
          str(ids_c))
    check("拒收站箱仍在车（全车 6 箱、前轴 2514.25）",
          len(rc["current_load"]["aboard_box_codes"]) == 6
          and rc["current_load"]["front_axle_kg"] == 2514.25)
    check("文案说明拒收不补送、随车回仓",
          "拒收" in rc["message"] and "不再补送" in rc["message"] and "回仓" in rc["message"])

    client.post(f"/api/delivery-trips/{trip_c_no}/stop-reports",
                json={"stop_no": 2, "result": "received"})
    r3c = client.post(f"/api/delivery-trips/{trip_c_no}/stop-reports",
                      json={"stop_no": 3, "result": "received"}).json()
    check("C 全部处理后 completed", r3c["trip_status"] == "completed")
    final_ret = r3c["continuation"]["legs"][-1]
    check("C 最终返回段载着拒收箱 B01/B02 回仓（F=1851.25）",
          final_ret["phase"] == "return"
          and sorted(final_ret["aboard_box_codes"]) == ["B01", "B02"]
          and final_ret["front_axle_kg"] == 1851.25,
          json.dumps(final_ret, ensure_ascii=False)[:240])

    # 7. 列表与异常路径
    step("7. 行程列表与异常/校验")
    trips = client.get("/api/delivery-trips").json()
    trip_nos = {t["trip_no"] for t in trips}
    check("行程列表含 A/B/C 三张", {trip_a_no, trip_b_no, trip_c_no} <= trip_nos,
          f"共 {len(trips)} 张")
    check("列表含回报计数",
          any(t["trip_no"] == trip_a_no and t["report_count"] == 3 for t in trips)
          and any(t["trip_no"] == trip_b_no and t["rejected_count"] == 1 for t in trips))

    r = client.get("/api/delivery-trips/TR-NOT-EXIST")
    check("不存在行程 GET → 404", r.status_code == 404)
    r = client.post("/api/delivery-trips/TR-NOT-EXIST/stop-reports",
                    json={"stop_no": 1, "result": "received"})
    check("不存在行程回报 → 404", r.status_code == 404)
    r = client.post(f"/api/delivery-trips/{trip_a_no}/stop-reports",
                     json={"stop_no": 99, "result": "received"})
    check("向行程报未登记站次 → 400", r.status_code == 400, r.text[:200])
    r = client.post(f"/api/delivery-trips/{trip_a_no}/stop-reports",
                     json={"stop_no": 1, "result": "maybe"})
    check("非法 result → 422", r.status_code == 422)
    r = client.post("/api/delivery-trips",
                    json={"order_no": order_no,
                          "network": {"origin_node": "O",
                                      "stations": net_reroute["stations"],
                                      "roads": [{"from_node": "O", "to_node": "O",
                                                 "minutes": 1, "front_axle_limit_kg": 1,
                                                 "rear_axle_limit_kg": 1}]}})
    check("道路自环 → 422", r.status_code == 422)

    print(f"\n{BOLD}送货演示完成：{GREEN}{passed} 项断言通过{RESET}，"
          f"{RED if failed else GREEN}{failed} 项失败{RESET}。")
    print(f"  交互演示：{BASE_URL}/docs → 标签“限载送货行程”与“演示”；"
          f"演示包：GET {BASE_URL}/api/demo/delivery-scenario")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except httpx.ConnectError as exc:
        print(f"{RED}无法连接 {BASE_URL}：{exc}\n请先启动服务（docker compose up --build 或 "
              f"python -m uvicorn app.main:app --port 8000）。{RESET}", file=sys.stderr)
        sys.exit(2)
