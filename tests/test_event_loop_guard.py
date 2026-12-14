"""API가 이벤트 루프에서 설정 파일·DB·자격 증명을 읽거나 쓰지 않는지 확인한다(응답성 지침).

회사 PC에서 화면 하나를 열 때마다 서버 전체가 멈췄다(2026-12-12 진단). 시간은 PC마다 달라 시험으로 잡히지
않으므로 두 가지를 직접 본다. 루프에서 도는 코드(`async def` 경로와 그 밖의
`async def`)는 아래 두 목록에 있는 것뿐이고, 그 코드도 루프에서 읽지 않는다.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import threading
import traceback
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

import mailmgr
from mailmgr.app import server
from mailmgr.app.build import api as build_api
from mailmgr.app.build.models import ModelDownloads
from mailmgr.app.build.scheduler import TaskScheduler
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config.store import ConfigStore
from mailmgr.core.llm import LlmGateway, WindowsCredentialStore
from mailmgr.core.store import Store
from mailmgr.core.store import db as store_db
from mailmgr.features.qa.runner import QaRunner


@dataclass(frozen=True)
class Call:
    """`async def` 경로를 끝까지 지나가게 하는 요청 하나와 준비."""

    body: dict[str, Any] | None = None
    path: str | None = None  # 경로 변수를 채운 주소. 없으면 경로 그대로
    status: int = 200
    sql: tuple[str, ...] = ()


SETTING = "INSERT INTO setting VALUES ('{}','{}')"
DONE = SETTING.format("setup.completed_at", '"2026-01-01"')
PST = "INSERT INTO source(id,kind,path,display_name) VALUES (1,'pst','C:/a.pst','a')"
BUILD = "INSERT INTO build(id,kind,state,created_at) VALUES (1,'{}','{}','2026-01-01')"
LAN = {"name": "lan", "kind": "openai", "base_url": "http://127.0.0.1:9/v1", "api_key": "k"}
QUOTE = (
    "INSERT INTO mail(id,is_restored,created_at) VALUES (1,0,'2026-01-01')",
    "INSERT INTO body_block(id,mail_id,seq,kind,text_md) VALUES (1,1,0,'quote','x')",
)

# `async def`가 필요한 경로와, 루프에서 읽지 않는지 확인할 요청. 새 API는 `def`로 쓰면 여기 넣지 않는다.
# `await`할 일(쓰기 대기열·연결 끊김 감시)이 정말 있을 때만 요청과 함께 더한다.
ASYNC_ROUTES: dict[tuple[str, str], Call] = {
    ("GET", "/api/ping"): Call(),
    ("GET", "/api/health"): Call(),  # 전용 스레드
    ("POST", "/api/search"): Call({"question": "점검"}),
    ("POST", "/api/search/enrich"): Call({"question": "점검"}),
    ("POST", "/api/embedding/select"): Call({"model": "nlpai-lab/KURE-v3"}),
    ("POST", "/api/llm/endpoints/test"): Call({**LAN, "model": "m"}),
    ("POST", "/api/llm/endpoints/{name}/test"): Call({"model": "m"}, "/api/llm/endpoints/ollama/test"),
    ("POST", "/api/settings/gpu"): Call({"model": "m", "required_gb": 1}),
    ("POST", "/api/settings/start-date"): Call({"date": None}, sql=(DONE, PST)),
    ("POST", "/api/sources/{source_id}/fallback"): Call(
        {"enabled": True}, "/api/sources/1/fallback", sql=(PST,)
    ),
    ("POST", "/api/sources/{source_id}/unregister"): Call(None, "/api/sources/1/unregister", sql=(PST,)),
    ("POST", "/api/sources/pst"): Call({"paths": ["C:/none.pst"]}),
    ("POST", "/api/runs/{kind}"): Call({}, "/api/runs/hourly"),
    ("POST", "/api/notify"): Call(),
    ("POST", "/api/schedule/register"): Call({"morning": "08:30"}),
    ("POST", "/api/builds"): Call({"kind": "pst_add", "source_ids": [1]}, sql=(DONE, PST)),
    ("POST", "/api/builds/resume-now"): Call(),
    ("POST", "/api/builds/{bid}/resume"): Call(
        None, "/api/builds/1/resume", sql=(BUILD.format("sync", "paused"),)
    ),
    ("POST", "/api/builds/{bid}/cancel"): Call(
        None, "/api/builds/1/cancel", sql=(BUILD.format("sync", "paused"),)
    ),
    ("POST", "/api/builds/{bid}/retry"): Call(
        {}, "/api/builds/1/retry", sql=(BUILD.format("sync", "failed"),)
    ),
    ("POST", "/api/setup/complete"): Call(sql=(BUILD.format("initial", "done"),)),
    ("POST", "/api/index/rebuild"): Call({"confirmed": True, "model": "nlpai-lab/KURE-v3"}),
    ("POST", "/api/quote-failures/reparse"): Call({"mail_ids": [1]}, sql=QUOTE),
}

# 경로가 아니면서 루프에서 도는 `async def`. 경로 함수가 `def`여도 그 안의 스트림 본문은 루프에서 돈다
# (질문 진행 스트림이 0.1초마다 DB를 열어 회사 PC에서 서버 전체가 0.6초 멈췄다, 2026-12-13).
# 파일·DB·설정·자격 증명은 스레드로 넘긴 것을 확인하고 더한다.
COROUTINES = {
    "app/build/api.py:make_router.lifespan",
    "app/build/api.py:make_router.perform_test",
    "app/build/api.py:make_router.submit",
    "app/build/api.py:make_router.write",
    "app/build/api.py:write_via",
    "app/observability.py:ActivityMiddleware.__call__",
    "app/observability.py:ActivityMiddleware.__call__.counted",
    "app/qa_api.py:make_router.event_stream.stream",
    "app/search_api.py:make_router.execute_search",
    "app/search_api.py:make_router.execute_search.disconnected",
    "app/security.py:LocalOnlyMiddleware.__call__",
    "app/server.py:create_app.broken_config",
    "app/server.py:create_app.lifespan",
    "app/server.py:create_app.validation_error",
    "core/llm/gateway.py:LlmGateway.atest_endpoint",
}
ROUTE_METHODS = {"get", "post", "put", "patch", "delete"}


class LoopReads:
    """이벤트 루프가 도는 스레드에서 일어난 설정 파일·DB·자격 증명 접근의 호출 위치."""

    def __init__(self) -> None:
        self.on = False
        self.found: list[str] = []

    def check(self, what: str) -> None:
        if not self.on:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        frame = next(f for f in reversed(traceback.extract_stack()) if f.filename != __file__)
        self.found.append(f"{what} ({Path(frame.filename).name}:{frame.name})")

    def watch(self, real: Callable[..., Any], what: str) -> Callable[..., Any]:
        def watched(*args: Any, **kwargs: Any) -> Any:
            self.check(what)
            return real(*args, **kwargs)

        return watched


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> LoopReads:
    reads = LoopReads()
    for name in ("_stamp", "locked"):
        monkeypatch.setattr(ConfigStore, name, reads.watch(getattr(ConfigStore, name), f"설정 파일 {name}"))
    writer = Store.writer.fget
    assert writer is not None
    monkeypatch.setattr(Store, "writer", property(reads.watch(writer, "DB")))
    monkeypatch.setattr(store_db, "connect", reads.watch(store_db.connect, "DB 연결"))
    # 실제 Windows 자격 증명은 건드리지 않는다.
    monkeypatch.setattr(WindowsCredentialStore, "get", reads.watch(lambda self, name: None, "자격 증명"))
    monkeypatch.setattr(
        WindowsCredentialStore, "set", reads.watch(lambda self, name, value: None, "자격 증명")
    )
    return reads


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reads: LoopReads) -> FastAPI:
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(SearchRuntime, "warm_query", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    monkeypatch.setattr(TaskScheduler, "status", lambda self: [])
    monkeypatch.setattr(TaskScheduler, "register", lambda self, morning: [{"kind": "morning", "ok": True}])
    # 실제 연결로 나가지 않고 시험에 성공하게 한다.
    monkeypatch.setattr(
        LlmGateway,
        "_model",
        reads.watch(lambda self, ep, st: GenericFakeChatModel(messages=iter(["pong"])), "모델 만들기"),
    )
    monkeypatch.setattr(ModelDownloads, "select", lambda self, model: {"model": model, "state": "ready"})
    monkeypatch.setattr(build_api, "cached_model", lambda model: True)
    monkeypatch.setattr(build_api, "validate_model", lambda model: model)
    monkeypatch.setattr(build_api, "notify_decisions", lambda store, settings: store.writer)
    monkeypatch.setattr(build_api, "_gpu_settings_items", lambda data_dir, names: [])
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<html></html>", encoding="utf-8")
    return server.create_app(
        Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config", web_dist=web)
    )


@pytest.fixture
def client(app: FastAPI, reads: LoopReads) -> Iterator[TestClient]:
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        reads.on = True
        yield client
        reads.on = False


def api_routes(routes: list[Any]) -> Iterator[APIRoute]:
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif inner := getattr(route, "original_router", None):  # include_router로 붙인 묶음
            yield from api_routes(inner.routes)


def test_only_listed_routes_are_async(app: FastAPI) -> None:
    routes = list(api_routes(app.routes))
    assert len(routes) > 100
    found = {
        (method, route.path)
        for route in routes
        if inspect.iscoroutinefunction(route.endpoint)
        for method in route.methods
    }
    assert found - ASYNC_ROUTES.keys() == set(), (
        "API는 `def`로 쓴다. `async def`는 이벤트 루프에서 돌아 파일·DB 접근 하나가 모든 화면을 멈춘다"
        "(docs/responsiveness-policy.md). `await`가 꼭 필요하면 ASYNC_ROUTES에 확인용 요청과 함께 더한다."
    )
    assert ASYNC_ROUTES.keys() - found == set(), "이제 `async def`가 아닌 경로는 목록에서 뺀다."


def coroutines(node: ast.AST, names: tuple[str, ...] = ()) -> Iterator[str]:
    """경로로 등록하지 않은 `async def`의 이름(감싼 함수·클래스 포함)."""
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            yield from coroutines(child, names)
            continue
        inner = (*names, child.name)
        if isinstance(child, ast.AsyncFunctionDef) and not any(
            isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in ROUTE_METHODS
            for d in child.decorator_list
        ):
            yield ".".join(inner)
        yield from coroutines(child, inner)


def test_only_listed_coroutines_run_on_the_event_loop() -> None:
    root = Path(mailmgr.__file__).parent
    found = {
        f"{path.relative_to(root).as_posix()}:{name}"
        for path in root.rglob("*.py")
        for name in coroutines(ast.parse(path.read_text(encoding="utf-8")))
    }
    assert found - COROUTINES == set(), (
        "이 `async def`는 이벤트 루프에서 돈다. 파일·DB·설정 접근을 `asyncio.to_thread`로 넘겼는지 확인하고"
        " COROUTINES에 더한다(docs/responsiveness-policy.md)."
    )
    assert COROUTINES - found == set(), "없어진 `async def`는 목록에서 뺀다."


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("status", "/api/qa/turns/1/events"),
        ("compaction_status", "/api/qa/conversations/1/compact/events"),
    ],
)
def test_progress_streams_do_not_read_on_the_event_loop(
    client: TestClient, reads: LoopReads, monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    """실행 상태는 DB를 열거나, DB를 쓰는 동안 쥐는 실행기 잠금을 기다린다. 스트림이 되풀이해 부른다."""
    states = iter(
        [
            {"status": "running", "events": []},
            {"status": "running", "events": [{"seq": 1, "type": "stage"}]},
            {"status": "done", "events": [{"seq": 1, "type": "stage"}, {"seq": 2, "type": "end"}]},
        ]
    )
    monkeypatch.setattr(QaRunner, method, reads.watch(lambda self, _id, after=0: next(states), "실행 상태"))
    response = client.get(path)
    assert response.status_code == 200, response.text
    assert [line for line in response.text.splitlines() if line.startswith("id:")] == ["id: 1", "id: 2"]
    assert reads.found == []


@pytest.mark.parametrize(
    ("route", "call"), ASYNC_ROUTES.items(), ids=lambda x: x[1] if type(x) is tuple else ""
)
def test_async_routes_do_not_read_on_the_event_loop(
    client: TestClient, app: FastAPI, reads: LoopReads, route: tuple[str, str], call: Call
) -> None:
    with Store(app.state.store.data_dir).batch() as conn:
        for statement in call.sql:
            conn.execute(statement)
    method, path = route
    response = client.request(method, call.path or path, json=call.body)
    assert response.status_code == call.status, response.text
    assert reads.found == []


@pytest.mark.parametrize("path", ["/api/settings/gpu", "/api/sources", "/api/builds/current", "/api/mailbox"])
def test_frequent_reads_do_not_read_on_the_event_loop(
    client: TestClient, reads: LoopReads, path: str
) -> None:
    """미들웨어·의존성·예외 처리처럼 경로 함수 밖에서 루프를 쓰는 것까지 본다."""
    response = client.get(path)
    assert response.status_code == 200, response.text
    assert reads.found == []


def test_watcher_sees_a_read_on_the_event_loop(app: FastAPI, client: TestClient, reads: LoopReads) -> None:
    """지켜보는 장치가 실제로 잡는지 본다. 이것이 없으면 위 시험이 헛통과해도 모른다."""
    store = app.state.store

    async def bad() -> None:
        store.config.get("attachments.office")
        Store(store.data_dir).writer.close()

    asyncio.run(bad())
    assert {x.split(" (")[0] for x in reads.found} >= {"설정 파일 _stamp", "DB", "DB 연결"}


def test_event_loop_calls_do_not_wait_for_a_build_being_saved(tmp_path: Path) -> None:
    """적재 스레드가 빌드 끝·멈춤을 DB에 저장하는 동안에도 미들웨어·화면 상태 조회는 기다리지 않는다."""
    worker = BuildWorker(Settings(data_dir=tmp_path))
    saving, finish = threading.Event(), threading.Event()

    def save() -> None:
        with worker._guard:
            saving.set()
            finish.wait(30)

    def loop_calls() -> None:
        worker.activity()
        worker.activity_status()
        worker.user_started()
        worker.cancelling(1)
        worker.pausing(1)
        worker.gpu_waiting(1)

    saver = threading.Thread(target=save)
    caller = threading.Thread(target=loop_calls, daemon=True)
    saver.start()
    try:
        assert saving.wait(10)
        caller.start()
        caller.join(10)
        assert not caller.is_alive()
    finally:
        finish.set()
        saver.join()
