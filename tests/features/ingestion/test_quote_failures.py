"""복원 조건·삭제 연동·읽기 전용 진단의 회귀 시험."""

import json
from datetime import UTC, datetime

import compressed_rtf  # type: ignore[import-untyped]
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mailmgr.app.quote_failures_api import make_router
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.features.ingestion.domain.people import Person
from mailmgr.features.ingestion.domain.props import (
    PR_BODY,
    PR_HTML,
    PR_INTERNET_CPID,
    PR_RTF_COMPRESSED,
    PT_BINARY,
    PT_LONG,
    PT_STRING8,
    Prop,
)
from mailmgr.features.ingestion.domain.quote_boundary import split_text
from mailmgr.features.ingestion.domain.quotes import (
    Segment,
    missing_fields,
    parse_header,
)
from mailmgr.features.ingestion.normalize import NORMALIZE, NORMALIZER_VERSION, NormalizeJob, Normalizer
from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob
from mailmgr.features.triage.service import current_state

from ..search.conftest import FakeEmbedding, indexer, run_index
from ..viewer.test_viewer import env as env
from .synth import mail, put


@pytest.mark.parametrize(
    "labels", [("From", "Sent", "To", "Cc"), ("보낸 사람", "보낸 날짜", "받는 사람", "참조")]
)
@pytest.mark.parametrize("prefix", ["", "> "])
@pytest.mark.parametrize("separator", ["; ", ", "])
def test_header_people_and_missing(labels: tuple, prefix: str, separator: str) -> None:
    sender, sent, to, cc = labels
    raw = f"{sender}: Sender <S@test>\n{sent}: 2026-11-01 09:00\n"
    raw += f'{to}: "Hong, Jinsu" <A@test>{separator}Other <B@test>\n{cc}: 이름; c@test'
    header = parse_header("\n".join(prefix + line for line in raw.splitlines()))
    assert header.to == (Person("Hong, Jinsu", "a@test"), Person("Other", "b@test"))
    assert header.cc == (Person("이름", None), Person(None, "c@test"))
    assert missing_fields(header) == []
    assert missing_fields(parse_header("")) == ["sender", "sent", "to"]
    assert missing_fields(parse_header("Cc: c@test")) == ["sender", "sent", "to"]
    assert parse_header("To: Hong, Jinsu").to == (Person("Hong, Jinsu", None),)


@pytest.mark.parametrize(
    ("sender", "recipient"),
    [("Sender", "Recipient"), ("Sender", "Recipients"), ("보낸 이", "받는 이"), ("발신자", "수신자")],
)
def test_sender_and_recipient_aliases_form_a_quote(sender: str, recipient: str) -> None:
    text = f"답장\n\n{sender}: original@test\nSent: 2026-03-01 09:00\n{recipient}: receiver@test\n\n인용"
    _, quote = split_text(text)
    assert quote.kind == "quote"
    assert quote.header is not None
    assert quote.header.sender_address == "original@test"
    assert quote.header.to == (Person(None, "receiver@test"),)


@pytest.mark.parametrize(
    ("codec", "misread_as"), [("cp949", "cp1252"), ("utf-8", "cp1252"), ("utf-8", "latin-1")]
)
def test_parse_mojibake_header_keeps_raw_text(codec: str, misread_as: str) -> None:
    raw = (
        ("보낸 사람: original@test\n보낸 날짜: 2026-03-01 09:00\n받는 사람: receiver@test")
        .encode(codec)
        .decode(misread_as)
    )
    header = parse_header(raw)
    assert header.sender_address == "original@test"
    assert header.sent_local == datetime(2026, 3, 1, 9)
    assert header.to == (Person(None, "receiver@test"),)
    assert header.raw == raw


