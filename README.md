# NavigationCloud — RabbitMQ STOMP

클라우드 보행 내비게이션 모듈의 코드 구성과 RabbitMQ STOMP 실행·테스트 방법입니다.

- **통신:** RabbitMQ + STOMP (Python: STOMP over TCP, 기본 포트 `61613`)
- **브로커:** RabbitMQ (`rabbitmq_stomp` 플러그인)
- **선택 사항:** 다른 클라이언트에서 STOMP over WebSocket을 사용한다면 `rabbitmq_web_stomp` 및 `15674` 포트 사용

## 코드 상세

### main.py — RabbitMQ STOMP 통신 관리

- RabbitMQ STOMP 브로커에 접속하고 `/queue/route`, `/queue/location`, `/queue/route.get`을 구독
- STOMP `MESSAGE` 수신 시 요청을 작업 큐에 등록하고, 처리 성공 시 `ACK` 전송
- 수신한 JSON 본문을 Pydantic 요청 모델로 검증하고 `route.py` 또는 `location.py`의 처리 함수 호출
- 처리 결과를 `/topic/route`, `/topic/location`, `/topic/route.get`에 STOMP `SEND`로 전송
- 경로 이탈 확정(`OFFROUTE`) 시 현재 위치에서 기존 목적지까지 자동 재탐색 후 `/topic/route`에 새 경로 발행
- 유효성 검사 및 처리 중 발생한 오류를 JSON 오류 응답으로 전송

### route.py — 보행 경로 탐색

- 출발지와 목적지의 위도·경도 수신
- TMAP 보행자 경로 탐색 API 호출
- 반환된 경로 좌표와 안내 지점 정보 추출
- 경로 좌표를 순서대로 정리하고 중복 좌표 제거
- `navigation_session.py`를 통해 경로 및 안내 정보 저장
- 총 이동 거리, 예상 소요 시간, 경로 좌표 반환

### location.py — 실시간 위치 및 경로 상태 판단

- 현재 GPS 위치와 방향, 타임스탬프 수신
- 저장된 경로를 조회하고 현재 위치를 경로에 매칭
- 목적지 5m 이내이면서 경로 마지막 15m 구간에 도달하면 `ARRIVED` 반환 및 세션 종료
- 경로에서 10m 이상 벗어난 상태가 3회 연속 발생하면 `OFFROUTE` 반환
- 정상 이동 시 진행 거리와 내비게이션 상태 갱신
- 다음 안내 지점, 남은 거리 및 `NAVIGATING` 상태 반환

### navigation_session.py — 내비게이션 세션 관리

- `save_route()`: 탐색된 경로와 초기 내비게이션 상태 저장
- `get_route()`: 현재 저장된 경로 정보 조회
- `update_state()`: 이동 진행 거리, 경로 이탈 횟수, 상태 갱신
- `clear_route()`: 목적지 도착 시 경로 및 상태 초기화

### stomp_test.py — STOMP 통신 테스트 클라이언트

- `listen`: 응답 Topic을 구독하고 수신한 JSON 출력
- `route`: 파일의 JSON을 경로 생성 요청 Queue로 전송
- `location`: 파일의 JSON을 위치 갱신 요청 Queue로 전송
- `get`: 빈 본문으로 저장된 경로 조회 요청 전송

## STOMP Destination 명세

| 기능 | 요청 (디바이스 → 클라우드) | 응답 (클라우드 → 디바이스) |
| --- | --- | --- |
| 경로 생성 | `/queue/route` | `/topic/route` |
| 위치 갱신 | `/queue/location` | `/topic/location` |
| 저장된 경로 조회 | `/queue/route.get` | `/topic/route.get` |
| 경로 재탐색 | 추가 요청 없음 (`/queue/location`의 이탈 판정으로 시작) | `/topic/location`에 `OFFROUTE` 이후 `/topic/route`에 새 경로 |

- 디바이스는 **응답 Topic을 먼저 구독한 다음** 요청 Queue에 `SEND`해야 결과 수신 가능
- `/topic/` 응답은 모든 subscribe 기기에 배포
- 현재 응답 Topic은 사용자별로 분리하지 않았으므로 여러 기기가 구독하면 다른 기기의 응답도 수신 가능
- MQTT의 `publish()`, `subscribe()`, QoS 설정 대신 STOMP의 `SEND`, `SUBSCRIBE`, `ACK`를 사용

## 요청 JSON 형식

### 1. Route 요청 — `/queue/route`

파일: `test-json/route-test.json`

```json
{
  "request_id": "route-001",
  "current": {
    "latitude": 37.4900,
    "longitude": 126.9500,
    "heading": 0.0
  },
  "destination": {
    "latitude": 37.4950,
    "longitude": 126.9550,
    "heading": 0.0
  }
}
```

