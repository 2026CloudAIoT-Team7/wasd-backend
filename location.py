from math import cos, hypot, radians
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from navigation_session import get_route, update_state

router = APIRouter()

EARTH_RADIUS_M = 6371000
OFF_ROUTE_THRESHOLD_M = 10.0
OFF_ROUTE_CONFIRM_COUNT = 3
ARRIVAL_THRESHOLD_M = 5.0

# TMAP turnType -> 내비게이션 안내 유형
TURN_TYPES = {
    11: "STRAIGHT",
    12: "TURN_LEFT",
    13: "TURN_RIGHT",
    14: "U_TURN",
    16: "TURN_LEFT",
    17: "TURN_LEFT",
    18: "TURN_RIGHT",
    19: "TURN_RIGHT",
    125: "OVERPASS",
    126: "UNDERPASS",
    127: "STAIRS",
    128: "RAMP",
    129: "STAIRS_AND_RAMP",
    211: "CROSSWALK",
    212: "CROSSWALK_LEFT",
    213: "CROSSWALK_RIGHT",
    214: "CROSSWALK_LEFT",
    215: "CROSSWALK_LEFT",
    216: "CROSSWALK_RIGHT",
    217: "CROSSWALK_RIGHT",
    218: "ELEVATOR",
    233: "STRAIGHT",
}


