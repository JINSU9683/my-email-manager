"""원본 찾기의 후보(일반화 3단계): 일/월 순서를 바꾼 시각은 제목이 맞을 때만 잇고, 대리 발송 인용은
담당자 이름으로도 찾는다(수집 설계 "원본 찾기")."""

from __future__ import annotations

from datetime import UTC

from mailmgr.features.ingestion.domain.quotes import Segment, parse_header
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION, Normalizer

from ..viewer.test_viewer import env as env
from .test_quote_failures import capture


def _original(
    conn, *, subject: str, sent_at: str, address: str | None = None, name: str | None = None
) -> int:
    mail_id = conn.execute(
        "INSERT INTO mail(subject,sender_name,sender_address,sent_at,created_at) VALUES (?,?,?,?,'now')",
        (subject, name, address, sent_at),
    ).lastrowid
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
        " VALUES (?,'plain','본문',?)",
        (mail_id, NORMALIZER_VERSION),
    )
    return int(mail_id)


def _linked(env: tuple, header_text: str) -> int | None:
    store = env[0]
    conn = store.writer
    parent = conn.execute("SELECT * FROM mail WHERE id=?", (capture(env),)).fetchone()
    normalizer = Normalizer(conn, store.blobs, local_tz=UTC)
    blocks = normalizer._resolve_quotes(parent, [Segment("quote", "다른 글", parse_header(header_text))])
    return blocks[0].quoted_mail_id


HEAD = "From: 가상인 <sender@example.test>\nSent: 5/1/2026 9:30 AM\nTo: reader@example.test"


def _sender_original(env: tuple, sent_at: str) -> int:
    return _original(env[0].writer, subject="견적 요청", sent_at=sent_at, address="sender@example.test")


def test_swapped_day_month_links_with_matching_subject(env: tuple) -> None:
    # 영국식으로 쓴 "5/1/2026"(1월 5일): 미국식 5월 1일에는 메일이 없고 바꾼 후보에만 있다
    original = _sender_original(env, "2026-01-05T09:30:00Z")
    assert _linked(env, HEAD + "\nSubject: RE: 견적 요청") == original


def test_swapped_day_month_without_subject_is_not_linked(env: tuple) -> None:
    # 제목이 없으면 바꾼 후보만으로는 잇지 않는다(독립 근거 없음). 원본 대신 복원 메일이 생긴다
    original = _sender_original(env, "2026-01-05T09:30:00Z")
    assert _linked(env, HEAD) != original


def test_ambiguous_date_matching_both_readings_is_not_linked_by_header(env: tuple) -> None:
    january = _sender_original(env, "2026-01-05T09:30:00Z")
    may = _sender_original(env, "2026-05-01T09:30:00Z")
    assert _linked(env, HEAD + "\nSubject: RE: 견적 요청") not in (january, may)


def test_ambiguous_date_links_first_reading_with_subject(env: tuple) -> None:
    original = _sender_original(env, "2026-05-01T09:30:00Z")
    assert _linked(env, HEAD + "\nSubject: 견적 요청") == original


def test_ambiguous_date_needs_subject_even_for_first_reading(env: tuple) -> None:
    original = _sender_original(env, "2026-05-01T09:30:00Z")
    assert _linked(env, HEAD) != original


def test_unambiguous_date_links_without_subject(env: tuple) -> None:
    # 순서가 정해진 날짜는 기존대로 제목 없이도 잇는다
    original = _sender_original(env, "2026-05-01T09:30:00Z")
    assert _linked(env, HEAD.replace("5/1/2026", "2026-05-01")) == original


def test_on_behalf_of_finds_original_by_representing_name(env: tuple) -> None:
    original = _original(
        env[0].writer, subject="Status meeting", sent_at="2026-10-26T07:00:00Z", name="Doe, Jane"
    )
    head = (
        "From: 가상인 책임연구원 가상팀 On Behalf Of Doe, Jane\n"
        "Sent: Monday, October 26, 2026 7:00 AM\n"
        "To: 독자 연구원 가상팀\nSubject: Status meeting"
    )
    assert _linked(env, head) == original


def test_on_behalf_of_prefers_actual_sender_name(env: tuple) -> None:
    conn = env[0].writer
    by_sender = _original(
        conn, subject="Status meeting", sent_at="2026-10-26T07:00:00Z", name="가상인 책임연구원"
    )
    _original(conn, subject="Status meeting", sent_at="2026-10-26T07:00:00Z", name="Doe, Jane")
    head = (
        "From: 가상인 책임연구원 On Behalf Of Doe, Jane\n"
        "Sent: Monday, October 26, 2026 7:00 AM\n"
        "To: 독자\nSubject: Status meeting"
    )
    assert _linked(env, head) == by_sender
