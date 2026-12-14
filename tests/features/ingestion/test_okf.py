from contextlib import closing
from pathlib import Path

from mailmgr.app.assembly import open_store
from mailmgr.features.ingestion.okf import OkfWriter


def test_mail_document_drops_link_address_note() -> None:
    from mailmgr.features.ingestion.okf import _clean_md

    assert _clean_md("자료는 보고서 바로가기 (https://files.example/report/w1)에 있습니다.") == (
        "자료는 보고서 바로가기에 있습니다."
    )


def test_mail_document_lists_bcc_apart_with_same_cap_as_cc(tmp_path: Path) -> None:
    """숨은 참조는 받는 사람·참조와 따로 `bcc`에 적고, 10명 넘으면 `bcc_count`를 남긴다."""
    with closing(open_store(tmp_path / "data", tmp_path / "config")) as store:
        conn = store.writer
        conn.execute(
            "INSERT INTO mail(id,subject,sender_name,sender_address,sent_at,created_at)"
            " VALUES (1,'제목','나','me@x','2026-11-07T05:32:10Z','2026-11-07T05:32:10Z')"
        )
        conn.execute("INSERT INTO mail_body VALUES (1,'plain','본문',1,'')")
        hidden = [("bcc", f"숨은 {n}", f"h{n}@y") for n in range(12)]
        people = [("to", "가", "a@x"), ("cc", "나", "c@x"), *hidden]
        conn.executemany(
            "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (1,?,?,?,?)",
            [(seq, *person) for seq, person in enumerate(people)],
        )
        root = tmp_path / "okf"
        OkfWriter(conn, root).render([1])
        text = next(root.glob("mails/*/m-000001.md")).read_text("utf-8")
    assert 'to: ["가 <a@x>"]' in text and 'cc: ["나 <c@x>"]' in text
    bcc = next(line for line in text.splitlines() if line.startswith("bcc: "))
    assert '"숨은 0 <h0@y>"' in bcc and '"숨은 9 <h9@y>"' in bcc and "h10@y" not in bcc
    assert "bcc_count: 12" in text and "format_version: 4" in text
    # 설명의 "외 N명"은 받는 사람·참조만 센다.
    assert "가 외 1명" in text
