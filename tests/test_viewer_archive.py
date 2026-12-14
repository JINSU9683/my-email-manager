from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from features.attachments.archive_fixtures import make_zip
from mailmgr.app.assembly import MIGRATIONS
from mailmgr.app.config import Settings
from mailmgr.app.server import create_app
from mailmgr.core.config import ConfigStore
from mailmgr.core.events import MAIL_TRIAGED, publish
from mailmgr.core.file_skip import SKIP_SETTING
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store, now_utc
from mailmgr.features.attachments.service import EXTRACT, ExtractJob
from mailmgr.features.ingestion.domain.props import PR_BODY, MessageBag, Prop
from mailmgr.features.triage.service import current_state


def test_viewer_archive_member_routes(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    config_dir = tmp_path / "config"
    config = ConfigStore(config_dir)
    config.set(SKIP_SETTING, ["log"])

    store = Store(data_dir, config=config)
    store.migrate(MIGRATIONS)
    now = now_utc()
    try:
        inner_zip = make_zip([("x.txt", b"nested", {})])
        entries = [
            ("docs/report.txt", "안 파일 보고서 본문".encode(), {}),
            ("logs/trace.log", b"skip-log-content", {}),
            ("secret/pw.xlsx", b"enc-bytes", {"encrypted": True}),
            ("sub/nested.zip", inner_zip, {}),
            ("d2.txt", b"two", {}),
            ("d3.txt", b"three", {}),
            ("d4.txt", b"four", {}),
            ("d5.txt", b"five", {}),
            ("d6.txt", b"six-not-selected", {}),
        ]
        zbytes = make_zip(entries)
        raw_bytes = MessageBag(props={PR_BODY: Prop(0x001F, "메일 본문".encode("utf-16-le"))}).to_bytes()
        raw_hash = store.blobs.put(raw_bytes)
        h_zip = store.blobs.put(zbytes)
        with store.batch() as conn:
            cur_raw = conn.execute(
                "INSERT INTO raw_object (format, blob_hash, size, captured_at) VALUES ('pst_props', ?, ?, ?)",
                (raw_hash, len(raw_bytes), now),
            )
            raw_id = int(cur_raw.lastrowid or 0)
            conn.execute(
                "INSERT INTO mail"
                " (id, canonical_raw_id, subject, sender_name, sender_address,"
                " sent_at, received_at, created_at)"
                " VALUES (1, ?, '압축 자료', '홍길동', 'hong@example.test',"
                " '2026-12-10T01:00:00Z', '2026-12-10T01:00:00Z', ?)",
                (raw_id, now),
            )
            conn.execute(
                "INSERT INTO mail_body (mail_id, body_source, new_body_md, signature_md, normalizer_version)"
                " VALUES (1, 'plain', '메일 본문', '', 1)"
            )
            conn.execute(
                "INSERT INTO triage_result (mail_id, state, decided_by, decided_at)"
                " VALUES (1, 'indexed', 'rule', ?)",
                (now,),
            )
            cur_att = conn.execute(
                "INSERT INTO attachment"
                " (mail_id, ordinal, filename, mime, size, blob_hash, method, is_inline)"
                " VALUES (1, 0, '자료.zip', 'application/zip', ?, ?, 'file', 0)",
                (len(zbytes), h_zip),
            )
            aid = int(cur_att.lastrowid or 0)
            publish(conn, MAIL_TRIAGED, {"mail_id": 1})

        from mailmgr.core.file_skip import skip_rule

        runner = JobRunner(store, {EXTRACT: ExtractJob(store.blobs, current_state, skip=skip_rule(config))})
        assert runner.run(runner.submit(EXTRACT)) == JobState.DONE
    finally:
        store.close()

    settings = Settings(data_dir=data_dir, config_dir=config_dir, web_dist=tmp_path / "no")
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8765") as client:
        meta = client.get("/api/mails/1").json()
        att_meta = meta["attachments"][0]
        assert att_meta["is_archive"] is True
        assert att_meta["archive_member_count"] == 9

        members_res = client.get(f"/api/mails/1/attachments/{aid}/members")
        assert members_res.status_code == 200
        members = members_res.json()
        by_path = {m["path"]: m for m in members}
        assert by_path["docs/report.txt"]["status"] == "ok"
        assert by_path["docs/report.txt"]["has_text"] is True
        assert by_path["logs/trace.log"]["status"] == "skipped"
        assert by_path["secret/pw.xlsx"]["status"] == "encrypted"
        assert by_path["sub/nested.zip"]["status"] == "nested"
        assert by_path["d6.txt"]["status"] == "not_selected"
        assert by_path["d6.txt"]["has_text"] is False

        # 정상 안 파일 내려받기(파일 이름은 경로 마지막 부분) & 글자 보기
        ord_ok = by_path["docs/report.txt"]["ordinal"]
        dl_ok = client.get(f"/api/mails/1/attachments/{aid}/members/{ord_ok}")
        assert dl_ok.status_code == 200
        assert dl_ok.content == "안 파일 보고서 본문".encode()
        assert "report.txt" in dl_ok.headers["content-disposition"]
        assert "docs" not in dl_ok.headers["content-disposition"]

        txt_ok = client.get(f"/api/mails/1/attachments/{aid}/members/{ord_ok}/text")
        assert txt_ok.status_code == 200
        assert "안 파일 보고서 본문" in txt_ok.text

        # 암호·안의 압축은 내려받기 404, 글자 보기는 상태 문구
        ord_enc = by_path["secret/pw.xlsx"]["ordinal"]
        assert client.get(f"/api/mails/1/attachments/{aid}/members/{ord_enc}").status_code == 404
        assert client.get(f"/api/mails/1/attachments/{aid}/members/{ord_enc}/text").text == "암호 걸림"

        ord_nested = by_path["sub/nested.zip"]["ordinal"]
        assert client.get(f"/api/mails/1/attachments/{aid}/members/{ord_nested}").status_code == 404

        # 선택 밖 파일은 내려받기 가능, 글자 대신 "압축 안 처리 수 넘음"
        ord_nsel = by_path["d6.txt"]["ordinal"]
        dl_nsel = client.get(f"/api/mails/1/attachments/{aid}/members/{ord_nsel}")
        assert dl_nsel.status_code == 200
        assert dl_nsel.content == b"six-not-selected"
        assert (
            client.get(f"/api/mails/1/attachments/{aid}/members/{ord_nsel}/text").text
            == "압축 안 처리 수 넘음"
        )

        # 뺀 확장자 안 파일은 내려받기 가능, 글자 대신 "색인에서 뺀 형식"
        ord_skip = by_path["logs/trace.log"]["ordinal"]
        assert client.get(f"/api/mails/1/attachments/{aid}/members/{ord_skip}").status_code == 200
        assert (
            client.get(f"/api/mails/1/attachments/{aid}/members/{ord_skip}/text").text == "색인에서 뺀 형식"
        )
