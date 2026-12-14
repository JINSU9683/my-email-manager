from __future__ import annotations

from pathlib import Path

from mailmgr.app.assembly import MIGRATIONS, okf_blob_text
from mailmgr.app.qa_read import QaReader
from mailmgr.core.config import ConfigStore
from mailmgr.core.events import MAIL_TRIAGED, publish
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store, now_utc
from mailmgr.features.attachments.service import EXTRACT, ExtractJob
from mailmgr.features.ingestion.okf import OkfWriter
from mailmgr.features.qa.shell_tree import MailShellTree
from mailmgr.features.triage.service import current_state

from ..attachments.archive_fixtures import make_zip


def test_qa_shell_and_filename_lookup_include_archive_members(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    config = ConfigStore(tmp_path / "config")
    store = Store(data_dir, config=config)
    store.migrate(MIGRATIONS)
    now = now_utc()
    try:
        entries = [
            ("서류/견적서.txt", "견적합계 12345원".encode(), {}),
            ("비밀/원가표.xlsx", b"enc", {"encrypted": True}),
            ("d2.txt", b"2", {}),
            ("d3.txt", b"3", {}),
            ("d4.txt", b"4", {}),
            ("d5.txt", b"5", {}),
            ("d6.txt", b"6", {}),
        ]
        zbytes = make_zip(entries)
        h_zip = store.blobs.put(zbytes)
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO mail"
                " (id, subject, sender_name, sender_address, sent_at, received_at, created_at)"
                " VALUES (1, '견적 자료 송부', '홍길동', 'hong@example.test',"
                " '2026-12-10T01:00:00Z', '2026-12-10T01:00:00Z', ?)",
                (now,),
            )
            conn.execute(
                "INSERT INTO mail_body (mail_id, body_source, new_body_md, signature_md, normalizer_version)"
                " VALUES (1, 'plain', '압축 파일 확인하세요.', '', 1)"
            )
            conn.execute(
                "INSERT INTO triage_result (mail_id, state, decided_by, decided_at)"
                " VALUES (1, 'indexed', 'rule', ?)",
                (now,),
            )
            conn.execute(
                "INSERT INTO attachment"
                " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                " VALUES (1, 0, '자료.zip', 'application/zip', ?, ?, 'file', 0)",
                (len(zbytes), h_zip),
            )
            publish(conn, MAIL_TRIAGED, {"mail_id": 1})

        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state)})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE

        # 메일 Markdown: 압축 목록 문서(.a1.md)와 선택된 안 파일 문서(.a1.z1.md)가 생성된다.
        writer = OkfWriter(store.writer, data_dir / "okf", current_state, okf_blob_text)
        writer.render_mail(1)
        a1 = (data_dir / "okf/mails/2026-12/m-000001.a1.md").read_text(encoding="utf-8")
        assert "서류/견적서.txt" in a1 and "암호 걸림" in a1
        z1 = (data_dir / "okf/mails/2026-12/m-000001.a1.z1.md").read_text(encoding="utf-8")
        assert "견적합계 12345원" in z1

        # 가상 셸 ls·cat에서 자료.zip/… 이 첨부로 보이고 읽힌다.
        reader = QaReader(store.writer, data_dir, config=config)
        tree = MailShellTree(reader)
        listed = list(tree.entries(["mails/2026-12"], recursive=False, check=lambda: None))
        by_title = {e.title: e for e in listed if e.title}
        assert "자료.zip/서류/견적서.txt" in by_title
        assert "자료.zip/비밀/원가표.xlsx" in by_title
        assert "자료.zip/d6.txt" in by_title

        ok_text = "\n".join(
            line.text for line in tree.read(by_title["자료.zip/서류/견적서.txt"], describe=False)
        )
        assert "견적합계 12345원" in ok_text

        enc_text = "\n".join(
            line.text for line in tree.read(by_title["자료.zip/비밀/원가표.xlsx"], describe=False)
        )
        assert "암호 걸림" in enc_text

        nsel_text = "\n".join(line.text for line in tree.read(by_title["자료.zip/d6.txt"], describe=False))
        assert "압축 안 처리 수 넘음" in nsel_text

        # 첨부 이름 찾기가 압축 안 파일 이름으로 메일을 찾는다.
        matches = reader.mails_with_attachment("견적서")
        assert [row.mail_id for row, _ in matches.mails] == [1]
        assert any("견적서.txt" in name for _, names in matches.mails for name in names)

        enc_matches = reader.mails_with_attachment("원가표")
        assert [row.mail_id for row, _ in enc_matches.mails] == [1]
    finally:
        store.close()
