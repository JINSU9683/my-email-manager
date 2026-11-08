"""로컬 웹 서버의 Host·Origin 검사(SECURITY.md: 다른 기기·다른 웹사이트의 접근 차단).

- Host 검사: DNS 리바인딩(공격자 도메인이 127.0.0.1을 가리키게 하는 공격)을 막는다.
- Origin 검사: 다른 웹사이트가 사용자 브라우저를 통해 이 서버로 요청을 보내는 것을 막는다.
  Origin 헤더가 없는 요청(작업 스케줄러 CLI 등 브라우저가 아닌 클라이언트)은 Host 검사만 한다.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class LocalOnlyMiddleware:
    def __init__(
        self, app: ASGIApp, *, allowed_hosts: frozenset[str], allowed_origins: frozenset[str]
    ) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts
        self.allowed_origins = allowed_origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        reason = self._reject_reason(scope, headers)
        if reason is None:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        status = 400 if reason == "host" else 403
        body = json.dumps({"detail": f"forbidden {reason}"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    def _reject_reason(self, scope: Scope, headers: dict[str, str]) -> str | None:
        if headers.get("host", "").lower() not in self.allowed_hosts:
            return "host"
        origin = headers.get("origin")
        if origin is not None and origin.lower() not in self.allowed_origins:
            return "origin"
        # Origin이 없어도 브라우저가 교차 사이트 요청이라고 알려 주면 상태 변경 요청을 막는다.
        method = scope.get("method", "GET")
        if method in UNSAFE_METHODS and headers.get("sec-fetch-site") == "cross-site":
            return "origin"
        return None
