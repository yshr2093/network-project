# 스마트 캠퍼스 IoT 서비스 — 네트워크구조및설계 기말 프로젝트

센서 시뮬레이터(sensor-sim v1.3)의 MQTT 데이터를 **수집 · 검증 · 저장**하고, 기기 상태 판정 · 경보 · 환기장치 제어를
REST · SSE · 웹 대시보드로 제공하는 서비스. 모든 구성요소가 `docker compose` 하나로 뜬다.

```
브라우저 ──HTTP :8000 (REST · SSE · 정적 파일)──▶ app (FastAPI + uvicorn) ──SQL──▶ SQLite (/data, 볼륨)
                                                   │  ▲
                                         구독·cmd  ▼  │ 측정값·status·ack
                                               mosquitto :1883 (내부 네트워크 전용, 계정 + ACL)
                                                   ▲
                                                   │ 측정값 · status(LWT) · ack
                                               sim (sensor-sim, 기기 10대)
```

## 실행

Docker Desktop 만 있으면 된다. `.env` 없이 clone 한 그대로 뜬다.

```bash
git clone <이 저장소> final && cd final
docker compose up -d --build
open http://localhost:8000          # 대시보드 (Windows: start http://localhost:8000)
```

| 계정 | 비밀번호 | 할 수 있는 것 |
|---|---|---|
| `viewer` | `viewer-pass` | 조회 (기기 · 측정값 · 경보 · 실시간) |
| `manager` | `manager-pass` | 조회 + 환기장치 켜기/끄기 |

비밀번호를 바꾸려면 `cp .env.example .env` 후 값을 고친다 (`.env` 는 Git 에 올리지 않는다).
바꾸면 `grading.json` 의 계정도 같이 바꾼다. `JWT_SECRET` 을 비워 두면 앱이 시작할 때 무작위 키를 만든다.

시뮬레이터는 실행할 때마다 같은 하루를 처음부터(seq 1 부터) 다시 재생한다. `sim` 만 다시 띄우면 새 메시지의 seq 가 이미 저장된 `(device_id, seq)` 와 겹쳐 계약대로 중복으로 처리되므로(저장 안 됨), 처음부터 다시 보려면 DB 볼륨까지 지우고 띄운다:
`docker compose down -v && docker compose up -d --build` (채점기도 이렇게 한다).

### 학번 바꾸기

학번은 세 곳에 적는다: `compose.yaml` 의 `STUDENT_ID` 기본값(두 군데), `sim.yaml` 의 `student_id`, `grading.json` 의 `student_id`.
ACL 과 앱은 prefix 둘째 칸을 `+` 로 받으므로 고칠 필요가 없다.

## 구성

| 경로 | 내용 |
|---|---|
| `compose.yaml` | mosquitto · sim · app 세 서비스. 호스트에 여는 포트는 app 의 8000 하나 |
| `sim.yaml` | 학번 · 기기 구성 (env 2, co2 2, occupancy 1, door 1, power 2, imu 1, vent 1 = 10대) |
| `grading.json` | 자동 채점용 계정 · 포트 |
| `mosquitto/` | `mosquitto.conf`(익명 금지) · `acl`(계정별 권한) · `entrypoint.sh`(시작할 때 passwd 생성) |
| `sensor-sim/` | 키트의 시뮬레이터 그대로 (수정 금지) |
| `app/` | FastAPI 앱 |
| `AI_LOG.md` | AI Coding Log |
| `grade-report/report.md` | 제출 직전에 돌린 공개 채점 리포트 |

### app/ 구조

| 파일 | 하는 일 |
|---|---|
| `main.py` | 라우트 (`/api/v1/...`), 앱 시작 시 DB · MQTT · 1초 타이머 기동, 정적 파일 mount |
| `bridge.py` | paho-mqtt 2.x 클라이언트. `on_connect` 에서 구독, 수신 콜백 → `hub` |
| `hub.py` | 수신 파이프라인 (검증 → 중복 제거 → 저장 큐 → 경보 → SSE), 기기 상태, 경보 구간 |
| `rules.py` | 계약 4절 입력 검증 · 5절 경보 조건 |
| `store.py` | SQLite (WAL). 쓰기 전용 스레드가 0.1초마다 모아서 커밋 |
| `commands.py` | 환기장치 명령: cmd_id · ack 대기 · state 확인 · Idempotency-Key |
| `sse.py` | SSE 방송 (스레드 → 이벤트 루프는 `call_soon_threadsafe`) |
| `auth.py` | 로그인 · JWT(HS256, 1시간) · 역할 검사 |
| `static/` | 대시보드 (HTML · JS · CSS) |

