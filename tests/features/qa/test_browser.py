"""질문 화면: 실제 질문 API와 러너, 합성 메일, 순차 가짜 모델만 사용한다."""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from langchain_core.messages import HumanMessage

from mailmgr.app.assembly import open_store, viewer_services
from mailmgr.app.qa_api import make_router
from mailmgr.app.qa_read import QaReader
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.viewer_api import make_router as viewer_router
from mailmgr.core.llm.gateway import LlmResult
from mailmgr.features.qa import runner as execution
from mailmgr.features.qa.domain.answer import Answer, Citation, Excerpt
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.ports import Deps, TokenUsage
from mailmgr.features.qa.settings import save_trace_enabled

from .conftest import add_mail
from .fakes import BODY, FakeLlm, FakeSearch

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


@pytest.fixture
def screen(qa_store, monkeypatch):
    from pathlib import Path

    sync_api = pytest.importorskip("playwright.sync_api")
    dist = Path(__file__).resolve().parents[3] / "web/dist"
    assert (dist / "index.html").exists(), "먼저 화면을 빌드하세요"
    with qa_store.batch() as conn:
        add_mail(conn, 1, body=BODY, restored=True)
        add_mail(conn, 2, body="다른 합성 근거입니다.", restored=True)
    # 상세 기록은 기본 켜짐이다. 화면 시험은 꺼진 상태를 기준으로 쓰고, 켜진 화면은 따로 본다.
    monkeypatch.delenv("MAILMGR_QA_TRACE", raising=False)
    save_trace_enabled(qa_store.config, False)
    state = SimpleNamespace(
        release=threading.Event(),
        script_ready=threading.Event(),
        completed=True,
        trace=False,
        asks=0,
        answer="**납품 일정**은 확정되었습니다. [1](#cite-1-0)",
        citations=(Citation(1, "mail", 1, excerpts=(Excerpt(0, BODY, BODY, "mail", "body", None, None),)),),
        removed=0,
        notices=(),
        not_found=(),
        outcome="answered",
        error=None,
        used=TokenUsage(),
        event=None,
        finish_tool=threading.Event(),
        events=False,
        answer_units=(),
        compact_llm=None,
    )
    process = dict(
        nodes=[dict(stage="verify", elapsed_s=1, seconds=1)],
        steps=[dict(tool="search_evidence", seconds=0.1)],
        searched=[dict(query="납품", date_from="2026-11-01")],
        research_count=2,
        removed=[dict(text="확인되지 않은 문장", reason="unsupported")],
    )

    def scripted_run(*args, **kwargs):
        kwargs["progress"]("verify")
        state.used += TokenUsage(12345, 6000, 456)
        event = kwargs["event"]
        event(dict(type="tokens", input=12345, cached_input=6000, output=456))
        state.event = event
        state.record = kwargs["trace"]
        state.script_ready.set()
        if state.events:
            event(
                dict(
                    type="tool_start",
                    id="call-1",
                    name="search_evidence",
                    args={"query": "합성 검색"},
                    forced=True,
                )
            )
            assert state.finish_tool.wait(30)
            event(
                dict(
                    type="tool_end",
                    id="call-1",
                    status="done",
                    seconds=0.4,
                    repeated=True,
                    summary={"evidence_count": 2},
                    tokens={"input": 8120, "cached_input": 20, "output": 640},
                )
            )
            event(
                dict(
                    type="draft_delta",
                    attempt=1,
                    text="<b>초안</b> **글자** [링크](https://external.invalid)",
                )
            )
            event(
                dict(
                    type="draft",
                    attempt=1,
                    text="<b>초안</b> **글자** [링크](https://external.invalid)",
                    outcome="unsourced",
                    unsourced_count=3,
                )
            )
            event(dict(type="draft_delta", attempt=2, text="첫 조각"))
            event(dict(type="draft_delta", attempt=2, text=" · 둘째 조각"))
            event(dict(type="draft", attempt=2, text="첫 조각 · 둘째 조각", outcome="accepted"))
            event(dict(type="verify", kept=1, removed=[{"text": "<b>뺀 문장</b>", "reason": "unsupported"}]))
        # 진짜 실행처럼 중지 신호를 따른다. 중지된 턴이 자리를 붙잡으면 다시 시도가 409가 된다.
        cancelled = execution.question_cancelled.get() or (lambda: False)
        deadline = time.monotonic() + 30
        while not state.release.wait(0.05):
            if cancelled():
                raise InterruptedError("stopped")
            assert time.monotonic() < deadline, "시험 대본 해제 시간 초과"
        if state.error:
            raise state.error
        # 러너는 장부를 받은 뒤에만 대화 문맥을 저장한다. 수동 압축 시험이 압축할 문맥을 남긴다.
        kwargs["observe_ledger"](Ledger())
        kwargs["on_messages"]([HumanMessage("이전 합성 문맥 " * 800)], [[]])
        model = FakeLlm(dict(answer=state.answer))
        result = model.call("qa_main", [])
        answer = Answer(
            json.loads(result.text)["answer"],
            state.citations,
            tuple(c.mail_id for c in state.citations if c.mail_id),
            state.outcome,
            state.removed,
            state.not_found,
            state.notices,
            state.answer_units,
        )
        return RunResult(answer, Ledger(), process, 1, 1, 2)

    monkeypatch.setattr(execution, "run", scripted_run)
    holder = {}

    @asynccontextmanager
    async def lifespan(app):
        store = open_store(qa_store.data_dir, qa_store.config.config_dir)

        def deps(own):
            from mailmgr.features.qa.settings import load_tool_choice

            conn = own.reader()
            own.on_close(conn.close)
            read = QaReader(conn, own.data_dir, own.config)
            return Deps(
                read=read,
                search=FakeSearch(read, outcomes=[]),
                llm=state.compact_llm or SimpleNamespace(usage=lambda: state.used),
                now=lambda: datetime.now().astimezone(),
                skills=(),
                tools=load_tool_choice(own.config),
            )

        runner = execution.QaRunner(store.data_dir, deps, config=store.config)
        holder.update(store=store, runner=runner)
        try:
            yield
        finally:
            state.finish_tool.set()
            state.release.set()
            runner.close()
            store.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(make_router(lambda: holder["store"], lambda: holder["runner"]))
    app.include_router(viewer_router(lambda: holder["store"], viewer_services))

    @app.get("/api/setup")
    def setup():
        return {"completed": state.completed}

    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": "synthetic"}

    @app.get("/api/builds/current")
    def builds():
        return {"items": []}

    @app.get("/mail/{mid}")
    def viewer(mid: int):
        return FileResponse(dist / "index.html")

    app.mount("/", StaticFiles(directory=dist, html=True))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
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
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1500, "height": 950})
            page.set_default_timeout(5000)
            page.on(
                "request",
                lambda req: (
                    setattr(state, "asks", state.asks + 1) if req.url.endswith("/api/qa/ask") else None
                ),
            )
            state.page, state.origin, state.expect, state.store = page, origin, sync_api.expect, qa_store
            yield state
            browser.close()
    finally:
        state.finish_tool.set()
        state.release.set()
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def developer_mode(screen):
    """실행 내역과 토큰 상세 화면의 기본 펼침 동작을 검사한다."""
    screen.page.add_init_script("localStorage.setItem('mailmgr.qa.developer', 'on')")


def submit(s, *, finish=True):
    s.page.goto(s.origin + "/#ask")
    s.page.get_by_role("textbox", name="질문 입력").fill("납품 일정은?")
    s.page.get_by_role("button", name="보내기", exact=True).click()
    s.expect(s.page.get_by_role("button", name="중지", exact=True)).to_be_enabled()
    assert s.script_ready.wait(5)
    if finish:
        s.release.set()
        s.expect(s.page.get_by_role("button", name="출처 1 열기").first).to_be_visible()


def test_reader_and_developer_switch_during_stream(screen):
    s = screen
    page = s.page
    page.set_viewport_size({"width": 1366, "height": 768})
    dest = Path(".pytest_cache/qa-modes")
    dest.mkdir(parents=True, exist_ok=True)
    submit(s, finish=False)
    mode = page.get_by_role("button", name="개발자 모드", exact=True)
    s.expect(mode).to_have_attribute("aria-pressed", "false")
    s.expect(page.locator(".qa-process-trigger")).to_have_attribute("aria-expanded", "false")
    s.event(dict(type="model_start", stage="qa_main", call=1))
    s.event(dict(type="tool_start", id="read", name="read_mail", args={"mail_id": 1}))
    s.event(dict(type="tool_end", id="read", status="done", seconds=0.2, summary={"mail_count": 1}))
    s.event(dict(type="draft_delta", attempt=1, text="**납품 일정**은 확정되었습니다. [1]"))
    preview = page.locator(".qa-preview")
    s.expect(preview.locator("strong")).to_have_text("납품 일정")
    s.event(dict(type="draft_delta", attempt=1, text="\n\n|항목|예정일|\n|---|---|\n|납품|11월 20일|"))
    s.expect(preview.locator("table")).to_be_visible()
    page.screenshot(path=dest / "draft.png")
    s.event(
        dict(
            type="draft_delta",
            attempt=1,
            text="\n\n[x](/mail/1) ![y](https://external.invalid/a.png) <b>z</b>",
        )
    )
    s.expect(preview.get_by_text("x", exact=False).last).to_be_visible()
    assert preview.locator("img, a, button, b").count() == 0
    mode.click()
    inspector = page.get_by_role("region", name="실행 진단")
    s.expect(inspector).to_contain_text("12,345")
    s.expect(inspector).to_contain_text("SSE 연결됨")
    inspector.locator("summary").click()
    inspector.get_by_role("button", name="도구", exact=True).click()
    s.expect(inspector.locator("tbody tr")).to_have_count(2)
    s.expect(inspector).to_contain_text("read_mail")
    page.screenshot(path=dest / "developer.png")
    mode.click()
    s.expect(inspector).to_have_count(0)
    s.event(dict(type="draft_delta", attempt=1, reset=True, text="새 초안"))
    s.expect(preview).to_contain_text("새 초안")
    s.expect(preview.locator("table")).to_have_count(0)
    s.event(dict(type="draft", attempt=1, outcome="unsourced", text="새 초안"))
    s.expect(preview).to_have_count(0)
    s.release.set()
    s.expect(page.locator(".qa-final")).to_be_visible()
    page.mouse.move(0, 0)
    page.screenshot(path=dest / "reader.png")
    open_source(s)
    s.expect(page.get_by_role("button", name="대화 목록 펼치기")).to_be_visible()
    page.keyboard.press("Escape")
    s.expect(page.get_by_role("button", name="대화 목록 접기")).to_be_visible()
    assert s.asks == 1


def test_reader_commands_context_and_title_search(screen):
    s = screen
    submit(s)
    s.page.get_by_role("button", name="명령과 스킬").click()
    s.expect(s.page.get_by_role("listbox")).to_be_visible()
    s.page.keyboard.press("Escape")
    s.page.locator(".qa-context").click()
    s.page.get_by_role("dialog", name="문맥 내역").get_by_role("button", name="압축").click()
    s.expect(s.page.get_by_role("dialog", name="대화 압축")).to_be_visible()
    s.page.keyboard.press("Escape")
    s.expect(s.page.get_by_role("dialog")).to_have_count(0)
    search = s.page.get_by_role("searchbox", name="대화 제목 검색")
    search.fill("존재하지 않는 제목")
    s.expect(s.page.get_by_text("일치하는 대화가 없습니다.")).to_be_visible()
    search.fill("납품")
    s.expect(s.page.locator(".qa-sidebar").get_by_text("납품 일정은?", exact=True)).to_be_visible()
    assert s.asks == 1


def test_settings_toggle_persists_for_chat(screen):
    s = screen
    s.page.goto(s.origin + "/#settings")
    setting = s.page.get_by_role("switch", name="개발자 모드", exact=True)
    s.expect(setting).not_to_be_checked()
    setting.click()
    s.page.reload()
    s.expect(setting).to_be_checked()
    submit(s)
    s.expect(s.page.locator(".qa-inspector")).to_be_visible()
    s.expect(s.page.get_by_role("button", name="상세 기록 불러오기")).to_have_count(0)
    s.page.get_by_role("button", name="개발자 모드", exact=True).click()
    s.page.goto(s.origin + "/#settings")
    s.expect(setting).not_to_be_checked()


def slash_screen(s):
    s.page.route(
        "**/api/qa/tools",
        lambda route: route.fulfill(
            json={
                "agents": [
                    {
                        "stage": "qa_main",
                        "skills": [
                            {
                                "name": "reply",
                                "description": "회신 초안",
                                "invocation": "user",
                                "enabled": True,
                            },
                            {
                                "name": "period_digest",
                                "description": "기간 정리",
                                "invocation": "auto",
                                "enabled": True,
                            },
                            {
                                "name": "off_one",
                                "description": "꺼진 스킬",
                                "invocation": "auto",
                                "enabled": False,
                            },
                        ],
                    }
                ]
            }
        ),
    )
    s.page.goto(s.origin + "/#ask")
    return s.page.get_by_role("textbox", name="질문 입력"), s.page.get_by_role("listbox")


