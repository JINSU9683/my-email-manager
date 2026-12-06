"""이슈 단위 스레드 카드 모델, 변경 목록 해석, 시험 적용과 스레드 상태 계산(순수 규칙)."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from mailmgr.core.markdown.excerpt import matched_excerpt, quote_matches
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

ISSUE_STATUSES = ("open", "resolved", "deferred", "cancelled")
ACTIVE_ISSUE_STATUSES = ("open", "deferred")
ITEM_KINDS = ("decision", "action", "open_point", "fact")
ACTION_STATES = ("open", "done", "cancelled", "unknown")
ACTION_END_STATES = ("done", "cancelled", "unknown")
OPEN_POINT_STATES = ("open", "resolved", "cancelled")
OPEN_POINT_END_STATES = ("resolved", "cancelled")
DIRECTIONS = ("mine", "waiting", "others")

_ISSUE_REF = re.compile(r"^I([1-9]\d*)$")
_ITEM_REF = re.compile(r"^I([1-9]\d*)-([1-9]\d*)$")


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
class Payload:
    summary: str
    mails: tuple[Line, ...]
    changes: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class Correction:
    index: int
    kind: str  # 'line' | 'mail'


@dataclass(frozen=True)
class ChangeError:
    index: int
    reason: str
    cause_index: int | None = None
    mail: Any = None
    quote: Any = None


@dataclass(frozen=True)
class Simulation:
    card: IssueCard
    errors: tuple[ChangeError, ...]
    applied: int
    corrections: tuple[Correction, ...] = ()
    temp_refs: tuple[tuple[str, str], ...] = ()
    ignored: int = 0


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
        if seen != expected:
            raise ValueError("issue_missing_mail_line")
        lines.sort(key=lambda item: item.n)
    elif raw_mails is not None and not isinstance(raw_mails, list):
        raise ValueError("issue_mails")

    raw_changes = raw.get("changes")
    if not isinstance(raw_changes, list) or not all(isinstance(row, Mapping) for row in raw_changes):
        raise ValueError("issue_changes")
    return Payload(summary, tuple(lines), tuple(raw_changes))


class _OpError(Exception):
    def __init__(
        self,
        reason: str,
        *,
        cause_index: int | None = None,
        mail: Any = None,
        quote: Any = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.cause_index = cause_index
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
    failed_refs: Mapping[str, int],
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
    failed_refs: Mapping[str, int],
) -> int:
    if not isinstance(raw, str) or not raw.strip():
        raise _OpError("이슈 번호가 비어 있다")
    ref = raw.strip()
    if ref in failed_refs:
        raise _OpError("앞 변경 실패: 참조한 이슈를 만들지 못했다", cause_index=failed_refs[ref])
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
    failed_refs: Mapping[str, int],
) -> tuple[int, int]:
    if not isinstance(raw, str) or not raw.strip():
        raise _OpError("항목 번호가 비어 있다")
    ref = raw.strip()
    if ref in failed_refs:
        raise _OpError("앞 변경 실패: 참조한 항목을 만들지 못했다", cause_index=failed_refs[ref])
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
    failed_refs: Mapping[str, int],
    local_items: Mapping[tuple[int, int], IssueItem],
    *,
    change_idx: int,
    corrections: list[Correction],
) -> tuple[IssueItem, tuple[int, int] | None]:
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
        direction = raw_dir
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
    return item, replaces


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


def missing_request_mails(card: IssueCard, mails: Sequence[Line]) -> tuple[int, ...]:
    """이번 묶음에서 role='request'인 메일 중 action·open_point 근거로 쓰이지 않은 메일 번호."""
    covered = {
        item.evidence.n
        for issue in card.issues
        for item in issue.items
        if item.kind in ("action", "open_point")
    }
    return tuple(sorted({line.n for line in mails if line.role == "request" and line.n not in covered}))


def simulate(
    card: IssueCard,
    changes: Sequence[Mapping[str, Any]],
    members: Mapping[int, Member],
    allowed: Collection[int],
) -> Simulation:
    """현재 카드 사본에 변경 목록을 순서대로 시험 적용한다."""
    allowed_set = set(allowed)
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
    links: set[tuple[int, int]] = set(card.links)
    next_issue_no = max(issues, default=0) + 1
    temp_issues: dict[str, int] = {}
    temp_items: dict[str, tuple[int, int]] = {}
    temp_refs_list: list[tuple[str, str]] = []
    failed_refs: dict[str, int] = {}
    failed_reopen: dict[int, int] = {}
    errors: list[ChangeError] = []
    corrections: list[Correction] = []
    applied = 0
    ignored = 0

    for idx, change in enumerate(changes):
        if not isinstance(change, Mapping):
            errors.append(ChangeError(idx, "변경 항목은 객체여야 한다"))
            continue
        op = change.get("op")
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

                resolved_links: list[int] = []
                raw_links = change.get("links")
                if raw_links is not None:
                    if not isinstance(raw_links, list):
                        raise _OpError("관련 이슈 목록 형식이 잘못되었다")
                    for lref in raw_links:
                        resolved_links.append(_resolve_issue(lref, issues, temp_issues, failed_refs))

                raw_items = change.get("items")
                parsed_items: list[tuple[IssueItem, str | None, tuple[int, int] | None]] = []
                local_temp_items = dict(temp_items)
                local_items: dict[tuple[int, int], IssueItem] = {}
                ino = next_issue_no
                if raw_items is not None:
                    if not isinstance(raw_items, list):
                        raise _OpError("항목 목록 형식이 잘못되었다")
                    for item_idx, row in enumerate(raw_items, 1):
                        if not isinstance(row, Mapping):
                            raise _OpError("항목은 객체여야 한다")
                        iref = _check_temp_ref(
                            row.get("ref"), temp_issues, local_temp_items, failed_refs, used_local
                        )
                        if iref is not None:
                            used_local.add(iref)
                        item, rep = _parse_item_spec(
                            row,
                            item_idx,
                            members,
                            allowed_set,
                            issues,
                            local_temp_items,
                            failed_refs,
                            local_items,
                            change_idx=idx,
                            corrections=local_corrections,
                        )
                        parsed_items.append((item, iref, rep))
                        local_items[(ino, item.no)] = item
                        if iref is not None:
                            local_temp_items[iref] = (ino, item.no)

                if raw_status in ("resolved", "cancelled"):
                    open_refs = _open_item_refs(ino, (item for item, _, _ in parsed_items))
                    if open_refs:
                        raise _OpError(f"열린 항목이 남아 있어 이슈를 닫을 수 없다: {', '.join(open_refs)}")

                # 모두 통과했으므로 반영한다.
                next_issue_no += 1
                title = sanitize(raw_title, TITLE_CHARS)
                judgment = sanitize(raw_judgment, JUDGMENT_CHARS)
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
                if issue_ref is not None:
                    temp_issues[issue_ref] = ino
                    temp_refs_list.append((issue_ref, f"I{ino}"))
                for item, iref, rep in parsed_items:
                    work.items[item.no] = item
                    if iref is not None:
                        temp_items[iref] = (ino, item.no)
                        temp_refs_list.append((iref, f"I{ino}-{item.no}"))
                    if rep is not None:
                        rep_issue = issues[rep[0]]
                        rep_issue.items[rep[1]] = replace(rep_issue.items[rep[1]], state="superseded")
                for other in resolved_links:
                    if other != ino:
                        links.add((min(ino, other), max(ino, other)))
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
                    continue
                if raw_status in ("resolved", "cancelled"):
                    open_refs = _open_item_refs(ino, (work.items[k] for k in sorted(work.items)))
                    if open_refs:
                        raise _OpError(f"열린 항목이 남아 있어 이슈를 닫을 수 없다: {', '.join(open_refs)}")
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
                corrections.extend(local_corrections)
                applied += 1

            elif op == "set_judgment":
                ino = _resolve_issue(change.get("issue"), issues, temp_issues, failed_refs)
                work = issues[ino]
                if work.status not in ACTIVE_ISSUE_STATUSES:
                    if ino in failed_reopen:
                        raise _OpError(
                            "앞 변경 실패: 이슈를 다시 열지 못해 판단을 고칠 수 없다",
                            cause_index=failed_reopen[ino],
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
                corrections.extend(local_corrections)
                applied += 1

            elif op == "add_item":
                ino = _resolve_issue(change.get("issue"), issues, temp_issues, failed_refs)
                work = issues[ino]
                if work.status not in ACTIVE_ISSUE_STATUSES:
                    if ino in failed_reopen:
                        raise _OpError(
                            "앞 변경 실패: 이슈를 다시 열지 못해 항목을 추가할 수 없다",
                            cause_index=failed_reopen[ino],
                        )
                    raise _OpError("닫힌 이슈에는 항목을 추가할 수 없다(먼저 다시 열어야 함)")
                used_local = set()
                iref = _check_temp_ref(change.get("ref"), temp_issues, temp_items, failed_refs, used_local)
                item_no = max(work.items, default=0) + 1
                item, rep = _parse_item_spec(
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
                )
                work.items[item_no] = item
                if iref is not None:
                    temp_items[iref] = (ino, item_no)
                    temp_refs_list.append((iref, f"I{ino}-{item_no}"))
                if rep is not None:
                    rep_issue = issues[rep[0]]
                    rep_issue.items[rep[1]] = replace(rep_issue.items[rep[1]], state="superseded")
                corrections.extend(local_corrections)
                applied += 1

            elif op == "set_item_status":
                ino, item_no = _resolve_item(change.get("item"), issues, temp_items, failed_refs)
                work = issues[ino]
                if work.status not in ACTIVE_ISSUE_STATUSES:
                    if ino in failed_reopen:
                        raise _OpError(
                            "앞 변경 실패: 이슈를 다시 열지 못해 항목 상태를 바꿀 수 없다",
                            cause_index=failed_reopen[ino],
                        )
                    raise _OpError("닫힌 이슈의 항목 상태는 바꿀 수 없다")
                item = work.items[item_no]
                if item.kind not in ("action", "open_point"):
                    raise _OpError("상태를 바꿀 수 없는 항목 종류")
                raw_status = change.get("status")
                if isinstance(raw_status, str) and raw_status == item.state:
                    ignored += 1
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
                corrections.extend(local_corrections)
                applied += 1

            elif op == "link_issues":
                no_a = _resolve_issue(change.get("a"), issues, temp_issues, failed_refs)
                no_b = _resolve_issue(change.get("b"), issues, temp_issues, failed_refs)
                if no_a == no_b:
                    raise _OpError("같은 이슈끼리는 연결할 수 없다")
                links.add((min(no_a, no_b), max(no_a, no_b)))
                applied += 1

            else:
                raise _OpError("알 수 없는 변경 동작")
        except _OpError as exc:
            err_mail = exc.mail if exc.mail is not None else change.get("mail")
            err_quote = exc.quote if exc.quote is not None else change.get("quote")
            errors.append(
                ChangeError(idx, exc.reason, cause_index=exc.cause_index, mail=err_mail, quote=err_quote)
            )
            root_cause = exc.cause_index if exc.cause_index is not None else idx
            for ref_name in _collect_refs(change):
                failed_refs.setdefault(ref_name, root_cause)
            if op == "set_issue_status" and change.get("status") in ACTIVE_ISSUE_STATUSES:
                raw_issue = change.get("issue")
                if isinstance(raw_issue, str):
                    m = _ISSUE_REF.match(raw_issue.strip())
                    if m and int(m.group(1)) in issues:
                        failed_reopen.setdefault(int(m.group(1)), root_cause)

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
