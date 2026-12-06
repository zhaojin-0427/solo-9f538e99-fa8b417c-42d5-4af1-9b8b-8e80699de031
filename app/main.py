"""FastAPI 入口：单车多站配载、称重、配载表与出车单流程。

启动（本地）::

    python -m uvicorn app.main:app --host 0.0.0.0 --port 8000

启动（Docker Compose）::

    docker compose up --build

交互文档：http://127.0.0.1:8000/docs
 guided 演示页：http://127.0.0.1:8000/
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from . import storage
from .db import db_path, init_db
from .delivery_routes import router as delivery_router
from .demo_scenario import DEMO_REQUEST, REWEIGH_DEMO
from .schemas import LoadingReportIn, StowageRequest, WeighingIn
from .solver import solve_request

STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"
STATIC_DELIVERY = Path(__file__).resolve().parent / "static" / "delivery.html"

DESCRIPTION = """
## 巡展车 · 单车多站配载 API

围绕题目流程实现：

1. **录入**空车前后轴荷、轴距、轴荷允许范围、至多 8 个箱位（距前轴距离），
   以及每箱的实称重量、现位、卸货站次；
2. **求解**：枚举全部“箱→箱位”分配（≤8! 种），按站次生成各行车段，
   逐段核算前后轴荷与余量，支持两种目标：
   - `min_moves`：优先少挪箱（同挪箱数下取全程最小余量最大）；
   - `max_margin`：尽量提高全程最小轴荷余量（同余量下取挪箱少）；
3. **回包**：配载箱位（`assignments` / `slot_layout`）、要挪的箱（`moved_boxes`）、
   各段轴荷与余量（`legs`）、当前现位布局的越界检查（`current_layout`）；
   无解时返回 `feasible=false` 与中文原因/越界诊断；
4. **持久化（SQLite）**：称重记录 `weighings`、配载表 `stowage_plans`、
   出车单 `dispatch_orders`；
5. **报装开单**：`POST /api/stowage-plans/{plan_no}/loading-report` 凭表号上报
   实装箱位；只有表仍有效且实装与配载表逐箱一致才开出车单，否则 409 并说明差异；
6. **复秤失效**：`POST /api/weighings` 录入复秤改重后，所有含该箱的旧配载表及
   对应出车单级联失效；`GET /api/dispatch-orders/{order_no}` 可凭单号查询是否仍准出车。

## 限载道路送货（新增）

7. **建行程**：`POST /api/delivery-trips` 凭已开出的 `DC-…` 出车单，填报始发路口、
   各卸货站次对应的路口与有向道路（每路标行驶分钟、前/后轴荷上限）；服务端沿用
   出车单实装箱位与配载表箱重，按每段当时在车箱逐路核对限值，枚举可调站序并在
   载重相关的可行图上求最短路，给出**送完并返回始发路口的最短用时线路**
   （卸货次序 `unload_order`、经过道路 `road_sequence/legs`、逐段轴荷核对）；
8. **司机回报**：`POST /api/delivery-trips/{trip_no}/stop-reports` 凭行程号 `TR-…`
   在建议下一站报 `received`（收货才卸箱）或 `rejected`（拒收不补送、该站箱随车回仓）；
   报完按实际位置与在车箱重算余程（可改线）；无路可走时现场结果仍落库并提示
   “无法续送”；同一停靠重发幂等返回原结果；
9. **持久化与续办**：行程与回报写入同一 SQLite 库（`delivery_trips` /
   `delivery_stop_reports`，随 Compose 绑定卷 `./data`），重启后
   `GET /api/delivery-trips/{trip_no}` 即可查看当前余程并继续。

演示包：`GET /api/demo/delivery-scenario`（含“先卸货再过限载桥”与
“拒收后改线/停走”两套路网和逐步操作说明）；端到端脚本
`python scripts/delivery_demo.py`。

可先调用 `GET /api/demo/scenario` 取整套配载演示数据，或直接打开根路径的 guided 演示页。
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="巡展车单车多站配载 + 限载道路送货 API",
    version="1.1.0",
    description=DESCRIPTION,
    lifespan=lifespan,
    openapi_tags=[
        {"name": "演示", "description": "一键演示数据与引导页"},
        {"name": "配载求解", "description": "纯计算求解 / 求解并保存配载表"},
        {"name": "称重", "description": "称重录入与复秤改重（触发旧表/旧单失效）"},
        {"name": "配载表", "description": "配载表查询"},
        {"name": "出车单", "description": "凭表号报实装箱位开单、凭单号查询准出状态"},
        {"name": "限载送货行程", "description": "凭出车单建限载路网行程、最短环线求解、司机收货/拒收回报与余程重算"},
        {"name": "系统", "description": "健康检查"},
    ],
)

app.include_router(delivery_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(storage.ApiError)
async def api_error_handler(_request, exc: storage.ApiError) -> JSONResponse:
    # 统一错误体：{"detail": {"message": 中文原因, ...机器可读字段}}
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": {"message": exc.message, **exc.extra}},
    )


# ---------------------------------------------------------------- 页面 / 系统

