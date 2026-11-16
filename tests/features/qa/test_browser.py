"""질문 화면: 실제 질문 API와 러너, 합성 메일, 순차 가짜 모델만 사용한다."""

from __future__ import annotations

import json
import os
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
        assert state.release.wait(15), "시험 대본 해제 시간 초과"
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
        state.release.set()
        server.should_exit = True
        thread.join(timeout=10)


def submit(s, *, finish=True):
    s.page.goto(s.origin + "/#ask")
    s.page.get_by_role("textbox", name="질문 입력").fill("납품 일정은?")
    s.page.get_by_role("button", name="보내기", exact=True).click()
    s.expect(s.page.get_by_text("근거 확인 중", exact=False)).to_be_visible()
    # 한 노드 안에서 늘어난 토큰도 진행 줄에 보인다(천 단위 쉼표, 캐시는 있을 때만).
    s.expect(s.page.locator(".qa-progress")).to_contain_text("토큰 입력 12,345 (캐시 6,000) · 출력 456")
    if finish:
        s.release.set()
        s.expect(s.page.get_by_role("button", name="출처 1 열기").first).to_be_visible()


def test_ask_shows_progress_then_answer_with_citations(screen, tmp_path):
    s = screen
    submit(s)
    s.expect(s.page.locator(".qa-answer strong")).to_have_text("납품 일정")
    s.expect(s.page.locator(".qa-tokens")).to_have_text("토큰 입력 12,345 (캐시 6,000) · 출력 456")
    assert s.page.locator(".qa-sources .mail-list-content").count() == 1
    widths = s.page.locator(".qa-layout").evaluate(
        "e => [...e.children].map(x => x.getBoundingClientRect().width)"
    )
    assert widths[0] / widths[1] == pytest.approx(2 / 3, abs=0.01)
    widths = s.page.locator(".qa-sources").evaluate(
        "e => [...e.children].map(x => x.getBoundingClientRect().width)"
    )
    assert widths[0] / widths[1] == pytest.approx(0.5, abs=0.01)
    s.page.screenshot(path=str(tmp_path / "ask-wide.png"), full_page=True)
    s.page.set_viewport_size({"width": 900, "height": 850})
    s.expect(s.page.locator(".qa-conversation")).to_be_visible()
    s.expect(s.page.locator(".qa-source-list")).to_be_visible()
    s.expect(s.page.locator(".qa-viewer")).to_be_visible()
    assert s.page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_citation_click_opens_viewer_and_highlights_sentence(screen):
    s = screen
    submit(s)
    s.page.get_by_role("button", name="출처 1 열기").first.click()
    s.expect(
        s.page.frame_locator('iframe[title="메일 본문"]').locator("mark[data-evidence]").first
    ).to_be_visible()
    href = s.page.get_by_role("link", name="새 창에서 열기", exact=True).get_attribute("href")
    assert "/mail/1#find=" in href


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
                Excerpt(0, "없는 문장입니다", "없는 문장입니다", "mail", "body", None, None),
                Excerpt(1, second, second, "mail", "body", None, None),
            ),
        ),
    )
    submit(s)
    mark = s.page.frame_locator('iframe[title="메일 본문"]').locator("mark[data-evidence]")
    s.page.get_by_role("button", name="출처 2 열기").first.click()
    s.expect(mark.first).to_contain_text("다른 합성 근거")
    s.page.get_by_role("button", name="출처 1 열기").first.click()
    s.expect(mark.first).to_be_visible()
    s.expect(mark.first).not_to_contain_text("다른 합성 근거")


def test_reload_while_running_resumes(screen):
    s = screen
    submit(s, finish=False)
    s.page.reload()
    s.expect(s.page.get_by_text("근거 확인 중", exact=False)).to_be_visible()
    s.page.get_by_role("button", name="검색", exact=True).click()
    s.release.set()
    s.page.get_by_role("button", name="질문", exact=True).click()
    s.expect(s.page.get_by_role("button", name="출처 1 열기").first).to_be_visible()


def test_stop_then_retry(screen):
    s = screen
    submit(s, finish=False)
    s.page.get_by_role("button", name="중지", exact=True).click()
    s.expect(s.page.get_by_text("중지됨", exact=True)).to_be_visible(timeout=1000)
    s.page.get_by_role("button", name="다시 시도", exact=True).click()
    s.release.set()
    s.expect(s.page.get_by_role("button", name="출처 1 열기").first).to_be_visible()


def test_second_question_blocked_while_running(screen):
    s = screen
    submit(s, finish=False)
    s.page.get_by_role("textbox", name="질문 입력").fill("두 번째")
    s.expect(s.page.get_by_role("button", name="보내기", exact=True)).to_be_disabled()
    s.expect(s.page.get_by_text("실행 중에는 다음 질문을 보낼 수 없습니다.")).to_be_visible()
    assert s.asks == 1


