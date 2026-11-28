"""Focused gateway checks; no real broker or external API calls."""
import http.client
import json
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import requests

import rest_api


class FakeConnection:
    """Confirm receipt ordering and return a correlated broker reply."""
    def __init__(self, *args, **kwargs):
        self.calls = []
        self.listener: rest_api.ReplyListener
        self.subscribed = False
        self.closed = False
        self.response = None

    def set_listener(self, name, listener):
        self.listener = listener

    def connect(self, user, password, wait):
        self.calls.append(("connect", wait))
        self.listener.on_connected(SimpleNamespace(headers={}))

    def subscribe(self, **kwargs):
        self.calls.append(("subscribe", kwargs))
        self.subscribed = True
        self.listener.on_receipt(SimpleNamespace(headers={"receipt-id": kwargs["headers"]["receipt"]}))

    def send(self, **kwargs):
        self.calls.append(("send", kwargs))
        assert self.subscribed
        if kwargs["body"]:
            request = json.loads(kwargs["body"])
            # An unrelated subscriber response must not satisfy this request.
            self.listener.on_message(SimpleNamespace(headers={"destination": self.listener.destination},
                                                     body=json.dumps({"request_id": "somebody-else"})))
            response = {"request_id": request["request_id"], "status": "NAVIGATING"}
        else:
            response = {}
        self.listener.on_message(SimpleNamespace(headers={"destination": self.listener.destination},
                                                 body=json.dumps(self.response if self.response is not None else response)))

    def disconnect(self):
        self.closed = True
        self.listener.on_disconnected()


