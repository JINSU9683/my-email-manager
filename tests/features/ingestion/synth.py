"""합성 메일: 실제 메일 없이 규칙을 시험하려고 속성 묶음을 직접 만든다."""

from __future__ import annotations

import hashlib
import struct
from datetime import UTC, datetime, timedelta

from mailmgr.features.ingestion.capture import Captured, Capturer, CopyRef, Scan, copy_ref_from_bag
from mailmgr.features.ingestion.domain.props import (
    PR_ATTACH_METHOD,
    PR_CLIENT_SUBMIT_TIME,
    PR_CONVERSATION_INDEX,
    PR_DISPLAY_NAME,
    PR_HTML,
    PR_IN_REPLY_TO,
    PR_INTERNET_CPID,
    PR_INTERNET_MESSAGE_ID,
    PR_LAST_MODIFICATION_TIME,
    PR_RECIPIENT_TYPE,
    PR_SEARCH_KEY,
    PR_SENDER_NAME,
    PR_SENDER_SMTP,
    PR_SMTP_ADDRESS,
    PR_SUBJECT,
    PT_BINARY,
    PT_LONG,
    PT_SYSTIME,
    PT_UNICODE,
    AttachmentBag,
    MessageBag,
    Prop,
)

BASE = datetime(2026, 3, 2, 0, 0, tzinfo=UTC)


def u(s: str) -> Prop:
    return Prop(PT_UNICODE, s.encode("utf-16-le"))


def t(dt: datetime) -> Prop:
    ticks = int((dt - datetime(1601, 1, 1, tzinfo=UTC)).total_seconds() * 10_000_000)
    return Prop(PT_SYSTIME, struct.pack("<Q", ticks))


def ci_root(seed: str) -> str:
    return "01" + hashlib.sha256(seed.encode()).hexdigest()[:42]


def ci_child(parent: str, n: int) -> str:
    return parent + f"{n:010x}"


def mail(
    key: str,
    *,
    subject: str,
    sender: tuple[str, str],
    to: list[tuple[str, str]],
    minutes: int,
    html: str,
    ci: str | None = None,
    in_reply_to: str | None = None,
    attachments: list[AttachmentBag] | None = None,
) -> MessageBag:
    sent = BASE + timedelta(minutes=minutes)
    props = {
        PR_SUBJECT: u(subject),
        PR_SENDER_NAME: u(sender[0]),
        PR_SENDER_SMTP: u(sender[1]),
        PR_CLIENT_SUBMIT_TIME: t(sent),
        PR_LAST_MODIFICATION_TIME: t(sent),
        PR_INTERNET_MESSAGE_ID: u(f"<{key}@example.test>"),
        PR_SEARCH_KEY: Prop(PT_BINARY, hashlib.md5(key.encode()).digest()),  # noqa: S324 - 시험용 식별자
        PR_HTML: Prop(PT_BINARY, html.encode("utf-8")),
        PR_INTERNET_CPID: Prop(PT_LONG, struct.pack("<i", 65001)),
    }
    if ci:
        props[PR_CONVERSATION_INDEX] = Prop(PT_BINARY, bytes.fromhex(ci))
    if in_reply_to:
        props[PR_IN_REPLY_TO] = u(f"<{in_reply_to}@example.test>")
    recips = [
        {PR_RECIPIENT_TYPE: Prop(PT_LONG, struct.pack("<i", 1)), PR_DISPLAY_NAME: u(n), PR_SMTP_ADDRESS: u(a)}
        for n, a in to
    ]
    return MessageBag(props=props, recipients=recips, attachments=attachments or [])


def embedded_attachment(inner: MessageBag) -> AttachmentBag:
    return AttachmentBag(
        props={PR_ATTACH_METHOD: Prop(PT_LONG, struct.pack("<i", 5))}, size=0, embedded=inner
    )


def html_reply(new: str, quoted: list[tuple[str, str, str, str]]) -> str:
    """새 본문 + Outlook 회신 머리 블록으로 이어진 인용. quoted: (보낸 사람 이름, 주소, 한국어 날짜, 제목,
    ...)"""
    parts = [f"<html><body><div class=WordSection1><p>{new}</p>"]
    for name, addr, date, rest in quoted:
        subject, body = rest.split("\n", 1)
        parts.append(
            '<div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0cm 0cm 0cm">'
            f"<p><b>보낸 사람:</b> {name} &lt;{addr}&gt;<br><b>보낸 날짜:</b> {date}<br>"
            f"<b>받는 사람:</b> 누군가 &lt;x@example.test&gt;<br><b>제목:</b> {subject}</p></div>"
        )
        parts.extend(f"<p>{line}</p>" for line in body.splitlines())
    parts.append("</div></body></html>")
    return "".join(parts)


def put(cap: Capturer, scan: Scan, folder_id: int, bag: MessageBag, copy_key: str | None = None) -> int:
    ref: CopyRef = copy_ref_from_bag(bag, copy_key or bag.raw(PR_SEARCH_KEY).hex())  # type: ignore[union-attr]
    _, mail_id = cap.capture(scan, folder_id, ref, lambda: Captured("pst_props", bag, {}))
    assert mail_id is not None
    return mail_id


# 서명 경계의 머리 없는 인용(일반화 7c단계):
# 보낸 사람(가상인) 서명 뒤에 다른 사람의 서명 있는 글이 머리 없이 붙음
SIGNED_TAIL_HTML = (
    "<p>고 책임님, 출하 확인 건 공유드립니다.</p>"
    "<table><tr><td>가상인 매니저</td></tr><tr><td>예시모빌리티㈜ | 품질보증팀</td></tr>"
    "<tr><td>sender@example.test</td></tr></table>"
    "<p>확인했습니다. 다음 주에 다시 보겠습니다.</p><p>다른이 드림</p><p>예시모빌리티㈜ 시험팀</p>"
)
SIGNED_TAIL_SENDER = ("가상인", "sender@example.test")