def test_double_submit_sends_one_question(screen):
    s = screen
    s.page.goto(s.origin + "/#ask")
    s.page.get_by_role("textbox", name="질문 입력").fill("납품 일정은?")
    s.expect(s.page.get_by_role("button", name="보내기", exact=True)).to_be_enabled()
    s.page.get_by_role("button", name="보내기", exact=True).evaluate("b => { b.click(); b.click() }")
    s.expect(s.page.get_by_text("근거 확인 중", exact=False)).to_be_visible()
    assert s.asks == 1


def test_followup_and_sidebar_list_delete(screen):
    s = screen
    submit(s)
    s.page.get_by_role("textbox", name="질문 입력").fill("이어서 알려줘")
    s.page.get_by_role("button", name="보내기", exact=True).click()
    s.expect(s.page.locator(".qa-answer")).to_have_count(2)
    s.page.get_by_role("textbox", name="질문 입력").fill("초안 보존")
    s.page.get_by_role("button", name="☰ 이전 대화").click()
    dialog = s.page.get_by_role("dialog", name="이전 대화")
    s.expect(dialog).to_be_visible()
    assert dialog.bounding_box()["width"] == pytest.approx(320)
    s.page.keyboard.press("Escape")
    s.expect(s.page.get_by_role("textbox", name="질문 입력")).to_have_value("초안 보존")
    s.page.get_by_role("button", name="☰ 이전 대화").click()
    dialog.get_by_role("button", name="삭제", exact=True).click()
    dialog.get_by_role("button", name="취소", exact=True).click()
    dialog.get_by_role("button", name="삭제", exact=True).click()
    dialog.get_by_role("button", name="삭제 확인", exact=True).click()
    s.expect(dialog.get_by_text("이전 대화가 없습니다.")).to_be_visible()
    dialog.get_by_role("button", name="새 대화").click()
    s.expect(s.page.get_by_text("메일에 대해 질문해 보세요.")).to_be_visible()


def test_query_citation_lists_mails_and_opens_mailbox_filter(screen):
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
    s.expect(s.page.locator(".qa-sources .mail-list-content")).to_have_count(2)
    link = s.page.get_by_role("link", name="메일함에서 모두 보기")
    assert link.get_attribute("href") == "/?state=indexed#mail"
    link.click()
    s.expect(s.page).to_have_url(s.origin + "/?state=indexed#mail")


def test_notices_removed_count_not_found_keyword_only_no_identity(screen):
    s = screen
    s.removed, s.not_found = 2, ("회신 여부",)
    s.notices = ("keyword_only", "no_identity", "limit_reached", "inquiry_partial")
    submit(s)
    for text in (
        "근거를 확인하지 못해 뺀 내용 2건",
        "회신 여부",
        "키워드 검색만 사용",
        "내 주소",
        "한도",
        "문의",
    ):
        s.expect(s.page.locator(".qa-notices")).to_contain_text(text)


def test_unknown_answer_shows_searched_conditions(screen):
    s = screen
    s.answer, s.outcome, s.citations = "", "unknown", ()
    submit(s, finish=False)
    s.release.set()
    s.expect(s.page.get_by_text("메일에서 근거를 찾지 못했습니다", exact=True)).to_be_visible()
    s.expect(s.page.locator(".qa-notices")).to_contain_text("납품")


def test_markdown_table_list_bold_and_zero_external_requests(screen):
    s = screen
    s.answer = (
        "**굵게** [1](#cite-1-0)\n\n- 항목\n\n|열|값|\n|---|---|\n|가|나|\n\n"
        "[외부](https://external.invalid) ![외부 그림](https://external.invalid/p.png)\n\n"
        "<img src='https://external.invalid/x'><script>alert(1)</script>"
    )
    external = []
    s.page.on("request", lambda r: external.append(r.url) if not r.url.startswith(s.origin) else None)
    submit(s)
    s.expect(s.page.locator(".qa-answer table")).to_be_visible()
    assert s.page.locator(".qa-answer li").count() == 1
    assert s.page.locator(".qa-answer img, .qa-answer a, .qa-answer script").count() == 0
    assert external == []


def test_answer_image_enlarges_and_opens_mail(screen):
    s = screen
    image = "/api/mails/1/images/" + "a" * 64
    s.answer += f"\n\n![합성 도표]({image})"
    s.page.route(
        "**/images/*",
        lambda r: r.fulfill(
            content_type="image/svg+xml",
            body='<svg xmlns="http://www.w3.org/2000/svg" width="30" height="30"/>',
        ),
    )
    submit(s)
    s.page.get_by_role("button", name="합성 도표 확대").click()
    s.expect(s.page.get_by_role("dialog", name="내용 이미지 확대")).to_be_visible()
    s.expect(s.page.locator(".qa-viewer iframe")).to_be_visible()
    s.page.get_by_role("dialog").get_by_role("button", name="닫기", exact=True).click()


