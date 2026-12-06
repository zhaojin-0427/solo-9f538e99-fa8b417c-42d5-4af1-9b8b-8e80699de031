"""API 请求/响应数据模型与输入校验。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class VehicleIn(BaseModel):
    """空车轴荷、轴距与两轴允许范围（单位：kg / m）。"""

    empty_front_axle_kg: float = Field(
        ..., gt=0, description="空车前轴荷（kg）", examples=[1200.0]
    )
    empty_rear_axle_kg: float = Field(
        ..., gt=0, description="空车后轴荷（kg）", examples=[1800.0]
    )
    wheelbase_m: float = Field(..., gt=0, description="轴距（前轴到后轴距离，m）", examples=[4.0])
    front_axle_min_kg: float = Field(..., gt=0, description="前轴荷允许下限（kg）", examples=[1600.0])
    front_axle_max_kg: float = Field(..., gt=0, description="前轴荷允许上限（kg）", examples=[2700.0])
    rear_axle_min_kg: float = Field(..., gt=0, description="后轴荷允许下限（kg）", examples=[1300.0])
    rear_axle_max_kg: float = Field(..., gt=0, description="后轴荷允许上限（kg）", examples=[3300.0])

    @model_validator(mode="after")
    def _check_ranges(self) -> "VehicleIn":
        if self.front_axle_min_kg >= self.front_axle_max_kg:
            raise ValueError("前轴荷范围必须满足 min < max")
        if self.rear_axle_min_kg >= self.rear_axle_max_kg:
            raise ValueError("后轴荷范围必须满足 min < max")
        return self


class SlotIn(BaseModel):
    """箱位：编号 + 距前轴距离（位于两轴之间）。"""

    slot_no: int = Field(..., ge=1, le=8, description="箱位编号（1~8，全车唯一）", examples=[1])
    distance_from_front_m: float = Field(
        ..., ge=0, description="箱位距前轴的距离（m），须在 [0, 轴距] 内", examples=[0.2]
    )


class BoxIn(BaseModel):
    """一个箱：实称重量、现位、卸货站次。"""

    box_code: str = Field(..., min_length=1, max_length=40, description="箱号（全车唯一）", examples=["B05"])
    weight_kg: float = Field(..., gt=0, description="实称重量（kg）", examples=[420.0])
    current_slot_no: int | None = Field(
        default=None, ge=1, le=8, description="现位箱号编号；null 表示尚未入位（按挪箱处理）", examples=[7]
    )
    unload_stop: int = Field(..., ge=1, le=999, description="卸货站次（第几站卸下，从 1 开始）", examples=[3])


class StowageRequest(BaseModel):
    """单车多站配载求解/建表请求。"""

    objective: Literal["min_moves", "max_margin"] = Field(
        default="min_moves",
        description="优化目标：min_moves=优先少挪箱（同挪箱数下取余量最大）；"
        "max_margin=尽量提高全程最小轴荷余量（同余量下取挪箱少）",
        examples=["min_moves"],
    )
    vehicle: VehicleIn
    slots: list[SlotIn] = Field(..., min_length=1, max_length=8, description="至多 8 个箱位")
    boxes: list[BoxIn] = Field(..., min_length=1, max_length=8, description="待配载箱（数量不得超过箱位数）")

    @model_validator(mode="after")
    def _check_consistency(self) -> "StowageRequest":
        slot_nos = [s.slot_no for s in self.slots]
        if len(set(slot_nos)) != len(slot_nos):
            raise ValueError("箱位编号 slot_no 不得重复")

        codes = [b.box_code for b in self.boxes]
        if len(set(codes)) != len(codes):
            raise ValueError("箱号 box_code 不得重复")

        if len(self.boxes) > len(self.slots):
            raise ValueError(f"箱数 {len(self.boxes)} 超过箱位数 {len(self.slots)}，每位一箱无法配载")

        L = self.vehicle.wheelbase_m
        for s in self.slots:
            if s.distance_from_front_m > L + 1e-9:
                raise ValueError(
                    f"{s.slot_no} 号箱位距前轴 {s.distance_from_front_m}m 超过轴距 {L}m（箱位须在两轴之间）"
                )

        slot_set = set(slot_nos)
        current_seen: set[int] = set()
        for b in self.boxes:
            if b.current_slot_no is not None:
                if b.current_slot_no not in slot_set:
                    raise ValueError(f"箱 {b.box_code} 的现位 {b.current_slot_no} 不在已登记箱位中")
                if b.current_slot_no in current_seen:
                    raise ValueError(f"现位 {b.current_slot_no} 被多个箱占用，每位只能一箱")
                current_seen.add(b.current_slot_no)
        return self


class WeighingIn(BaseModel):
    """称重录入 / 复秤改重。"""

    box_code: str = Field(..., min_length=1, max_length=40, description="箱号", examples=["B05"])
    weight_kg: float = Field(..., gt=0, description="本次实称重量（kg）", examples=[460.0])
    note: str | None = Field(default=None, max_length=200, description="备注（如：复秤）")


class ActualPositionIn(BaseModel):
    box_code: str = Field(..., min_length=1, max_length=40, description="箱号")
    slot_no: int = Field(..., ge=1, le=8, description="实际装到的箱位编号")


class LoadingReportIn(BaseModel):
    """凭配载表号上报实装箱位。"""

    positions: list[ActualPositionIn] = Field(
        ..., min_length=1, description="实装明细：每个箱实际所在箱位，须与配载表一致"
    )
    reporter: str | None = Field(default=None, max_length=60, description="上报人/装车员（可选）")
