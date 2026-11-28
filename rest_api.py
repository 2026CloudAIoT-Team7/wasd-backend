"""Small HTTP gateway to the existing single-session NavigationCloud STOMP server.

Run with ``.venv/bin/python -u rest_api.py``. The listener defaults to
127.0.0.1:8000 so an existing reverse proxy or tunnel can publish HTTPS.
"""
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Condition, Lock
from typing import cast
from urllib.parse import parse_qs, urlsplit

import stomp
from dotenv import load_dotenv
from pydantic import ValidationError

from destination_search import (
    DestinationSearchRequest,
    SearchError,
    search_destinations,
)
from location import RequestData as LocationRequest
from route import RequestData as RouteRequest

load_dotenv(Path(__file__).with_name(".env"))

DESTINATIONS = {
    "get": ("/queue/route.get", "/topic/route.get"),
    "route": ("/queue/route", "/topic/route"),
    "location": ("/queue/location", "/topic/location"),
}
MAX_BODY_BYTES = 64 * 1024
REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


class BackendUnavailable(Exception):
    pass


class BackendTimeout(Exception):
    pass


class ReplyListener(stomp.ConnectionListener):
    def __init__(self, destination, request_id, receipt_id, correlate):
        self.destination = destination
        self.request_id = request_id
        self.receipt_id = receipt_id
        self.correlate = correlate
        self.changed = Condition()
        self.connected = False
        self.subscribed = False
        self.result = None
        self.error = False
        self.closing = False

    def _update(self, **values):
        with self.changed:
            for name, value in values.items():
                setattr(self, name, value)
            self.changed.notify_all()

    def on_connected(self, frame):
        self._update(connected=True)

    def on_receipt(self, frame):
        if frame.headers.get("receipt-id") == self.receipt_id:
            self._update(subscribed=True)

    def on_message(self, frame):
        if frame.headers.get("destination") != self.destination:
            return
        try:
            result = json.loads(frame.body)
        except (TypeError, ValueError, RecursionError):
            self._update(error=True)
            return
        if not isinstance(result, dict):
            self._update(error=True)
        elif not self.correlate or result.get("request_id") == self.request_id:
            self._update(result=result)

    def on_error(self, frame):
        self._update(error=True)

    def on_disconnected(self):
        if not self.closing:
            self._update(error=True)

    def wait(self, name, deadline):
        with self.changed:
            ready = self.changed.wait_for(
                lambda: self.error or (getattr(self, name) is not None if name == "result"
                                      else bool(getattr(self, name))),
                timeout=max(0, deadline - time.monotonic()),
            )
            if self.error:
                raise BackendUnavailable("NavigationCloud connection failed")
            if not ready:
                raise BackendTimeout("NavigationCloud response timed out")
            return getattr(self, name)


class StompBridge:
    def __init__(self, timeout=25, connection_factory=None):
        self.timeout = timeout
        self.connection_factory = connection_factory or stomp.Connection12
        # route.get responses have no request ID in the existing backend.
        self.lock = Lock()

    def request(self, action, payload, request_id):
        deadline = time.monotonic() + self.timeout
        if not self.lock.acquire(timeout=self.timeout):
            raise BackendTimeout("NavigationCloud is busy")
        connection = None
        listener = None
        try:
            request_destination, response_destination = DESTINATIONS[action]
            receipt_id = "rest-subscribe-" + uuid.uuid4().hex
            # A caller may retry the same HTTP ID after a timeout. Keep each
            # broker attempt distinct so a delayed earlier reply cannot match.
            wire_request_id = uuid.uuid4().hex if action != "get" else request_id
            listener = ReplyListener(response_destination, wire_request_id, receipt_id, action != "get")
            connection = self.connection_factory(
                [(os.getenv("RABBITMQ_HOST", "127.0.0.1"), int(os.getenv("RABBITMQ_PORT", "61613")))],
                heartbeats=(10000, 10000), vhost="/", timeout=min(5, self.timeout),
                reconnect_attempts_max=1,
            )
            connection.set_listener("rest", listener)
            connection.connect(os.getenv("RABBITMQ_USER", "aiot"),
                               os.getenv("RABBITMQ_PASSWORD", ""), wait=False)
            listener.wait("connected", deadline)
            connection.subscribe(destination=response_destination, id="rest-" + uuid.uuid4().hex,
                                 ack="auto", headers={"receipt": receipt_id})
            listener.wait("subscribed", deadline)
            body = "" if action == "get" else json.dumps({**payload, "request_id": wire_request_id}, ensure_ascii=False)
            connection.send(destination=request_destination, body=body,
                            headers={"content-type": "application/json;charset=utf-8"})
            result = listener.wait("result", deadline)
            return result if action == "get" else {**result, "request_id": request_id}
        except (BackendUnavailable, BackendTimeout):
            raise
        except Exception:
            # Transport exception text can contain broker configuration.
            raise BackendUnavailable("NavigationCloud connection failed") from None
        finally:
            if listener is not None:
                listener.closing = True
            if connection is not None:
                try:
                    connection.disconnect()
                except Exception:
                    pass
            self.lock.release()