@pytest.mark.parametrize(
    "body_kind", ["plain", "html", "html-meta", "html-border", "rtf", "rtf-html", "rtf-text"]
)
@pytest.mark.parametrize("encoding", ["cp949", "utf-8"])
def test_normalization_restores_quote_from_misdecoded_pst_body(
    env: tuple, body_kind: str, encoding: str
) -> None:
    store, cap, scan, folder = env
    header = (
        "보낸 사람: 김민수 <original@test>\n보낸 날짜: 2026년 3월 1일 오전 9:00\n"
        "받는 사람: receiver@test\n제목: 이전 메일"
    )
    bag = mail(
        "misencoded", subject="RE: 이전 메일", sender=("부모", "parent@test"), to=[], minutes=0, html=""
    )
    bag.props[PR_INTERNET_CPID] = Prop(PT_LONG, (1252).to_bytes(4, "little"))
    reply = "답장 드립니다."
    quote = "인용 본문의 한글 문장입니다."
    plain = f"{reply}\n\n{header}\n\n{quote}"
    attr = 'style="border-top:solid #E1E1E1"' if body_kind == "html-border" else 'id="divRplyFwdMsg"'
    lines = header.replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
    html = f"<p>{reply}</p><div {attr}>{lines}</div><p>{quote}</p>"
    if body_kind.startswith("html"):
        if body_kind == "html-meta":
            html = '<meta charset="windows-1252">' + html
        bag.props[PR_HTML] = Prop(PT_BINARY, html.encode(encoding))
    else:
        del bag.props[PR_HTML]
        if body_kind == "plain":
            bag.props[PR_BODY] = Prop(PT_STRING8, plain.encode(encoding))
        else:
            rtf_type = {"rtf-html": rb"\fromhtml1", "rtf-text": rb"\fromtext"}.get(body_kind, b"")
            preamble = rb"{\rtf1\ansi\ansicpg1252" + rtf_type + rb"\deff0{\fonttbl{\f0\fcharset0 Arial;}}\f0 "
            source = html if body_kind == "rtf-html" else plain
            rtf = b"".join(
                rb"\par " if byte == 10 else rb"\'" + f"{byte:02x}".encode() if byte >= 128 else bytes([byte])
                for byte in source.encode(encoding)
            )
            if body_kind == "rtf-html":
                rtf = rb"{\*\htmltag1 " + rtf + b"}"
            bag.props[PR_RTF_COMPRESSED] = Prop(PT_BINARY, compressed_rtf.compress(preamble + rtf + b"}"))
    mid = put(cap, scan, folder, bag)
    store.writer.commit()
    runner = JobRunner(store, {NORMALIZE: NormalizeJob(store.blobs, local_tz=UTC)})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE

    # 판 7에 저장된 본문도 새 수집 이벤트 없이 원본 바이트로 다시 만든다.
    with store.batch() as conn:
        conn.execute(
            "UPDATE mail_body SET normalizer_version=7, new_body_md='broken' WHERE mail_id=?", (mid,)
        )
        conn.execute("UPDATE body_block SET text_md='broken' WHERE mail_id=?", (mid,))
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    body = store.writer.execute(
        "SELECT new_body_md,normalizer_version FROM mail_body WHERE mail_id=?", (mid,)
    ).fetchone()
    assert tuple(body) == (reply, NORMALIZER_VERSION)
    assert (
        store.writer.execute(
            "SELECT text_md FROM body_block WHERE mail_id=? AND kind='new'", (mid,)
        ).fetchone()[0]
        == reply
    )

    row = store.writer.execute(
        "SELECT b.text_md, m.sender_name, m.sender_address, m.sent_at, m.subject, r.address"
        " FROM body_block b JOIN mail m ON m.id=b.quoted_mail_id"
        " JOIN recipient r ON r.mail_id=m.id WHERE b.mail_id=? AND b.kind='quote' AND m.is_restored=1",
        (mid,),
    ).fetchone()
    assert row is not None
    assert tuple(row) == (
        quote,
        "김민수",
        "original@test",
        "2026-03-01T09:00:00Z",
        "이전 메일",
        "receiver@test",
    )


@pytest.mark.parametrize("date", ["2026-99-99 09:00", "2026년 13월 1일 오전 9:00", "알 수 없는 시각"])
def test_invalid_date_is_a_missing_field(date: str) -> None:
    assert missing_fields(parse_header(f"From: sender@test\nSent: {date}\nTo: receiver@test")) == ["sent"]


