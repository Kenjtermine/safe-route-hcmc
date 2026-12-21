"""Adapter connecting scripts.evaluate to the application's pgRouting service."""
from dataclasses import dataclass
from datetime import datetime

from app.routing.service import BETA_SAFEST, route_segments


@dataclass(frozen=True)
class EvalSegment:
    segment_id: int
    length_m: float
    time_s: float


def get_routes(od, thoi_diem: datetime, beta: float = BETA_SAFEST,
               risk_floor_for_cost: float = 0.0):
    """Return Fastest and Safest segments for one OD and snapshot."""
    fastest, safest = route_segments(
        (od.o_lon, od.o_lat),
        (od.d_lon, od.d_lat),
        beta=beta,
        at=thoi_diem,
        risk_floor_for_cost=risk_floor_for_cost,
    )
    convert = lambda rows: [EvalSegment(int(sid), float(length), float(seconds))
                            for sid, length, seconds in rows]
    return convert(fastest), convert(safest)