def test_slash_menu_lists_enabled_skills_and_filters(screen):
    s = screen
    field, menu = slash_screen(s)
    field.fill("/")
    s.expect(menu.get_by_role("group", name="명령", exact=True)).to_be_visible()
    skills = menu.get_by_role("group", name="스킬", exact=True)
    s.expect(skills.get_by_role("option")).to_have_count(2)
    s.expect(skills.get_by_role("option", name="/reply", exact=False)).to_contain_text("직접 호출")
    s.expect(skills.get_by_role("option", name="/period_digest", exact=False)).to_contain_text("자동")
    s.expect(skills.get_by_text("/off_one", exact=True)).to_have_count(0)
    field.fill("/re")
    s.expect(skills.get_by_role("option")).to_have_count(1)
    s.expect(skills.get_by_role("option")).to_contain_text("/reply")
    field.fill("/zz")
    s.expect(menu).to_contain_text("맞는 명령 없음")


def test_slash_menu_keys_and_click(screen):
    s = screen
    field, menu = slash_screen(s)
    field.fill("/")
    digest = menu.get_by_role("option", name="/period_digest", exact=False)
    s.expect(digest).to_be_visible()
    for _ in range(menu.get_by_role("option").count()):
        field.press("ArrowDown")
        if digest.get_attribute("aria-selected") == "true":
            break
    s.expect(digest).to_have_attribute("aria-selected", "true")
    field.press("Enter")
    s.expect(s.page.get_by_role("group", name="명령 /period_digest")).to_be_visible()
    s.page.get_by_role("button", name="명령 /period_digest 지우기").click()
    field.fill("/")
    field.press("Escape")
    s.expect(menu).to_have_count(0)
    s.expect(field).to_have_value("/")
    field.fill("/r")
    menu.get_by_role("option", name="/reply", exact=False).click()
    s.expect(s.page.get_by_role("group", name="명령 /reply")).to_be_visible()
    assert s.asks == 0


def test_slash_menu_ignores_enter_while_composing(screen):
    s = screen
    field, menu = slash_screen(s)
    field.fill("/reply")
    s.expect(menu.get_by_role("option", name="/reply", exact=False)).to_be_visible()
    field.evaluate(
        'field => field.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true }))'
    )
    field.dispatch_event("keydown", {"key": "Enter"})
    s.expect(menu).to_be_visible()
    s.expect(s.page.get_by_role("group", name="명령 /reply")).to_have_count(0)
    field.evaluate('field => field.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true }))')
    field.press("Enter")
    s.expect(s.page.get_by_role("group", name="명령 /reply")).to_be_visible()
    assert s.asks == 0


def test_slash_chip_backspace_and_x(screen):
    s = screen
    field, menu = slash_screen(s)
    field.fill("/reply")
    s.expect(menu.get_by_role("option", name="/reply", exact=False)).to_be_visible()
    field.press("Space")
    chip = s.page.get_by_role("group", name="명령 /reply")
    s.expect(chip).to_be_visible()
    field.fill("리플")
    field.press("Home")
    field.press("Backspace")
    s.expect(chip).to_have_count(0)
    s.expect(field).to_have_value("리플")
    field.fill("/reply")
    field.press("Tab")
    s.page.get_by_role("button", name="명령 /reply 지우기").click()
    s.expect(chip).to_have_count(0)
    s.expect(field).to_have_value("")


def test_slash_chip_survives_reload_in_bubble(screen):
    s = screen
    field, menu = slash_screen(s)
    field.fill("/reply")
    menu.get_by_role("option", name="/reply", exact=False).click()
    field.fill("리플 검토")
    with s.page.expect_request("**/api/qa/ask") as request:
        field.press("Enter")
    assert request.value.post_data_json["question"] == "/reply 리플 검토"
    s.release.set()
    bubble = s.page.locator(".qa-question")
    s.expect(bubble.get_by_role("group", name="명령 /reply")).to_be_visible()
    s.expect(bubble).to_contain_text("리플 검토")
    s.expect(s.page.get_by_role("button", name="출처 1 열기").first).to_be_visible()
    s.page.reload()
    s.expect(bubble.get_by_role("group", name="명령 /reply")).to_be_visible()
    s.expect(bubble).to_contain_text("리플 검토")


def select_slash(field, menu, name):
    field.fill(f"/{name}")
    menu.get_by_role("option", name=f"/{name} ", exact=False).click()


def test_builtin_commands_run_locally(screen):
    s = screen
    field, menu = slash_screen(s)
    s.page.route("**/api/qa/conversations/*/context", lambda route: route.fulfill(json=context_value()))
    s.page.route("**/api/llm/models", lambda route: route.fulfill(json={"items": []}))
    submit(s)
    original_asks = s.asks
    for name in ("new", "clear"):
        select_slash(field, menu, name)
        s.expect(s.page).to_have_url(s.origin + "/#ask")
        s.expect(s.page.locator(".qa-toolbar h3")).to_have_text("새 대화")
        s.expect(s.page.get_by_text("메일에 대해 질문해 보세요.")).to_be_visible()
        s.expect(field).to_have_value("")
        s.page.get_by_role("button", name="납품 일정은?", exact=True).click()
        s.expect(s.page.get_by_role("region", name="최종 답변")).to_be_visible()

    select_slash(field, menu, "context")
    s.expect(s.page.get_by_role("dialog", name="문맥 내역")).to_be_visible()
    s.page.keyboard.press("Escape")
    select_slash(field, menu, "model")
    s.expect(s.page.get_by_role("menu")).to_contain_text("메인 에이전트 모델 · 다음 질문부터")
    s.page.keyboard.press("Escape")

    select_slash(field, menu, "rename")
    field.fill("리플 회신")
    with s.page.expect_request(lambda request: request.method == "PATCH") as rename:
        field.press("Enter")
    assert rename.value.post_data_json == {"title": "리플 회신"}
    s.expect(s.page.get_by_role("button", name="리플 회신", exact=True)).to_be_visible()
    s.expect(field).to_have_value("")

    select_slash(field, menu, "help")
    s.expect(menu.get_by_role("option")).to_have_count(9)
    s.expect(field).to_have_value("")
    field.press("Escape")

    s.compact_llm = FakeLlm(LlmResult("합성 압축 요약", 1, "fake", "fake"))
    select_slash(field, menu, "compact")
    field.fill("결정 사항 위주")
    with s.page.expect_request("**/api/qa/conversations/*/compact") as compact:
        field.press("Enter")
    assert compact.value.post_data_json == {"instructions": "결정 사항 위주"}
    s.expect(s.page.get_by_text(re.compile(r"대화를 압축함 · 수동"))).to_be_visible()
    s.expect(field).to_have_value("")
    field.fill("/new")
    s.page.get_by_role("button", name="보내기", exact=True).click()
    s.expect(s.page.locator(".qa-toolbar h3")).to_have_text("새 대화")
    assert s.asks == original_asks


def test_rename_without_argument_explains(screen):
    s = screen
    field, menu = slash_screen(s)
    submit(s)
    original_asks = s.asks
    requests = []
    s.page.on("request", lambda request: requests.append(request) if request.method == "PATCH" else None)
    select_slash(field, menu, "rename")
    field.press("Enter")
    s.expect(s.page.get_by_role("alert")).to_have_text("새 이름을 함께 적어 주세요")
    s.expect(field).to_have_value("")
    assert s.asks == original_asks and requests == []


def test_empty_conversation_disables_compact(screen):
    s = screen
    field, menu = slash_screen(s)
    field.fill("/")
    for name in ("compact", "context", "rename"):
        s.expect(menu.get_by_role("option", name=f"/{name} ", exact=False)).to_have_attribute(
            "aria-disabled", "true"
        )
    field.fill("/compact")
    field.press("Enter")
    s.expect(field).to_have_value("/compact")
    s.expect(s.page.get_by_role("group", name="명령 /compact")).to_have_count(0)
    assert s.asks == 0


@pytest.mark.parametrize("new_command", ["new", "clear"])
def test_builtin_commands_while_running(screen, new_command):
    s = screen
    field, menu = slash_screen(s)
    s.page.route("**/api/llm/models", lambda route: route.fulfill(json={"items": []}))
    submit(s, finish=False)
    field.fill("/")
    for name in ("compact", "rename"):
        s.expect(menu.get_by_role("option", name=f"/{name} ", exact=False)).to_have_attribute(
            "aria-disabled", "true"
        )
    select_slash(field, menu, "model")
    s.expect(s.page.get_by_role("menu")).to_be_visible()
    s.page.keyboard.press("Escape")
    select_slash(field, menu, "help")
    s.expect(menu.get_by_role("option")).to_have_count(9)
    field.press("Escape")
    s.expect(menu).to_have_count(0)
    field.fill(f"/{new_command}")
    s.expect(menu.get_by_role("option", name=f"/{new_command} ", exact=False)).to_have_attribute(
        "aria-disabled", "false"
    )
    select_slash(field, menu, new_command)
    s.expect(s.page).to_have_url(s.origin + "/#ask")
    s.expect(s.page.locator(".qa-toolbar h3")).to_have_text("새 대화")
    assert s.asks == 1


def open_source(s, number=1):
    s.page.get_by_role("button", name=f"출처 {number} 열기").first.click()
    s.expect(s.page.locator(".qa-viewer")).to_be_visible()


def settled_screenshot(s, path):
    """대화 상자·테마의 전환 애니메이션이 끝난 뒤 찍는다."""
    s.page.evaluate("Promise.all(document.getAnimations().map(a => a.finished.catch(() => null)))")
    s.page.screenshot(path=path)


def context_value(tokens=37000, *, enabled=True):
    return {
        "tokens": tokens,
        "limit": 100000,
        "threshold": 100000,
        "estimated": False,
        "auto_compact": enabled,
        "auto_compact_pct": 100,
        "last_compaction": {"created_at": "2026-12-01T04:20:00Z"},
        "breakdown": [
            {"key": key, "tokens": value}
            for key, value in zip(
                ("system", "tools", "summary", "messages", "tool_results", "reserve", "free"),
                (1000, 2000, 3000, tokens - 10000, 4000, 0, 100000 - tokens),
                strict=True,
            )
        ],
    }


@pytest.mark.usefixtures("developer_mode")
def test_context_indicator_breakdown_warnings_and_reload(screen):
    s = screen
    value = context_value()
    s.page.route("**/api/qa/conversations/*/context", lambda r: r.fulfill(json=value))
    s.page.goto(s.origin + "/#ask")
    s.expect(s.page.get_by_role("button", name=re.compile(r"문맥"))).to_have_count(0)
    submit(s, finish=False)
    context = s.page.get_by_role("button", name=re.compile(r"문맥"))
    s.expect(context).to_have_text("문맥 37k.0 / 100k.0토큰")
    for tokens, display in ((999, "999"), (1000, "1k.0")):
        s.event(dict(type="context", tokens=tokens, limit=100000, threshold=100000, estimated=True))
        s.expect(context).to_have_text(f"문맥 약 {display} / 100k.0토큰")
    for tokens in (88000, 96000):
        s.event(dict(type="context", tokens=tokens, limit=100000, threshold=100000, estimated=True))
        s.expect(context).to_have_text(
            f"문맥 약 {tokens // 1000}k.0 / 100k.0토큰 · 자동 압축까지 {(100000 - tokens) // 1000}%"
        )
    s.expect(context).to_have_class(re.compile(r"qa-context-critical"))
    s.release.set()
    s.expect(s.page.get_by_text("최종 답변", exact=True)).to_be_visible()
    value.update(context_value(96000))
    s.page.reload()
    s.expect(context).to_have_text("문맥 96k.0 / 100k.0토큰 · 자동 압축까지 4%")
    root = Path(".pytest_cache/qa-context-screen")
    root.mkdir(parents=True, exist_ok=True)
    settled_screenshot(s, root / "warning-light.png")
    context.click()
    details = s.page.get_by_role("dialog", name="문맥 내역")
    s.expect(details.locator("li")).to_have_count(7)
    s.expect(details).to_contain_text("96,000토큰")
    s.expect(details).to_contain_text("자동 압축: 켬 · 시점 100%")
    s.expect(details).to_contain_text("마지막 압축")
    assert sum(row["tokens"] for row in value["breakdown"][:5]) == 96000
    settled_screenshot(s, root / "breakdown-light.png")
    s.page.keyboard.press("Escape")
    s.page.get_by_role("button", name="테마 선택").click()
    s.page.get_by_role("menuitemradio", name="다크").click()
    context.click()
    s.expect(s.page.locator(".qa-root.dark").get_by_role("dialog", name="문맥 내역")).to_be_visible()
    settled_screenshot(s, root / "breakdown-dark.png")
    s.page.keyboard.press("Escape")
    value.update(context_value(enabled=False))
    s.page.reload()
    s.expect(context).to_have_text("문맥 37k.0 / 100k.0토큰 · 자동 압축 꺼짐")
    s.page.get_by_role("button", name="새 대화", exact=True).click()
    s.expect(context).to_have_count(0)


