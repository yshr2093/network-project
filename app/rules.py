"""계약 4절(입력 검증) · 5절(경보 조건)을 코드로 옮긴 것.

저장 · 경보 · SSE 전에 반드시 이 파일의 parse_message → check_data 를 통과해야 한다.
"""
import json
import math

# 계약 4절 범위표 (양 끝 포함)
RANGES = {
    "temperature": (-40.0, 85.0),
    "humidity": (0.0, 100.0),
    "co2": (0.0, 10000.0),
    "count": (0.0, 1000.0),
    "capacity": (0.0, 1000.0),
    "power": (0.0, 20000.0),
    "energy": (0.0, math.inf),
}
STATES = {"door": ("open", "closed"), "vent": ("on", "off")}
IMU_ACC_MAX = 16.0
IMU_GYRO_MAX = 2000.0

# 기기 종류 → 경보 종류 (vent 는 경보 없음)
ALERT_OF_KIND = {
    "env": "overheat",
    "co2": "co2_high",
    "power": "overload",
    "occupancy": "over_capacity",
    "door": "door_open_long",
    "imu": "fall",
}


def is_num(v) -> bool:
    """JSON 숫자인가. bool 은 int 의 하위형이라 따로 뺀다. NaN · Infinity 도 거른다."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def parse_message(payload: bytes):
    """→ (메시지 dict, None) 또는 (None, 거른 이유)."""
    try:
        m = json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        return None, "not_json"
    if not isinstance(m, dict):
        return None, "not_json"
    for k in ("device_id", "seq", "ts", "data"):
        if k not in m:
            return None, "missing_field"
    if not isinstance(m["data"], dict) or not is_num(m["seq"]) or not is_num(m["ts"]):
        return None, "bad_type"
    return m, None


def check_data(kind: str, data: dict):
    """계약 4절 범위 검사. 통과하면 None, 아니면 거른 이유."""
    for k, v in data.items():
        if k in RANGES:
            if not is_num(v):
                return "bad_type"
            lo, hi = RANGES[k]
            if not lo <= v <= hi:
                return "out_of_range"
    if kind in STATES:
        return None if data.get("state") in STATES[kind] else "bad_state"
    if kind == "imu":
        s = data.get("samples")
        if not isinstance(s, list) or not s:
            return "bad_imu"
        for row in s:
            if not isinstance(row, list) or len(row) != 6 or not all(is_num(x) for x in row):
                return "bad_imu"
            if any(abs(x) > IMU_ACC_MAX for x in row[:3]) or any(abs(x) > IMU_GYRO_MAX for x in row[3:]):
                return "out_of_range"
        return None
    if not data:
        return "missing_field"
    return None


def condition(kind: str, data: dict) -> bool:
    """계약 5절: 이 메시지 하나가 경보 조건을 만족하는가 (door 는 시간 조건이라 따로 처리)."""
    try:
        if kind == "env":
            return data["temperature"] >= 30.0
        if kind == "co2":
            return data["co2"] >= 2500
        if kind == "power":
            return data["power"] >= 600
        if kind == "occupancy":
            return data["count"] > data["capacity"]
        if kind == "imu":
            return any(math.sqrt(r[0] ** 2 + r[1] ** 2 + r[2] ** 2) >= 2.5 for r in data["samples"])
    except (KeyError, TypeError, IndexError):
        return False
    return False


def alert_message(kind: str, data: dict) -> str:
    try:
        if kind == "env":
            return f"온도 {data['temperature']}°C (≥ 30)"
        if kind == "co2":
            return f"CO2 {data['co2']}ppm (≥ 2500)"
        if kind == "power":
            return f"전력 {data['power']}W (≥ 600)"
        if kind == "occupancy":
            return f"인원 {data['count']}명 > 정원 {data['capacity']}명"
        if kind == "imu":
            peak = max(math.sqrt(r[0] ** 2 + r[1] ** 2 + r[2] ** 2) for r in data["samples"])
            return f"낙상 의심 가속도 {peak:.2f}g (≥ 2.5)"
    except (KeyError, TypeError, ValueError):
        pass
    return kind
