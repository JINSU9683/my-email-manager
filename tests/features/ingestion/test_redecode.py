"""저장된 원본만 써서 수집 메타데이터를 다시 읽는 CLI 시험."""

import json
from pathlib import Path

import pytest

from mailmgr.app.cli import main
from mailmgr.core.jobs import JobRunner, JobState, RunLock
from mailmgr.core.store import Store
from mailmgr.features.ingestion.capture import Capturer, Scan, fallback_key
from mailmgr.features.ingestion.domain import props
from mailmgr.features.ingestion.domain.props import (
    PR_ATTACH_LONG_FILENAME,
    PR_CONVERSATION_TOPIC,
    PR_DISPLAY_NAME,
    PR_INTERNET_CPID,
    PR_SENDER_NAME,
    PR_SUBJECT,
    PT_LONG,
    PT_STRING8,
    AttachmentBag,
    MessageBag,
    Prop,
)
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob
from mailmgr.features.interpretation.service import mail_input
from mailmgr.features.triage.service import current_state, set_override

from ..search.conftest import FakeEmbedding, indexer, run_index
from ..viewer.test_viewer import env as env
from .synth import embedded_attachment, mail, put


def _message(key: str, subject: str, encoding: str, cpid: int) -> MessageBag:
    bag = mail(
        key,
        subject=subject,
        sender=("보낸 이름", f"{key}@test"),
        to=[("받는 이름", "recipient@test")],
        minutes=0,
        html="<p>본문</p>",
    )
    bag.props[PR_INTERNET_CPID] = Prop(PT_LONG, cpid.to_bytes(4, "little"))
    bag.props[PR_SUBJECT] = Prop(PT_STRING8, subject.encode(encoding))
    return bag


