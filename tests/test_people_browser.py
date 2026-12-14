"""사람 탭·인물 카드·더 보기·메일함 링크·해시 열기 브라우저 시험."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn

from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.config import ConfigStore
from mailmgr.core.config.profile import Profile, save_profile
from mailmgr.core.store import Store, now_utc
from mailmgr.features.ingestion.contacts import refresh_contacts
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_BROWSER") != "1", reason="브라우저 옵트인")


@contextmanager
def _running_server(data_dir: Path, config_dir: Path) -> Iterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(Settings(port=port, data_dir=data_dir, config_dir=config_dir)),
            host="127.0.0.1",
            port=port,
            log_level="critical",
            timeout_graceful_shutdown=5,
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until = time.monotonic() + 15
    while not server.started and thread.is_alive() and time.monotonic() < until:
        time.sleep(0.01)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def _seed_people(data_dir: Path, config_dir: Path) -> None:
    config = ConfigStore(config_dir)
    save_profile(config, Profile(names=("나",), addresses=("me@x.example",)))
    store = Store(data_dir, config=config)
    store.migrate(MIGRATIONS)
    now = now_utc()
    try:
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO setting(key,value) VALUES ('setup.completed_at', ?)",
                (f'"{now}"',),
            )
            # 1) 상세 카드가 있는 사람: 홍길동 (18개 스레드 → 처음 15개 + 더 보기 3개)
            for i in range(1, 19):
                day = f"2026-{(i - 1) // 2 + 1:02d}-{((i - 1) % 2) * 10 + 5:02d}T09:00:00Z"
                sig = (
                    "홍길동 드림\n\n가나상사 영업1팀 대리"
                    if i <= 9
                    else "홍길동 드림\n\n가나상사 영업1팀 과장"
                )
                conn.execute(
                    "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,received_at,"
                    "is_restored,created_at) VALUES (?,?,?,?,?,?,0,?)",
                    (i, f"홍길동 안건 {i}", "홍길동", "hong@x.example", day, day, day),
                )
                conn.execute(
                    "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,normalizer_version)"
                    " VALUES (?,'plain',?,?,?)",
                    (i, "본문\n\n" + sig, sig, NORMALIZER_VERSION),
                )
                conn.execute(
                    "INSERT INTO recipient(mail_id,seq,kind,name,address)"
                    " VALUES (?,0,'to','나','me@x.example')",
                    (i,),
                )
                conn.execute(
                    "INSERT INTO triage_result(mail_id,state,decided_by,decided_at)"
                    " VALUES (?,'indexed','rule',?)",
                    (i, day),
                )
                conn.execute(
                    "INSERT INTO thread(id,title,first_at,last_at) VALUES (?,?,?,?)",
                    (i, f"홍길동 스레드 {i}", day, day),
                )
                conn.execute(
                    "INSERT INTO thread_member(mail_id,thread_id,link_basis,depth) VALUES (?,?,'new',0)",
                    (i, i),
                )
                if i == 18:
                    conn.execute(
                        "INSERT INTO thread_card(thread_id,status,method,summary,input_hash,created_at)"
                        " VALUES (18,'done','llm','최신 스레드 요약','h',?)",
                        (day,),
                    )
                refresh_contacts(conn, i)

            conn.execute(
                "INSERT INTO person_card"
                "(address,status,summary_md,covered_mail_id,input_hash,format,hidden,created_at,updated_at)"
                " VALUES ('hong@x.example','done',?,18,'h',1,0,?,?)",
                ("- 영업1팀 거래처 협의 담당\n- 최근: 최종 안건 확인", now, now),
            )
            conn.execute(
                "INSERT INTO person_card_role(address,thread_id,role,updated_mail_id)"
                " VALUES ('hong@x.example',18,'최종 일정 조율 요청',18)"
            )

            # 2) 기본 카드만 있는 사람: 이영희 (2통, 상세 없음)
            for k in range(1, 3):
                mid = 100 + k
                day = f"2026-07-0{k}T09:00:00Z"
                sig = "이영희 드림\n\n가나상사 품질팀 선임"
                conn.execute(
                    "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,received_at,"
                    "is_restored,created_at) VALUES (?,?,?,?,?,?,0,?)",
                    (mid, f"이영희 안건 {k}", "이영희", "lee@x.example", day, day, day),
                )
                conn.execute(
                    "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,normalizer_version)"
                    " VALUES (?,'plain',?,?,?)",
                    (mid, "본문\n\n" + sig, sig, NORMALIZER_VERSION),
                )
                conn.execute(
                    "INSERT INTO recipient(mail_id,seq,kind,name,address)"
                    " VALUES (?,0,'to','나','me@x.example')",
                    (mid,),
                )
                conn.execute(
                    "INSERT INTO triage_result(mail_id,state,decided_by,decided_at)"
                    " VALUES (?,'indexed','rule',?)",
                    (mid, day),
                )
                conn.execute(
                    "INSERT INTO thread(id,title,first_at,last_at) VALUES (?,?,?,?)",
                    (mid, f"이영희 스레드 {k}", day, day),
                )
                conn.execute(
                    "INSERT INTO thread_member(mail_id,thread_id,link_basis,depth) VALUES (?,?,'new',0)",
                    (mid, mid),
                )
                refresh_contacts(conn, mid)
    finally:
        store.close()


def test_people_tab_card_expand_search_hash_and_mailbox_link(tmp_path: Path) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    _seed_people(data_dir, config_dir)

    with _running_server(data_dir, config_dir) as base_url, sync_api.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.set_default_timeout(5000)

        # 사람 탭 열기
        page.goto(f"{base_url}/#people")
        page.get_by_role("heading", name="사람", exact=True).wait_for()

        # 왼쪽 목록에 홍길동(상세)과 이영희가 보인다.
        list_pane = page.locator(".people-list-pane")
        list_pane.get_by_text("홍길동").wait_for()
        list_pane.get_by_text("이영희").wait_for()

        # 홍길동 선택 → 상세 카드(이력 표·업무 요약·함께한 스레드 15개 + 더 보기·주고받은 메일)
        list_pane.get_by_role("button", name="홍길동", exact=False).click()
        detail = page.locator(".people-detail-pane")
        detail.get_by_text("hong@x.example").wait_for()
        detail.get_by_text("영업1팀 거래처 협의 담당").wait_for()
        detail.get_by_text("최종 일정 조율 요청").wait_for()
        assert detail.locator(".people-history-table tbody tr").count() == 2
        assert detail.locator(".people-threads-table tbody tr").count() == 15
        # 스레드 18은 스레드 카드 링크(#cards/18)
        assert detail.get_by_role("link", name="홍길동 스레드 18").get_attribute("href") == "#cards/18"

        # 더 보기 클릭 → 18개 모두 보임
        detail.get_by_role("button", name="더 보기", exact=False).click()
        assert detail.locator(".people-threads-table tbody tr").count() == 18

        # 메일함 참여자 필터 링크 확인
        mailbox_link = detail.get_by_role("link", name="메일함에서 모두 보기")
        href = mailbox_link.get_attribute("href") or ""
        assert "participant=hong%40x.example" in href and href.endswith("#mail")

        # 검색 필터
        list_pane.get_by_label("사람 검색").fill("품질팀")
        list_pane.get_by_role("button", name="홍길동", exact=False).wait_for(state="hidden")
        assert list_pane.get_by_role("button", name="이영희", exact=False).count() == 1

        # 해시로 직접 기본 카드 사람 열기 → 업무 요약·역할 칸 없음
        page.goto(f"{base_url}/#people/lee@x.example")
        detail.get_by_text("lee@x.example").wait_for()
        assert detail.get_by_text("업무 요약").count() == 0
        assert detail.locator(".people-threads-table thead th", has_text="역할").count() == 0
        assert detail.locator(".people-threads-table tbody tr").count() == 2

        browser.close()
