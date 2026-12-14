"""수신 파이프라인 · 기기 상태 · 경보 구간.

MQTT 메시지 하나가 지나가는 순서 (on_message 는 paho 수신 스레드에서 호출된다):

  토픽 해석 → JSON · 필수 필드 · 범위 검증(rules) → (device_id, seq) 중복 제거
           → DB 큐 → 경보 구간 판정 → 명령 대기 확인(vent state) → SSE 방송

검증이나 중복 제거에서 걸린 메시지는 저장 · 경보 · SSE 어디에도 쓰지 않고 개수만 센다.
시각 판정은 모두 서버가 받은 시각(received_at) 기준이다 (기기 ts 는 어긋날 수 있다).
"""
import collections
import itertools
import logging
import threading
import time

import config
import rules

log = logging.getLogger("app.hub")

DEDUP_WINDOW = 50000          # 기기마다 최근 seq 를 이만큼 기억한다


def now_ms() -> int:
    return int(time.time() * 1000)


class Device:
    __slots__ = ("device_id", "type", "room", "prefix", "link", "link_at", "last_msg", "last_seen",
                 "latest", "latest_seq", "latest_ts", "seen", "seen_order", "received", "stored_valid",
                 "restored")

    def __init__(self, device_id, kind, room, prefix):
        self.device_id, self.type, self.room, self.prefix = device_id, kind, room, prefix
        self.link = None          # 마지막 …/status 메시지: "online" | "offline" | None
        self.link_at = None       # 그 메시지를 받은 시각 (초)
        self.last_msg = None      # 데이터 토픽으로 무엇이든 받은 마지막 시각 (초) — stale 판정용
        self.last_seen = None     # 검증을 통과한 마지막 데이터 수신 시각 (ms) — API 의 last_seen
        self.latest = None
        self.latest_seq = None
        self.latest_ts = None
        self.seen = set()
        self.seen_order = collections.deque()
        self.received = 0
        self.stored_valid = 0
        self.restored = False     # DB 에서 이전 상태를 되살렸나 (앱 재시작 대비, 기기마다 한 번)

    def status(self, now: float) -> str:
        """계약 3절."""
        if self.link == "offline":
            return "offline"
        limit = config.STALE_AFTER_S.get(self.type, config.STALE_DEFAULT_S)
        if limit is None:
            return "online"
        # 기준 시각: 마지막 데이터 수신, 또는 online 이 된 시각 중 늦은 것.
        # (재접속 직후 · 앱 시작 직후에는 첫 데이터가 오기 전이라도 바로 stale 이 되지 않게)
        online_at = (self.link_at or 0.0) if self.link == "online" else 0.0
        ref = max(self.last_msg or 0.0, online_at)
        if ref and now - ref > limit:
            return "stale"
        return "online"

    def remember(self, seq) -> bool:
        """처음 보는 seq 면 기억하고 True, 이미 본 seq 면 False."""
        if seq in self.seen:
            return False
        self.seen.add(seq)
        self.seen_order.append(seq)
        if len(self.seen_order) > DEDUP_WINDOW:
            self.seen.discard(self.seen_order.popleft())
        return True

    def view(self, now: float) -> dict:
        return {"device_id": self.device_id, "type": self.type, "room": self.room,
                "status": self.status(now), "last_seen": self.last_seen}


class Episode:
    __slots__ = ("start", "end", "alert_id")

    def __init__(self, start, alert_id):
        self.start, self.end, self.alert_id = start, None, alert_id


