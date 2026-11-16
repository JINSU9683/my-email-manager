"""미회신 후보의 비모델 조건과 순수한 호명 판정."""

from datetime import UTC, datetime, timedelta

import pytest

from mailmgr.app.qa_read import QaReader
from mailmgr.core.store import Store
from mailmgr.features.qa.domain.unreplied import addressed

from .conftest import add_mail


@pytest.mark.parametrize(
    "body,to,names,expected",
    [
        ("확인해 주세요", ("me@x",), (), True),
        ("확인해 주세요", ("me@x", "a@x", "b@x"), (), True),
        ("확인해 주세요", ("me@x", "a@x", "b@x", "c@x"), (), False),
        ("HONG님 확인해 주세요", ("a@x", "b@x", "c@x", "d@x"), ("Hong",), True),
        ("확인해 주세요", ("a@x",), (), False),
        ("확인해 주세요", (), ("",), False),
    ],
)
def test_addressed_rule_pure(body: str, to: tuple[str, ...], names: tuple[str, ...], expected: bool) -> None:
    assert addressed(body, to, ("me@x",), names) is expected


def test_unreplied_candidates_conditions(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, thread=1)
    add_mail(conn, 2, sender="me@x", thread=2)
    add_mail(conn, 3, sender="noreply@x", state="record_only")
    add_mail(conn, 4, to=("me@x", "a@x", "b@x", "c@x"))
    add_mail(conn, 5, thread=5)
    add_mail(conn, 6, thread=5, sender="me@x", date=(datetime.now(UTC) + timedelta(seconds=1)).isoformat())
    add_mail(conn, 7, date=(datetime.now(UTC) - timedelta(days=31)).isoformat())
    add_mail(conn, 8, restored=True)
    add_mail(conn, 9, to=("me@x", "a@x", "b@x", "c@x"), body="홍길동님 확인해 주세요")
    add_mail(conn, 10, state="record_only")
    add_mail(conn, 11)
    conn.execute("INSERT INTO mail_marker VALUES (11,'auto-submitted')")
    add_mail(conn, 12, to=("someone@x",))
    add_mail(conn, 13, to=(), cc=("me@x",), body="Hong님 " + "확인" * 1000)
    port = QaReader(conn, qa_store.data_dir, qa_store.config)
    candidates = port.unreplied_candidates()
    assert {c.row.mail_id for c in candidates} == {1, 9, 13}
    assert all(len(c.body) <= 1500 for c in candidates)
    assert len(port.unreplied_candidates(limit=1)) == 1


def test_reply_before_incoming_is_not_a_reply_and_latest_order(qa_store: Store) -> None:
    conn = qa_store.writer
    now = datetime.now(UTC)
    add_mail(conn, 1, thread=1, sender="me@x", date=(now - timedelta(days=2)).isoformat())
    add_mail(conn, 2, thread=1, date=(now - timedelta(days=1)).isoformat())
    add_mail(conn, 3, thread=2, date=now.isoformat())
    port = QaReader(conn, qa_store.data_dir, qa_store.config)
    assert [c.row.mail_id for c in port.unreplied_candidates()] == [3, 2]