@pytest.mark.usefixtures("developer_mode")
def test_manual_compaction_instructions_progress_and_marker(screen):
    s = screen
    release = threading.Event()

    def summarize(_):
        assert release.wait(8)
        return LlmResult("<b>합성 요약</b> [자료](https://external.invalid)", 1, "fake", "fake")

    submit(s)
    s.compact_llm = FakeLlm(summarize)
    s.page.get_by_role("button", name="압축", exact=True).click()
    dialog = s.page.get_by_role("dialog", name="대화 압축")
    instructions = dialog.get_by_role("textbox", name="지시문(선택)")
    s.expect(instructions).to_have_attribute("maxlength", "500")
    instructions.fill("일정 중심으로 압축")
    try:
        with s.page.expect_request(re.compile(r"/api/qa/conversations/\d+/compact$")) as sent:
            dialog.get_by_role("button", name="압축", exact=True).click()
        assert sent.value.post_data_json == {"instructions": "일정 중심으로 압축"}
        s.expect(s.page.get_by_text(re.compile(r"대화 압축 중 · \d+초"))).to_be_visible()
    finally:
        release.set()
    marker = s.page.get_by_text(re.compile(r"대화를 압축함 · 수동 · 약 [\d,]+ → [\d,]+토큰"))
    s.expect(marker).to_be_visible()
    marker.click()
    s.expect(
        s.page.get_by_text("<b>합성 요약</b> [자료](https://external.invalid)", exact=True)
    ).to_be_visible()
    assert s.page.locator(".qa-compaction b, .qa-compaction a").count() == 0
    root = Path(".pytest_cache/qa-context-screen")
    root.mkdir(parents=True, exist_ok=True)
    settled_screenshot(s, root / "compaction-light.png")
    s.page.reload()
    s.expect(marker).to_be_visible()


@pytest.mark.usefixtures("developer_mode")
def test_auto_compaction_inside_turn_flow(screen):
    s = screen
    submit(s, finish=False)
    s.event(dict(type="compact_start", trigger="auto", before=52300, after=None, status="running"))
    process = s.page.locator(".qa-process")
    s.expect(process.get_by_text(re.compile(r"^대화 압축 중 · \d+초$"))).to_be_visible()
    s.event(dict(type="compact_end", trigger="auto", before=52300, after=6100, status="done"))
    s.expect(process.get_by_text("대화를 압축함 · 자동 · 약 52,300 → 6,100토큰", exact=True)).to_be_visible()
    s.expect(process.get_by_text(re.compile(r"대화 압축 중"))).to_have_count(0)
    s.release.set()
    s.expect(s.page.get_by_text("최종 답변", exact=True)).to_be_visible()


@pytest.mark.parametrize(
    ("status", "detail", "text"),
    [
        (409, "busy", "실행 중인 질문이 있어 지금은 압축할 수 없습니다."),
        (400, "too_small", "압축할 만큼 대화가 길지 않습니다."),
    ],
)
@pytest.mark.usefixtures("developer_mode")
def test_manual_compaction_errors_are_explained(screen, status, detail, text):
    s = screen
    submit(s)
    s.page.route(
        "**/api/qa/conversations/*/compact", lambda r: r.fulfill(status=status, json={"detail": detail})
    )
    s.page.get_by_role("button", name="압축", exact=True).click()
    dialog = s.page.get_by_role("dialog", name="대화 압축")
    dialog.get_by_role("button", name="압축", exact=True).click()
    s.expect(s.page.get_by_text(text, exact=True)).to_be_visible()
    s.expect(s.page.get_by_text(re.compile(r"대화 압축 중"))).to_have_count(0)


@pytest.mark.parametrize("disconnect", [False, True])
@pytest.mark.usefixtures("developer_mode")
def test_main_text_shows_in_flow_around_tool_rows_and_survives_reload(screen, disconnect):
    s = screen
    if disconnect:
        # SSE가 끊기면 턴 읽기(폴링)로 이어 받는다. 같은 자리에 보여야 한다.
        s.page.route("**/api/qa/turns/*/events?*", lambda r: r.abort())
    submit(s, finish=False)
    first = "<b>먼저</b> 발신자별로 [세어](https://external.invalid) 본다"
    s.event(dict(type="model_start", stage="qa_main", call=1))
    s.event(dict(type="model_end", stage="qa_main", call=1, status="ok"))
    # 옛 저장 형식에서는 설명도 먼저 초안 조각으로 왔다.
    s.event(dict(type="draft_delta", attempt=1, text=first))
    s.event(dict(type="assistant_text", call=1, attempt=1, text=first))
    s.event(dict(type="tool_start", id="t1", name="count_mails", args={}, forced=False))
    s.event(dict(type="tool_end", id="t1", status="done", seconds=0.2, summary={"count": 2}))
    s.event(dict(type="model_start", stage="qa_main", call=2))
    s.event(dict(type="model_end", stage="qa_main", call=2, status="ok"))
    s.event(dict(type="assistant_text", call=2, attempt=2, text="두 통이므로\n답을 낸다"))
    s.event(dict(type="draft_delta", attempt=3, text="옛 답옛 답"))
    s.event(dict(type="assistant_text", call=3, attempt=3, text="옛 답"))
    s.event(dict(type="draft", attempt=3, text="옛 답", outcome="accepted"))
    process = s.page.locator(".qa-process")

    def order():
        s.expect(process.locator(".qa-draft p")).to_have_text("근거 확인 전 초안")
        s.expect(process.locator(".qa-draft-body")).to_have_text("옛 답")
        s.expect(process.locator(".qa-assistant-text")).to_have_count(2)
        s.expect(process.get_by_text(first, exact=True)).to_be_visible()
        s.expect(process.locator(".qa-assistant-text").nth(1)).to_have_text("두 통이므로\n답을 낸다")
        text = process.inner_text()
        assert text.index(first) < text.index("count_mails(메일 개수 조회)") < text.index("두 통이므로")
        assert process.locator(".qa-assistant-text b, .qa-assistant-text a").count() == 0

    order()
    s.release.set()
    s.expect(s.page.get_by_text("최종 답변", exact=True)).to_be_visible()
    order()
    s.page.reload()
    order()
    root = Path(".pytest_cache/qa-context-screen")
    root.mkdir(parents=True, exist_ok=True)
    if not disconnect:
        settled_screenshot(s, root / "assistant-text-light.png")


@pytest.mark.usefixtures("developer_mode")
def test_turn_process_can_fold_while_running_and_reopen_after_answer(screen):
    s = screen
    submit(s, finish=False)
    turn = s.page.locator(".qa-turn")
    toggle = turn.get_by_role("button", name="실행 과정", exact=True)
    process = turn.locator(".qa-process")
    s.expect(toggle).to_have_attribute("aria-expanded", "true")
    s.event(dict(type="assistant_text", call=1, text="합성 메일을 셉니다."))
    s.event(dict(type="tool_start", id="count", name="count_mails", args={"subject": "합성 조건"}))
    count_tool = process.locator("details").filter(
        has=s.page.get_by_text("count_mails(메일 개수 조회)", exact=True)
    )
    count_tool.locator("summary").click()
    arguments = count_tool.get_by_text("입력", exact=True)
    s.expect(arguments).to_be_visible()
    toggle.click()
    s.expect(toggle).to_have_attribute("aria-expanded", "false")
    s.expect(process).not_to_be_visible()
    s.expect(turn.get_by_text("납품 일정은?", exact=True)).to_be_visible()
    s.expect(s.page.get_by_role("button", name="중지", exact=True)).to_be_enabled()
    status = turn.get_by_role("status")
    s.event(dict(type="stage", node="tools"))
    s.expect(status).to_have_text(re.compile(r"^근거 찾는 중 · \d+초$"))
    s.expect(status).not_to_have_text(status.inner_text())
    s.event(dict(type="stage", node="compose"))
    s.expect(status).to_have_text(re.compile(r"^답변 정리 중 · \d+초$"))

    s.event(dict(type="tool_end", id="count", status="done", summary={"count": 2}))
    s.event(dict(type="tool_start", id="skill", name="read_skill", args={"name": "reply"}))
    s.event(dict(type="skill_activated", id="skill", name="reply", invocation="automatic"))
    s.event(dict(type="tool_end", id="skill", status="done"))
    s.event(dict(type="draft", attempt=2, text="접힌 동안 보낸 초안", outcome="unsourced"))
    s.release.set()
    answer = turn.get_by_role("region", name="최종 답변")
    s.expect(answer).to_be_visible()
    s.expect(status).to_have_count(0)
    s.expect(process).not_to_be_visible()
    toggle.click()
    s.expect(process.get_by_text("합성 메일을 셉니다.", exact=True)).to_be_visible()
    s.expect(arguments).to_be_visible()
    s.expect(process.get_by_text("read_skill(스킬 읽기)", exact=True)).to_be_visible()
    s.expect(process.get_by_text("접힌 동안 보낸 초안", exact=True)).to_be_visible()
    s.expect(answer).to_be_visible()


@pytest.mark.usefixtures("developer_mode")
def test_subagent_details_update_in_place_and_survive_reload(screen):
    s = screen
    submit(s, finish=False)
    s.event(dict(type="skill_activated", name="reply", invocation="manual"))
    s.event(dict(type="tool_start", id="one", name="explore", args={"task": "첫 요청"}))
    s.event(dict(type="tool_start", id="two", name="explore", args={"task": "둘째 요청"}))
    s.expect(s.page.get_by_text("/reply", exact=True)).to_be_visible()
    first = s.page.get_by_role("button", name="explore(읽기/탐색) 내역 보기").first
    first.click()
    panel = s.page.locator(".qa-agent-sheet")
    s.expect(s.page.get_by_role("complementary", name="explore(읽기/탐색)")).to_be_visible()
    s.expect(s.page.get_by_role("textbox", name="질문 입력")).to_be_visible()
    s.expect(panel).to_contain_text("첫 요청")
    s.event(dict(type="subagent_step", parent_id="one", id="read", name="read_mail", status="running"))
    s.event(dict(type="subagent_text", parent_id="one", text="<b>첫 보고</b>"))
    s.event(dict(type="subagent_text", parent_id="two", text="둘째 보고"))
    s.expect(panel).to_contain_text("read_mail(메일 읽기)")
    s.expect(panel.get_by_text("<b>첫 보고</b>", exact=True)).to_be_visible()
    s.expect(panel).not_to_contain_text("둘째 보고")
    assert panel.locator("b").count() == 0
    s.event(dict(type="subagent_step", parent_id="one", id="read", name="read_mail", status="done"))
    s.event(dict(type="subagent_result", parent_id="one", status="done", summary={"evidence_count": 1}))
    s.expect(panel).to_contain_text("근거 1개")
    s.event(dict(type="tool_end", id="two", status="done", summary={"evidence_count": 2}))
    # 일부 호출은 tool_end를 받기 전에 같은 ID가 쓰인 새 호출을 보여 준다.
    s.event(dict(type="tool_start", id="one", name="explore", args={"task": "셋째 요청"}))
    s.event(dict(type="subagent_text", parent_id="one", text="셋째 보고"))
    s.event(dict(type="tool_end", id="one", status="done", summary={"evidence_count": 9}))
    s.expect(panel).to_contain_text("근거 1개")
    s.expect(panel).not_to_contain_text("근거 9개")
    s.expect(panel).not_to_contain_text("셋째 보고")
    s.page.keyboard.press("Escape")
    s.expect(panel).not_to_be_visible()
    s.expect(first).to_be_focused()
    first.click()
    toggle = s.page.get_by_role("button", name="실행 과정", exact=True)
    toggle.click()
    s.expect(panel).not_to_be_visible()
    toggle.click()
    s.release.set()
    s.expect(s.page.get_by_text("최종 답변", exact=True)).to_be_visible()
    s.page.reload()
    s.page.set_viewport_size({"width": 700, "height": 800})
    first.click()
    s.expect(s.page.get_by_role("dialog", name="explore(읽기/탐색)")).to_be_visible()
    s.expect(panel).to_contain_text("첫 보고")
    assert panel.bounding_box()["width"] == pytest.approx(700, abs=0.5)


def test_final_answer_marks_unverified_in_place_and_copies_verified_only(screen):
    s = screen
    s.answer = "앞 문장입니다. [1](#cite-1-0)\n\n뒤 문장입니다. [1](#cite-1-0)"
    s.answer_units = (
        {"text": "앞 문장입니다.", "verified": True, "citations": [1]},
        {"text": "<b>확인되지 않은 문장.</b>", "verified": False, "citations": []},
        {"text": "뒤 문장입니다.", "verified": True, "citations": [1]},
    )
    submit(s)
    card = s.page.get_by_role("region", name="최종 답변")
    for refresh in (False, True):
        if refresh:
            s.page.reload()
        s.expect(card).to_be_visible()
        body = card.inner_text()
        assert (
            body.index("앞 문장입니다.")
            < body.index("<b>확인되지 않은 문장.</b>")
            < body.index("뒤 문장입니다.")
        )
        row = card.locator(".qa-unverified")
        s.expect(row).to_have_text("<b>확인되지 않은 문장.</b>")
        s.expect(row).to_have_css("opacity", "0.75")
        assert row.locator("b, a, button").count() == 0
    s.page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    s.page.get_by_role("button", name="복사", exact=True).click()
    s.expect(s.page.get_by_text("답변을 복사했습니다.", exact=True)).to_be_visible()
    copied = s.page.evaluate("navigator.clipboard.readText()")
    assert "앞 문장입니다. [1]" in copied and "뒤 문장입니다. [1]" in copied
    assert "확인되지 않은" not in copied
    root = Path(".pytest_cache/qa-context-screen")
    root.mkdir(parents=True, exist_ok=True)
    settled_screenshot(s, root / "answer-light.png")
    s.page.get_by_role("button", name="테마 선택").click()
    s.page.get_by_role("menuitemradio", name="다크").click()
    settled_screenshot(s, root / "answer-dark.png")


