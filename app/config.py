"""환경 변수로 받는 설정과 계약(CONTRACT.md)의 고정 숫자.

비밀값은 코드에 적지 않는다. compose.yaml 이 환경 변수로 넣어 준다.
"""
import logging
import os
import secrets

log = logging.getLogger("app")

STUDENT_ID = os.getenv("STUDENT_ID", "")

# ── MQTT (브로커는 내부 네트워크의 서비스 이름으로 찾는다) ──
MQTT_HOST = os.getenv("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER = os.getenv("MQTT_USER", "bridge")
MQTT_PW = os.getenv("MQTT_PW", "")
MQTT_CLIENT_ID = os.getenv("MQTT_CLIENT_ID", "campus-bridge")
# prefix 는 항상 두 칸(inu/s????). 둘째 칸은 + 로 받는다 → 학번이 바뀌어도 코드를 고칠 필요가 없다.
TOPIC_PREFIX = os.getenv("TOPIC_PREFIX", "inu/+").strip("/")

# ── 저장 ──
DB_PATH = os.getenv("DB_PATH", "/data/app.db")

# ── 인증 ──
JWT_SECRET = os.getenv("JWT_SECRET", "")
if not JWT_SECRET:
    # 기본값을 두지 않는다: 비어 있으면 시작할 때마다 새로 만든다 (재시작하면 기존 토큰은 무효)
    JWT_SECRET = secrets.token_urlsafe(48)
    log.info("JWT_SECRET 이 비어 있어 무작위 키를 만들었다")
TOKEN_TTL_S = int(os.getenv("TOKEN_TTL_S", "3600"))
USERS = {
    # 역할 → (아이디, 비밀번호). 비밀번호가 비어 있으면 그 계정은 로그인할 수 없다.
    "viewer": (os.getenv("VIEWER_USER", "viewer"), os.getenv("VIEWER_PW", "")),
    "manager": (os.getenv("MANAGER_USER", "manager"), os.getenv("MANAGER_PW", "")),
}

# ── 계약 3절: 상태 ──
STALE_AFTER_S = {"vent": 90.0, "door": None}   # door 는 stale 판정 안 함
STALE_DEFAULT_S = 30.0

# ── 계약 5절: 경보 ──
EPISODE_MERGE_S = 60.0      # 구간이 끝나고 60초 안에 다시 조건을 만족하면 같은 구간
DOOR_OPEN_LONG_S = 120.0
RESTORE_WINDOW_S = 900.0     # 앱이 다시 시작되면 기기마다 최근 15분 저장분으로 경보 구간 · 중복 기억을 되살린다

# ── 계약 2절: 명령 ──
ACK_WAIT_S = 5.0            # ack 를 먼저 기다리는 시간
CMD_DEADLINE_S = 12.0       # 이 안에 ack 도 state 도 없으면 failed (계약 상한 15초보다 3초 여유)
IDEMPOTENCY_TTL_S = 600.0   # 같은 Idempotency-Key 를 기억하는 시간 (10분)

# ── 실시간 ──
SSE_KEEPALIVE_S = 15.0
SSE_IMU_MIN_GAP_S = 1.0     # imu 는 SSE 로 기기당 1초에 1건만 (화면용)
SSE_QUEUE_MAX = 2000
