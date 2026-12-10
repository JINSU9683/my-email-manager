"""적재 채점용으로 앱 DB를 읽어 `AppMail` 묶음을 만든다(읽기 전용)."""

from __future__ import annotations

import sqlite3
from collections import defaultdict

from mailmgr.features.ingestion.domain.gold_eval import AppMail, AppQuote, parse_time
from mailmgr.features.ingestion.domain.threads import conversation_key


def read_app_mails(conn: sqlite3.Connection) -> list[AppMail]:
    """첨부에 든 메일(`embedded_in_attachment_id`)은 정답의 원래 메일이 아니라서 뺀다."""
    quotes: dict[int, list[AppQuote]] = defaultdict(list)
    for mail_id, text_md, quoted, header in conn.execute(
        "SELECT mail_id, text_md, quoted_mail_id, quote_header FROM body_block WHERE kind = 'quote'"
        " ORDER BY mail_id, seq"
    ):
        quotes[mail_id].append(AppQuote(text_md or "", quoted, header))
    copies = dict(
        conn.execute(
            "SELECT mail_id, COUNT(*) FROM mail_copy WHERE status = 'present' GROUP BY mail_id"
        ).fetchall()
    )
    attachments: dict[int, list[tuple[str, str | None]]] = defaultdict(list)
    for mail_id, filename, blob in conn.execute(
        "SELECT mail_id, filename, blob_hash FROM attachment WHERE is_inline = 0 ORDER BY mail_id, ordinal"
    ):
        attachments[mail_id].append((filename or "", blob))
    images: dict[int, dict[str, bool | None]] = defaultdict(dict)
    # 앱의 장식 판정: 크기 기준 장식(해시 단위)이거나 그 메일의 서명 그림(메일·해시 단위).
    # 둘 다 해석·검색·질문 도구에서 빠진다.
    for mail_id, blob, decorative, signature in conn.execute(
        "SELECT b.mail_id, b.blob_hash, i.is_decorative,"
        " EXISTS(SELECT 1 FROM signature_image s WHERE s.mail_id=b.mail_id AND s.blob_hash=b.blob_hash)"
        " FROM body_image b LEFT JOIN image i ON i.blob_hash = b.blob_hash"
    ):
        images[mail_id][blob] = True if signature else None if decorative is None else bool(decorative)
    # 분류에서 제외된 메일: 설계상 첨부·그림을 분석하지 않는다(분류 기능이 없는 DB면 없음)
    excluded: set[int] = set()
    status = "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name='mail_status'"
    if conn.execute(status).fetchone():
        excluded = {int(r[0]) for r in conn.execute("SELECT mail_id FROM mail_status WHERE state='excluded'")}
    out: list[AppMail] = []
    has_origins = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_origin'"
    ).fetchone()
    origin_columns = (
        "COALESCE(o.thread_id, tm.thread_id),"
        " CASE WHEN o.mail_id IS NULL THEN t.derived_from_mail_id ELSE o.derived_from_mail_id END"
        if has_origins
        else "tm.thread_id, t.derived_from_mail_id"
    )
    origin_join = " LEFT JOIN thread_origin o ON o.mail_id=m.id" if has_origins else ""
    for row in conn.execute(
        "SELECT m.id, m.internet_message_id, m.is_restored, m.subject, m.sender_name, m.sender_address,"  # noqa: S608
        " m.sent_at, b.new_body_md, b.signature_md, tm.thread_id, tm.parent_mail_id, "
        + origin_columns
        + ", m.conversation_index FROM mail m LEFT JOIN mail_body b ON b.mail_id = m.id"
        " LEFT JOIN thread_member tm ON tm.mail_id = m.id"
        " LEFT JOIN thread t ON t.id=tm.thread_id"
        + origin_join
        + " WHERE m.embedded_in_attachment_id IS NULL ORDER BY m.id"
    ):
        mid = int(row[0])
        out.append(
            AppMail(
                id=mid,
                message_id=row[1],
                is_restored=bool(row[2]),
                subject=row[3],
                sender_name=row[4],
                sender_address=row[5],
                sent_at=parse_time(row[6]),
                new_body_md=row[7] or "",
                signature_md=row[8] or "",
                quotes=tuple(quotes.get(mid, ())),
                thread_id=row[9],
                parent_id=row[10],
                copies=int(copies.get(mid, 0)),
                attachments=tuple(attachments.get(mid, ())),
                images=tuple(images.get(mid, {}).items()),
                source_thread_id=row[11],
                derived_from_mail_id=row[12],
                conversation_key=conversation_key(row[13]),
                excluded=mid in excluded,
            )
        )
    return out


def normalizer_versions(conn: sqlite3.Connection) -> dict[str, int]:
    """보고서에 남길 정규화 판(판별 메일 수)."""
    return {
        str(version): int(count)
        for version, count in conn.execute(
            "SELECT normalizer_version, COUNT(*) FROM mail_body GROUP BY normalizer_version ORDER BY 1"
        )
    }
