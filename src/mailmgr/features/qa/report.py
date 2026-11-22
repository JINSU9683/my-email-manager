"""읽은 원천의 표시와 원문 인용 등록."""

from collections.abc import Mapping

from mailmgr.features.qa.domain.ledger import Ledger
from mailmgr.features.qa.ports import Passage

SOURCE_LABELS = {
    "mail_header": "머리글",
    "mail_body": "본문",
    "quote": "인용부",
    "attachment_text": "첨부 글",
    "image_text": "이미지 글",
    "scan_text": "첨부 글",
}


def source_prefix(number: int, part: str, location: str) -> str:
    return f"[원천 {number}] ({SOURCE_LABELS[part]}) {location}"


def register_passage(ledger: Ledger, source: Passage, quote: str, header: Mapping[str, object]) -> int | None:
    return ledger.add_passage(
        source.row.mail_id,
        source.text,
        quote,
        header=header,
        owner_kind=source.owner_kind,
        part=source.part,
        attachment_id=source.attachment_id,
        blob_hash=source.blob_hash,
    )