| 필드 | 형식 | 필수 | 설명 |
| --- | --- | --- | --- |
| `request_id` | string | 아니요 | 요청·응답 식별자 (`main.py`에서 전달) |
| `current` | object | 예 | 현재 출발 위치 |
| `destination` | object | 예 | 목적지 위치 |
| 각 위치의 `latitude` | float | 예 | 위도 (-90 ~ 90) |
| 각 위치의 `longitude` | float | 예 | 경도 (-180 ~ 180) |
| 각 위치의 `heading` | float 또는 null | 아니요 | 방향 (0 ~ 360도) |

응답 Destination: **`/topic/route`**. 정상 응답의 주요 필드는 `total_distance_m`, `estimated_time_sec`, `route_points`입니다. 재탐색 응답에는 `rerouted: true`가 추가됩니다.

### 2. Location 요청 — `/queue/location`

파일 예시: `test-json/location-mid.json`

```json
{
  "request_id": "location-001",
  "latitude": 37.490543643871284,
  "longitude": 126.95467811567949,
  "heading": 0.0,
  "timestamp": "2026-11-18T15:50:00+09:00"
}
```

| 필드 | 형식 | 필수 | 설명 |
| --- | --- | --- | --- |
| `request_id` | string | 아니요 | 요청·응답 식별자 |
| `latitude` | float | 예 | 현재 GPS 위도 (-90 ~ 90) |
| `longitude` | float | 예 | 현재 GPS 경도 (-180 ~ 180) |
| `heading` | float 또는 null | 아니요 | 현재 방향 (0 ~ 360도) |
| `timestamp` | string | 예 | 위치 측정 시각 (ISO 8601 형식 권장) |

응답 Destination: **`/topic/location`**. `status`는 `NAVIGATING`, `OFFROUTE`, `ARRIVED` 중 하나이고, `remaining_distance_m` 및 정상 이동 시 `next_instruction`이 포함될 수 있습니다.

예시(값은 실제 계산 결과에 따라 달라짐):

```json
{
  "request_id": "location-001",
  "status": "NAVIGATING",
  "remaining_distance_m": 550.0,
  "next_instruction": {
    "type": "TURN_LEFT",
    "distance_m": 30.0
  }
}
```

### 3. 저장된 경로 조회 — `/queue/route.get`

- 요청 본문은 **빈 문자열**입니다. JSON 파일이 필요하지 않습니다.
- 응답 Destination: `/topic/route.get`
- 응답에는 `route_points`, `instructions`, `destination`, `total_distance_m`, `estimated_time_sec`, `progress_m`, `off_route_count`, `status` 등이 포함됩니다.
- 도착 후 `clear_route()`가 실행되었다면 빈 객체 `{}`가 반환됩니다.

## 실행 및 테스트 — Windows PowerShell

테스트에는 **RabbitMQ + STOMP**를 사용합니다. Mosquitto는 설치하거나 실행할 필요가 없습니다. 명령어는 프로젝트 루트에서 실행합니다.

### 1. 초기 환경 설정 (최초 1회)

Docker Desktop 실행 후:

```powershell
# .env 파일이 없을 때만 복사
Copy-Item .env_example .env

# .env에서 TMAP_APP_KEY, RABBITMQ_PASSWORD 값 설정
python -m pip install -r requirements.txt

# RabbitMQ 실행 (STOMP TCP: 61613 / 관리 화면: 15672)
docker compose -f docker-compose.rabbitmq.yml up -d
```

`.env` 예시:
**TMAP_APP_KEY는 api 명세 최상단에 있습니다.**

```dotenv
TMAP_APP_KEY=your_tmap_api_key
RABBITMQ_HOST=127.0.0.1
RABBITMQ_PORT=61613
RABBITMQ_USER=aiot
RABBITMQ_PASSWORD=your_rabbitmq_password
```

- RabbitMQ 관리 화면: http://127.0.0.1:15672/
- Docker Compose의 포트 바인딩은 로컬 접속용으로, 다른 기기에서 접근하려면 포트 노출, 방화벽과 인증·암호화 설정이 필요

### 2. Terminal 1 — 클라우드 서버 실행

```powershell
python main.py
```

클라우드는 `/queue/route`, `/queue/location`, `/queue/route.get`을 구독

### 3. Terminal 2 — 응답 수신 (요청 전에 실행)

```powershell
python stomp_test.py listen
```

`/topic/route`, `/topic/location`, `/topic/route.get` 응답 메시지 출력

### 4. Terminal 3 — 요청 전송

권장 순서: **경로 생성 → 경로 조회 → 정상 위치 → 이탈 3회 → 자동 재탐색 확인 → 도착 → 세션 삭제 확인**

**① Route 생성**

```powershell
python stomp_test.py route .\test-json\route-test.json
```

**② 현재 저장된 경로 조회**

```powershell
python stomp_test.py get
```

**③ 정상 경로 중간 위치 확인**

```powershell
python stomp_test.py location .\test-json\location-mid.json
```

**④ 경로 이탈 3회 확인 (자동 재탐색)**

