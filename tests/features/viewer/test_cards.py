"""합성 스레드 카드로 조회와 API 계약을 검증한다."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mailmgr.app.assembly import open_store
from mailmgr.app.config import Settings
from mailmgr.app.security import LocalOnlyMiddleware
from mailmgr.app.server import create_app
from mailmgr.core.store import Store

from .test_mailbox import add_mail


def add_card(
    store: Store,
    thread_id: int,
    *,
    state: str = "open",
    status: str = "done",
    summary: str = "카드 요약",
    members: tuple[int, ...] = (),
    basis: int | None = None,
    truncated: bool = False,
) -> None:
    store.writer.execute(
        "INSERT INTO thread_card(thread_id,status,method,summary,state,state_mail_id,state_quote,"
        "input_hash,mail_count,truncated,model,created_at) VALUES (?,?,?,?,?,?,?,'hash',?,?,?,?)",
        (
            thread_id,
            status,
            "llm",
            summary,
            state,
            basis,
            "상태 근거" if basis else "",
            len(members),
            truncated,
            "fake",
            "2026-11-10T11:00:00Z",
        ),
    )
    store.writer.executemany(
        "INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash)"
        " VALUES (?, ?, ?, 'request', 'hash')",
        [(thread_id, mid, f"메일 {mid} 한 줄") for mid in members],
    )


def add_item(
    store: Store, thread_id: int, seq: int, mid: int, *, kind: str = "action", quote: str = "근거 문장"
) -> None:
    store.writer.execute(
        "INSERT INTO thread_card_item(thread_id,seq,kind,text,owner,due,mail_id,quote,item_state)"
        " VALUES (?,?,?,?,'담당자','다음 주',?,?,?)",
        (thread_id, seq, kind, f"항목 {seq}", mid, quote, "done" if kind == "action" else ""),
    )


@pytest.fixture
def cards(tmp_path: Path) -> Iterator[tuple[Store, TestClient]]:
    from mailmgr.app.cards import card_services
    from mailmgr.app.viewer_api import cards_router

    store = open_store(tmp_path)
    app = FastAPI()
    app.include_router(cards_router(lambda: store, card_services))
    app.add_middleware(
        LocalOnlyMiddleware,
        allowed_hosts=frozenset({"testserver"}),
        allowed_origins=frozenset({"http://testserver"}),
    )
    try:
        with TestClient(app) as client:
            yield store, client
    finally:
        store.close()


def card_page(client: TestClient, params: object = None) -> dict:
    response = client.get("/api/cards", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_detail_is_only_in_card_detail_response(cards: tuple[Store, TestClient]) -> None:
    store, client = cards
    for tid in (1, 2):
        add_mail(store, tid, thread=tid)
        add_card(store, tid, summary="목록 요약")
    detail = "합성 시험의 배경과 진행 경과"
    store.writer.execute("UPDATE thread_card SET detail=? WHERE thread_id=1", (detail,))

    response = client.get("/api/cards/1")
    assert response.status_code == 200
    assert response.json()["summary"] == "목록 요약"
    assert response.json()["detail"] == detail
    assert client.get("/api/cards/2").json()["detail"] == ""
    assert all("detail" not in row for row in card_page(client)["items"])
    assert card_page(client, {"q": detail})["items"] == []


def test_cards_router_is_mounted_in_local_server() -> None:
    settings = Settings()
    # 수명주기를 시작하지 않고 실제 서버의 등록 경로와 입력 검사를 확인한다.
    client = TestClient(create_app(settings), base_url=f"http://127.0.0.1:{settings.port}")
    assert client.get("/api/cards", params={"state": "bad"}).status_code == 400


def test_targets_hide_excluded_and_purged_content_and_count_new_mail(cards: tuple) -> None:
    store, client = cards
    add_mail(store, 1, thread=1)
    add_mail(store, 2, thread=1, state="excluded", date="2026-11-20T12:00:00Z")
    add_mail(store, 3, thread=1, body=None, date="2026-11-21T12:00:00Z")
    add_mail(store, 4, thread=1, state="record_only", date="2026-11-09T12:00:00Z")
    add_mail(store, 5, thread=2, state="excluded")
    add_mail(store, 6, thread=3)
    add_mail(store, 7, thread=1, date="2026-11-11T12:00:00Z")
    conn = store.writer
    conn.execute("UPDATE mail SET received_at='2026-11-12T12:00:00Z' WHERE id=4")
    conn.execute("UPDATE mail SET received_at=NULL WHERE id=7")
    conn.execute(
        "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (1,0,'to',?,?)",
        ("받는 사람", "recipient@example.test"),
    )
    # 99번은 현재 메일 행 없이 카드에만 남은 구성원을 나타낸다.
    add_card(store, 1, members=(1, 2, 3, 4, 99), basis=2, truncated=True)
    add_card(store, 2, members=(5,))
    add_item(store, 1, 3, 1)
    add_item(store, 1, 1, 4, kind="decision")
    add_item(store, 1, 2, 2, kind="decision")
    add_item(store, 1, 4, 99, kind="result")
    add_item(store, 1, 5, 3, kind="change")

    assert card_page(client)["items"] == [
        {
            "thread_id": 1,
            "subject": "대화 1",
            "last_at": "2026-11-12T12:00:00Z",
            "mail_count": 3,
            "status": "done",
            "state": "open",
            "summary": "카드 요약",
            "counts": {"decision": 1, "change": 0, "result": 0, "action": 1},
            "favorite": False,
        }
    ]
    response = client.get("/api/cards/1")
    assert response.status_code == 200
    detail = response.json()
    assert detail == {
        **card_page(client)["items"][0],
        "detail": "",
        "participants": [
            {"name": "사람 4", "address": "a@example.test"},
            {"name": "받는 사람", "address": "recipient@example.test"},
        ],
        "first_at": "2026-11-09T12:00:00Z",
        "method": "llm",
        "model": "fake",
        "created_at": "2026-11-10T11:00:00Z",
        "truncated": True,
        "new_mails": 1,
        "state_mail_id": None,
        "state_quote": "",
        "mails": [
            {
                "mail_id": 4,
                "sent_at": "2026-11-09T12:00:00Z",
                "sender": "사람 4",
                "role": "request",
                "line": "메일 4 한 줄",
                "after_card": False,
            },
            {
                "mail_id": 1,
                "sent_at": "2026-11-10T09:00:00Z",
                "sender": "사람 1",
                "role": "request",
                "line": "메일 1 한 줄",
                "after_card": False,
            },
            {
                "mail_id": 7,
                "sent_at": "2026-11-11T12:00:00Z",
                "sender": "사람 7",
                "role": None,
                "line": "",
                "after_card": True,
            },
        ],
        "items": [
            {
                "kind": "decision",
                "text": "항목 1",
                "owner": "담당자",
                "due": "다음 주",
                "item_state": "",
                "mail_id": 4,
                "quote": "근거 문장",
            },
            {
                "kind": "action",
                "text": "항목 3",
                "owner": "담당자",
                "due": "다음 주",
                "item_state": "done",
                "mail_id": 1,
                "quote": "근거 문장",
            },
        ],
        "format": 1,
        "issues": [],
        "reflected": 1,
        "total": 2,
    }
    conn.execute("UPDATE thread_card SET state_mail_id=99 WHERE thread_id=1")
    assert client.get("/api/cards/1").json()["state_quote"] == ""
    conn.execute("UPDATE thread_card SET state_mail_id=1 WHERE thread_id=1")
    detail = client.get("/api/cards/1").json()
    assert (detail["state_mail_id"], detail["state_quote"]) == (1, "상태 근거")
    for thread_id in (2, 3, 999, 2**63):
        assert client.get(f"/api/cards/{thread_id}").status_code == 404


def test_combined_literal_filters_and_failed_status(cards: tuple) -> None:
    store, client = cards
    for mid in range(1, 5):
        add_mail(store, mid, thread=mid)
    add_card(store, 1, summary="Plan 100%")
    add_card(store, 2, state="resolved", summary="Plan only")
    add_card(store, 3, state="unknown", status="failed", summary="")
    add_card(store, 4, state="unknown", summary="Plan")
    store.writer.execute("UPDATE thread_card SET failed_hash='stale' WHERE thread_id=4")
    assert [
        row["thread_id"] for row in card_page(client, {"q": "pLAN", "state": ["open", "resolved"]})["items"]
    ] == [2, 1]
    assert [row["thread_id"] for row in card_page(client, {"q": "%"})["items"]] == [1]
    failed = card_page(client, {"q": "대화", "state": ["open", "unknown"], "failed": "1"})["items"]
    assert [(row["thread_id"], row["status"], row["state"]) for row in failed] == [(3, "failed", "unknown")]
    assert client.get("/api/cards/3").json()["status"] == "failed"
    assert card_page(client, {"q": "' OR 1=1 --"}) == {"items": [], "next_cursor": None, "has_cards": True}


def test_pages_use_thread_id_as_tie_breaker(cards: tuple) -> None:
    store, client = cards
    for mid in range(1, 107):
        add_mail(store, mid, thread=mid)
        add_card(store, mid)
    first = card_page(client)
    add_mail(store, 107, thread=107, date="2026-11-11T12:00:00Z")
    add_card(store, 107)
    second = card_page(client, {"cursor": first["next_cursor"]})
    last = card_page(client, {"cursor": second["next_cursor"]})
    assert [len(p["items"]) for p in (first, second, last)] == [50, 50, 6]
    assert [r["thread_id"] for p in (first, second, last) for r in p["items"]] == list(range(106, 0, -1))
    assert last["next_cursor"] is None


def test_timeline_paging_keeps_old_favorites_at_their_mail_dates(cards: tuple[Store, TestClient]) -> None:
    store, client = cards
    for tid in range(1, 55):
        add_mail(store, tid, thread=tid, date=f"2026-11-11T12:{tid // 2:02d}:00Z")
        add_card(store, tid, state="open" if tid % 2 else "resolved")
    for tid in (1, 20, 51):
        assert client.put(f"/api/cards/{tid}/favorite", json={"favorite": True}).status_code == 200

    first = card_page(client, {"sort": "timeline"})
    second = card_page(client, {"sort": "timeline", "cursor": first["next_cursor"]})
    rows = [*first["items"], *second["items"]]
    assert len(first["items"]) == 50
    assert [row["thread_id"] for row in rows] == list(range(54, 0, -1))
    assert [row["thread_id"] for row in rows if row["favorite"]] == [51, 20, 1]
    assert second["next_cursor"] is None


def test_favorites_and_open_sort_apply_before_paging(cards: tuple[Store, TestClient]) -> None:
    store, client = cards
    for tid in range(1, 55):
        add_mail(store, tid, thread=tid, date=f"2026-11-11T12:{tid:02d}:00Z")
        add_card(store, tid, state="open" if tid % 2 else "resolved")

    for _ in range(2):
        response = client.put("/api/cards/2/favorite", json={"favorite": True})
        assert response.status_code == 200
        assert response.json() == {"favorite": True}
    default = card_page(client)["items"]
    assert [row["thread_id"] for row in default[:3]] == [2, 54, 53]
    assert default[0]["favorite"] is True

    first = card_page(client, {"sort": "open"})
    second = card_page(client, {"sort": "open", "cursor": first["next_cursor"]})
    ids = [row["thread_id"] for page in (first, second) for row in page["items"]]
    assert ids == [2, *range(53, 0, -2), *range(54, 2, -2)]
    assert all(not row["favorite"] for row in card_page(client, {"state": "open"})["items"])

    store.writer.execute("DELETE FROM thread_card WHERE thread_id=2")
    add_card(store, 2, state="resolved")
    assert client.get("/api/cards/2").json()["favorite"] is True

    assert client.put("/api/cards/2/favorite", json={"favorite": False}).json() == {"favorite": False}
    assert card_page(client)["items"][0]["thread_id"] == 54
    assert client.put("/api/cards/99/favorite", json={"favorite": True}).status_code == 404
    assert client.put("/api/cards/2/favorite", json={"favorite": "false"}).status_code == 422
    assert (
        client.put(
            "/api/cards/2/favorite", json={"favorite": True}, headers={"Origin": "https://remote.test"}
        ).status_code
        == 403
    )


@pytest.mark.parametrize(
    "params",
    [
        {"cursor": "bad"},
        {"cursor": ""},
        {"cursor": "WzEsICIiLCA5MjIzMzcyMDM2ODU0Nzc1ODA4XQ"},  # [1, "", 2**63]
        {"state": ["open", "bad"]},
        {"sort": "bad"},
    ],
)
def test_invalid_card_query_is_bad_request(cards: tuple, params: dict) -> None:
    _, client = cards
    assert client.get("/api/cards", params=params).status_code == 400


def test_cards_are_empty_without_card_tables(cards: tuple) -> None:
    store, client = cards
    add_mail(store, 1, thread=1)
    for table in ("thread_card_item", "thread_card_mail", "thread_card"):
        store.writer.execute(f"DROP TABLE {table}")
    assert card_page(client) == {"items": [], "next_cursor": None, "has_cards": False}
    assert client.get("/api/cards/1").status_code == 404


@pytest.mark.parametrize("path", ["/api/cards", "/api/cards/1"])
def test_cards_require_local_host_and_origin(cards: tuple, path: str) -> None:
    _, client = cards
    assert client.get(path, headers={"Origin": "https://remote.test"}).status_code == 403
    assert client.get(path, headers={"Host": "remote.test"}).status_code == 400


def _seed_issue_card_for_viewer(store: Store, thread_id: int = 1) -> tuple[str, str]:
    body1 = "문장1입니다. 문장2입니다. 교육장 대관 견적을 비교해 팀에 공유했습니다. 문장4입니다. 문장5입니다."
    body2 = "교육장 대관 승인 회신을 기다리고 있습니다. 숨겨진 메일 근거입니다."
    add_mail(store, 1, thread=thread_id, body=body1, date="2026-11-10T09:00:00Z")
    add_mail(store, 2, thread=thread_id, body=body2, date="2026-11-11T09:00:00Z", state="excluded")
    add_mail(
        store, 3, thread=thread_id, body="아직 반영되지 않은 새 메일입니다.", date="2026-11-12T09:00:00Z"
    )
    conn = store.writer
    conn.execute(
        "INSERT INTO thread_card(thread_id,status,method,summary,state,input_hash,format,mail_count,"
        "truncated,model,created_at) VALUES (?,'done','llm','이슈 카드 요약입니다.','open','h2',2,1,0,"
        "'fake','2026-11-10T11:00:00Z')",
        (thread_id,),
    )
    conn.execute(
        "INSERT INTO thread_card_mail(thread_id,mail_id,line,role,body_hash,file_hash)"
        " VALUES (?,1,'대관 견적 공유','report','bh1','fh1')",
        (thread_id,),
    )
    quote1 = "교육장 대관 견적을 비교해 팀에 공유했습니다."
    quote2 = "숨겨진 메일 근거입니다."
    conn.execute(
        "INSERT INTO thread_card_issue(thread_id,no,title,status,judgment,mail_id,quote,opened_mail_id,"
        "updated_at) VALUES (?,1,'교육장 대관 업체 선정','open','재무팀 승인을 기다린다.',1,?,1,"
        "'2026-11-10T09:00:00Z')",
        (thread_id, quote1),
    )
    conn.execute(
        "INSERT INTO thread_card_issue(thread_id,no,title,status,judgment,mail_id,quote,opened_mail_id,"
        "updated_at) VALUES (?,2,'참석자 명단 취합','resolved','명단 취합이 끝났다.',1,?,1,"
        "'2026-11-10T09:00:00Z')",
        (thread_id, quote1),
    )
    conn.execute(
        "INSERT INTO thread_card_issue_history(thread_id,issue_no,seq,status,reason,mail_id,quote,at)"
        " VALUES (?,1,1,'open','견적 비교가 시작되었다.',1,?,'2026-11-10T09:00:00Z')",
        (thread_id, quote1),
    )
    conn.execute(
        "INSERT INTO thread_card_issue_item(thread_id,issue_no,item_no,kind,text,mail_id,quote,"
        "owner,due,direction,item_state) VALUES (?,1,1,'action','재무팀이 견적을 승인한다.',1,?,'재무팀',"
        "'11월 15일','waiting','open')",
        (thread_id, quote1),
    )
    conn.execute(
        "INSERT INTO thread_card_issue_item(thread_id,issue_no,item_no,kind,text,mail_id,quote)"
        " VALUES (?,1,2,'fact','제외 메일의 숨겨진 사실이다.',2,?)",
        (thread_id, quote2),
    )
    conn.execute("INSERT INTO thread_card_issue_link(thread_id,a,b) VALUES (?,1,2)", (thread_id,))
    return quote1, quote2


def test_detail_returns_issues_without_quotes(cards: tuple) -> None:
    store, client = cards
    _seed_issue_card_for_viewer(store)
    res = client.get("/api/cards/1")
    assert res.status_code == 200
    body = res.json()
    assert body["format"] == 2
    assert (body["reflected"], body["total"]) == (1, 2)
    assert len(body["issues"]) == 2
    issue1 = body["issues"][0]
    assert issue1["no"] == "I1"
    assert "quote" not in issue1
    assert len(issue1["items"]) == 1  # 제외 메일(2번) 근거 항목은 빠진다.
    assert issue1["items"][0]["no"] == "I1-1"
    assert "quote" not in issue1["items"][0]
    assert "quote" not in issue1["history"][0]
    assert issue1["links"] == ["I2"]


def test_evidence_returns_context(cards: tuple) -> None:
    store, client = cards
    quote1, _ = _seed_issue_card_for_viewer(store)
    res = client.get("/api/cards/1/evidence/I1-1")
    assert res.status_code == 200
    data = res.json()
    assert data["mail_id"] == 1
    assert data["quote"] == quote1
    assert "문장1입니다." in data["before"] and "문장2입니다." in data["before"]
    assert "문장4입니다." in data["after"] and "문장5입니다." in data["after"]
    assert client.get("/api/cards/1/evidence/I1").status_code == 200
    assert client.get("/api/cards/1/evidence/I1h1").status_code == 200


def test_evidence_404_for_hidden_mail_and_bad_ref(cards: tuple, caplog: pytest.LogCaptureFixture) -> None:
    store, client = cards
    quote1, quote2 = _seed_issue_card_for_viewer(store)
    with caplog.at_level("DEBUG"):
        assert client.get("/api/cards/1/evidence/I1-2").status_code == 404
        assert client.get("/api/cards/1/evidence/x").status_code in (400, 404)
        assert client.get("/api/cards/1/evidence/I1-1").status_code == 200
    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert quote1 not in logs and quote2 not in logs


def test_old_format_card_detail_unchanged(cards: tuple) -> None:
    store, client = cards
    add_mail(store, 1, thread=1)
    add_card(store, 1, members=(1,), summary="옛 형식 카드")
    add_item(store, 1, 1, 1)
    res = client.get("/api/cards/1")
    assert res.status_code == 200
    data = res.json()
    assert data["format"] == 1
    assert data["issues"] == []
    assert len(data["items"]) == 1
