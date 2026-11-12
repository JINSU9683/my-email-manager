"""복원 제목의 입력 경계와 기존 자료 보정 회귀 시험."""

import pytest

from mailmgr.features.ingestion.domain.quotes import parse_header, split_text
from mailmgr.features.ingestion.html import markdown_of, split_html
from mailmgr.features.ingestion.normalize import Normalizer

from .synth import mail, put
from .test_synthetic import env as env


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("(공지) 주간 보고", "(공지) 주간 보고"),
        ("<공지> 주간 보고", "<공지> 주간 보고"),
        ("[공지] 주간 보고", "[공지] 주간 보고"),
        ("&lt;공지&gt; 주간 보고", "<공지> 주간 보고"),
        ("(\n공지) 주간 보고", "(공지) 주간 보고"),
        ("<\n공지> 주간 보고", "<공지> 주간 보고"),
        ("[\n공지] 주간 보고", "[공지] 주간 보고"),
        (r"\[공지\] 주간 보고", "[공지] 주간 보고"),
        (r"\(공지\) 주간 보고", "(공지) 주간 보고"),
        ("(공지) 주간\n 보고", "(공지) 주간 보고"),
    ],
)
@pytest.mark.parametrize("label", ["제목", "Subject", "**제목:**", "**Subject:**"])
def test_text_quoted_subject_boundaries(value: str, expected: str, label: str) -> None:
    title = label + (" " if label.endswith("**") else ": ") + value
    text = f"새 본문\n\nFrom: sender@example.test\nSent: 2026-11-01 09:00\n{title}\n\n인용 본문"
    quote = split_text(text)[1]
    assert quote.header and quote.header.subject == expected
    assert quote.text == "인용 본문"
    assert parse_header(f"From: sender@example.test\n{title}").subject == expected


@pytest.mark.parametrize("subject", ["(", "<", "[", "A", "?!", "", "(가)"])
@pytest.mark.parametrize("prefix", ["RE: FW: ", "회신: 전달: "])
def test_restored_subject_falls_back_to_parent(env: tuple, subject: str, prefix: str) -> None:
    store, cap, scan, folder = env
    mid = put(
        cap,
        scan,
        folder,
        mail(
            "fallback",
            subject=prefix + "(공지) 주간 보고",
            sender=("현재", "new@test"),
            to=[],
            minutes=0,
            html='<p>현재 본문</p><div id="divRplyFwdMsg">From: old@test<br>'
            "Sent: 2026-11-01 09:00<br>To: receiver@test<br>"
            f"Subject: {subject}</div><p>이전 본문</p>",
        ),
    )
    Normalizer(store.writer, store.blobs).normalize(mid)
    assert (
        store.writer.execute("SELECT subject FROM mail WHERE is_restored=1").fetchone()[0]
        == "(공지) 주간 보고"
    )


def test_debug_and_bulk_repair_preserve_existing_normalization(
    env: tuple, capsys: pytest.CaptureFixture
) -> None:
    from mailmgr.app.cli import main

    store, cap, scan, folder = env
    mid = put(
        cap,
        scan,
        folder,
        mail(
            "repair",
            subject="RE: 부모 제목",
            sender=("현재", "new@test"),
            to=[],
            minutes=0,
            html='<p>현재 본문</p><div id="divRplyFwdMsg">From: old@test<br>'
            "Sent: 2026-11-01 09:00<br>To: receiver@test<br>"
            "Subject: (<span>공지</span>) 주간<br>보고</div><p>이전 본문</p>",
        ),
    )
    Normalizer(store.writer, store.blobs).normalize(mid)
    rid = store.writer.execute("SELECT id FROM mail WHERE is_restored=1").fetchone()[0]
    store.writer.execute("UPDATE mail SET subject=?,restored_key='legacy' WHERE id=?", ("(", rid))
    before = [tuple(r) for r in store.writer.execute("SELECT * FROM mail_body ORDER BY mail_id")]
    keys = [tuple(r) for r in store.writer.execute("SELECT id,restored_key FROM mail ORDER BY id")]
    blocks = [tuple(r) for r in store.writer.execute("SELECT * FROM body_block ORDER BY id")]
    files = {str(p.relative_to(store.data_dir)) for p in store.data_dir.rglob("*") if p.is_file()}
    events = store.writer.execute("SELECT count(*) FROM event").fetchone()[0]
    main(["debug", "restored", str(rid), "--data-dir", str(store.data_dir)])
    output = capsys.readouterr().out
    assert "<span>공지</span>" in output and "(공지) 주간 보고" in output
    assert store.writer.execute("SELECT count(*) FROM event").fetchone()[0] == events
    assert {str(p.relative_to(store.data_dir)) for p in store.data_dir.rglob("*") if p.is_file()} == files
    main(["repair", "restored-subjects", "--data-dir", str(store.data_dir)])
    assert "1" in capsys.readouterr().out
    assert (
        store.writer.execute("SELECT subject FROM mail WHERE id=?", (rid,)).fetchone()[0]
        == "(공지) 주간 보고"
    )
    assert before == [tuple(r) for r in store.writer.execute("SELECT * FROM mail_body ORDER BY mail_id")]
    assert keys == [tuple(r) for r in store.writer.execute("SELECT id,restored_key FROM mail ORDER BY id")]
    assert blocks == [tuple(r) for r in store.writer.execute("SELECT * FROM body_block ORDER BY id")]
    assert store.writer.execute("SELECT count(*) FROM event").fetchone()[0] > events
    main(["repair", "restored-subjects", "--data-dir", str(store.data_dir)])
    assert "0" in capsys.readouterr().out
    Normalizer(store.writer, store.blobs).normalize(mid)
    assert store.writer.execute("SELECT count(*) FROM mail WHERE is_restored=1").fetchone()[0] == 1


def test_bulk_repair_refuses_running_server(env: tuple, capsys: pytest.CaptureFixture) -> None:
    from mailmgr.app.restored_cli import restored_command
    from mailmgr.core.jobs import RunLock

    store = env[0]
    with RunLock(store.data_dir):
        assert restored_command(store.data_dir) == 1
    assert "실행 중" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("(공지) 주간 보고", "(공지) 주간 보고"),
        ("<공지> 주간 보고", "<공지> 주간 보고"),
        ("[공지] 주간 보고", "[공지] 주간 보고"),
        ("&lt;공지&gt; 주간 보고", "<공지> 주간 보고"),
        ("(<span>공지</span>) 주간 보고", "(공지) 주간 보고"),
        ("&lt;<span>공지</span>&gt; 주간 보고", "<공지> 주간 보고"),
        ("[<span>공지</span>] 주간 보고", "[공지] 주간 보고"),
        ("(<br>공지) 주간 보고", "(공지) 주간 보고"),
        ("&lt;<br>공지&gt; 주간 보고", "<공지> 주간 보고"),
        ("[<br>공지] 주간 보고", "[공지] 주간 보고"),
        ("(공지) 주간<br>보고", "(공지) 주간 보고"),
        (r"\[공지\] 주간 보고", "[공지] 주간 보고"),
    ],
)
def test_html_quoted_subject_boundaries(value: str, expected: str) -> None:
    html = (
        '<p>새 본문</p><div id="divRplyFwdMsg"><b>From:</b> sender@example.test<br>'
        f"<b>Sent:</b> 2026-11-01 09:00<br><b>Subject:</b> {value}</div><p>인용 본문</p>"
    )
    quote = split_html(html, lambda node: markdown_of(node, lambda _: None))[1]
    assert quote.header and quote.header.subject == expected
    assert quote.text == "인용 본문"
