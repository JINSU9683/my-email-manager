"""자료 예산 묶음·다시 쌓기 판단·이슈 카드 입력 조립을 검증한다."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from mailmgr.features.interpretation.domain.issue_card import (
    Evidence,
    History,
    Issue,
    IssueCard,
    IssueItem,
)
from mailmgr.features.interpretation.domain.issue_input import (
    Reflected,
    UpdatePlan,
    is_short,
    plan_update,
    render_card,
    render_new,
    split_batch,
)
from mailmgr.features.interpretation.domain.thread_card import Member, assemble, mail_block


def _body_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _member(
    n: int,
    *,
    mail_id: int | None = None,
    at: datetime | None = None,
    body: str = "합성 메일 본문입니다.",
    file_hash: str = "fh0",
) -> Member:
    dt = at or (datetime(2026, 9, 1, 9, 0, tzinfo=UTC) + timedelta(hours=2 * (n - 1)))
    return Member(
        n=n,
        mail_id=mail_id if mail_id is not None else n * 10,
        when=f"{dt:%Y-%m-%d}(화) {dt:%H:%M}",
        sender="이하늘 <sky@example.test>",
        recipients=("박가람 <river@example.test>",),
        mine=False,
        parent_n=None if n == 1 else n - 1,
        restored=False,
        body=body,
        source=body,
        files=(),
        at=dt.isoformat(),
        file_hash=file_hash,
    )


def test_split_batch_cuts_at_latest_12h_gap_only_when_limit_hit() -> None:
    base = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
    times = [base]
    for i in range(1, 11):
        # 4번째 뒤(index 3->4) 15시간, 8번째 뒤(index 7->8) 13시간, 나머지는 2시간 간격
        if i == 4:
            gap = 15
        elif i == 8:
            gap = 13
        else:
            gap = 2
        times.append(times[-1] + timedelta(hours=gap))
    mails = [_member(i + 1, at=t) for i, t in enumerate(times)]
    assert split_batch(mails, share=50_000) == (8, False)
    assert split_batch(mails[:5], share=50_000) == (5, False)


def test_split_batch_daily_mails_not_split_one_by_one() -> None:
    base = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)
    mails = [_member(i + 1, at=base + timedelta(days=i)) for i in range(10)]
    assert split_batch(mails, share=50_000) == (10, False)


def test_split_batch_single_long_mail_is_kept_and_cut() -> None:
    long_body = "긴 본문 내용입니다. " * 200
    m = _member(1, body=long_body)
    share = 400
    assert split_batch([m], share=share) == (1, True)
    rendered = render_new([m], share=share)
    assert len(rendered) <= share
    assert "(잘림)" in rendered


def test_plan_rebuilds_when_reflected_mail_not_indexed() -> None:
    m1, m2 = _member(1), _member(2)
    reflected = {
        10: Reflected(10, _body_hash(m1.source), m1.file_hash),
        99: Reflected(99, _body_hash("제외됨"), "fh0"),
    }
    assert plan_update([m1, m2], reflected, method="llm", input_hash="h1") == UpdatePlan(True, (m1, m2))


def test_plan_rebuilds_on_earlier_mail() -> None:
    # 1번(새로 끼어듦), 2번(이미 반영됨), 3번(뒤에 붙음)
    m1 = _member(1, mail_id=101)
    m2 = _member(2, mail_id=20)
    m3 = _member(3, mail_id=30)
    reflected = {20: Reflected(20, _body_hash(m2.source), m2.file_hash)}
    assert plan_update([m1, m2, m3], reflected, method="llm", input_hash="h1") == UpdatePlan(
        True, (m1, m2, m3)
    )


def test_plan_rebuilds_on_file_hash_change() -> None:
    m1 = _member(1, file_hash="fh-new")
    reflected = {10: Reflected(10, _body_hash(m1.source), "fh-old")}
    assert plan_update([m1], reflected, method="llm", input_hash="h1") == UpdatePlan(True, (m1,))


def test_plan_rebuilds_for_rule_card_and_cleared_hash() -> None:
    m1 = _member(1)
    m2 = _member(2)
    reflected = {10: Reflected(10, _body_hash(m1.source), m1.file_hash)}
    assert plan_update([m1, m2], reflected, method="rule", input_hash="h1") == UpdatePlan(True, (m1, m2))
    assert plan_update([m1, m2], reflected, method="llm", input_hash="") == UpdatePlan(True, (m1, m2))


def test_plan_continues_with_new_tail() -> None:
    m1, m2, m3 = _member(1), _member(2), _member(3)
    reflected = {
        10: Reflected(10, _body_hash(m1.source), m1.file_hash),
        20: Reflected(20, _body_hash(m2.source), m2.file_hash),
    }
    assert plan_update([m1, m2, m3], reflected, method="llm", input_hash="h1") == UpdatePlan(False, (m3,))
    assert plan_update([m1, m2], reflected, method="llm", input_hash="h1") == UpdatePlan(False, ())


def test_is_short_checks_half_budget_and_ten_mails() -> None:
    mails = [_member(i + 1) for i in range(10)]
    assert is_short(mails, data_budget=50_000)
    assert not is_short(mails, data_budget=200)
    assert not is_short([_member(i + 1) for i in range(11)], data_budget=50_000)


def test_render_card_shrinks_in_order() -> None:
    open_done_item = IssueItem(
        no=1,
        kind="action",
        text="박가람이 완료한 아주 긴 업무 항목 설명입니다. " * 4,
        evidence=Evidence(2, "근거 문장입니다."),
        owner="박가람",
        due="9월 3일",
        direction="waiting",
        state="done",
    )
    open_active_item = IssueItem(
        no=2,
        kind="open_point",
        text="미결 항목을 확인해야 합니다.",
        evidence=Evidence(2, "근거 문장입니다."),
        state="open",
    )
    open_issue = Issue(
        no=1,
        title="열린 이슈",
        status="open",
        judgment="아직 확인 중이다.",
        evidence=Evidence(2, "근거 문장입니다."),
        opened_n=2,
        history=(
            History("open", "첫 이력 설명입니다. " * 3, Evidence(2, "근거 문장입니다."), "2026-09-01T09:00Z"),
            History("open", "최근 이력입니다.", Evidence(2, "근거 문장입니다."), "2026-09-02T09:00Z"),
        ),
        items=(open_done_item, open_active_item),
    )
    closed_decision = IssueItem(
        no=1,
        kind="decision",
        text="닫힌 이슈에서 확정한 아주 긴 결정 내용입니다. " * 4,
        evidence=Evidence(1, "근거 문장입니다."),
    )
    closed_issue = Issue(
        no=2,
        title="닫힌 이슈",
        status="resolved",
        judgment="완료되었다.",
        evidence=Evidence(1, "근거 문장입니다."),
        opened_n=1,
        history=(History("resolved", "완료", Evidence(1, "근거 문장입니다."), "2026-09-01T09:00Z"),),
        items=(closed_decision,),
    )
    card = IssueCard("현재 상태 중심 요약입니다.", (open_issue, closed_issue), frozenset())
    lines = [(i, "report", f"메일 {i}의 요약 한 줄 내용입니다. " * 2) for i in range(1, 15)]

    full = render_card(card, lines, keep_ns={2}, share=100_000)
    assert "닫힌 이슈에서 확정한 아주 긴 결정 내용" in full
    assert "박가람이 완료한 아주 긴 업무 항목 설명" in full

    # 1단계: 오래된 한 줄부터 빠지고 keep_ns(2번)는 남는다.
    step1_share = len(full) - 250
    step1 = render_card(card, lines, keep_ns={2}, share=step1_share)
    assert len(step1) <= step1_share
    assert "[2]" in step1
    assert "[1]" not in step1
    assert "닫힌 이슈에서 확정한 아주 긴 결정 내용" in step1

    # 2단계: 한 줄 다 빼도 넘으면 닫힌 이슈 결정이 빠진다.
    no_extra_lines = render_card(card, [(2, "report", lines[1][2])], keep_ns={2}, share=100_000)
    step2_share = len(no_extra_lines) - 80
    step2 = render_card(card, lines, keep_ns={2}, share=step2_share)
    assert len(step2) <= step2_share
    assert "닫힌 이슈" in step2
    assert "닫힌 이슈에서 확정한 아주 긴 결정 내용" not in step2
    assert "박가람이 완료한 아주 긴 업무 항목 설명" in step2

    # 3단계: 그래도 넘으면 열린 이슈 완료 항목이 번호·종류만 남는다.
    step3_share = step2_share - 180
    step3 = render_card(card, lines, keep_ns={2}, share=step3_share)
    assert len(step3) <= step3_share
    assert "I1-1" in step3
    assert "박가람이 완료한 아주 긴 업무 항목 설명" not in step3
    assert "미결 항목을 확인해야 합니다." in step3


def test_mail_block_matches_old_assemble() -> None:
    m1 = _member(1, body="첫 번째 본문입니다.")
    m2 = _member(2, body="두 번째 본문입니다.")
    assembled, _ = assemble("테스트 제목", ("이하늘 <sky@example.test>",), [m1, m2], budget=10_000)
    assert mail_block(m1, m1.body) in assembled
    assert mail_block(m2, m2.body) in assembled


def test_render_new_includes_per_mail_fact_cap_without_affecting_mail_block() -> None:
    m1 = _member(1, body="짧은 본문입니다.")
    m2 = _member(2, body="가" * 350)
    rendered = render_new([m1, m2], share=10_000)
    assert "(사실 최대 1)" in rendered
    assert "(사실 최대 2)" in rendered
    assert "(사실 최대" not in mail_block(m1, m1.body)