class BridgeTests(unittest.TestCase):
    def test_route_mapping_receipt_and_correlation(self):
        connection = FakeConnection()
        factory = Mock(return_value=connection)
        bridge = rest_api.StompBridge(connection_factory=factory)
        result = bridge.request("route", {"current": {"latitude": 1}}, "route-test")
        self.assertEqual(result["request_id"], "route-test")
        self.assertEqual(connection.calls[0], ("connect", False))
        self.assertEqual(connection.calls[1][1]["destination"], "/topic/route")
        self.assertEqual(connection.calls[2][1]["destination"], "/queue/route")
        wire_id = json.loads(connection.calls[2][1]["body"])["request_id"]
        self.assertNotEqual(wire_id, "route-test")
        self.assertRegex(wire_id, r"^[0-9a-f]{32}$")
        self.assertTrue(connection.closed)

    def test_retry_same_http_id_ignores_late_reply_from_timed_out_attempt(self):
        first, retry = FakeConnection(), FakeConnection()
        # The backend accepts the first request but its reply arrives too late.
        first.send = lambda **kwargs: first.calls.append(("send", kwargs))
        bridge = rest_api.StompBridge(timeout=0.02, connection_factory=Mock(side_effect=[first, retry]))
        caller_id = "same-http-request"
        with self.assertRaises(rest_api.BackendTimeout):
            bridge.request("route", {"current": {"latitude": 1}}, caller_id)
        first_wire_id = json.loads(first.calls[2][1]["body"])["request_id"]
        original_send = retry.send

        def send_after_late_reply(**kwargs):
            retry.listener.on_message(SimpleNamespace(
                headers={"destination": "/topic/route"},
                body=json.dumps({"request_id": first_wire_id, "status": "STALE"}),
            ))
            self.assertIsNone(retry.listener.result, "Delayed prior-attempt reply must be ignored")
            original_send(**kwargs)

        retry.send = send_after_late_reply
        bridge.timeout = 1
        result = bridge.request("route", {"current": {"latitude": 1}}, caller_id)
        retry_wire_id = json.loads(retry.calls[2][1]["body"])["request_id"]
        self.assertNotEqual(first_wire_id, retry_wire_id)
        self.assertNotEqual(retry_wire_id, caller_id)
        self.assertEqual(result, {"request_id": caller_id, "status": "NAVIGATING"})

    def test_get_mapping_and_empty_body(self):
        connection = FakeConnection()
        result = rest_api.StompBridge(connection_factory=lambda *a, **k: connection).request("get", None, "get-test")
        self.assertEqual(result, {})
        self.assertEqual(connection.calls[1][1]["destination"], "/topic/route.get")
        self.assertEqual(connection.calls[2][1]["destination"], "/queue/route.get")
        self.assertEqual(connection.calls[2][1]["body"], "")

    def test_connection_failure_is_generic_and_releases_lock(self):
        factory = Mock(side_effect=RuntimeError("secret-password"))
        bridge = rest_api.StompBridge(connection_factory=factory)
        with self.assertRaises(rest_api.BackendUnavailable) as result:
            bridge.request("get", None, "test")
        self.assertNotIn("secret-password", str(result.exception))
        self.assertTrue(bridge.lock.acquire(blocking=False))
        bridge.lock.release()

    def test_subscription_receipt_is_required(self):
        connection = FakeConnection()
        connection.subscribe = lambda **kwargs: None
        bridge = rest_api.StompBridge(timeout=0.02, connection_factory=lambda *a, **k: connection)
        with self.assertRaises(rest_api.BackendTimeout):
            bridge.request("get", None, "test")
        self.assertFalse(any(name == "send" for name, args in connection.calls))
        self.assertTrue(connection.closed)

    def test_listener_reports_disconnect_without_waiting_for_timeout(self):
        listener = rest_api.ReplyListener("/topic/route", "test", "receipt", True)
        listener.on_disconnected()
        started = time.monotonic()
        with self.assertRaises(rest_api.BackendUnavailable):
            listener.wait("result", time.monotonic() + 10)
        self.assertLess(time.monotonic() - started, 0.1)

    def test_non_object_backend_reply_is_rejected(self):
        listener = rest_api.ReplyListener("/topic/route", "test", "receipt", True)
        listener.on_message(SimpleNamespace(headers={"destination": "/topic/route"}, body="[]"))
        with self.assertRaises(rest_api.BackendUnavailable):
            listener.wait("result", time.monotonic() + 1)

    def test_deeply_nested_backend_reply_reports_failure(self):
        listener = rest_api.ReplyListener("/topic/route", "test", "receipt", True)
        listener.on_message(SimpleNamespace(headers={"destination": "/topic/route"},
                                             body="[" * 2000 + "0" + "]" * 2000))
        with self.assertRaises(rest_api.BackendUnavailable):
            listener.wait("result", time.monotonic() + 1)


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bridge = Mock()
        cls.server = rest_api.GatewayServer(("127.0.0.1", 0), bridge=cls.bridge)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.bridge.reset_mock()
        self.bridge.request.side_effect = None
        self.bridge.request.return_value = {}

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read()), dict(response.getheaders())
        finally:
            connection.close()

    def post(self, path, data):
        return self.request("POST", path, json.dumps(data), {"Content-Type": "application/json"})

    def route(self):
        return {"request_id": "http-test", "current": {"latitude": 37.49, "longitude": 126.95},
                "destination": {"latitude": 37.495, "longitude": 126.955}}

    def test_root_and_unknown_endpoint(self):
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("POST /route", body["endpoints"])
        status, body, _ = self.request("GET", "/missing")
        self.assertEqual(status, 404)
        self.bridge.request.assert_not_called()

    def test_health_checks_backend_and_exposes_no_key(self):
        with patch.dict(rest_api.os.environ, {"TMAP_APP_KEY": ""}):
            status, body, headers = self.request("GET", "/health", headers={"X-Request-ID": "health-test"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["navigationcloud"], "reachable")
        self.assertFalse(body["tmap_api_key_configured"])
        self.assertEqual(headers["X-Request-ID"], "health-test")
        self.bridge.request.assert_called_once_with("get", None, "health-test")

    def test_route_get_preserves_session_response(self):
        status, body, headers = self.request("GET", "/route")
        self.assertEqual((status, body), (200, {}))
        self.assertIn("X-Request-ID", headers)

    def test_route_post_validation_and_request_id(self):
        self.bridge.request.return_value = {"request_id": "http-test", "route_points": []}
        status, _, headers = self.post("/route", self.route())
        self.assertEqual(status, 200)
        action, payload, request_id = self.bridge.request.call_args.args
        self.assertEqual(action, "route")
        self.assertEqual(payload["current"]["latitude"], 37.49)
        self.assertEqual(request_id, "http-test")
        self.assertEqual(headers["X-Request-ID"], "http-test")

    def test_missing_key_and_missing_session_statuses(self):
        self.bridge.request.return_value = {"status": "ERROR", "error": "TMAP_APP_KEY 환경 변수가 설정되지 않았습니다.", "request_id": "http-test"}
        self.assertEqual(self.post("/route", self.route())[0], 503)
        self.bridge.request.return_value = {"status": "ERROR", "error": "경로가 없습니다. route를 먼저 호출하세요."}
        status, _, _ = self.post("/location", {"latitude": 37.49, "longitude": 126.95, "timestamp": "2026-11-19T12:00:00+09:00"})
        self.assertEqual(status, 409)
        self.assertEqual(self.bridge.request.call_args.args[0], "location")

    def test_invalid_coordinates_are_not_forwarded(self):
        route = self.route()
        route["current"]["latitude"] = 1000
        status, body, _ = self.post("/route", route)
        self.assertEqual(status, 422)
        self.assertEqual(body["details"][0]["field"], "current.latitude")
        self.assertNotIn("input", body["details"][0])
        self.bridge.request.assert_not_called()

    def test_malformed_json_and_non_object_and_nan(self):
        for value in ("bad-json", "[]", '{"latitude": NaN}', "[" * 2000 + "0" + "]" * 2000):
            with self.subTest(value=value):
                status, _, _ = self.request("POST", "/route", value, {"Content-Type": "application/json"})
                self.assertEqual(status, 400)
        self.bridge.request.assert_not_called()

    def test_oversized_body_is_rejected_before_reading(self):
        status, _, _ = self.request("POST", "/route", b"x", {"Content-Type": "application/json", "Content-Length": str(rest_api.MAX_BODY_BYTES + 1)})
        self.assertEqual(status, 413)
        self.bridge.request.assert_not_called()

    def test_content_type_and_request_id_validation(self):
        self.assertEqual(self.request("POST", "/route", "{}", {"Content-Type": "text/plain"})[0], 415)
        route = self.route()
        route["request_id"] = "untrusted\nlog-line"
        self.assertEqual(self.post("/route", route)[0], 422)
        self.bridge.request.assert_not_called()

    def test_backend_timeout_and_failure_have_generic_errors(self):
        for exception, expected in ((rest_api.BackendTimeout("secret"), 504), (rest_api.BackendUnavailable("secret"), 502)):
            with self.subTest(expected=expected):
                self.bridge.request.side_effect = exception
                status, body, _ = self.request("GET", "/health")
                self.assertEqual(status, expected)
                self.assertNotIn("secret", json.dumps(body))

    def search(self, **updates):
        fields = {"search_query": " 숭실대학교 ", "current_latitude": 37.4963,
                  "current_longitude": 126.9574}
        fields.update(updates)
        return self.request("GET", "/destination/search?" + urlencode(fields, doseq=True))

    @patch.dict(rest_api.os.environ, {"TMAP_APP_KEY": "test-key"})
    @patch("destination_search.requests.get")
    def test_destination_search_maps_and_limits_results(self, upstream):
        poi = {"id": "01", "name": "숭실대학교", "noorLat": "37.496", "noorLon": "126.9537",
               "newAddressList": {"newAddress": [{"fullAddressRoad": "서울특별시 동작구 상도로 369"}]}}
        station = {"id": "02", "name": "숭실대입구역", "noorLat": "37.4961", "noorLon": "126.9538",
                   "upperAddrName": "서울", "middleAddrName": "동작구", "lowerAddrName": "상도동",
                   "firstNo": "5", "secondNo": "2"}
        upstream.return_value.status_code = 200
        upstream.return_value.json.return_value = {
            "searchPoiInfo": {"totalCount": "4", "pois": {"poi": [
                poi, station, {**poi, "id": "03"}, {**poi, "id": "04"},
            ]}},
        }

        status, body, _ = self.search()
        self.assertEqual(status, 200)
        results = body["search_results"]
        self.assertEqual([item["place_id"] for item in results], ["01", "02", "03"])
        self.assertEqual(results[0], {"place_id": "01", "name": "숭실대학교",
                                     "address": "서울특별시 동작구 상도로 369",
                                     "latitude": 37.496, "longitude": 126.9537})
        self.assertEqual(results[1]["address"], "서울 동작구 상도동 5-2")
        params = upstream.call_args.kwargs["params"]
        self.assertEqual(
            (params["searchKeyword"], params["centerLat"], params["centerLon"],
             params["searchtypCd"], params["count"]),
            ("숭실대학교", 37.4963, 126.9574, "R", 3),
        )
        self.assertEqual(upstream.call_args.kwargs["headers"]["appKey"], "test-key")
        self.assertEqual(len(self.search(top_k=1)[1]["search_results"]), 1)
        self.assertEqual(upstream.call_args.kwargs["params"]["count"], 1)
        self.assertEqual(self.search(top_k=5)[0], 200)
        self.bridge.request.assert_not_called()

    @patch("destination_search.requests.get")
    def test_destination_search_validates_query_parameters(self, upstream):
        for fields in ({"top_k": 0}, {"top_k": 6}, {"top_k": 1.0},
                       {"top_k": [1, 2]}, {"current_latitude": 91},
                       {"current_longitude": "NaN"}, {"current_longitude": "inf"},
                       {"search_query": "  "}, {"current_latitude": []}):
            with self.subTest(fields=fields):
                self.assertEqual(self.search(**fields)[0], 422)
        self.assertEqual(self.request("GET", "/destination/search?search_query=%FF")[0], 400)
        upstream.assert_not_called()

    @patch.dict(rest_api.os.environ, {"TMAP_APP_KEY": "test-key"})
    @patch("destination_search.requests.get")
    def test_destination_search_empty_results_and_upstream_errors(self, upstream):
        response = upstream.return_value
        response.status_code = 204
        self.assertEqual(self.search()[:2], (200, {"search_results": []}))
        response.status_code = 200
        response.json.return_value = {"searchPoiInfo": {"totalCount": "0"}}
        self.assertEqual(self.search()[:2], (200, {"search_results": []}))
        response.json.return_value = {"searchPoiInfo": None}
        self.assertEqual(self.search()[0], 502)
        response.status_code = 403
        self.assertEqual(self.search()[0], 502)
        for error, expected in ((requests.ConnectionError("secret"), 502),
                                (requests.Timeout("secret"), 504)):
            upstream.side_effect = error
            status, body, _ = self.search()
            self.assertEqual(status, expected)
            self.assertNotIn("secret", json.dumps(body))

    @patch.dict(rest_api.os.environ, {"TMAP_APP_KEY": ""})
    def test_destination_search_missing_configuration(self):
        self.assertEqual(self.search()[0], 503)


if __name__ == "__main__":
    unittest.main()