def test_headerless_angle_quote_is_a_failure() -> None:
    quote = split_text("답변\n> 인용 본문")[1]
    assert missing_fields(quote.header) == ["sender", "sent", "to"]


@pytest.mark.parametrize(
    "label",
    [
        "숨은참조",
        "숨은 참조",
        "BCC",
        "bcc",
        "숨은참조(Bcc)",
        "첨부",
        "첨부파일",
        "Attachments",
        "회신 대상",
        "답장받는 사람",
        "Reply-To",
        "중요도",
        "Importance",
        "Organization",
    ],
)
@pytest.mark.parametrize("indent", ["  ", ""])
def test_ignored_header_field_ends_previous_value_but_keeps_quote(label: str, indent: str) -> None:
    raw = (
        "From: sender@test\nCc: copy@test\n"
        f"{label}: hidden@test\n{indent}folded@test\n"
        "Sent: 2026-12-01 09:00\nTo: recipient@test"
    )
    segments = split_text("답장\n\n" + raw + "\n\n인용")
    assert [s.kind for s in segments] == ["new", "quote"]
    assert segments[1].text == "인용"
    header = segments[1].header
    assert header is not None
    assert header.cc == (Person(None, "copy@test"),)
    assert header.to == (Person(None, "recipient@test"),)
    assert header.sent_local == datetime(2026, 12, 1, 9)


def test_body_without_blank_line_after_ignored_field_is_kept() -> None:
    segments = split_text(
        "답장\nFrom: sender@test\nSent: 2026-12-01 09:00\nTo: recipient@test\n첨부: 보고서\n인용 본문"
    )
    assert [s.kind for s in segments] == ["new", "quote"]
    assert segments[1].text == "인용 본문"


@pytest.mark.parametrize("separator", ["-----Reply Message-----", "_" * 32])
@pytest.mark.parametrize("date_label", ["날짜(Date)", "날 짜(Date)"])
def test_localized_header_after_reply_separator(separator: str, date_label: str) -> None:
    raw = (
        f"답장\n{separator}\n{date_label}: 2026-12-01 09:00\n"
        "보내는 사람(From): sender@test\n수신: recipient@test\n제 목(Subject): 원본\n\n인용"
    )
    segments = split_text(raw)
    assert [s.kind for s in segments] == ["new", "quote"]
    assert segments[0].text == "답장"
    assert segments[1].text == "인용"
    header = segments[1].header
    assert header is not None
    assert header.sender_address == "sender@test"
    assert header.to == (Person(None, "recipient@test"),)
    assert header.subject == "원본"
    assert parse_header("제 목: 원본").subject == "원본"


@pytest.mark.parametrize("ending", ["이(가) 작성:", " 쓰시길:", " 작성:"])
def test_localized_one_line_reply_starts_with_date(ending: str) -> None:
    segments = split_text(f"답장\n2026년 12월 1일 오전 9:00 김민수{ending}\n인용")
    assert [s.kind for s in segments] == ["new", "quote"]
    header = segments[1].header
    assert header is not None
    assert header.sender_name == "김민수"
    assert header.sent_local == datetime(2026, 12, 1, 9)


@pytest.mark.parametrize(
    "text",
    [
        "수신: 확인했습니다\n날짜: 2026-12-01 09:00\n제 목: 메모",
        "보고서 작성:\n확인했습니다",
        "보고서 2026-12-01 09:00, 김민수 작성:\n확인했습니다",
        "________________________________\nBcc: hidden@test\n첨부: 보고서\n본문",
    ],
)
def test_body_labels_and_misc_fields_do_not_start_quotes(text: str) -> None:
    segments = split_text(text)
    assert [(s.kind, s.text) for s in segments] == [("new", text)]


def test_subject_closing_angle_on_continuation_is_not_a_quote_prefix() -> None:
    assert parse_header("Subject: <공지\n> 주간 보고").subject == "<공지> 주간 보고"