# 요청 데이터
class RequestData(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    heading: float | None = Field(default=None, ge=0, le=360)
    timestamp: str


# 응답 데이터
class NextInstruction(BaseModel):
    type: str
    distance_m: float


class ResponseData(BaseModel):
    status: Literal["NAVIGATING", "OFFROUTE", "ARRIVED"]
    remaining_distance_m: float
    next_instruction: NextInstruction | None = None


# 위도/경도를 기준점으로부터의 상대적인 미터 좌표로 변환
def _to_xy(lat, lon, origin_lat, origin_lon):
    delta_lon = (lon - origin_lon + 180) % 360 - 180

    return (
        EARTH_RADIUS_M * radians(delta_lon) * cos(radians(origin_lat)),
        EARTH_RADIUS_M * radians(lat - origin_lat),
    )


# 두 좌표 사이의 직선 거리
def _distance_m(lat1, lon1, lat2, lon2):
    x, y = _to_xy(lat2, lon2, lat1, lon1)
    return hypot(x, y)


# 현재 GPS가 경로의 어느 구간에 있는지 계산
def find_route_position(
    latitude, longitude, route_points, previous_progress_m=0.0
):
    if len(route_points) < 2:
        raise ValueError("경로 좌표가 2개 이상 필요합니다.")

    # 경로 좌표를 현재 GPS 기준 상대 좌표로 변환
    xy = [
        _to_xy(
            p["latitude"], p["longitude"], latitude, longitude
        )
        for p in route_points
    ]

    best: dict | None = None
    cumulative_m = 0.0

    for i in range(len(xy) - 1):
        ax, ay = xy[i]
        bx, by = xy[i + 1]

        dx, dy = bx - ax, by - ay
        segment_len = hypot(dx, dy)
        segment_len_sq = segment_len * segment_len

        # GPS를 선분에 투영한 위치 (0~1)
        if segment_len_sq == 0:
            t = 0.0
        else:
            t = max(
                0.0,
                min(1.0, -(ax * dx + ay * dy) / segment_len_sq)
            )

        # GPS와 해당 선분 사이의 최단 거리
        distance_m = hypot(ax + t * dx, ay + t * dy)

        # 출발지부터 투영 위치까지의 누적 거리
        progress_m = cumulative_m + t * segment_len

        candidate = {
            "segment_index": i,
            "t": t,
            "distance_m": distance_m,
            "progress_m": progress_m,
        }

        # 가장 가까운 선분 선택
        # 거리가 비슷하면 이전 진행 위치에 가까운 선분 선택
        if best is None:
            best = candidate

        elif (
            distance_m < best["distance_m"] - 1.5
            or (
                abs(distance_m - best["distance_m"]) <= 1.5
                and abs(progress_m - previous_progress_m)
                < abs(best["progress_m"] - previous_progress_m)
            )
        ):
            best = candidate

        cumulative_m += segment_len

    if best is None:
        raise ValueError("경로 구간을 찾을 수 없습니다.")

    best["route_length_m"] = cumulative_m
    return best


# 현재 위치 다음의 안내 지점 탐색
def get_next_instruction(
    route_points, instructions, progress_m, route_length_m
):
    next_instruction = None
    next_progress = float("inf")

    for instruction in instructions:
        try:
            turn_type = int(instruction["type"])
            lat = float(instruction["latitude"])
            lon = float(instruction["longitude"])
        except (KeyError, TypeError, ValueError):
            continue

        # 출발지, 목적지, 안내 없음 유형 제외
        if turn_type in (200, 201) or 1 <= turn_type <= 7:
            continue

        # 안내 지점의 경로상 누적 거리 계산
        matched = find_route_position(
            lat, lon, route_points,
            previous_progress_m=progress_m
        )
        instruction_progress = matched["progress_m"]

        # 이미 지나간 안내 지점 제외
        if instruction_progress < progress_m - 2.0:
            continue

        # 가장 가까운 다음 안내 지점 선택
        if instruction_progress < next_progress:
            next_progress = instruction_progress

            next_instruction = NextInstruction(
                type=TURN_TYPES.get(
                    turn_type, f"TMAP_{turn_type}"
                ),
                distance_m=round(
                    max(0.0, instruction_progress - progress_m), 1
                ),
            )

    # 남은 안내 지점이 없으면 도착지 안내
    if next_instruction is None:
        return NextInstruction(
            type="ARRIVE",
            distance_m=round(
                max(0.0, route_length_m - progress_m), 1
            ),
        )

    return next_instruction


# 위치 갱신 API
@router.post(
    "/location",
    response_model=ResponseData,
    response_model_exclude_none=True
)
def get_location(data: RequestData):

    # 1. 저장된 경로 불러오기
    route_data = get_route()

    if not route_data or not route_data.get("route_points"):
        raise HTTPException(
            status_code=409,
            detail="경로가 없습니다. /route를 먼저 호출하세요."
        )

    route_points = route_data["route_points"]

    if len(route_points) < 2:
        raise HTTPException(
            status_code=409,
            detail="저장된 경로 좌표가 부족합니다."
        )

    # 2. 현재 GPS를 경로에 매칭
    previous_progress = float(
        route_data.get("progress_m", 0.0)
    )

    matched = find_route_position(
        data.latitude,
        data.longitude,
        route_points,
        previous_progress
    )

    route_length = matched["route_length_m"]

    # 3. 목적지 도착 여부 확인
    goal = route_data.get("destination") or route_points[-1]

    distance_to_goal = _distance_m(
        data.latitude,
        data.longitude,
        goal["latitude"],
        goal["longitude"]
    )

    # 목적지 5m 이내이고 경로 마지막 구간에 위치
    if (
        distance_to_goal < ARRIVAL_THRESHOLD_M
        and matched["progress_m"] >= max(0.0, route_length - 15.0)
    ):
        update_state(
            status="ARRIVED",
            progress_m=route_length,
            off_route_count=0
        )

        return ResponseData(
            status="ARRIVED",
            remaining_distance_m=0.0
        )

    if route_data.get("status") == "ARRIVED":
        return ResponseData(
            status="ARRIVED",
            remaining_distance_m=0.0
        )

    # 4. 이미 경로 이탈이 확정되었다면 재탐색 대기
    if route_data.get("status") == "OFFROUTE":
        return ResponseData(
            status="OFFROUTE",
            remaining_distance_m=round(
                max(0.0, route_length - previous_progress), 1
            )
        )

    # 5. 경로 이탈 확인
    is_off_route = (
        matched["distance_m"] >= OFF_ROUTE_THRESHOLD_M
    )

    if is_off_route:
        off_route_count = (
            int(route_data.get("off_route_count", 0)) + 1
        )
    else:
        off_route_count = 0

    # 이탈 중에는 기존 경로 진행 위치 유지
    if is_off_route:
        progress_m = previous_progress
    else:
        progress_m = matched["progress_m"]

    remaining_m = round(
        max(0.0, route_length - progress_m), 1
    )

    # 6. 3회 연속 이탈 시 OFFROUTE
    if off_route_count >= OFF_ROUTE_CONFIRM_COUNT:
        update_state(
            status="OFFROUTE",
            off_route_count=off_route_count
        )

        return ResponseData(
            status="OFFROUTE",
            remaining_distance_m=remaining_m
        )

    # 7. 정상 주행 상태 저장
    update_state(
        status="NAVIGATING",
        progress_m=progress_m,
        segment_index=matched["segment_index"],
        off_route_count=off_route_count
    )

    # 8. 다음 안내 지점 계산
    next_instruction = get_next_instruction(
        route_points,
        route_data.get("instructions", []),
        progress_m,
        route_length
    )

    return ResponseData(
        status="NAVIGATING",
        remaining_distance_m=remaining_m,
        next_instruction=next_instruction
    )
