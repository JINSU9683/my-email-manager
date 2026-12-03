"""질문 에이전트 스킬: 파일 읽기, 목록, read_skill 도구."""

from pathlib import Path

import pytest

from mailmgr.core.config import ConfigStore
from mailmgr.features.qa.skills import load_skills, parse_skill


def _write(root: Path, folder: str, text: str) -> None:
    path = root / "skills" / folder / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _skill_text(name: str, description: str, body: str = "1. 절차", *, extra: str = "") -> str:
    return f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}\n"


def test_parse_invocation_and_mode() -> None:
    user = parse_skill(_skill_text("test", "설명", extra="invocation: user\nmode: interactive\n"), "test")
    auto = parse_skill(_skill_text("test", "설명"), "test")
    assert (user.invocation, user.mode) == ("user", "interactive")
    assert (auto.invocation, auto.mode) == ("auto", None)


@pytest.mark.parametrize(
    ("name", "extra"),
    [
        ("bad", "invocation: always\n"),
        ("bad", "mode: chat\n"),
        ("bad", "mode: interactive\ninvocation: auto\n"),
        ("compact", ""),
    ],
)
def test_invalid_invocation_or_mode_skipped(tmp_path: Path, name: str, extra: str) -> None:
    _write(tmp_path, name, _skill_text(name, "설명", extra=extra))
    assert load_skills(ConfigStore(tmp_path)) == load_skills()


def test_package_period_digest_loads() -> None:
    digest = next(s for s in load_skills() if s.name == "period_digest")
    assert len(digest.description) <= 200 and "기간" in digest.description
    assert "list_mails" in digest.body and "thread_status" in digest.body
    assert not digest.body.startswith("---")


def test_package_reply_skill() -> None:
    reply = next(s for s in load_skills() if s.name == "reply")
    assert (reply.invocation, reply.mode) == ("user", "interactive")
    assert len(reply.body) <= 2800
    for text in (
        "thread_status",
        'list_mails(sender="me", to=',
        'sh(command="cat mails/',
        "➡️",
        "이대로 쓸까요",
    ):
        assert text in reply.body
    assert "확인 요청을 보낸 담당자" not in reply.body
    assert "(간결한 존댓말 / 공식 보고체)" not in reply.body
    assert "인사·맺음·서명" not in reply.body
    assert "서명은 넣지 않는다" in reply.body
    assert "서명 블록" in reply.body and "찾거나 옮기지 않는다" in reply.body
    assert "서명은 묻거나 추천하지 않는다" in reply.body
    assert [line for line in reply.body.splitlines() if "[확인 필요]" in line] == [
        line for line in reply.body.splitlines() if "`[확인 필요]`를 쓰지 않는다" in line
    ]