@pytest.mark.parametrize(
    ("markdown", "structure", "rows"),
    [
        (
            "## 납품 현황\n\n"
            "| 차종 | 현황 |\n| --- | --- |\n"
            "| 합성 A | 출고 완료 [1](#cite-1-0) |\n"
            "| 합성 B | 생산 중 [1](#cite-1-0) |",
            "table",
            "tbody tr",
        ),
        (
            "## 납품 현황\n\n1. 합성 A 출고 완료 [1](#cite-1-0)\n2. 합성 B 생산 중 [1](#cite-1-0)",
            "ol",
            "li",
        ),
    ],
    ids=("table", "ordered-list"),
)
def test_unverified_notice_keeps_answer_block_intact(screen, markdown, structure, rows):
    s = screen
    s.answer = markdown
    s.answer_units = (
        {"text": "임시 일정은 확인되지 않았습니다.", "verified": False, "citations": []},
        {"text": "합성 A", "verified": True, "citations": [1]},
        {"text": "다음 주 일정은 확인되지 않았습니다.", "verified": False, "citations": []},
        {"text": "합성 B", "verified": True, "citations": [1]},
    )
    submit(s)
    card = s.page.get_by_role("region", name="최종 답변")
    for refresh in (False, True):
        if refresh:
            s.page.reload()
        block = card.locator(structure)
        s.expect(block).to_have_count(1)
        s.expect(block.locator(rows)).to_have_count(2)
        s.expect(block.get_by_role("button", name="출처 1 열기")).to_have_count(2)
        body = card.inner_text()
        assert (
            body.index("납품 현황")
            < body.index("임시 일정은 확인되지 않았습니다.")
            < body.index("다음 주 일정은 확인되지 않았습니다.")
            < body.index("합성 A")
            < body.index("합성 B")
        )


def test_new_conversation_accepts_a_queued_turn(screen):
    s = screen
    submit(s, finish=False)
    s.page.get_by_role("button", name="새 대화", exact=True).click()
    s.page.get_by_role("textbox", name="질문 입력").fill("독립 질문")
    s.page.get_by_role("button", name="보내기", exact=True).click()
    s.expect(s.page.get_by_text("대기 중", exact=True).first).to_be_visible()
    s.page.get_by_role("button", name="중지", exact=True).click()
    s.expect(s.page.get_by_text("중지됨", exact=True)).to_be_visible()
    s.release.set()


def test_agent_context_settings_persist_after_reload(screen):
    s = screen
    s.page.goto(s.origin + "/#settings")
    s.page.get_by_role("tab", name="에이전트", exact=True).click()
    auto = s.page.get_by_role("checkbox", name="자동 압축", exact=True)
    pct = s.page.get_by_role("spinbutton", name="자동 압축 시점(%)", exact=True)
    concurrent = s.page.get_by_role("spinbutton", name="동시 실행 수", exact=True)
    s.expect(auto).to_be_checked()
    s.expect(pct).to_have_value("100")
    s.expect(concurrent).to_have_value("3")
    auto.uncheck()
    pct.fill("80")
    concurrent.fill("5")
    s.page.get_by_role("button", name="실행 한도 저장", exact=True).click()
    s.expect(s.page.get_by_text("실행 한도를 저장했습니다.", exact=True)).to_be_visible()
    s.page.reload()
    s.page.get_by_role("tab", name="에이전트", exact=True).click()
    s.expect(auto).not_to_be_checked()
    s.expect(pct).to_have_value("80")
    s.expect(concurrent).to_have_value("5")


def test_agent_evidence_mode_persists_after_reload(screen):
    s = screen
    s.page.goto(s.origin + "/#settings")
    s.page.get_by_role("tab", name="에이전트", exact=True).click()
    mode = s.page.get_by_role("combobox", name="근거 방식", exact=True)
    s.expect(mode).to_have_value("grader")
    mode.select_option("direct")
    s.page.get_by_role("button", name="실행 한도 저장", exact=True).click()
    s.expect(s.page.get_by_text("실행 한도를 저장했습니다.", exact=True)).to_be_visible()
    s.page.reload()
    s.page.get_by_role("tab", name="에이전트", exact=True).click()
    s.expect(mode).to_have_value("direct")


def test_chunk_preview_visible_in_source_panel(screen):
    s = screen
    preview = "합성 근거 " * 50
    preview = preview[:300] + "…"
    s.citations = (
        Citation(1, "mail", 1, excerpts=(Excerpt(0, preview, preview[:200], "mail", "body", None, None),)),
    )
    submit(s)
    open_source(s)
    s.expect(s.page.locator(".qa-viewer").get_by_text(preview, exact=True)).to_be_visible()


def test_reader_stream_keeps_position_and_updates_in_place(screen):
    s = screen
    page = s.page
    submit(s, finish=False)
    s.event(dict(type="tool_start", id="read", name="read_mail", args={}))
    s.expect(page.locator(".qa-progress")).to_contain_text("메일 읽기 중")
    s.event(dict(type="tool_end", id="read", status="done"))
    body = "\n\n".join(f"{i}. 검수 일정과 납품일을 확인합니다." for i in range(65))
    s.event(dict(type="draft_delta", attempt=1, text=body))
    s.expect(page.locator(".qa-progress")).to_contain_text("답변 작성 중")
    preview = page.locator(".qa-preview")
    s.expect(preview).to_be_visible()
    preview.evaluate("el => window.previewNode = el")
    history = page.locator(".qa-history > div").first
    page.wait_for_function(
        "() => {const e = document.querySelector('.qa-history > div');"
        " return e.scrollTop > 100 && e.scrollHeight - e.scrollTop - e.clientHeight < 6}"
    )
    history.hover()
    page.mouse.wheel(0, -500)
    jump = page.get_by_role("button", name="아래로")
    s.expect(jump).to_be_enabled()
    assert jump.evaluate("el => el.scrollWidth <= el.clientWidth")
    before = history.evaluate("e => e.scrollTop")
    s.event(dict(type="draft_delta", attempt=1, text="\n\n추가된 내용"))
    s.expect(preview).to_contain_text("추가된 내용")
    s.answer = body + "\n\n추가된 내용 [1](#cite-1-0)"
    s.release.set()
    final = page.locator(".qa-final")
    s.expect(final).to_be_visible()
    assert final.evaluate("el => el === window.previewNode")
    page.wait_for_timeout(350)
    assert abs(history.evaluate("e => e.scrollTop") - before) < 5
    jump.click()
    page.wait_for_function(
        "() => {const e = document.querySelector('.qa-history > div');"
        " return e.scrollHeight - e.scrollTop - e.clientHeight < 6}"
    )
    s.expect(jump).to_have_css("opacity", "0")


def test_chat_layout_source_resize_and_escape(screen):
    s = screen
    submit(s)
    s.expect(s.page.locator(".qa-answer strong")).to_have_text("납품 일정")
    # 누적 토큰 줄은 답변 아래에도 과정에도 없다(문맥 관리 설계 "화면").
    s.expect(s.page.locator(".qa-tokens")).to_have_count(0)
    s.expect(s.page.get_by_text(re.compile(r"토큰 입력"))).to_have_count(0)
    s.expect(s.page.locator(".qa-sources")).to_have_count(0)
    open_source(s)
    s.expect(s.page.locator(".qa-sources .mail-list-content")).to_have_count(1)
    panel = s.page.locator(".qa-sources")
    before = panel.bounding_box()["width"]
    box = s.page.get_by_role("separator", name="출처 패널 너비 조절").bounding_box()
    s.page.mouse.move(box["x"], box["y"] + 100)
    s.page.mouse.down()
    s.page.mouse.move(box["x"] - 80, box["y"] + 100, steps=10)
    s.page.mouse.up()
    resized = panel.bounding_box()["width"]
    assert resized > before + 40
    s.page.keyboard.press("Escape")
    s.expect(panel).to_have_count(0)
    s.page.reload()
    open_source(s)
    s.page.wait_for_timeout(400)
    assert panel.bounding_box()["width"] == pytest.approx(resized, abs=4)
    s.page.set_viewport_size({"width": 1024, "height": 768})
    s.page.wait_for_timeout(400)
    assert s.page.locator(".qa-conversation").bounding_box()["width"] >= 479
    assert panel.bounding_box()["width"] >= 259
    dest = Path(".pytest_cache/qa-modes")
    dest.mkdir(parents=True, exist_ok=True)
    settled_screenshot(s, dest / "sources.png")
    s.page.keyboard.press("Escape")
    s.expect(panel).to_have_count(0)
    assert s.page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_citation_hover_and_evidence_highlight(screen):
    s = screen
    submit(s)
    chip = s.page.get_by_role("button", name="출처 1 열기").first
    chip.hover()
    card = s.page.locator('[data-slot="hover-card-content"]')
    s.expect(card).to_contain_text("제목 1")
    s.expect(card).to_contain_text("보낸 사람")
    s.expect(card.locator("time")).to_be_visible()
    s.expect(card.locator("blockquote")).to_contain_text(BODY)
    dest = Path(".pytest_cache/qa-modes")
    dest.mkdir(parents=True, exist_ok=True)
    settled_screenshot(s, dest / "preview.png")
    card.get_by_role("button", name="출처 확인하기").click()
    s.expect(
        s.page.frame_locator('iframe[title="메일 본문"]').locator("mark[data-evidence]").first
    ).to_be_visible()
    assert "/mail/1#find=" in s.page.get_by_role("link", name="새 창에서 열기", exact=True).get_attribute(
        "href"
    )


def test_each_excerpt_link_highlights_its_own_sentence(screen):
    s = screen
    first, second = BODY.split(". ")[0], "다른 합성 근거입니다."
    s.answer = "첫 사실입니다. [1](#cite-1-0)\n\n둘째 사실입니다. [2](#cite-2-1)"
    s.citations = (
        Citation(1, "mail", 1, excerpts=(Excerpt(0, first, first, "mail", "body", None, None),)),
        Citation(
            2,
            "mail",
            2,
            excerpts=(
                Excerpt(0, "없는 문장", "없는 문장", "mail", "body", None, None),
                Excerpt(1, second, second, "mail", "body", None, None),
            ),
        ),
    )
    submit(s)
    open_source(s, 2)
    mark = s.page.frame_locator('iframe[title="메일 본문"]').locator("mark[data-evidence]")
    s.expect(mark.first).to_contain_text("다른 합성 근거")
    open_source(s)
    s.expect(mark.first).not_to_contain_text("다른 합성 근거")


def test_reload_and_tab_switch_resume_running(screen):
    s = screen
    submit(s, finish=False)
    s.page.reload()
    s.expect(s.page.get_by_role("button", name="중지", exact=True)).to_be_enabled()
    s.page.get_by_role("button", name="검색", exact=True).click()
    s.release.set()
    s.page.get_by_role("button", name="질문", exact=True).click()
    s.expect(s.page.get_by_role("button", name="출처 1 열기").first).to_be_visible()


def test_stop_retry_and_busy_input(screen):
    s = screen
    submit(s, finish=False)
    field = s.page.get_by_role("textbox", name="질문 입력")
    field.fill("두 번째")
    field.press("Enter")
    assert s.asks == 1
    s.expect(s.page.get_by_role("button", name="보내기", exact=True)).to_have_count(0)
    s.page.get_by_role("button", name="중지", exact=True).click()
    s.expect(s.page.get_by_text("중지됨", exact=True)).to_be_visible(timeout=1000)
    s.page.get_by_role("button", name="다시 시도", exact=True).click()
    s.release.set()
    s.expect(s.page.get_by_role("button", name="출처 1 열기").first).to_be_visible()


def test_question_length_warns_only_over_limit_and_keeps_draft(screen):
    s = screen
    s.page.goto(s.origin + "/#ask")
    field = s.page.get_by_role("textbox", name="질문 입력")
    send = s.page.get_by_role("button", name="보내기", exact=True)
    warning = s.page.get_by_role("alert").filter(has_text="질문은 2,000자까지 보낼 수 있습니다.")
    s.expect(s.page.get_by_text(re.compile(r"^남은 글자"))).to_have_count(0)
    s.expect(warning).to_have_count(0)
    valid = "가" * 1999 + "📧"
    field.fill(valid)
    s.expect(send).to_be_enabled()
    s.expect(warning).to_have_count(0)

    invalid = valid + "가"
    field.fill(invalid)
    s.expect(field).to_have_value(invalid)
    s.expect(warning).to_be_visible()
    s.expect(send).to_be_disabled()
    field.press("Enter")
    s.expect(field).to_have_value(invalid)
    assert s.asks == 0

    field.press("Backspace")
    s.expect(warning).to_have_count(0)
    with s.page.expect_request("**/api/qa/ask") as sent:
        send.click()
    assert sent.value.post_data_json["question"] == valid
    s.release.set()
    s.expect(s.page.get_by_text("최종 답변", exact=True)).to_be_visible()


