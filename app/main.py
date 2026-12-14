"""스마트 캠퍼스 IoT 서비스 — FastAPI 앱 하나가 웹 화면 · REST · SSE 를 같은 포트(8000)로 내보낸다.

실행: uvicorn main:app --host 0.0.0.0 --port 8000   (API 계약: CONTRACT.md v1.3)
"""
import asyncio
import contextlib
import logging
import time

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

import auth  # noqa: E402
import config  # noqa: E402
from bridge import Bridge  # noqa: E402
from commands import CommandManager  # noqa: E402
from hub import Hub  # noqa: E402
from sse import Broadcaster  # noqa: E402
from store import Store  # noqa: E402

log = logging.getLogger("app")

store = Store(config.DB_PATH)
sse = Broadcaster()
hub = Hub(store, sse)
bridge = Bridge(hub)
commands = CommandManager(hub, bridge, store)
hub.commands = commands


async def _ticker():
    while True:
        await asyncio.sleep(1.0)
        try:
            hub.tick(time.time())
        except Exception:  # noqa: BLE001
            log.exception("tick 오류")


@contextlib.asynccontextmanager
async def lifespan(_app):
    loop = asyncio.get_running_loop()
    sse.bind(loop)
    commands.bind(loop)
    store.start()
    bridge.start()
    task = asyncio.create_task(_ticker())
    yield
    task.cancel()
    bridge.stop()
    store.stop()


app = FastAPI(title="Smart Campus IoT", version="1.0", lifespan=lifespan)
API = "/api/v1"


@app.exception_handler(RequestValidationError)
async def _422(_req, exc):
    return JSONResponse(status_code=422, content={"detail": "요청 형식 오류", "errors": exc.errors()})


# ───────────────────────────── 인증 없음 ─────────────────────────────
@app.get(f"{API}/health")
def health():
    return {"status": "ok"}


@app.post(f"{API}/auth/login")
async def login(request: Request):
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(422, "JSON 본문이 필요합니다")
    if not isinstance(body, dict) or not isinstance(body.get("username"), str) \
            or not isinstance(body.get("password"), str):
        raise HTTPException(422, "username · password 문자열이 필요합니다")
    role = auth.check_password(body["username"], body["password"])
    if role is None:
        raise HTTPException(401, "아이디 또는 비밀번호가 틀렸습니다", headers={"WWW-Authenticate": "Bearer"})
    return {"access_token": auth.issue(body["username"], role), "token_type": "bearer", "role": role}


# ───────────────────────────── viewer · manager ─────────────────────────────
@app.get(f"{API}/devices")
def devices(_u=Depends(auth.viewer)):
    return hub.device_list()


@app.get(f"{API}/readings")
def readings(device_id: str = Query(..., min_length=1),
             frm: int | None = Query(None, alias="from"),
             to: int | None = Query(None),
             limit: int = Query(1000, ge=1, le=10000),
             cursor: str | None = Query(None),
             _u=Depends(auth.viewer)):
    after = None
    if cursor:
        try:
            after = int(cursor)
        except ValueError:
            raise HTTPException(422, "cursor 형식 오류")
    if hub.get_device(device_id) is None and not store.has_device(device_id):
        raise HTTPException(404, f"없는 기기: {device_id}")
    items, nxt = store.readings(device_id, frm, to, limit, after)
    return {"items": items, "next": nxt}


@app.get(f"{API}/alerts")
def alerts(frm: int | None = Query(None, alias="from"), to: int | None = Query(None), _u=Depends(auth.viewer)):
    return {"items": hub.alert_list(frm, to)}


@app.get(f"{API}/events")
async def events(request: Request, token: str | None = Query(None)):
    claims = auth.query_token_claims(token)
    hello = {"role": claims["role"], "prefixes": sorted(hub.prefixes)}
    return StreamingResponse(sse.stream(request, hello), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                      "Connection": "keep-alive"})


# 계약 밖의 보조 API (대시보드 · 진단용)
@app.get(f"{API}/info")
def info(u=Depends(auth.viewer)):
    return {"student_id": config.STUDENT_ID, "prefixes": sorted(hub.prefixes), "user": u["sub"], "role": u["role"],
            "mqtt_connected": bridge.connected, "stale_after_s": {"default": config.STALE_DEFAULT_S, "vent": 90,
                                                                   "door": None}}


@app.get(f"{API}/latest")
def latest(_u=Depends(auth.viewer)):
    return hub.latest()


@app.get(f"{API}/stats")
def stats(_u=Depends(auth.viewer)):
    s = hub.snapshot_stats()
    s.update(db_written=store.written, db_ignored=store.ignored, db_queue=store.q.qsize(),
             sse_clients=len(sse.clients), sse_dropped=sse.dropped, mqtt_connected=bridge.connected)
    return s


# ───────────────────────────── manager 만 ─────────────────────────────
@app.post(f"{API}/devices/{{device_id}}/commands")
async def command(device_id: str, request: Request, u=Depends(auth.manager),
                  idempotency_key: str | None = Header(None)):
    dev = hub.get_device(device_id)
    if dev is None:
        raise HTTPException(404, f"없는 기기: {device_id}")
    if dev.type != "vent":
        raise HTTPException(422, f"{device_id} 는 명령을 받지 않는 기기입니다 (vent 만 가능)")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(422, "JSON 본문이 필요합니다")
    action = body.get("action") if isinstance(body, dict) else None
    if action not in ("on", "off"):
        raise HTTPException(422, "action 은 on 또는 off")
    resp = await commands.execute(dev, action, u["sub"], idempotency_key)
    if "_error" in resp:
        code, msg = resp["_error"]
        raise HTTPException(code, msg)
    return resp


class NoCacheStatic(StaticFiles):
    """대시보드 파일을 고친 뒤 브라우저가 예전 CSS/JS 를 계속 쓰지 않도록 매번 다시 확인하게 한다(ETag 로 304)."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


# 정적 파일(대시보드)은 API 를 모두 등록한 뒤 마지막에 붙인다
app.mount("/", NoCacheStatic(directory="static", html=True), name="static")
