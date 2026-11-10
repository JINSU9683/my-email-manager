"""등재 규칙의 조건·예외·처리 중지와 입력 한도를 검사한다."""

from dataclasses import replace

import pytest

from mailmgr.features.triage.domain.rules import MailFacts
from mailmgr.features.triage.domain.user_rules import Condition, UserRule, first_rule, matches, validate_rule


def facts() -> MailFacts:
    return MailFacts(
        "김보낸",
        "sender@EXAMPLE.test",
        "주간 보고",
        1,
        True,
        ["Budget.xlsx"],
        "회의 새 본문",
        recipient_text=("나 <me@example.test>",),
        folders=("받은 편지함/프로젝트",),
        cc_owner=False,
        only_owner=True,
        has_attachments=True,
    )


@pytest.mark.parametrize(
    "kind,values",
    [
        ("sender", ("@example.TEST",)),
        ("sender", ("김보",)),
        ("recipient", ("ME@",)),
        ("only_me", ()),
        ("to_me", ()),
        ("subject", ("보고",)),
        ("body", ("새 본문",)),
        ("subject_or_body", ("없는 값", "회의")),
        ("has_attachment", ()),
        ("attachment_name", ("BUDGET",)),
        ("folder", ("프로젝트",)),
    ],
)
def test_condition_kinds(kind: str, values: tuple[str, ...]) -> None:
    rule = UserRule(1, "시험", True, 0, (Condition(kind, values),), (), "excluded")
    assert matches(rule, facts())
    assert not matches(replace(rule, exceptions=rule.conditions), facts())


def test_boolean_and_and_or_order_disabled() -> None:
    f = facts()
    cc = UserRule(1, "참조", True, 0, (Condition("cc_me"),), (), "record_only")
    assert not matches(cc, f)
    assert matches(cc, replace(f, cc_owner=True))
    no = replace(cc, conditions=(Condition("subject", ("없음",)),))
    yes = replace(cc, id=2, conditions=(Condition("subject", ("없음", "보고")),))
    assert not matches(replace(yes, conditions=(*yes.conditions, *no.conditions)), f)
    assert first_rule([no, replace(yes, enabled=False), yes, replace(yes, id=3)], f) == yes
    assert first_rule([replace(yes, enabled=False)], f) is None
    assert not matches(
        replace(yes, conditions=(Condition("has_attachment"),)),
        replace(f, has_attachments=False, attachments=[]),
    )


@pytest.mark.parametrize(
    "conditions",
    [
        (),
        (Condition("unknown"),),
        (Condition("sender"),),
        (Condition("sender", (" ",)),),
        (Condition("sender", ("x" * 201,)),),
        (Condition("sender", tuple(str(i) for i in range(21))),),
        (Condition("to_me", ("x",)),),
        tuple(Condition("to_me") for _ in range(13)),
    ],
)
def test_validation_rejects_unsafe_conditions(conditions: tuple[Condition, ...]) -> None:
    with pytest.raises(ValueError):
        validate_rule(UserRule(1, "시험", True, 0, conditions, (), "indexed"))
