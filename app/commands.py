"""환기장치 명령: 요청 · 응답을 Pub/Sub 위에서 만든다 (상관 ID · 타임아웃 · 멱등성).

흐름
  1. Idempotency-Key 가 10분 안에 본 키면 → 저장해 둔 응답을 그대로 돌려준다 (MQTT 다시 안 보냄).
  2. 새 cmd_id 로 …/cmd 에 QoS 1 발행 (명령마다 한 번만. 다시 보내지 않는다).
  3. 같은 cmd_id 의 ack 를 ACK_WAIT_S(5초) 기다린다            → "acked"
  4. ack 가 없으면: 발행 뒤 데이터 토픽의 state 가 요청과 같아졌나 → "state_confirmed"
     아직이면 ack 또는 state 를 CMD_DEADLINE_S(12초)까지 더 기다린다
  5. 끝까지 없으면                                              → "failed"
  늦게 온 ack 는 응답 후에도 DB 의 ack_at 에 기록만 한다.
"""
import asyncio
import json
import logging
import threading
import time
import uuid

import config

log = logging.getLogger("app.cmd")


class Pending:
    def __init__(self, cmd_id, device_id, action, sent_at, loop):
        self.cmd_id, self.device_id, self.action, self.sent_at = cmd_id, device_id, action, sent_at
        self.ack = loop.create_future()
        self.state = loop.create_future()


class CommandManager:
    def __init__(self, hub, bridge, store):
        self.hub, self.bridge, self.store = hub, bridge, store
        self.loop: asyncio.AbstractEventLoop | None = None
        self.lock = threading.Lock()
        self.pending: dict[str, Pending] = {}
        self.idem: dict[str, dict] = {}        # key → {"expires", "fp", "future"}

    def bind(self, loop):
        self.loop = loop

    # ── MQTT 스레드에서 호출 ──
    def on_ack(self, device_id, payload: bytes, t: float):
        try:
            ack = json.loads(payload)
            cmd_id = str(ack["cmd_id"])
        except (ValueError, KeyError, TypeError):
            return
        with self.lock:
            p = self.pending.get(cmd_id)
        if p is None:
            self.store.mark_late_ack(cmd_id, int(t * 1000))
            log.info("늦은 ack (이미 응답함): %s %s", device_id, cmd_id)
            return
        self.loop.call_soon_threadsafe(_resolve, p.ack, (ack, t))

    def on_vent_state(self, device_id, state, t: float):
        with self.lock:
            ps = [p for p in self.pending.values() if p.device_id == device_id and p.action == state
                  and t >= p.sent_at]
        for p in ps:
            self.loop.call_soon_threadsafe(_resolve, p.state, (state, t))

    # ── API ──
    async def execute(self, device, action: str, username: str, idem_key: str | None) -> dict:
        if not idem_key:
            return await self._run(device, action, username, None)
        now = time.time()
        fp = (device.device_id, action)
        for k in [k for k, v in self.idem.items() if v["expires"] < now]:
            self.idem.pop(k, None)
        rec = self.idem.get(idem_key)
        if rec is None:
            # 메모리에 없으면 DB 에서 찾는다 (앱 재시작 뒤 같은 키 → 같은 응답, MQTT 재발행 없음)
            row = await asyncio.to_thread(self.store.find_by_idem_key, idem_key,
                                          int((now - config.IDEMPOTENCY_TTL_S) * 1000))
            # DB 를 읽는 동안 같은 키의 다른 요청이 먼저 등록했을 수 있다 → 다시 본다 (아래 등록까지 await 없음)
            rec = self.idem.get(idem_key)
            if rec is None and row is not None:
                done = self.loop.create_future()
                done.set_result({"cmd_id": row["cmd_id"], "result": row["result"], "state": row["state"]})
                rec = {"expires": row["created_at"] / 1000 + config.IDEMPOTENCY_TTL_S,   # 처음 요청 + 10분
                       "fp": (row["device_id"], row["action"]), "future": done}
                self.idem[idem_key] = rec
        if rec is not None:
            if rec["fp"] != fp:
                return {"_error": (422, "같은 Idempotency-Key 를 다른 기기 · 동작에 쓸 수 없습니다")}
            log.info("Idempotency-Key 재요청 → 저장된 응답 (MQTT 재발행 없음): %s", idem_key)
            return await asyncio.shield(rec["future"])
        fut = self.loop.create_future()
        self.idem[idem_key] = {"expires": now + config.IDEMPOTENCY_TTL_S, "fp": fp, "future": fut}
        try:
            resp = await self._run(device, action, username, idem_key)
        except BaseException as e:
            self.idem.pop(idem_key, None)
            if not fut.done():
                fut.set_exception(e)
            raise
        fut.set_result(resp)
        return resp

    async def _run(self, device, action, username, idem_key) -> dict:
        cmd_id = "c-" + uuid.uuid4().hex[:12]
        sent_at = time.time()
        p = Pending(cmd_id, device.device_id, action, sent_at, self.loop)
        with self.lock:
            self.pending[cmd_id] = p
        row = {"cmd_id": cmd_id, "device_id": device.device_id, "action": action, "username": username,
               "idem_key": idem_key, "created_at": int(sent_at * 1000)}
        topic = f"{self._topic(device)}/cmd"
        ok = self.bridge.publish(topic, json.dumps({"cmd_id": cmd_id, "action": action}), qos=1)
        result, state, ack_at = "failed", None, None
        try:
            if not ok:
                log.warning("명령 발행 실패 (브로커 연결 없음): %s", cmd_id)
            else:
                log.info("명령 발행 %s %s → %s", cmd_id, action, topic)
                ack = await _wait(p.ack, config.ACK_WAIT_S)
                if ack is None and p.state.done():
                    result, state = "state_confirmed", p.state.result()[0]
                elif ack is None:
                    rest = max(0.0, config.CMD_DEADLINE_S - (time.time() - sent_at))
                    done, _ = await asyncio.wait({p.ack, p.state}, timeout=rest,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if p.ack.done():
                        ack = p.ack.result()
                    elif p.state.done():
                        result, state = "state_confirmed", p.state.result()[0]
                if ack is not None:
                    body, t_ack = ack
                    ack_at = int(t_ack * 1000)
                    if body.get("result") == "ok":
                        result, state = "acked", body.get("state", action)
                    else:
                        result, state = "failed", body.get("state")
        finally:
            with self.lock:
                self.pending.pop(cmd_id, None)
        if state is None:
            cur = self.hub.get_device(device.device_id)
            state = (cur.latest or {}).get("state") if cur else None
        row.update(result=result, state=state, answered_at=int(time.time() * 1000), ack_at=ack_at)
        self.store.put_command(row)
        log.info("명령 결과 %s: %s (state=%s, %.1fs)", cmd_id, result, state, time.time() - sent_at)
        return {"cmd_id": cmd_id, "result": result, "state": state}

    def _topic(self, device) -> str:
        # 그 기기의 데이터 토픽에서 읽어 둔 prefix · 방을 그대로 쓴다 (방 이름을 코드에 적지 않는다)
        return f"{device.prefix}/{device.room}/{device.type}/{device.device_id}"


def _resolve(fut, value):
    if not fut.done():
        fut.set_result(value)


async def _wait(fut, timeout):
    try:
        return await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
    except asyncio.TimeoutError:
        return None