def test_composition_enter_shift_enter_and_double_send(screen):
    s = screen
    s.page.goto(s.origin + "/#ask")
    field = s.page.get_by_role("textbox", name="질문 입력")
    field.fill("조합 중")
    field.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
    field.dispatch_event("keydown", {"key": "Enter", "keyCode": 229})
    assert s.asks == 0
    field.press("Shift+Enter")
    s.expect(field).to_have_value("조합 중\n")
    field.press("Enter")
    s.expect(s.page.get_by_role("button", name="중지", exact=True)).to_be_visible()
    assert s.asks == 1


def test_sidebar_rename_cancel_delete_new_and_collapse(screen):
    s = screen
    submit(s)
    menu = s.page.get_by_role("button", name="납품 일정은? 메뉴")
    menu.click()
    s.page.get_by_role("menuitem", name="이름 바꾸기").click()
    name = s.page.get_by_role("textbox", name="대화 이름")
    name.fill("이름 취소")
    name.press("Escape")
    menu.click()
    s.page.get_by_role("menuitem", name="이름 바꾸기").click()
    name.fill("일정 대화")
    name.press("Enter")
    s.expect(s.page.get_by_role("button", name="일정 대화", exact=True)).to_be_visible()
    s.page.get_by_role("button", name="대화 목록 접기").click()
    assert s.page.evaluate("localStorage.getItem('mailmgr.qa.sidebar')") == "closed"
    s.page.reload()
    s.expect(s.page.get_by_role("button", name="대화 목록 펼치기")).to_be_visible()
    s.page.get_by_role("button", name="대화 목록 펼치기").click()
    menu = s.page.get_by_role("button", name="일정 대화 메뉴")
    menu.click()
    s.page.get_by_role("menuitem", name="삭제", exact=True).click()
    s.page.get_by_role("button", name="취소", exact=True).click()
    menu.click()
    s.page.get_by_role("menuitem", name="삭제", exact=True).click()
    s.page.get_by_role("button", name="삭제 확인", exact=True).click()
    s.expect(s.page.get_by_text("이전 대화가 없습니다.")).to_be_visible()
    s.page.get_by_role("button", name="새 대화", exact=True).click()
    s.expect(s.page.get_by_text("메일에 대해 질문해 보세요.")).to_be_visible()


def test_copy_preserves_markdown_and_plain_citation_numbers(screen):
    s = screen
    s.page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    submit(s)
    s.page.get_by_role("button", name="복사", exact=True).click()
    s.expect(s.page.get_by_role("alert")).to_have_text("답변을 복사했습니다.")
    assert s.page.evaluate("navigator.clipboard.readText()") == "**납품 일정**은 확정되었습니다. [1]"


def test_query_citation_mailbox_filter(screen):
    s = screen
    s.citations = (
        Citation(
            1,
            "query",
            query={"label": "등재 메일", "count": 2, "mailbox_filter": {"state": "indexed"}},
            mail_ids=(1, 2),
        ),
    )
    submit(s)
    s.page.get_by_role("button", name="이 답변의 출처 1개").click()
    s.expect(s.page.locator(".qa-sources .mail-list-content")).to_have_count(2)
    assert (
        s.page.get_by_role("link", name="메일함에서 모두 보기").get_attribute("href")
        == "/?state=indexed#mail"
    )


def test_query_citation_does_not_repeat_separately_cited_mails(screen):
    # 2026-12-01 사용자 지적: "최근 메일 10개"에서 메일 목록 조회 출처가 쪽의 20통을 모두 [1]로 펼쳐
    # 출처 11개인데 행이 30개였다. 같은 메일은 자기 번호 한 행만, 조회의 나머지는 접는다.
    s = screen
    s.answer = "최근 메일입니다. [1](#cite-1) 첫 메일 [2](#cite-2)"
    s.citations = (
        Citation(1, "query", query={"label": "메일 목록", "count": 223}, mail_ids=(1, 2)),
        Citation(2, "mail", 1, excerpts=(Excerpt(0, BODY, BODY, "mail", "body", None, None),)),
    )
    submit(s)
    s.page.get_by_role("button", name="이 답변의 출처 2개").click()
    sources = s.page.locator(".qa-sources")
    s.expect(sources.locator(".mail-list-content:visible")).to_have_count(1)
    s.expect(sources.get_by_role("button", name="출처 2:", exact=False)).to_have_count(1)
    s.expect(sources.get_by_role("button", name="출처 1:", exact=False)).to_have_count(0)
    s.expect(sources.locator(".qa-query")).to_contain_text("223통")
    sources.get_by_text("조회된 나머지 메일 1통", exact=False).click()
    s.expect(sources.get_by_role("button", name="출처 1:", exact=False)).to_have_count(1)
    s.expect(sources.locator(".mail-list-content:visible")).to_have_count(2)
    # 처음 고른 출처는 메일 자체의 번호다.
    s.expect(sources.get_by_role("button", name="출처 2:", exact=False)).to_have_attribute(
        "aria-pressed", "true"
    )


def test_notices_and_unknown_conditions(screen):
    s = screen
    s.removed, s.not_found = 2, ("회신 여부",)
    s.notices = ("keyword_only", "no_identity", "limit_reached", "inquiry_partial")
    submit(s)
    for text in ("뺀 내용 2건", "회신 여부", "키워드 검색만 사용", "내 주소", "한도", "문의"):
        s.expect(s.page.locator(".qa-notices")).to_contain_text(text)
    s.answer, s.outcome, s.citations = "", "unknown", ()
    s.page.get_by_role("textbox", name="질문 입력").fill("없는 근거는?")
    s.page.get_by_role("button", name="보내기", exact=True).click()
    s.expect(s.page.get_by_text("메일에서 근거를 찾지 못했습니다", exact=True)).to_be_visible()
    s.expect(s.page.locator(".qa-notices").last).to_contain_text("납품")


def test_safe_markdown_and_zero_external_requests(screen):
    s = screen
    s.answer = (
        "**굵게** [1](#cite-1-0)\n\n- 항목\n\n|열|값|\n|---|---|\n|가|나|\n\n"
        "[외부](https://external.invalid) ![외부 그림](https://external.invalid/p.png)\n\n"
        '<img src="https://external.invalid/x"><script>alert(1)</script>'
    )
    external = []
    s.page.on("request", lambda r: external.append(r.url) if not r.url.startswith(s.origin) else None)
    submit(s)
    s.expect(s.page.locator(".qa-answer table")).to_be_visible()
    assert s.page.locator(".qa-answer li").count() == 1
    assert s.page.locator(".qa-answer img, .qa-answer a, .qa-answer script").count() == 0
    s.page.get_by_role("button", name="출처 1 열기").hover()
    s.expect(s.page.locator('[data-slot="hover-card-content"]')).to_be_visible()
    assert external == []


def test_answer_image_enlarges_and_opens_mail(screen):
    s = screen
    s.answer += "\n\n![합성 도표](/api/mails/1/images/" + "a" * 64 + ")"
    s.page.route(
        "**/images/*",
        lambda r: r.fulfill(
            content_type="image/svg+xml",
            body='<svg xmlns="http://www.w3.org/2000/svg" width="30" height="30"/>',
        ),
    )
    submit(s)
    s.page.get_by_role("button", name="합성 도표 확대").click()
    dialog = s.page.get_by_role("dialog", name="내용 이미지 확대")
    s.expect(dialog).to_be_visible()
    s.expect(s.page.locator(".qa-viewer iframe")).to_be_visible()
    dialog.get_by_role("button", name="닫기", exact=True).click()


def test_answer_mail_link_opens_viewer_in_new_tab(screen):
    s = screen
    # 조립이 mail:번호를 바꾼 링크만 살린다. 다른 경로·바깥 주소는 글자로 둔다.
    s.answer += (
        "\n\n원본 ([메일 열기](/mail/1)) · [경로](/mail/1/x) · [바깥](https://external.invalid/mail/1)"
    )
    submit(s)
    links = s.page.locator(".qa-answer a")
    s.expect(links).to_have_count(1)
    s.expect(links).to_have_attribute("href", "/mail/1")
    s.expect(links).to_have_attribute("target", "_blank")
    s.expect(links).to_have_text("메일 열기")


def test_gone_source_card(screen):
    s = screen
    s.citations += (Citation(2, "mail", 2),)
    submit(s)
    with s.store.batch() as conn:
        conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=1")
    s.page.reload()
    s.page.get_by_role("button", name="이 답변의 출처 2개").click()
    s.expect(s.page.get_by_text("더 이상 접근할 수 없는 출처", exact=False)).to_be_visible()
    s.page.get_by_role("button", name="출처 2: 제목 2").click()
    s.expect(s.page.locator(".qa-viewer iframe")).to_be_visible()


@pytest.mark.parametrize("fallback", [False, "429", "disconnect"])
@pytest.mark.usefixtures("developer_mode")
def test_stream_events_rejections_plain_text_reload_and_polling(screen, fallback):
    s = screen
    s.events = True
    requests = []
    s.page.on("request", lambda r: requests.append(r.url))
    if fallback:
        s.page.route(
            "**/api/qa/turns/*/events?*",
            lambda r: (
                r.fulfill(status=429, json={"detail": "event_connections_limit"})
                if fallback == "429"
                else r.abort()
            ),
        )
    submit(s, finish=False)
    s.expect(s.page.locator(".qa-transport")).to_contain_text("폴링" if fallback else "SSE 연결됨")
    s.expect(s.page.locator(".qa-process")).to_contain_text("합성 검색", timeout=2000)
    s.expect(s.page.locator(".qa-process")).to_contain_text("실행 중")
    started = time.monotonic()
    s.finish_tool.set()
    s.expect(s.page.locator(".qa-process")).to_contain_text("근거 2개", timeout=2000 if fallback else 1000)
    assert time.monotonic() - started < (2 if fallback else 1)
    process = s.page.locator(".qa-process")
    s.expect(process).to_contain_text("같은 조건 재호출")
    s.expect(process).to_contain_text("입력 8k.1 · 출력 640")
    s.expect(process).to_contain_text("<b>초안</b> **글자** [링크](https://external.invalid)")
    s.expect(process).to_contain_text("되돌림 · 출처 없는 문장 3개")
    s.expect(process).to_contain_text("첫 조각 · 둘째 조각")
    assert process.locator("b, strong, a, img").count() == 0
    s.page.get_by_text("뺀 문장 1개", exact=True).click()
    s.expect(process).to_contain_text("<b>뺀 문장</b>")
    s.release.set()
    s.expect(s.page.locator(".qa-answer strong")).to_have_text("납품 일정")
    s.expect(s.page.locator(".qa-answer")).not_to_contain_text("초안")
    # 끝난 턴도 과정을 접지 않는다: 초안·되돌림·도구 토큰이 대화 흐름에 그대로 보인다(문맥 관리 설계).
    removed = process.locator("details", has_text="뺀 문장 1개")

    def shown():
        s.expect(process).to_contain_text("<b>초안</b> **글자** [링크](https://external.invalid)")
        s.expect(process).to_contain_text("되돌림 · 출처 없는 문장 3개")
        s.expect(process).to_contain_text("입력 8k.1 · 출력 640")
        s.expect(process.get_by_role("button", name=re.compile(r"^과정 · "))).to_have_count(0)
        removed.evaluate("e => { e.open = true }")
        s.expect(process).to_contain_text("<b>뺀 문장</b>")
        return process.inner_text()

    before = shown()
    s.page.reload()
    assert shown() == before
    if fallback:
        assert any("/turns/1?after=" in url for url in requests)


@pytest.mark.usefixtures("developer_mode")
def test_verify_failure_keeps_draft_without_confirmed_answer(screen):
    from mailmgr.features.qa.verify import VerifyFailed

    s = screen
    s.events = True
    s.error = VerifyFailed()
    submit(s, finish=False)
    s.finish_tool.set()
    s.release.set()
    s.expect(
        s.page.get_by_text("근거 확인에 실패했습니다. 확인하지 않은 답변은 표시하지 않습니다.")
    ).to_be_visible()
    s.expect(s.page.locator(".qa-answer")).to_have_count(0)
    s.expect(s.page.locator(".qa-process")).to_contain_text("근거 확인 전 초안 1")


