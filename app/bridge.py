"""MQTT 브리지 (paho-mqtt 2.x).

- 구독은 on_connect 안에서 한다 → 브로커가 재시작해도 다시 붙으면 구독이 되살아난다.
- clean_session=False + 고정 client_id → 잠깐 끊겼다 붙어도 QoS 1 메시지(door · vent · status)는 브로커가 보관해 준다.
- 수신 시각은 콜백에 들어온 순간의 서버 시각으로 찍는다.
"""
import logging
import time

import paho.mqtt.client as mqtt

import config

log = logging.getLogger("app.mqtt")


class Bridge:
    def __init__(self, hub):
        self.hub = hub
        self.connected = False
        p = config.TOPIC_PREFIX
        self.subs = [
            (f"{p}/+/+/+", 1),           # 측정값 (QoS 0 으로 온 것은 0 으로 받는다)
            (f"{p}/+/+/+/status", 1),    # 연결 상태 (retain, LWT)
            (f"{p}/+/vent/+/ack", 1),    # 환기장치 명령 결과
        ]
        c = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                        client_id=config.MQTT_CLIENT_ID, clean_session=False, protocol=mqtt.MQTTv311)
        if config.MQTT_USER:
            c.username_pw_set(config.MQTT_USER, config.MQTT_PW)
        c.max_inflight_messages_set(100)
        c.max_queued_messages_set(10000)
        c.reconnect_delay_set(min_delay=1, max_delay=10)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        c.on_subscribe = self._on_subscribe
        self.client = c

    def start(self):
        self.client.connect_async(config.MQTT_HOST, config.MQTT_PORT, keepalive=30)
        self.client.loop_start()

    def stop(self):
        self.client.disconnect()
        self.client.loop_stop()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("브로커 접속 거부: %s (계정 · 비밀번호 확인)", reason_code)
            return
        self.connected = True
        log.info("브로커 접속 %s:%s as %s", config.MQTT_HOST, config.MQTT_PORT, config.MQTT_USER)
        client.subscribe(self.subs)

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties):
        # ACL 에 막힌 구독은 오류 없이 실패 코드(0x80)로만 돌아온다 → 꼭 확인해서 로그로 남긴다
        for (topic, _), rc in zip(self.subs, reason_codes):
            if rc.is_failure:
                log.error("구독 거부: %s (%s) — ACL 확인", topic, rc)
            else:
                log.info("구독 %s (QoS %s)", topic, rc.value)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected = False
        log.warning("브로커 연결 끊김: %s — 자동 재접속", reason_code)

    def _on_message(self, client, userdata, msg):
        t = time.time()
        try:
            self.hub.on_message(msg.topic, msg.payload, t)
        except Exception:  # noqa: BLE001 — 메시지 하나 때문에 수신 스레드가 죽지 않게
            log.exception("메시지 처리 오류: %s", msg.topic)

    def publish(self, topic: str, payload: str, qos=1) -> bool:
        if not self.client.is_connected():
            return False
        info = self.client.publish(topic, payload, qos=qos)
        return info.rc == mqtt.MQTT_ERR_SUCCESS