@pytest.mark.parametrize(
    "raw",
    [
        "Sent: 2026-11-01 09:00\nTo: receiver@test",
        "From: sender@test\nTo: receiver@test",
    ],
)
def test_each_missing_field_blocks_restoration(env: tuple, raw: str) -> None:
    store = env[0]
    mid = capture(env)
    parent = store.writer.execute("SELECT * FROM mail WHERE id=?", (mid,)).fetchone()
    blocks = Normalizer(store.writer, store.blobs)._resolve_quotes(
        parent, [Segment("quote", "원본 없는 인용", parse_header(raw))]
    )
    assert blocks[0].quoted_mail_id is None
    assert store.writer.execute("SELECT count(*) FROM mail WHERE is_restored=1").fetchone()[0] == 0


def test_missing_to_still_restores(env: tuple) -> None:
    # Gmail 한 줄 머리글처럼 받는 사람이 없는 모양도 보낸 사람·시각이 있으면 복원한다(2026-11-26 사용자 결정).
    store = env[0]
    mid = capture(env)
    parent = store.writer.execute("SELECT * FROM mail WHERE id=?", (mid,)).fetchone()
    header = parse_header("From: sender@test\nSent: 2026-11-01 09:00")
    blocks = Normalizer(store.writer, store.blobs)._resolve_quotes(
        parent, [Segment("quote", "원본 없는 인용", header)]
    )
    rid = blocks[0].quoted_mail_id
    assert rid is not None
    assert store.writer.execute("SELECT count(*) FROM recipient WHERE mail_id=?", (rid,)).fetchone()[0] == 0


def test_missing_to_does_not_prevent_linking_an_existing_original(env: tuple) -> None:
    store = env[0]
    mid = capture(env)
    conn = store.writer
    parent = conn.execute("SELECT * FROM mail WHERE id=?", (mid,)).fetchone()
    rid = conn.execute(
        "INSERT INTO mail(subject,sender_address,sent_at,created_at)"
        " VALUES ('원본','original@test','2026-11-01T09:00:00Z','now')"
    ).lastrowid
    conn.execute(
        "INSERT INTO mail_body(mail_id,body_source,new_body_md,normalizer_version)"
        " VALUES (?,'plain','동일 본문',?)",
        (rid, NORMALIZER_VERSION),
    )
    blocks = Normalizer(conn, store.blobs, local_tz=UTC)._resolve_quotes(
        parent,
        [
            Segment(
                "quote",
                "동일 본문",
                parse_header("From: original@test\nSent: 2026-11-01 09:00\nSubject: 원본"),
            )
        ],
    )
    assert blocks[0].quoted_mail_id == rid


def capture(env: tuple, key: str = "quote", *, valid: bool = False, extra: str = "") -> int:
    store, cap, scan, folder = env
    mid = put(
        cap,
        scan,
        folder,
        mail(
            key,
            subject="RE: 부모 제목",
            sender=("부모", "parent@test"),
            to=[],
            minutes=sum(map(ord, key)),
            html='<p>새 본문</p><div id="divRplyFwdMsg">From: old@test<br>'
            + (
                "Sent: 2026-11-01 09:00<br>To: recipient@test<br>Cc: 참조 &lt;cc@test&gt;<br>"
                if valid
                else "Sent: 알 수 없는 시각<br>"  # 시각 줄은 있으나 읽지 못한 실패(줄이 없으면 원본에 없음)
            )
            + "Subject: 이전 제목<br>이어진 제목</div><p>인용 본문</p>"
            + extra,
        ),
    )
    Normalizer(store.writer, store.blobs).normalize(mid)
    return mid


def client_for(store: object) -> TestClient:
    app = FastAPI()
    app.include_router(make_router(lambda: store))
    return TestClient(app)


