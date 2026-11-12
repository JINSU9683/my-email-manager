"""메일 읽기 계약. 원본 저장 방식과 화면 구현은 이 계약 밖에 둔다."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class MailImage:
    blob_hash: str
    content_id: str | None = None
    location: str | None = None
    pict_index: int | None = None
    size: int = 0
    mime: str | None = None


@dataclass(frozen=True)
class MailAttachment:
    id: int
    filename: str
    size: int
    mime: str
    blob_hash: str | None
    embedded_mail_id: int | None = None
    is_mail: bool = False
    inline: bool = False


@dataclass(frozen=True)
class MailBody:
    source: str
    content: str
    charset: str | None = None
    images: tuple[MailImage, ...] = ()


@dataclass(frozen=True)
class MailFile:
    data: bytes
    filename: str
    mime: str


@dataclass(frozen=True)
class MailView:
    id: int
    subject: str
    sender_name: str | None
    sender_address: str | None
    sent_at: str | None
    received_at: str | None
    restored: bool
    body: MailBody
    recipients: tuple[dict[str, str | None], ...] = ()
    copies: tuple[dict[str, str | None], ...] = ()
    categories: tuple[str, ...] = ()
    attachments: tuple[MailAttachment, ...] = ()
    thread: tuple[dict[str, str | int | None], ...] = ()
    status: str | None = None
    new_body_md: str = ""
    document_month: str = ""
    # 복원 메일의 출처: 이 인용을 담은 실제 메일과 그 Outlook 위치(사본). 복원 메일이 아니면 비어 있다.
    quoted_by: tuple[dict[str, object], ...] = ()


class MailReadPort(Protocol):
    def read(self, mail_id: int) -> MailView | None: ...

    def file(self, mail_id: int, blob_hash: str, *, attachment_id: int | None = None) -> MailFile | None: ...

    def attached(self, mail_id: int, attachment_id: int) -> MailView | None: ...
