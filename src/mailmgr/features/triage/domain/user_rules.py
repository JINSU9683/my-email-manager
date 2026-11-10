"""사용자 등재 규칙. 저장소·웹·LLM에 의존하지 않는 검증과 매칭."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from mailmgr.features.triage.domain.rules import STATES, MailFacts

TEXT_KINDS = frozenset(
    {"sender", "recipient", "subject", "body", "subject_or_body", "attachment_name", "folder"}
)
BOOL_KINDS = frozenset({"only_me", "to_me", "cc_me", "has_attachment"})


def owner_recipient(kind: str, address: str | None, wanted: str, owners: set[str]) -> bool:
    """등재 규칙과 메일함이 공유하는 내 수신 주소 판정."""
    return kind == wanted and (address or "").lower() in owners


@dataclass(frozen=True)
class Condition:
    kind: str
    values: tuple[str, ...] = ()


@dataclass(frozen=True)
class UserRule:
    id: int
    name: str
    enabled: bool
    position: int
    conditions: tuple[Condition, ...]
    exceptions: tuple[Condition, ...]
    state: str


def validate_rule(rule: UserRule) -> None:
    if not 1 <= len(rule.name.strip()) <= 100 or rule.state not in STATES:
        raise ValueError("이름은 1~100자이고 동작은 등재·기록 전용·제외여야 합니다")
    if not rule.conditions or len(rule.conditions) > 12 or len(rule.exceptions) > 12:
        raise ValueError("조건은 1~12개, 예외는 최대 12개로 지정하세요")
    for c in (*rule.conditions, *rule.exceptions):
        if c.kind in BOOL_KINDS:
            if c.values:
                raise ValueError("체크 조건에는 값을 입력하지 마세요")
        elif c.kind in TEXT_KINDS:
            if not 1 <= len(c.values) <= 20 or any(not v.strip() or len(v) > 200 for v in c.values):
                raise ValueError("조건 값은 1~20개, 각각 빈칸 없이 200자 이내로 입력하세요")
        else:
            raise ValueError("지원하지 않는 조건 종류입니다")


def _condition(c: Condition, f: MailFacts) -> bool:
    boolean = {
        "only_me": f.only_owner,
        "to_me": f.to_owner,
        "cc_me": f.cc_owner,
        "has_attachment": f.has_attachments or bool(f.attachments),
    }
    if c.kind in boolean:
        return boolean[c.kind]
    texts = {
        "sender": (f.sender_name or "", f.sender_address or ""),
        "recipient": f.recipient_text,
        "subject": (f.subject or "",),
        "body": (f.body_md,),
        "subject_or_body": (f.subject or "", f.body_md),
        "attachment_name": tuple(f.attachments),
        "folder": f.folders,
    }.get(c.kind, ())
    return any(v.strip().casefold() in t.casefold() for v in c.values for t in texts)


def matches(rule: UserRule, facts: MailFacts) -> bool:
    return (
        bool(rule.conditions)
        and all(_condition(c, facts) for c in rule.conditions)
        and not any(_condition(c, facts) for c in rule.exceptions)
    )


def first_rule(rules: Iterable[UserRule], facts: MailFacts) -> UserRule | None:
    return next((r for r in rules if r.enabled and matches(r, facts)), None)
