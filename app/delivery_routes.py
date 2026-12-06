"""限载道路送货行程 API 路由。

* 调度员：``POST /api/delivery-trips`` 凭已开出的出车单 + 路网建行程，
  立即得到“送完并返回始发路口”的最短用时线路（道路 + 卸货次序 + 逐段轴荷核对）；
* 司机：``POST /api/delivery-trips/{trip_no}/stop-reports`` 在建议下一站
  报整站收货/拒收，服务端按实际位置与在车箱重算余程；同一停靠重发幂等返回原结果；
* 续办：``GET /api/delivery-trips/{trip_no}`` 返回当前状态与最新余程，
  行程持久化在原 SQLite 卷，重启后可继续。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from . import delivery_store
from .delivery_demo import delivery_demo_scenario
from .delivery_schemas import DeliveryTripCreate, StopReportIn

router = APIRouter()


@router.post(
    "/api/delivery-trips",
    tags=["限载送货行程"],
    summary="凭出车单 + 限载路网创建送货行程并求最短线路",
    status_code=201,
)
def create_delivery_trip(body: DeliveryTripCreate) -> dict[str, Any]:
    """沿用出车单实装箱位与配载表箱重，枚举站序与有向路径求最短用时环线。

    回包关键字段：

    * ``trip_no``（``TR-…`` 行程号，司机凭此回报）、``status``；
    * ``initial_route`` / 顶层 ``continuation``：
      ``feasible``、``total_minutes``、``unload_order``（卸货次序）、
      ``legs[].roads[]``（经过的有向道路及该段在车轴荷对道路上限的核对）、
      ``road_sequence``（扁平化道路序列）、``order_candidates``（可选站序耗时）；
    * 无解时 ``feasible=false`` + 中文原因与 ``diagnostics.blocked_roads``，
      行程仍落库，可供调度员核对路网后另建行程。
    """
    return delivery_store.create_trip(body.model_dump(mode="json"))


@router.get(
    "/api/delivery-trips",
    tags=["限载送货行程"],
    summary="送货行程列表",
)
def list_delivery_trips() -> list[dict[str, Any]]:
    return delivery_store.list_trips()


@router.get(
    "/api/delivery-trips/{trip_no}",
    tags=["限载送货行程"],
    summary="行程详情与当前余程（重启后续办入口）",
)
def get_delivery_trip(trip_no: str) -> dict[str, Any]:
    """返回路网、来源单据、全部停靠回报、当前在车轴荷与按现状重算的余程。

    重启进程后调用本接口即可看到 ``next_stop_no``（建议下一站）并继续回报。
    """
    return delivery_store.get_trip_detail(trip_no)


@router.post(
    "/api/delivery-trips/{trip_no}/stop-reports",
    tags=["限载送货行程"],
    summary="司机报整站收货 / 拒收（报完重算余程，重复回报取原结果）",
)
def report_stop(trip_no: str, body: StopReportIn) -> dict[str, Any]:
    """现场回报语义：

    * ``result=received``：整站收货，该站箱才卸车，从在车轴荷中移除；
    * ``result=rejected``：整站拒收，不再补送，该站箱随车回仓并继续计入在车；
    * 报完以“回报站路口”为实际位置、按当前在车箱重算余程（可改线）；
    * 若余程无路可走，HTTP 仍为 200，``can_continue=false`` 且
      ``message`` 含“无法续送”，现场结果与重算快照已落库（``status=blocked``）；
    * 同一 ``(trip_no, stop_no)`` 重发：返回首次结果与当时余程快照
      （``idempotent=true``），不重复生效。
    """
    return delivery_store.submit_stop_report(
        trip_no=trip_no,
        stop_no=body.stop_no,
        result=body.result,
        reporter=body.reporter,
        note=body.note,
    )


@router.get(
    "/api/demo/delivery-scenario",
    tags=["演示", "限载送货行程"],
    summary="获取限载送货一键演示包（配载请求/正确报装位/两套路网/步骤）",
)
def delivery_scenario() -> dict[str, Any]:
    """返回可直接在 /docs 按 walkthrough 顺序调用的完整演示数据。

    含两套路网：``reroute``（先卸货过限载桥 + 拒收后绕行改线）与
    ``blocked``（拒收后无路可走、记录现场并提示无法续送）。
    """
    return delivery_demo_scenario()
