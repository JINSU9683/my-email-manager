"""질문 화면: 실제 질문 API와 러너, 합성 메일, 순차 가짜 모델만 사용한다."""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from mailmgr.app.assembly import open_store, viewer_services
from mailmgr.app.qa_api import make_router
from mailmgr.app.qa_read import QaReader
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.viewer_api import make_router as viewer_router
from mailmgr.features.qa import runner as execution
from mailmgr.features.qa.domain.answer import Answer, Citation, Excerpt
from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.graph import RunResult
from mailmgr.features.qa.ports import TokenUsage

from .conftest import add_mail
from .fakes import BODY, FakeLlm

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
    state = SimpleNamespace(
        release=threading.Event(),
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
        assert state.release.wait(30), "시험 대본 해제 시간 초과"
        if state.error:
            raise state.error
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
        )
        return RunResult(answer, Ledger(), process, 1, 1, 2)

    monkeypatch.setattr(execution, "run", scripted_run)
    holder = {}

    @asynccontextmanager
    async def lifespan(app):
        store = open_store(qa_store.data_dir, qa_store.config.config_dir)

        def deps(own):
            conn = own.reader()
            own.on_close(conn.close)
            return SimpleNamespace(
                read=QaReader(conn, own.data_dir, own.config), llm=SimpleNamespace(usage=lambda: state.used)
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
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical", access_log=False)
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


def submit(s, *, finish=True):
    s.page.goto(s.origin + "/#ask")
    s.page.get_by_role("textbox", name="질문 입력").fill("납품 일정은?")
    s.page.get_by_role("button", name="보내기", exact=True).click()
    s.expect(s.page.get_by_role("button", name="중지", exact=True)).to_be_enabled()
    # 진행 줄(RunningLine)도 .qa-progress라 과정 영역 안의 토큰 줄로 좁힌다.
    s.expect(s.page.locator(".qa-process .qa-progress").last).to_contain_text(
        "토큰 입력 12,345 (캐시 6,000) · 출력 456"
    )
    if finish:
        s.release.set()
        s.expect(s.page.get_by_role("button", name="출처 1 열기").first).to_be_visible()


def open_source(s, number=1):
    s.page.get_by_role("button", name=f"출처 {number} 열기").first.click()
    s.expect(s.page.locator(".qa-viewer")).to_be_visible()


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


def test_chat_layout_source_resize_and_escape(screen):
    s = screen
    submit(s)
    s.expect(s.page.locator(".qa-answer strong")).to_have_text("납품 일정")
    s.expect(s.page.locator(".qa-tokens")).to_have_text("토큰 입력 12,345 (캐시 6,000) · 출력 456")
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
    assert panel.bounding_box()["width"] > before + 40
    s.page.keyboard.press("Escape")
    s.expect(panel).to_have_count(0)
    assert s.page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_citation_hover_and_evidence_highlight(screen):
    s = screen
    submit(s)
    chip = s.page.get_by_role("button", name="출처 1 열기").first
    chip.hover()
    s.expect(s.page.locator('[data-slot="hover-card-content"]')).to_contain_text("제목 1")
    chip.click()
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
    s.expect(s.page.locator(".qa-process")).to_contain_text("합성 검색", timeout=2000)
    s.expect(s.page.locator(".qa-process")).to_contain_text("실행 중")
    started = time.monotonic()
    s.finish_tool.set()
    s.expect(s.page.locator(".qa-process")).to_contain_text("근거 2개", timeout=2000 if fallback else 1000)
    assert time.monotonic() - started < (2 if fallback else 1)
    process = s.page.locator(".qa-process")
    s.expect(process).to_contain_text("같은 조건 재호출")
    s.expect(process).to_contain_text("<b>초안</b> **글자** [링크](https://external.invalid)")
    s.expect(process).to_contain_text("되돌림 · 출처 없는 문장 3개")
    s.expect(process).to_contain_text("첫 조각 · 둘째 조각")
    assert process.locator("b, strong, a, img").count() == 0
    s.page.get_by_text("뺀 문장 1개", exact=True).click()
    s.expect(process).to_contain_text("<b>뺀 문장</b>")
    s.release.set()
    s.expect(s.page.locator(".qa-answer strong")).to_have_text("납품 일정")
    s.expect(s.page.locator(".qa-answer")).not_to_contain_text("초안")
    # 끝난 턴의 과정은 접힌다(2026-11-26 e2e). 다시 펴면 새로 고침 뒤에도 같은 과정이다.
    removed = process.locator("details", has_text="뺀 문장 1개")

    def reopen():
        s.expect(process).to_have_attribute("data-state", "closed")
        process.get_by_role("button", name=re.compile(r"^과정 · ")).click()
        removed.evaluate("e => { e.open = true }")
        s.expect(process).to_contain_text("<b>뺀 문장</b>")
        return process.inner_text()

    before = reopen()
    s.page.reload()
    assert reopen() == before
    if fallback:
        assert any("/turns/1?after=" in url for url in requests)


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
    # 상세 기록은 과정 영역 안에 있고 끝난 턴의 과정은 접힌다.
    process = s.page.locator(".qa-process")
    s.expect(process).to_have_attribute("data-state", "closed")
    process.get_by_role("button", name=re.compile(r"^과정 · ")).click()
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
    assert sheet.bounding_box()["width"] == 700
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


def test_legacy_process_prior_turns_collapse_and_trace_hidden(screen):
    s = screen
    submit(s)

    def legacy(route):
        response = route.fetch()
        body = response.json()
        for turn in body["turns"]:
            turn["process"].pop("events", None)
            turn.pop("events", None)
        route.fulfill(json=body)

    s.page.route("**/api/qa/conversations/1", legacy)
    s.page.reload()
    process = s.page.locator(".qa-process")
    process.get_by_role("button", name=re.compile(r"^과정 · ")).click()
    s.expect(process).to_contain_text("다시 검색 2회")
    s.page.get_by_text("찾아본 조건", exact=True).click()
    s.expect(process).to_contain_text("납품")
    s.page.get_by_text("뺀 내용과 이유", exact=True).click()
    s.expect(process).to_contain_text("확인되지 않은 문장")
    s.expect(s.page.get_by_role("button", name="상세 기록 불러오기")).to_have_count(0)
    s.page.get_by_role("textbox", name="질문 입력").fill("이어 묻기")
    s.page.get_by_role("button", name="보내기", exact=True).click()
    s.expect(s.page.locator(".qa-answer")).to_have_count(2)
    # 사용자가 편 지난 턴은 그대로, 새로 끝난 턴은 접힌다.
    s.expect(s.page.locator(".qa-process").first).to_have_attribute("data-state", "open")
    s.expect(s.page.locator(".qa-process").last).to_have_attribute("data-state", "closed")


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
        return route.fulfill(
            json={"items": [stage, {"stage": "qa_verify", "endpoint": "ollama", "model": "gemma4:e4b"}]}
        )

    s.page.route("**/api/llm/stages", stages)
    s.page.route("**/api/llm/stages/qa_main", stages)
    s.page.route(
        "**/api/llm/models",
        lambda r: r.fulfill(
            json={
                "items": [
                    {"id": 1, "endpoint": "ollama", "model": "gemma4:e4b", "used_by": []},
                    {"id": 2, "endpoint": "사내", "model": "합성-모델-1", "used_by": []},
                ]
            }
        ),
    )
    s.page.goto(s.origin + "/#ask")
    picker = s.page.get_by_role("button", name="메인 에이전트 모델: gemma4:e4b · ollama")
    s.expect(picker).to_be_enabled()
    picker.click()
    menu = s.page.locator(".qa-root [role=menu]")
    s.expect(menu).to_contain_text("사내")
    s.page.get_by_role("menuitemradio", name="합성-모델-1").click()
    s.expect(s.page.get_by_role("button", name="메인 에이전트 모델: 합성-모델-1 · 사내")).to_be_visible()
    assert saved == [{"endpoint": "사내", "model": "합성-모델-1"}]
    submit(s, finish=False)
    s.expect(s.page.get_by_role("button", name="메인 에이전트 모델: 합성-모델-1 · 사내")).to_be_disabled()
    s.release.set()
    s.expect(s.page.get_by_role("button", name="메인 에이전트 모델: 합성-모델-1 · 사내")).to_be_enabled()


def test_draft_numbered_by_order_and_running_tool_label_once(screen):
    s = screen
    submit(s, finish=False)
    s.event(dict(type="tool_start", id="t1", name="count_mails", args={}, forced=False))
    row = s.page.locator(".qa-process").get_by_text("메일 개수 조회", exact=False).first
    s.expect(row).to_be_visible()
    # 상태 글은 도구 배지(와 회전 아이콘의 화면 읽기 이름)에만 있고, 이름 줄에는 겹쳐 쓰지 않는다.
    s.expect(row).not_to_contain_text("실행 중")
    s.event(dict(type="tool_end", id="t1", status="done", seconds=0.1, repeated=False, summary={"count": 2}))
    # 첫 메인 호출이 도구를 불렀으므로 첫 초안은 메인 호출 2번째에서 나온다.
    s.event(dict(type="draft", attempt=2, text="합성 초안", outcome="unsourced", unsourced_count=1))
    s.expect(s.page.locator(".qa-process")).to_contain_text("근거 확인 전 초안 1")
    s.expect(s.page.locator(".qa-process")).not_to_contain_text("근거 확인 전 초안 2")
    s.release.set()


def test_stream_reset_long_draft_model_wait_and_truncation(screen):
    s = screen
    submit(s, finish=False)
    s.event(dict(type="model_start", stage="qa_main", call=1))
    s.event(dict(type="draft_delta", attempt=1, text="사라질 조각"))
    s.expect(s.page.get_by_text("메인 에이전트 생각 중", exact=False)).to_be_visible()
    s.event(dict(type="draft_delta", attempt=1, reset=True, text="새 조각\n" * 12))
    s.expect(s.page.locator(".qa-draft")).not_to_contain_text("사라질 조각")
    s.page.get_by_role("button", name="펼치기", exact=True).click()
    s.expect(s.page.locator(".qa-draft")).to_contain_text("새 조각")
    s.event(dict(type="model_end", stage="qa_main", call=1, status="ok"))
    s.expect(s.page.get_by_text("메인 에이전트 생각 중", exact=False)).to_have_count(0)
    s.event(dict(type="model_start", stage="qa_semantic_search", call=2))
    s.expect(s.page.get_by_text("근거 찾기 생각 중", exact=False)).to_be_visible()
    s.expect(s.page.get_by_text("메인 에이전트 생각 중", exact=False)).to_have_count(0)
    s.event(dict(type="model_end", stage="qa_semantic_search", call=2, status="ok"))
    s.release.set()
    s.expect(s.page.locator(".qa-answer")).to_be_visible()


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
    s.expect(block).to_contain_text("15자")
    # 호출이 끝나면 접히고, 눌러서 다시 펼칠 수 있다.
    s.event(dict(type="model_end", stage="qa_main", call=1, status="ok"))
    s.expect(body).to_have_count(0)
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
    s.expect(process).to_contain_text("되돌림 · 근거 확인 뒤 다시 쓰기 · 뺀 단위 3개")
    s.expect(process).to_contain_text("되돌림 · 형식 오류(도구 호출 교정)")
    assert process.locator("b").count() == 0
    s.page.get_by_text("빠진 항목 2개", exact=True).click()
    s.expect(process).to_contain_text("항목 <b>가</b>")
    assert process.locator("b").count() == 0
    s.release.set()