def test_config_skill_overrides_package(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    _write(tmp_path, "period_digest", _skill_text("period_digest", "덮어쓴 설명", "덮어쓴 본문"))
    _write(tmp_path, "extra_one", _skill_text("extra_one", "다른 스킬"))
    skills = load_skills(config)
    assert tuple(s.name for s in skills) == ("extra_one", "period_digest", "reply")
    digest = skills[1]
    assert (digest.description, digest.body) == ("덮어쓴 설명", "덮어쓴 본문")


@pytest.mark.parametrize(
    "folder,text",
    [
        ("no_head", "머리글 없이 본문만\n"),
        ("other_name", _skill_text("period_digest", "이름이 폴더와 다름")),
        ("Bad-Name", _skill_text("Bad-Name", "이름 형식 틀림")),
        ("too_long", _skill_text("too_long", "가" * 201)),
    ],
)
def test_invalid_skill_files_are_skipped(tmp_path: Path, folder: str, text: str) -> None:
    _write(tmp_path, folder, text)
    assert load_skills(ConfigStore(tmp_path)) == load_skills()


def test_parse_skill_reads_head_and_body() -> None:
    skill = parse_skill(_skill_text("abc", "설명 한 줄", "\n본문\n둘째 줄\n"), "abc")
    assert (skill.name, skill.description, skill.body) == ("abc", "설명 한 줄", "본문\n둘째 줄")
    with pytest.raises(ValueError):
        parse_skill(_skill_text("abc", ""), "abc")


# --- 목록과 read_skill 도구 (Task 2) ---

from dataclasses import replace  # noqa: E402

from langchain_core.messages import SystemMessage  # noqa: E402

from mailmgr.features.qa.domain.ledger import Ledger  # noqa: E402
from mailmgr.features.qa.domain.limits import Budget  # noqa: E402
from mailmgr.features.qa.graph import run  # noqa: E402
from mailmgr.features.qa.skills import SKILL_BANNER, Skill, skill_catalog  # noqa: E402
from mailmgr.features.qa.tools import TOOL_RESULT_CHARS, Executor  # noqa: E402

from .fakes import setup, tool  # noqa: E402

DIGEST = Skill("period_digest", "기간 정리 질문", "1. list_mails로 본다\n2. thread_status로 확인한다")
OTHER = Skill("other_skill", "다른 질문", "다른 절차")


def _executor(*skills: Skill, mode: str = "grader") -> tuple[Executor, Ledger]:
    ledger = Ledger()
    deps = replace(setup(), skills=skills)
    return Executor(deps, ledger, Budget(), lambda: None, evidence_mode=mode), ledger  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", ["grader", "direct"])
def test_executor_adds_read_skill_only_with_skills(mode: str) -> None:
    names = [s.name for s in _executor(mode=mode)[0].specs]
    assert "read_skill" not in names
    names = [s.name for s in _executor(DIGEST, OTHER, mode=mode)[0].specs]
    assert names.index("read_skill") == names.index("submit_answer") - 1
    spec = next(s for s in _executor(DIGEST, OTHER, mode=mode)[0].specs if s.name == "read_skill")
    assert spec.description == "스킬 목록의 스킬 본문을 읽는다"
    assert spec.parameters["properties"]["name"]["enum"] == ["period_digest", "other_skill"]
    assert spec.parameters["required"] == ["name"]


def test_read_skill_returns_body_without_ledger() -> None:
    executor, ledger = _executor(DIGEST)
    text = executor.execute(tool("read_skill", name="period_digest"))
    assert text.startswith(SKILL_BANNER + "\n") and DIGEST.body in text
    assert not ledger.numbers
    assert executor.steps[-1]["tool"] == "read_skill"
    again = executor.execute(tool("read_skill", name="period_digest"))
    assert "이미 읽은 스킬입니다" in again and DIGEST.body not in again


def test_read_skill_rejects_unknown_name() -> None:
    executor, ledger = _executor(DIGEST)
    assert "올바르지" in executor.execute(tool("read_skill", name="nope"))
    assert not ledger.numbers


def test_read_skill_truncates_long_body() -> None:
    executor, _ = _executor(Skill("long_one", "긴 스킬", "가" * 4000))
    text = executor.execute(tool("read_skill", name="long_one"))
    assert len(text) <= TOOL_RESULT_CHARS and text.endswith("…(잘림)")


def test_skill_catalog_lists_name_and_description() -> None:
    assert skill_catalog(()) == ""
    assert skill_catalog((DIGEST, OTHER)).splitlines() == [
        "스킬 목록: 질문이 설명에 맞으면 먼저 read_skill로 본문을 읽고 그 절차를 따른다.",
        "- period_digest: 기간 정리 질문",
        "- other_skill: 다른 질문",
    ]


def _systems(deps) -> list[str]:  # type: ignore[no-untyped-def]
    stage, messages, _, _ = deps.llm.calls[0]
    assert stage == "qa_main"
    return [m.text for m in messages if isinstance(m, SystemMessage)]


def test_main_system_addendum_lists_skills() -> None:
    deps = replace(setup(tool("submit_answer", answer="", not_found=[])), skills=(DIGEST, OTHER))
    run("이번 주 주요 이슈", deps=deps)
    assert any(skill_catalog((DIGEST, OTHER)) in text for text in _systems(deps))
    plain = setup(tool("submit_answer", answer="", not_found=[]))
    run("이번 주 주요 이슈", deps=plain)
    assert not any("스킬 목록" in text for text in _systems(plain))


def test_new_turn_can_read_skill_again() -> None:
    first, _ = _executor(DIGEST)
    first.execute(tool("read_skill", name="period_digest"))
    second, _ = _executor(DIGEST)  # 메인 그래프는 턴마다 새 실행기를 만든다.
    assert DIGEST.body in second.execute(tool("read_skill", name="period_digest"))


def test_user_skill_hidden_from_model() -> None:
    from mailmgr.features.qa.graph import main_addendum
    from mailmgr.features.qa.tools import main_specs

    user = Skill("manual", "설명", "절차", invocation="user")
    deps = replace(setup(), skills=(DIGEST, user))
    spec = next(spec for spec in main_specs("grader", deps.skills) if spec.name == "read_skill")
    assert spec.parameters["properties"]["name"]["enum"] == ["period_digest"]
    assert user.name not in main_addendum(deps, "grader", False)