@app.get("/", response_class=HTMLResponse, tags=["演示"], summary="引导式演示页")
def demo_page() -> HTMLResponse:
    if STATIC_INDEX.exists():
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))
    return HTMLResponse(
        "<h1>巡展车配载 API</h1><p>演示页缺失，请访问 <a href='/docs'>/docs</a>。</p>",
        status_code=200,
    )


@app.get("/delivery", response_class=HTMLResponse, tags=["演示"], summary="限载送货引导演示页")
def delivery_page() -> HTMLResponse:
    if STATIC_DELIVERY.exists():
        return HTMLResponse(STATIC_DELIVERY.read_text(encoding="utf-8"))
    return HTMLResponse(
        "<h1>限载道路送货 API</h1><p>演示页缺失，请访问 <a href='/docs'>/docs</a> "
        "或 <a href='/api/demo/delivery-scenario'>演示包</a>。</p>",
        status_code=200,
    )


@app.get("/api/health", tags=["系统"], summary="健康检查")
def health() -> dict[str, Any]:
    return {"status": "ok", "db_path": str(db_path()), "max_slots": 8, "version": app.version}


@app.get("/api/demo/scenario", tags=["演示"], summary="获取内置演示场景（含复秤数据）")
def demo_scenario() -> dict[str, Any]:
    return {
        "request": DEMO_REQUEST,
        "reweigh": REWEIGH_DEMO,
        "description": (
            "6 箱 8 位、3 个卸货站；现位布局第 2 段（第一站卸 B01/B02 后）"
            "前轴 1548kg 低于下限 1600kg。min_moves 仅需把 B05 从 7 位移到 1 位。"
        ),
    }


# ---------------------------------------------------------------- 求解

def _payload_of(req: StowageRequest) -> dict[str, Any]:
    return req.model_dump(mode="json")


@app.post(
    "/api/solve",
    tags=["配载求解"],
    summary="只求解不落库（用于试算）",
)
def solve_only(req: StowageRequest) -> dict[str, Any]:
    """枚举全部箱位分配并返回最优方案、挪箱清单与各段轴荷；不写 SQLite。"""
    return solve_request(_payload_of(req))


@app.post(
    "/api/stowage-plans",
    tags=["配载求解"],
    summary="求解并保存配载表（同时登记称重记录）",
    status_code=201,
)
def create_stowage_plan(req: StowageRequest) -> dict[str, Any]:
    payload = _payload_of(req)
    result = solve_request(payload)
    plan = storage.create_plan(payload, result)
    return _flatten_plan(plan)


def _flatten_plan(plan: dict[str, Any]) -> dict[str, Any]:
    result = plan["result_json"]
    if not isinstance(result, dict):
        result = json.loads(result)
    out: dict[str, Any] = dict(result)
    out.update(
        {
            "plan_no": plan["plan_no"],
            "plan_status": plan["status"],
            "invalid_reason": plan.get("invalid_reason"),
            "created_at": plan["created_at"],
            "dispatch_order_no": plan.get("dispatch_order_no"),
            "dispatch_status": plan.get("dispatch_status"),
        }
    )
    return out


@app.get("/api/stowage-plans", tags=["配载表"], summary="配载表列表")
def list_stowage_plans() -> list[dict[str, Any]]:
    return storage.list_plans()


@app.get("/api/stowage-plans/{plan_no}", tags=["配载表"], summary="配载表详情（含完整请求/结果）")
def get_stowage_plan(plan_no: str) -> dict[str, Any]:
    return storage.require_plan(plan_no)


# ---------------------------------------------------------------- 称重

@app.post("/api/weighings", tags=["称重"], summary="录入称重 / 复秤改重（级联失效）", status_code=201)
def create_weighing(req: WeighingIn) -> dict[str, Any]:
    return storage.record_reweigh(req.box_code, req.weight_kg, req.note)


@app.get("/api/weighings", tags=["称重"], summary="称重记录列表（可按箱号过滤）")
def list_weighings(box_code: str | None = None) -> list[dict[str, Any]]:
    return storage.list_weighings(box_code=box_code)


# ---------------------------------------------------------------- 出车单

@app.post(
    "/api/stowage-plans/{plan_no}/loading-report",
    tags=["出车单"],
    summary="凭表号报实装箱位；一致且表有效则开出车单",
)
def report_loading(plan_no: str, report: LoadingReportIn) -> dict[str, Any]:
    positions = [p.model_dump() for p in report.positions]
    order = storage.report_loading_and_issue(plan_no, positions, report.reporter)
    return {
        "message": order.pop("message", None),
        "plan_no": plan_no,
        "order": order,
        "departable": order.get("departable"),
    }


@app.get("/api/dispatch-orders", tags=["出车单"], summary="出车单列表")
def list_dispatch_orders() -> list[dict[str, Any]]:
    return storage.list_orders()


@app.get("/api/dispatch-orders/{order_no}", tags=["出车单"], summary="凭出车单号查询是否仍准出车")
def get_dispatch_order(order_no: str) -> dict[str, Any]:
    return storage.get_order(order_no)
