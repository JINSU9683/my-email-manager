"""이슈 카드의 자료 예산 묶음·다시 쌓기 판단·모델 입력 조립(순수 규칙)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from mailmgr.features.interpretation.domain.issue_card import (
    ACTIVE_ISSUE_STATUSES,
    Issue,
    IssueCard,
    IssueItem,
    fact_cap,
)
from mailmgr.features.interpretation.domain.thread_card import Member, mail_block

SHORT_MAX_MAILS = 10
SHORT_RATIO = 0.5
NEW_SHARE_RATIO = 0.40
CARD_SHARE_RATIO = 0.35
_IMAGE_LINK = re.compile(r"!\[[^\]]*\]\([^\n]*?\)")
_FINISHED_STATES = frozenset({"done", "resolved", "cancelled", "superseded"})
_CUT_MARKER = "\n(잘림)"


@dataclass(frozen=True)
class Reflected:
    mail_id: int
    body_hash: str
    file_hash: str


@dataclass(frozen=True)
class UpdatePlan:
    rebuild: bool
    new: tuple[Member, ...]


def _body_hash(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _clean_body(member: Member) -> str:
    return _IMAGE_LINK.sub("", member.body).strip()


def _issue_mail_block(member: Member, body: str) -> str:
    """새 메일 묶음용 메일 덩어리(머리말에 메일별 사실 상한 표시 포함)."""
    block = mail_block(member, body)
    head, sep, rest = block.partition("\n")
    return f"{head} (사실 최대 {fact_cap(member)}){sep}{rest}"


def _parse_at(at: str) -> datetime | None:
    if not at:
        return None
    try:
        return datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        return None


def plan_update(
    members: Sequence[Member],
    reflected: Mapping[int, Reflected],
    *,
    method: str | None,
    input_hash: str | None,
) -> UpdatePlan:
    """이어 쌓을지 처음부터 다시 쌓을지 판단한다."""
    if not members:
        return UpdatePlan(False, ())
    all_members = tuple(members)
    if not reflected or method == "rule" or not input_hash:
        return UpdatePlan(True, all_members)
    by_id = {m.mail_id: m for m in members}
    if any(mid not in by_id for mid in reflected):
        return UpdatePlan(True, all_members)
    for mid, ref in reflected.items():
        member = by_id[mid]
        if _body_hash(member.source) != ref.body_hash or member.file_hash != ref.file_hash:
            return UpdatePlan(True, all_members)
    max_reflected_n = max(by_id[mid].n for mid in reflected)
    new = tuple(m for m in members if m.mail_id not in reflected)
    if any(m.n < max_reflected_n for m in new):
        return UpdatePlan(True, all_members)
    return UpdatePlan(False, new)


def split_batch(
    new: Sequence[Member], share: int, *, max_mails: int = 10, gap_hours: int = 12
) -> tuple[int, bool]:
    """첫 묶음 통수와 한 통이 몫을 넘어 잘라야 하는지 여부를 돌려준다."""
    if not new:
        return 0, False
    blocks = [_issue_mail_block(m, _clean_body(m)) for m in new]
    if len(blocks[0]) > share:
        return 1, True
    count = 0
    total = 0
    hit_limit = False
    for block in blocks:
        if count >= max_mails:
            hit_limit = True
            break
        added = len(block) + (2 if count > 0 else 0)
        if total + added > share:
            hit_limit = True
            break
        total += added
        count += 1
    if not hit_limit:
        return count, False
    gap_seconds = gap_hours * 3600
    times = [_parse_at(m.at) for m in new[:count]]
    cut_at: int | None = None
    for k in range(1, count):
        prev_t, cur_t = times[k - 1], times[k]
        if prev_t is not None and cur_t is not None and (cur_t - prev_t).total_seconds() >= gap_seconds:
            cut_at = k
    return (cut_at if cut_at is not None else count), False


def is_short(members: Sequence[Member], data_budget: int) -> bool:
    """전체 메일이 자료 예산의 50% 안이고 10통 이하이면 참."""
    if len(members) > SHORT_MAX_MAILS:
        return False
    rendered = "\n\n".join(_issue_mail_block(m, _clean_body(m)) for m in members)
    return len(rendered) <= int(data_budget * SHORT_RATIO)


def render_new(members: Sequence[Member], share: int) -> str:
    """새 메일 묶음을 렌더링한다. 한 통이 몫을 넘으면 본문만 몫 안으로 자르고 '(잘림)'을 붙인다."""
    limit = max(0, share)
    if not members:
        return ""
    blocks = [_issue_mail_block(m, _clean_body(m)) for m in members]
    full = "\n\n".join(blocks)
    if len(full) <= limit:
        return full
    if len(members) == 1:
        member = members[0]
        body = _clean_body(member)
        overhead = len(_issue_mail_block(member, "")) + len(_CUT_MARKER)
        if overhead <= limit:
            keep = limit - overhead
            return _issue_mail_block(member, body[:keep] + _CUT_MARKER)
    marker = "(잘림)"
    if limit <= len(marker):
        return marker[:limit]
    return full[: limit - len(marker)] + marker


def _render_item(issue_no: int, item: IssueItem, *, compact: bool) -> str:
    tag = f"I{issue_no}-{item.no}"
    if compact:
        state_part = f", {item.state}" if item.state else ""
        return f"  - {tag} [{item.kind}{state_part}]"
    extras: list[str] = []
    if item.kind == "action":
        if item.owner:
            extras.append(f"담당:{item.owner}")
        if item.due:
            extras.append(f"기한:{item.due}")
        if item.direction:
            extras.append(f"방향:{item.direction}")
        if item.state:
            extras.append(f"상태:{item.state}")
    elif item.kind == "open_point" and item.state:
        extras.append(f"상태:{item.state}")
    elif item.state == "superseded":
        extras.append("상태:superseded")
    if item.replaces is not None:
        extras.append(f"대체:I{item.replaces[0]}-{item.replaces[1]}")
    meta = f" ({', '.join(extras)})" if extras else ""
    return f"  - {tag} [{item.kind}]{meta} {item.text} [#{item.evidence.n}]"


def _render_open_issue(
    issue: Issue,
    links: Collection[int],
    *,
    compact_finished: bool,
    keep_latest_history: bool,
) -> str:
    out = [
        f"[I{issue.no}] {issue.title} ({issue.status})",
        f"  판단: {issue.judgment} [#{issue.evidence.n}]",
    ]
    if links:
        out.append("  관련: " + ", ".join(f"I{other}" for other in sorted(links)))
    if issue.history:
        history = issue.history[-1:] if keep_latest_history else issue.history
        out.append("  이력:")
        for h in history:
            out.append(f"  - {h.at} {h.status}: {h.reason} [#{h.evidence.n}]")
    if issue.items:
        out.append("  항목:")
        for item in issue.items:
            compact = compact_finished and item.state in _FINISHED_STATES
            out.append(_render_item(issue.no, item, compact=compact))
    return "\n".join(out)


def _render_closed_issue(issue: Issue, *, include_decisions: bool) -> str:
    out = [f"[I{issue.no}] {issue.title} ({issue.status})"]
    if include_decisions:
        for item in issue.items:
            if item.kind == "decision":
                out.append(_render_item(issue.no, item, compact=False))
    return "\n".join(out)


def render_card(
    card: IssueCard,
    lines: Sequence[tuple[int, str, str]],
    keep_ns: Collection[int],
    share: int,
) -> str:
    """현재 카드와 반영된 메일 한 줄을 몫(share) 안에 맞춰 렌더링한다.

    줄이는 순서: 1) 오래된 한 줄 제거(keep_ns 유지) → 2) 닫힌 이슈 결정 제거 →
    3) 열린·보류 이슈의 오래된 이력과 완료·취소·대체 항목 축약.
    """
    limit = max(0, share)
    keep = set(keep_ns)
    link_map: dict[int, list[int]] = {}
    for a, b in card.links:
        link_map.setdefault(a, []).append(b)
        link_map.setdefault(b, []).append(a)

    open_issues = [i for i in card.issues if i.status in ACTIVE_ISSUE_STATUSES]
    closed_issues = [i for i in card.issues if i.status not in ACTIVE_ISSUE_STATUSES]
    ordered_lines = sorted(lines, key=lambda row: row[0])

    def build(
        shown_lines: Sequence[tuple[int, str, str]],
        *,
        closed_decisions: bool,
        compact_finished: bool,
        keep_latest_history: bool,
    ) -> str:
        sections: list[str] = [f"요약: {card.summary}"]
        if open_issues:
            sections.append(
                "열린·보류 이슈:\n"
                + "\n".join(
                    _render_open_issue(
                        issue,
                        link_map.get(issue.no, ()),
                        compact_finished=compact_finished,
                        keep_latest_history=keep_latest_history,
                    )
                    for issue in open_issues
                )
            )
        if closed_issues:
            sections.append(
                "해결·취소 이슈:\n"
                + "\n".join(
                    _render_closed_issue(issue, include_decisions=closed_decisions) for issue in closed_issues
                )
            )
        if shown_lines:
            sections.append(
                "반영된 메일:\n" + "\n".join(f"- [{n}] ({meta}) {text}" for n, meta, text in shown_lines)
            )
        return "\n\n".join(sections)

    text = build(ordered_lines, closed_decisions=True, compact_finished=False, keep_latest_history=False)
    if len(text) <= limit:
        return text

    # 1단계: 오래된 반영 메일 한 줄부터 뺀다(keep_ns는 남김).
    shown = list(ordered_lines)
    droppable = [idx for idx, row in enumerate(shown) if row[0] not in keep]
    dropped: set[int] = set()
    for idx in droppable:
        dropped.add(idx)
        remaining_lines = [row for i, row in enumerate(shown) if i not in dropped]
        text = build(
            remaining_lines, closed_decisions=True, compact_finished=False, keep_latest_history=False
        )
        if len(text) <= limit:
            return text
    remaining_lines = [row for i, row in enumerate(shown) if i not in dropped]

    # 2단계: 해결·취소 이슈의 결정 항목을 뺀다.
    text = build(remaining_lines, closed_decisions=False, compact_finished=False, keep_latest_history=False)
    if len(text) <= limit:
        return text

    # 3단계: 열린·보류 이슈의 오래된 이력과 완료·취소·대체 항목을 줄인다.
    text = build(remaining_lines, closed_decisions=False, compact_finished=True, keep_latest_history=True)
    if len(text) <= limit:
        return text

    return text[:limit]


__all__ = [
    "CARD_SHARE_RATIO",
    "NEW_SHARE_RATIO",
    "SHORT_MAX_MAILS",
    "SHORT_RATIO",
    "Reflected",
    "UpdatePlan",
    "is_short",
    "mail_block",
    "plan_update",
    "render_card",
    "render_new",
    "split_batch",
]