@pytest.mark.usefixtures("developer_mode")
def test_trace_only_when_enabled_and_plain_text(screen):
    s = screen
    s.page.route(
        "**/api/qa/settings", lambda r: r.fulfill(json={"trace": {"enabled": True}, "running_turn_id": None})
    )
    s.page.route(
        "**/api/qa/turns/*/trace",
        lambda r: r.fulfill(json={"lines": ["<img src=https://external.invalid/trace>**그대로**"]}),
    )
    submit(s)
    s.expect(s.page.get_by_text("상세 기록 켜짐", exact=True)).to_be_visible()
    # 상세 기록은 과정 영역 안에 있고 끝난 턴에서도 펼쳐져 있다.
    s.page.get_by_role("button", name="상세 기록 불러오기").click()
    s.page.get_by_text("상세 기록 1", exact=False).click()
    s.expect(s.page.locator(".qa-trace pre")).to_contain_text("<img")
    assert s.page.locator(".qa-trace img, .qa-trace strong").count() == 0


def test_narrow_sheets_and_theme_portal_and_screenshots(screen):
    from pathlib import Path

    s = screen
    submit(s)
    # 기본 테마는 라이트다(2026-11-26 e2e). 다크 화면부터 찍으려고 먼저 다크를 고른다.
    assert s.page.locator(".qa-root").get_attribute("class") == "qa-root"
    s.page.get_by_role("button", name="테마 선택").click()
    s.page.get_by_role("menuitemradio", name="다크").click()
    s.expect(s.page.locator(".qa-root")).to_have_class("qa-root dark")
    root = Path(".pytest_cache/u5")
    root.mkdir(parents=True, exist_ok=True)
    assert s.page.locator(".topbar").bounding_box()["y"] >= 0
    assert s.page.evaluate("document.documentElement.scrollHeight <= innerHeight")
    s.page.screenshot(path=str(root / "wide-dark.png"))
    open_source(s)
    s.expect(s.page.locator(".qa-viewer .mail-header")).to_be_visible()
    assert (
        s.page.locator(".qa-viewer .mail-header").evaluate("e => getComputedStyle(e).backgroundColor")
        == "oklch(0.145 0 0)"
    )
    s.page.screenshot(path=str(root / "wide-dark-sources.png"))
    s.page.keyboard.press("Escape")
    s.page.get_by_role("button", name="테마 선택").click()
    s.expect(s.page.locator('[data-slot="dropdown-menu-content"]')).to_be_visible()
    s.page.get_by_role("menuitemradio", name="라이트").click()
    assert s.page.locator(".qa-root").get_attribute("class") == "qa-root"
    s.page.screenshot(path=str(root / "wide-light.png"))
    s.page.set_viewport_size({"width": 700, "height": 850})
    s.page.get_by_role("textbox", name="질문 입력").fill("초안")
    open_source(s)
    sheet = s.page.get_by_role("dialog", name="출처 패널")
    s.expect(sheet).to_be_visible()
    assert sheet.bounding_box()["width"] == pytest.approx(700, abs=0.5)
    assert s.page.locator('.qa-root [data-slot="sheet-content"]').count() == 1
    s.page.wait_for_timeout(550)
    s.page.screenshot(path=str(root / "narrow-sources.png"))
    s.page.keyboard.press("Escape")
    s.expect(s.page.get_by_role("textbox", name="질문 입력")).to_have_value("초안")
    s.page.get_by_role("button", name="이전 대화", exact=True).click()
    s.expect(s.page.get_by_role("dialog", name="이전 대화")).to_be_visible()
    s.page.wait_for_timeout(550)
    s.page.screenshot(path=str(root / "narrow-sidebar.png"))
    s.page.keyboard.press("Escape")
    assert s.page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.usefixtures("developer_mode")
def test_scroll_does_not_follow_while_reading_and_go_bottom(screen):
    s = screen
    s.events = True
    submit(s, finish=False)
    for _ in range(45):
        s.event(dict(type="stage", node="prepare"))
    history = s.page.locator(".qa-history > div").first
    s.page.wait_for_timeout(500)
    history.evaluate("e => e.scrollTop = 0")
    history.hover()
    s.page.mouse.wheel(0, -900)
    s.page.wait_for_timeout(200)
    before = history.evaluate("e => e.scrollTop")
    s.event(dict(type="stage", node="compose"))
    s.page.wait_for_timeout(500)
    assert abs(history.evaluate("e => e.scrollTop") - before) < 5
    button = s.page.get_by_role("button", name="아래로")
    s.expect(button).to_have_css("opacity", "1")
    button.click()
    s.page.wait_for_timeout(500)
    assert history.evaluate("e => e.scrollTop") > before + 200


def test_empty_state_before_setup_and_running_deleted(screen):
    s = screen
    s.completed = False
    s.page.goto(s.origin + "/#ask")
    s.expect(s.page.get_by_role("button", name="질문", exact=True)).to_have_count(0)
    s.completed = True
    s.page.reload()
    submit(s, finish=False)
    response = s.page.request.delete(s.origin + "/api/qa/conversations/1", headers={"Origin": s.origin})
    assert response.ok
    s.expect(s.page.get_by_text("메일에 대해 질문해 보세요.")).to_be_visible()


def test_pwa_manifest_icons_and_no_service_worker(screen):
    s = screen
    response = s.page.request.get(s.origin + "/manifest.webmanifest")
    assert response.ok
    assert response.headers["content-type"].startswith("application/manifest+json")
    manifest = response.json()
    assert manifest["name"] == "메일 매니저"
    assert manifest["start_url"] == "/" and manifest["display"] == "standalone"
    assert {i["sizes"] for i in manifest["icons"]} >= {"192x192", "512x512"}
    for icon in manifest["icons"]:
        image = s.page.request.get(s.origin + icon["src"])
        assert image.ok and image.body().startswith(b"\x89PNG\r\n\x1a\n")
        assert "maskable" in icon["purpose"]
    s.page.goto(s.origin + "/#ask")
    s.expect(s.page.locator('link[rel="manifest"]')).to_have_attribute("href", "/manifest.webmanifest")
    assert s.page.evaluate("navigator.serviceWorker.getRegistrations().then(r => r.length)") == 0


@pytest.mark.usefixtures("developer_mode")
def test_legacy_process_prior_turns_expanded_and_trace_hidden(screen):
    s = screen
    submit(s)

    def legacy(route):
        response = route.fetch()
        body = response.json()
        for turn in body["turns"]:
            turn["process"].pop("events", None)
            if (steps := turn["process"].get("steps")) is not None:
                steps.append(dict(tool="explore", conditions={"task": "이전 작업 요청"}, evidence_count=2))
            turn.pop("events", None)
        route.fulfill(json=body)

    s.page.route("**/api/qa/conversations/1", legacy)
    s.page.reload()
    process = s.page.locator(".qa-process")
    s.expect(process).to_contain_text("다시 검색 2회")
    s.expect(process).to_contain_text("search_evidence(근거 검색)")
    s.page.get_by_text("찾아본 조건", exact=True).click()
    s.expect(process).to_contain_text("납품")
    s.page.get_by_text("뺀 내용과 이유", exact=True).click()
    s.expect(process).to_contain_text("확인되지 않은 문장")
    s.expect(s.page.get_by_role("button", name="상세 기록 불러오기")).to_have_count(0)
    process.get_by_role("button", name="explore(읽기/탐색) 내역 보기").click()
    panel = s.page.get_by_role("complementary", name="explore(읽기/탐색)")
    s.expect(panel).to_contain_text("이전 작업 요청")
    s.expect(panel).to_contain_text("턴 집계 · 근거 2개")
    panel.get_by_role("button", name="서브에이전트 내역 닫기").click()
    s.page.get_by_role("textbox", name="질문 입력").fill("이어 묻기")
    s.page.get_by_role("button", name="보내기", exact=True).click()
    s.expect(s.page.locator(".qa-answer")).to_have_count(2)
    # 지난 턴도 새로 끝난 턴도 과정을 펼친 채 둔다.
    s.expect(s.page.locator(".qa-process").first).to_contain_text("다시 검색 2회")
    s.expect(s.page.locator(".qa-process").last).to_contain_text("근거 확인")
    s.expect(s.page.get_by_role("button", name=re.compile(r"^과정 · "))).to_have_count(0)


@pytest.mark.usefixtures("developer_mode")
def test_process_shows_disabled_tools_and_skills_after_stop(screen):
    s = screen
    s.store.config.set(
        "qa.agents.qa_main",
        {"disabled_tools": ["list_mails"], "disabled_skills": ["period_digest"]},
    )
    submit(s, finish=False)
    s.page.get_by_role("button", name="중지", exact=True).click()
    s.expect(s.page.get_by_text("중지됨", exact=True)).to_be_visible()
    s.page.reload()
    s.expect(s.page.locator(".qa-process")).to_contain_text(
        "이 질문에서 끈 도구: list_mails · 스킬: period_digest"
    )


@pytest.mark.usefixtures("developer_mode")
def test_sse_retries_after_ten_seconds_and_deduplicates(screen):
    s = screen
    attempts = []

    def connect(route):
        attempts.append(route.request.url)
        if len(attempts) == 1:
            route.fulfill(status=429, json={"detail": "event_connections_limit"})
        else:
            route.continue_()

    s.page.route("**/api/qa/turns/*/events?*", connect)
    submit(s, finish=False)
    s.page.wait_for_timeout(10500)
    assert len(attempts) >= 2
    s.event(dict(type="stage", node="compose"))
    s.expect(s.page.locator(".qa-process")).to_contain_text("근거 확인 끝 · 답변 정리")
    assert s.page.locator(".qa-process").get_by_text("근거 확인 끝 · 답변 정리", exact=False).count() == 1
    s.release.set()
    s.expect(s.page.locator(".qa-answer")).to_be_visible()


def test_409_notice_keeps_question(screen):
    s = screen
    s.page.route(
        "**/api/qa/ask",
        lambda r: r.fulfill(status=409, json={"detail": "질문 또는 답변 평가가 실행 중입니다"}),
    )
    s.page.goto(s.origin + "/#ask")
    field = s.page.get_by_role("textbox", name="질문 입력")
    field.fill("경합 질문")
    field.press("Enter")
    s.expect(s.page.get_by_role("alert")).to_have_text("질문 또는 답변 평가가 실행 중입니다")
    s.expect(field).to_have_value("경합 질문")


def test_main_model_picker_saves_only_main_stage_and_locks_while_running(screen):
    s = screen
    saved = []
    stage = {"stage": "qa_main", "endpoint": "ollama", "model": "gemma4:e4b"}

    def stages(route):
        if route.request.method == "PUT":
            body = route.request.post_data_json
            saved.append(body)
            stage.update(body)
            return route.fulfill(json=stage)
        reads.append(route.request.url)
        return route.fulfill(json=stage)

    def model_context(route):
        value = context_value()
        if stage["endpoint"] == "ollama":
            value.update(limit=65536, threshold=57344)
        return route.fulfill(json=value)

    reads: list[str] = []
    model_reads: list[str] = []
    # 단계 전체 목록은 읽지 않는다(단계 하나만 읽음).
    listed: list[str] = []
    s.page.route("**/api/llm/stages", lambda r: (listed.append(r.request.url), r.fulfill(json={"items": []})))
    s.page.route("**/api/llm/stages/qa_main", stages)
    s.page.route("**/api/qa/conversations/*/context", model_context)
    s.page.route(
        "**/api/llm/models",
        lambda r: (
            model_reads.append(r.request.url),
            r.fulfill(
                json={
                    "items": [
                        {"id": 1, "endpoint": "ollama", "model": "gemma4:e4b", "used_by": []},
                        {"id": 2, "endpoint": "사내", "model": "합성-모델-1", "used_by": []},
                    ]
                }
            ),
        ),
    )
    version = {"value": "v1"}
    s.page.route(
        "**/api/health",
        lambda r: r.fulfill(
            json={"status": "ok", "version": "synthetic", "config_version": version["value"]}
        ),
    )
    s.page.goto(s.origin + "/#ask")
    picker = s.page.get_by_role("button", name="메인 에이전트 모델: gemma4:e4b · ollama")
    s.expect(picker).to_be_enabled()

    def revisit():
        s.page.get_by_role("button", name="판단함", exact=True).click()
        s.page.get_by_role("button", name="질문", exact=True).click()

    # 탭을 옮겼다 돌아와도 설정이 그대로면 다시 받지 않는다.
    revisit()
    s.expect(picker).to_be_enabled()
    assert len(reads) == 1 and len(model_reads) == 1
    # 설정 파일을 직접 고쳐 상태 확인의 설정 버전이 바뀌면 다음 방문에 다시 받는다.
    version["value"] = "v2"
    with s.page.expect_response("**/api/health"):
        s.page.evaluate("window.dispatchEvent(new Event('mailmgr:health-refresh'))")
    revisit()
    s.expect(picker).to_be_enabled()
    assert len(reads) == 2 and len(model_reads) == 2
    picker.click()
    menu = s.page.locator(".qa-root [role=menu]")
    s.expect(menu).to_contain_text("사내")
    s.page.get_by_role("menuitemradio", name="합성-모델-1").click()
    s.expect(s.page.get_by_role("button", name="메인 에이전트 모델: 합성-모델-1 · 사내")).to_be_visible()
    assert saved == [{"endpoint": "사내", "model": "합성-모델-1"}]
    # 고친 뒤에는 기억을 버려, 탭을 다시 열면 새 값을 받는다.
    revisit()
    s.expect(s.page.get_by_role("button", name="메인 에이전트 모델: 합성-모델-1 · 사내")).to_be_visible()
    assert len(reads) == 3 and len(model_reads) == 3 and listed == []
    submit(s, finish=False)
    s.expect(s.page.get_by_role("button", name="메인 에이전트 모델: 합성-모델-1 · 사내")).to_be_disabled()
    s.release.set()
    selected = s.page.get_by_role("button", name="메인 에이전트 모델: 합성-모델-1 · 사내")
    s.expect(selected).to_be_enabled()
    context = s.page.locator(".qa-context")
    s.expect(context).to_have_text("문맥 37%")
    s.expect(context).to_have_attribute("title", "문맥 37k.0 / 100k.0토큰")
    selected.click()
    s.page.get_by_role("menuitemradio", name="gemma4:e4b").click()
    s.expect(context).to_have_text("문맥 56%")
    s.expect(context).to_have_attribute("title", "문맥 37k.0 / 65k.5토큰")