## API (키트 CONTRACT.md v1.3)

| 메서드 · 경로 | 권한 |
|---|---|
| `GET /api/v1/health` | 없음 |
| `POST /api/v1/auth/login` | 없음 |
| `GET /api/v1/devices` | viewer · manager |
| `GET /api/v1/readings?device_id=&from=&to=&limit=&cursor=` | viewer · manager |
| `GET /api/v1/alerts?from=&to=` | viewer · manager |
| `POST /api/v1/devices/{id}/commands` (+ `Idempotency-Key`) | manager |
| `GET /api/v1/events?token=` (SSE) | viewer · manager |
| `GET /api/v1/info` · `/latest` · `/stats` (계약 밖, 대시보드 · 진단용) | viewer · manager |

자동 문서: http://localhost:8000/docs

```bash
TOKEN=$(curl -s localhost:8000/api/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"manager","password":"manager-pass"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s "localhost:8000/api/v1/devices" -H "Authorization: Bearer $TOKEN"
curl -s "localhost:8000/api/v1/readings?device_id=co2-01&limit=5" -H "Authorization: Bearer $TOKEN"
curl -s -X POST "localhost:8000/api/v1/devices/vent-01/commands" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: demo-1' -d '{"action":"on"}'
curl -sN "localhost:8000/api/v1/events?token=$TOKEN"
```

## 고장 실험 · 점검

```bash
docker compose logs sim | head -20                           # prefix · 방 · 기기 목록
docker compose exec sim simctl fault co2-01 silent -d 60     # 30초 뒤 stale
docker compose exec sim simctl fault power-01 drop -d 45     # 즉시 offline (LWT), 복귀 후 online
docker compose exec sim simctl fault env-01 spike -d 40      # overheat 경보 1건
docker compose exec sim simctl fault vent-01 no-ack -d 60    # 명령 → state_confirmed
docker compose exec sim simctl clear

# 브로커 보안 확인 (설계 문서 캡처 7)
docker compose exec mosquitto mosquitto_sub -t '#' -v                                      # 거부 (익명 금지)
docker compose exec mosquitto mosquitto_sub -u grader -P grader-pass -t 'inu/#' -v -C 3   # 채점용 계정 → 3건 수신
# bridge 가 센서 데이터를 위조 발행 → "Publish 1 failed: Not authorized." (MQTT v5 + QoS 1 이라 거부 사유가 돌아온다)
docker compose exec mosquitto mosquitto_pub -V mqttv5 -q 1 -u bridge -P bridge-dev-pass -t 'inu/s9a44/x/co2/co2-01' -m x
# 같은 계정으로 허용된 명령 토픽은 통과 (출력 없음)
docker compose exec mosquitto mosquitto_pub -V mqttv5 -q 1 -u bridge -P bridge-dev-pass -t 'inu/s9a44/x/vent/vent-01/cmd' -m '{}'
```

mosquitto 2 는 `Denied PUBLISH` 를 debug 수준에서만 로그에 남기므로(이 설정은 notice 까지), 거부는 위처럼 클라이언트 쪽 응답으로 확인한다.

## 자가 채점

```bash
python3 <키트>/grader/grade.py . --sim-dir sensor-sim      # 약 12분, 결과: grade-report/report.md
```

채점기는 키트(https://github.com/brightdaian/network-final-kit, v1.3.1)의 것을 쓴다. 저장소에는 넣지 않았다.
제출 전에는 clone 한 사본으로 한 번 돌린다: `git clone <저장소> /tmp/check && python3 <키트>/grader/grade.py /tmp/check --sim-dir /tmp/check/sensor-sim`
