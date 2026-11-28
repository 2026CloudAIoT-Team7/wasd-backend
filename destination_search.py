"""Search TMAP for destinations near the caller's current position."""

import os
import re
from typing import Annotated

import requests
from pydantic import BaseModel, Field, StringConstraints, field_validator


class DestinationSearchRequest(BaseModel):
    search_query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    top_k: int = Field(default=3, ge=1, le=5)
    current_latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    current_longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)

    @field_validator("top_k", mode="before")
    @classmethod
    def validate_top_k(cls, value):
        if type(value) is int or (isinstance(value, str) and re.fullmatch(r"[0-9]+", value)):
            return value
        raise ValueError("top_k must be an integer")


class Destination(BaseModel):
    place_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    address: str
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)


class SearchError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _address(poi):
    road_addresses = (poi.get("newAddressList") or {}).get("newAddress") or []
    for road in road_addresses:
        if road.get("fullAddressRoad"):
            return road["fullAddressRoad"]

    number = "-".join(
        value for field in ("firstNo", "secondNo")
        if (value := poi.get(field)) and value != "0"
    )
    return " ".join(filter(None, (
        poi.get("upperAddrName"), poi.get("middleAddrName"),
        poi.get("lowerAddrName"), number, poi.get("detailAddrName"),
    )))


def search_destinations(query: DestinationSearchRequest) -> list[dict]:
    api_key = os.getenv("TMAP_APP_KEY", "").strip()
    if not api_key:
        raise SearchError(503, "TMAP_APP_KEY is not configured")

    try:
        response = requests.get(
            "https://apis.openapi.sk.com/tmap/pois",
            headers={"appKey": api_key, "Accept": "application/json"},
            params={
                "version": 1,
                "searchKeyword": query.search_query,
                "centerLat": query.current_latitude,
                "centerLon": query.current_longitude,
                "searchtypCd": "R",
                "radius": 0,
                "count": query.top_k,
                "multiPoint": "Y",
                "reqCoordType": "WGS84GEO",
                "resCoordType": "WGS84GEO",
            },
            timeout=(3, 5),
            allow_redirects=False,
        )
    except requests.Timeout:
        raise SearchError(504, "TMAP destination search timed out") from None
    except requests.RequestException:
        raise SearchError(502, "TMAP destination search failed") from None

    if response.status_code == 204:
        return []
    if response.status_code != 200:
        raise SearchError(502, "TMAP destination search failed")

    try:
        info = response.json()["searchPoiInfo"]
        if info.get("totalCount") in (0, "0"):
            return []
        pois = info["pois"]["poi"]
        if not isinstance(pois, list):
            raise TypeError("Expected a POI list")

        return [
            Destination(
                place_id=poi["id"],
                name=poi["name"],
                address=_address(poi),
                latitude=poi["noorLat"],
                longitude=poi["noorLon"],
            ).model_dump()
            for poi in pois[:query.top_k]
        ]
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise SearchError(502, "Invalid TMAP destination search response") from None