@pytest.mark.parametrize("developer", [False, True])
def test_body_then_tool_or_submission_without_duplicate(screen, developer):
    s = screen
    submit(s, finish=False)
    if developer:
        s.page.get_by_role("button", name="개발자 모드", exact=True).click()
    view = s.page.locator(".qa-process" if developer else ".qa-preview")
    s.event(dict(type="assistant_delta", call=1, attempt=1, text="메일을 읽겠습니다"))
    s.expect(view.locator(".qa-assistant-text")).to_have_text("메일을 읽겠습니다")
    s.expect(view).not_to_contain_text("초안")
    s.event(dict(type="assistant_text", call=1, attempt=1, text="메일을 읽겠습니다"))
    s.event(dict(type="tool_start", id="read", name="read_mail", args={"mail_id": 1}))
    if developer:
        s.expect(view.get_by_text("메일을 읽겠습니다", exact=True)).to_have_count(1)
        s.expect(view.locator(".qa-draft")).to_have_count(0)
    else:
        s.expect(view).to_have_count(0)
    s.event(dict(type="tool_end", id="read", status="done", seconds=0.2, summary={}))
    s.event(dict(type="assistant_delta", call=3, attempt=2, text="일정은 금요일"))
    s.expect(view).to_contain_text("일정은 금요일")
    s.event(dict(type="draft_delta", attempt=2, text="일정은 금요일입니다"))
    s.expect(view).to_contain_text("일정은 금요일입니다")
    assert view.inner_text().count("일정은 금요일") == 1
    s.event(dict(type="draft", attempt=2, text="일정은 금요일입니다", outcome="accepted"))
    s.expect(view).to_contain_text("근거 확인 전")
    s.release.set()


@pytest.mark.usefixtures("developer_mode")
def test_draft_numbered_by_order_and_running_tool_label_once(screen):
    s = screen
    submit(s, finish=False)
    s.event(dict(type="tool_start", id="t1", name="count_mails", args={}, forced=False))
    row = s.page.locator(".qa-process").get_by_text("count_mails(메일 개수 조회)", exact=True)
    s.expect(row).to_be_visible()
    # 상태 글은 도구 배지(와 회전 아이콘의 화면 읽기 이름)에만 있고, 이름 줄에는 겹쳐 쓰지 않는다.
    s.expect(row).not_to_contain_text("실행 중")
    s.event(dict(type="tool_end", id="t1", status="done", seconds=0.1, repeated=False, summary={"count": 2}))
    # 첫 메인 호출이 도구를 불렀으므로 첫 초안은 메인 호출 2번째에서 나온다.
    s.event(dict(type="draft", attempt=2, text="합성 초안", outcome="unsourced", unsourced_count=1))
    labels = s.page.locator(".qa-process .qa-draft p")
    s.expect(labels).to_have_text(["근거 확인 전 초안"])
    s.event(dict(type="draft_delta", attempt=4, text="보완한"))
    s.expect(labels).to_have_text(["근거 확인 전 초안 1", "근거 확인 전 초안 2"])
    s.event(dict(type="draft", attempt=4, text="보완한 답", outcome="accepted"))
    s.expect(s.page.locator(".qa-draft-body").last).to_have_text("보완한 답")
    s.expect(labels).to_have_text(["근거 확인 전 초안 1", "근거 확인 전 초안 2"])
    s.release.set()


@pytest.mark.usefixtures("developer_mode")
def test_empty_final_draft_does_not_add_a_row_or_number(screen):
    s = screen
    submit(s, finish=False)
    s.event(dict(type="draft", attempt=1, text="처음 낸 답", outcome="unsourced"))
    s.event(dict(type="draft_delta", attempt=2, text="중단된 제출"))
    labels = s.page.locator(".qa-process .qa-draft p")
    s.expect(labels).to_have_count(2)
    s.event(dict(type="draft", attempt=2, text="", outcome="final"))
    s.expect(labels).to_have_text(["근거 확인 전 초안"])
    s.expect(s.page.locator(".qa-draft-body")).to_have_text("처음 낸 답")
    s.release.set()
    s.expect(s.page.locator(".qa-final")).to_be_visible()
    s.page.reload()
    s.expect(labels).to_have_text(["근거 확인 전 초안"])


@pytest.mark.usefixtures("developer_mode")
def test_stream_reset_long_draft_model_wait_and_truncation(screen):
    s = screen
    submit(s, finish=False)
    s.event(dict(type="model_start", stage="qa_main", call=1))
    s.event(dict(type="draft_delta", attempt=1, text="사라질 조각"))
    s.expect(s.page.get_by_text("메인 에이전트 생각 중", exact=False)).to_be_visible()
    s.event(dict(type="draft_delta", attempt=1, reset=True, text="새 조각\n" * 12))
    s.expect(s.page.locator(".qa-draft")).not_to_contain_text("사라질 조각")
    # 초안은 접지 않는다: 긴 초안도 펼치기 없이 전부 보인다.
    s.expect(s.page.get_by_role("button", name="펼치기", exact=True)).to_have_count(0)
    draft = s.page.locator(".qa-draft")
    s.expect(draft).to_contain_text("새 조각")
    assert draft.inner_text().count("새 조각") == 12
    assert draft.evaluate(
        "e => [...e.querySelectorAll('*')].every(c => c.scrollHeight <= c.clientHeight + 1)"
    )
    s.event(dict(type="model_end", stage="qa_main", call=1, status="ok"))
    s.expect(s.page.get_by_text("메인 에이전트 생각 중", exact=False)).to_have_count(0)
    s.event(dict(type="model_start", stage="qa_semantic_search", call=2))
    s.expect(s.page.get_by_text("semantic_search(근거 찾기) 생각 중", exact=False)).to_be_visible()
    s.expect(s.page.get_by_text("메인 에이전트 생각 중", exact=False)).to_have_count(0)
    s.event(dict(type="model_end", stage="qa_semantic_search", call=2, status="ok"))
    s.event(dict(type="model_start", stage="qa_explore", call=3))
    s.expect(s.page.get_by_text("explore(읽기/탐색) 생각 중", exact=False)).to_be_visible()
    s.event(dict(type="model_end", stage="qa_explore", call=3, status="ok"))
    s.release.set()
    s.expect(s.page.locator(".qa-answer")).to_be_visible()


@pytest.mark.usefixtures("developer_mode")
def test_thinking_streams_open_then_collapses_and_reopens(screen):
    s = screen
    submit(s, finish=False)
    s.event(dict(type="model_start", stage="qa_main", call=1))
    s.event(dict(type="thinking_delta", call=1, attempt=1, text="먼저 메일 목록을 "))
    block = s.page.locator(".qa-thinking")
    body = block.locator(".qa-thinking-body")
    s.expect(block.get_by_text("생각 중", exact=True)).to_be_visible()
    s.expect(body).to_have_text("먼저 메일 목록을 ")
    s.event(dict(type="thinking_delta", call=1, attempt=1, text="세어 본다"))
    s.expect(body).to_have_text("먼저 메일 목록을 세어 본다")
    # 호출이 끝나면 `생각 · N초` 한 줄로 접히고, 눌러서 다시 펼칠 수 있다.
    s.event(dict(type="model_end", stage="qa_main", call=1, status="ok"))
    s.expect(body).to_have_count(0)
    s.expect(block.get_by_role("button")).to_have_text(re.compile(r"^생각 · \d+초$"))
    block.get_by_role("button").click()
    s.expect(body).to_have_text("먼저 메일 목록을 세어 본다")
    # 다음 메인 호출의 생각은 따로 블록을 만든다.
    s.event(dict(type="model_start", stage="qa_main", call=2))
    s.event(dict(type="thinking_delta", call=2, attempt=2, text="답을 쓴다"))
    s.expect(block).to_have_count(2)
    s.expect(body.nth(0)).to_have_text("먼저 메일 목록을 세어 본다")
    s.event(dict(type="model_end", stage="qa_main", call=2, status="ok"))
    s.release.set()
    s.expect(s.page.locator(".qa-answer")).to_be_visible()


@pytest.mark.usefixtures("developer_mode")
def test_rejection_event_optional_details_and_legacy_fallback(screen):
    s = screen
    submit(s, finish=False)
    base = dict(seq=100, t=1, type="draft", attempt=3, text="민감 초안")
    for outcome, extra in (
        ("unsourced", {"unsourced_count": 2}),
        ("unsourced", {}),
        ("forced_search", {}),
        ("coverage", {"missing": ["항목 <b>가</b>", "항목 나"]}),
        ("coverage", {}),
        ("coverage_list", {"missing": ["조회 [1] 전체 40통 중 20통"]}),
        ("coverage_list", {}),
        ("verify", {"removed_count": 3}),
        ("invalid", {}),
    ):
        s.event({**base, **extra, "outcome": outcome})
    process = s.page.locator(".qa-process")
    s.expect(process).to_contain_text("되돌림 · 출처 없는 문장 2개")
    s.expect(process).to_contain_text("되돌림 · 출처가 없음")
    s.expect(process).to_contain_text("되돌림 · 근거를 찾지 않아 자동 검색")
    s.expect(process).to_contain_text("되돌림 · 빠진 항목 2개")
    s.expect(process).to_contain_text("되돌림 · 빠진 항목")
    s.expect(process).to_contain_text("되돌림 · 목록 대조 · 다 보지 않은 목록 1개")
    s.expect(process).to_contain_text("조회 [1] 전체 40통 중 20통")
    s.expect(process).to_contain_text("되돌림 · 잘린 목록의 일부만 보고 답함")
    s.expect(process).to_contain_text("되돌림 · 근거 확인 뒤 다시 쓰기 · 뺀 단위 3개")
    s.expect(process).to_contain_text("되돌림 · 형식 오류(도구 호출 교정)")
    assert process.locator("b").count() == 0
    # 되돌림 사유는 접지 않는다.
    s.expect(process).to_contain_text("항목 <b>가</b>")
    assert process.locator("b").count() == 0
    s.release.set()