def test_missing_sent_stays_unlinked_and_valid_recipients_are_reused(env: tuple) -> None:
    store = env[0]
    mid = capture(env)
    assert (
        store.writer.execute(
            "SELECT quoted_mail_id FROM body_block WHERE mail_id=? AND kind='quote'", (mid,)
        ).fetchone()[0]
        is None
    )
    assert store.writer.execute("SELECT count(*) FROM mail WHERE is_restored=1").fetchone()[0] == 0
    capture(env, "valid", valid=True)
    rid = store.writer.execute("SELECT id FROM mail WHERE is_restored=1").fetchone()[0]
    expected = [("to", None, "recipient@test"), ("cc", "참조", "cc@test")]
    sql = "SELECT kind,name,address FROM recipient WHERE mail_id=? ORDER BY seq"
    assert [tuple(r) for r in store.writer.execute(sql, (rid,))] == expected
    before = store.writer.execute(
        "SELECT count(*) FROM event WHERE type='mail.normalized' AND json_extract(payload,'$.mail_id')=?",
        (rid,),
    ).fetchone()[0]
    store.writer.execute("DELETE FROM recipient WHERE mail_id=?", (rid,))
    capture(env, "reuse", valid=True)
    assert [tuple(r) for r in store.writer.execute(sql, (rid,))] == expected
    assert store.writer.execute("SELECT count(*) FROM mail WHERE is_restored=1").fetchone()[0] == 1
    assert (
        store.writer.execute(
            "SELECT count(*) FROM event WHERE type='mail.normalized' AND json_extract(payload,'$.mail_id')=?",
            (rid,),
        ).fetchone()[0]
        == before + 1
    )