def backend_status(result):
    if result.get("status") != "ERROR":
        return 200
    error = str(result.get("error", ""))
    if "TMAP_APP_KEY" in error:
        return 503
    if "경로가 없습니다" in error or "저장된 경로" in error:
        return 409
    return 502


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, bridge=None):
        self.bridge = bridge or StompBridge()
        super().__init__(address, GatewayHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address

    def handle_error(self, request, client_address):
        print(json.dumps({"event": "http_connection_error"}), flush=True)


class GatewayHandler(BaseHTTPRequestHandler):
    server_version = "NavigationCloud"
    sys_version = ""

    def log_message(self, format, *args):
        pass

    def _begin(self):
        self.url = urlsplit(self.path)
        self.api_path = self.url.path
        candidate = self.headers.get("X-Request-ID", "")
        self.request_id = candidate if REQUEST_ID.fullmatch(candidate) else uuid.uuid4().hex

    def _send(self, status, result):
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("X-Request-ID", self.request_id)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        print(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "method": self.command,
                          "path": self.api_path, "status": status, "request_id": self.request_id}), flush=True)

    def _error(self, status, message, **extra):
        self._send(status, {"status": "ERROR", "error": message, "request_id": self.request_id, **extra})

    def _request_backend(self, action, payload=None):
        try:
            return cast(GatewayServer, self.server).bridge.request(action, payload, self.request_id)
        except BackendTimeout:
            self._error(504, "NavigationCloud response timed out")
        except BackendUnavailable:
            self._error(502, "NavigationCloud is unavailable")
        return None

    def _search_destinations(self):
        try:
            fields = parse_qs(
                self.url.query, keep_blank_values=True, errors="strict", max_num_fields=64,
            )
        except ValueError:
            self._error(400, "Invalid query string")
            return

        payload = {}
        for field in DestinationSearchRequest.model_fields:
            if field not in fields:
                continue
            if len(fields[field]) != 1:
                self._error(422, f"{field} must appear once")
                return
            payload[field] = fields[field][0]

        try:
            request = DestinationSearchRequest.model_validate(payload)
        except ValidationError as exc:
            self._validation_error(exc)
            return

        try:
            results = search_destinations(request)
        except SearchError as exc:
            self._error(exc.status, str(exc))
            return
        self._send(200, {"search_results": results})

    def _validation_error(self, exc):
        details = [{"field": ".".join(map(str, error["loc"])), "message": error["msg"]}
                   for error in exc.errors(include_input=False, include_url=False)]
        self._error(422, "Invalid request fields", details=details)

    def do_GET(self):
        self._begin()
        if self.api_path == "/":
            self._send(200, {"service": "NavigationCloud", "endpoints": {
                "GET /health": "Check gateway, broker and navigation server",
                "GET /destination/search": "Search for destinations near the current location",
                "GET /route": "Read the current navigation session",
                "POST /route": "Create a route; requires a TMAP API key",
                "POST /location": "Update the current location",
            }, "request_id": self.request_id})
        elif self.api_path == "/destination/search":
            self._search_destinations()
        elif self.api_path in ("/health", "/route"):
            result = self._request_backend("get")
            if result is None:
                return
            if self.api_path == "/health":
                self._send(200, {"status": "ok", "broker": "connected", "navigationcloud": "reachable",
                                 "tmap_api_key_configured": bool(os.getenv("TMAP_APP_KEY")),
                                 "request_id": self.request_id})
            else:
                self._send(200, result)
        else:
            self._error(404, "Endpoint not found")

    def do_POST(self):
        self._begin()
        if self.api_path not in ("/route", "/location"):
            self._error(404, "Endpoint not found")
            return
        if self.headers.get("Transfer-Encoding"):
            self._error(400, "Transfer-Encoding is not supported")
            return
        lengths = self.headers.get_all("Content-Length", [])
        try:
            if len(lengths) != 1:
                raise ValueError
            length = int(lengths[0])
            if length < 0:
                raise ValueError
        except ValueError:
            self._error(400, "A valid Content-Length is required")
            return
        if length > MAX_BODY_BYTES:
            self._error(413, "JSON body exceeds 65536 bytes")
            return
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            self._error(415, "Content-Type must be application/json")
            return
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            def reject_constant(value):
                raise ValueError
            payload = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
            if not isinstance(payload, dict):
                raise ValueError
        except TimeoutError:
            self._error(408, "Request body timed out")
            return
        except (ValueError, UnicodeDecodeError, RecursionError):
            self._error(400, "Request body must be a JSON object")
            return
        supplied_id = payload.get("request_id")
        if supplied_id is not None:
            if not isinstance(supplied_id, str) or not REQUEST_ID.fullmatch(supplied_id):
                self._error(422, "request_id must contain 1-128 letters, digits, '.', '_', ':' or '-'")
                return
            self.request_id = supplied_id
        model = RouteRequest if self.api_path == "/route" else LocationRequest
        try:
            validated = model.model_validate(payload).model_dump(exclude_none=True)
        except ValidationError as exc:
            self._validation_error(exc)
            return
        result = self._request_backend(self.api_path[1:], validated)
        if result is not None:
            self._send(backend_status(result), result)


def main():
    host = os.getenv("REST_HOST", "127.0.0.1")
    port = int(os.getenv("REST_PORT", "8000"))
    server = GatewayServer((host, port))
    print(json.dumps({"event": "rest_started", "host": host, "port": port}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
