"""인용 조각의 대상과 색인 위치의 기준이 되는 글."""

import sqlite3
from collections.abc import Sequence
from typing import NamedTuple

from mailmgr.features.search.domain.rules import clean_text

QUOTE_LABEL = "인용(원본이 메일함에 없음)"


class QuoteBlock(NamedTuple):
    header: str
    body: str

    @property
    def text(self) -> str:
        return "\n".join(filter(None, self))


def quote_blocks(conn: sqlite3.Connection, mid: int | None = None) -> dict[int, list[QuoteBlock]]:
    """복원 메일을 인용한 적격 메일 중 보낸 시각·메일 번호가 가장 앞선 블록을 고른다."""
    scope = " AND b.mail_id=?" if mid is not None else ""
    rows = conn.execute(
        "SELECT b.mail_id,b.quote_header,b.text_md FROM body_block b"  # noqa: S608 - 범위 조건은 고정 문자열
        " JOIN mail m ON m.id=b.mail_id JOIN mail_status s ON s.mail_id=b.mail_id"
        " WHERE b.kind='quote' AND m.is_restored=0 AND s.state IN ('indexed','record_only')"
        " AND (b.quoted_mail_id IS NULL OR ("
        " EXISTS(SELECT 1 FROM mail r WHERE r.id=b.quoted_mail_id AND r.is_restored=1)"
        " AND NOT EXISTS(SELECT 1 FROM body_block earlier"
        " JOIN mail carrier ON carrier.id=earlier.mail_id"
        " JOIN mail_status cs ON cs.mail_id=carrier.id"
        " WHERE earlier.quoted_mail_id=b.quoted_mail_id AND earlier.kind='quote'"
        " AND carrier.is_restored=0 AND cs.state IN ('indexed','record_only')"
        " AND (carrier.sent_at IS NULL,COALESCE(carrier.sent_at,''),carrier.id,earlier.seq)"
        " < (m.sent_at IS NULL,COALESCE(m.sent_at,''),m.id,b.seq)"
        " )))" + scope + " ORDER BY b.mail_id,b.seq",
        () if mid is None else (mid,),
    )
    result: dict[int, list[QuoteBlock]] = {}
    for mail_id, header, text in rows:
        if body := clean_text(text):
            result.setdefault(mail_id, []).append(QuoteBlock(clean_text(header or ""), body))
    return result


def quote_text(blocks: Sequence[QuoteBlock]) -> str:
    return "\n\n".join(block.text for block in blocks)
