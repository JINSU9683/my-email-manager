"""정형 조회와 원문 읽기의 대상·필터·파일 경계."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, time
from os import utime
from pathlib import Path

import pytest

from mailmgr.app.qa_read import QaReader
from mailmgr.core.config.profile import Profile, save_profile
from mailmgr.core.store import Store
from mailmgr.features.ingestion.contacts import refresh_contacts
from mailmgr.features.qa.ports import (
    AttachmentMatches,
    ContactRecord,
    Identity,
    MailDetails,
    MailGroup,
    MailQuery,
    QaReadPort,
)

from .conftest import add_file, add_mail


def reader(store: Store) -> QaReader:
    return QaReader(store.writer, store.data_dir, store.config)


def test_okf_read_refuses_ai_documents(qa_store: Store) -> None:
    root = qa_store.data_dir / "okf"
    (root / "ai/threads").mkdir(parents=True)
    (root / "ai/threads/t-000001.md").write_text("합성 카드 안내", encoding="utf-8")
    (root / "ai/index.md").write_text("목록", encoding="utf-8")
    port = reader(qa_store)
    assert port.okf_read("ai/threads/t-000001.md") is None
    assert port.okf_read("ai\\threads\\t-000001.md") is None
    assert port.okf_read("ai/threads/index.md") is None
    assert port.okf_read("ai/index.md") is None


def _write_okf(store: Store, path: str, frontmatter: str) -> Path:
    file = store.data_dir / "okf" / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"---\n{frontmatter}\n---\n합성 문서", encoding="utf-8")
    return file


def test_okf_names_reuses_headers_between_requests(qa_store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    add_mail(qa_store.writer, 1)
    path = "mails/2026-11/m-000001.md"
    header = "type: Mail\ntitle: 초안\nmail_id: 1"
    file = _write_okf(qa_store, path, header)
    read_calls: list[Path] = []
    original_open = Path.open

    def track_open(target, mode="r", *args, **kwargs):
        if target == file and mode == "r":
            read_calls.append(target)
        return original_open(target, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track_open)
    with closing(qa_store.reader()) as conn:
        first = QaReader(conn, qa_store.data_dir, qa_store.config).okf_names()
    with closing(qa_store.reader()) as conn:
        second = QaReader(conn, qa_store.data_dir, qa_store.config).okf_names()

    assert len(first) == 1 and first[0].title == "초안"
    assert first == second and read_calls == [file]

    # 수정 시각이 같아도 파일 크기가 바뀌면 새 머리를 읽는다.
    mtime = file.stat().st_mtime_ns
    _write_okf(qa_store, path, header.replace("초안", "고친 초안"))
    utime(file, ns=(mtime, mtime))
    with closing(qa_store.reader()) as conn:
        updated = QaReader(conn, qa_store.data_dir, qa_store.config).okf_names()
    assert updated[0].title == "고친 초안" and read_calls == [file, file]


def test_okf_names_refresh_metadata_and_recheck_visibility(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, date="2026-11-10T00:00:00Z", thread=1)
    add_mail(conn, 2, state="excluded", date="2026-11-12T00:00:00Z", thread=1)
    mail = "mails/2026-11/m-000001.md"
    header = (
        'type: Mail\ntitle: "[요청] 도면"\nmail_id: 1\nsent_at: "2026-11-10T00:00:00Z"\n'
        "thread: ../../threads/t-000001.md"
    )
    stored = _write_okf(qa_store, mail, header)
    attachment = "mails/2026-11/m-000001.a1.md"
    _write_okf(qa_store, attachment, "type: AttachmentText\ntitle: 도면.pdf\nmail: m-000001.md")
    thread = "threads/t-000001.md"
    _write_okf(qa_store, thread, "type: Thread\ntitle: 도면 논의\nthread_id: 1")
    _write_okf(qa_store, "mails/2026-11/m-000002.md", "type: Mail\ntitle: 제외\nmail_id: 2")
    _write_okf(
        qa_store,
        "mails/2026-11/m-000002.a1.md",
        "type: AttachmentText\ntitle: 제외 첨부\nmail: m-000002.md",
    )
    _write_okf(qa_store, "ai/threads/t-000001.md", "type: Thread\ntitle: 카드\nthread_id: 1")
    _write_okf(qa_store, "files/excluded.md", "type: Mail\ntitle: 원본 파일\nmail_id: 1")
    port = reader(qa_store)
    names = {d.path: d for d in port.okf_names()}
    assert set(names) == {mail, attachment, thread}
    assert (names[mail].title, names[mail].thread_path) == ("[요청] 도면", thread)
    assert (names[attachment].mail_id, names[attachment].date) == (1, "2026-11-10T00:00:00Z")
    assert names[thread].date == "2026-11-10T00:00:00Z"
    assert names[thread].mail_id == 1
    assert port.okf_read("mails/2026-11/m-000002.a1.md") is None

    mtime = stored.stat().st_mtime_ns
    _write_okf(qa_store, mail, header.replace("도면", "일정"))
    utime(stored, ns=(mtime, mtime + 2_000_000_000))
    assert next(d for d in reader(qa_store).okf_names() if d.path == mail).title == "[요청] 일정"
    conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=1")
    assert not reader(qa_store).okf_names()
    assert port.okf_read(thread) is None


def test_dci_resolves_attachment_document_and_filters_grep_targets(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, sender="alpha@x", date="2026-11-10T00:00:00Z")
    add_mail(conn, 2, sender="beta@x", date="2026-11-12T00:00:00Z")
    conn.execute(
        "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,is_inline,method)"
        " VALUES (1,1,'본문.png',?,1,'file')",
        ("b" * 64,),
    )
    add_file(conn, 1)
    conn.execute("UPDATE attachment SET ordinal=2 WHERE mail_id=1 AND filename='문서.pdf'")
    mail = "mails/2026-11/m-000001.md"
    attachment = "mails/2026-11/m-000001.a1.md"
    _write_okf(qa_store, mail, "type: Mail\ntitle: 자료\nmail_id: 1")
    _write_okf(qa_store, attachment, "type: AttachmentText\ntitle: 문서.pdf\nmail: m-000001.md")
    port = reader(qa_store)
    assert port.okf_source(mail) == (1, None)
    assert port.okf_source(attachment) == (1, "a" * 64)
    assert port.okf_source(mail.replace("2026-11", "2026-10")) == (1, None)
    assert port.okf_source(attachment.replace("2026-11", "2026-10")) == (1, "a" * 64)
    assert port.okf_source("mails/2026-01/m-000002.md") == (2, None)
    assert port.okf_source("mails/2026-11/m-000001.a2.md") is None
    query = MailQuery(sender="alpha", date_to="2026-11-11")
    targets = list(port.grep_targets(query, [1, 2], okf_path_matches=lambda _: True))
    assert [(t.part, t.okf_path) for t in targets] == [
        ("mail_body", mail),
        ("file_name", attachment),
        ("attachment_text", attachment),
    ]
    conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=1")
    assert port.okf_source(mail.replace("2026-11", "2026-10")) is None
    assert port.okf_source(attachment.replace("2026-11", "2026-10")) is None
    assert port.okf_source("mails/../mails/2026-11/m-000002.md") is None


def test_dci_thread_grep_preserves_visibility_and_mail_filters(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, thread=1, sender="alpha@x")
    add_mail(conn, 2, thread=1, sender="beta@x")
    add_mail(conn, 3, thread=2, sender="alpha@x")
    add_mail(conn, 4, thread=1, sender="alpha@x", state="excluded")
    port = reader(qa_store)
    targets = port.grep_targets(
        MailQuery(sender="alpha"), [1, 2, 3, 4], thread_id=1, okf_path_matches=lambda _: True
    )
    assert [target.row.mail_id for target in targets] == [1]


def test_dci_narrows_paths_before_reading_db_text(qa_store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, date="2026-10-01T00:00:00Z")
    add_mail(conn, 2, date="2026-11-01T00:00:00Z")
    port = reader(qa_store)
    read = port.mail_text
    called = []

    def mail_text(mid: int):
        called.append(mid)
        return read(mid)

    monkeypatch.setattr(port, "mail_text", mail_text)
    targets = list(port.grep_targets(MailQuery(), okf_path_matches=lambda p: p.startswith("mails/2026-10/")))
    assert called == [1] and [t.row.mail_id for t in targets] == [1]


@pytest.mark.parametrize(
    "query,expected",
    [
        (MailQuery(), {1, 2, 3}),
        (MailQuery(date_from="2026-11-10", date_to="2026-11-10"), {1, 3}),
        (MailQuery(sender="ALICE"), {1}),
        (MailQuery(recipient="partner"), {2}),
        # 받는 사람(To)과 참조를 본다. 보낸 사람(alice)은 맞지 않는다.
        (MailQuery(recipient="alice"), set()),
        (MailQuery(recipient="ME@X"), {1, 2, 3}),
        (MailQuery(cc="partner"), set()),
        (MailQuery(cc="ME@X"), {2}),
        (MailQuery(folders=("2",)), {2}),
        (MailQuery(has_attachment=True), {1}),
        (MailQuery(has_attachment=False), {2, 3}),
        (MailQuery(state="record_only"), {3}),
        (MailQuery(recipient="me"), {1, 2, 3}),
        (MailQuery(to="me"), {1, 3}),
        (MailQuery(to="!me"), {2}),
        (MailQuery(to="partner"), {2}),
        (MailQuery(cc="me"), {2}),
    ],
)
def test_count_and_list_agree_for_each_filter(qa_store: Store, query: MailQuery, expected: set[int]) -> None:
    conn = qa_store.writer
    # 현지 날짜의 정오를 UTC로 저장한다.
    stamp = datetime.combine(datetime(2026, 11, 10).date(), time(12)).astimezone(UTC).isoformat()
    add_mail(conn, 1, sender="alice@x", date=stamp)
    add_mail(conn, 2, to=("partner@x",), cc=("me@x",), date="2026-10-01T00:00:00Z")
    add_mail(conn, 3, state="record_only", date=stamp)
    add_mail(conn, 4, state="excluded")
    conn.execute("INSERT INTO source(id,kind) VALUES (1,'outlook')")
    conn.execute("INSERT INTO folder(id,source_id,path,folder_key) VALUES (2,1,'받은 편지함','in')")
    conn.execute(
        "INSERT INTO mail_copy(mail_id,source_id,folder_id,copy_key,match_basis,first_seen_at,last_seen_at)"
        " VALUES (2,1,2,'c','new','now','now')"
    )
    add_file(conn, 1)
    port: QaReadPort = reader(qa_store)
    rows = port.list_mails(query)
    assert {r.mail_id for r in rows} == expected
    assert port.count_mails(query) == len(rows)


@pytest.mark.parametrize(
    "query,expected",
    [
        (MailQuery(sender="me"), {1}),
        # recipient=me는 받은 메일 전부(내가 보내지 않은 메일), recipient=!me는 내가 보낸 메일이다.
        (MailQuery(recipient="ME"), {2, 3, 4, 5}),
        (MailQuery(recipient="!me"), {1}),
        (MailQuery(domains=("y.com",)), {1, 2}),
        (MailQuery(domains=("y.com",), sender="me"), {1}),
        (MailQuery(domains=("y.com",), recipient="me"), {2}),
        (MailQuery(domains=("Z.COM", "w.com")), {3, 4, 5}),
        (MailQuery(domains=("dl.x",), recipient="me"), set()),
        # to는 받는 사람(To) 칸만 본다. me는 내 주소, !는 그 사람이 To에 있는 메일을 뺀다.
        (MailQuery(to="me"), {2, 4}),
        (MailQuery(to="!me"), {1, 3, 5}),
        (MailQuery(to="@dl.x"), {3, 5}),
        (MailQuery(to="!@dl.x", recipient="me"), {2, 4}),
        (MailQuery(cc="me"), {3}),
        # 참조로만 받음, 나를 직접 넣지 않은 받은 메일(배포 목록)
        (MailQuery(cc="me", to="!me"), {3}),
        (MailQuery(recipient="me", to="!me", cc="!me"), {5}),
        # 다른 사람은 받는 사람·참조 어디든 맞고, 제외는 "어디에도 그런 사람이 없음"이다.
        (MailQuery(recipient="other"), {4}),
        (MailQuery(recipient="!other"), {1, 2, 3, 5}),
        (MailQuery(recipient="!@dl.x"), {1, 2, 4}),
        (MailQuery(sender="!carol"), {1, 2, 5}),
        (MailQuery(sender="me", recipient="partner"), {1}),
    ],
)
def test_people_me_and_domain_filters(qa_store: Store, query: MailQuery, expected: set[int]) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, sender="me@x", to=("partner@y.com",))
    add_mail(conn, 2, sender="bob@y.com", to=("me@x",))
    add_mail(conn, 3, sender="carol@z.com", to=("all@dl.x",), cc=("me@x",))
    add_mail(conn, 4, sender="carol@z.com", to=("me@x",), cc=("other@x",))
    add_mail(conn, 5, sender="dave@z.com", to=("all@dl.x",))
    port = reader(qa_store)
    assert {r.mail_id for r in port.list_mails(query)} == expected
    assert port.count_mails(query) == len(expected)
    # 메일함 화면에 없는 조건은 링크를 만들지 않는다.
    link = port.mailbox_filter(query)
    if query == MailQuery(to="me"):
        assert link == {"recipient": "to_me"}
    elif query == MailQuery(cc="me"):
        assert link == {"recipient": "cc_me"}
    else:
        assert link is None


def test_subject_words_and_mail_ids_filters(qa_store: Store) -> None:
    conn = qa_store.writer
    for mid, subject in ((1, "FW: 납품 일정"), (2, "반송: 회의 안내"), (3, "주간 보고"), (4, "fw: 숨김")):
        add_mail(conn, mid, state="excluded" if mid == 4 else "indexed")
        conn.execute("UPDATE mail SET subject=? WHERE id=?", (subject, mid))
    port = reader(qa_store)
    for query, expected in (
        (MailQuery(subject=("fw", "반송")), {1, 2}),
        (MailQuery(subject=("주간",), mail_ids=(1, 3)), {3}),
        (MailQuery(mail_ids=(1, 3, 4)), {1, 3}),
    ):
        assert {r.mail_id for r in port.list_mails(query)} == expected
        assert port.count_mails(query) == len(expected)
        # 메일함 화면에 없는 조건은 링크를 만들지 않는다.
        assert port.mailbox_filter(query) is None


def test_mail_details_show_recipients_and_attachments_except_inline_images(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, to=("a@x", "b@y"), cc=("me@x",))
    add_mail(conn, 2, state="excluded")
    attach = (
        "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method,is_inline)"
        " VALUES (?,?,?,?,'file',?)"
    )
    conn.execute(attach, (1, 0, "일정.xlsx", "a" * 64, 0))
    conn.execute(attach, (1, 1, "image001.png", "b" * 64, 1))
    conn.execute(attach, (2, 0, "숨김.pdf", "c" * 64, 0))
    details = reader(qa_store).mail_details([1, 2, 3])
    assert details == {
        1: MailDetails(
            to=(("받는 사람 0", "a@x"), ("받는 사람 1", "b@y")),
            cc=(("받는 사람 2", "me@x"),),
            attachments=("일정.xlsx",),
        )
    }


def test_group_mails_counts_by_sender_domain_and_local_date(qa_store: Store) -> None:
    conn = qa_store.writer
    noon = datetime.combine(datetime(2026, 11, 10).date(), time(12)).astimezone(UTC).isoformat()
    later = datetime.combine(datetime(2026, 11, 11).date(), time(12)).astimezone(UTC).isoformat()
    add_mail(conn, 1, sender="Kim@A.example", date=noon)
    add_mail(conn, 2, sender="kim@a.example", date=noon)
    add_mail(conn, 3, sender="lee@b.example", date=later)
    add_mail(conn, 4, sender="lee@b.example", date=later, state="excluded")
    conn.execute("UPDATE mail SET sender_name='김철수' WHERE id IN (1,2)")
    port = reader(qa_store)
    assert port.group_mails(MailQuery(), "sender") == [
        MailGroup("kim@a.example", 2, "김철수"),
        MailGroup("lee@b.example", 1, "보낸 사람"),
    ]
    assert port.group_mails(MailQuery(), "sender_domain") == [
        MailGroup("a.example", 2),
        MailGroup("b.example", 1),
    ]
    assert port.group_mails(MailQuery(date_from="2026-11-11"), "date") == [MailGroup("2026-11-11", 1)]
    assert port.group_mails(MailQuery(), "date") == [MailGroup("2026-11-10", 2), MailGroup("2026-11-11", 1)]


LEE_SIG = "이수연 드림\n팀장 / 볼트모빌리티㈜ | 파워트레인개발실 PE팀"
KIM_SIG = "김도윤 드림\n책임연구원 / 볼트모빌리티㈜ | 파워트레인시험팀"
LEE_FIELDS = ("볼트모빌리티㈜", "파워트레인개발실 PE팀", "팀장")


def _person_mail(
    conn: sqlite3.Connection,
    mid: int,
    name: str,
    address: str,
    *,
    signature: str = "",
    date: str = "2026-09-01T00:00:00Z",
    thread: int | None = None,
    to: tuple[str, ...] = ("me@x",),
    state: str = "indexed",
) -> None:
    add_mail(conn, mid, sender=address, date=date, thread=thread, to=to, state=state)
    conn.execute("UPDATE mail SET sender_name=? WHERE id=?", (name, mid))
    conn.execute("UPDATE mail_body SET signature_md=? WHERE mail_id=?", (signature, mid))
    refresh_contacts(conn, mid)


def _people_store(conn: sqlite3.Connection) -> None:
    _person_mail(conn, 1, "이수연", "suyeon.lee@v.example", signature=LEE_SIG)
    _person_mail(conn, 2, "김도윤", "doyun.kim@v.example", signature=KIM_SIG)


def test_full_address_matches_only_that_address(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, sender="lee@x.example")
    add_mail(conn, 2, sender="suyeon.lee@x.example")
    add_mail(conn, 3, sender="me@x", to=("suyeon.lee@x.example",))
    port = reader(qa_store)

    def ids(query: MailQuery) -> set[int]:
        assert port.count_mails(query) == len(port.list_mails(query))
        return {row.mail_id for row in port.list_mails(query)}

    assert ids(MailQuery(sender="lee@x.example")) == {1}
    assert ids(MailQuery(sender="LEE@X.example")) == {1}
    assert ids(MailQuery(sender="!lee@x.example")) == {2, 3}
    assert ids(MailQuery(sender="lee@x")) == {1, 2}  # 주소 일부는 지금처럼 글자 포함
    assert ids(MailQuery(to="lee@x.example")) == set()
    assert ids(MailQuery(recipient="suyeon.lee@x.example")) == {3}


def test_contacts_rank_exact_name_first(qa_store: Store) -> None:
    conn = qa_store.writer
    _people_store(conn)
    records, total = reader(qa_store).contacts("이수연 책임", 8)
    assert records[0].address == "suyeon.lee@v.example" and total >= 1
    assert (records[0].org, records[0].dept, records[0].title) == LEE_FIELDS


def test_contacts_without_person_index_fall_back_to_contact_table(qa_store: Store) -> None:
    conn = qa_store.writer
    _people_store(conn)
    port = reader(qa_store)
    assert [r.address for r in port.contacts("suyeon", 8)[0]] == ["suyeon.lee@v.example"]
    assert [r.address for r in port.contacts("김도윤", 8)[0]] == ["doyun.kim@v.example"]
    assert port.contacts("없는사람", 8) == ([], 0)
    assert [r.address for r in port.contacts("me@x", 8)[0]] == ["me@x"]
    assert port.contacts("me@x", 8, exclude=["ME@x"]) == ([], 0)


def test_contacts_find_by_department_and_title(qa_store: Store) -> None:
    from mailmgr.app.assembly import pin_embedding
    from mailmgr.core.jobs import GpuLease, JobRunner, JobState
    from mailmgr.features.search.people import PeopleMatcher
    from mailmgr.features.search.service import INDEX, IndexJob
    from mailmgr.features.triage.service import current_state

    from ..search.conftest import FakeEmbedding

    conn = qa_store.writer
    _people_store(conn)
    fake = FakeEmbedding()
    lease = GpuLease({"embedding": fake.unload})
    runner = JobRunner(qa_store, {INDEX: IndexJob(fake, current_state, pin_embedding, lease)})  # type: ignore[arg-type]
    assert runner.run(runner.submit(INDEX)) == JobState.DONE
    port = QaReader(conn, qa_store.data_dir, qa_store.config, people=PeopleMatcher(conn, fake))
    assert port.contacts("PE팀 팀장", 8)[0][0].address == "suyeon.lee@v.example"
    assert port.contacts("파워트레인시험팀", 8)[0][0].address == "doyun.kim@v.example"


def test_department_named_group_is_not_an_exact_name_match(qa_store: Store) -> None:
    conn = qa_store.writer
    _person_mail(conn, 1, "이수연", "suyeon.lee@v.example", signature=LEE_SIG, to=("pe-team@v.example",))
    conn.execute("UPDATE recipient SET name='PE팀 전체' WHERE address='pe-team@v.example'")
    refresh_contacts(conn, 1)
    records, _ = reader(qa_store).contacts("PE팀 팀장", 8)
    assert [r.address for r in records] == ["suyeon.lee@v.example", "pe-team@v.example"]


def test_contact_fields_are_merged_per_field_with_evidence(qa_store: Store) -> None:
    conn = qa_store.writer
    _person_mail(conn, 1, "이수연", "lee@v.example", signature=LEE_SIG, date="2026-08-11T00:00:00Z")
    _person_mail(conn, 2, "이수연", "lee@v.example", signature="볼트모빌리티㈜ 파워트레인개발실 PE팀")
    record = reader(qa_store).contact("lee@v.example")
    assert record is not None
    assert (record.org, record.dept, record.title) == ("볼트모빌리티㈜", "파워트레인개발실 PE팀", "팀장")
    assert dict(record.evidence) == {"org": 2, "dept": 2, "title": 1}


def test_related_threads_recent_and_busiest(qa_store: Store) -> None:
    conn = qa_store.writer
    _person_mail(conn, 1, "이수연", "lee@v.example", thread=10, date="2026-08-01T00:00:00Z")
    _person_mail(conn, 2, "이수연", "lee@v.example", thread=10, date="2026-08-02T00:00:00Z")
    _person_mail(conn, 3, "이수연", "lee@v.example", thread=11, date="2026-09-01T00:00:00Z")
    _person_mail(conn, 4, "나", "me@x", thread=12, to=("lee@v.example",), date="2026-09-02T00:00:00Z")
    record = reader(qa_store).contact("lee@v.example")
    assert record is not None
    assert (record.recent_thread, record.busiest_thread) == ((11, "스레드 11"), (10, "스레드 10"))
    # 가장 많이 보낸 스레드가 최근 스레드와 같으면 그다음으로 많이 보낸 스레드를 쓴다.
    _person_mail(conn, 5, "이수연", "lee@v.example", thread=10, date="2026-09-03T00:00:00Z")
    record = reader(qa_store).contact("lee@v.example")
    assert record is not None
    assert (record.recent_thread, record.busiest_thread) == ((10, "스레드 10"), (11, "스레드 11"))


def test_recipient_only_address_has_no_fields_or_threads(qa_store: Store) -> None:
    conn = qa_store.writer
    _person_mail(conn, 1, "나", "me@x", to=("ptd-all@v.example",), thread=1)
    conn.execute("UPDATE recipient SET name='파워트레인개발실 전체' WHERE address='ptd-all@v.example'")
    refresh_contacts(conn, 1)
    records, _ = reader(qa_store).contacts("파워트레인개발실", 8)
    [group] = [r for r in records if r.address == "ptd-all@v.example"]
    assert group.name == "파워트레인개발실 전체"
    assert (group.org, group.dept, group.title) == ("", "", "")
    assert (group.recent_thread, group.busiest_thread) == (None, None)


def test_contacts_follow_target_scope(qa_store: Store) -> None:
    from mailmgr.core.config.start_date import save_start_date

    conn = qa_store.writer
    old, new = "2025-01-01T00:00:00Z", "2026-09-01T00:00:00Z"
    _person_mail(conn, 1, "옛사람", "old@v.example", signature="볼트모빌리티㈜ 옛팀", date=old)
    _person_mail(conn, 2, "이수연", "lee@v.example", signature=LEE_SIG, date=old)
    _person_mail(conn, 3, "이수연", "lee@v.example", signature="볼트모빌리티㈜ PE팀", date=new)
    _person_mail(conn, 4, "숨김", "hidden@v.example", signature="숨김팀", state="excluded")
    save_start_date(qa_store.config, datetime(2026, 1, 1).date())
    port = reader(qa_store)
    assert port.contacts("옛사람", 8) == ([], 0)
    assert port.contacts("숨김", 8) == ([], 0)
    record = port.contact("lee@v.example")
    assert record is not None and record.title == "" and record.dept == "PE팀"


def test_period_threads_groups_mails_in_period_and_skips_record_only_threads(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, thread=1, date="2026-09-02T03:00:00Z")
    add_mail(conn, 2, thread=1, state="record_only", to=("other@x",), date="2026-09-01T03:00:00Z")
    add_mail(conn, 3, thread=2, state="record_only", date="2026-09-02T03:00:00Z")
    add_mail(conn, 4, cc=("me@x",), to=("all@x",), date="2026-09-03T03:00:00Z")
    add_mail(conn, 5, thread=1, date="2026-08-01T03:00:00Z")
    port = reader(qa_store)

    result = port.period_threads("2026-09-01", "2026-09-03")
    assert (result.total, result.record_only) == (2, 1)
    first, second = result.threads
    assert (first.thread_id, first.mail_ids, first.indexed, first.to_me) == (1, (2, 1), 1, 1)
    assert (second.thread_id, second.mail_ids, second.indexed, second.to_me) == (None, (4,), 1, 0)
    assert second.last_date == "2026-09-03T03:00:00Z"
    with_noise = port.period_threads("2026-09-01", "2026-09-03", include_record_only=True)
    assert (with_noise.total, with_noise.record_only) == (3, 0)
    assert len(port.period_threads("2026-09-01", "2026-09-03", candidates=1).threads) == 1


def test_period_threads_keywords_keep_threads_with_a_matching_mail_in_period(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, thread=1, body="EG250 냉각 채널 대책", date="2026-09-01T03:00:00Z")
    add_mail(conn, 2, thread=1, body="확인했습니다", date="2026-09-02T03:00:00Z")
    add_mail(conn, 3, thread=2, body="다른 이야기", date="2026-09-02T03:00:00Z")
    add_mail(conn, 4, thread=3, body="EG250 언급", date="2026-08-01T03:00:00Z")
    add_mail(conn, 5, thread=3, body="기간 안 다른 말", date="2026-09-02T03:00:00Z")
    port = reader(qa_store)

    result = port.period_threads("2026-09-01", "2026-09-03", keywords=("eg250", "없는말"))
    assert [t.thread_id for t in result.threads] == [1]
    assert result.threads[0].mail_ids == (1, 2)  # 스레드의 기간 안 메일은 모두 센다
    assert (result.total, result.keyword_hits) == (1, 1)
    # 맞는 스레드가 없으면 거르지 않고 0을 알린다.
    fallback = port.period_threads("2026-09-01", "2026-09-03", keywords=("없는말",))
    assert (fallback.total, fallback.keyword_hits) == (3, 0)
    assert port.period_threads("2026-09-01", "2026-09-03").keyword_hits is None


def test_mention_domains_count_outside_senders_of_mails_naming_the_org(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, sender="lee@hanbit.example", body="한빛모터텍 출하 일정 안내")
    add_mail(conn, 2, sender="choi@hanbit.example", body="한빛모터텍 영업기술팀입니다")
    add_mail(conn, 3, sender="kim@v.example", body="한빛모터텍 건 공유", to=("lee@hanbit.example",))
    add_mail(conn, 4, sender="me@x", body="한빛모터텍에 회신", to=("lee@hanbit.example",))
    add_mail(conn, 5, sender="other@z.example", body="관련 없음")
    port = reader(qa_store)
    assert port.mention_domains(["한빛모터텍"], exclude=("v.example", "x")) == [("hanbit.example", 4)]
    assert port.mention_domains(["없는기관"], exclude=()) == []


def test_list_offset_pages_through_the_same_order(qa_store: Store) -> None:
    for mid in range(1, 11):
        add_mail(qa_store.writer, mid, date=f"2026-11-{mid:02d}T00:00:00Z")
    port = reader(qa_store)
    assert [r.mail_id for r in port.list_mails(MailQuery(), limit=3, offset=3)] == [7, 6, 5]
    assert [r.mail_id for r in port.list_mails(MailQuery(), newest_first=False, limit=3, offset=8)] == [9, 10]


def test_list_order_and_limit_cap_50(qa_store: Store) -> None:
    for mid in range(1, 71):
        add_mail(qa_store.writer, mid, date="2026-11-10T00:00:00Z")
    port = reader(qa_store)
    assert [r.mail_id for r in port.list_mails(MailQuery(), limit=100)] == list(range(70, 20, -1))
    assert [r.mail_id for r in port.list_mails(MailQuery(), newest_first=False, limit=3)] == [1, 2, 3]
    assert len(port.list_mails(MailQuery())) == 20


def test_thread_of_orders_by_sent_time(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, thread=9, date="2026-11-12T00:00:00Z")
    add_mail(conn, 2, thread=9, state="record_only", date="2026-11-10T00:00:00Z")
    add_mail(conn, 3, thread=9, state="excluded")
    conn.execute("UPDATE mail SET received_at='2026-11-01T00:00:00Z' WHERE id=1")
    assert [r.mail_id for r in reader(qa_store).thread_of(1)] == [2, 1]
    assert not reader(qa_store).thread_of(3)


def test_excluded_and_purged_mail_never_returned(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, thread=1)
    add_mail(conn, 2, state="excluded", thread=1)
    add_file(conn, 2)
    add_mail(conn, 3, thread=1)
    port = reader(qa_store)
    # 완전 삭제된 메일은 정본층에서도 없어져야 한다.
    for table in ("recipient", "thread_member", "mail_body", "mail"):
        column = "id" if table == "mail" else "mail_id"
        conn.execute(f"DELETE FROM {table} WHERE {column}=3")  # noqa: S608 - 고정 표·칼럼
    assert port.count_mails(MailQuery()) == 1
    assert [r.mail_id for r in port.list_mails(MailQuery())] == [1]
    assert [r.mail_id for r in port.thread_of(1)] == [1]
    assert [r.mail_id for r in port.rows([1, 2, 3, 999])] == [1]
    for mid in (2, 3, 999):
        assert port.mail_text(mid) is None
        assert port.file_text(mid, "a" * 64) is None
    conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=1")
    assert port.mail_text(1) is None


def test_mail_text_has_new_body_recipients_files(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, body="새 본문", cc=("cc@x",))
    add_file(conn, 1)
    for seq, digest, decorative in ((0, "b" * 64, 0), (1, "c" * 64, 1)):
        conn.execute("INSERT INTO body_image VALUES (?,?,?,'cid')", (1, seq, digest))
        conn.execute("INSERT INTO image VALUES (?,'ok',800,600,?)", (digest, decorative))
        conn.execute(
            "INSERT INTO image_text(blob_hash,status,text_md,description,created_at)"
            " VALUES (?,'done','그림 안 글자','그림 설명','now')",
            (digest,),
        )
    value = reader(qa_store).mail_text(1)
    assert value is not None and value.body == "새 본문"
    assert [r[0] for r in value.recipients] == ["to", "cc"]
    assert {f.blob_hash for f in value.files} == {"a" * 64, "b" * 64}
    assert next(f for f in value.files if f.kind == "image").description == "그림 설명"
    assert "그림 안 글자" in (reader(qa_store).file_text(1, "b" * 64) or "")


def test_quote_chunk_passage_resolves_to_quote_text(qa_store: Store) -> None:
    from dataclasses import replace

    from mailmgr.app.qa_search import QaSearch
    from mailmgr.features.qa.domain.ledger import Ledger
    from mailmgr.features.qa.domain.limits import Budget
    from mailmgr.features.qa.semantic_search import semantic_search
    from mailmgr.features.search.query import SearchService

    from ..search.conftest import FakeEmbedding, indexer, run_index
    from ..search.test_quote_chunks import HEADER, LABEL, QUOTE, add_quote
    from .fakes import setup, tool
    from .test_explore import explore
    from .test_verify import check

    conn = qa_store.writer
    add_mail(conn, 1, body="전달합니다.")
    earlier = "기존 일정 초안을 전달합니다."
    add_quote(conn, 1, text=earlier, header="")
    add_quote(conn, 1, seq=2)
    fake = FakeEmbedding()
    run_index(indexer(qa_store, fake)[0])
    read = reader(qa_store)
    search = QaSearch(conn, SearchService(fake), read)
    (hit,) = read.grep_mail("극저온센서").hits
    source = f"{earlier}\n\n{HEADER}\n{QUOTE}"
    assert (hit.row.mail_id, hit.part, hit.source, hit.line) == (1, "quote", source, QUOTE)
    mail = read.mail_text(1)
    assert mail is not None and mail.body == f"전달합니다.\n\n{LABEL}\n{source}"
    body_candidate = search._candidate(1, {})
    assert body_candidate is not None and body_candidate.text == "전달합니다."

    deps = replace(
        setup({"quotes": [{"source": 1, "quote": QUOTE}]}),
        search=search,
        read=read,
    )
    ledger, budget = Ledger(), Budget()
    found = semantic_search("극저온센서", deps=deps, ledger=ledger, budget=budget, check_cancel=lambda: None)
    (number,) = found.evidence
    passage = ledger.get(number)
    assert (passage.kind, passage.mail_id, passage.owner_kind, passage.part, passage.text) == (
        "passage",
        1,
        "mail",
        "quote",
        QUOTE,
    )
    verifying = replace(setup({"units": [{"n": 1, "supported": True}]}), read=read)
    assert check(verifying, "납품일은 11월 20일입니다. [1]", ledger) == (0,)
    assert QUOTE in str(verifying.llm.calls[0][1][0].text)

    deps = replace(
        setup(
            tool("sh", command="cat mails/2026-11/m-000001.md"),
            tool("report", quotes=[{"source": 3, "quote": QUOTE}], note=""),
        ),
        read=read,
    )
    ledger = Ledger()
    (number,) = explore(deps, ledger, mail_id=1).evidence
    assert ledger.get(number).text == QUOTE


def test_restored_search_candidate_and_verifier_can_read_before_cutoff_source(qa_store: Store) -> None:
    from dataclasses import replace
    from datetime import date

    from mailmgr.app.qa_search import QaSearch
    from mailmgr.core.config.start_date import load_cutoff, save_start_date
    from mailmgr.features.qa.domain.ledger import Ledger
    from mailmgr.features.qa.domain.limits import Budget
    from mailmgr.features.qa.semantic_search import semantic_search
    from mailmgr.features.search.query import SearchService

    from ..search.conftest import FakeEmbedding, indexer, run_index
    from ..search.test_quote_chunks import QUOTE, add_quote
    from .fakes import setup
    from .test_verify import check

    conn = qa_store.writer
    add_mail(conn, 1, body="전달", sender="carrier@x", date="2026-06-01T00:00:00Z")
    add_mail(conn, 2, body=QUOTE, sender="original@x", date="2026-01-01T00:00:00Z", restored=True)
    add_quote(conn, 1, 2)
    save_start_date(qa_store.config, date(2026, 5, 1))
    fake = FakeEmbedding()
    run_index(indexer(qa_store, fake)[0])
    read = reader(qa_store)
    search = QaSearch(conn, SearchService(fake, cutoff=lambda: load_cutoff(qa_store.config)), read)
    mail_ids = read.mail_ids_matching(MailQuery(sender="carrier@x"))
    matches = search.search("극저온센서", mail_ids=mail_ids, date_from="2026-06-01")
    (candidate,) = matches.candidates
    assert candidate.row.mail_id == 2 and candidate.row.carrier_mail_id == 1
    assert candidate.row.sender_address == "original@x" and candidate.row.date == "2026-01-01T00:00:00Z"

    deps = replace(setup({"quotes": [{"source": 1, "quote": QUOTE}]}), search=search, read=read)
    ledger = Ledger()
    found = semantic_search(
        "극저온센서",
        sender="carrier@x",
        date_from="2026-06-01",
        deps=deps,
        ledger=ledger,
        budget=Budget(),
        check_cancel=lambda: None,
    )
    (number,) = found.evidence
    passage = ledger.get(number)
    assert (passage.mail_id, passage.part, passage.text) == (2, "mail_body", QUOTE)
    assert passage.header["carrier_mail_id"] == 1
    verifying = replace(setup({"units": [{"n": 1, "supported": True}]}), read=read)
    assert check(verifying, "납품일은 11월 20일입니다. [1]", ledger) == (0,)


def test_quote_only_text_does_not_verify_a_card_item(qa_store: Store) -> None:
    from mailmgr.features.qa.domain.ledger import Ledger
    from mailmgr.features.qa.domain.limits import Budget
    from mailmgr.features.qa.tools import Executor

    from ..search.test_quote_chunks import QUOTE, add_quote
    from .fakes import setup, tool

    conn = qa_store.writer
    add_mail(conn, 1, thread=1, body="일정 초안을 전달합니다.")
    add_quote(conn, 1)
    _insert_card(conn, 1, (1,))
    conn.execute("UPDATE thread_card_item SET quote=? WHERE thread_id=1", (QUOTE,))
    read = reader(qa_store)
    mail = read.mail_text(1)
    assert mail is not None and QUOTE in mail.body

    deps = replace(setup(), read=read)
    ledger = Ledger()
    text = Executor(deps, ledger, Budget(), lambda: None).execute(
        tool("thread_status", id="mail:1", view="items")
    )
    assert "항목 글 1" not in text
    assert all(ledger.get(n).kind != "passage" for n in ledger.numbers)


def _png(color: str) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, format="PNG")
    return buf.getvalue()


def test_content_images_body_first_without_decorative_and_png_only_for_target(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1)
    add_mail(conn, 2, state="excluded")
    add_file(conn, 1)
    body, decorative, attached = (qa_store.blobs.put(_png(c)) for c in ("red", "blue", "green"))
    conn.execute(
        "INSERT INTO attachment(mail_id,ordinal,filename,mime,blob_hash,method)"
        " VALUES (1,1,'그림.png','image/png',?,'file')",
        (attached,),
    )
    for seq, digest in ((0, body), (1, decorative)):
        conn.execute("INSERT INTO body_image VALUES (1,?,?,'cid')", (seq, digest))
    for digest, flag in ((body, 0), (decorative, 1), (attached, 0)):
        conn.execute("INSERT INTO image VALUES (?,'ok',4,4,?)", (digest, flag))
    conn.execute("INSERT INTO body_image VALUES (2,0,?,'cid')", (body,))
    port = reader(qa_store)
    assert [f.blob_hash for f in port.content_images(1)] == [body, attached]
    assert port.content_images(2) == [] and port.content_images(999) == []
    png = port.image_png(1, attached)
    assert png is not None and png.startswith(b"\x89PNG")
    assert port.image_png(1, decorative) is None
    assert port.image_png(1, "a" * 64) is None  # 이미지가 아닌 첨부
    assert port.image_png(2, body) is None  # 대상이 아닌 메일


def test_file_text_requires_ownership(qa_store: Store) -> None:
    add_mail(qa_store.writer, 1)
    add_mail(qa_store.writer, 2)
    add_file(qa_store.writer, 1)
    assert reader(qa_store).file_text(1, "a" * 64) == "문서 전체 텍스트"
    assert reader(qa_store).file_text(2, "a" * 64) is None


@pytest.mark.parametrize(
    "path",
    ["../mail.db", "C:/mail.md", "/mail.md", "files/x.png", "files/x.md", "x.txt", "a/../x.md", "..\\x.md"],
)
def test_okf_read_rejects_escape(qa_store: Store, path: str) -> None:
    assert reader(qa_store).okf_read(path) is None


def test_okf_read_markdown_and_symlink_escape(qa_store: Store, tmp_path: Path) -> None:
    root = qa_store.data_dir / "okf"
    root.mkdir(exist_ok=True)
    (root / "index.md").write_text("# 목차", encoding="utf-8")
    assert reader(qa_store).okf_read("index.md") == "# 목차"
    assert reader(qa_store).okf_read("missing.md") is None
    outside = tmp_path / "outside.md"
    outside.write_text("밖", encoding="utf-8")
    escape = root / "mails/2026-11/escape.md"
    escape.parent.mkdir(parents=True)
    try:
        escape.symlink_to(outside)
    except OSError:
        pytest.skip("심볼릭 링크 생성 권한 없음")
    assert reader(qa_store).okf_read("mails/2026-11/escape.md") is None


def test_okf_read_rejects_existing_forbidden_files(qa_store: Store, tmp_path: Path) -> None:
    root = qa_store.data_dir / "okf"
    (root / "files").mkdir(parents=True)
    (root / "files" / "x.md").write_text("첨부 원본", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("설정 비밀", encoding="utf-8")
    for path in (str(outside), "files/x.md", "FILES/x.md", "files/../files/x.md"):
        assert reader(qa_store).okf_read(path) is None


def test_identity_empty_without_profile_and_sent_folder(qa_store: Store) -> None:
    save_profile(qa_store.config, Profile((), ()))
    assert reader(qa_store).identity() == Identity((), ())


def test_identity_carries_my_affiliation_and_work(qa_store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    # 2026-11-29 사용자 결정: 주소록의 내 기관·부서·직함과 프로필의 주요 업무를 신원에 싣는다.
    save_profile(qa_store.config, Profile(("홍길동",), ("me@x",), "모터 제어 SW 검증"))
    port = reader(qa_store)
    mine = ContactRecord("me@x", "홍길동", "볼트", "PE팀", "책임")
    monkeypatch.setattr(port, "contact", lambda address: mine if address == "me@x" else None)
    identity = port.identity()
    mine_fields = (identity.org, identity.dept, identity.title, identity.work)
    assert mine_fields == ("볼트", "PE팀", "책임", "모터 제어 SW 검증")


def test_mailbox_filter_maps_query_to_mailbox_params(qa_store: Store) -> None:
    query = MailQuery(
        date_from="2026-01-01",
        date_to="2026-11-14",
        sender="김",
        folders=("2", "3"),
        has_attachment=True,
        state="indexed",
        cc="me",
    )
    assert reader(qa_store).mailbox_filter(query) == {
        "from": "2026-01-01",
        "to": "2026-11-14",
        "sender": "김",
        "folder": ["2", "3"],
        "has_attachment": True,
        "state": "indexed",
        "recipient": "cc_me",
    }
    # 메일함 화면에는 받는 사람 이름·주소 필터와 제외가 없다.
    for query in (MailQuery(recipient="홍"), MailQuery(sender="!김"), MailQuery(recipient="me", cc="me")):
        assert reader(qa_store).mailbox_filter(query) is None


def test_without_attachments_cannot_map_to_mailbox(qa_store: Store) -> None:
    add_mail(qa_store.writer, 1)
    add_mail(qa_store.writer, 2)
    add_file(qa_store.writer, 1)
    port = reader(qa_store)
    query = MailQuery(has_attachment=False)
    assert port.count_mails(query) == 1
    assert [r.mail_id for r in port.list_mails(query)] == [2]
    assert port.mailbox_filter(query) is None


@pytest.mark.parametrize("has_attachment,expected", [(True, {1}), (None, {1, 2})])
def test_attachment_filter_maps_to_same_mailbox_set(
    qa_store: Store, has_attachment: bool | None, expected: set[int]
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mailmgr.app.mailbox import mailbox_services
    from mailmgr.app.viewer_api import mailbox_router

    add_mail(qa_store.writer, 1)
    add_mail(qa_store.writer, 2)
    add_file(qa_store.writer, 1)
    port = reader(qa_store)
    query = MailQuery(has_attachment=has_attachment)
    params = port.mailbox_filter(query)
    assert params == ({"has_attachment": True} if has_attachment else {})
    app = FastAPI()
    app.include_router(mailbox_router(lambda: qa_store, mailbox_services))
    with TestClient(app) as client:
        result = client.get("/api/mailbox", params={"view": "mail", **params})
    assert result.status_code == 200
    assert {r["mail_id"] for r in result.json()["items"]} == expected
    assert {r.mail_id for r in port.list_mails(query)} == expected


def test_mails_with_attachment_matches_name_and_same_content(qa_store: Store) -> None:
    conn = qa_store.writer
    for mid, day in ((1, "03"), (2, "01"), (3, "02"), (4, "04")):
        add_mail(conn, mid, date=f"2026-11-{day}T00:00:00Z", state="excluded" if mid == 4 else "indexed")
    attach = (
        "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method,is_inline)"
        " VALUES (?,?,?,?,'file',?)"
    )
    conn.execute(attach, (1, 0, "DR 회의록_v1.docx", "a" * 64, 0))
    conn.execute(attach, (2, 0, "이름바꾼파일.docx", "a" * 64, 0))  # 같은 내용, 다른 이름
    conn.execute(attach, (3, 0, "dr회의록_V1.DOCX", "b" * 64, 1))  # 본문 이미지는 뺀다
    conn.execute(attach, (4, 0, "DR 회의록_v1.docx", "a" * 64, 0))  # 대상이 아닌 메일
    port = reader(qa_store)
    found = port.mails_with_attachment("dr 회의록_V1")
    assert found.match == "substring"
    assert [(r.mail_id, names) for r, names in found.mails] == [
        (2, ("이름바꾼파일.docx",)),
        (1, ("DR 회의록_v1.docx",)),
    ]
    assert [r.mail_id for r, _ in port.mails_with_attachment("회의록", newest_first=True).mails] == [1, 2]
    assert port.mails_with_attachment("100%_").mails == ()


def test_find_attachment_groups_by_hash_and_separates_same_name_different_content(qa_store):
    conn = qa_store.writer
    for mid, digest in ((1, "a"), (2, "a"), (3, "b")):
        add_mail(conn, mid, date=f"2026-11-0{mid}T00:00:00Z")
        add_file(conn, mid, digest * 64)
    # 같은 메일에 같은 해시가 두 번 붙어도 메일 수는 한 번만 센다.
    conn.execute(
        "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES (1,1,'문서.pdf',?,'file')",
        ("a" * 64,),
    )
    found = reader(qa_store).mails_with_attachment("문서")
    assert [(f.blob_hash, f.name, [r.mail_id for r in f.mails]) for f in found.files] == [
        ("a" * 64, "문서.pdf", [1, 2]),
        ("b" * 64, "문서.pdf", [3]),
    ]
    assert found.files[0].first.mail_id == 1


@pytest.mark.parametrize("match", ["substring", "keyword", "similar"])
def test_find_attachment_reposts_do_not_pull_in_unmatched_hash_with_same_alias(qa_store, match):
    conn = qa_store.writer
    for mid in (1, 2, 3):
        add_mail(conn, mid, date=f"2026-11-0{mid}T00:00:00Z")
    for mid, ordinal, name, digest in (
        (1, 0, "설계.pdf", "a"),
        (2, 0, "사본.pdf", "a"),
        (2, 1, "사본.pdf", "b"),
        (3, 0, None, "a"),
        (3, 1, "무관.pdf", "c"),
    ):
        conn.execute(
            "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES (?,?,?,?,'file')",
            (mid, ordinal, name, digest * 64),
        )
    names = FakeFilenames(["설계.pdf"] if match == "keyword" else [], ["설계.pdf"])
    port = (
        reader(qa_store)
        if match == "substring"
        else QaReader(conn, qa_store.data_dir, qa_store.config, filenames=names)
    )
    query = "설계" if match == "substring" else "찾을파일"
    found = port.mails_with_attachment(query)
    assert found.match == match
    assert [(f.blob_hash, [r.mail_id for r in f.mails]) for f in found.files] == [("a" * 64, [1, 2, 3])]
    newest = port.mails_with_attachment(query, newest_first=True, limit=1)
    assert newest.files[0].name == "설계.pdf" and newest.files[0].first.mail_id == 1


def test_first_mail_ignores_excluded_mails(qa_store):
    conn = qa_store.writer
    for mid, state in ((1, "excluded"), (2, "record_only"), (3, "indexed")):
        add_mail(conn, mid, state=state, date=f"2026-11-0{mid}T00:00:00Z")
        add_file(conn, mid)
    # 보낸 시각 기준으로 고른다. 받은 시각은 더 늦어도 최초 메일이다.
    conn.execute("UPDATE mail SET received_at='2026-11-30T00:00:00Z' WHERE id=2")
    found = reader(qa_store).mails_with_attachment("문서", newest_first=True, limit=1)
    assert len(found.mails) == 1 and found.files[0].first.mail_id == 2
    assert [r.mail_id for r in found.files[0].mails] == [2]


def _lineage(conn):
    conn.execute("INSERT INTO doc_family(id,stem,ext_group,name) VALUES (1,'설계','pdf','설계')")
    for mid in (1, 2, 3):
        add_mail(conn, mid, date=f"2026-11-0{mid}T00:00:00Z")
        add_file(conn, mid, str(mid) * 64)
        conn.execute("UPDATE attachment SET filename=? WHERE mail_id=?", (f"설계_v{mid}.pdf", mid))
        conn.execute(
            "INSERT INTO doc_version(blob_hash,family_id,label,ordinal,first_mail_id,first_sent_at,is_latest)"
            " VALUES (?,1,?,?,?, ?,?)",
            (str(mid) * 64, f"v{mid}", mid, mid, f"2026-11-0{mid}T00:00:00Z", int(mid == 3)),
        )


def test_file_versions_hides_version_whose_first_mail_is_excluded(qa_store):
    conn = qa_store.writer
    _lineage(conn)
    add_mail(conn, 4, date="2026-11-04T00:00:00Z")
    add_file(conn, 4, "2" * 64)  # 나중 대상 메일에 실려도 최초 메일이 제외된 판은 숨긴다.
    conn.execute("UPDATE triage_override SET state='excluded' WHERE mail_id=2")
    versions = reader(qa_store).file_versions("1" * 64)
    assert [(v.ordinal, v.total, v.is_latest, v.first.mail_id, v.name) for v in versions] == [
        (1, 3, False, 1, "설계_v1.pdf"),
        (3, 3, True, 3, "설계_v3.pdf"),
    ]
    assert reader(qa_store).file_versions("not-in-family") == ()
    found = reader(qa_store).mails_with_attachment("설계_v1")
    assert found.files[0].version == versions[0] and found.files[0].others == (versions[1],)


def test_find_attachment_order_is_not_changed_by_latest_version(qa_store):
    _lineage(qa_store.writer)
    port = reader(qa_store)
    assert [f.version.ordinal for f in port.mails_with_attachment("설계").files] == [1, 2, 3]
    newest = port.mails_with_attachment("설계", newest_first=True, limit=2)
    assert [f.version.ordinal for f in newest.files] == [3, 2]
    assert [r.mail_id for r, _ in newest.mails] == [3, 2]


class FakeFilenames:
    """이름 색인 대신 정해 둔 키를 돌려준다. ③ 호출 여부를 기록한다."""

    def __init__(self, keyword: list[str], similar: list[str]) -> None:
        self.keyword_keys, self.similar_keys = keyword, similar
        self.calls: list[tuple[str, str, int | None]] = []

    def keyword(self, name: str) -> list[str]:
        self.calls.append(("keyword", name, None))
        return self.keyword_keys

    def similar(self, name: str, *, limit: int = 5) -> list[str]:
        self.calls.append(("similar", name, limit))
        return self.similar_keys


def test_mails_with_attachment_falls_back_to_keyword_then_similar_names(qa_store: Store) -> None:
    """① 부분 일치가 없으면 ② 키워드, 그것도 없으면 ③ 비슷한 이름 5개로 찾고 같은 내용 첨부도 더한다."""
    conn = qa_store.writer
    for mid in (1, 2, 3):
        add_mail(conn, mid, date=f"2026-11-0{mid}T00:00:00Z", state="excluded" if mid == 3 else "indexed")
    attach = "INSERT INTO attachment(mail_id,ordinal,filename,blob_hash,method) VALUES (?,0,?,?,'file')"
    conn.execute(attach, (1, "HPM-1200S  사양서.zip", "a" * 64))
    conn.execute(attach, (2, "copy.zip", "a" * 64))  # 같은 내용, 다른 이름
    conn.execute(attach, (3, "hpm-1200s 사양서.zip", "c" * 64))  # 대상이 아닌 메일
    found = QaReader(
        conn, qa_store.data_dir, qa_store.config, filenames=FakeFilenames(["hpm-1200s 사양서.zip"], [])
    ).mails_with_attachment("HPM 사양")
    assert found.match == "keyword"
    assert [(r.mail_id, names) for r, names in found.mails] == [
        (1, ("HPM-1200S  사양서.zip",)),
        (2, ("copy.zip",)),
    ]
    names = FakeFilenames([], ["copy.zip"])
    similar = QaReader(conn, qa_store.data_dir, qa_store.config, filenames=names).mails_with_attachment(
        "복사본 압축"
    )
    assert similar.match == "similar"
    assert [r.mail_id for r, _ in similar.mails] == [1, 2]
    assert names.calls == [("keyword", "복사본 압축", None), ("similar", "복사본 압축", 5)]
    # ① 부분 일치가 있으면 ②·③을 부르지 않는다.
    names.calls.clear()
    first = QaReader(conn, qa_store.data_dir, qa_store.config, filenames=names).mails_with_attachment("copy")
    assert first.match == "substring" and names.calls == []
    # 이름 색인이 없으면(①만) 빈 결과다.
    assert reader(qa_store).mails_with_attachment("복사본 압축") == AttachmentMatches()


def _subject(conn, mid: int, subject: str) -> None:
    conn.execute("UPDATE mail SET subject=? WHERE id=?", (subject, mid))


def test_thread_status_members_parents_participants_and_related(qa_store: Store) -> None:
    conn = qa_store.writer
    # 이 스레드(1): 1 ← 2 ← 3, 4는 1에 회신, 5는 제외 메일
    for mid, day in ((1, 9), (2, 10), (3, 11), (4, 12), (5, 13)):
        add_mail(
            conn,
            mid,
            thread=1,
            date=f"2026-03-{day:02}T03:00:00Z",
            state="excluded" if mid == 5 else "indexed",
        )
        _subject(conn, mid, "RE: DC-link 커패시터 용량 축소(500→450µF) 리플 검토")
    for mid, parent in ((2, 1), (3, 2), (4, 1), (5, 4)):
        conn.execute("UPDATE thread_member SET parent_mail_id=? WHERE mail_id=?", (parent, mid))
    # 제목 낱말이 겹치는 스레드(2), 같은 대화 키 스레드(3), 같은 첨부 스레드(4), 무관한 스레드(5),
    # 제외 메일만 있는 스레드(6)
    add_mail(conn, 10, thread=2, date="2026-04-23T00:00:00Z")
    add_mail(conn, 11, thread=2, date="2026-05-15T00:00:00Z")
    _subject(conn, 10, "[구매] DC-link 커패시터 대체 업체 제안 및 사양 비교")
    _subject(conn, 11, "회신: DC-link 커패시터 대체 업체 제안 및 사양 비교")
    add_mail(conn, 20, thread=3, date="2026-02-01T00:00:00Z")
    conn.execute("UPDATE thread SET conversation_key='k1' WHERE id IN (1,3)")
    add_mail(conn, 30, thread=4, date="2026-01-01T00:00:00Z")
    add_file(conn, 2, "f" * 64)
    add_file(conn, 30, "f" * 64)
    add_mail(conn, 40, thread=5, date="2026-06-01T00:00:00Z")
    _subject(conn, 40, "주간 회의 검토 요청")
    add_mail(conn, 50, thread=6, state="excluded")
    _subject(conn, 50, "DC-link 커패시터 대체 업체")
    status = reader(qa_store).thread_status(3)
    assert status is not None
    assert [m.row.mail_id for m in status.members] == [1, 2, 3, 4]
    assert [m.parent_mail_id for m in status.members] == [None, 1, 2, 1]
    assert status.participants == ("보낸 사람", "받는 사람 0")
    related = [(t.thread_id, t.basis) for t in status.related]
    # 대화 키·첨부가 제목 낱말보다 앞이고, 같은 묶음은 마지막 메일이 최근인 순서다.
    assert related == [(3, "conversation"), (4, "attachment"), (2, "subject")]
    subject_thread = status.related[2]
    assert (subject_thread.count, subject_thread.last.mail_id) == (2, 11)
    assert subject_thread.subject.startswith("[구매] DC-link")
    assert reader(qa_store).thread_status(5) is None


def _insert_card(conn, tid, mail_ids):
    conn.execute(
        "INSERT INTO thread_card(thread_id,status,method,summary,state,"
        "state_mail_id,state_quote,input_hash,created_at)"
        " VALUES (?,'done','llm','합성 카드 요약','open',?,'진행 상태 근거 비공개','hash','now')",
        (tid, mail_ids[0]),
    )
    for seq, mid in enumerate(mail_ids):
        conn.execute(
            "INSERT INTO thread_card_mail VALUES (?,?,?,'request','hash')", (tid, mid, f"안내 글 {mid}")
        )
        conn.execute(
            "INSERT INTO thread_card_item(thread_id,seq,kind,text,mail_id,quote,"
            "item_state,state_mail_id,state_quote)"
            " VALUES (?,?,'action',?,?,?,'done',?,'완료 근거 비공개')",
            (tid, seq, f"항목 글 {mid}", mid, f"합성 메일 본문 {mid}입니다.", mid),
        )


def test_card_state_and_item_completion_are_never_shown(qa_store: Store) -> None:
    from mailmgr.features.qa.domain.ledger import Ledger
    from mailmgr.features.qa.domain.limits import Budget
    from mailmgr.features.qa.tools import Executor

    from .fakes import setup, tool

    conn = qa_store.writer
    add_mail(conn, 1, thread=1, body="합성 메일 본문 1입니다.")
    _insert_card(conn, 1, (1,))
    port = reader(qa_store)
    card = port.thread_card(1)
    assert card is not None
    assert not hasattr(card, "state") and not hasattr(card.items[0], "state")
    assert not hasattr(card.items[0], "item_state")

    deps = replace(setup(), read=port)
    text = Executor(deps, Ledger(), Budget(), lambda: None).execute(
        tool("thread_status", id="mail:1", view="items")
    )
    assert "요청(안내용): 항목 글 1" in text
    assert all(value not in text for value in ("미결", "종결", "완료", "비공개", "open", "done"))


def test_thread_card_and_status_do_not_read_viewer_detail(qa_store: Store) -> None:
    from mailmgr.features.qa.domain.ledger import Ledger
    from mailmgr.features.qa.domain.limits import Budget
    from mailmgr.features.qa.tools import Executor

    from .fakes import setup, tool

    conn = qa_store.writer
    add_mail(conn, 1, thread=1, body="합성 메일 본문 1입니다.")
    _insert_card(conn, 1, (1,))
    detail = "카드 탭 전용 상세 문장"
    conn.execute("UPDATE thread_card SET detail=? WHERE thread_id=1", (detail,))

    def authorize(action, table, column, database, source):
        if (action, table, column) == (sqlite3.SQLITE_READ, "thread_card", "detail"):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)
    try:
        port = reader(qa_store)
        card = port.thread_card(1)
        assert card is not None and card.summary == "합성 카드 요약" and not hasattr(card, "detail")
        status = port.thread_status(1)
        assert status is not None and status.card == card
        deps = replace(setup(), read=port)
        text = Executor(deps, Ledger(), Budget(), lambda: None).execute(tool("thread_status", id="mail:1"))
        assert "합성 카드 요약" in text and detail not in text
    finally:
        conn.set_authorizer(None)


def test_items_of_excluded_or_purged_members_are_never_shown(qa_store: Store) -> None:
    conn = qa_store.writer
    for mid, state in ((1, "indexed"), (2, "excluded"), (3, "indexed"), (4, "indexed")):
        add_mail(conn, mid, thread=1, state=state, body=f"합성 메일 본문 {mid}입니다.")
    _insert_card(conn, 1, (1, 2, 3))
    for table in ("recipient", "thread_member", "mail_body", "triage_override", "mail"):
        conn.execute(f"DELETE FROM {table} WHERE {'id' if table == 'mail' else 'mail_id'}=3")  # noqa: S608
    port = reader(qa_store)
    status = port.thread_status(1)
    assert status is not None and status.card is not None
    assert status.card == port.thread_card(1)
    assert status.card.lines == ((1, "안내 글 1", "request"),)
    assert [item.mail_id for item in status.card.items] == [1]
    assert status.card.stale == 1

    conn.execute("UPDATE thread_card SET status='failed' WHERE thread_id=1")
    assert port.thread_card(1) is None


def test_search_adapter_uses_indexed_thread_vectors_and_target_metadata(qa_store: Store) -> None:
    from sqlite_vec import serialize_float32

    from mailmgr.app.qa_search import QaSearch

    class Search:
        def search(self, *args, **kwargs):
            return {"items": []}

    conn = qa_store.writer
    for mid, tid, state in (
        (1, 1, "indexed"),
        (2, 2, "excluded"),
        (3, 3, "indexed"),
        (4, 4, "record_only"),
        (5, 3, "excluded"),
        (6, 6, "indexed"),
        (7, 7, "indexed"),
    ):
        add_mail(conn, mid, thread=tid, state=state, date=f"2026-11-{mid:02}T12:00:00Z")
    for tid, model, component in (
        (1, "fake", (1.0, 0.0)),
        (2, "fake", (1.0, 0.1)),
        (3, "fake", (1.0, 0.2)),
        (4, "fake", (1.0, 0.3)),
        (6, "different", (1.0, 0.1)),
        (7, "fake", (1.0, 0.1)),
    ):
        _insert_card(conn, tid, (tid, 5) if tid == 3 else (tid,))
        conn.execute("INSERT INTO thread_index VALUES (?,'hash',?,'now')", (tid, model))
        conn.execute(
            "INSERT INTO thread_vec VALUES (?,?)", (tid, serialize_float32([*component, *([0.0] * 1022)]))
        )
    conn.execute("UPDATE thread_card SET status='failed' WHERE thread_id=7")
    adapter = QaSearch(conn, Search(), reader(qa_store))

    threads = adapter.similar_threads(1, exclude=(), limit=2)
    assert [(t.thread_id, t.count, t.last.mail_id, t.card_summary) for t in threads] == [
        (3, 1, 3, "합성 카드 요약"),
        (4, 1, 4, "합성 카드 요약"),
    ]
    assert [thread.thread_id for thread in adapter.similar_threads(1, exclude=(3,), limit=2)] == [4]

    conn.execute("UPDATE thread_card SET method='rule' WHERE thread_id=1")
    assert adapter.similar_threads(1, exclude=(), limit=2) == ()

    conn.execute("DROP TABLE thread_vec")
    conn.execute("DROP TABLE thread_index")
    assert adapter.similar_threads(1, exclude=(), limit=2) == ()
    assert QaReader(conn, qa_store.data_dir, qa_store.config).thread_card(1) is not None


def test_grep_mail_body_attachment_and_name_visible_only(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, body="시험 항목: CISPR 25 방사성 방출(RE)\n기타", date="2026-11-01T00:00:00Z")
    add_mail(conn, 2, body="다른 내용이 여기에 있습니다", date="2026-11-02T00:00:00Z")
    add_file(conn, 2, "b" * 64)
    conn.execute("UPDATE attachment SET filename='보고서_RevC_v3.docx' WHERE mail_id=2")
    conn.execute(
        "UPDATE attachment_text SET text_md='| 항목 | 값 |\n|---|---|\n| 리플 | 2.55% |' WHERE blob_hash=?",
        ("b" * 64,),
    )
    add_mail(conn, 3, state="excluded", body="CISPR 25 방사성 방출(RE) 제외", date="2026-11-03T00:00:00Z")
    port = reader(qa_store)
    hits = port.grep_mail("cispr25 방사성 방출 (re)").hits
    assert [(h.row.mail_id, h.part, h.line) for h in hits] == [
        (1, "mail_body", "시험 항목: CISPR 25 방사성 방출(RE)")
    ]
    table = port.grep_mail("2.55%")
    assert [(h.row.mail_id, h.part, h.file_name, h.line) for h in table.hits] == [
        (2, "attachment_text", "보고서_RevC_v3.docx", "| 리플 | 2.55% |")
    ]
    name = port.grep_mail("RevC_v3").hits
    assert [(h.part, h.line) for h in name] == [("file_name", "첨부 파일 이름: 보고서_RevC_v3.docx")]
    assert not port.grep_mail("CISPR", mail_ids=[2, 3]).hits
    assert port.grep_mail("다른 내용", mail_ids=[2]).total == 1
    # LIKE 무늬 문자는 글자로 찾는다.
    assert not port.grep_mail("%_").hits


def test_grep_targets_cover_body_files_and_names_of_visible_mail_only(qa_store: Store) -> None:
    from mailmgr.features.qa.ports import MailQuery as Query

    conn = qa_store.writer
    add_mail(conn, 1, body="본문 하나", date="2026-11-01T00:00:00Z")
    add_mail(conn, 2, body="본문 둘", date="2026-11-02T00:00:00Z")
    add_file(conn, 2, "b" * 64)
    conn.execute("UPDATE attachment SET filename='보고서_RevC_v3.docx' WHERE mail_id=2")
    add_mail(conn, 3, state="excluded", body="제외 본문", date="2026-11-03T00:00:00Z")
    port = reader(qa_store)
    targets = [(t.row.mail_id, t.part) for t in port.grep_targets(Query())]
    assert targets[0] == (2, "mail_body") and (2, "file_name") in targets and (1, "mail_body") in targets
    assert all(mid != 3 for mid, _ in targets)
    assert [t.part for t in port.grep_targets(Query(), [1, 3], "body")] == ["mail_body"]
    assert all(t.row.mail_id == 2 for t in port.grep_targets(Query(), [2], "attachments"))


def test_sql_search_reads_question_tables_only(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, sender="alice@x", cc=("bob@x",))
    add_mail(conn, 2, sender="alice@x")
    add_mail(conn, 3, state="excluded", sender="alice@x")
    add_file(conn, 1, "c" * 64)
    conn.commit()
    port = reader(qa_store)
    ok = port.sql_search("select sender_address, count(*) from mails group by 1")
    assert ok.error is None and ok.rows == (("alice@x", 2),)
    assert port.sql_search("select count(*) from recipients where kind='cc'").rows == ((1,),)
    assert port.sql_search("select count(*) from attachments").rows == ((1,),)
    limited = port.sql_search("select mail_id from mails", limit=1)
    assert limited.total == 2 and len(limited.rows) == 1
    for sql in [
        "select * from mail",
        "select count(*) from main.mail",
        "with t as (select * from mail) select * from t",
        "select * from sqlite_master",
        "pragma table_info(mail)",
        "delete from mails",
    ]:
        assert port.sql_search(sql).error is not None, sql
    assert port.sql_search("select 1; select 2").error is not None
    assert "초를 넘었" in (
        port.sql_search(
            "with recursive c(x) as (select 1 union all select x+1 from c) select count(*) from c"
        ).error
        or ""
    )


def test_unsigned_namesake_gets_fields_from_display_name(qa_store: Store) -> None:
    # 평가 DB PP-04: 서명 없는 박지훈(생산기술팀)과 내 이름이 같아 칸 없이는 가릴 수 없었다.
    conn = qa_store.writer
    _person_mail(conn, 1, "박지훈 책임매니저 (생산기술팀)", "jihoon.park2@v.example", thread=1)
    record = reader(qa_store).contact("jihoon.park2@v.example")
    assert record is not None
    assert (record.dept, record.title, dict(record.evidence)) == ("생산기술팀", "책임매니저", {})


def test_contact_reports_previous_values_of_changed_fields(qa_store: Store) -> None:
    conn = qa_store.writer
    old = "김도윤 선임연구원\n볼트모빌리티㈜ | 파워트레인시험팀"
    new = "김도윤 책임연구원\n볼트모빌리티㈜ | 파워트레인시험팀"
    _person_mail(conn, 1, "김도윤", "doyun.kim@v.example", signature=old, date="2026-07-13T00:00:00Z")
    _person_mail(conn, 2, "김도윤", "doyun.kim@v.example", signature=new, date="2026-08-14T00:00:00Z")
    record = reader(qa_store).contact("doyun.kim@v.example")
    assert record is not None
    assert (record.title, dict(record.previous)) == ("책임연구원", {"title": "선임연구원"})


def test_mail_ids_and_thread_ids_select_either(qa_store: Store) -> None:
    conn = qa_store.writer
    add_mail(conn, 1, sender="a@x", thread=1)
    add_mail(conn, 2, sender="a@x", thread=2)
    add_mail(conn, 3, sender="a@x", thread=2)
    add_mail(conn, 4, sender="a@x", thread=3)
    port = reader(qa_store)
    rows = port.list_mails(MailQuery(mail_ids=(1,), thread_ids=(2,)))
    assert sorted(r.mail_id for r in rows) == [1, 2, 3]
    assert port.count_mails(MailQuery(thread_ids=(3,))) == 1
