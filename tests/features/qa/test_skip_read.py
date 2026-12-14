from __future__ import annotations

from pathlib import Path

from mailmgr.app.assembly import MIGRATIONS, okf_blob_text
from mailmgr.app.qa_read import QaReader
from mailmgr.core.config import ConfigStore
from mailmgr.core.file_skip import SKIP_SETTING, SkipRule, skip_rule
from mailmgr.core.store import Store, now_utc
from mailmgr.features.attachments.qa_read import extracted_text
from mailmgr.features.ingestion.okf import OkfWriter
from mailmgr.features.qa.shell_tree import MailShellTree
from mailmgr.features.triage.service import current_state


def test_qa_read_shows_skip_marker(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path / "config")
    config.set(SKIP_SETTING, ["xlsx"])
    data_dir = tmp_path / "data"
    store = Store(data_dir, config=config)
    store.migrate(MIGRATIONS)
    now = now_utc()
    try:
        h_xlsx = store.blobs.put(b"xlsx-bytes")
        h_txt = store.blobs.put(b"txt-bytes")
        with store.batch() as conn:
            conn.execute(
                "INSERT INTO mail"
                " (id, subject, sender_name, sender_address, sent_at, received_at, created_at)"
                " VALUES (1, '단가 공유', '홍길동', 'hong@example.test', '2026-12-10T01:00:00Z',"
                " '2026-12-10T01:00:00Z', ?)",
                (now,),
            )
            conn.execute(
                "INSERT INTO mail_body (mail_id, body_source, new_body_md, signature_md, normalizer_version)"
                " VALUES (1, 'plain', '첨부 참고하세요.', '', 1)"
            )
            conn.execute(
                "INSERT INTO triage_result (mail_id, state, decided_by, decided_at)"
                " VALUES (1, 'indexed', 'rule', ?)",
                (now,),
            )
            conn.execute(
                "INSERT INTO attachment"
                " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                " VALUES (1, 0, 'cost.xlsx', 'application/octet-stream', 10, ?, 'file', 0)",
                (h_xlsx,),
            )
            conn.execute(
                "INSERT INTO attachment"
                " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                " VALUES (1, 1, 'note.txt', 'text/plain', 9, ?, 'file', 0)",
                (h_txt,),
            )
            conn.execute(
                "INSERT INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at)"
                " VALUES (?, 'done', 'SECRET_XLSX_TEXT', 'openpyxl', 1, ?)",
                (h_xlsx, now),
            )
            conn.execute(
                "INSERT INTO attachment_interpretation (blob_hash, status, description, created_at)"
                " VALUES (?, 'done', 'SECRET_XLSX_DESC', ?)",
                (h_xlsx, now),
            )
            conn.execute(
                "INSERT INTO attachment_text"
                " (blob_hash, status, text_md, extractor, extractor_version, created_at)"
                " VALUES (?, 'done', 'VISIBLE_TXT_CONTENT', 'text', 1, ?)",
                (h_txt, now),
            )

        rule = skip_rule(config)
        assert rule == SkipRule(frozenset({"xlsx"}))
        assert extracted_text(store.writer, h_xlsx, rule) == "색인에서 뺀 형식"
        assert extracted_text(store.writer, h_txt, rule) == "VISIBLE_TXT_CONTENT"

        # OKF 문서도 뺀 첨부는 내용 대신 한 줄 문구만 적는다.
        writer = OkfWriter(store.writer, data_dir / "okf", current_state, okf_blob_text, skip=rule)
        writer.render_mail(1)
        okf_xlsx = (data_dir / "okf/mails/2026-12/m-000001.a1.md").read_text(encoding="utf-8")
        assert "색인에서 뺀 형식" in okf_xlsx
        assert "SECRET_XLSX_TEXT" not in okf_xlsx

        # QaReader와 가상 셸 모두 뺀 첨부에 본문 대신 정확한 문구만 보인다.
        reader = QaReader(store.writer, data_dir, config=config)
        assert reader.file_text(1, h_xlsx) == "색인에서 뺀 형식"
        assert reader.file_text(1, h_txt) == "VISIBLE_TXT_CONTENT"

        tree = MailShellTree(reader)
        entries = list(tree.entries(["mails/2026-12/m-000001.a1.md"], recursive=None, check=lambda: None))
        assert len(entries) == 1
        lines = tree.read(entries[0], describe=False)
        rendered = "\n".join(line.text for line in lines)
        assert "색인에서 뺀 형식" in rendered
        assert "SECRET_XLSX_TEXT" not in rendered
        assert "SECRET_XLSX_DESC" not in rendered
    finally:
        store.close()
