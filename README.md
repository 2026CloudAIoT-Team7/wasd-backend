# 코드 상세 및 테스트 방법

mqtt 방식 : mqtt over TCP(Websocket 사용X, 웹브라우저 모니터링 만들지 않는 이상 필요없음)
notion api 명세 페이지에 tmap api key 넣어놨습니다.

## 코드 상세

### main.py - mqtt 통신 관리
- Mosquitto 브로커에 연결하고 request/route, request/location Topic 구독
- MQTT 메시지 수신 시 작업 큐에 등록
- JSON 데이터를 Pydantic 모델로 검증한 후 해당 처리 함수 호출
- 처리 결과를 response/route 또는 response/location Topic으로 발행
- 요청 처리 중 발생한 오류는 MQTT 오류 응답으로 반환

### route.py - 보행 경로 탐색
- 출발지와 목적지의 위도·경도 수신
- TMAP 보행자 경로 탐색 API 호출
- 반환된 경로 좌표와 안내 지점 정보 추출
- 경로 좌표를 순서대로 정리하고 중복 좌표 제거
- navigation_session.py를 통해 경로 및 안내 정보 저장
- 총 이동 거리, 예상 소요 시간, 경로 좌표 반환

### location.py — 실시간 위치 및 경로 상태 판단
- 현재 GPS 위치와 방향, 타임스탬프 수신
- 저장된 경로를 조회하고 현재 위치를 경로에 매칭
- 목적지 5m 이내이면서 경로 마지막 15m 구간에 도달하면 ARRIVED 반환 및 세션 종료
- 경로에서 10m 이상 벗어난 상태가 3회 연속 발생하면 OFFROUTE 반환
- 정상 이동 시 진행 거리와 내비게이션 상태 갱신
- 다음 안내 지점, 남은 거리 및 NAVIGATING 상태 반환

### navigation_session.py — 내비게이션 세션 관리
- save_route(): 탐색된 경로와 초기 내비게이션 상태 저장
- get_route(): 현재 저장된 경로 정보 조회
- update_state(): 이동 진행 거리, 경로 이탈 횟수, 상태 갱신
- clear_route(): 목적지 도착 시 경로 및 상태 초기화

## request/response 형식

### Route 요청 - topic : request/route

```json
{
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

### Location 요청 - topic : request/location
```json
{
  "latitude": 37.4905,
  "longitude": 126.9546,
  "heading": 0.0,
  "timestamp": "2026-11-17T20:21:34+09:00",
  "request_id": "loc-001"
}
```

## 한계점/참고

- 다중 사용자 미지원(단일 사용자 세션만 지원)
- 내비게이션 상태를 메모리에 저장하므로 서버 재시작 시 초기화됨
- MQTT 연결 장애 시 메시지 복구 및 재연결 동작 검증 필요
- GPS 측정 오차에 따른 경로 매칭 정확도 검증 필요
- 실제 보행 환경에서의 경로 이탈 및 도착 판정 검증 필요

## 테스트 실행 코드 - powershell에서 실행

테스트 시 mosquitto 설치 필요함

### terminal 1 : 요청/응답 상세 내용 확인

```powershell
& "C:\Program Files\mosquitto\mosquitto_sub.exe" -h 127.0.0.1 -p 1883 -t "#" -v
```

### terminal 2 : 메인 코드 실행

- 1. 환경변수 설정

```powershell
Get-Content .env | ForEach-Object {
    if ($_ -match '^\s*([^#=\s]+)\s*=\s*(.*)$') {
        $name = $matches[1]
        $value = $matches[2].Trim().Trim('"').Trim("'")
        [Environment]::SetEnvironmentVariable($name, $value, 'Process')
    }
}
```

- 2. 실행

```powershell
python main.py
```

### terminal 3 : request/route 요청 후 terminal 1에서 결과 확인

- 0. 추천 순서 : 1 -> 3 -> 2 -> 4 -> 2

- 1. route 요청

```powershell
& "C:\Program Files\mosquitto\mosquitto_pub.exe" `
-h 127.0.0.1 -p 1883 `
-t "request/route" -f ".\test-json\route-test.json" -q 1
```

- 2. route 확인

```powershell
& "C:\Program Files\mosquitto\mosquitto_pub.exe" `
    -h 127.0.0.1 -p 1883 `
    -t "request/route/get" -n -q 1
```

- 3. onroute/offroute 확인

```powershell
New-Item -ItemType Directory -Force -Path ".\test-json" | Out-Null

function Send-Location($name, $lat, $lon) {
    $data = @{
        latitude = $lat
        longitude = $lon
        heading = 0.0
        timestamp = (Get-Date).ToString("o")
        request_id = $name
    }

    $file = Join-Path (Get-Location).Path "test-json\$name.json"

    [System.IO.File]::WriteAllText(
        $file,
        ($data | ConvertTo-Json -Compress),
        [System.Text.UTF8Encoding]::new($false)
    )

    & "C:\Program Files\mosquitto\mosquitto_pub.exe" `
        -h 127.0.0.1 -p 1883 `
        -t "request/location" -f $file -q 1
}

Send-Location "location-mid" 37.490543643871284 126.95467811567949

1..3 | ForEach-Object {
    Send-Location "location-offroute-$_" 37.488 126.958
    Start-Sleep -Milliseconds 500
}
```

offroute 시 경로 생성 필요

- 4. 도착 확인

```powershell
& "C:\Program Files\mosquitto\mosquitto_pub.exe" `
-h 127.0.0.1 -p 1883 `
-t "request/location" -f ".\test-json\location-arrived.json" -q 1
```