class Hub:
    def __init__(self, store, broadcaster):
        self.store = store
        self.out = broadcaster            # sse.Broadcaster (스레드 안전)
        self.commands = None              # commands.CommandManager (나중에 연결)
        self.lock = threading.RLock()
        self.devices: dict[str, Device] = {}
        self.prefixes: set[str] = set()
        self.stats = collections.Counter()
        self.episodes: dict[str, Episode] = {}     # device_id → 현재(또는 막 끝난) 구간
        self.door_open: dict[str, float] = {}      # door device_id → open 이 된 시각
        self.door_alerted: set[str] = set()
        self.alerts: list[dict] = []
        self._sse_imu_at: dict[str, float] = {}
        self._last_status: dict[str, str] = {}
        loaded = store.load_alerts()
        self.alerts = [a for _, a in loaded]
        self._alert_n = itertools.count((loaded[-1][0] + 1) if loaded else 1)

    # ───────────────────────── 수신 ─────────────────────────
    def on_message(self, topic: str, payload: bytes, t: float):
        parts = topic.split("/")
        # <p1>/<p2>/<room>/<type>/<device_id>[/status|/ack|/cmd]
        if len(parts) == 5:
            self._on_data(parts, payload, t)
        elif len(parts) == 6 and parts[5] == "status":
            self._on_status(parts, payload, t)
        elif len(parts) == 6 and parts[5] == "ack" and parts[3] == "vent":
            if self.commands:
                self.commands.on_ack(parts[4], payload, t)
        else:
            self.stats["unknown_topic"] += 1

    def _device(self, parts) -> Device:
        prefix, room, kind, did = "/".join(parts[:2]), parts[2], parts[3], parts[4]
        d = self.devices.get(did)
        if d is None:
            d = self.devices[did] = Device(did, kind, room, prefix)
            self.prefixes.add(prefix)
            log.info("새 기기 %s (%s, %s)", did, kind, room)
        elif d.room != room or d.type != kind or d.prefix != prefix:
            d.room, d.type, d.prefix = room, kind, prefix
        return d

    def _on_status(self, parts, payload, t):
        text = payload.decode("utf-8", "replace").strip().lower()
        if text not in ("online", "offline"):
            self.stats["bad_status"] += 1
            return
        with self.lock:
            d = self._device(parts)
            d.link, d.link_at = text, t
        self._emit_status_changes(t)

    def _on_data(self, parts, payload, t):
        recv = int(t * 1000)
        with self.lock:
            d = self._device(parts)
            if not d.restored:
                self._restore(d, t)
            d.received += 1
            d.last_msg = t               # 깨진 메시지라도 "기기가 말을 하고 있다" 는 증거
            self.stats["received"] += 1
            m, why = rules.parse_message(payload)
            if m is None:
                self.stats["invalid"] += 1
                self.stats["invalid_" + why] += 1
                return
            why = rules.check_data(d.type, m["data"])
            if why:
                self.stats["invalid"] += 1
                self.stats["invalid_" + why] += 1
                return
            seq = m["seq"]
            if not d.remember(seq):
                self.stats["duplicate"] += 1
                return
            self.stats["valid"] += 1
            data = m["data"]
            d.stored_valid += 1
            d.last_seen = recv
            if d.latest_seq is None or seq >= d.latest_seq:
                d.latest, d.latest_seq, d.latest_ts = data, seq, m["ts"]
            self.store.add_reading(d.device_id, seq, m["ts"], recv, data)
            self._alert_step(d, data, t)
        if d.type == "vent" and self.commands:
            self.commands.on_vent_state(d.device_id, data.get("state"), t)
        self._sse_reading(d, seq, m["ts"], recv, data, t)

    def _sse_reading(self, d, seq, ts, recv, data, t):
        if d.type == "imu":
            if t - self._sse_imu_at.get(d.device_id, 0.0) < config.SSE_IMU_MIN_GAP_S:
                return
            self._sse_imu_at[d.device_id] = t
            peak = max((sum(x * x for x in r[:3]) ** 0.5 for r in data.get("samples", [])), default=0.0)
            data = {"hz": data.get("hz"), "n": len(data.get("samples", [])), "peak_g": round(peak, 3)}
        self.out.publish("reading", {"device_id": d.device_id, "type": d.type, "room": d.room,
                                     "seq": seq, "ts": ts, "received_at": recv, "data": data})

    # ───────────────────────── 경보 ─────────────────────────
    def _restore(self, d: Device, now: float):
        """앱이 다시 시작된 뒤 이 기기의 첫 메시지에서 한 번: 저장된 최근 데이터를 다시 훑어
        진행 중인 경보 구간 · 문 열림 시각 · 중복 제거용 seq 기억을 되살린다 (경보는 새로 내지 않는다).
        DB 가 비어 있으면(처음 기동) 아무 일도 없다."""
        d.restored = True
        try:
            rows = self.store.rows_for_restore(d.device_id, int((now - config.RESTORE_WINDOW_S) * 1000),
                                               door=(d.type == "door"))
        except Exception:  # noqa: BLE001 — 복원 실패는 서비스를 막지 않는다
            log.exception("상태 복원 실패: %s", d.device_id)
            return
        if not rows:
            return
        for seq, recv_ms, data in rows:
            d.remember(seq)
            self._alert_step(d, data, recv_ms / 1000, replay=True)
        t0 = self.door_open.get(d.device_id)
        if t0 is not None and any(a["device_id"] == d.device_id and a["type"] == "door_open_long"
                                  and a["started_at"] >= int(t0 * 1000) for a in self.alerts):
            self.door_alerted.add(d.device_id)          # 이 열림에 대한 경보는 이미 냈다
        log.info("상태 복원 %s: 저장분 %d건", d.device_id, len(rows))

    def _alert_step(self, d: Device, data: dict, t: float, replay: bool = False):
        """검증을 통과한 메시지 하나로 구간을 갱신한다 (self.lock 안에서 호출).
        replay=True 는 복원용: 구간 상태만 바꾸고 경보는 내지 않는다."""
        if d.type == "door":
            if data["state"] == "open":
                self.door_open.setdefault(d.device_id, t)
            else:
                self.door_open.pop(d.device_id, None)
                self.door_alerted.discard(d.device_id)
            return
        kind = rules.ALERT_OF_KIND.get(d.type)
        if kind is None:
            return
        hit = rules.condition(d.type, data)
        ep = self.episodes.get(d.device_id)
        if hit:
            if ep is not None and (ep.end is None or t - ep.end <= config.EPISODE_MERGE_S):
                ep.end = None            # 같은 구간이 이어진다 (또는 60초 안에 재발 → 합침) — 경보 없음
                return
            if replay:
                self.episodes[d.device_id] = Episode(t, None)
                return
            a = self._new_alert(kind, d, t, rules.alert_message(d.type, data))
            self.episodes[d.device_id] = Episode(t, a["alert_id"])
        elif ep is not None and ep.end is None:
            ep.end = t                   # 조건을 벗어난 첫 메시지 = 구간 끝 (60초 동안은 이어 붙일 수 있음)

    def tick(self, now: float):
        """1초마다: 문 열림 120초 판정, 상태 변화 방송."""
        due = []
        with self.lock:
            for did, t0 in self.door_open.items():
                if did not in self.door_alerted and now - t0 >= config.DOOR_OPEN_LONG_S:
                    self.door_alerted.add(did)
                    due.append((self.devices.get(did), t0))
            for d, t0 in due:
                if d is not None:
                    self._new_alert("door_open_long", d, t0 + config.DOOR_OPEN_LONG_S,
                                    f"문이 {int(now - t0)}초째 열려 있음 (≥ 120)")
        self._emit_status_changes(now)

    def _new_alert(self, kind, d: Device, started: float, message: str) -> dict:
        n = next(self._alert_n)
        a = {"alert_id": f"a-{n}", "type": kind, "device_id": d.device_id, "room": d.room,
             "started_at": int(started * 1000), "created_at": now_ms(), "message": message}
        self.alerts.append(a)
        self.store.add_alert(a, n)
        self.stats["alerts"] += 1
        log.info("경보 %s %s %s %s", a["alert_id"], kind, d.device_id, message)
        self.out.publish("alert", a)
        return a

    # ───────────────────────── 상태 ─────────────────────────
    def _emit_status_changes(self, now: float):
        changed = []
        with self.lock:
            for d in self.devices.values():
                s = d.status(now)
                if self._last_status.get(d.device_id) != s:
                    self._last_status[d.device_id] = s
                    changed.append({"device_id": d.device_id, "status": s})
        for c in changed:
            self.out.publish("status", c)

    # ───────────────────────── 조회 ─────────────────────────
    def device_list(self):
        now = time.time()
        with self.lock:
            return [d.view(now) for d in sorted(self.devices.values(), key=lambda x: x.device_id)]

    def get_device(self, device_id):
        with self.lock:
            return self.devices.get(device_id)

    def latest(self):
        now = time.time()
        with self.lock:
            return [{**d.view(now), "seq": d.latest_seq, "ts": d.latest_ts, "data": d.latest}
                    for d in sorted(self.devices.values(), key=lambda x: x.device_id)]

    def alert_list(self, frm=None, to=None):
        with self.lock:
            return [a for a in self.alerts
                    if (frm is None or a["created_at"] >= frm) and (to is None or a["created_at"] <= to)]

    def snapshot_stats(self):
        with self.lock:
            per = {d.device_id: {"received": d.received, "valid": d.stored_valid} for d in self.devices.values()}
            return {"counters": dict(self.stats), "per_device": per, "prefixes": sorted(self.prefixes)}
