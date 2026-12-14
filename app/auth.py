"""로그인 · JWT · 역할 검사.

- REST: Authorization: Bearer <JWT>
- SSE : ?token=<JWT> (브라우저 EventSource 는 헤더를 붙이지 못한다)
토큰 없음 · 위조 · 만료 → 401, 역할 부족 → 403.
"""
import hmac
import time

import jwt
from fastapi import HTTPException, Request

import config

ALGO = "HS256"
ROLE_LEVEL = {"viewer": 1, "manager": 2}


def check_password(username: str, password: str):
    """맞으면 역할(viewer|manager), 아니면 None. 비교는 상수 시간."""
    for role, (user, pw) in config.USERS.items():
        if not pw:
            continue
        ok_user = hmac.compare_digest(str(username).encode(), user.encode())
        ok_pw = hmac.compare_digest(str(password).encode(), pw.encode())
        if ok_user and ok_pw:
            return role
    return None


def issue(username: str, role: str) -> str:
    now = int(time.time())
    claims = {"sub": username, "role": role, "iat": now, "exp": now + config.TOKEN_TTL_S}
    return jwt.encode(claims, config.JWT_SECRET, algorithm=ALGO)


def decode(token: str):
    try:
        claims = jwt.decode(token, config.JWT_SECRET, algorithms=[ALGO], options={"require": ["exp", "role"]})
    except jwt.PyJWTError:
        return None
    return claims if claims.get("role") in ROLE_LEVEL else None


def _unauthorized(msg="인증이 필요합니다"):
    return HTTPException(status_code=401, detail=msg, headers={"WWW-Authenticate": "Bearer"})


def bearer_claims(request: Request) -> dict:
    h = request.headers.get("authorization", "")
    scheme, _, token = h.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized()
    claims = decode(token.strip())
    if claims is None:
        raise _unauthorized("잘못되었거나 만료된 토큰")
    return claims


def viewer(request: Request) -> dict:
    """viewer · manager 둘 다 통과."""
    return bearer_claims(request)


def manager(request: Request) -> dict:
    claims = bearer_claims(request)
    if ROLE_LEVEL[claims["role"]] < ROLE_LEVEL["manager"]:
        raise HTTPException(status_code=403, detail="manager 권한이 필요합니다")
    return claims


def query_token_claims(token: str | None) -> dict:
    if not token:
        raise _unauthorized()
    claims = decode(token)
    if claims is None:
        raise _unauthorized("잘못되었거나 만료된 토큰")
    return claims