```powershell
python stomp_test.py location .\test-json\location-offroute-1.json
python stomp_test.py location .\test-json\location-offroute-2.json
python stomp_test.py location .\test-json\location-offroute-3.json
```

3회 연속 이탈이 확정되면 `/topic/location`에 `OFFROUTE`가 전달되고, 새 경로 탐색에 성공하면 `/topic/route`에 `rerouted: true`가 포함된 결과가 전달 -> 이후 `get`으로 새 경로를 조회할 수 있습니다.

**⑤ 목적지 도착 및 세션 종료 확인**

```powershell
python stomp_test.py location .\test-json\location-arrived.json
python stomp_test.py get
```

`ARRIVED` 판정 시 경로 세션이 초기화됩니다. 현재 저장된 경로가 없다면 먼저 `route` 요청으로 생성해야 합니다.

### 5. stomp_test.py 명령어 설명

| 명령어 | 역할 | STOMP Destination |
| --- | --- | --- |
| `python stomp_test.py listen` | 경로·위치·경로 조회 응답 구독 및 출력 | `/topic/route`, `/topic/location`, `/topic/route.get` |
| `python stomp_test.py route <파일>` | JSON 파일을 이용한 경로 생성 요청 | `/queue/route` |
| `python stomp_test.py location <파일>` | JSON 파일을 이용한 위치 갱신 요청 | `/queue/location` |
| `python stomp_test.py get` | 현재 저장된 경로 조회 (본문 없음) | `/queue/route.get` |

- `route`와 `location` 명령은 JSON 파일 내용을 STOMP 메시지 본문으로 보냅니다.
- `listen`은 Topic을 구독하는 수신 전용 모드이므로 **요청 전에 실행**해야 합니다.
- `전송 확인` 로그는 브로커가 메시지를 수신했다는 의미이지 TMAP 경로 탐색 성공을 의미하지 않습니다. 결과는 `listen`에서 확인합니다.
- **클라이언트와 서버의 Destination 설정이 반드시 일치해야 합니다.** 특히 `location-offroute-1.json`은 `/queue/route`가 아니라 `/queue/location`으로 보내야 합니다.

## 한계점 / 참고

- 다중 사용자 미지원 (단일 사용자 세션만 지원)
- 내비게이션 상태를 메모리에 저장하므로 서버 재시작 시 초기화됨
- STOMP 연결 장애 시 메시지 복구, 재연결 및 중복 처리 동작의 추가 검증 필요
- `/topic/` 응답은 구독자가 없으면 일반적으로 전달되지 않으며 사용자별 분리도 없음
- GPS 측정 오차에 따른 경로 매칭 정확도 검증 필요
- 실제 보행 환경에서 경로 이탈 및 도착 판정 검증 필요

## REST API

프로젝트 루트에서 `requirements.txt`의 패키지를 설치하고 `python -u rest_api.py`를 실행합니다.
기본 주소는 `http://127.0.0.1:8000`이며 `REST_HOST`와 `REST_PORT`로 변경할 수 있습니다.
경로 및 위치 API는 기존 내비게이션 서버와 RabbitMQ를 사용합니다.

### 목적지 검색

`GET /destination/search`는 아래 쿼리 파라미터를 받습니다. TMAP 장소 통합 검색에서
검색어에 맞는 장소를 현재 위치에서 가까운 순으로 반환합니다. 게이트웨이의 `TMAP_APP_KEY`를 사용하며
목적지 검색은 RabbitMQ 연결 없이 호출할 수 있습니다.

| 파라미터 | 타입 | 조건 |
| --- | --- | --- |
| `search_query` | 문자열 | 필수, 공백만 입력할 수 없음 |
| `top_k` | 정수 | 선택, 기본값 3, 범위 1~5 |
| `current_latitude` | 실수 | 필수, WGS84 위도 -90~90 |
| `current_longitude` | 실수 | 필수, WGS84 경도 -180~180 |

```bash
curl -G 'http://127.0.0.1:8000/destination/search' \
  --data-urlencode 'search_query=숭실대학교' \
  --data-urlencode 'current_latitude=37.4963' \
  --data-urlencode 'current_longitude=126.9574'
```

응답은 `{"search_results": [...]}` 형식입니다. 각 항목에는 TMAP 장소 ID인
`place_id`, 장소명 `name`, 주소 `address`, WGS84 좌표 `latitude`와 `longitude`가 있습니다.
도로명 주소를 우선 사용하며, 도로명 주소가 비어 있으면 지번 주소를 사용합니다.

검색 결과가 없으면 HTTP `200`과 `{"search_results":[]}`를 반환합니다.
잘못된 쿼리 인코딩은 `400`, 누락되거나 잘못된 필드 값은 `422`, 앱 키 미설정은 `503`,
TMAP 연결 또는 응답 오류는 `502`, 시간 초과는 `504`로 반환합니다.