def test_redecode_updates_captured_metadata_and_queues_derived_work(
    env: tuple[Store, Capturer, Scan, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store, cap, scan, folder = env
    monkeypatch.setenv("MAILMGR_CONFIG_DIR", str(store.data_dir))
    broken = _message("broken", "한글 제목", "cp949", 1252)
    broken.props[PR_CONVERSATION_TOPIC] = Prop(PT_STRING8, "한글 대화".encode("cp949"))
    broken.props[PR_SENDER_NAME] = Prop(PT_STRING8, "보낸 이름".encode("cp949"))
    broken.recipients[0][PR_DISPLAY_NAME] = Prop(PT_STRING8, "받는 이름".encode("cp949"))
    payload = b"attachment bytes"
    digest = store.blobs.put(payload)
    broken.attachments = [
        AttachmentBag(
            {PR_ATTACH_LONG_FILENAME: Prop(PT_STRING8, "첨부 이름.txt".encode("cp949"))},
            blob_hash=digest,
            size=len(payload),
        ),
        embedded_attachment(_message("embedded", "첨부 메일", "cp949", 1252)),
    ]
    with monkeypatch.context() as legacy:
        decode = props.decode_string8
        legacy.setattr(
            props,
            "decode_string8",
            lambda data, codec, **kw: data.decode(codec) if codec == "cp1252" else decode(data, codec, **kw),
        )
        mid = put(cap, scan, folder, broken)
        korean = put(cap, scan, folder, _message("good", "정상 제목", "cp949", 949))
        western = put(cap, scan, folder, _message("western", "Für Änne, un café", "cp1252", 1252))
    store.writer.commit()
    okf_dir = store.data_dir / "okf"
    runner = JobRunner(
        store, {NORMALIZE: NormalizeJob(store.blobs), OKF_RENDER: OkfRenderJob(okf_dir, current_state)}
    )
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    conn = store.writer
    embedded_summary_input = mail_input(conn, mid + 1, "indexed")
    assert embedded_summary_input is not None
    set_override(conn, mid, "indexed")
    search, _ = indexer(store, FakeEmbedding())
    run_index(search)
    assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE
    mail_file = next(okf_dir.rglob(f"m-{mid:06d}.md"))
    assert "한글 제목" not in mail_file.read_text(encoding="utf-8")
    tid = conn.execute("SELECT thread_id FROM thread_member WHERE mail_id=?", (mid,)).fetchone()[0]
    conn.execute(
        "INSERT INTO thread_card(thread_id,status,method,input_hash,failed_hash,created_at)"
        " VALUES (?,'done','rule','old-input','failed-input','now')",
        (tid,),
    )
    raw_files = {r[0]: store.blobs.read(r[0]) for r in conn.execute("SELECT blob_hash FROM raw_object")}
    previous = tuple(conn.execute("SELECT * FROM mail WHERE id=?", (mid,)).fetchone())
    last_event = conn.execute("SELECT max(id) FROM event").fetchone()[0]
    command = ["repair", "redecode", "--data-dir", str(store.data_dir), "--config-dir", str(store.data_dir)]
    lock = store.data_dir / "run.lock"
    assert not lock.exists()
    main([*command, "--dry-run"])
    preview = json.loads(capsys.readouterr().out)
    assert preview["rows"] == {"mail": 2, "recipient": 1, "attachment": 1}
    assert preview["fields"]["mail.subject"] == 2
    assert any(item["after"] == "한글 제목" for item in preview["examples"])
    assert tuple(conn.execute("SELECT * FROM mail WHERE id=?", (mid,)).fetchone()) == previous
    assert conn.execute("SELECT max(id) FROM event").fetchone()[0] == last_event
    assert (
        conn.execute("SELECT input_hash FROM thread_card WHERE thread_id=?", (tid,)).fetchone()[0]
        == "old-input"
    )
    assert not lock.exists()

    main(command)
    assert json.loads(capsys.readouterr().out)["rows"] == preview["rows"]
    actual = conn.execute(
        "SELECT id,subject,sender_name,conversation_topic FROM mail WHERE is_restored=0 ORDER BY id"
    ).fetchall()
    assert [tuple(row) for row in actual] == [
        (mid, "한글 제목", "보낸 이름", "한글 대화"),
        (mid + 1, "첨부 메일", "보낸 이름", None),
        (korean, "정상 제목", "보낸 이름", None),
        (western, "Für Änne, un café", "보낸 이름", None),
    ]
    assert conn.execute("SELECT fallback_key FROM mail WHERE id=?", (mid,)).fetchone()[0] == fallback_key(
        broken
    )
    assert tuple(conn.execute("SELECT name,address FROM recipient WHERE mail_id=?", (mid,)).fetchone()) == (
        "받는 이름",
        "recipient@test",
    )
    assert tuple(
        conn.execute(
            "SELECT filename,blob_hash FROM attachment WHERE mail_id=? AND ordinal=0", (mid,)
        ).fetchone()
    ) == ("첨부 이름.txt", digest)
    assert store.blobs.read(digest) == payload
    assert {
        r[0]: store.blobs.read(r[0]) for r in conn.execute("SELECT blob_hash FROM raw_object")
    } == raw_files
    assert tuple(
        conn.execute("SELECT input_hash,failed_hash FROM thread_card WHERE thread_id=?", (tid,)).fetchone()
    ) == (
        "",
        None,
    )
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    assert conn.execute("SELECT title FROM thread WHERE id=?", (tid,)).fetchone()[0] == "한글 제목"
    repaired_summary_input = mail_input(conn, mid + 1, "indexed")
    assert repaired_summary_input is not None and repaired_summary_input.subject == "첨부 메일"
    assert repaired_summary_input.input_hash != embedded_summary_input.input_hash
    assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE
    assert "한글 제목" in mail_file.read_text(encoding="utf-8")
    run_index(search)
    assert (
        conn.execute(
            "SELECT rowid FROM mail_fts WHERE rowid=? AND mail_fts MATCH ?", (mid, "한글")
        ).fetchone()[0]
        == mid
    )
    last_event = conn.execute("SELECT max(id) FROM event").fetchone()[0]
    main(command)
    assert json.loads(capsys.readouterr().out)["rows"] == {"mail": 0, "recipient": 0, "attachment": 0}
    assert conn.execute("SELECT max(id) FROM event").fetchone()[0] == last_event


def test_redecode_refuses_to_write_when_server_holds_lock(
    env: tuple[Store, Capturer, Scan, int], capsys: pytest.CaptureFixture[str]
) -> None:
    directory: Path = env[0].data_dir
    with RunLock(directory), pytest.raises(SystemExit) as error:
        main(["repair", "redecode", "--data-dir", str(directory)])
    assert error.value.code == 1
    assert "실행 중" in capsys.readouterr().err


@pytest.mark.parametrize("codepage", [None, 1252])
def test_redecode_repairs_ambiguous_subject_previously_read_as_utf8(
    env: tuple[Store, Capturer, Scan, int],
    capsys: pytest.CaptureFixture[str],
    codepage: int | None,
) -> None:
    store, cap, scan, folder = env
    bag = _message("ambiguous", "짜", "cp949", codepage or 1252)
    if codepage is None:
        bag.props.pop(PR_INTERNET_CPID)
    mid = put(cap, scan, folder, bag)
    store.writer.execute("UPDATE mail SET subject='¥' WHERE id=?", (mid,))
    store.writer.commit()
    main(["repair", "redecode", "--data-dir", str(store.data_dir)])
    assert json.loads(capsys.readouterr().out)["fields"]["mail.subject"] == 1
    assert store.writer.execute("SELECT subject FROM mail WHERE id=?", (mid,)).fetchone()[0] == "짜"


# 옛 형식(ANSI) PST로 옮긴 메일의 PR_SUBJECT(2026-12-02 실험 바이트).
# 첫 NUL 뒤에 UTF-16LE 조각과 찌꺼기가 남는다.
MOVED_SUBJECT = bytes.fromhex(
    "010152453a2050726f6a65637420c8b8c0c720c0cfc1a420c8aec0ce20286d6f76656420637036353030312900"
    "00310029000000000000010c005829e484f97f00001829e484f97f0000126c8cfab081dd0156125c00"
)


@pytest.mark.parametrize("cpid", [65001, 949])
def test_redecode_repairs_values_read_past_the_first_nul(
    env: tuple[Store, Capturer, Scan, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cpid: int,
) -> None:
    store, cap, scan, folder = env
    bag = _message("moved", "placeholder", "cp949", cpid)
    bag.props[PR_SUBJECT] = Prop(PT_STRING8, MOVED_SUBJECT)
    name = "받는 이름".encode("cp949") + b"\x00" + "Hong".encode("utf-16-le")
    bag.recipients[0][PR_DISPLAY_NAME] = Prop(PT_STRING8, name)
    with monkeypatch.context() as legacy:
        # 판 8 규칙: 첫 NUL 뒤까지 읽었다
        legacy.setattr(props, "decode_string8", lambda data, codec, **kw: props.decode_mail_text(data, codec))
        mid = put(cap, scan, folder, bag)
    store.writer.commit()
    stored = store.writer.execute("SELECT subject FROM mail WHERE id=?", (mid,)).fetchone()[0]
    assert "\x00" in stored or "�" in stored
    main(["repair", "redecode", "--data-dir", str(store.data_dir)])
    report = json.loads(capsys.readouterr().out)
    assert report["fields"]["mail.subject"] == 1
    assert report["fields"]["recipient.name"] == 1
    conn = store.writer
    assert conn.execute("SELECT subject FROM mail WHERE id=?", (mid,)).fetchone()[0] == (
        "RE: Project 회의 일정 확인 (moved cp65001)"
    )
    assert conn.execute("SELECT name FROM recipient WHERE mail_id=?", (mid,)).fetchone()[0] == "받는 이름"


def test_redecode_repairs_ascii_subject_with_utf16_tail(
    env: tuple[Store, Capturer, Scan, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store, cap, scan, folder = env
    bag = _message("ascii-tail", "placeholder", "cp949", 949)
    bag.props[PR_SUBJECT] = Prop(PT_STRING8, b"RE: Weekly report\x00" + "RE: W".encode("utf-16-le"))
    with monkeypatch.context() as legacy:
        legacy.setattr(props, "decode_string8", lambda data, codec, **kw: props.decode_mail_text(data, codec))
        mid = put(cap, scan, folder, bag)
    store.writer.commit()
    main(["repair", "redecode", "--data-dir", str(store.data_dir)])
    assert json.loads(capsys.readouterr().out)["fields"]["mail.subject"] == 1
    assert (
        store.writer.execute("SELECT subject FROM mail WHERE id=?", (mid,)).fetchone()[0]
        == "RE: Weekly report"
    )
