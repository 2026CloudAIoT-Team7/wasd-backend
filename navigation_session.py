# navigation_session.py

from threading import RLock

_lock = RLock()
_session = {"route": dict()}

def save_route(route_data):
    with _lock:
        _session["route"] = {
            "route_points": route_data["route_points"],
            "instructions": route_data["instructions"],
            "destination": route_data["destination"],
            "total_distance_m": route_data["total_distance_m"],
            "estimated_time_sec": route_data["estimated_time_sec"],
            "progress_m": 0.0,
            "off_route_count": 0,
            "status": "NAVIGATING"
        }

def get_route():
    with _lock:
        return _session["route"]

def update_state(**kwargs):
    with _lock:
        if _session["route"]:
            _session["route"].update(kwargs)

def clear_route():
    with _lock:
        _session["route"] = dict()