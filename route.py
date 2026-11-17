import os
from urllib.parse import quote

from pydantic import BaseModel, Field
from navigation_session import save_route
import requests

# 요청 데이터 정의
class Location(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    heading: float | None = Field(default=None, ge=0, le=360)

class RequestData(BaseModel):
    current: Location
    destination: Location

class RoutePoint(Location):
    sequence: int

# 응답 데이터 정의
class ResponseData(BaseModel):
    total_distance_m: float
    estimated_time_sec: int
    route_points: list[RoutePoint]


def get_route_points(data: RequestData):
    if not os.environ.get("TMAP_APP_KEY"):
        raise ValueError("TMAP_APP_KEY 환경 변수가 설정되지 않았습니다.")
    
    try:
        response = requests.post(
            "https://apis.openapi.sk.com/tmap/routes/pedestrian",
            params={"version": "1"},
            headers={
                "appKey": os.environ["TMAP_APP_KEY"],
                "Accept": "application/json",
            },
            json={
                "startX": data.current.longitude,
                "startY": data.current.latitude,
                "endX": data.destination.longitude,
                "endY": data.destination.latitude,
                "startName": quote("출발지"),
                "endName": quote("도착지"),
                "reqCoordType": "WGS84GEO",
                "resCoordType": "WGS84GEO",
            },
            timeout=15,
        )
        response.raise_for_status()
    except requests.Timeout as exc:
        raise RuntimeError(
            f"TMAP API 요청 시간 초과: {exc}"
        ) from exc

    except requests.HTTPError as exc:
        response = exc.response
        status = response.status_code if response is not None else "UNKNOWN"
        body = response.text[:1000] if response is not None else ""

        raise RuntimeError(
            f"TMAP HTTP 오류 {status}: {body}"
        ) from exc

    except requests.RequestException as exc:
        raise RuntimeError(
            f"TMAP 연결 오류 ({type(exc).__name__}): {exc}"
        ) from exc

    try:
        features = response.json()["features"]
        properties = features[0]["properties"]
        
        route_points = []
        instructions = []
        for feature in features:
            geometry = feature["geometry"]
            props = feature["properties"]
            
            if geometry["type"] == "LineString":
                for lng, lat in geometry["coordinates"]:
                    point = {
                        "sequence": len(route_points),
                        "latitude": lat,
                        "longitude": lng,
                    }
                    # 연결 구간의 중복 좌표 제거
                    if route_points and all(
                        route_points[-1][key] == point[key]
                        for key in ("latitude", "longitude")
                    ):
                        continue

                    route_points.append(point)
                    
            elif geometry["type"] == "Point":
                lng, lat = geometry["coordinates"]

                instructions.append({
                    "type": props.get("turnType"),
                    "description": props.get("description", ""),
                    "point_index": props.get("pointIndex"),
                    "latitude": lat,
                    "longitude": lng
                })
        
        response_data = {
            "total_distance_m": float(properties["totalDistance"]),
            "estimated_time_sec": int(properties["totalTime"]),
            "route_points": route_points
        }
        
        session_data = {
            **response_data,
            "destination": data.destination.model_dump(),
            "instructions": instructions
        }
        
        save_route(session_data)

        # TMAP 좌표 순서는 [경도, 위도]
        return ResponseData(**response_data)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise RuntimeError("TMAP API 응답 형식이 올바르지 않습니다.") from exc
