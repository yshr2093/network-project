"""SSE 방송. 어느 스레드에서든 publish() 를 부르면 이벤트 루프로 넘겨 모든 구독자 큐에 넣는다.

paho 콜백은 다른 스레드라 asyncio.Queue 를 직접 만지면 안 된다 → loop.call_soon_threadsafe.
"""
import asyncio
import json
import logging

import config

log = logging.getLogger("app.sse")


class Broadcaster:
    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[asyncio.Queue] = set()
        self.dropped = 0

    def bind(self, loop):
        self.loop = loop

    def publish(self, event: str, data: dict):
        if self.loop is None or not self.clients:
            return
        frame = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"
        try:
            self.loop.call_soon_threadsafe(self._fanout, frame)
        except RuntimeError:
            pass                                   # 루프가 닫히는 중

    def _fanout(self, frame: str):
        for q in list(self.clients):
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                self.dropped += 1                  # 느린 브라우저 하나가 서버를 막지 않게 버린다

    async def stream(self, request, hello: dict):
        q: asyncio.Queue = asyncio.Queue(maxsize=config.SSE_QUEUE_MAX)
        self.clients.add(q)
        try:
            yield "retry: 3000\n\n"
            yield f"event: hello\ndata: {json.dumps(hello, ensure_ascii=False)}\n\n"
            while True:
                try:
                    frame = await asyncio.wait_for(q.get(), timeout=config.SSE_KEEPALIVE_S)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": keepalive\n\n"
                    continue
                yield frame
        finally:
            self.clients.discard(q)
