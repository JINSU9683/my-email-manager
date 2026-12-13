"""합성 메일·가짜 모델을 쓰는 검색 화면 옵트인 시험."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from mailmgr.app.assembly import open_store, viewer_services
from mailmgr.app.config import Settings
from mailmgr.app.search_api import make_router
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.viewer_api import make_router as viewer_router
from mailmgr.core.llm import LlmGateway, LlmResult
from mailmgr.core.store import Store
from mailmgr.features.ingestion.domain.props import PR_BODY, PT_UNICODE, MessageBag, Prop
from mailmgr.features.search.domain.query import TUNING
from mailmgr.features.search.query import SearchService, _Request

from .conftest import BODY, FakeEmbedding, add_mail, indexer, run_index

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")
WEB_DIST = Path(__file__).resolve().parents[3] / "web/dist"


def screen_payload() -> dict:
    return {
        "items": [
            {
                "mail_id": mid,
                "thread_id": None,
                "subject": name,
                "sender_name": None,
                "sender_address": None,
                "date": stamp,
                "record_only": False,
                "score": score,
                "keyword_rank": keyword,
                "semantic_rank": semantic,
                "preview": {"text": name, "highlights": []},
                "attachments": [],
                "location": None,
            }
            for mid, name, stamp, score, keyword, semantic in [
                (1, "종합 선두", "2026-06-01", 0.9, 3, 2),
                (2, "키워드 선두", "2026-01-01", 0.7, 1, 3),
                (3, "의미 선두", "2026-11-01", 0.5, 2, 1),
            ]
        ],
        "page": 1,
        "has_more": False,
        "total": 3,
        "rewrite": {"query": "예산", "variants": [], "filters": {}},
        "filters": {},
        "people": [],
        "skipped": {},
        "timings": {},
    }


def test_search_shows_keyword_only_notice_before_model_ready(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    payload = screen_payload()
    payload["skipped"] = {"vector": "의미 검색 준비 중이라 키워드 결과만 보였습니다"}
    with (
        search_server(store, SearchService(FakeEmbedding()), monkeypatch) as origin,
        sync_api.sync_playwright() as p,
    ):
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.route("**/api/search", lambda route: route.fulfill(json=payload))
        page.route("**/api/search/enrich", lambda route: route.fulfill(json=payload))
        page.goto(origin + "/#search")
        page.get_by_role("textbox", name="찾을 메일").fill("예산")
        page.get_by_role("main").get_by_role("button", name="검색", exact=True).click()
        notice = page.get_by_role("status").filter(has_text=payload["skipped"]["vector"])
        sync_api.expect(notice).to_be_visible()
        first = page.locator(".search-group").first
        sync_api.expect(first).to_be_visible()
        assert notice.bounding_box()["y"] < first.bounding_box()["y"]
        artifacts = WEB_DIST.parents[1] / ".pytest_cache/task-f"
        artifacts.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(artifacts / "search-warming.png"), full_page=True)
        browser.close()


def test_sort_without_request_stop_and_url(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    artifacts = WEB_DIST.parents[1] / ".pytest_cache/b-screens"
    artifacts.mkdir(parents=True, exist_ok=True)
    with (
        search_server(store, SearchService(FakeEmbedding()), monkeypatch) as origin,
        sync_api.sync_playwright() as p,
    ):
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        calls = []
        pending = []

        def first(route):
            calls.append(route.request.url)
            route.fulfill(json=screen_payload())

        page.route("**/api/search", first)
        page.route("**/api/search/enrich", lambda route: pending.append(route))
        page.goto(origin + "/?sort=semantic#search")
        page.get_by_role("textbox", name="찾을 메일").fill("예산")
        page.get_by_role("main").get_by_role("button", name="검색", exact=True).click()
        sync_api.expect(page.locator(".search-group h3").first).to_have_text("의미 선두")
        for sort, title in [
            ("keyword", "키워드 선두"),
            ("newest", "의미 선두"),
            ("oldest", "키워드 선두"),
            ("combined", "종합 선두"),
        ]:
            page.get_by_label("결과 정렬").select_option(sort)
            sync_api.expect(page.locator(".search-group h3").first).to_have_text(title)
            assert f"sort={sort}" in page.url
        assert len(calls) == 1
        page.get_by_label("결과 정렬").select_option("keyword")
        pending[0].fulfill(json=screen_payload())
        sync_api.expect(page.get_by_text("검색 결과 보강 중…", exact=True)).to_be_hidden()
        assert page.get_by_text("보강된 결과 0건 추가", exact=True).count() == 0
        sync_api.expect(page.locator(".search-group h3").first).to_have_text("키워드 선두")
        page.screenshot(path=str(artifacts / "search-sorted.png"), full_page=True)
        page.get_by_role("textbox", name="찾을 메일").fill("중지할 입력")
        page.get_by_role("main").get_by_role("button", name="검색", exact=True).click()
        sync_api.expect(page.get_by_role("button", name="중지", exact=True)).to_be_visible()
        page.get_by_role("button", name="중지", exact=True).click()
        sync_api.expect(page.get_by_role("textbox", name="찾을 메일")).to_have_value("중지할 입력")
        sync_api.expect(page.get_by_text("검색 결과 보강 중…", exact=True)).not_to_be_visible()
        browser.close()


def test_combined_sort_uses_latest_exact_identifier_ranks(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    first, enriched = screen_payload(), screen_payload()
    first["items"][1]["exact_identifier_rank"] = 1
    enriched["items"][2]["exact_identifier_rank"] = 1
    enriched["items"].pop(1)
    with (
        search_server(store, SearchService(FakeEmbedding()), monkeypatch) as origin,
        sync_api.sync_playwright() as p,
    ):
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        pending = []
        page.route("**/api/search", lambda route: route.fulfill(json=first))
        page.route("**/api/search/enrich", lambda route: pending.append(route))
        page.goto(origin + "/#search")
        page.get_by_role("textbox", name="찾을 메일").fill("ABC123")
        page.get_by_role("main").get_by_role("button", name="검색", exact=True).click()
        headings = page.locator(".search-group h3")
        sync_api.expect(headings).to_have_text(["키워드 선두", "종합 선두", "의미 선두"])
        pending[0].fulfill(json=enriched)
        sync_api.expect(headings).to_have_text(["의미 선두", "종합 선두", "키워드 선두"])
        page.get_by_label("결과 정렬").select_option("keyword")
        sync_api.expect(headings.first).to_have_text("키워드 선두")
        browser.close()


def test_health_poll_priority_navigation_and_stage_table(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    artifacts = WEB_DIST.parents[1] / ".pytest_cache/b-screens"
    artifacts.mkdir(parents=True, exist_ok=True)
    with (
        search_server(store, SearchService(FakeEmbedding()), monkeypatch) as origin,
        sync_api.sync_playwright() as p,
    ):
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        state = {"status": "ok", "search_warmup": {"ready": True}, "build": None}
        offline = False
        health_status = 200

        def health(route):
            if offline:
                route.abort("connectionrefused")
            else:
                route.fulfill(json=state, status=health_status)

        page.route("**/api/health", health)
        page.route(
            "**/api/settings/mailbox", lambda route: route.fulfill(json={"show_interpretation_pending": True})
        )
        page.route(
            "**/api/settings/viewer", lambda route: route.fulfill(json={"block_external_images": False})
        )
        page.route(
            "**/api/settings/office",
            lambda route: route.fulfill(
                json={
                    "enabled": False,
                    "available": {"Word": True, "Excel": True, "PowerPoint": True},
                    "pending": 0,
                    "detected_types": {},
                }
            ),
        )
        page.route(
            "**/api/builds/current",
            lambda route: route.fulfill(
                json={
                    "items": [],
                    "stages": [
                        {
                            "kind": kind,
                            "state": "queued",
                            "processed": 9,
                            "cumulative": 12,
                            "last_at": "2026-11-12",
                            "error": None,
                        }
                        for kind in [
                            "ingestion.normalize",
                            "triage.classify",
                            "attachments.extract",
                            "attachments.office",
                            "interpretation.recent",
                            "ingestion.okf_render",
                            "search.index",
                        ]
                    ],
                    "recent_errors": [{"time": "2026-11-12", "summary": f"오류 {n}"} for n in range(20)],
                }
            ),
        )
        page.clock.install()
        page.goto(origin + "/#search")
        badge = page.get_by_role("button", name="정상 대기", exact=True)
        sync_api.expect(badge).to_be_visible()
        state["build"] = {"state": "running", "kind": "search.index", "progress_done": 3, "progress_total": 8}
        page.clock.fast_forward(5000)
        sync_api.expect(
            page.get_by_role("button", name="가져오기 실행 중 · 검색 색인 · 3/8", exact=True)
        ).to_be_visible()
        state["build"].update(state="paused", pause_reason="user_active", resume_in_seconds=120)
        page.clock.fast_forward(5000)
        sync_api.expect(page.get_by_role("button", name="지금 재개", exact=True)).to_be_visible()
        state["search_warmup"] = {"ready": False}
        page.clock.fast_forward(5000)
        sync_api.expect(page.get_by_role("button", name="검색 준비 중", exact=True)).to_be_visible()
        state["recent_error"] = {"time": "2026-11-12", "summary": "서버 처리 중 오류 발생"}
        page.clock.fast_forward(5000)
        sync_api.expect(page.get_by_role("button", name="서버 오류 발생", exact=True)).to_be_visible()
        state = {"status": "ok", "search_warmup": {"ready": True}, "build": None}
        page.clock.fast_forward(5000)
        sync_api.expect(page.get_by_role("button", name="정상 대기", exact=True)).to_be_visible()
        health_status = 500
        page.clock.fast_forward(5000)
        sync_api.expect(page.get_by_role("button", name="서버 오류 발생", exact=True)).to_be_visible()
        offline = True
        page.clock.fast_forward(5000)
        sync_api.expect(page.get_by_role("button", name="서버 연결 끊김", exact=True)).to_be_visible()
        page.get_by_role("button", name="서버 연결 끊김", exact=True).click()
        page.clock.run_for(500)
        sync_api.expect(page.get_by_role("table", name="가져오기 단계 진행")).to_be_visible()
        sync_api.expect(page.locator("#build-progress tbody tr")).to_have_count(7)
        sync_api.expect(page.locator("#build-progress")).to_be_in_viewport()
        assert page.locator("#build-progress tbody tr").count() == 7
        assert page.locator(".recent-build-errors li").count() == 20
        page.screenshot(path=str(artifacts / "health-build-table.png"), full_page=True)
        browser.close()


def test_first_results_enrichment_and_stale_responses(
    store: Store, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")

    def payload(mid: int, title: str) -> dict:
        return {
            "items": [
                {
                    "mail_id": mid,
                    "thread_id": None,
                    "subject": title,
                    "sender_name": None,
                    "sender_address": None,
                    "date": None,
                    "record_only": False,
                    "preview": {"text": title, "highlights": []},
                    "attachments": [],
                    "location": None,
                }
            ],
            "page": 1,
            "has_more": False,
            "total": 1,
            "rewrite": {"query": title, "variants": [], "filters": {"from": None, "to": None, "people": []}},
            "filters": {"from": None, "to": None, "people": []},
            "people": [],
            "skipped": {},
            "timings": {},
        }

    with (
        search_server(store, SearchService(FakeEmbedding()), monkeypatch) as origin,
        sync_api.sync_playwright() as playwright,
    ):
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        pending = []
        page.route("**/api/search/enrich", lambda route: pending.append(route))
        page.route(
            "**/api/search",
            lambda route: route.fulfill(
                json=payload(
                    1 if route.request.post_data_json["question"] == "first" else 2,
                    route.request.post_data_json["question"],
                )
            ),
        )
        page.goto(origin + "/#search")
        page.get_by_role("textbox", name="찾을 메일").fill("first")
        page.get_by_role("main").get_by_role("button", name="검색", exact=True).click()
        sync_api.expect(page.get_by_role("heading", name="first", exact=True)).to_be_visible()
        sync_api.expect(page.get_by_text("검색 결과 보강 중…", exact=True)).to_be_visible()
        page.get_by_role("textbox", name="찾을 메일").fill("second")
        page.get_by_role("main").get_by_role("button", name="검색", exact=True).click()
        sync_api.expect(page.get_by_role("heading", name="second", exact=True)).to_be_visible()
        page.wait_for_timeout(100)
        assert len(pending) == 2
        pending[0].fulfill(json=payload(99, "stale"))
        pending[1].fulfill(json=payload(3, "extra"))
        sync_api.expect(page.get_by_text("보강된 결과 1건 추가", exact=True)).to_be_visible()
        sync_api.expect(page.get_by_role("heading", name="extra", exact=True)).to_be_visible()
        assert page.get_by_role("heading", name="stale", exact=True).count() == 0
        assert page.locator(".search-group").count() == 2
        page.screenshot(path=str(tmp_path / "search-enriched.png"), full_page=True)
        browser.close()


def test_new_search_aborts_http_and_server_stops_at_boundary(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
    vectors = []
    keyword = _Request.keyword
    vector = _Request.vector

    def blocked_keyword(self: _Request, query: str) -> list[int]:
        if query == "old":
            entered.set()
            release.wait(5)
        return keyword(self, query)

    def tracked_vector(self: _Request, query: str) -> list[int]:
        vectors.append(query)
        return vector(self, query)

    class Service(SearchService):
        def search(self, *args, **kwargs):
            try:
                return super().search(*args, **kwargs)
            except InterruptedError:
                cancelled.set()
                raise

    monkeypatch.setattr(_Request, "keyword", blocked_keyword)
    monkeypatch.setattr(_Request, "vector", tracked_vector)
    with (
        search_server(store, Service(FakeEmbedding()), monkeypatch) as origin,
        sync_api.sync_playwright() as p,
    ):
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        failures = []
        page.on("requestfailed", lambda req: failures.append(req.url))
        try:
            page.goto(origin + "/#search")
            page.get_by_role("textbox", name="찾을 메일").fill("old")
            page.get_by_role("main").get_by_role("button", name="검색", exact=True).click()
            assert entered.wait(2)
            page.get_by_role("textbox", name="찾을 메일").fill("new")
            page.get_by_role("main").get_by_role("button", name="검색", exact=True).click()
            sync_api.expect(page.get_by_text("검색어 · new · 0개 결과(스레드별)", exact=True)).to_be_visible()
            page.wait_for_timeout(100)
            release.set()
            assert cancelled.wait(2)
            assert "old" not in vectors
            assert any(url.endswith("/api/search") for url in failures)
        finally:
            release.set()
            browser.close()


def test_setup_next_is_enabled_after_first_searchable_wave(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    service = SearchService(FakeEmbedding())
    with search_server(store, service, monkeypatch) as origin, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        usable = False
        page.route(
            "**/api/setup",
            lambda route: route.fulfill(
                json={
                    "completed": False,
                    "current_step": 5,
                    "embedding_model": "fake",
                    "model_locked": True,
                    "data_dir": "synthetic",
                    "ollama_tested": True,
                }
            ),
        )
        page.route(
            "**/api/builds/current",
            lambda route: route.fulfill(
                json={
                    "items": [
                        {
                            "id": 1,
                            "kind": "initial",
                            "state": "running",
                            "error": None,
                            "usable": usable,
                            "searchable_mails": 3,
                            "remaining_mails": 6,
                            "steps": [],
                        }
                    ]
                }
            ),
        )
        page.route("**/api/schedule", lambda route: route.fulfill(json={"items": [], "morning": "08:30"}))
        page.goto(origin)
        sync_api.expect(page.get_by_role("button", name="다음", exact=True)).to_be_disabled()
        usable = True
        sync_api.expect(
            page.get_by_text(
                "바로 쓸 수 있음 · 메일 3통 검색 가능(인용에서 되살린 이전 메일 포함)"
                " · 나머지 처리는 배경에서 진행 중",
                exact=True,
            )
        ).to_be_visible()
        sync_api.expect(page.get_by_role("button", name="다음", exact=True)).to_be_enabled()
        page.get_by_role("button", name="다음", exact=True).click()
        sync_api.expect(page.get_by_role("heading", name="6. 일정 등록", exact=True)).to_be_visible()
        browser.close()


@contextmanager
def search_server(store: Store, service: SearchService, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    if not (WEB_DIST / "index.html").is_file():
        pytest.fail("브라우저 시험 전에 cd web && npm run build 필요")
    holder = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        holder["store"] = open_store(store.data_dir)
        try:
            yield
        finally:
            holder.pop("store").close()

    app = FastAPI(lifespan=lifespan)
    runtime = SearchRuntime(Settings(data_dir=store.data_dir))
    monkeypatch.setattr(runtime, "service", lambda conn: service)
    app.include_router(make_router(lambda: holder["store"], runtime))
    app.include_router(viewer_router(lambda: holder["store"], viewer_services))

    @app.get("/api/health")
    async def health() -> dict:
        return {"status": "ok", "version": "synthetic"}

    @app.get("/api/setup")
    async def setup() -> dict:
        return {"completed": True}

    @app.get("/api/builds/current")
    async def builds() -> dict:
        return {"items": []}

    @app.get("/mail/{mid}")
    async def viewer(mid: int) -> FileResponse:
        return FileResponse(WEB_DIST / "index.html")

    app.mount("/", StaticFiles(directory=WEB_DIST, html=True))
    with socket.socket() as port_socket:
        port_socket.bind(("127.0.0.1", 0))
        port = port_socket.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=frozenset({f"127.0.0.1:{port}"}),
        allowed_origins=frozenset({origin}),
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="critical",
            access_log=False,
            timeout_graceful_shutdown=5,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    try:
        yield origin
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_search_chips_threads_pagination_and_viewer(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    with store.batch() as conn:
        for mid in (1, 2, 3):
            add_mail(conn, mid, state="record_only" if mid == 2 else "indexed")
        raw = MessageBag(props={PR_BODY: Prop(PT_UNICODE, BODY.encode("utf-16-le"))}).to_bytes()
        raw_id = conn.execute(
            "INSERT INTO raw_object(blob_hash,format,size,captured_at) VALUES (?,'pst_props',?,'2026-01-10')",
            (store.blobs.put(raw), len(raw)),
        ).lastrowid
        conn.execute(
            "UPDATE mail SET sender_name='검수자',sender_address='review@example.test',canonical_raw_id=?",
            (raw_id,),
        )
        conn.execute("UPDATE mail SET received_at='2026-01-10T10:00:00Z' WHERE id IN (1,2)")
        conn.execute("UPDATE mail SET received_at='2026-02-10T10:00:00Z' WHERE id=3")
        conn.execute("INSERT INTO thread(id,title) VALUES(1,'합성 검색 시험')")
        conn.execute(
            "INSERT INTO thread_member(mail_id,thread_id,link_basis) VALUES(1,1,'root'),(2,1,'root')"
        )
    embedding = FakeEmbedding()
    run_index(indexer(store, embedding)[0])
    llm_calls = []

    def rewrite(question: str, today: date) -> str:
        llm_calls.append(question)
        return json.dumps(
            {
                "query": "예산",
                "variants": ["budget"],
                "filters": {"people": ["검수자"], "from": "2026-01-01", "to": "2026-01-31"},
            }
        )

    service = SearchService(embedding, rewrite_call=rewrite, tuning=replace(TUNING, page_size=1))
    with search_server(store, service, monkeypatch) as origin, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        requests = []
        page.on(
            "request",
            lambda req: (
                requests.append(req.post_data_json)
                if req.url == origin + "/api/search" and req.method == "POST"
                else None
            ),
        )
        page.goto(origin + "/#search")
        page.get_by_role("textbox", name="찾을 메일").fill("1월 검수자의 예산 메일")
        page.get_by_role("main").get_by_role("button", name="검색", exact=True).click()
        sync_api.expect(page.get_by_role("button", name="기간 필터 지우기")).to_be_visible()
        assert page.locator(".search-hit").count() == 1
        assert page.locator("mark").count() > 0
        page.get_by_role("button", name="이 스레드에서 1통 더").click()
        assert page.locator(".search-hit").count() == 2
        sync_api.expect(page.get_by_text("기록 전용", exact=True)).to_be_visible()
        page.get_by_role("button", name="스레드 접기", exact=True).click()
        assert page.locator(".search-hit").count() == 1
        page.get_by_role("button", name="기간 필터 지우기").click()
        sync_api.expect(page.get_by_role("button", name="더 보기", exact=True)).to_be_visible()
        assert requests[-1]["previous_rewrite"]["query"] == "예산"
        assert requests[-1]["filters"]["from"] is None
        assert len(llm_calls) == 1
        page.get_by_role("button", name="더 보기", exact=True).click()
        sync_api.expect(page.locator(".search-group")).to_have_count(2)
        assert requests[-1]["page"] == 2 and "previous_rewrite" in requests[-1]
        page.get_by_text("기간·사람 필터 직접 더하기 / 고치기", exact=True).click()
        page.get_by_role("textbox", name="사람 추가", exact=True).fill("없는담당자")
        page.get_by_role("button", name="필터 적용", exact=True).click()
        sync_api.expect(
            page.get_by_role("button", name="없는담당자 · 찾지 못함(필터 제외) 고치기")
        ).to_be_visible()
        assert requests[-1]["filters"]["people"] == ["검수자", "없는담당자"]
        page.get_by_role("button", name="없는담당자 필터 지우기").click()
        sync_api.expect(page.get_by_role("button", name="없는담당자 필터 지우기")).to_have_count(0)
        assert requests[-1]["filters"]["people"] == ["검수자"]
        assert len(llm_calls) == 1
        assert requests[-1]["attachments"] is True
        page.get_by_role("checkbox", name="첨부 안에서도 찾기").uncheck()
        sync_api.expect(page.get_by_role("checkbox", name="첨부 안에서도 찾기")).to_be_enabled()
        assert requests[-1]["attachments"] is False and "previous_rewrite" in requests[-1]
        assert requests[-1]["filters"]["people"] == ["검수자"]
        assert len(llm_calls) == 1
        page.get_by_role("button", name="더 보기", exact=True).click()
        sync_api.expect(page.locator(".search-group")).to_have_count(2)
        # 화면에 넣는 질문·메일은 모두 위에서 만든 합성 데이터다.
        screenshot = tmp_path / "search-synthetic.png"
        page.screenshot(path=str(screenshot), full_page=True)
        link = page.locator(".search-hit-link").first
        href = link.get_attribute("href")
        assert "?chunk=" in href
        link.click()
        sync_api.expect(page).to_have_url(origin + href)
        sync_api.expect(page.locator('iframe[title="메일 본문"]')).to_be_visible()
        sync_api.expect(page.frame_locator('iframe[title="메일 본문"]').locator("body")).to_contain_text(
            "예산"
        )
        assert len(llm_calls) == 1
        browser.close()


def test_quality_candidates_adoption_run_and_disable(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    with store.batch() as conn:
        add_mail(conn, 1)
    embedding = FakeEmbedding()
    run_index(indexer(store, embedding)[0])
    monkeypatch.setattr(
        LlmGateway,
        "invoke",
        lambda *args, **kwargs: LlmResult(
            json.dumps({"questions": [{"question": "예산 검토 결과는?", "mail_id": 1, "type": "body"}]}),
            0,
            "fake",
            "ollama",
        ),
    )
    with (
        search_server(store, SearchService(embedding), monkeypatch) as origin,
        sync_api.sync_playwright() as playwright,
    ):
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(origin + "/#settings")
        page.get_by_role("tab", name="검색 품질", exact=True).click()
        quality = page.locator(".search-quality")
        quality.get_by_role("button", name="질문 후보 만들기").click()
        sync_api.expect(quality.get_by_role("button", name="채택", exact=True)).to_be_visible()
        quality.get_by_role("textbox", name="질문", exact=True).first.fill("예산 검토 의견은?")
        link = quality.get_by_role("link", name="메일 #1 열기").first
        assert link.get_attribute("href") == "/mail/1"
        quality.get_by_role("button", name="채택", exact=True).click()
        sync_api.expect(quality.get_by_text("회사 PC 사용자 세트 문항 1개", exact=True)).to_be_visible()
        quality.get_by_role("button", name="지금 평가").click()
        sync_api.expect(quality.get_by_text("평가를 마쳤습니다.", exact=True)).to_be_visible()
        sync_api.expect(quality.get_by_text("100.0%").first).to_be_visible()
        sync_api.expect(quality.get_by_text("P2 이후", exact=True)).to_be_visible()
        page.screenshot(path=str(tmp_path / "quality-synthetic.png"), full_page=True)
        quality.get_by_text("사용 · 예산 검토 의견은?", exact=True).click()
        quality.get_by_role("checkbox", name="평가에 사용(끄려면 선택 해제 후 저장)").uncheck()
        quality.get_by_role("button", name="문항 저장", exact=True).click()
        sync_api.expect(quality.get_by_text("끔 · 예산 검토 의견은?", exact=True)).to_be_visible()
        sync_api.expect(quality.get_by_role("button", name="지금 평가")).to_be_disabled()
        browser.close()
