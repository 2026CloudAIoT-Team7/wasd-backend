import json

import requests


# 서버 주소와 출발지/목적지 좌표를 변경해서 사용하세요.
URL = "http://127.0.0.1:8000/route"
PAYLOAD = {
    "current": {
        "latitude": 37.561590999574236,
        "longitude": 126.99696349525492,
    },
    "destination": {
        "latitude": 37.56216145788358,
        "longitude": 126.9956203528817,
    },
}


def main():
    try:
        response = requests.post(URL, json=PAYLOAD, timeout=30)
        response.raise_for_status()
    except requests.ConnectionError:
        print("서버에 연결할 수 없습니다. main.py 서버 실행 여부와 URL을 확인하세요.")
        return 1
    except requests.Timeout:
        print("요청 시간이 초과되었습니다.")
        return 1
    except requests.RequestException as exc:
        print(f"요청 오류: {exc}")
        return 1

    try:
        result = response.json()
    except ValueError:
        print("서버가 JSON 형식이 아닌 응답을 반환했습니다.")
        print(response.text)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
