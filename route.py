import os
from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from navigation_session import save_route
import requests

router = APIRouter()
os.environ["TMAP_APP_KEY"] = "l51QqG7rWs4PRj6GkPvBl4dOidWekwXq6BXXlUE2"  # 환경 변수에 TMAP 앱 키 설정

# 요청 데이터 정의
class Location(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)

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

# API 엔드포인트 정의
@router.post("/route", response_model=ResponseData)
def get_route_points(data: RequestData):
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
        raise HTTPException(status_code=504, detail="TMAP API 요청 시간이 초과되었습니다.") from exc
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail="TMAP API 요청에 실패했습니다.") from exc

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
        raise HTTPException(status_code=502, detail="TMAP API 응답 형식이 올바르지 않습니다.") from exc
