"""합성 카드 탭과 실제 뷰어의 브라우저 계약."""

import os
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI

from mailmgr.app.viewer_settings import save_viewer_settings
from mailmgr.features.ingestion.normalize import Normalizer

from ..ingestion.synth import put
from .test_browser import serve_viewer
from .test_cards import add_card, add_item
from .test_mailbox import add_mail
from .test_viewer import env as env
from .test_viewer import synthetic

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인"),
]


def test_cards_tab_navigation_paging_evidence_and_empty_states(env: tuple) -> None:
    store, cap, scan, folder = env
    save_viewer_settings(store.config, True)
    quote = "이 문장을 근거로 삼습니다."
    mid = put(
        cap,
        scan,
        folder,
        synthetic(f'<p>{quote}</p><img src="https://track.test/pixel">'),
    )
    Normalizer(store.writer, store.blobs).normalize(mid)
    store.writer.execute("INSERT INTO triage_override VALUES (?,'indexed','now')", (mid,))
    tid = store.writer.execute("SELECT thread_id FROM thread_member WHERE mail_id=?", (mid,)).fetchone()[0]
    store.writer.execute("UPDATE thread SET title='첫 합성 카드' WHERE id=?", (tid,))
    store.writer.execute("UPDATE mail SET received_at='2026-11-21T23:30:00Z' WHERE id=?", (mid,))
    add_card(store, tid, summary="합성 요약", members=(mid,), basis=mid, truncated=True)
    detail = "합성 시험의 배경과 진행 경과"
    store.writer.execute("UPDATE thread_card SET detail=? WHERE thread_id=?", (detail, tid))
    add_item(store, tid, 1, mid, quote=quote)
    recent = {1: "2026-11-21T09:00:00Z", 2: "2026-11-16T09:00:00Z"}
    for offset in range(1, 54):
        add_mail(
            store,
            mid + offset,
            thread=tid + offset,
            sender="synthetic@example.test",
            date=recent.get(offset, "2026-11-15T09:00:00Z"),
        )
        add_card(store, tid + offset, summary="추가 카드", state="open" if offset < 4 else "resolved")
    related_title = "후속 합성 카드"
    store.writer.execute("UPDATE thread SET title=? WHERE id=?", (related_title, tid + 2))
    store.writer.execute("UPDATE thread SET title='미분류 합성 카드' WHERE id=?", (tid + 1,))
    store.writer.execute(
        "UPDATE thread_card SET status='failed',state='unknown' WHERE thread_id=?", (tid + 1,)
    )

    def configure(app: FastAPI) -> None:
        from mailmgr.app.cards import card_services
        from mailmgr.app.mailbox import mailbox_services
        from mailmgr.app.viewer_api import cards_router, mailbox_router

        app.include_router(cards_router(lambda: store, card_services))
        app.include_router(mailbox_router(lambda: store, mailbox_services))

        @app.get("/api/setup")
        async def setup() -> dict:
            return {"completed": True}

        @app.get("/api/health")
        async def health() -> dict:
            return {"status": "ok", "version": "test"}

    sync_api = pytest.importorskip("playwright.sync_api")
    with serve_viewer(store, configure=configure) as origin, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 1000}, timezone_id="Asia/Seoul")
        external: list[str] = []

        def network(route: object) -> None:
            if route.request.url.startswith(origin + "/"):
                route.continue_()
            else:
                external.append(route.request.url)
                route.abort()

        context.route("**/*", network)
        page = context.new_page()
        page.clock.install(time=datetime(2026, 11, 22, 14, tzinfo=UTC))

        def blank_setup(route: object) -> None:
            route.fulfill(json={"completed": False, "sources": []})

        page.route("**/api/setup", blank_setup)
        page.goto(origin + "/#cards")
        tab = page.get_by_role("button", name="스레드 카드", exact=True)
        sync_api.expect(page.get_by_text("초기 구축을 마치면 스레드 카드를 볼 수 있습니다.")).to_be_visible()
        sync_api.expect(tab).to_have_count(0)
        page.unroute("**/api/setup", blank_setup)
        page.goto(origin + "/")
        page.reload()
        sync_api.expect(tab).to_be_visible()
        visible_tabs = page.locator("nav .tab").all_text_contents()
        assert visible_tabs.index("스레드 카드") == visible_tabs.index("메일함") + 1
        tab.click()
        assert page.url.endswith("#cards")
        board = page.get_by_role("region", name="스레드 카드 보드")
        first_card = board.get_by_role("button", name="첫 합성 카드", exact=True)
        sync_api.expect(first_card).to_be_visible()
        view_menu = page.get_by_role("navigation", name="스레드 카드 보기")
        sync_api.expect(view_menu).to_be_visible()
        theme = page.get_by_role("button", name="테마 선택", exact=True)
        theme_position = theme.bounding_box()
        page.get_by_role("button", name="질문", exact=True).click()
        sync_api.expect(page.get_by_role("region", name="질문 대화")).to_be_visible()
        qa_position = theme.bounding_box()
        assert abs(theme_position["x"] - qa_position["x"]) <= 2
        assert abs(theme_position["y"] - qa_position["y"]) <= 2
        tab.click()
        sync_api.expect(page.get_by_role("heading", name="스레드 카드", exact=True)).to_have_count(1)
        recent_threads = board.get_by_role("region", name="최근 메일 순", exact=True)
        sync_api.expect(recent_threads.get_by_role("region", name="오늘")).to_contain_text("첫 합성 카드")
        sync_api.expect(recent_threads.get_by_role("region", name="어제")).to_contain_text("카드 실패")
        within_week = recent_threads.get_by_role("region", name="지난 7일")
        sync_api.expect(within_week).to_contain_text(related_title)
        prior = recent_threads.get_by_role("region", name="그 이전")
        sync_api.expect(prior.get_by_role("button", name=f"대화 {tid + 53}", exact=True)).to_be_visible()
        sync_api.expect(first_card.get_by_text("메일 1통")).to_be_visible()
        sync_api.expect(first_card).to_have_accessible_description("미결 합성 요약 메일 1통 2026-11-22")
        page.get_by_role("button", name="50줄 더 보기", exact=True).click()
        sync_api.expect(prior.get_by_role("button", name=f"대화 {tid + 3}", exact=True)).to_be_visible()
        sync_api.expect(prior).to_have_count(1)
        toolbar = page.locator(".cards-workspace .mailbox-toolbar")
        toolbar_color = toolbar.evaluate("element => getComputedStyle(element).backgroundColor")
        assert toolbar_color != "rgb(255, 255, 255)"
        board.get_by_role("button", name="첫 합성 카드 즐겨찾기", exact=True).click()
        favorites = board.get_by_role("region", name="즐겨찾기")
        sync_api.expect(favorites.get_by_role("button", name="첫 합성 카드", exact=True)).to_be_visible()
        sync_api.expect(recent_threads.get_by_role("region", name="오늘")).to_have_count(0)
        page.reload()
        sync_api.expect(favorites.get_by_role("button", name="첫 합성 카드", exact=True)).to_be_visible()
        page.get_by_label("정렬", exact=True).select_option("open")
        prioritized = board.get_by_role("region", name="미결 우선", exact=True)
        open_threads = prioritized.get_by_role("region", name="미결 스레드", exact=True)
        other_threads = prioritized.get_by_role("region", name="그 외 스레드", exact=True)
        open_card = open_threads.get_by_role("button", name=related_title, exact=True)
        sync_api.expect(open_card).to_be_visible()
        sync_api.expect(other_threads).to_contain_text("카드 실패")
        assert open_threads.bounding_box()["y"] < other_threads.bounding_box()["y"]
        first_card.press("Enter")
        sync_api.expect(page.locator(".cards-detail").get_by_text(detail, exact=True)).to_be_visible()
        sync_api.expect(page.get_by_role("button", name="상세 닫기", exact=True)).to_be_focused()
        view_menu.get_by_role("button", name="그래프", exact=True).click()
        graph = page.get_by_role("region", name="스레드 연결 그래프")
        connected = graph.get_by_role("region", name="연결된 스레드")
        sync_api.expect(connected.locator(".cards-graph-links polyline")).to_have_count(2)
        relations = connected.get_by_role("list", name="스레드 연결 관계")
        first_relation = relations.get_by_role("listitem").first
        sync_api.expect(first_relation).to_have_text(f"첫 합성 카드 ↔ {related_title}")
        graph_favorite = connected.get_by_role("button", name="첫 합성 카드", exact=True)
        sync_api.expect(graph_favorite).to_have_attribute("aria-expanded", "true")
        connected.get_by_role("button", name=related_title, exact=True).click()
        sync_api.expect(page.locator(".cards-detail").get_by_text(related_title, exact=True)).to_be_visible()
        assert page.url.endswith(f"#cards/{tid + 2}")
        assert parse_qs(urlsplit(page.url).query) == {"sort": ["open"], "view": ["graph"]}
        view_menu.get_by_role("button", name="중요도", exact=True).click()
        priority = page.get_by_role("region", name="스레드 중요도")
        large = priority.get_by_role("button", name="첫 합성 카드", exact=True)
        medium = priority.get_by_role("button", name=related_title, exact=True)
        small = priority.get_by_role("button", name=f"대화 {tid + 53}", exact=True)
        sync_api.expect(medium).to_have_attribute("aria-expanded", "true")
        bands = priority.locator(".cards-priority-band")
        sync_api.expect(bands.first).to_be_visible()
        assert bands.evaluate_all("""bands => bands.every(band => {
            const rect = band.getBoundingClientRect();
            const gap = parseFloat(getComputedStyle(band).gap);
            const covered = [...band.children].reduce((total, tile) => {
                const {width, height} = tile.getBoundingClientRect();
                return total + (width + gap) * (height + gap);
            }, 0);
            const expected = (rect.width + gap) * (rect.height + gap);
            return Math.abs(covered - expected) / expected < 0.001;
        })""")
        bounds = [card.bounding_box() for card in (large, medium, small)]
        areas = [rect["width"] * rect["height"] for rect in bounds]
        assert areas[0] > areas[1] > areas[2]
        page.evaluate("document.documentElement.style.fontSize = '32px'")
        small_subject = small.get_by_text(f"대화 {tid + 53}", exact=True)
        assert small_subject.bounding_box()["height"] >= 30
        page.evaluate("document.documentElement.style.removeProperty('font-size')")
        tiles = priority.locator(".cards-note-main")
        sync_api.expect(tiles.nth(1)).to_have_attribute("aria-label", "미분류 합성 카드")
        sync_api.expect(tiles.nth(2)).to_have_attribute("aria-label", related_title)
        old_star = priority.get_by_role("button", name=f"대화 {tid + 53} 즐겨찾기", exact=True)
        old_star.click()
        sync_api.expect(old_star).to_have_attribute("aria-pressed", "true")
        sync_api.expect(tiles.nth(3)).to_have_attribute("aria-label", f"대화 {tid + 53}")
        enlarged = small.bounding_box()
        assert enlarged["width"] * enlarged["height"] > areas[2]
        old_star.click()
        sync_api.expect(old_star).to_have_attribute("aria-pressed", "false")

        view_menu.get_by_role("button", name="피드", exact=True).click()
        feed = page.get_by_role("region", name="스레드 피드")
        today_feed = feed.get_by_role("region", name="오늘", exact=True)
        today_card = today_feed.get_by_role("button", name="첫 합성 카드", exact=True)
        sync_api.expect(today_card.get_by_text("합성 요약", exact=True)).to_be_visible()
        assert today_card.bounding_box()["height"] >= 250
        yesterday_feed = feed.get_by_role("region", name="어제", exact=True)
        sync_api.expect(yesterday_feed).to_contain_text("미분류 합성 카드")
        assert today_feed.bounding_box()["y"] < yesterday_feed.bounding_box()["y"]
        older_feed = feed.get_by_role("region", name="2026년 11월 15일", exact=True)
        page.get_by_role("button", name="50줄 더 보기", exact=True).click()
        sync_api.expect(older_feed.get_by_role("button", name=f"대화 {tid + 3}", exact=True)).to_be_visible()
        sync_api.expect(older_feed).to_have_count(1)
        today_card.click()
        sync_api.expect(page.locator(".cards-detail").get_by_text(detail, exact=True)).to_be_visible()
        page.get_by_role("button", name="목록", exact=True).click()
        sync_api.expect(
            page.get_by_role("grid", name="스레드 카드 목록").get_by_role("row").first
        ).to_have_attribute("aria-selected", "true")
        page.get_by_role("button", name="보드", exact=True).click()
        sync_api.expect(first_card).to_have_attribute("aria-expanded", "true")
        sync_api.expect(page.locator(".cards-detail").get_by_text(detail, exact=True)).to_be_visible()
        page.get_by_role("button", name="상세 닫기", exact=True).click()
        sync_api.expect(page.locator(".cards-detail")).to_have_count(0)
        board.evaluate("element => element.scrollTop = 180")
        visible_card = board.locator(".cards-note-main").nth(8)
        visible_card.scroll_into_view_if_needed()
        previous_scroll = board.evaluate("element => element.scrollTop")
        assert previous_scroll > 0
        visible_card.click()
        page.get_by_role("button", name="상세 닫기", exact=True).click()
        page.wait_for_function(
            "previous => document.querySelector('.cards-board-scroll').scrollTop === previous",
            arg=previous_scroll,
        )
        page.set_viewport_size({"width": 390, "height": 850})
        menu_trigger = page.get_by_role("button", name="스레드 카드 보기 열기", exact=True)
        menu_trigger.click()
        view_drawer = page.get_by_role("dialog", name="스레드 카드 보기")
        sync_api.expect(view_drawer.get_by_role("button", name="그래프", exact=True)).to_be_visible()
        page.get_by_role("button", name="테마 선택", exact=True).click()
        page.get_by_role("menuitemradio", name="라이트", exact=True).click()
        view_drawer.get_by_role("button", name="보기 메뉴 닫기", exact=True).click()
        sync_api.expect(view_drawer).not_to_be_visible()
        sync_api.expect(menu_trigger).to_be_focused()
        assert board.evaluate("element => element.scrollWidth <= element.clientWidth")
        navigation = page.get_by_role("navigation")
        assert navigation.bounding_box()["height"] < 65
        search = page.get_by_role("textbox", name="빠른 거르기")
        assert search.evaluate("element => parseFloat(getComputedStyle(element).paddingLeft)") >= 32
        first_card.click()
        drawer = page.get_by_role("dialog", name="스레드 카드 상세")
        sync_api.expect(drawer.get_by_text(detail, exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        sync_api.expect(drawer).not_to_be_visible()
        page.set_viewport_size({"width": 1440, "height": 1000})
        page.get_by_role("button", name="목록", exact=True).click()
        sync_api.expect(page.get_by_label("정렬", exact=True)).to_have_value("open")
        listing = page.get_by_role("grid", name="스레드 카드 목록")
        options = listing.get_by_role("row")
        sync_api.expect(options.first).to_contain_text("첫 합성 카드")
        first_star = listing.get_by_role("button", name="첫 합성 카드 즐겨찾기", exact=True)
        first_star.click()
        sync_api.expect(first_star).to_have_attribute("aria-pressed", "false")
        page.get_by_label("정렬", exact=True).select_option("recent")
        sync_api.expect(options).to_have_count(50)
        options.last.scroll_into_view_if_needed()
        listing.evaluate("element => element.scrollTop = element.scrollHeight")
        sync_api.expect(options).to_have_count(54)
        later_star = options.last.get_by_role("button", name="즐겨찾기", exact=False)
        later_label = later_star.get_attribute("aria-label")
        assert later_label
        later_star.press("Enter")
        moved_star = listing.get_by_role("button", name=later_label, exact=True)
        sync_api.expect(moved_star).to_have_attribute("aria-pressed", "true")
        sync_api.expect(moved_star).to_be_focused()
        sync_api.expect(options).to_have_count(54)
        assert listing.evaluate("element => element.scrollTop") > 0
        moved_star.press("ArrowDown")
        sync_api.expect(page.locator(".cards-detail")).to_have_count(0)
        moved_star.press("Enter")
        sync_api.expect(moved_star).to_have_attribute("aria-pressed", "false")
        sync_api.expect(options).to_have_count(54)
        listing.evaluate("element => element.scrollTop = 0")
        listing.press("ArrowDown")
        sync_api.expect(page.get_by_text("AI가 만든 카드입니다. 원문과 다를 수 있습니다")).to_be_visible()
        sync_api.expect(page.get_by_text("일부 메일만 보고 만든 카드")).to_be_visible()
        reading = page.locator(".cards-detail")
        sync_api.expect(reading.get_by_role("heading", name="상세", exact=True)).to_be_visible()
        sync_api.expect(reading.get_by_text(detail, exact=True)).to_be_visible()
        assert reading.locator("section > h4").all_text_contents()[:3] == ["요약", "상세", "진행 상태"]
        sync_api.expect(reading.get_by_text("AI 판단", exact=True)).to_have_count(3)
        sync_api.expect(listing.get_by_text(detail, exact=True)).to_have_count(0)
        assert page.url.endswith(f"#cards/{tid}")
        assert (
            listing.bounding_box()["x"]
            < page.get_by_role("region", name="스레드 카드 상세").bounding_box()["x"]
        )

        listing.press("ArrowDown")
        sync_api.expect(options.nth(1)).to_have_attribute("aria-selected", "true")
        sync_api.expect(reading.get_by_text("추가 카드", exact=True)).to_be_visible()
        sync_api.expect(reading.get_by_role("heading", name="상세", exact=True)).to_have_count(0)
        listing.press("ArrowUp")
        sync_api.expect(options.first).to_have_attribute("aria-selected", "true")
        with page.expect_popup() as opened:
            page.get_by_role("link", name=quote, exact=True).click()
        viewer = opened.value
        body = viewer.frame_locator('iframe[title="메일 본문"]')
        sync_api.expect(body.locator("mark[data-evidence]")).to_have_text(quote)
        assert parse_qs(urlsplit(viewer.url).fragment) == {"find": [quote]}
        viewer.wait_for_load_state("networkidle")
        viewer.close()

        page.get_by_role("button", name="미결", exact=True).click()
        page.get_by_label("빠른 거르기", exact=True).fill("합성 요약")
        sync_api.expect(options).to_have_count(1)
        assert parse_qs(urlsplit(page.url).query) == {"view": ["list"], "state": ["open"], "q": ["합성 요약"]}
        page.reload()
        sync_api.expect(page.get_by_label("빠른 거르기", exact=True)).to_have_value("합성 요약")
        sync_api.expect(options.first).to_have_attribute("aria-selected", "true")
        page.set_viewport_size({"width": 899, "height": 1000})
        sync_api.expect(listing).not_to_be_visible()
        page.get_by_role("button", name="목록으로", exact=True).click()
        sync_api.expect(listing).to_be_visible()
        options.first.click()
        sync_api.expect(listing).not_to_be_visible()
        page.get_by_role("link", name=f"메일 {mid} 한 줄", exact=False).click()
        assert page.url.endswith(f"#mail/{mid}")
        sync_api.expect(page.get_by_role("button", name="메일함", exact=True)).to_have_class("tab active")
        sync_api.expect(page.locator('iframe[title="메일 본문"]')).to_be_visible()
        tab.click()
        page.get_by_role("button", name="목록으로", exact=True).click()
        sync_api.expect(page.get_by_label("빠른 거르기", exact=True)).to_have_value("합성 요약")
        page.get_by_role("button", name="카드 실패만", exact=True).click()
        sync_api.expect(page.get_by_text("조건에 맞는 카드 없음", exact=True)).to_be_visible()
        page.get_by_role("button", name="거르기 지우기", exact=True).click()
        page.get_by_role("button", name="카드 실패만", exact=True).click()
        sync_api.expect(options.get_by_text("카드 실패", exact=True)).to_be_visible()
        menu_trigger.click()
        view_drawer.get_by_role("button", name="보드", exact=True).click()
        sync_api.expect(menu_trigger).to_be_focused()
        yesterday = recent_threads.get_by_role("region", name="어제", exact=True)
        sync_api.expect(yesterday.get_by_text("카드 실패", exact=True)).to_be_visible()
        sync_api.expect(board.get_by_text("모름", exact=True)).to_be_visible()
        menu_trigger.click()
        view_drawer.get_by_role("button", name="피드", exact=True).click()
        failed_feed_card = feed.get_by_role("button", name="미분류 합성 카드", exact=True)
        sync_api.expect(yesterday_feed.get_by_text("카드 실패", exact=True)).to_be_visible()
        failed_feed_card.focus()
        page.clock.fast_forward(60 * 60 * 1000)
        due_feed = feed.get_by_role("region", name="2026년 11월 21일", exact=True)
        sync_api.expect(due_feed.get_by_text("카드 실패", exact=True)).to_be_visible()
        sync_api.expect(failed_feed_card).to_be_focused()
        menu_trigger.click()
        view_drawer.get_by_role("button", name="보드", exact=True).click()
        sync_api.expect(within_week.get_by_text("카드 실패", exact=True)).to_be_visible()
        sync_api.expect(yesterday).to_have_count(0)

        store.writer.execute("DELETE FROM thread_card")
        page.reload()
        sync_api.expect(
            page.get_by_text(
                '아직 만든 스레드 카드가 없습니다(AI 정리 시간대나 "지금 AI 정리"로 만들어집니다)', exact=True
            )
        ).to_be_visible()
        page.wait_for_load_state("networkidle")
        assert external == []
        browser.close()


def test_issue_card_popup_and_open_mail(env: tuple) -> None:
    store, cap, scan, folder = env
    quote = "교육장 대관 견적을 비교해 팀에 공유했습니다."
    mid = put(
        cap,
        scan,
        folder,
        synthetic(f"<p>앞 문장입니다. {quote} 뒤 문장입니다.</p>"),
    )
    Normalizer(store.writer, store.blobs).normalize(mid)
    store.writer.execute("INSERT INTO triage_override VALUES (?,'indexed','now')", (mid,))
    tid = store.writer.execute("SELECT thread_id FROM thread_member WHERE mail_id=?", (mid,)).fetchone()[0]
    store.writer.execute("UPDATE thread SET title='이슈 카드 합성 스레드' WHERE id=?", (tid,))
    store.writer.execute("UPDATE mail SET received_at='2026-11-21T23:30:00Z' WHERE id=?", (mid,))
    store.writer.execute(
        "INSERT INTO thread_card(thread_id,status,method,summary,state,input_hash,format,mail_count,"
        "truncated,model,created_at) VALUES (?,'done','llm','교육장 대관 이슈 요약','open','h2',2,1,0,"
        "'fake','2026-11-21T23:30:00Z')",
        (tid,),
    )
    store.writer.execute(
        "INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash,file_hash)"
        " VALUES (?,?,'견적 공유','report','bh','fh')",
        (tid, mid),
    )
    store.writer.execute(
        "INSERT INTO thread_card_issue(thread_id,no,title,status,judgment,mail_id,quote,opened_mail_id,"
        "updated_at) VALUES (?,1,'교육장 대관 선정','open','재무팀 승인을 기다린다.',?,?,?,"
        "'2026-11-21T23:30:00Z')",
        (tid, mid, quote, mid),
    )
    store.writer.execute(
        "INSERT INTO thread_card_issue(thread_id,no,title,status,judgment,mail_id,quote,opened_mail_id,"
        "updated_at) VALUES (?,2,'참석자 명단 취합','resolved','명단 취합이 끝났다.',?,?,?,"
        "'2026-11-21T23:30:00Z')",
        (tid, mid, quote, mid),
    )
    store.writer.execute(
        "INSERT INTO thread_card_issue_item(thread_id,issue_no,item_no,kind,text,mail_id,quote,"
        "owner,due,direction,item_state) VALUES (?,1,1,'action','재무팀이 견적을 승인한다.',?,?,'재무팀',"
        "'11월 25일','waiting','open')",
        (tid, mid, quote),
    )

    def configure(app: FastAPI) -> None:
        from mailmgr.app.cards import card_services
        from mailmgr.app.mailbox import mailbox_services
        from mailmgr.app.viewer_api import cards_router, mailbox_router

        app.include_router(cards_router(lambda: store, card_services))
        app.include_router(mailbox_router(lambda: store, mailbox_services))

        @app.get("/api/setup")
        async def setup() -> dict:
            return {"completed": True}

        @app.get("/api/health")
        async def health() -> dict:
            return {"status": "ok", "version": "test"}

    sync_api = pytest.importorskip("playwright.sync_api")
    with serve_viewer(store, configure=configure) as origin, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 1000}, timezone_id="Asia/Seoul")
        page = context.new_page()
        page.goto(f"{origin}/#cards/{tid}")

        open_issue = page.locator("details[data-issue='I1']")
        closed_issue = page.locator("details[data-issue='I2']")
        sync_api.expect(open_issue).to_have_attribute("open", "")
        sync_api.expect(closed_issue).not_to_have_attribute("open", "")

        # 1. 마우스를 올리면 팝업에 강조된 인용이 보인다.
        item_row = open_issue.locator("li[data-item='I1-1']")
        item_row.hover()
        tooltip = item_row.get_by_role("tooltip")
        sync_api.expect(tooltip.locator("mark")).to_have_text(quote)

        # 마우스를 치우고 ⓘ에 키보드 포커스 후 Enter로 팝업을 연다.
        page.mouse.move(0, 0)
        info_btn = open_issue.get_by_role("button", name="I1-1 근거 보기", exact=True)
        info_btn.focus()
        info_btn.press("Enter")
        sync_api.expect(tooltip.locator("mark")).to_have_text(quote)

        # Escape로 팝업만 닫히고 카드 상세 패널은 유지된다.
        info_btn.press("Escape")
        sync_api.expect(tooltip).to_have_count(0)
        sync_api.expect(open_issue).to_be_visible()

        # 2. 항목을 누르면 메일 보기가 열리고 주소에 #find=가 붙는다.
        with page.expect_popup() as opened:
            item_row.locator("button.issue-row-main").click()
        viewer = opened.value
        viewer.wait_for_load_state("domcontentloaded")
        assert parse_qs(urlsplit(viewer.url).fragment) == {"find": [quote]}
        body = viewer.frame_locator('iframe[title="메일 본문"]')
        sync_api.expect(body.locator("mark[data-evidence]")).to_have_text(quote)
        viewer.close()
        browser.close()
