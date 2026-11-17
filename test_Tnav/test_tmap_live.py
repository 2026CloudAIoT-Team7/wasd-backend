"""Live TMAP pedestrian routing and FastAPI navigation integration test.

Modes:
  direct: Call TMAP directly (one real TMAP API request).
  server: Call local /route (which calls TMAP), then /location repeatedly.

Requires: pip install requests
For direct mode, set the TMAP_APP_KEY environment variable first.
"""

import argparse
import os
import sys
from datetime import datetime, timezone
from urllib.parse import quote

import requests

TMAP_URL = "https://apis.openapi.sk.com/tmap/routes/pedestrian"
DEFAULT_BASE_URL = "http://127.0.0.1:8000"
START = {"latitude": 37.561590999574236, "longitude": 126.99696349525492}
DESTINATION = {"latitude": 37.56216145788358, "longitude": 126.9956203528817}

os.environ["TMAP_APP_KEY"] = "l51QqG7rWs4PRj6GkPvBl4dOidWekwXq6BXXlUE2"

def request_json(url, *, payload, headers=None, params=None):
    try:
        response = requests.post(
            url,
            json=payload,
            headers=headers,
            params=params,
            timeout=25,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"Connection failed: {exc}") from exc

    try:
        body = response.json()
    except ValueError:
        body = response.text[:600]

    if not response.ok:
        raise RuntimeError(f"HTTP {response.status_code} from {url}: {body}")
    if not isinstance(body, dict):
        raise RuntimeError(f"Unexpected non-JSON response from {url}: {body}")
    return body


def test_tmap_direct():
    """Request a live pedestrian route without running the FastAPI server."""
    api_key = os.environ.get("TMAP_APP_KEY")
    if not api_key:
        raise RuntimeError("Set environment variable TMAP_APP_KEY before direct mode")

    print("[TMAP] Calling the real pedestrian route API once...")
    body = request_json(
        TMAP_URL,
        params={"version": "1"},
        headers={"appKey": api_key, "Accept": "application/json"},
        payload={
            "startX": START["longitude"],
            "startY": START["latitude"],
            "endX": DESTINATION["longitude"],
            "endY": DESTINATION["latitude"],
            "startName": quote("출발지"),
            "endName": quote("도착지"),
            "reqCoordType": "WGS84GEO",
            "resCoordType": "WGS84GEO",
        },
    )

    features = body.get("features", [])
    if not features:
        raise AssertionError(f"TMAP response has no features: {body}")
    summary = features[0].get("properties", {})
    lines = [f for f in features if f.get("geometry", {}).get("type") == "LineString"]
    points = [f for f in features if f.get("geometry", {}).get("type") == "Point"]
    print("[PASS] Live TMAP response received")
    print(f"  totalDistance: {summary.get('totalDistance')} m")
    print(f"  totalTime:     {summary.get('totalTime')} s")
    print(f"  LineStrings:   {len(lines)}")
    print(f"  Instructions:  {len(points)}")
    if points:
        p = points[0].get("properties", {})
        print(f"  First guidance: turnType={p.get('turnType')}, description={p.get('description')}")


def request_location(base_url, point):
    body = request_json(
        base_url + "/location",
        payload={
            "latitude": point["latitude"],
            "longitude": point["longitude"],
            "heading": 0.0,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        },
    )
    print(
        f"  status={body.get('status')}, "
        f"remaining={body.get('remaining_distance_m')}m, "
        f"instruction={body.get('next_instruction')}"
    )
    return body


def test_navigation_server(base_url, reroute):
    """Call real TMAP via FastAPI /route; validate /location state transitions."""
    print("[1] POST /route (this makes ONE real TMAP API call)")
    route = request_json(
        base_url + "/route",
        payload={"current": START, "destination": DESTINATION},
    )
    points = route.get("route_points", [])
    assert len(points) >= 2, f"At least 2 route_points are required: {route}"
    assert float(route["total_distance_m"]) > 0
    assert "estimated_time_sec" in route, (
        "route.py response must use estimated_time_sec, not estimated_time_s"
    )
    print(
        f"[PASS] route: {len(points)} points, "
        f"{route['total_distance_m']}m, {route['estimated_time_sec']}s"
    )

    print("[2] POST /location on the route")
    normal = request_location(base_url, points[max(0, len(points) // 3)])
    assert normal["status"] == "NAVIGATING", normal
    assert "next_instruction" in normal, normal
    print("[PASS] NAVIGATING")

    # A point northeast of the bounding box is guaranteed to be farther
    # than 10 m from every vertex of the route; it is used to simulate GPS drift.
    off_route = {
        "latitude": max(p["latitude"] for p in points) + 0.002,
        "longitude": max(p["longitude"] for p in points) + 0.002,
    }
    print("[3] POST /location at a location clearly outside the route (3 times)")
    expected = ["NAVIGATING", "NAVIGATING", "OFFROUTE"]
    for index, want in enumerate(expected, start=1):
        actual = request_location(base_url, off_route)
        assert actual["status"] == want, (
            f"Off-route sample {index}: expected {want}, got {actual}"
        )
        if want == "OFFROUTE":
            assert "next_instruction" not in actual, actual
    print("[PASS] 10m / 3 consecutive off-route checks")

    if not reroute:
        print("[SKIP] Reroute/arrival checks: add --reroute for a second live TMAP call")
        return

    print("[4] POST /route again after OFFROUTE (SECOND real TMAP API call)")
    rerouted = request_json(
        base_url + "/route",
        payload={"current": off_route, "destination": DESTINATION},
    )
    assert len(rerouted.get("route_points", [])) >= 2
    back_on_route = request_location(base_url, rerouted["route_points"][0])
    assert back_on_route["status"] == "NAVIGATING", back_on_route
    print("[PASS] Reroute restored NAVIGATING")

    print("[5] POST /location at destination")
    arrived = request_location(base_url, DESTINATION)
    assert arrived["status"] == "ARRIVED", arrived
    assert arrived["remaining_distance_m"] == 0, arrived
    assert "next_instruction" not in arrived, arrived
    print("[PASS] ARRIVED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["direct", "server"], default="server")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--reroute", action="store_true", help="Reroute after OFFROUTE; uses a second live TMAP request")
    args = parser.parse_args()

    try:
        if args.mode == "direct":
            test_tmap_direct()
        else:
            test_navigation_server(args.base_url.rstrip("/"), args.reroute)
    except (RuntimeError, AssertionError, KeyError, TypeError, ValueError) as exc:
        print(f"\n[FAIL] {exc}", file=sys.stderr)
        return 1
    print("\n[DONE] All selected checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
