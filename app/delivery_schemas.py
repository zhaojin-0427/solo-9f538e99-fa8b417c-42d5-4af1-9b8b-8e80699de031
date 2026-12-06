"""限载道路送货行程的 API 请求模型与输入校验。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class RoadIn(BaseModel):
    """一条有向道路（路口 → 路口），标注行驶分钟与前/后轴荷上限。"""

    road_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=60,
        description="道路编号（可选；缺省按提交顺序生成 R1、R2…）",
        examples=["LR-BRIDGE"],
    )
    from_node: str = Field(
        ..., min_length=1, max_length=40, description="起点路口编号", examples=["J1"]
    )
    to_node: str = Field(
        ..., min_length=1, max_length=40, description="终点路口编号（有向，反向需另建一条）",
        examples=["G"],
    )
    minutes: float = Field(
        ..., gt=0, le=1440, description="沿该道路行驶所需分钟（>0）", examples=[6.0]
    )
    front_axle_limit_kg: float = Field(
        ..., gt=0, le=200000, description="该道路允许的前轴荷上限（kg）", examples=[2000.0]
    )
    rear_axle_limit_kg: float = Field(
        ..., gt=0, le=200000, description="该道路允许的后轴荷上限（kg）", examples=[2600.0]
    )
    name: str | None = Field(
        default=None, max_length=120, description="道路名称（可选，便于回包与演示阅读）",
        examples=["限载桥"],
    )

    @model_validator(mode="after")
    def _check_endpoints(self) -> "RoadIn":
        if self.from_node == self.to_node:
            raise ValueError("有向道路的起点路口与终点路口不能相同")
        return self


class StationIn(BaseModel):
    """卸货站次 → 路口的对应关系（stop_no 沿用配载表/出车单的卸货站次）。"""

    stop_no: int = Field(
        ..., ge=1, le=999, description="卸货站次（与配载表箱货的 unload_stop 一致）", examples=[1]
    )
    node_id: str = Field(
        ..., min_length=1, max_length=40, description="该卸货站对应的路口编号", examples=["J1"]
    )
    name: str | None = Field(
        default=None, max_length=120, description="站点/路口名称（可选）",
        examples=["一号卸货站路口"],
    )


class DeliveryNetworkIn(BaseModel):
    """调度员填报的送货路网：始发路口 + 卸货站路口映射 + 有向道路。"""

    origin_node: str = Field(
        ..., min_length=1, max_length=40, description="始发路口编号（仓库所在路口，最终返回此处）",
        examples=["O"],
    )
    stations: list[StationIn] = Field(
        ..., min_length=1, max_length=8, description="卸货站与路口的对应（须覆盖出车单全部卸货站次）"
    )
    roads: list[RoadIn] = Field(
        ..., min_length=1, max_length=300, description="有向道路清单（每条带行驶分钟与前后轴荷上限）"
    )

    @model_validator(mode="after")
    def _check_unique(self) -> "DeliveryNetworkIn":
        stop_nos = [s.stop_no for s in self.stations]
        if len(set(stop_nos)) != len(stop_nos):
            raise ValueError("stations 中 stop_no 不得重复")
        road_ids = [r.road_id for r in self.roads if r.road_id is not None]
        if len(set(road_ids)) != len(road_ids):
            raise ValueError("roads 中自定义 road_id 不得重复")
        return self


class DeliveryTripCreate(BaseModel):
    """凭已开出的出车单创建限载送货行程。"""

    order_no: str = Field(
        ..., min_length=1, max_length=40,
        description="已开出的出车单号（DC-…）；实装箱位与箱重均从该单及其配载表沿用",
        examples=["DC20261206-120000-ab12"],
    )
    network: DeliveryNetworkIn
    dispatcher: str | None = Field(
        default=None, max_length=60, description="调度员/建单人（可选）", examples=["调度员-小王"]
    )
    note: str | None = Field(default=None, max_length=200, description="备注（可选）")


class StopReportIn(BaseModel):
    """司机凭行程号在建议的下一站提交的整站现场回报。"""

    stop_no: int = Field(
        ..., ge=1, le=999, description="停靠的卸货站次（须为行程中尚未回报的站；重复回报幂等返回原结果）",
        examples=[1],
    )
    result: Literal["received", "rejected"] = Field(
        ...,
        description="整站结果：received=整站收货（才卸该站箱）；rejected=整站拒收（不再补送，该站箱随车回仓）",
        examples=["received"],
    )
    reporter: str | None = Field(
        default=None, max_length=60, description="司机/上报人（可选）", examples=["司机-老李"]
    )
    note: str | None = Field(
        default=None, max_length=200, description="现场备注（可选，如拒收原因）",
        examples=["收货完好"],
    )
