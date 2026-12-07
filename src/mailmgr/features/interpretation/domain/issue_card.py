"""이슈 단위 스레드 카드 모델, 변경 목록 해석, 시험 적용과 스레드 상태 계산(순수 규칙)."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from mailmgr.core.markdown.excerpt import compact_excerpt, matched_excerpt, quote_matches
from mailmgr.features.interpretation.domain.thread_card import (
    LINE_CHARS,
    ROLES,
    SUMMARY_CHARS,
    Line,
    Member,
    sanitize,
)

ISSUE_FORMAT = 2
TITLE_CHARS = 80
JUDGMENT_CHARS = 300
ITEM_TEXT_CHARS = 200
QUOTE_MAX = 200
FACT_CAP_CHARS = 300
FACT_CAP_MAX = 5

ISSUE_STATUSES = ("open", "resolved", "deferred", "cancelled")
ACTIVE_ISSUE_STATUSES = ("open", "deferred")
CLOSING_ISSUE_STATUSES = ("resolved", "cancelled", "deferred")
ITEM_KINDS = ("decision", "action", "open_point", "fact")
ACTION_STATES = ("open", "done", "cancelled", "unknown")
ACTION_END_STATES = ("done", "cancelled", "unknown")
OPEN_POINT_STATES = ("open", "resolved", "cancelled")
OPEN_POINT_END_STATES = ("resolved", "cancelled")
DIRECTIONS = ("mine", "waiting", "others")
EVENT_TYPES = ("request", "decision", "fact", "done")
DONE_RESULTS = ("done", "cancelled")

_ISSUE_REF = re.compile(r"^I([1-9]\d*)$")
_ITEM_REF = re.compile(r"^I([1-9]\d*)-([1-9]\d*)$")
_IMAGE_LINK = re.compile(r"!\[[^\]]*\]\([^\n]*?\)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BRACKETED_TAG = re.compile(r"\([^)]*\)|\[[^\]]*\]|（[^）]*）|<[^>]*>")
_OWNER_SPLIT = re.compile(r"[,;/·&]+|\s+및\s+")
_KR_HONORIFICS = ("님", "씨")
_KR_TITLES = (
    "책임연구원",
    "선임연구원",
    "수석연구원",
    "전임연구원",
    "부사장",
    "담당자",
    "연구원",
    "본부장",
    "센터장",
    "그룹장",
    "파트장",
    "매니저",
    "팀장",
    "실장",
    "책임",
    "선임",
    "수석",
    "전임",
    "주임",
    "사원",
    "대리",
    "과장",
    "차장",
    "부장",
    "상무",
    "전무",
    "이사",
    "사장",
    "대표",
    "위원",
    "박사",
    "교수",
    "선생",
    "프로",
    "담당",
)
_EN_TITLES = frozenset({"mr", "mrs", "ms", "dr", "prof", "manager", "lead", "director"})


def fact_cap(member: Member) -> int:
    """새 본문(서명·이미지 링크·공백 제외) 글자 수에 비례하는 메일별 fact 상한."""
    cleaned = _IMAGE_LINK.sub("", member.body)
    chars = len("".join(cleaned.split()))
    if chars <= 0:
        return 1
    return min(FACT_CAP_MAX, max(1, math.ceil(chars / FACT_CAP_CHARS)))


def _extract_emails(text: str) -> tuple[str, ...]:
    return tuple(m.group(0).casefold() for m in _EMAIL_RE.finditer(text))


def _normalize_person_name(raw: str) -> str:
    """이름 대조용 정규화: 이메일·부서 괄호·직급·호칭·공백을 떼고 소문자화한다."""
    s = _BRACKETED_TAG.sub(" ", raw)
    s = _EMAIL_RE.sub(" ", s)
    s = s.split("/", 1)[0]
    tokens = [t for t in re.split(r"[\s.]+", s.strip()) if t]
    while tokens and tokens[0].casefold() in _EN_TITLES:
        tokens.pop(0)
    while tokens and tokens[-1].casefold() in _EN_TITLES:
        tokens.pop()
    joined = "".join(tokens).casefold()
    changed = True
    while changed and len(joined) > 2:
        changed = False
        for suf in _KR_HONORIFICS:
            if joined.endswith(suf) and len(joined) - len(suf) >= 2:
                joined = joined[: -len(suf)]
                changed = True
                break
        if changed:
            continue
        for title in _KR_TITLES:
            if joined.endswith(title) and len(joined) - len(title) >= 2:
                joined = joined[: -len(title)]
                changed = True
                break
    return joined


def _collect_owner_identity(
    members: Mapping[int, Member],
    owner_names: Collection[str],
    owner_addresses: Collection[str],
) -> tuple[set[str], set[str]]:
    known_addrs = {a.strip().casefold() for a in owner_addresses if a and a.strip()}
    known_names = {n for raw in owner_names if (n := _normalize_person_name(raw))}
    for member in members.values():
        if member.mine and member.sender:
            known_addrs.update(_extract_emails(member.sender))
            norm = _normalize_person_name(member.sender)
            if norm:
                known_names.add(norm)
    for member in members.values():
        for person in (member.sender, *member.recipients):
            if not person:
                continue
            if any(addr in known_addrs for addr in _extract_emails(person)):
                norm = _normalize_person_name(person)
                if norm:
                    known_names.add(norm)
    return known_names, known_addrs


def _owner_matches_user(owner: str, known_names: set[str], known_addrs: set[str]) -> bool:
    if any(addr in known_addrs for addr in _extract_emails(owner)):
        return True
    if not known_names:
        return False
    whole = _normalize_person_name(owner)
    if whole and whole in known_names:
        return True
    for part in _OWNER_SPLIT.split(owner):
        norm = _normalize_person_name(part)
        if norm and norm in known_names:
            return True
    return False


def _resolve_direction(
    owner: str,
    model_direction: str,
    ev_member: Member,
    known_names: set[str],
    known_addrs: set[str],
) -> str:
    if not owner:
        return model_direction
    if not known_names and not known_addrs and not ev_member.mine:
        return model_direction
    if _owner_matches_user(owner, known_names, known_addrs):
        return "mine"
    if ev_member.mine:
        return "waiting"
    return "others"


@dataclass(frozen=True)
class Evidence:
    n: int
    quote: str


@dataclass(frozen=True)
class History:
    status: str
    reason: str
    evidence: Evidence
    at: str


@dataclass(frozen=True)
class IssueItem:
    no: int
    kind: str
    text: str
    evidence: Evidence
    owner: str = ""
    due: str = ""
    direction: str = ""
    state: str = ""
    state_evidence: Evidence | None = None
    replaces: tuple[int, int] | None = None


@dataclass(frozen=True)
class Issue:
    no: int
    title: str
    status: str
    judgment: str
    evidence: Evidence
    opened_n: int
    history: tuple[History, ...]
    items: tuple[IssueItem, ...]


@dataclass(frozen=True)
class IssueCard:
    summary: str
    issues: tuple[Issue, ...]
    links: frozenset[tuple[int, int]]


@dataclass(frozen=True)
class MailEvent:
    id: str
    mail_n: int
    type: str
    text: str
    quote: str
    owner: str = ""
    due: str = ""
    existing: str = ""
    target: str = ""
    result: str = ""


@dataclass(frozen=True)
class AppliedSrc:
    event_id: str
    op: str
    item_kind: str = ""
    item_key: tuple[int, int] | None = None
    item_state: str = ""


@dataclass(frozen=True)
class UnreflectedEvent:
    event: MailEvent
    reason: str


@dataclass(frozen=True)
class Payload:
    summary: str
    mails: tuple[Line, ...]
    changes: tuple[Mapping[str, Any], ...]
    events: tuple[MailEvent, ...] = ()
    existing_updates: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Correction:
    index: int
    kind: str  # 'line' | 'mail'


@dataclass(frozen=True)
class ClosedOpenItems:
    issue_no: int
    status: str
    items: tuple[str, ...]


@dataclass(frozen=True)
class ChangeError:
    index: int
    reason: str
    cause_index: int | None = None
    mail: Any = None
    quote: Any = None
    item_index: int | None = None
    cause_item_index: int | None = None

    @property
    def location(self) -> str:
        if self.item_index is not None:
            return f"changes[{self.index}].items[{self.item_index}]"
        return f"changes[{self.index}]"


@dataclass(frozen=True)
class Simulation:
    card: IssueCard
    errors: tuple[ChangeError, ...]
    applied: int
    corrections: tuple[Correction, ...] = ()
    temp_refs: tuple[tuple[str, str], ...] = ()
    ignored: int = 0
    duplicate_ignored: int = 0
    fact_cap_ignored: int = 0
    direction_overrides: int = 0
    auto_completed: int = 0
    close_reordered: int = 0
    closed_issues: tuple[int, ...] = ()
    applied_srcs: tuple[AppliedSrc, ...] = ()


def _parse_mail_events(raw_events: Any, mail_n: int, seen_ids: set[str]) -> list[MailEvent]:
    if not isinstance(raw_events, list):
        return []
    out: list[MailEvent] = []
    for seq, row in enumerate(raw_events, 1):
        if not isinstance(row, Mapping):
            continue
        raw_type = row.get("type")
        if not isinstance(raw_type, str) or raw_type not in EVENT_TYPES:
            continue
        raw_text = row.get("text")
        text = sanitize(raw_text, ITEM_TEXT_CHARS) if isinstance(raw_text, str) else ""
        if not text:
            continue
        raw_id = row.get("id")
        ev_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else f"{mail_n}-{seq}"
        if ev_id in seen_ids:
            continue
        seen_ids.add(ev_id)
        raw_quote = row.get("quote")
        quote = sanitize(raw_quote, QUOTE_MAX) if isinstance(raw_quote, str) else ""
        raw_owner = row.get("owner")
        owner = sanitize(raw_owner, ITEM_TEXT_CHARS) if isinstance(raw_owner, str) else ""
        raw_due = row.get("due")
        due = sanitize(raw_due, ITEM_TEXT_CHARS) if isinstance(raw_due, str) else ""
        raw_existing = row.get("existing")
        existing = raw_existing.strip() if isinstance(raw_existing, str) else ""
        raw_target = row.get("target")
        target = raw_target.strip() if isinstance(raw_target, str) else ""
        raw_result = row.get("result")
        if raw_type == "done":
            result = (
                raw_result.strip()
                if isinstance(raw_result, str) and raw_result.strip() in DONE_RESULTS
                else "done"
            )
        else:
            result = ""
        out.append(
            MailEvent(
                ev_id,
                mail_n,
                raw_type,
                text,
                quote,
                owner=owner,
                due=due,
                existing=existing,
                target=target,
                result=result,
            )
        )
    return out


def _collect_existing_updates(raw: Mapping[str, Any], *, scan_mails: bool) -> tuple[tuple[str, str], ...]:
    pairs: dict[str, str] = {}
    raw_existing = raw.get("existing")
    if isinstance(raw_existing, Mapping):
        for k, v in raw_existing.items():
            if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip():
                pairs[k.strip()] = v.strip()
    elif isinstance(raw_existing, list):
        for item in raw_existing:
            if isinstance(item, Mapping):
                eid = item.get("id")
                eref = item.get("existing")
                if isinstance(eid, str) and eid.strip() and isinstance(eref, str) and eref.strip():
                    pairs[eid.strip()] = eref.strip()
    raw_top_events = raw.get("events")
    if isinstance(raw_top_events, list):
        for item in raw_top_events:
            if isinstance(item, Mapping):
                eid = item.get("id")
                eref = item.get("existing")
                if isinstance(eid, str) and eid.strip() and isinstance(eref, str) and eref.strip():
                    pairs[eid.strip()] = eref.strip()
    if scan_mails and isinstance(raw.get("mails"), list):
        for mrow in raw["mails"]:
            if isinstance(mrow, Mapping) and isinstance(mrow.get("events"), list):
                for item in mrow["events"]:
                    if isinstance(item, Mapping):
                        eid = item.get("id")
                        eref = item.get("existing")
                        if isinstance(eid, str) and eid.strip() and isinstance(eref, str) and eref.strip():
                            pairs[eid.strip()] = eref.strip()
    return tuple(pairs.items())


def parse_payload(data: Any, new_ns: Collection[int]) -> Payload:
    """모델 출력(JSON 글 또는 dict)을 검사해 Payload로 바꾼다. 형식 오류·새 메일 누락은 ValueError."""
    raw: Any = data
    if isinstance(data, str):
        try:
            raw = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ValueError("issue_json") from exc
    if not isinstance(raw, Mapping):
        raise ValueError("issue_json")
    raw_summary = raw.get("summary")
    if not isinstance(raw_summary, str):
        raise ValueError("issue_summary")
    summary = sanitize(raw_summary, SUMMARY_CHARS)
    if not summary:
        raise ValueError("issue_summary")

    expected = set(new_ns)
    raw_mails = raw.get("mails")
    lines: list[Line] = []
    events: list[MailEvent] = []
    seen_event_ids: set[str] = set()
    if expected:
        if not isinstance(raw_mails, list):
            raise ValueError("issue_mails")
        seen: set[int] = set()
        for row in raw_mails:
            if not isinstance(row, Mapping):
                raise ValueError("issue_mails")
            n = row.get("n")
            raw_line = row.get("line")
            if type(n) is not int or not isinstance(raw_line, str):
                raise ValueError("issue_mails")
            if n not in expected:
                continue
            if n in seen:
                raise ValueError("issue_duplicate_mail_line")
            line = sanitize(raw_line, LINE_CHARS)
            if not line:
                raise ValueError("issue_mail_line")
            raw_role = row.get("role")
            role = raw_role if isinstance(raw_role, str) and raw_role in ROLES else "other"
            seen.add(n)
            lines.append(Line(n, line, role))
            events.extend(_parse_mail_events(row.get("events"), n, seen_event_ids))
        if seen != expected:
            raise ValueError("issue_missing_mail_line")
        lines.sort(key=lambda item: item.n)
    elif raw_mails is not None and not isinstance(raw_mails, list):
        raise ValueError("issue_mails")

    raw_changes = raw.get("changes")
    if not isinstance(raw_changes, list) or not all(isinstance(row, Mapping) for row in raw_changes):
        raise ValueError("issue_changes")
    existing_updates = _collect_existing_updates(raw, scan_mails=not expected)
    return Payload(summary, tuple(lines), tuple(raw_changes), tuple(events), existing_updates)


class _OpError(Exception):
    def __init__(
        self,
        reason: str,
        *,
        cause_index: int | None = None,
        cause_item_index: int | None = None,
        mail: Any = None,
        quote: Any = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.cause_index = cause_index
        self.cause_item_index = cause_item_index
        self.mail = mail
        self.quote = quote


@dataclass
class _WorkIssue:
    no: int
    title: str
    status: str
    judgment: str
    evidence: Evidence
    opened_n: int
    history: list[History]
    items: dict[int, IssueItem]


def _check_evidence(
    row: Mapping[str, Any],
    members: Mapping[int, Member],
    allowed: set[int],
    *,
    change_idx: int,
    corrections: list[Correction],
    mail_key: str = "mail",
    quote_key: str = "quote",
) -> tuple[Evidence, str]:
    n = row.get(mail_key)
    raw_quote = row.get(quote_key)
    if type(n) is not int or n not in allowed or n not in members:
        raise _OpError("허용되지 않은 메일 번호", mail=n, quote=raw_quote)
    if not isinstance(raw_quote, str) or not raw_quote.strip():
        raise _OpError("근거 인용이 비어 있다", mail=n, quote=raw_quote)
    if len(raw_quote.strip()) > QUOTE_MAX:
        raise _OpError("근거 인용이 200자를 넘는다", mail=n, quote=raw_quote)
    quote = sanitize(raw_quote, QUOTE_MAX)
    if not quote:
        raise _OpError("근거 인용이 비어 있다", mail=n, quote=raw_quote)
    if quote_matches(members[n].source, quote):
        return Evidence(n, quote), members[n].at
    matched = matched_excerpt(members[n].source, quote)
    if matched is not None and len(matched) <= QUOTE_MAX:
        fixed_line = sanitize(matched, QUOTE_MAX)
        if fixed_line:
            corrections.append(Correction(change_idx, "line"))
            return Evidence(n, fixed_line), members[n].at
    hits = [
        cand
        for cand in sorted(allowed)
        if cand != n and cand in members and quote_matches(members[cand].source, quote)
    ]
    if len(hits) == 1:
        fixed_n = hits[0]
        corrections.append(Correction(change_idx, "mail"))
        return Evidence(fixed_n, quote), members[fixed_n].at
    raise _OpError("근거 인용이 메일 새 본문과 맞지 않는다", mail=n, quote=raw_quote)


def _check_temp_ref(
    raw: Any,
    temp_issues: Mapping[str, int],
    temp_items: Mapping[str, tuple[int, int]],
    failed_refs: Mapping[str, tuple[int, int | None]],
    used_local: set[str],
) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise _OpError("임시 번호 형식이 잘못되었다")
    ref = raw.strip()
    if _ISSUE_REF.match(ref) or _ITEM_REF.match(ref):
        raise _OpError("임시 번호는 정식 번호(I…)와 겹칠 수 없다")
    if ref in temp_issues or ref in temp_items or ref in failed_refs or ref in used_local:
        raise _OpError("중복된 임시 번호")
    return ref


def _resolve_issue(
    raw: Any,
    issues: Mapping[int, _WorkIssue],
    temp_issues: Mapping[str, int],
    failed_refs: Mapping[str, tuple[int, int | None]],
) -> int:
    if not isinstance(raw, str) or not raw.strip():
        raise _OpError("이슈 번호가 비어 있다")
    ref = raw.strip()
    if ref in failed_refs:
        c_idx, c_item = failed_refs[ref]
        raise _OpError(
            "앞 변경 실패: 참조한 이슈를 만들지 못했다",
            cause_index=c_idx,
            cause_item_index=c_item,
        )
    if ref in temp_issues:
        return temp_issues[ref]
    match = _ISSUE_REF.match(ref)
    if not match:
        raise _OpError("잘못된 이슈 번호")
    no = int(match.group(1))
    if no not in issues:
        raise _OpError("없는 이슈 번호")
    return no


def _resolve_item(
    raw: Any,
    issues: Mapping[int, _WorkIssue],
    temp_items: Mapping[str, tuple[int, int]],
    failed_refs: Mapping[str, tuple[int, int | None]],
) -> tuple[int, int]:
    if not isinstance(raw, str) or not raw.strip():
        raise _OpError("항목 번호가 비어 있다")
    ref = raw.strip()
    if ref in failed_refs:
        c_idx, c_item = failed_refs[ref]
        raise _OpError(
            "앞 변경 실패: 참조한 항목을 만들지 못했다",
            cause_index=c_idx,
            cause_item_index=c_item,
        )
    if ref in temp_items:
        return temp_items[ref]
    match = _ITEM_REF.match(ref)
    if not match:
        raise _OpError("잘못된 항목 번호")
    ino, item_no = int(match.group(1)), int(match.group(2))
    if ino not in issues or item_no not in issues[ino].items:
        raise _OpError("없는 항목 번호")
    return ino, item_no


def _parse_item_spec(
    row: Mapping[str, Any],
    item_no: int,
    members: Mapping[int, Member],
    allowed: set[int],
    issues: Mapping[int, _WorkIssue],
    temp_items: Mapping[str, tuple[int, int]],
    failed_refs: Mapping[str, tuple[int, int | None]],
    local_items: Mapping[tuple[int, int], IssueItem],
    *,
    change_idx: int,
    corrections: list[Correction],
    known_names: set[str],
    known_addrs: set[str],
) -> tuple[IssueItem, tuple[int, int] | None, bool]:
    kind = row.get("kind")
    if not isinstance(kind, str) or kind not in ITEM_KINDS:
        raise _OpError("허용되지 않은 항목 종류")
    raw_text = row.get("text")
    if not isinstance(raw_text, str):
        raise _OpError("항목 글이 비어 있다")
    text = sanitize(raw_text, ITEM_TEXT_CHARS)
    if not text:
        raise _OpError("항목 글이 비어 있다")
    ev, _ = _check_evidence(row, members, allowed, change_idx=change_idx, corrections=corrections)

    owner = due = direction = state = ""
    state_ev: Evidence | None = None
    dir_overridden = False
    if kind == "action":
        raw_owner = "" if row.get("owner") is None else row.get("owner")
        raw_due = "" if row.get("due") is None else row.get("due")
        raw_dir = "" if row.get("direction") is None else row.get("direction")
        if not isinstance(raw_owner, str) or not isinstance(raw_due, str) or not isinstance(raw_dir, str):
            raise _OpError("할 일 추가 칸 형식이 잘못되었다")
        if raw_dir and raw_dir not in DIRECTIONS:
            raise _OpError("허용되지 않은 할 일 방향")
        owner = sanitize(raw_owner, ITEM_TEXT_CHARS)
        due = sanitize(raw_due, ITEM_TEXT_CHARS)
        direction = _resolve_direction(owner, raw_dir, members[ev.n], known_names, known_addrs)
        dir_overridden = direction != raw_dir
        raw_state_val = row.get("status") if row.get("status") is not None else row.get("state")
        raw_state = "open" if raw_state_val is None or raw_state_val == "" else raw_state_val
        if not isinstance(raw_state, str) or raw_state not in ACTION_STATES:
            raise _OpError("허용되지 않은 할 일 상태")
        state = raw_state
        if state != "open":
            state_ev = ev
    elif kind == "open_point":
        raw_state_val = row.get("status") if row.get("status") is not None else row.get("state")
        raw_state = "open" if raw_state_val is None or raw_state_val == "" else raw_state_val
        if not isinstance(raw_state, str) or raw_state not in OPEN_POINT_STATES:
            raise _OpError("허용되지 않은 미결 상태")
        state = raw_state
        if state != "open":
            state_ev = ev

    replaces: tuple[int, int] | None = None
    raw_replaces = row.get("replaces")
    if raw_replaces is not None and raw_replaces != "":
        target_key = _resolve_item(raw_replaces, issues, temp_items, failed_refs)
        target_item = local_items.get(target_key) or issues[target_key[0]].items[target_key[1]]
        if target_item.kind != kind:
            raise _OpError("대체 대상 항목의 종류가 다르다")
        replaces = target_key

    item = IssueItem(
        no=item_no,
        kind=kind,
        text=text,
        evidence=ev,
        owner=owner,
        due=due,
        direction=direction,
        state=state,
        state_evidence=state_ev,
        replaces=replaces,
    )
    return item, replaces, dir_overridden


def _collect_refs(change: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    ref = change.get("ref")
    if isinstance(ref, str) and ref.strip():
        refs.append(ref.strip())
    if change.get("op") == "add_issue" and isinstance(change.get("items"), list):
        for item in change["items"]:
            if isinstance(item, Mapping):
                iref = item.get("ref")
                if isinstance(iref, str) and iref.strip():
                    refs.append(iref.strip())
    return refs


def _open_item_refs(ino: int, items: Iterable[IssueItem]) -> list[str]:
    return [f"I{ino}-{it.no}" for it in items if it.kind in ("action", "open_point") and it.state == "open"]


def closed_issues_with_open_items(
    card: IssueCard, closed_nos: Collection[int]
) -> tuple[ClosedOpenItems, ...]:
    """이번 묶음에서 resolved·cancelled로 닫혔는데 열린 action·open_point가 남은 이슈 목록."""
    closed_set = set(closed_nos)
    out: list[ClosedOpenItems] = []
    for issue in card.issues:
        if issue.no not in closed_set or issue.status not in ("resolved", "cancelled"):
            continue
        open_refs = tuple(_open_item_refs(issue.no, issue.items))
        if open_refs:
            out.append(ClosedOpenItems(issue.no, issue.status, open_refs))
    return tuple(out)


def filter_valid_changes(
    changes: Sequence[Mapping[str, Any]], errors: Sequence[ChangeError]
) -> tuple[Mapping[str, Any], ...]:
    """1차 변경 목록에서 실패한 변경과 중첩 실패 항목만 걸러 통과분을 남긴다."""
    top_failed = {err.index for err in errors if err.item_index is None}
    nested_failed: dict[int, set[int]] = {}
    for err in errors:
        if err.item_index is not None:
            nested_failed.setdefault(err.index, set()).add(err.item_index)
    out: list[Mapping[str, Any]] = []
    for idx, change in enumerate(changes):
        if idx in top_failed:
            continue
        if idx in nested_failed and isinstance(change, Mapping) and isinstance(change.get("items"), list):
            row = dict(change)
            bad = nested_failed[idx]
            row["items"] = [item for j, item in enumerate(change["items"]) if j not in bad]
            out.append(row)
        else:
            out.append(change)
    return tuple(out)


def _find_duplicate_item(items: Iterable[IssueItem], cand: IssueItem) -> IssueItem | None:
    cand_quote = compact_excerpt(cand.evidence.quote)
    for existing in items:
        if (
            existing.kind == cand.kind
            and existing.evidence.n == cand.evidence.n
            and compact_excerpt(existing.evidence.quote) == cand_quote
        ):
            return existing
    return None


def _find_duplicate_issue(
    issues: Mapping[int, _WorkIssue], first_issue_nos: Collection[int], title: str, ev: Evidence
) -> _WorkIssue | None:
    norm_title = compact_excerpt(title)
    norm_quote = compact_excerpt(ev.quote)
    for no in sorted(first_issue_nos):
        work = issues.get(no)
        if work is None:
            continue
        if (
            compact_excerpt(work.title) == norm_title
            and work.evidence.n == ev.n
            and compact_excerpt(work.evidence.quote) == norm_quote
        ):
            return work
    return None


def _parse_src(row: Mapping[str, Any]) -> tuple[str, ...]:
    raw_src = row.get("src")
    if isinstance(raw_src, list):
        return tuple(s.strip() for s in raw_src if isinstance(s, str) and s.strip())
    if isinstance(raw_src, str) and raw_src.strip():
        return (raw_src.strip(),)
    return ()


def filter_valid_events(
    events: Sequence[MailEvent], members: Mapping[int, Member]
) -> tuple[tuple[MailEvent, ...], tuple[MailEvent, ...]]:
    """사건 인용을 원문과 대조(quote_matches·줄 보정)해 유효 사건과 제외 사건으로 나눈다."""
    valid: list[MailEvent] = []
    bad: list[MailEvent] = []
    for ev in events:
        member = members.get(ev.mail_n)
        if member is None or not ev.quote:
            bad.append(ev)
            continue
        if quote_matches(member.source, ev.quote):
            valid.append(ev)
            continue
        matched = matched_excerpt(member.source, ev.quote)
        if matched is not None and len(matched) <= QUOTE_MAX:
            fixed = sanitize(matched, QUOTE_MAX)
            if fixed:
                valid.append(replace(ev, quote=fixed))
                continue
        bad.append(ev)
    return tuple(valid), tuple(bad)


def cap_fact_events(
    events: Sequence[MailEvent], members: Mapping[int, Member]
) -> tuple[tuple[MailEvent, ...], tuple[MailEvent, ...]]:
    """메일별 fact 상한을 넘는 fact 사건을 대조 대상에서 제외한다."""
    kept: list[MailEvent] = []
    capped: list[MailEvent] = []
    counts: dict[int, int] = {}
    for ev in events:
        if ev.type != "fact":
            kept.append(ev)
            continue
        member = members.get(ev.mail_n)
        limit = fact_cap(member) if member is not None else FACT_CAP_MAX
        cur = counts.get(ev.mail_n, 0)
        if cur >= limit:
            capped.append(ev)
            continue
        counts[ev.mail_n] = cur + 1
        kept.append(ev)
    return tuple(kept), tuple(capped)


def _resolve_done_targets(
    target: str,
    issues: Mapping[int, _WorkIssue],
    temp_map: Mapping[str, str],
    applied_srcs: Sequence[AppliedSrc],
) -> list[tuple[int, int]]:
    if not target:
        return []
    mapped = temp_map.get(target, target)
    match = _ITEM_REF.match(mapped)
    if match:
        ino, item_no = int(match.group(1)), int(match.group(2))
        if ino in issues and item_no in issues[ino].items:
            return [(ino, item_no)]
        return []
    keys: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for src in applied_srcs:
        if (
            src.event_id == target
            and src.op == "add_item"
            and src.item_kind in ("action", "open_point")
            and src.item_key is not None
            and src.item_key not in seen
        ):
            ino, item_no = src.item_key
            if ino in issues and item_no in issues[ino].items:
                seen.add(src.item_key)
                keys.append(src.item_key)
    return keys


def auto_complete_done_events(sim: Simulation, events: Sequence[MailEvent]) -> Simulation:
    """target이 있는 done 사건이 열린 action·open_point를 가리키면 코드가 set_item_status를 적용한다."""
    done_events = [ev for ev in events if ev.type == "done" and ev.target and ev.quote]
    if not done_events:
        return sim
    issues: dict[int, _WorkIssue] = {
        issue.no: _WorkIssue(
            no=issue.no,
            title=issue.title,
            status=issue.status,
            judgment=issue.judgment,
            evidence=issue.evidence,
            opened_n=issue.opened_n,
            history=list(issue.history),
            items={item.no: item for item in issue.items},
        )
        for issue in sim.card.issues
    }
    temp_map = dict(sim.temp_refs)
    closed_this_list = set(sim.closed_issues)
    applied_srcs = list(sim.applied_srcs)
    existing_done_srcs = {(src.event_id, src.item_key) for src in applied_srcs if src.op == "set_item_status"}
    auto_completed = 0

    for ev in done_events:
        target_keys = _resolve_done_targets(ev.target, issues, temp_map, applied_srcs)
        if not target_keys:
            continue
        for ino, item_no in target_keys:
            work = issues[ino]
            item = work.items[item_no]
            if item.kind not in ("action", "open_point"):
                continue
            desired = (
                "cancelled" if ev.result == "cancelled" else ("done" if item.kind == "action" else "resolved")
            )
            if item.state == desired:
                if (ev.id, (ino, item_no)) not in existing_done_srcs:
                    applied_srcs.append(
                        AppliedSrc(
                            ev.id,
                            "set_item_status",
                            item_kind=item.kind,
                            item_key=(ino, item_no),
                            item_state=desired,
                        )
                    )
                    existing_done_srcs.add((ev.id, (ino, item_no)))
                continue
            if item.state != "open":
                continue
            if work.status not in ACTIVE_ISSUE_STATUSES and ino not in closed_this_list:
                continue
            work.items[item_no] = replace(
                item,
                state=desired,
                state_evidence=Evidence(ev.mail_n, ev.quote),
            )
            applied_srcs.append(
                AppliedSrc(
                    ev.id,
                    "set_item_status",
                    item_kind=item.kind,
                    item_key=(ino, item_no),
                    item_state=desired,
                )
            )
            existing_done_srcs.add((ev.id, (ino, item_no)))
            auto_completed += 1

    if auto_completed == 0 and len(applied_srcs) == len(sim.applied_srcs):
        return sim
    result_issues = tuple(
        Issue(
            no=w.no,
            title=w.title,
            status=w.status,
            judgment=w.judgment,
            evidence=w.evidence,
            opened_n=w.opened_n,
            history=tuple(w.history),
            items=tuple(w.items[k] for k in sorted(w.items)),
        )
        for w in (issues[k] for k in sorted(issues))
    )
    return replace(
        sim,
        card=IssueCard(sim.card.summary, result_issues, sim.card.links),
        applied=sim.applied + auto_completed,
        applied_srcs=tuple(applied_srcs),
        auto_completed=sim.auto_completed + auto_completed,
    )


def _existing_ref_valid(card: IssueCard, ref: str) -> bool:
    issue_nos = {issue.no for issue in card.issues}
    match_issue = _ISSUE_REF.match(ref)
    if match_issue:
        return int(match_issue.group(1)) in issue_nos
    match_item = _ITEM_REF.match(ref)
    if match_item:
        ino, item_no = int(match_item.group(1)), int(match_item.group(2))
        return any(issue.no == ino and any(it.no == item_no for it in issue.items) for issue in card.issues)
    return False


def check_events(
    card: IssueCard,
    events: Sequence[MailEvent],
    applied_srcs: Sequence[AppliedSrc],
    existing_overrides: Mapping[str, str] | None = None,
) -> tuple[UnreflectedEvent, ...]:
    """시험 적용 뒤 모든 유효 사건이 src 또는 existing으로 카드에 반영됐는지 대조한다."""
    overrides = existing_overrides or {}
    item_states: dict[tuple[int, int], str] = {
        (issue.no, item.no): item.state for issue in card.issues for item in issue.items
    }
    by_id: dict[str, list[AppliedSrc]] = {}
    for src in applied_srcs:
        by_id.setdefault(src.event_id, []).append(src)

    done_ids = {ev.id for ev in events if ev.type == "done"}
    done_with_item_status = {
        src.event_id for src in applied_srcs if src.op == "set_item_status" and src.event_id in done_ids
    }
    unclosed_done = [ev for ev in events if ev.type == "done" and ev.id not in done_with_item_status]

    unreflected: list[UnreflectedEvent] = []
    for ev in events:
        existing_ref = overrides.get(ev.id, ev.existing).strip()
        if existing_ref and _existing_ref_valid(card, existing_ref):
            continue
        refs = by_id.get(ev.id, [])
        if ev.type == "request":
            created = [a for a in refs if a.op == "add_item" and a.item_kind in ("action", "open_point")]
            if not created:
                reason = (
                    "existing 번호가 카드에 없다"
                    if existing_ref
                    else "request 사건에 대응하는 action·open_point 생성이 없다"
                )
                unreflected.append(UnreflectedEvent(ev, reason))
                continue
            all_still_open = all(
                a.item_key is not None and item_states.get(a.item_key) == "open" for a in created
            )
            if all_still_open and any(d.mail_n >= ev.mail_n for d in unclosed_done):
                unreflected.append(
                    UnreflectedEvent(ev, "같은 묶음에 완료(done) 사건이 있으나 항목 상태 변경이 없다")
                )
        elif ev.type == "decision":
            matched = any(
                (a.op == "add_item" and a.item_kind == "decision") or a.op == "set_issue_status" for a in refs
            )
            if not matched:
                reason = (
                    "existing 번호가 카드에 없다"
                    if existing_ref
                    else "decision 사건에 대응하는 decision 생성 또는 이슈 상태 변경이 없다"
                )
                unreflected.append(UnreflectedEvent(ev, reason))
        elif ev.type == "fact":
            matched = any(a.op == "add_item" for a in refs)
            if not matched:
                reason = (
                    "existing 번호가 카드에 없다"
                    if existing_ref
                    else "fact 사건을 반영한 항목 생성(src)이 없다"
                )
                unreflected.append(UnreflectedEvent(ev, reason))
        elif ev.type == "done":
            matched = any(a.op in ("set_item_status", "set_issue_status") for a in refs)
            if not matched:
                reason = (
                    "existing 번호가 카드에 없다"
                    if existing_ref
                    else "done 사건에 대응하는 항목·이슈 상태 변경이 없다"
                )
                unreflected.append(UnreflectedEvent(ev, reason))
    return tuple(unreflected)


def missing_request_mails(card: IssueCard, mails: Sequence[Line]) -> tuple[int, ...]:
    """이번 묶음에서 role='request'인 메일 중 action·open_point 근거로 쓰이지 않은 메일 번호."""
    covered = {
        item.evidence.n
        for issue in card.issues
        for item in issue.items
        if item.kind in ("action", "open_point")
    }
    return tuple(sorted({line.n for line in mails if line.role == "request" and line.n not in covered}))


def _canon_issue_ref(raw: Any, issue_ref_canon: Mapping[str, str]) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    ref = raw.strip()
    if ref in issue_ref_canon:
        return issue_ref_canon[ref]
    if _ISSUE_REF.match(ref):
        return ref
    return f"@{ref}"


def _change_target_issues(
    change: Mapping[str, Any],
    issue_ref_canon: Mapping[str, str],
    item_ref_issue: Mapping[str, str],
) -> set[str]:
    op = change.get("op")
    targets: set[str] = set()
    if op == "add_issue":
        raw_ref = change.get("ref")
        if isinstance(raw_ref, str) and raw_ref.strip():
            canon = _canon_issue_ref(raw_ref, issue_ref_canon)
            if canon is not None:
                targets.add(canon)
        raw_links = change.get("links")
        if isinstance(raw_links, list):
            for lref in raw_links:
                canon = _canon_issue_ref(lref, issue_ref_canon)
                if canon is not None:
                    targets.add(canon)
    elif op in ("set_issue_status", "set_judgment", "add_item"):
        canon = _canon_issue_ref(change.get("issue"), issue_ref_canon)
        if canon is not None:
            targets.add(canon)
    elif op == "set_item_status":
        raw_item = change.get("item")
        if isinstance(raw_item, str) and raw_item.strip():
            iref = raw_item.strip()
            if iref in item_ref_issue:
                targets.add(item_ref_issue[iref])
            else:
                match = _ITEM_REF.match(iref)
                if match:
                    targets.add(f"I{match.group(1)}")
    elif op == "link_issues":
        for key in ("a", "b"):
            canon = _canon_issue_ref(change.get(key), issue_ref_canon)
            if canon is not None:
                targets.add(canon)
    return targets


def reorder_issue_closes(
    changes: Sequence[Mapping[str, Any]],
    *,
    existing_issue_nos: Collection[int] = (),
    dedup_from: int | None = None,
) -> tuple[list[tuple[int, Mapping[str, Any]]], int]:
    """닫기 set_issue_status(resolved·cancelled·deferred)를 같은 이슈의 뒤 변경들 이후로 안정 이동한다.

    같은 이슈를 다시 open으로 바꾸는 변경이 그 뒤에 있으면 옮기지 않는다.
    각 원소는 (모델의 원래 인덱스, 변경) 쌍으로 돌려줘 오류 위치를 유지한다.
    """
    indexed: list[tuple[int, Mapping[str, Any]]] = list(enumerate(changes))
    if len(indexed) < 2:
        return indexed, 0

    pred_issue_no = max(existing_issue_nos, default=0) + 1
    issue_ref_canon: dict[str, str] = {}
    item_ref_issue: dict[str, str] = {}
    for orig_idx, ch in indexed:
        if not isinstance(ch, Mapping):
            continue
        op = ch.get("op")
        if op == "add_issue":
            in_retry = dedup_from is not None and orig_idx >= dedup_from
            raw_ref = ch.get("ref")
            iref = raw_ref.strip() if isinstance(raw_ref, str) and raw_ref.strip() else None
            if not in_retry:
                canon = f"I{pred_issue_no}"
                pred_issue_no += 1
                if iref:
                    issue_ref_canon[iref] = canon
            else:
                canon = f"@{iref}" if iref else f"@idx{orig_idx}"
                if iref:
                    issue_ref_canon.setdefault(iref, canon)
            raw_items = ch.get("items")
            if isinstance(raw_items, list):
                for item in raw_items:
                    if isinstance(item, Mapping):
                        raw_it_ref = item.get("ref")
                        if isinstance(raw_it_ref, str) and raw_it_ref.strip():
                            item_ref_issue[raw_it_ref.strip()] = canon
        elif op == "add_item":
            canon_issue = _canon_issue_ref(ch.get("issue"), issue_ref_canon)
            raw_it_ref = ch.get("ref")
            if canon_issue and isinstance(raw_it_ref, str) and raw_it_ref.strip():
                item_ref_issue[raw_it_ref.strip()] = canon_issue

    targets_by_pos: list[set[str]] = [
        _change_target_issues(ch, issue_ref_canon, item_ref_issue) if isinstance(ch, Mapping) else set()
        for _, ch in indexed
    ]
    closing_issue_by_pos: list[str | None] = []
    reopen_issue_by_pos: list[str | None] = []
    for _, ch in indexed:
        if isinstance(ch, Mapping) and ch.get("op") == "set_issue_status":
            status = ch.get("status")
            status_canon = _canon_issue_ref(ch.get("issue"), issue_ref_canon)
            closing_issue_by_pos.append(status_canon if status in CLOSING_ISSUE_STATUSES else None)
            reopen_issue_by_pos.append(status_canon if status == "open" else None)
        else:
            closing_issue_by_pos.append(None)
            reopen_issue_by_pos.append(None)

    moved_positions: set[int] = set()
    after_map: dict[int, list[tuple[int, Mapping[str, Any]]]] = {}
    for pos, pair in enumerate(indexed):
        target_issue = closing_issue_by_pos[pos]
        if target_issue is None:
            continue
        if any(reopen_issue_by_pos[k] == target_issue for k in range(pos + 1, len(indexed))):
            continue
        last_other: int | None = None
        for k in range(pos + 1, len(indexed)):
            if target_issue in targets_by_pos[k] and closing_issue_by_pos[k] != target_issue:
                last_other = k
        if last_other is not None:
            moved_positions.add(pos)
            after_map.setdefault(last_other, []).append(pair)

    if not moved_positions:
        return indexed, 0

    ordered: list[tuple[int, Mapping[str, Any]]] = []
    for pos, pair in enumerate(indexed):
        if pos in moved_positions:
            continue
        ordered.append(pair)
        if pos in after_map:
            ordered.extend(after_map[pos])
    return ordered, len(moved_positions)


def simulate(
    card: IssueCard,
    changes: Sequence[Mapping[str, Any]],
    members: Mapping[int, Member],
    allowed: Collection[int],
    *,
    dedup_from: int | None = None,
    owner_names: Collection[str] = (),
    owner_addresses: Collection[str] = (),
) -> Simulation:
    """현재 카드 사본에 변경 목록을 순서대로 시험 적용한다."""
    allowed_set = set(allowed)
    known_names, known_addrs = _collect_owner_identity(members, owner_names, owner_addresses)
    issues: dict[int, _WorkIssue] = {
        issue.no: _WorkIssue(
            no=issue.no,
            title=issue.title,
            status=issue.status,
            judgment=issue.judgment,
            evidence=issue.evidence,
            opened_n=issue.opened_n,
            history=list(issue.history),
            items={item.no: item for item in issue.items},
        )
        for issue in card.issues
    }
    fact_counts: dict[int, int] = {}
    for work_issue in issues.values():
        for card_item in work_issue.items.values():
            if card_item.kind == "fact" and card_item.state != "superseded":
                fact_counts[card_item.evidence.n] = fact_counts.get(card_item.evidence.n, 0) + 1

    def _fact_over_cap(
        item: IssueItem,
        rep: tuple[int, int] | None,
        counts: Mapping[int, int],
        local_items: Mapping[tuple[int, int], IssueItem],
    ) -> bool:
        if item.kind != "fact":
            return False
        member = members.get(item.evidence.n)
        if member is None:
            return False
        limit = fact_cap(member)
        cur = counts.get(item.evidence.n, 0)
        if rep is not None:
            rep_item = local_items.get(rep) or issues[rep[0]].items[rep[1]]
            if (
                rep_item.kind == "fact"
                and rep_item.state != "superseded"
                and rep_item.evidence.n == item.evidence.n
            ):
                cur = max(0, cur - 1)
        return cur >= limit

    links: set[tuple[int, int]] = set(card.links)
    next_issue_no = max(issues, default=0) + 1
    temp_issues: dict[str, int] = {}
    temp_items: dict[str, tuple[int, int]] = {}
    temp_refs_list: list[tuple[str, str]] = []
    failed_refs: dict[str, tuple[int, int | None]] = {}
    failed_reopen: dict[int, tuple[int, int | None]] = {}
    first_issue_nos: set[int] = set()
    closed_in_this_list: set[int] = set()
    errors: list[ChangeError] = []
    corrections: list[Correction] = []
    applied_srcs: list[AppliedSrc] = []
    applied = 0
    ignored = 0
    duplicate_ignored = 0
    fact_cap_ignored = 0
    direction_overrides = 0

    ordered_changes, close_reordered = reorder_issue_closes(
        changes, existing_issue_nos=issues.keys(), dedup_from=dedup_from
    )
    for idx, change in ordered_changes:
        if not isinstance(change, Mapping):
            errors.append(ChangeError(idx, "변경 항목은 객체여야 한다"))
            continue
        op = change.get("op")
        in_retry = dedup_from is not None and idx >= dedup_from
        local_corrections: list[Correction] = []
        try:
            if op == "add_issue":
                used_local: set[str] = set()
                issue_ref = _check_temp_ref(
                    change.get("ref"), temp_issues, temp_items, failed_refs, used_local
                )
                if issue_ref is not None:
                    used_local.add(issue_ref)
                raw_title = change.get("title")
                raw_status = change.get("status")
                raw_judgment = change.get("judgment")
                if not isinstance(raw_title, str) or not sanitize(raw_title, TITLE_CHARS):
                    raise _OpError("이슈 제목이 비어 있다")
                if not isinstance(raw_status, str) or raw_status not in ISSUE_STATUSES:
                    raise _OpError("허용되지 않은 이슈 상태")
                if not isinstance(raw_judgment, str) or not sanitize(raw_judgment, JUDGMENT_CHARS):
                    raise _OpError("판단 내용이 비어 있다")
                ev, at = _check_evidence(
                    change, members, allowed_set, change_idx=idx, corrections=local_corrections
                )
                title = sanitize(raw_title, TITLE_CHARS)
                judgment = sanitize(raw_judgment, JUDGMENT_CHARS)

                resolved_links: list[int] = []
                raw_links = change.get("links")
                if raw_links is not None:
                    if not isinstance(raw_links, list):
                        raise _OpError("관련 이슈 목록 형식이 잘못되었다")
                    for lref in raw_links:
                        resolved_links.append(_resolve_issue(lref, issues, temp_issues, failed_refs))

                raw_items = change.get("items")
                if raw_items is not None and not isinstance(raw_items, list):
                    raise _OpError("항목 목록 형식이 잘못되었다")

                dup_issue = _find_duplicate_issue(issues, first_issue_nos, title, ev) if in_retry else None
                if dup_issue is not None:
                    ignored += 1
                    duplicate_ignored += 1
                    for eid in _parse_src(change):
                        applied_srcs.append(AppliedSrc(eid, "add_issue", item_state=dup_issue.status))
                    if issue_ref is not None:
                        temp_issues[issue_ref] = dup_issue.no
                        temp_refs_list.append((issue_ref, f"I{dup_issue.no}"))
                    if raw_items is not None:
                        for raw_item_idx, row in enumerate(raw_items):
                            item_corrs: list[Correction] = []
                            try:
                                if not isinstance(row, Mapping):
                                    raise _OpError("항목은 객체여야 한다")
                                iref = _check_temp_ref(
                                    row.get("ref"), temp_issues, temp_items, failed_refs, used_local
                                )
                                if iref is not None:
                                    used_local.add(iref)
                                next_no = max(dup_issue.items, default=0) + 1
                                item, rep, dir_overridden = _parse_item_spec(
                                    row,
                                    next_no,
                                    members,
                                    allowed_set,
                                    issues,
                                    temp_items,
                                    failed_refs,
                                    {},
                                    change_idx=idx,
                                    corrections=item_corrs,
                                    known_names=known_names,
                                    known_addrs=known_addrs,
                                )
                                existing_item = _find_duplicate_item(dup_issue.items.values(), item)
                                if existing_item is not None:
                                    ignored += 1
                                    duplicate_ignored += 1
                                    for eid in _parse_src(row):
                                        applied_srcs.append(
                                            AppliedSrc(
                                                eid,
                                                "add_item",
                                                item_kind=existing_item.kind,
                                                item_key=(dup_issue.no, existing_item.no),
                                                item_state=existing_item.state,
                                            )
                                        )
                                    if iref is not None:
                                        temp_items[iref] = (dup_issue.no, existing_item.no)
                                        temp_refs_list.append((iref, f"I{dup_issue.no}-{existing_item.no}"))
                                    continue
                                if dup_issue.status not in ACTIVE_ISSUE_STATUSES:
                                    raise _OpError("닫힌 이슈에는 항목을 추가할 수 없다(먼저 다시 열어야 함)")
                                if _fact_over_cap(item, rep, fact_counts, {}):
                                    ignored += 1
                                    fact_cap_ignored += 1
                                    continue
                                dup_issue.items[item.no] = item
                                if dir_overridden:
                                    direction_overrides += 1
                                for eid in _parse_src(row):
                                    applied_srcs.append(
                                        AppliedSrc(
                                            eid,
                                            "add_item",
                                            item_kind=item.kind,
                                            item_key=(dup_issue.no, item.no),
                                            item_state=item.state,
                                        )
                                    )
                                if iref is not None:
                                    temp_items[iref] = (dup_issue.no, item.no)
                                    temp_refs_list.append((iref, f"I{dup_issue.no}-{item.no}"))
                                if rep is not None:
                                    rep_issue = issues[rep[0]]
                                    old_rep = rep_issue.items[rep[1]]
                                    if old_rep.kind == "fact" and old_rep.state != "superseded":
                                        fact_counts[old_rep.evidence.n] = max(
                                            0, fact_counts.get(old_rep.evidence.n, 0) - 1
                                        )
                                    rep_issue.items[rep[1]] = replace(old_rep, state="superseded")
                                if item.kind == "fact":
                                    fact_counts[item.evidence.n] = fact_counts.get(item.evidence.n, 0) + 1
                                corrections.extend(item_corrs)
                            except _OpError as item_exc:
                                err_mail = (
                                    item_exc.mail
                                    if item_exc.mail is not None
                                    else (row.get("mail") if isinstance(row, Mapping) else None)
                                )
                                err_quote = (
                                    item_exc.quote
                                    if item_exc.quote is not None
                                    else (row.get("quote") if isinstance(row, Mapping) else None)
                                )
                                errors.append(
                                    ChangeError(
                                        idx,
                                        item_exc.reason,
                                        cause_index=item_exc.cause_index,
                                        cause_item_index=item_exc.cause_item_index,
                                        mail=err_mail,
                                        quote=err_quote,
                                        item_index=raw_item_idx,
                                    )
                                )
                                if isinstance(row, Mapping):
                                    raw_iref = row.get("ref")
                                    if isinstance(raw_iref, str) and raw_iref.strip():
                                        root_c = (
                                            (item_exc.cause_index, item_exc.cause_item_index)
                                            if item_exc.cause_index is not None
                                            else (idx, raw_item_idx)
                                        )
                                        failed_refs.setdefault(raw_iref.strip(), root_c)
                    continue

                parsed_items: list[
                    tuple[IssueItem, str | None, tuple[int, int] | None, tuple[str, ...], bool]
                ] = []
                local_temp_items = dict(temp_items)
                local_items: dict[tuple[int, int], IssueItem] = {}
                local_fact_counts = dict(fact_counts)
                local_failed_refs: dict[str, tuple[int, int | None]] = {}
                nested_errors: list[ChangeError] = []
                ino = next_issue_no
                next_item_no = 1
                if raw_items is not None:
                    for raw_item_idx, row in enumerate(raw_items):
                        item_corrs = []
                        try:
                            if not isinstance(row, Mapping):
                                raise _OpError("항목은 객체여야 한다")
                            combined_failed = {**failed_refs, **local_failed_refs}
                            iref = _check_temp_ref(
                                row.get("ref"), temp_issues, local_temp_items, combined_failed, used_local
                            )
                            if iref is not None:
                                used_local.add(iref)
                            item, rep, dir_overridden = _parse_item_spec(
                                row,
                                next_item_no,
                                members,
                                allowed_set,
                                issues,
                                local_temp_items,
                                combined_failed,
                                local_items,
                                change_idx=idx,
                                corrections=item_corrs,
                                known_names=known_names,
                                known_addrs=known_addrs,
                            )
                            item_srcs = _parse_src(row)
                            if in_retry:
                                dup_local = _find_duplicate_item(local_items.values(), item)
                                if dup_local is not None:
                                    ignored += 1
                                    duplicate_ignored += 1
                                    for eid in item_srcs:
                                        applied_srcs.append(
                                            AppliedSrc(
                                                eid,
                                                "add_item",
                                                item_kind=dup_local.kind,
                                                item_key=(ino, dup_local.no),
                                                item_state=dup_local.state,
                                            )
                                        )
                                    if iref is not None:
                                        local_temp_items[iref] = (ino, dup_local.no)
                                    continue
                            if _fact_over_cap(item, rep, local_fact_counts, local_items):
                                ignored += 1
                                fact_cap_ignored += 1
                                continue
                            parsed_items.append((item, iref, rep, item_srcs, dir_overridden))
                            local_items[(ino, item.no)] = item
                            if rep is not None:
                                rep_item = local_items.get(rep) or issues[rep[0]].items[rep[1]]
                                if rep_item.kind == "fact" and rep_item.state != "superseded":
                                    local_fact_counts[rep_item.evidence.n] = max(
                                        0, local_fact_counts.get(rep_item.evidence.n, 0) - 1
                                    )
                            if item.kind == "fact":
                                local_fact_counts[item.evidence.n] = (
                                    local_fact_counts.get(item.evidence.n, 0) + 1
                                )
                            if iref is not None:
                                local_temp_items[iref] = (ino, item.no)
                            local_corrections.extend(item_corrs)
                            next_item_no += 1
                        except _OpError as item_exc:
                            err_mail = (
                                item_exc.mail
                                if item_exc.mail is not None
                                else (row.get("mail") if isinstance(row, Mapping) else None)
                            )
                            err_quote = (
                                item_exc.quote
                                if item_exc.quote is not None
                                else (row.get("quote") if isinstance(row, Mapping) else None)
                            )
                            nested_errors.append(
                                ChangeError(
                                    idx,
                                    item_exc.reason,
                                    cause_index=item_exc.cause_index,
                                    cause_item_index=item_exc.cause_item_index,
                                    mail=err_mail,
                                    quote=err_quote,
                                    item_index=raw_item_idx,
                                )
                            )
                            if isinstance(row, Mapping):
                                raw_iref = row.get("ref")
                                if isinstance(raw_iref, str) and raw_iref.strip():
                                    root_c = (
                                        (item_exc.cause_index, item_exc.cause_item_index)
                                        if item_exc.cause_index is not None
                                        else (idx, raw_item_idx)
                                    )
                                    local_failed_refs.setdefault(raw_iref.strip(), root_c)

                # 이슈 자체는 통과했으므로 반영하고, 틀린 중첩 항목만 버린다.
                next_issue_no += 1
                work = _WorkIssue(
                    no=ino,
                    title=title,
                    status=raw_status,
                    judgment=judgment,
                    evidence=ev,
                    opened_n=ev.n,
                    history=[History(raw_status, judgment, ev, at)],
                    items={},
                )
                issues[ino] = work
                if dedup_from is not None and idx < dedup_from:
                    first_issue_nos.add(ino)
                if raw_status in ("resolved", "cancelled"):
                    closed_in_this_list.add(ino)
                if issue_ref is not None:
                    temp_issues[issue_ref] = ino
                    temp_refs_list.append((issue_ref, f"I{ino}"))
                for eid in _parse_src(change):
                    applied_srcs.append(AppliedSrc(eid, "add_issue", item_state=raw_status))
                for item, iref, rep, item_srcs, dir_overridden in parsed_items:
                    work.items[item.no] = item
                    if dir_overridden:
                        direction_overrides += 1
                    for eid in item_srcs:
                        applied_srcs.append(
                            AppliedSrc(
                                eid,
                                "add_item",
                                item_kind=item.kind,
                                item_key=(ino, item.no),
                                item_state=item.state,
                            )
                        )
                    if iref is not None:
                        temp_items[iref] = (ino, item.no)
                        temp_refs_list.append((iref, f"I{ino}-{item.no}"))
                    if rep is not None:
                        rep_issue = issues[rep[0]]
                        rep_issue.items[rep[1]] = replace(rep_issue.items[rep[1]], state="superseded")
                fact_counts = local_fact_counts
                for lref, lval in local_temp_items.items():
                    if lref not in temp_items:
                        temp_items[lref] = lval
                        temp_refs_list.append((lref, f"I{lval[0]}-{lval[1]}"))
                for other in resolved_links:
                    if other != ino:
                        links.add((min(ino, other), max(ino, other)))
                errors.extend(nested_errors)
                failed_refs.update(local_failed_refs)
                corrections.extend(local_corrections)
                applied += 1

            elif op == "set_issue_status":
                ino = _resolve_issue(change.get("issue"), issues, temp_issues, failed_refs)
                raw_status = change.get("status")
                raw_judgment = change.get("judgment")
                if not isinstance(raw_status, str) or raw_status not in ISSUE_STATUSES:
                    raise _OpError("허용되지 않은 이슈 상태")
                work = issues[ino]
                if work.status == raw_status:
                    ignored += 1
                    for eid in _parse_src(change):
                        applied_srcs.append(AppliedSrc(eid, "set_issue_status", item_state=raw_status))
                    continue
                if not isinstance(raw_judgment, str) or not sanitize(raw_judgment, JUDGMENT_CHARS):
                    raise _OpError("판단 내용이 비어 있다")
                ev, at = _check_evidence(
                    change, members, allowed_set, change_idx=idx, corrections=local_corrections
                )
                judgment = sanitize(raw_judgment, JUDGMENT_CHARS)
                work.status = raw_status
                work.judgment = judgment
                work.evidence = ev
                work.history.append(History(raw_status, judgment, ev, at))
                if raw_status in ACTIVE_ISSUE_STATUSES:
                    failed_reopen.pop(ino, None)
                    closed_in_this_list.discard(ino)
                else:
                    closed_in_this_list.add(ino)
                for eid in _parse_src(change):
                    applied_srcs.append(AppliedSrc(eid, "set_issue_status", item_state=raw_status))
                corrections.extend(local_corrections)
                applied += 1

            elif op == "set_judgment":
                ino = _resolve_issue(change.get("issue"), issues, temp_issues, failed_refs)
                work = issues[ino]
                if work.status not in ACTIVE_ISSUE_STATUSES:
                    if ino in failed_reopen:
                        c_idx, c_item = failed_reopen[ino]
                        raise _OpError(
                            "앞 변경 실패: 이슈를 다시 열지 못해 판단을 고칠 수 없다",
                            cause_index=c_idx,
                            cause_item_index=c_item,
                        )
                    raise _OpError("닫힌 이슈의 판단은 바꿀 수 없다")
                raw_judgment = change.get("judgment")
                if not isinstance(raw_judgment, str) or not sanitize(raw_judgment, JUDGMENT_CHARS):
                    raise _OpError("판단 내용이 비어 있다")
                ev, _ = _check_evidence(
                    change, members, allowed_set, change_idx=idx, corrections=local_corrections
                )
                work.judgment = sanitize(raw_judgment, JUDGMENT_CHARS)
                work.evidence = ev
                for eid in _parse_src(change):
                    applied_srcs.append(AppliedSrc(eid, "set_judgment"))
                corrections.extend(local_corrections)
                applied += 1

            elif op == "add_item":
                ino = _resolve_issue(change.get("issue"), issues, temp_issues, failed_refs)
                work = issues[ino]
                used_local = set()
                if work.status not in ACTIVE_ISSUE_STATUSES:
                    if in_retry:
                        try:
                            iref_dup = _check_temp_ref(
                                change.get("ref"), temp_issues, temp_items, failed_refs, used_local
                            )
                            item_dup, _, _ = _parse_item_spec(
                                change,
                                max(work.items, default=0) + 1,
                                members,
                                allowed_set,
                                issues,
                                temp_items,
                                failed_refs,
                                {},
                                change_idx=idx,
                                corrections=[],
                                known_names=known_names,
                                known_addrs=known_addrs,
                            )
                            existing_dup = _find_duplicate_item(work.items.values(), item_dup)
                        except _OpError:
                            existing_dup = None
                            iref_dup = None
                        if existing_dup is not None:
                            ignored += 1
                            duplicate_ignored += 1
                            for eid in _parse_src(change):
                                applied_srcs.append(
                                    AppliedSrc(
                                        eid,
                                        "add_item",
                                        item_kind=existing_dup.kind,
                                        item_key=(ino, existing_dup.no),
                                        item_state=existing_dup.state,
                                    )
                                )
                            if iref_dup is not None:
                                temp_items[iref_dup] = (ino, existing_dup.no)
                                temp_refs_list.append((iref_dup, f"I{ino}-{existing_dup.no}"))
                            continue
                    if ino in failed_reopen:
                        c_idx, c_item = failed_reopen[ino]
                        raise _OpError(
                            "앞 변경 실패: 이슈를 다시 열지 못해 항목을 추가할 수 없다",
                            cause_index=c_idx,
                            cause_item_index=c_item,
                        )
                    raise _OpError("닫힌 이슈에는 항목을 추가할 수 없다(먼저 다시 열어야 함)")
                iref = _check_temp_ref(change.get("ref"), temp_issues, temp_items, failed_refs, used_local)
                item_no = max(work.items, default=0) + 1
                item, rep, dir_overridden = _parse_item_spec(
                    change,
                    item_no,
                    members,
                    allowed_set,
                    issues,
                    temp_items,
                    failed_refs,
                    {},
                    change_idx=idx,
                    corrections=local_corrections,
                    known_names=known_names,
                    known_addrs=known_addrs,
                )
                if in_retry:
                    existing_item = _find_duplicate_item(work.items.values(), item)
                    if existing_item is not None:
                        ignored += 1
                        duplicate_ignored += 1
                        for eid in _parse_src(change):
                            applied_srcs.append(
                                AppliedSrc(
                                    eid,
                                    "add_item",
                                    item_kind=existing_item.kind,
                                    item_key=(ino, existing_item.no),
                                    item_state=existing_item.state,
                                )
                            )
                        if iref is not None:
                            temp_items[iref] = (ino, existing_item.no)
                            temp_refs_list.append((iref, f"I{ino}-{existing_item.no}"))
                        continue
                if _fact_over_cap(item, rep, fact_counts, {}):
                    ignored += 1
                    fact_cap_ignored += 1
                    continue
                work.items[item_no] = item
                if dir_overridden:
                    direction_overrides += 1
                for eid in _parse_src(change):
                    applied_srcs.append(
                        AppliedSrc(
                            eid,
                            "add_item",
                            item_kind=item.kind,
                            item_key=(ino, item_no),
                            item_state=item.state,
                        )
                    )
                if iref is not None:
                    temp_items[iref] = (ino, item_no)
                    temp_refs_list.append((iref, f"I{ino}-{item_no}"))
                if rep is not None:
                    rep_issue = issues[rep[0]]
                    old_rep = rep_issue.items[rep[1]]
                    if old_rep.kind == "fact" and old_rep.state != "superseded":
                        fact_counts[old_rep.evidence.n] = max(0, fact_counts.get(old_rep.evidence.n, 0) - 1)
                    rep_issue.items[rep[1]] = replace(old_rep, state="superseded")
                if item.kind == "fact":
                    fact_counts[item.evidence.n] = fact_counts.get(item.evidence.n, 0) + 1
                corrections.extend(local_corrections)
                applied += 1

            elif op == "set_item_status":
                ino, item_no = _resolve_item(change.get("item"), issues, temp_items, failed_refs)
                work = issues[ino]
                item = work.items[item_no]
                raw_status = change.get("status")
                if work.status not in ACTIVE_ISSUE_STATUSES:
                    if ino in failed_reopen:
                        c_idx, c_item = failed_reopen[ino]
                        raise _OpError(
                            "앞 변경 실패: 이슈를 다시 열지 못해 항목 상태를 바꿀 수 없다",
                            cause_index=c_idx,
                            cause_item_index=c_item,
                        )
                    if ino not in closed_in_this_list:
                        raise _OpError("닫힌 이슈의 항목 상태는 바꿀 수 없다")
                    if item.kind not in ("action", "open_point"):
                        raise _OpError("상태를 바꿀 수 없는 항목 종류")
                    if isinstance(raw_status, str) and raw_status == item.state:
                        ignored += 1
                        for eid in _parse_src(change):
                            applied_srcs.append(
                                AppliedSrc(
                                    eid,
                                    "set_item_status",
                                    item_kind=item.kind,
                                    item_key=(ino, item_no),
                                    item_state=raw_status,
                                )
                            )
                        continue
                    if item.state != "open":
                        raise _OpError("열린 상태가 아닌 항목은 다시 바꾸거나 열 수 없다")
                    allowed_close = (
                        ("done", "cancelled") if item.kind == "action" else ("resolved", "cancelled")
                    )
                    if not isinstance(raw_status, str) or raw_status not in allowed_close:
                        raise _OpError("닫힌 이슈의 항목 상태는 바꿀 수 없다")
                    ev, _ = _check_evidence(
                        change, members, allowed_set, change_idx=idx, corrections=local_corrections
                    )
                    work.items[item_no] = replace(item, state=raw_status, state_evidence=ev)
                    for eid in _parse_src(change):
                        applied_srcs.append(
                            AppliedSrc(
                                eid,
                                "set_item_status",
                                item_kind=item.kind,
                                item_key=(ino, item_no),
                                item_state=raw_status,
                            )
                        )
                    corrections.extend(local_corrections)
                    applied += 1
                    continue
                if item.kind not in ("action", "open_point"):
                    raise _OpError("상태를 바꿀 수 없는 항목 종류")
                if isinstance(raw_status, str) and raw_status == item.state:
                    ignored += 1
                    for eid in _parse_src(change):
                        applied_srcs.append(
                            AppliedSrc(
                                eid,
                                "set_item_status",
                                item_kind=item.kind,
                                item_key=(ino, item_no),
                                item_state=raw_status,
                            )
                        )
                    continue
                if item.state != "open":
                    raise _OpError("열린 상태가 아닌 항목은 다시 바꾸거나 열 수 없다")
                allowed_end = ACTION_END_STATES if item.kind == "action" else OPEN_POINT_END_STATES
                if not isinstance(raw_status, str) or raw_status not in allowed_end:
                    raise _OpError("허용되지 않은 항목 상태")
                ev, _ = _check_evidence(
                    change, members, allowed_set, change_idx=idx, corrections=local_corrections
                )
                work.items[item_no] = replace(item, state=raw_status, state_evidence=ev)
                for eid in _parse_src(change):
                    applied_srcs.append(
                        AppliedSrc(
                            eid,
                            "set_item_status",
                            item_kind=item.kind,
                            item_key=(ino, item_no),
                            item_state=raw_status,
                        )
                    )
                corrections.extend(local_corrections)
                applied += 1

            elif op == "link_issues":
                no_a = _resolve_issue(change.get("a"), issues, temp_issues, failed_refs)
                no_b = _resolve_issue(change.get("b"), issues, temp_issues, failed_refs)
                if no_a == no_b:
                    raise _OpError("같은 이슈끼리는 연결할 수 없다")
                links.add((min(no_a, no_b), max(no_a, no_b)))
                for eid in _parse_src(change):
                    applied_srcs.append(AppliedSrc(eid, "link_issues"))
                applied += 1

            else:
                raise _OpError("알 수 없는 변경 동작")
        except _OpError as exc:
            err_mail = exc.mail if exc.mail is not None else change.get("mail")
            err_quote = exc.quote if exc.quote is not None else change.get("quote")
            errors.append(
                ChangeError(
                    idx,
                    exc.reason,
                    cause_index=exc.cause_index,
                    cause_item_index=exc.cause_item_index,
                    mail=err_mail,
                    quote=err_quote,
                )
            )
            root_cause = (
                (exc.cause_index, exc.cause_item_index) if exc.cause_index is not None else (idx, None)
            )
            for ref_name in _collect_refs(change):
                failed_refs.setdefault(ref_name, root_cause)
            if op == "set_issue_status" and change.get("status") in ACTIVE_ISSUE_STATUSES:
                raw_issue = change.get("issue")
                if isinstance(raw_issue, str):
                    m = _ISSUE_REF.match(raw_issue.strip())
                    if m and int(m.group(1)) in issues:
                        failed_reopen.setdefault(int(m.group(1)), root_cause)

    if close_reordered:
        errors.sort(key=lambda err: (err.index, -1 if err.item_index is None else err.item_index))
        corrections.sort(key=lambda corr: corr.index)
    result_issues = tuple(
        Issue(
            no=w.no,
            title=w.title,
            status=w.status,
            judgment=w.judgment,
            evidence=w.evidence,
            opened_n=w.opened_n,
            history=tuple(w.history),
            items=tuple(w.items[k] for k in sorted(w.items)),
        )
        for w in (issues[k] for k in sorted(issues))
    )
    return Simulation(
        IssueCard(card.summary, result_issues, frozenset(links)),
        tuple(errors),
        applied,
        corrections=tuple(corrections),
        temp_refs=tuple(temp_refs_list),
        ignored=ignored,
        duplicate_ignored=duplicate_ignored,
        fact_cap_ignored=fact_cap_ignored,
        direction_overrides=direction_overrides,
        close_reordered=close_reordered,
        closed_issues=tuple(sorted(closed_in_this_list)),
        applied_srcs=tuple(applied_srcs),
    )


def rename_duplicate_refs(
    changes: Sequence[Mapping[str, Any]], taken: Collection[str]
) -> tuple[Mapping[str, Any], ...]:
    """2차 응답이 1차에서 통과한 임시 번호를 다시 정의하면 2차 안의 정의와 뒤 참조를 겹치지 않게 바꾼다.

    2차 응답이 정의하지 않은 임시 번호를 가리키면 1차 정의를 그대로 쓸 수 있게 이름을 유지한다.
    """
    taken_set = set(taken)
    if not taken_set:
        return tuple(changes)
    used = set(taken_set)
    for change in changes:
        if isinstance(change, Mapping):
            used.update(_collect_refs(change))

    def fresh_name(base: str) -> str:
        seq = 1
        while True:
            cand = f"{base}_r{seq}"
            if cand not in used and not _ISSUE_REF.match(cand) and not _ITEM_REF.match(cand):
                used.add(cand)
                return cand
            seq += 1

    renamed: dict[str, str] = {}
    defined_here: set[str] = set()

    def map_ref(val: Any) -> Any:
        if isinstance(val, str):
            stripped = val.strip()
            if stripped in renamed:
                return renamed[stripped]
        return val

    def handle_def(raw: Any) -> Any:
        if not isinstance(raw, str):
            return raw
        stripped = raw.strip()
        if not stripped:
            return raw
        if stripped in defined_here:
            return renamed.get(stripped, raw)
        defined_here.add(stripped)
        if stripped in taken_set:
            cand = fresh_name(stripped)
            renamed[stripped] = cand
            return cand
        return raw

    out: list[Mapping[str, Any]] = []
    for change in changes:
        if not isinstance(change, Mapping):
            out.append(change)
            continue
        row = dict(change)
        op = row.get("op")
        if op == "add_issue":
            raw_links = row.get("links")
            if isinstance(raw_links, list):
                row["links"] = [map_ref(link) for link in raw_links]
            if "ref" in row:
                row["ref"] = handle_def(row["ref"])
            raw_items = row.get("items")
            if isinstance(raw_items, list):
                new_items: list[Any] = []
                for item in raw_items:
                    if not isinstance(item, Mapping):
                        new_items.append(item)
                        continue
                    irow = dict(item)
                    if "replaces" in irow:
                        irow["replaces"] = map_ref(irow["replaces"])
                    if "ref" in irow:
                        irow["ref"] = handle_def(irow["ref"])
                    new_items.append(irow)
                row["items"] = new_items
        elif op in ("set_issue_status", "set_judgment"):
            if "issue" in row:
                row["issue"] = map_ref(row["issue"])
        elif op == "add_item":
            if "issue" in row:
                row["issue"] = map_ref(row["issue"])
            if "replaces" in row:
                row["replaces"] = map_ref(row["replaces"])
            if "ref" in row:
                row["ref"] = handle_def(row["ref"])
        elif op == "set_item_status":
            if "item" in row:
                row["item"] = map_ref(row["item"])
        elif op == "link_issues":
            if "a" in row:
                row["a"] = map_ref(row["a"])
            if "b" in row:
                row["b"] = map_ref(row["b"])
        out.append(row)
    return tuple(out)


def thread_state(card: IssueCard) -> str:
    """이슈 상태에서 스레드 진행 상태(open|resolved|unknown)를 계산한다. 보류도 open이다."""
    if not card.issues:
        return "unknown"
    if any(issue.status in ACTIVE_ISSUE_STATUSES for issue in card.issues):
        return "open"
    return "resolved"
