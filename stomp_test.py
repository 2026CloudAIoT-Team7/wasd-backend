"""Simple STOMP CLI test: python stomp_test.py listen|send|route|get|location ..."""
import json
import os
import sys
from pathlib import Path
from threading import Event

import stomp
from dotenv import load_dotenv

load_dotenv()
HOST = os.getenv("RABBITMQ_HOST", "127.0.0.1")
PORT = int(os.getenv("RABBITMQ_PORT", "61613"))
USER = os.getenv("RABBITMQ_USER", "aiot")
PASSWORD = os.getenv("RABBITMQ_PASSWORD", "")

REQUESTS = {
    "route": "/queue/route",
    "location": "/queue/location",
    "get": "/queue/route.get",
}
RESPONSES = [
    "/topic/route",
    "/topic/location",
    "/topic/route.get",
]


class Listener(stomp.ConnectionListener):
    def __init__(self):
        self.receipt = Event()

    def on_receipt(self, frame):
        if frame.headers.get("receipt-id") == "test-send":
            self.receipt.set()

    def on_message(self, frame):
        print(frame.headers.get("destination", ""), frame.body, flush=True)

    def on_error(self, frame):
        print("STOMP ERROR:", frame.body, flush=True)


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("listen", "route", "location", "get"):
        print("사용법: python stomp_test.py listen | route <json file> | location <json file> | get")
        raise SystemExit(2)

    action = sys.argv[1]
    conn = stomp.Connection12([(HOST, PORT)], heartbeats=(10000, 10000), vhost="/")
    listener = Listener()
    conn.set_listener("test", listener)
    conn.connect(USER, PASSWORD, wait=True)
    try:
        if action == "listen":
            for i, dest in enumerate(RESPONSES):
                conn.subscribe(destination=dest, id=f"test-{i}", ack="auto")
                print("구독:", dest)
            print("대기 중 (Ctrl+C로 종료)")
            Event().wait()
        else:
            destination = REQUESTS[action]
            if action == "get":
                body = ""
            else:
                if len(sys.argv) < 3:
                    raise ValueError("JSON 파일 경로를 지정하세요.")
                body = Path(sys.argv[2]).read_text(encoding="utf-8-sig")
                json.loads(body)  # syntax check only, don't alter request payload
            conn.send(destination=destination, body=body,
                      headers={"content-type": "application/json;charset=utf-8", "receipt": "test-send"})
            # The broker confirms its receipt of this STOMP SEND frame.
            if not listener.receipt.wait(timeout=10):
                raise TimeoutError("RabbitMQ SEND receipt를 받지 못했습니다.")
            print("전송 확인:", destination)
    except KeyboardInterrupt:
        pass
    finally:
        conn.disconnect()


if __name__ == "__main__":
    main()
