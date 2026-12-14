"""사람 목록·인물 카드·주고받은 메일·사람 설정 API 시험."""

from __future__ import annotations

import asyncio
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mailmgr.app import server
from mailmgr.app.build.worker import BuildWorker
from mailmgr.app.config import Settings
from mailmgr.app.search_runtime import SearchRuntime
from mailmgr.core.config.profile import Profile, save_profile
from mailmgr.core.config.store import ConfigStore
from mailmgr.core.store import Store
from mailmgr.core.store import db as store_db
from mailmgr.features.ingestion.contacts import refresh_contacts
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION


class _LoopReads:
    def __init__(self) -> None:
        self.on = False
        self.found: list[str] = []

    def watch(self, real: Callable[..., Any], what: str) -> Callable[..., Any]:
        def watched(*args: Any, **kwargs: Any) -> Any:
            if self.on:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    pass
                else:
                    frame = next(f for f in reversed(traceback.extract_stack()) if f.filename != __file__)
                    self.found.append(f"{what} ({Path(frame.filename).name}:{frame.name})")
            return real(*args, **kwargs)

        return watched


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(SearchRuntime, "warm_query", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<html></html>", encoding="utf-8")
    app = server.create_app(
        Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config", web_dist=web)
    )
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        yield c


def _seed(store: Store) -> None:
    save_profile(store.config, Profile(names=("나",), addresses=("me@x.example",)))
    local = Store(store.data_dir)
    try:
        with local.batch() as conn:
            people = [
                # (mid_start, count, name, addr, date_prefix, sig)
                (
                    1,
                    6,
                    "이수연",
                    "suyeon@x.example",
                    "2026-09-0",
                    "이수연 드림\n\n볼트모빌리티㈜ PE팀 팀장",
                ),
                (
                    20,
                    3,
                    "김도윤",
                    "kim@x.example",
                    "2026-08-0",
                    "김도윤 드림\n\n볼트모빌리티㈜ 파워트레인시험팀 책임연구원",
                ),
                (
                    40,
                    1,
                    "박지훈",
                    "park@x.example",
                    "2026-09-1",
                    "박지훈 드림\n\n볼트모빌리티㈜ 품질팀 선임",
                ),
            ]
            for start, count, name, addr, prefix, sig in people:
                for offset in range(count):
                    mid = start + offset
                    day = f"{prefix}{offset + 1}T09:00:00Z"
                    conn.execute(
                        "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,received_at,"
                        "is_restored,created_at) VALUES (?,?,?,?,?,?,0,?)",
                        (mid, f"{name} 메일 {offset + 1}", name, addr, day, day, day),
                    )
                    conn.execute(
                        "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,"
                        "normalizer_version) VALUES (?,'plain',?,?,?)",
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
                    tid = start + offset
                    conn.execute(
                        "INSERT OR IGNORE INTO thread(id,title,first_at,last_at) VALUES (?,?,?,?)",
                        (tid, f"{name} 스레드 {offset + 1}", day, day),
                    )
                    conn.execute(
                        "INSERT INTO thread_member(mail_id,thread_id,link_basis,depth) VALUES (?,?,'new',0)",
                        (mid, tid),
                    )
                    refresh_contacts(conn, mid)
            # 내가 이수연에게 보낸 메일 1통(received 방향 확인)
            conn.execute(
                "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,received_at,"
                "is_restored,created_at) VALUES (99,'회신','나','me@x.example',"
                "'2026-09-20T09:00:00Z','2026-09-20T09:00:00Z',0,'2026-09-20T09:00:00Z')"
            )
            conn.execute(
                "INSERT INTO mail_body(mail_id,body_source,new_body_md,signature_md,"
                "normalizer_version) VALUES (99,'plain','회신 본문','',?)",
                (NORMALIZER_VERSION,),
            )
            conn.execute(
                "INSERT INTO recipient(mail_id,seq,kind,name,address)"
                " VALUES (99,0,'to','이수연','suyeon@x.example')"
            )
            conn.execute(
                "INSERT INTO triage_result(mail_id,state,decided_by,decided_at)"
                " VALUES (99,'indexed','rule','2026-09-20T09:00:00Z')"
            )
            refresh_contacts(conn, 99)
    finally:
        local.close()


def test_people_list_sort_search_and_cursor(client: TestClient) -> None:
    store: Store = client.app.state.store  # type: ignore[union-attr]
    _seed(store)

    # 기본 정렬: direct 많은 순
    r = client.get("/api/people")
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert [i["address"] for i in items] == ["suyeon@x.example", "kim@x.example", "park@x.example"]
    assert items[0]["direct"] == 6
    assert r.json()["next"] is None

    # 이름 순
    r_name = client.get("/api/people", params={"sort": "name"})
    assert r_name.status_code == 200
    assert [i["name"] for i in r_name.json()["items"]] == ["김도윤", "박지훈", "이수연"]

    # 최근 순 (박지훈 09-11 > 이수연 09-06 > 김도윤 08-03)
    r_recent = client.get("/api/people", params={"sort": "recent"})
    assert r_recent.status_code == 200
    assert [i["address"] for i in r_recent.json()["items"]] == [
        "park@x.example",
        "suyeon@x.example",
        "kim@x.example",
    ]

    # 커서 페이지네이션
    p1 = client.get("/api/people", params={"limit": 2}).json()
    assert len(p1["items"]) == 2
    assert p1["next"] is not None
    p2 = client.get("/api/people", params={"limit": 2, "cursor": p1["next"]}).json()
    assert len(p2["items"]) == 1
    assert p2["next"] is None

    # 검색
    r_q = client.get("/api/people", params={"q": "파워트레인시험팀"})
    assert r_q.status_code == 200
    assert [i["address"] for i in r_q.json()["items"]] == ["kim@x.example"]


def test_person_card_mails_and_404(client: TestClient) -> None:
    store: Store = client.app.state.store  # type: ignore[union-attr]
    _seed(store)

    r = client.get("/api/people/suyeon@x.example")
    assert r.status_code == 200, r.text
    card = r.json()
    assert card["summary"]["name"] == "이수연"
    assert card["summary"]["dept"] == "PE팀"
    assert card["thread_count"] == 6
    assert len(card["threads"]) == 6
    assert card["first"] == "2026-09"
    assert card["last"] == "2026-09"

    # 없는 주소는 404
    assert client.get("/api/people/nobody@x.example").status_code == 404

    # 주고받은 메일과 커서
    m1 = client.get("/api/people/suyeon@x.example/mails", params={"limit": 3})
    assert m1.status_code == 200, m1.text
    d1 = m1.json()
    assert len(d1["items"]) == 3
    assert d1["items"][0]["id"] == 99
    assert d1["items"][0]["direction"] == "received"
    assert d1["items"][1]["direction"] == "sent"
    assert d1["next"] is not None

    m2 = client.get("/api/people/suyeon@x.example/mails", params={"limit": 3, "cursor": d1["next"]})
    assert m2.status_code == 200
    assert len(m2.json()["items"]) == 3


def test_people_settings_validation(client: TestClient) -> None:
    r = client.get("/api/settings/people")
    assert r.status_code == 200, r.text
    assert r.json() == {"detail_min_direct": 5, "input_chars": 12000}

    ok = client.put("/api/settings/people", json={"detail_min_direct": 10, "input_chars": 8000})
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"detail_min_direct": 10, "input_chars": 8000}
    assert client.get("/api/settings/people").json() == {"detail_min_direct": 10, "input_chars": 8000}

    # 0·101 거부
    assert (
        client.put("/api/settings/people", json={"detail_min_direct": 0, "input_chars": 12000}).status_code
        == 422
    )
    assert (
        client.put("/api/settings/people", json={"detail_min_direct": 101, "input_chars": 12000}).status_code
        == 422
    )


def test_people_routes_do_not_block_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _LoopReads()
    for name in ("_stamp", "locked"):
        monkeypatch.setattr(ConfigStore, name, reads.watch(getattr(ConfigStore, name), f"설정 파일 {name}"))
    writer = Store.writer.fget
    assert writer is not None
    monkeypatch.setattr(Store, "writer", property(reads.watch(writer, "DB")))
    monkeypatch.setattr(store_db, "connect", reads.watch(store_db.connect, "DB 연결"))
    monkeypatch.setattr(SearchRuntime, "start_warmup", lambda self: None)
    monkeypatch.setattr(SearchRuntime, "warm_query", lambda self: None)
    monkeypatch.setattr(BuildWorker, "start", lambda self: None)

    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<html></html>", encoding="utf-8")
    app = server.create_app(
        Settings(data_dir=tmp_path / "data", config_dir=tmp_path / "config", web_dist=web)
    )
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        _seed(app.state.store)
        reads.on = True
        assert c.get("/api/people").status_code == 200
        assert c.get("/api/people/suyeon@x.example").status_code == 200
        assert c.get("/api/people/suyeon@x.example/mails").status_code == 200
        assert c.get("/api/settings/people").status_code == 200
        assert (
            c.put("/api/settings/people", json={"detail_min_direct": 7, "input_chars": 12000}).status_code
            == 200
        )
        reads.on = False
    assert reads.found == []