def test_gone_source_card(screen):
    s = screen
    s.citations += (Citation(2, "mail", 2),)
    submit(s)
    with s.store.batch() as conn:
        conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=1")
    s.page.reload()
    s.expect(s.page.get_by_text("더 이상 접근할 수 없는 출처", exact=False)).to_be_visible()
    s.page.get_by_role("button", name="출처 2: 제목 2").click()
    s.expect(s.page.locator(".qa-viewer iframe")).to_be_visible()


def test_trace_badge_when_enabled(screen):
    s = screen
    s.page.route(
        "**/api/qa/settings", lambda r: r.fulfill(json={"trace": {"enabled": True}, "running_turn_id": None})
    )
    s.page.goto(s.origin + "/#ask")
    s.expect(s.page.get_by_text("상세 기록 켜짐", exact=True)).to_be_visible()


def test_process_view_shows_steps_and_removed_units(screen):
    s = screen
    submit(s)
    s.page.get_by_text("과정 보기 ·", exact=False).click()
    s.expect(s.page.locator(".qa-process")).to_contain_text("다시 검색 2회")
    s.expect(s.page.locator(".qa-process")).to_contain_text("납품")
    s.page.get_by_text("뺀 내용과 이유", exact=True).click()
    s.expect(s.page.get_by_text("확인되지 않은 문장", exact=False)).to_be_visible()


def test_process_view_expands_trace_as_plain_text(screen):
    s = screen
    s.page.route(
        "**/api/qa/turns/*/trace",
        lambda r: r.fulfill(
            json={
                "lines": [
                    json.dumps(
                        {
                            "stage": "qa_main",
                            "prompt": "<img src=https://external.invalid/trace>**그대로**",
                            "args": {"query": "납품"},
                            "result": "합성",
                        },
                        ensure_ascii=False,
                    )
                ]
            }
        ),
    )
    submit(s)
    s.page.get_by_text("과정 보기 ·", exact=False).click()
    s.page.get_by_role("button", name="상세 기록 불러오기").click()
    s.page.get_by_text("상세 기록 1", exact=False).click()
    s.expect(s.page.locator(".qa-trace pre")).to_contain_text("<img")
    assert s.page.locator(".qa-trace img, .qa-trace strong").count() == 0


def test_narrow_layout(screen, tmp_path):
    s = screen
    s.page.set_viewport_size({"width": 700, "height": 850})
    submit(s)
    s.page.get_by_role("textbox", name="질문 입력").fill("초안")
    s.page.get_by_role("button", name="출처 1 열기").first.click()
    s.expect(s.page.locator(".qa-viewer")).to_be_visible()
    s.expect(s.page.locator(".qa-conversation")).to_be_hidden()
    s.page.get_by_role("button", name="← 출처 목록").click()
    s.expect(s.page.locator(".qa-source-list")).to_be_visible()
    s.page.get_by_role("button", name="대화", exact=True).click()
    s.expect(s.page.get_by_role("textbox", name="질문 입력")).to_have_value("초안")
    assert s.page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    s.page.screenshot(path=str(tmp_path / "ask-narrow.png"), full_page=True)
    s.page.set_viewport_size({"width": 1500, "height": 950})
    s.expect(s.page.locator(".qa-viewer")).to_be_visible()
    s.expect(s.page.locator(".qa-source-list")).to_be_visible()


def test_tab_hidden_before_first_wave(screen):
    s = screen
    s.completed = False
    s.page.goto(s.origin + "/#ask")
    s.expect(s.page.get_by_role("button", name="질문", exact=True)).to_have_count(0)
    s.expect(s.page.get_by_text("초기 구축을 마치면 질문할 수 있습니다.")).to_be_visible()


def test_hash_routes(screen):
    s = screen
    submit(s)
    assert s.page.url.endswith("#ask/1")
    s.page.goto(s.origin + "/#mail")
    s.page.goto(s.origin + "/#ask/1")
    s.expect(s.page.locator(".qa-answer")).to_be_visible()


def test_empty_state_without_conversations(screen):
    s = screen
    s.page.goto(s.origin + "/#ask")
    s.expect(s.page.get_by_text("메일에 대해 질문해 보세요.")).to_be_visible()
    s.expect(s.page.get_by_role("dialog")).to_have_count(0)
    s.expect(s.page.get_by_text("출처 없음", exact=True)).to_be_visible()


def test_deleted_running_conversation_returns_to_empty_state(screen):
    s = screen
    submit(s, finish=False)
    response = s.page.request.delete(s.origin + "/api/qa/conversations/1", headers={"Origin": s.origin})
    assert response.ok
    s.expect(s.page.get_by_text("메일에 대해 질문해 보세요.")).to_be_visible()
    s.page.get_by_role("textbox", name="질문 입력").fill("다른 질문")
    s.expect(s.page.get_by_role("button", name="보내기", exact=True)).to_be_enabled()
