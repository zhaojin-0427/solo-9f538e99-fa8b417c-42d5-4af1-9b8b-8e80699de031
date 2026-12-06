#!/usr/bin/env python3
"""端到端流程演示脚本：对运行中的 FastAPI 服务走完整套业务流。

用法：
    # 先启动服务（二选一）：
    docker compose up --build          # 或
    python -m uvicorn app.main:app --port 8000
    # 再运行：
    python scripts/demo_flow.py [BASE_URL]

默认 BASE_URL=http://127.0.0.1:8000 ，可用环境变量 BASE_URL 覆盖。
脚本每一步都做断言，全部通过时退出码 0。
"""

from __future__ import annotations

import json
import os
import sys
import time

import httpx

BASE_URL = os.environ.get("BASE_URL", sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000")
TIMEOUT = 30.0

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
BOLD = "\033[1m"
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


def show(obj: dict, keys: list[str] | None = None, limit: int = 1600) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    print("  " + text[:limit] + ("\n  …(已截断)" if len(text) > limit else ""))


def main() -> int:
    client = httpx.Client(base_url=BASE_URL, timeout=TIMEOUT)
    print(f"{BOLD}巡展车多站配载 · 端到端演示{RESET}  target={BASE_URL}")

    # 0. 健康检查
    step("0. 健康检查 / 文档")
    r = client.get("/api/health")
    check("GET /api/health 200", r.status_code == 200, r.text[:120])
    rdocs = client.get("/docs")
    check("GET /docs Swagger 可访问", rdocs.status_code == 200 and "swagger" in rdocs.text.lower())
    rroot = client.get("/")
    check("GET / 引导演示页可访问", rroot.status_code == 200 and "巡展车" in rroot.text)

    # 1. 取演示场景
    step("1. 拉取内置演示场景（6 箱 / 8 位 / 3 站）")
    r = client.get("/api/demo/scenario")
    check("场景接口 200", r.status_code == 200)
    scenario = r.json()
    payload = scenario["request"]
    reweigh = scenario["reweigh"]
    print(f"  场景说明：{scenario['description']}")

    # 2. 纯试算：少挪箱
    step("2. POST /api/solve  objective=min_moves（优先少挪箱）")
    r = client.post("/api/solve", json={**payload, "objective": "min_moves"})
    check("求解返回 200", r.status_code == 200, r.text[:300])
    solve_min = r.json()
    cur = solve_min.get("current_layout") or {}
    leg2_cur = next((l for l in cur.get("legs", []) if l["leg_no"] == 2), None)
    check(
        "现位布局第 2 段（第一站卸箱后）前轴越下限",
        bool(leg2_cur and any(v["axle"] == "front" and v["kind"] == "below_min" for v in leg2_cur["violations"])),
        f"第2段前轴={leg2_cur['front_axle_kg'] if leg2_cur else '?'}kg",
    )
    check("min_moves 找到可行方案", solve_min.get("feasible") is True, solve_min.get("message", ""))
    moved_min = solve_min.get("moved_boxes", [])
    check("最少只需挪 1 箱（B05 7→1）", len(moved_min) == 1 and moved_min[0]["box_code"] == "B05",
          ", ".join(f"{m['box_code']} {m['from_slot_no']}→{m['to_slot_no']}" for m in moved_min))
    for lg in solve_min.get("legs", []):
        check(f"min_moves 第{lg['leg_no']}段轴荷合格", lg["within_limits"],
              f"F={lg['front_axle_kg']} R={lg['rear_axle_kg']} 最小余量={lg['leg_min_margin_kg']}")

    # 3. 纯试算：最大余量
    step("3. POST /api/solve  objective=max_margin（最大化全程最小余量）")
    r = client.post("/api/solve", json={**payload, "objective": "max_margin"})
    solve_max = r.json()
    check("max_margin 可行", solve_max.get("feasible") is True)
    check(
        "max_margin 最小余量不低于 min_moves 方案",
        solve_max["worst_min_margin_kg"] >= solve_min["worst_min_margin_kg"] - 1e-6,
        f"max={solve_max['worst_min_margin_kg']} vs minmove={solve_min['worst_min_margin_kg']}",
    )
    print(f"  {YELLOW}少挪箱方案：挪 {len(moved_min)} 箱，最小余量 {solve_min['worst_min_margin_kg']}kg{RESET}")
    print(f"  {YELLOW}最大余量方案：挪 {len(solve_max['moved_boxes'])} 箱，最小余量 {solve_max['worst_min_margin_kg']}kg{RESET}")

    # 4. 无解场景提示
    step("4. 无解场景：单箱放在前位、前轴上限极低")
    impossible = {
        "objective": "min_moves",
        "vehicle": {"empty_front_axle_kg": 100, "empty_rear_axle_kg": 100, "wheelbase_m": 4.0,
                    "front_axle_min_kg": 50, "front_axle_max_kg": 300,
                    "rear_axle_min_kg": 50, "rear_axle_max_kg": 5000},
        "slots": [{"slot_no": 1, "distance_from_front_m": 0.0}],
        "boxes": [{"box_code": "X1", "weight_kg": 1000, "current_slot_no": 1, "unload_stop": 1}],
    }
    r = client.post("/api/solve", json=impossible)
    check("无解请求仍返回 200（业务结果）", r.status_code == 200)
    imp = r.json()
    check("feasible=false 且有中文原因", imp.get("feasible") is False and "无解" in imp.get("message", ""),
          imp.get("message", "")[:160])

    # 5. 保存配载表
    step("5. POST /api/stowage-plans 求解并落库（称重 + 配载表）")
    r = client.post("/api/stowage-plans", json={**payload, "objective": "min_moves"})
    check("建表 201", r.status_code == 201, r.text[:300])
    plan = r.json()
    plan_no = plan["plan_no"]
    check("返回表号 PL...", isinstance(plan_no, str) and plan_no.startswith("PL"))
    check("表内方案可行且含箱位/挪箱/段轴荷", plan.get("feasible") and plan.get("assignments") and plan.get("legs"))
    print(f"  配载表号：{BOLD}{plan_no}{RESET}")

    r = client.get("/api/weighings", params={"box_code": "B05"})
    check("建表已登记 B05 称重记录", r.status_code == 200 and any(w["box_code"] == "B05" for w in r.json()))

    # 6. 错报实装 → 退回
    step("6. 凭表号报实装箱位，但故意错位（B05 报 2 号、B01 报 1 号）")
    correct_positions = [{"box_code": a["box_code"], "slot_no": a["assigned_slot_no"]} for a in plan["assignments"]]
    wrong = [dict(p) for p in correct_positions]
    for p in wrong:
        if p["box_code"] == "B05":
            p["slot_no"] = 2
        if p["box_code"] == "B01":
            p["slot_no"] = 1
    r = client.post(f"/api/stowage-plans/{plan_no}/loading-report",
                     json={"positions": wrong, "reporter": "演示员(错报)"})
    check("错位报装返回 409", r.status_code == 409, f"status={r.status_code}")
    detail = r.json().get("detail", {})
    mm = detail.get("mismatches", []) if isinstance(detail, dict) else []
    check("退回原因含逐箱差异", any(m["box_code"] == "B05" for m in mm), json.dumps(mm, ensure_ascii=False)[:200])
    r = client.get("/api/dispatch-orders")
    check("错报未开出任何出车单（该表无单）", all(o["plan_no"] != plan_no for o in r.json()))

    # 7. 正确报装 → 开单
    step("7. 按配载表正确报实装 → 开出车单")
    r = client.post(f"/api/stowage-plans/{plan_no}/loading-report",
                     json={"positions": correct_positions, "reporter": "装车员-演示"})
    check("正确报装返回 200", r.status_code == 200, r.text[:300])
    issued = r.json()
    order = issued["order"]
    order_no = order["order_no"]
    check("出车单号 DC... 且 departable=true", order_no.startswith("DC") and order["departable"] is True)
    print(f"  出车单号：{BOLD}{order_no}{RESET}  {order.get('message','')}")

    # 8. 凭单号查询
    step("8. GET /api/dispatch-orders/{order_no} 准出查询")
    r = client.get(f"/api/dispatch-orders/{order_no}")
    check("查单 200 且仍准出车", r.status_code == 200 and r.json()["departable"] is True)
    r = client.get("/api/dispatch-orders/DC-NOT-EXIST")
    check("不存在单号返回 404", r.status_code == 404)

    # 9. 复秤改重 → 级联失效
    step(f"9. POST /api/weighings 复秤 {reweigh['box_code']} {payload['boxes'][4]['weight_kg']:g}→{reweigh['weight_kg']:g}kg")
    r = client.post("/api/weighings", json=reweigh)
    check("复秤 201", r.status_code == 201, r.text[:300])
    rw = r.json()
    check("检测到改重 changed=true", rw["changed"] is True)
    check("旧配载表被失效", plan_no in rw["invalidated_plan_nos"], str(rw["invalidated_plan_nos"]))
    check("旧出车单被失效", order_no in rw["invalidated_order_nos"], str(rw["invalidated_order_nos"]))

    step("9b. 复秤重量不变时不触发失效（对新箱号录两次同重）")
    t = f"T{int(time.time())%100000}"
    client.post("/api/weighings", json={"box_code": t, "weight_kg": 100})
    r = client.post("/api/weighings", json={"box_code": t, "weight_kg": 100})
    check("同重复秤 changed=false", r.json()["changed"] is False)

    # 10. 凭单号再查 → 不可出车
    step("10. 复秤后凭单号查询：应不准出车")
    r = client.get(f"/api/dispatch-orders/{order_no}")
    o = r.json()
    check("旧出车单 departable=false", o["departable"] is False)
    check("失效原因说明复秤改重", "复秤" in (o.get("invalid_reason_detail") or ""), o.get("invalid_reason_detail", ""))
    r = client.get(f"/api/stowage-plans/{plan_no}")
    check("旧配载表 status=invalid", r.json()["status"] == "invalid")

    # 11. 旧表报装 → 退回
    step("11. 用已失效旧表再次报装 → 退回")
    r = client.post(f"/api/stowage-plans/{plan_no}/loading-report",
                     json={"positions": correct_positions})
    check("失效表报装返回 409", r.status_code == 409, f"status={r.status_code}")
    check("退回原因指向表已失效", "失效" in r.json()["detail"]["message"])

    # 12. 改重后重建表 + 开新单
    step("12. 按新重量重新配载、建表、报装、开新单")
    new_payload = json.loads(json.dumps(payload))
    for b in new_payload["boxes"]:
        if b["box_code"] == reweigh["box_code"]:
            b["weight_kg"] = reweigh["weight_kg"]
    r = client.post("/api/stowage-plans", json=new_payload)
    check("新表创建 201", r.status_code == 201, r.text[:300])
    plan2 = r.json()
    plan2_no = plan2["plan_no"]
    check("新表可行", plan2.get("feasible") is True, plan2.get("message", ""))
    new_positions = [{"box_code": a["box_code"], "slot_no": a["assigned_slot_no"]} for a in plan2["assignments"]]
    r = client.post(f"/api/stowage-plans/{plan2_no}/loading-report",
                     json={"positions": new_positions, "reporter": "装车员-复秤后"})
    check("新表报装开单 200", r.status_code == 200, r.text[:300])
    order2 = r.json()["order"]
    check("新出车单 departable=true 且单号不同于旧单",
          order2["departable"] is True and order2["order_no"] != order_no)
    r = client.get(f"/api/dispatch-orders/{order2['order_no']}")
    check("新单号查询仍准出车", r.json()["departable"] is True)

    # 13. 列表落库核对
    step("13. SQLite 落库列表核对")
    plans = client.get("/api/stowage-plans").json()
    orders = client.get("/api/dispatch-orders").json()
    weighings = client.get("/api/weighings").json()
    check("配载表列表含新旧两张表", {plan_no, plan2_no} <= {p["plan_no"] for p in plans})
    check("出车单列表含新旧两单", {order_no, order2["order_no"]} <= {o["order_no"] for o in orders})
    check("称重记录多条且含复秤来源", any(w["source"] == "reweigh" for w in weighings))
    print(f"  配载表总数={len(plans)}，出车单总数={len(orders)}，称重记录总数={len(weighings)}")

    print(f"\n{BOLD}演示完成：{GREEN}{passed} 项断言通过{RESET}，"
          f"{RED if failed else GREEN}{failed} 项失败{RESET}。")
    print(f"  浏览器打开 {BASE_URL}/ 可看引导演示页；{BASE_URL}/docs 可交互式调用。")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except httpx.ConnectError as exc:
        print(f"{RED}无法连接 {BASE_URL}：{exc}\n请先启动服务（docker compose up --build 或 "
              f"python -m uvicorn app.main:app --port 8000）。{RESET}", file=sys.stderr)
        sys.exit(2)
