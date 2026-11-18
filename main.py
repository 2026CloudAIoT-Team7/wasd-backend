"""NavigationCloud STOMP consumer (RabbitMQ). Route/location calculations unchanged."""
import json
import os
from queue import Queue
from threading import Event, Thread

import stomp
from pydantic import ValidationError
from dotenv import load_dotenv

from route import RequestData as RouteRequest, get_route_points
from location import RequestData as LocationRequest, get_location
from navigation_session import get_route

load_dotenv()

BROKER_HOST = os.getenv("RABBITMQ_HOST", "127.0.0.1")
BROKER_PORT = int(os.getenv("RABBITMQ_PORT", "61613"))
BROKER_USER = os.getenv("RABBITMQ_USER", "aiot")
BROKER_PASSWORD = os.getenv("RABBITMQ_PASSWORD", "")

# Old MQTT topic names are retained as internal routing keys.
TOPICS = {
    "route": (RouteRequest, get_route_points, "route"),
    "location": (LocationRequest, get_location, "location"),
    "route/get": (None, lambda _: get_route(), "route/get"),
}

# RabbitMQ STOMP destinations: work queues for requests, broadcast topics for responses.
REQUEST_DESTINATIONS = {
    "route": "/queue/route",
    "location": "/queue/location",
    "route/get": "/queue/route.get",
}
RESPONSE_DESTINATIONS = {
    "route": "/topic/route",
    "location": "/topic/location",
    "route/get": "/topic/route.get",
}
DESTINATION_TO_TOPIC = {destination: topic for topic, destination in REQUEST_DESTINATIONS.items()}
work_queue = Queue()


class NavigationListener(stomp.ConnectionListener):
    def __init__(self, client):
        self.client = client

    def on_connected(self, frame):
        print("RabbitMQ STOMP 연결 성공")
        for index, (topic, destination) in enumerate(REQUEST_DESTINATIONS.items()):
            self.client.subscribe(
                destination=destination,
                id=f"nav-{index}",
                ack="client-individual",
                headers={"prefetch-count": "1"},
            )
            print(f"구독: {destination} ({topic})")

    def on_message(self, frame):
        destination = frame.headers.get("destination", "")
        topic = DESTINATION_TO_TOPIC.get(destination)
        if topic is None:
            print(f"알 수 없는 STOMP destination: {destination}")
            return

        payload = frame.body if isinstance(frame.body, bytes) else frame.body.encode("utf-8")
        ack_id = frame.headers.get("ack")
        print("수신 Destination:", destination)
        print("수신 Payload:", payload.decode("utf-8", errors="replace"))
        work_queue.put((topic, payload, ack_id))

    def on_error(self, frame):
        print("RabbitMQ STOMP 오류:", frame.body)

    def on_disconnected(self):
        print("RabbitMQ STOMP 연결 종료")


def send_json(client, topic, data):
    client.send(
        destination=RESPONSE_DESTINATIONS[topic],
        body=json.dumps(data, ensure_ascii=False),
        headers={"content-type": "application/json;charset=utf-8"},
    )


def process_messages(client):
    while True:
        topic, payload, ack_id = work_queue.get()
        succeeded = False
        try:
            # 조회 기능: 기존 세션 데이터 그대로 반환
            if topic == "route/get":
                route = get_route()
                send_json(client, "route/get", route)
                succeeded = True
                continue

            request_id = None
            _, _, response_topic = TOPICS[topic]

            try:
                data = json.loads(payload.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("요청 메시지는 JSON 객체여야 합니다.")

                request_id = data.get("request_id")
                request_model, handler, _ = TOPICS[topic]
                parsed = request_model.model_validate(data)
                result = handler(parsed)
                response = result.model_dump(exclude_none=True)
            except (ValidationError, ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                response = {"status": "ERROR", "error": str(exc)}
            except Exception as exc:
                # TMAP 등 외부 서비스 오류도 STOMP 응답으로 반환
                print(f"처리 오류 ({topic}): {exc}")
                response = {"status": "ERROR", "error": "서버에서 요청을 처리하지 못했습니다."}

            if request_id is not None:
                response["request_id"] = request_id

            send_json(client, response_topic, response)

            # OFFROUTE 발생 시 자동 경로 재탐색 (원본 main.py 처리 순서 유지)
            if topic == "location" and response.get("status") == "OFFROUTE":
                try:
                    # 기존 목적지
                    destination = get_route()["destination"]

                    # 현재 위치에서 목적지까지 재탐색
                    route_request = RouteRequest.model_validate({
                        "current": {
                            "latitude": parsed.latitude,
                            "longitude": parsed.longitude,
                            "heading": parsed.heading,
                        },
                        "destination": destination,
                    })

                    result = get_route_points(route_request)

                    # 새 경로 발행
                    route_response = result.model_dump(exclude_none=True)
                    route_response["rerouted"] = True

                    if request_id is not None:
                        route_response["request_id"] = request_id

                    send_json(client, "route", route_response)

                except Exception as exc:
                    print(f"자동 재탐색 실패: {exc}")

            succeeded = True
        except Exception as exc:
            # Network/send failure: don't ACK; RabbitMQ requeues unacked deliveries after disconnect.
            print(f"STOMP 응답 전송 또는 처리 실패 ({topic}): {exc}")
        finally:
            if succeeded and ack_id:
                try:
                    client.ack(id=ack_id)
                except Exception as exc:
                    print(f"STOMP ACK 실패: {exc}")
            work_queue.task_done()


def main():
    client = stomp.Connection12(
        host_and_ports=[(BROKER_HOST, BROKER_PORT)],
        heartbeats=(10000, 10000),
        vhost="/",
    )
    client.set_listener("navigation", NavigationListener(client))
    Thread(target=process_messages, args=(client,), daemon=True).start()
    client.connect(BROKER_USER, BROKER_PASSWORD, wait=True)
    print(f"STOMP 서버: {BROKER_HOST}:{BROKER_PORT}")
    print("Ctrl+C로 종료")
    try:
        Event().wait()
    except KeyboardInterrupt:
        print("RabbitMQ STOMP 종료")
    finally:
        client.disconnect()


if __name__ == "__main__":
    main()
