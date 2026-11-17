import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from pydantic import ValidationError
import json
import os
from queue import Queue
from threading import Thread

from route import RequestData as RouteRequest, get_route_points
from location import RequestData as LocationRequest, get_location
from navigation_session import get_route

from dotenv import load_dotenv # env 읽는 용
load_dotenv()

BROKER_HOST = os.getenv("MQTT_BROKER_HOST", "127.0.0.1")
BROKER_PORT = int(os.getenv("MQTT_BROKER_PORT", "1883"))

TOPICS = {
    "request/route": (RouteRequest, get_route_points, "response/route"),
    "request/location": (LocationRequest, get_location, "response/location"),
    "request/route/get": (None, lambda _: get_route(), "response/route/get"),
}

work_queue = Queue()

def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code != 0:
        print(f"MQTT 연결 실패: {reason_code}")
        return

    print("MQTT 브로커 연결 성공")
    for topic in TOPICS:
        client.subscribe(topic, qos=1)
        print(f"구독: {topic}")


def on_message(client, userdata, msg):
    print("수신 Topic:", msg.topic)
    print("수신 Payload:", msg.payload.decode("utf-8"))
    work_queue.put((msg.topic, bytes(msg.payload)))

def process_messages(client):
    while True:
        topic, payload = work_queue.get()
        # 생성된 경로 조회
        if topic == "request/route/get":
            route = get_route()

            client.publish(
                "response/route/get",
                json.dumps(route, ensure_ascii=False),
                qos=1
            )

            work_queue.task_done()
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
            # TMAP 등 외부 서비스 오류도 MQTT 응답으로 반환
            print(f"처리 오류 ({topic}): {exc}")
            response = {"status": "ERROR", "error": "서버에서 요청을 처리하지 못했습니다."}

        if request_id is not None:
            response["request_id"] = request_id

        info = client.publish(
            response_topic,
            json.dumps(response, ensure_ascii=False),
            qos=1,
            retain=False,
        )
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            print(f"응답 발행 실패 ({response_topic}): {info.rc}")
        
        # OFFROUTE 발생 시 자동 경로 재탐색
        if topic == "request/location" and response.get("status") == "OFFROUTE":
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

                client.publish(
                    "response/route",
                    json.dumps(route_response, ensure_ascii=False),
                    qos=1,
                    retain=False,
                )

            except Exception as exc:
                print(f"자동 재탐색 실패: {exc}")
        
        work_queue.task_done()

def main():
    client = mqtt.Client(callback_api_version=CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message

    Thread(target=process_messages, args=(client,), daemon=True).start()
    client.connect(BROKER_HOST, BROKER_PORT, keepalive=60)
    try:
        client.loop_forever()
    except KeyboardInterrupt:
        print("MQTT 종료")
    finally:
        client.disconnect()

if __name__ == "__main__":
    main()