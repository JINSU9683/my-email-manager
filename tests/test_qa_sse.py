"""SSE 대기를 실제 모델/서버/대기 스레드 없이 검사한다."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from mailmgr.app import qa_api


class Request:
    def __init__(self):
        self.headers = {}

    async def is_disconnected(self):
        return False


def endpoint(turn):
    runner = SimpleNamespace(status=lambda _, after=0: turn)
    router = qa_api.make_router(lambda: None, lambda: runner)
    return next(r.endpoint for r in router.routes if r.path.endswith("/events"))


def test_sse_limit_disconnect_cleanup_and_heartbeat(monkeypatch):
    turn = {"status": "running", "events": [dict(seq=1, t=0, type="stage", node="prepare")]}
    handler = endpoint(turn)
    clock = iter(range(0, 1000, 16))
    monkeypatch.setattr(qa_api, "monotonic", lambda: next(clock))

    async def check():
        streams = [handler(1, Request(), after=0) for _ in range(4)]
        with pytest.raises(HTTPException) as exc:
            handler(1, Request(), after=0)
        assert exc.value.status_code == 429
        for response in streams:
            assert (await anext(response.body_iterator)).startswith("id: 1\n")
        assert await anext(streams[0].body_iterator) == ": keep-alive\n\n"
        await streams[0].body_iterator.aclose()
        replacement = handler(1, Request(), after=1)
        assert await anext(replacement.body_iterator) == ": keep-alive\n\n"
        await replacement.body_iterator.aclose()
        for response in streams[1:]:
            await response.body_iterator.aclose()

    asyncio.run(check())


def test_sse_cancel_pending_wait_releases_connection():
    turn = {"status": "running", "events": [dict(seq=1, type="stage")]}
    handler = endpoint(turn)

    async def check():
        response = handler(1, Request(), after=0)
        await anext(response.body_iterator)
        task = asyncio.create_task(anext(response.body_iterator))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        responses = [handler(1, Request(), after=0) for _ in range(4)]
        for response in responses:
            await anext(response.body_iterator)
            await response.body_iterator.aclose()

    asyncio.run(check())