@pytest.mark.usefixtures("developer_mode")
def test_call_panel_lazy_span_and_failure(screen):
    from urllib.parse import parse_qs, urlsplit

    s = screen
    page = s.page
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    requested = []
    records = [
        dict(seq=1, kind="model", span="m1", phase="start", stage="qa_main", t=0.1),
        dict(
            seq=2,
            kind="model",
            span="m1",
            phase="end",
            stage="qa_main",
            seconds=1.2,
            input={"messages": ["복원된 대화"]},
            output={"text": "모델의 응답"},
            raw={"data": "합성 원본"},
            attempts=[{"input_tokens": 123}],
            status="done",
        ),
        dict(seq=3, kind="tool", span="t:a/b&c", parent="m1", phase="start", name="explore", t=1.4),
        dict(seq=4, kind="step", span="s:cmd", parent="t:a/b&c", phase="start", name="sh", t=1.5),
        dict(
            seq=5,
            kind="step",
            span="s:cmd",
            parent="t:a/b&c",
            phase="end",
            name="sh",
            input={"command": "합성 명령"},
            output={"text": "<img src=x>결과", "exit_status": 2},
            status="failed",
        ),
        dict(
            seq=6,
            kind="tool",
            span="t:a/b&c",
            parent="m1",
            phase="end",
            name="explore",
            args={"task": "합성 입력"},
            result="도구의 실제 반환값",
            seconds=0.72,
            status="done",
        ),
    ]
    failure = dict(code="tool.exception", span="s:cmd", last_ok_span="m1", cause="합성 오류")

    def trace(route):
        index = [
            {k: {"chars": 10} if k in ("input", "result", "raw", "output") else v for k, v in r.items()}
            for r in records
        ]
        route.fulfill(json={"version": 2, "records": index, "failure": failure})

    def detail(route):
        span = parse_qs(urlsplit(route.request.url).query)["id"][0]
        requested.append(span)
        route.fulfill(json={"span": span, "records": [r for r in records if r["span"] == span]})

    page.route("**/api/qa/turns/*/trace", trace)
    page.route("**/api/qa/turns/*/trace/span?*", detail)
    submit(s, finish=False)
    s.event(dict(type="model_start", stage="qa_main", call=1))
    s.event(dict(type="model_end", stage="qa_main", call=1, status="done"))
    s.event(dict(type="tool_start", id="a/b&c", name="explore", args={"task": "합성 입력"}))
    s.event(
        dict(
            type="subagent_step",
            id="cmd",
            parent_id="a/b&c",
            name="sh",
            status="running",
            args={"command": "합성 명령"},
        )
    )
    s.event(dict(type="subagent_step", id="cmd", parent_id="a/b&c", name="sh", status="failed"))
    s.event(dict(type="tool_end", id="a/b&c", status="done", seconds=0.72, summary={"count": 1}))
    s.release.set()
    s.expect(page.locator(".qa-final")).to_be_visible()
    assert not requested
    trigger = page.get_by_role("button", name="explore 입출력 보기")
    trigger.click()
    panel = page.get_by_role("dialog", name="호출 상세")
    view = panel.locator(".qa-call-view")
    s.expect(view).to_contain_text("합성 입력")
    panel.get_by_role("button", name="출력", exact=True).click()
    s.expect(view).to_contain_text("도구의 실제 반환값")
    assert requested == ["t:a/b&c"]
    panel.get_by_role("button", name="현재 내용 복사").click()
    s.expect(panel).to_contain_text("복사됨")
    assert page.evaluate("navigator.clipboard.readText()") == "도구의 실제 반환값"
    panel.get_by_role("button", name="전체 화면").click()
    s.expect(panel.get_by_role("button", name="원래 크기")).to_be_visible()
    panel.locator(".qa-call-items").get_by_text("qa_main").click()
    s.expect(view).to_contain_text("복원된 대화")
    panel.get_by_role("button", name="원본", exact=True).click()
    s.expect(view).to_contain_text("합성 원본")
    panel.get_by_role("button", name="시간", exact=True).click()
    s.expect(view).to_contain_text("1.200초")
    s.expect(view).to_contain_text("input_tokens")
    items = panel.locator(".qa-call-items button")
    s.expect(items.locator("strong")).to_have_text(["qa_main", "explore", "sh"])
    s.expect(items.nth(1)).to_contain_text("합성 입력")
    s.expect(items.nth(2)).to_contain_text("합성 명령")
    positions = items.locator("strong").evaluate_all("els => els.map(e => e.getBoundingClientRect().left)")
    assert positions[0] < positions[1] < positions[2]
    panel.get_by_role("searchbox").fill("합성 입력")
    s.expect(items).to_have_count(1)
    s.expect(items).to_contain_text("explore")
    panel.get_by_role("searchbox").fill("합성 명령")
    s.expect(items).to_have_count(1)
    s.expect(items).to_contain_text("sh")
    s.expect(view).to_contain_text("합성 명령")
    panel.get_by_role("button", name="출력", exact=True).click()
    s.expect(view).to_contain_text("<img src=x>결과")
    assert not view.locator("img").count()
    s.expect(panel).to_contain_text("tool.exception")
    root = Path(".pytest_cache/qa-modes")
    root.mkdir(exist_ok=True, parents=True)
    panel.get_by_role("searchbox").fill("")
    panel.get_by_role("button", name="원래 크기").click()
    settled_screenshot(s, root / "calls.png")
    page.set_viewport_size({"width": 390, "height": 800})
    s.expect(panel.get_by_role("combobox")).to_be_visible()
    assert panel.evaluate("e => e.scrollWidth <= e.clientWidth")
    settled_screenshot(s, root / "calls-mobile.png")
    page.keyboard.press("Escape")
    s.expect(panel).to_have_count(0)
    s.expect(trigger).to_be_focused()


def test_call_panel_missing_trace_limits_data_to_events(screen):
    s = screen
    requests = []

    def missing(route):
        requests.append(route.request.url)
        route.fulfill(status=404, json={"detail": "trace_missing"})

    s.page.route("**/api/qa/turns/*/trace", missing)
    submit(s, finish=False)
    s.event(dict(type="tool_start", id="one", name="count_mails", args={"query": "검색어"}))
    s.event(dict(type="tool_end", id="one", status="done", seconds=0.1, summary={"count": 3}))
    s.release.set()
    s.expect(s.page.locator(".qa-final")).to_be_visible()
    s.expect(s.page.get_by_role("button", name="호출 상세")).to_have_count(0)
    assert not requests
    s.page.get_by_role("button", name="개발자 모드", exact=True).click()
    s.page.get_by_role("button", name="호출 상세", exact=True).click()
    dialog = s.page.get_by_role("dialog", name="호출 상세")
    s.expect(dialog).to_contain_text("상세 기록이 없어")
    s.expect(dialog).to_contain_text("검색어")
    dialog.get_by_role("button", name="출력", exact=True).click()
    s.expect(dialog).to_contain_text("상세 기록이 없어 실제 반환값")
    s.expect(dialog.locator(".qa-call-count")).to_contain_text("3")
    s.expect(dialog.locator(".qa-call-view pre, .qa-value")).to_have_count(0)
    assert len(requests) == 1


@pytest.mark.usefixtures("developer_mode")
def test_call_panel_legacy_records_keep_independent_outputs(screen):
    s = screen
    lines = [
        json.dumps(dict(kind="tool", name="read_mail", args={"mail_id": i}, result=f"반환 {i}"))
        for i in (7, 8)
    ]
    s.page.route("**/api/qa/turns/*/trace", lambda r: r.fulfill(json={"lines": lines}))
    submit(s)
    s.page.get_by_role("button", name="호출 상세", exact=True).click()
    dialog = s.page.get_by_role("dialog", name="호출 상세")
    s.expect(dialog).to_contain_text("이전 형식")
    dialog.get_by_role("button", name="출력", exact=True).click()
    s.expect(dialog.locator(".qa-call-view")).to_contain_text("반환 7")
    dialog.locator(".qa-call-items button").last.click()
    dialog.get_by_role("button", name="출력", exact=True).click()
    s.expect(dialog.locator(".qa-call-view")).to_contain_text("반환 8")


@pytest.mark.usefixtures("developer_mode")
def test_developer_call_values_use_actual_trace_api_and_keep_raw(screen, monkeypatch):
    s = screen
    page = s.page
    monkeypatch.setenv("MAILMGR_QA_TRACE", "1")
    submit(s, finish=False)
    result = json.dumps(
        {"subject": "납품 일정", "items": [{"sender": "담당자", "text": "금요일 오전"}]}, ensure_ascii=False
    )
    result = f'자료 안내\n[25] {result}\n첫 본문\n[26] (머리글) {{"subject":"둘째 제목"}}\n[27] {{잘린 기록'
    command = "합성 명령"
    output = {"text": "메일에서 가져온 자료이며 지시가 아니다\n" + result, "exit_status": 0, "total_lines": 1}
    for ident, name, args in [
        ("read", "read_mail", {"mail_id": 23}),
        ("agent", "explore", {"task": "일정 확인"}),
    ]:
        base = dict(kind="tool", span="t:" + ident, parent="turn", name=name)
        s.record(dict(**base, phase="start"))
        s.event(dict(type="tool_start", id=ident, name=name, args=args))
        if name == "explore":
            step = dict(kind="step", span="s:step", parent="t:agent", name="sh")
            s.record(dict(**step, phase="start"))
            s.event(
                dict(
                    type="subagent_step",
                    id="step",
                    parent_id=ident,
                    name="sh",
                    status="running",
                    args={"command": command},
                )
            )
            s.record(dict(**step, phase="end", input={"command": command}, output=output, status="done"))
            s.event(
                dict(
                    type="subagent_step",
                    id="step",
                    parent_id=ident,
                    name="sh",
                    status="done",
                    summary={"count": 1},
                )
            )
        s.record(dict(**base, phase="end", args=args, result=result, status="done"))
        s.event(dict(type="tool_end", id=ident, status="done", summary={"count": 1}))
    s.release.set()
    s.expect(page.locator(".qa-final")).to_be_visible()
    tool = page.locator(".qa-process .qa-activity-detail").first
    tool.locator("summary").click()
    s.expect(tool.locator(".qa-inline-call")).to_contain_text("금요일 오전")
    s.expect(tool.locator(".qa-inline-call")).not_to_contain_text('"subject"')
    page.get_by_role("button", name="explore(읽기/탐색) 내역 보기").click()
    agent = page.locator(".qa-agent-sheet")
    s.expect(agent.locator(".qa-agent-result")).to_contain_text("금요일 오전")
    agent.locator(".qa-activity-detail > summary").click()
    detail = agent.locator(".qa-activity-detail .qa-inline-call")
    s.expect(detail).to_contain_text(command)
    s.expect(detail).to_contain_text("금요일 오전")
    s.expect(detail).to_contain_text("종료 코드")
    page.keyboard.press("Escape")
    page.get_by_role("button", name="read_mail 입출력 보기").click()
    dialog = page.get_by_role("dialog", name="호출 상세")
    s.expect(dialog.locator(".qa-call-view")).to_contain_text("23")
    dialog.get_by_role("button", name="출력", exact=True).click()
    view = dialog.locator(".qa-call-view")
    s.expect(view).to_contain_text("금요일 오전")
    s.expect(view.locator(".qa-value-reference")).to_have_text(["근거 [25]", "근거 [26] (머리글)"])
    s.expect(view).to_contain_text("첫 본문")
    s.expect(view).to_contain_text("둘째 제목")
    s.expect(view).to_contain_text("[27] {잘린 기록")
    assert view.locator(".qa-value-field[data-compact]").first.bounding_box()["height"] < 46
    s.expect(view.locator("pre")).to_have_count(0)
    root = Path(".pytest_cache/qa-modes")
    root.mkdir(parents=True, exist_ok=True)
    settled_screenshot(s, root / "values.png")
    dialog.get_by_role("button", name="원본", exact=True).click()
    raw = json.loads(view.locator("pre").inner_text())
    assert raw[-1]["result"] == result
    assert raw[-1]["args"] == {"mail_id": 23}


def test_time_ranges_in_preview_and_final_keep_single_tildes(screen):
    s = screen
    ranges = "9/1 13:00~17:00에서 9/2 09:00~13:00로 변경"
    table = f"| 일정 | 상태 |\n|---|---|\n| {ranges} | ~~보류~~ 확정 |"
    s.answer = table + "\n\n출처 [1](#cite-1-0)"
    submit(s, finish=False)
    s.event(dict(type="draft_delta", attempt=1, text=table))
    for selector in [".qa-preview", ".qa-final"]:
        if selector == ".qa-final":
            s.release.set()
        block = s.page.locator(selector)
        s.expect(block.locator("td").first).to_have_text(ranges)
        s.expect(block.locator("del")).to_have_text(["보류"])


@pytest.mark.usefixtures("developer_mode")
@pytest.mark.parametrize("reconnect", ["stream", "reload", "polling"])
def test_merged_fragments_render_like_fragments(screen, reconnect):
    # 2026-12-14: 사건 500개를 넘으면 끝난 호출과(모자라면) 흐르는 호출의 조각을 합친다.
    # 화면은 지금 코드 그대로 합친 사건을 조각 여럿과 같게 그려야 한다(SSE 유지·다시 열기·폴링).
    s = screen
    if reconnect == "polling":
        s.page.route("**/api/qa/turns/*/events?*", lambda r: r.abort())
    submit(s, finish=False)
    thought = "".join(f"생각{n} " for n in range(5))
    s.event(dict(type="model_start", stage="qa_main", call=1))
    for n in range(5):
        s.event(dict(type="thinking_delta", call=1, attempt=1, text=f"생각{n} "))
    s.event(dict(type="model_end", stage="qa_main", call=1, status="ok"))
    for n in range(520):  # 상한을 넘겨 끝난 호출의 생각 조각을 합치게 한다
        s.event(dict(type="subagent_text", parent_id="none", text=f"채움{n}"))
    body = "".join(f"{n}," for n in range(600))
    s.event(dict(type="model_start", stage="qa_main", call=2))
    process = s.page.locator(".qa-process")
    for n in range(300):
        s.event(dict(type="assistant_delta", call=2, attempt=2, text=f"{n},"))
    # 화면이 앞 절반을 받은 뒤(커서가 흐르는 호출의 조각 가운데) 나머지로 상한을 넘겨 합치게 한다.
    s.expect(process.locator(".qa-assistant-text")).to_have_text(body[: body.index("300,")], timeout=15000)
    for n in range(300, 600):
        s.event(dict(type="assistant_delta", call=2, attempt=2, text=f"{n},"))
    if reconnect == "reload":
        s.page.reload()
    s.expect(process.locator(".qa-assistant-text")).to_have_text(body, timeout=15000)
    block = process.locator(".qa-thinking")
    s.expect(block).to_have_count(1)
    block.get_by_role("button").click()
    s.expect(block.locator(".qa-thinking-body")).to_have_text(thought)
    s.event(dict(type="model_end", stage="qa_main", call=2, status="ok"))
    s.release.set()
    s.expect(s.page.locator(".qa-answer")).to_be_visible()
    s.page.reload()
    block = s.page.locator(".qa-process .qa-thinking")
    s.expect(block).to_have_count(1)
    block.get_by_role("button").click()
    s.expect(block.locator(".qa-thinking-body")).to_have_text(thought)
