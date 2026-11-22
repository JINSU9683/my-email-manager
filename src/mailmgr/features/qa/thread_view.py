"""스레드 보기 공용: 메인 thread_status와 읽기·탐색의 스레드 도구가 함께 쓰는 카드 항목 검증과 안내 글."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from mailmgr.core.markdown.excerpt import find_excerpt, source_line
from mailmgr.features.qa.ports import CardItem, Deps, MailRow, ThreadStatus

SUMMARY_CHARS = 100  # 스레드 상태의 안내용 요약 길이
CARD_ROLES = {
    "request": "요청",
    "answer": "답",
    "decision": "결정",
    "report": "보고",
    "ack": "확인",
    "notice": "알림",
    "forward": "전달",
}
CARD_ITEM_LABELS = {"decision": "결정", "change": "변경", "result": "결과", "action": "요청"}
MAX_PARTICIPANTS = 10


def day(value: str | None) -> str:
    """UTC ISO 시각을 PC 현지 날짜로. 읽을 수 없으면 앞 10자."""
    if not value:
        return "?"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return value[:10]


def period(first: str | None, last: str | None) -> str:
    start, end = day(first), day(last)
    return start if start == end else f"{start}~{end}"


def brief(text: str | None) -> str:
    return " ".join((text or "").split())[:SUMMARY_CHARS]


def mail_guidance(status: ThreadStatus) -> dict[int, str]:
    guidance = {
        member.row.mail_id: f" 요약(안내용): {summary}"
        for member in status.members
        if (summary := brief(member.row.summary))
    }
    if status.card is not None:
        for mail_id, line, role in status.card.lines:
            if short := brief(line):
                role_label = f" · {CARD_ROLES[role]}" if role in CARD_ROLES else ""
                guidance[mail_id] = f"{role_label} · 한 줄(안내용): {short}"
    return guidance


@dataclass(frozen=True)
class VerifiedCardItem:
    row: MailRow
    body: str
    quote: str
    display: str
    kind: str


def card_items(deps: Deps, status: ThreadStatus, check_cancel: Callable[[], None]) -> list[VerifiedCardItem]:
    """카드 항목 중 원문 근거 문장이 그 메일 새 본문과 글자 비교를 통과한 것만, 오래된 메일부터."""
    if status.card is None:
        return []
    by_mail: dict[int, list[CardItem]] = {}
    for item in status.card.items:
        by_mail.setdefault(item.mail_id, []).append(item)
    verified = []
    for member in status.members:  # 오래된 메일의 항목부터 덜어낼 수 있게 모은다.
        items = by_mail.get(member.row.mail_id)
        if not items:
            continue
        check_cancel()
        mail = deps.read.mail_text(member.row.mail_id)
        if mail is None:
            continue
        body = mail.body if mail.new_body is None else mail.new_body
        for item in items:
            label = CARD_ITEM_LABELS.get(item.kind)
            quote = item.quote if find_excerpt(body, item.quote) else source_line(body, item.quote)
            if not label or quote is None:
                continue
            details = [f"담당 {brief(item.owner)}"] if item.owner else []
            if item.due:
                details.append(f"기한 {brief(item.due)}")
            guidance = f" ({', '.join([*details, '안내용'])})" if details else ""
            display = f'{label}(안내용): {" ".join(item.text.split())[:120]} — 원문: "{quote}"{guidance}'
            verified.append(VerifiedCardItem(mail.row, body, quote, display, item.kind))
    return verified


def participants_text(people: tuple[str, ...]) -> str:
    shown = ", ".join(people[:MAX_PARTICIPANTS])
    if len(people) > MAX_PARTICIPANTS:
        shown += f" 외 {len(people) - MAX_PARTICIPANTS}명"
    return shown or "없음"