def test_orphan_cleanup_preserves_shared_then_removes_all_owned_data(env: tuple) -> None:
    store = env[0]
    mids = [capture(env, "a"), capture(env, "b")]
    conn = store.writer
    normalizer = Normalizer(conn, store.blobs)
    # v3에서 허용하던 받는 사람 없는 복원 메일을 재현한다.
    rid = normalizer._restored_mail(
        Segment("quote", "예전 본문", parse_header("From: old@test\nSent: 2026-11-01 09:00"))
    )
    conn.execute("UPDATE body_block SET quoted_mail_id=? WHERE kind='quote'", (rid,))
    conn.execute("INSERT INTO recipient(mail_id,seq,kind,address) VALUES (?,0,'to','legacy@test')", (rid,))
    conn.execute(
        "INSERT INTO triage_result(mail_id,state,decided_by,decided_at) VALUES (?,'indexed','default','now')",
        (rid,),
    )
    conn.execute("INSERT INTO triage_override VALUES (?,'indexed','now')", (rid,))
    conn.execute(
        "INSERT INTO decision_request(kind,group_key,title,default_state,created_at)"
        " VALUES ('triage_sender','old','old','indexed','now')"
    )
    conn.execute("INSERT INTO decision_request_mail(request_id,mail_id) VALUES (1,?)", (rid,))
    conn.execute(
        "INSERT INTO mail_interpretation(mail_id,status,summary,summary_method,input_hash)"
        " VALUES (?,'done','요약','body','hash')",
        (rid,),
    )
    conn.execute(
        "INSERT INTO file_relation(mail_id,blob_hash,kind,seq,status) VALUES (?,'hash','image',0,'done')",
        (rid,),
    )
    # 복원 메일도 직접 색인하던 검색 v9의 행을 남긴다.
    conn.execute("UPDATE mail SET is_restored=0 WHERE id=?", (rid,))
    conn.commit()
    search_runner, _ = indexer(store, FakeEmbedding())
    run_index(search_runner)
    conn.execute("UPDATE mail SET is_restored=1 WHERE id=?", (rid,))
    okf_root = store.data_dir / "okf"
    okf_runner = JobRunner(store, {OKF_RENDER: OkfRenderJob(okf_root, triage_state=current_state)})
    assert okf_runner.run(okf_runner.submit(OKF_RENDER)) == JobState.DONE
    assert list(okf_root.rglob(f"m-{rid:06d}.md"))
    assert conn.execute(
        "SELECT 1 FROM index_source WHERE owner_kind='mail' AND owner_key=?", (str(rid),)
    ).fetchone()
    normalizer.normalize(mids[0])
    assert conn.execute("SELECT 1 FROM mail WHERE id=?", (rid,)).fetchone()
    normalizer.normalize(mids[1])
    assert not conn.execute("SELECT 1 FROM mail WHERE id=?", (rid,)).fetchone()
    for table in (
        "recipient",
        "triage_result",
        "triage_override",
        "decision_request_mail",
        "mail_interpretation",
        "file_relation",
    ):
        assert not conn.execute(f"SELECT 1 FROM {table} WHERE mail_id=?", (rid,)).fetchone()  # noqa: S608
    payload = conn.execute(
        "SELECT payload FROM event WHERE type='mail.purged' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert json.loads(payload)["reason"] == "restored_orphaned"
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.commit()
    run_index(search_runner)
    assert okf_runner.run(okf_runner.submit(OKF_RENDER)) == JobState.DONE
    assert not conn.execute(
        "SELECT 1 FROM index_source WHERE owner_kind='mail' AND owner_key=?", (str(rid),)
    ).fetchone()
    assert not conn.execute("SELECT 1 FROM fts_doc WHERE mail_id=? AND live=1", (rid,)).fetchone()
    assert not list(okf_root.rglob(f"m-{rid:06d}.md"))


def test_api_counts_filter_paging_detail_and_source_error(env: tuple) -> None:
    store = env[0]
    mid = capture(env, extra='<img src="https://track.test/pixel"><script>alert(1)</script>')
    for seq in range(2, 55):
        store.writer.execute(
            "INSERT INTO body_block(mail_id,seq,kind,text_md,quote_header) VALUES (?,?,'quote',?,?)",
            # 보낸 사람만 있는 머리는 받는 사람·시각이 원본에 없는 것으로 보므로(5단계) 읽지 못한 시각을 둔다
            (
                mid,
                seq,
                "x" * 220,
                "From: sender@test\nSent: 알 수 없는 시각" if seq % 2 else "To: target@test",
            ),
        )
    capture(env, "restored", valid=True)
    store.writer.commit()
    with client_for(store) as client:
        first = client.get("/api/quote-failures")
        assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
        data = first.json()
        assert data["counts"] == {"total": 54, "sender": 27, "sent": 54, "to": 0, "absent_in_source": 0}
        assert len(data["items"]) == 50
        assert len(data["items"][0]["preview"]) == 200
        second = client.get("/api/quote-failures", params={"cursor": data["next_cursor"]}).json()
        assert len(second["items"]) == 4 and second["next_cursor"] is None
        assert not {r["seq"] for r in data["items"]} & {r["seq"] for r in second["items"]}
        filtered = client.get("/api/quote-failures?missing=sender").json()
        assert len(filtered["items"]) == 27 and filtered["counts"] == data["counts"]
        for query in ("missing=bad", "cursor=bad", "cursor=[]"):
            assert client.get("/api/quote-failures?" + query).status_code == 422
        before = store.writer.total_changes
        detail = client.get(f"/api/quote-failures/{mid}/1").json()
        assert detail["missing"] == ["sent"]
        assert detail["absent"] == ["to"]
        assert detail["parsed_header"]["subject"] == "이전 제목 이어진 제목"
        assert "인용 본문" in detail["raw_quote_text"]
        assert "divRplyFwdMsg" in detail["raw_quote_html"]
        excerpt = detail["source_excerpt"]
        assert excerpt["kind"] == "html" and excerpt["how"] == "marker"
        assert excerpt["after"].startswith("<div") and "divRplyFwdMsg" in excerpt["after"][:80]
        assert excerpt["before"] == detail["source_html"][max(0, excerpt["point"] - 500) : excerpt["point"]]
        assert "<script>alert(1)</script>" in detail["source_html"]
        assert detail["parent_copies"] == [
            {"source": "시험 사본", "folder": "받은 편지함", "status": "present"}
        ]
        restored = client.get("/api/quote-failures/restored").json()["items"][0]
        assert restored["parent_count"] == 1
        result = client.get(f"/api/quote-failures/restored/{restored['id']}").json()
        assert result["subject"] == "이전 제목 이어진 제목"
        assert result["parents"][0]["stored_header"]["to"][0]["address"] == "recipient@test"
        parent = result["parents"][0]
        assert parent["parent_copies"] == [
            {"source": "시험 사본", "folder": "받은 편지함", "status": "present"}
        ]
        assert parent["parent_subject"] and parent["parent_sent_at"]
        assert "parent_sender_name" in parent and "parent_sender_address" in parent
        assert store.writer.total_changes == before
        assert client.get("/api/quote-failures/9999/0").status_code == 404
        assert client.get("/api/quote-failures/restored/9999").status_code == 404
        store.writer.execute("UPDATE mail SET canonical_raw_id=NULL WHERE id=?", (mid,))
        store.writer.commit()
        failed = client.get(f"/api/quote-failures/{mid}/1").json()
        assert failed["source_error"] == "ValueError" and failed["raw_quote_text"] is None


def test_restored_list_pages_and_invalid_cursors(env: tuple) -> None:
    store = env[0]
    for index in range(53):
        store.writer.execute(
            "INSERT INTO mail(subject,sender_name,is_restored,sent_at,created_at)"
            " VALUES (?, '보낸 사람',1,?, 'now')",
            (str(index), None if index < 2 else "2026-11-01T00:00:00Z"),
        )
    store.writer.commit()
    with client_for(store) as client:
        first = client.get("/api/quote-failures/restored").json()
        assert len(first["items"]) == 50
        second = client.get("/api/quote-failures/restored", params={"cursor": first["next_cursor"]}).json()
        assert len(second["items"]) == 3 and second["next_cursor"] is None
        assert not {r["id"] for r in first["items"]} & {r["id"] for r in second["items"]}
        assert second["items"][-1]["sent_at"] is None
        assert client.get("/api/quote-failures/restored?cursor=bad").status_code == 422


@pytest.mark.parametrize("pad", [" ", "\xa0", "\t", "* "])
@pytest.mark.parametrize("tail", ["", ":", "끝", "?? ?? : 값"])
def test_long_blank_line_does_not_stall_header_checks(pad: str, tail: str) -> None:
    # 판 9의 깨진 머리 줄 정규식이 공백만 긴 줄에서 거듭제곱 역추적을 했다. 200칸이면 수 분 동안
    # GIL을 쥐어 정규화 중에 서버 전체가 응답하지 않을 수 있었다.
    # 회귀가 시험 전체를 멈추지 않게 자식 프로세스에서 시간 한도로 잰다.
    import os
    import subprocess
    import sys

    script = (
        "import sys, time\n"
        "from mailmgr.features.ingestion.domain.quote_labels import header_starts\n"
        "from mailmgr.features.ingestion.domain.quote_boundary import split_text\n"
        "from mailmgr.features.ingestion.domain.quotes import parse_header\n"
        "line = sys.argv[1] * 5000 + sys.argv[2]\n"
        "started = time.perf_counter()\n"
        "split_text('답장\\n\\n' + line + '\\n보낸 사람: a@test\\n보낸 날짜: 2026-11-01 09:00\\n\\n인용')\n"
        "parse_header(line)\n"
        "header_starts(line)\n"
        "print(f'{time.perf_counter() - started:.3f}')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, pad, tail],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert float(result.stdout) < 2.0


def test_lost_header_line_rules_survive_whitespace_padding() -> None:
    # 역추적을 없애도 깨진 머리 줄 판정은 그대로다: 앞뒤 공백·별표, 영문 괄호 표기.
    from mailmgr.features.ingestion.domain.quote_labels import lost_parts

    assert lost_parts("   ** ??? ?? **  :  a@test") == (None, "a@test")
    assert lost_parts("\xa0\xa0??? ??(From)\xa0:\xa0a@test") == ("from", "a@test")
    assert lost_parts("?? ?? ?? : 2026-11-01 09:00") == (None, "2026-11-01 09:00")
    assert lost_parts("From: a@test") is None  # ASCII 이름은 깨진 줄이 아니다
    assert lost_parts("        ") is None
    assert lost_parts("??: ") is None  # 값이 없다
    assert lost_parts("?(From):x") == ("from", "x")  # 한 글자 이름도 괄호 표기를 이름에 넣지 않는다
    assert lost_parts("?" * 24 + " : x") == (None, "x")  # 이름은 24자까지
    assert lost_parts("?" * 25 + " : x") is None


@pytest.mark.parametrize("value", ["없음", "(없음)", "None", "(none)"])
def test_sent_stated_as_none_is_marked_absent(value: str) -> None:
    header = parse_header(
        f"From: 대리인 On Behalf Of 담당자\nSent: {value}\nTo: reader@test\nSubject: 정기 회의"
    )
    assert header.sent_local is None
    assert header.sent_absent
    assert missing_fields(header) == ["sent"]


@pytest.mark.parametrize("value", ["알 수 없는 시각", "2026-99-99 09:00", ""])
def test_unreadable_sent_is_not_absent(value: str) -> None:
    assert not parse_header(f"From: a@test\nSent: {value}\nTo: b@test").sent_absent


def test_quote_without_sent_in_source_is_left_out_of_failures(env: tuple) -> None:
    # 2026-12-05 사용자 결정: 원본에 보낸 시각이 없는 인용(Sent: 없음)은 파싱 실패 목록에서 빼고 따로 센다.
    from mailmgr.features.ingestion.quote_failures import failing_mails, quote_failures

    store, cap, scan, folder = env
    mid = put(
        cap,
        scan,
        folder,
        mail(
            "absent",
            subject="RE: 정기 회의",
            sender=("부모", "parent@test"),
            to=[],
            minutes=7,
            html='<p>새 본문</p><div id="divRplyFwdMsg">From: 대리인 On Behalf Of 담당자<br>Sent: 없음<br>'
            "To: recipient@test<br>Subject: 정기 회의<br>When: 매주 월요일 오전 8:00<br>Where: 회의실</div>"
            "<p>회의 안내 본문</p>",
        ),
    )
    Normalizer(store.writer, store.blobs).normalize(mid)
    capture(env)  # 보낸 시각을 못 읽은 일반 실패
    page = quote_failures(store.writer)
    assert [item["mail_id"] for item in page["items"]] != [] and mid not in [
        i["mail_id"] for i in page["items"]
    ]
    assert page["counts"]["absent_in_source"] == 1
    assert page["counts"]["total"] == 1
    assert mid not in failing_mails(store.writer)
    assert mid not in failing_mails(store.writer, "sent")


def test_signed_tail_headerless_quote_is_left_out_of_failures(env: tuple) -> None:
    # 2026-12-06 사용자 결정: 서명 경계의 머리 없는 인용(7c)은 원본에도 머리가 없어 원본에 없음으로 센다
    from mailmgr.features.ingestion.quote_failures import failing_mails, quote_failures

    from .synth import SIGNED_TAIL_HTML, SIGNED_TAIL_SENDER

    store, cap, scan, folder = env
    mid = put(
        cap,
        scan,
        folder,
        mail(
            "tail",
            subject="RE: 출하 확인",
            sender=SIGNED_TAIL_SENDER,
            to=[],
            minutes=9,
            html=SIGNED_TAIL_HTML,
        ),
    )
    Normalizer(store.writer, store.blobs).normalize(mid)
    rows = store.writer.execute(
        "SELECT kind, quote_header, header_absent FROM body_block WHERE mail_id=? ORDER BY seq", (mid,)
    ).fetchall()
    assert [tuple(r) for r in rows] == [("new", None, 0), ("quote", None, 1)]
    page = quote_failures(store.writer)
    assert page["items"] == [] and page["counts"]["total"] == 0
    assert page["counts"]["absent_in_source"] == 1
    assert failing_mails(store.writer) == []
