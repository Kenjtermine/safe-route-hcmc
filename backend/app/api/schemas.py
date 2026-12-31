"""Hợp đồng API với frontend (khớp frontend/src/types/api.ts)."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

LngLat = tuple[float, float]  # (kinh độ, vĩ độ)


class RouteRequest(BaseModel):
    origin: LngLat
    destination: LngLat
    beta: float | None = Field(default=None, ge=0, le=100)  # trống = β mặc định của Safest


class LineString(BaseModel):
    type: Literal["LineString"] = "LineString"
    coordinates: list[LngLat]


class RiskSegment(BaseModel):
    p: float
    low_confidence: bool = False
    unknown: bool = False            # đoạn chưa có dữ liệu rủi ro tại as_of
    geometry: dict


class RouteOption(BaseModel):
    kind: Literal["safest", "fastest"]
    duration_min: int
    distance_km: float
    via: list[str]
    max_risk: float                  # p lớn nhất dọc tuyến, 0..1
    risky_km: float                  # km có p > RISKY_PROB, 0..length_km
    unknown_km: float = 0.0          # km đi qua đoạn chưa có dữ liệu rủi ro tại as_of
    has_unknown: bool = False        # có đoạn chưa có dữ liệu, kể cả khi unknown_km = 0.0
    clearance_m: float | None = None  # chưa có dữ liệu cao độ thật
    explanation: str = ""
    recommended: bool = False
    geometry: LineString
    risk_segments: list[RiskSegment] = []


class RouteResponse(BaseModel):
    safest: RouteOption
    fastest: RouteOption
    as_of: datetime | None = None    # thời điểm của dữ liệu