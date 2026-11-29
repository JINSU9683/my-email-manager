"""질문 에이전트 스킬: 파일 읽기, 목록, read_skill 도구."""

from pathlib import Path

import pytest

from mailmgr.core.config import ConfigStore
from mailmgr.features.qa.skills import load_skills, parse_skill


def _write(root: Path, folder: str, text: str) -> None:
    path = root / "skills" / folder / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _skill_text(name: str, description: str, body: str = "1. 절차") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n{body}\n"


def test_package_period_digest_loads() -> None:
    skills = load_skills()
    assert tuple(s.name for s in skills) == ("period_digest",)
    digest = skills[0]
    assert len(digest.description) <= 200 and "기간" in digest.description
    assert "list_mails" in digest.body and "thread_status" in digest.body
    assert not digest.body.startswith("---")


def test_config_skill_overrides_package(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    _write(tmp_path, "period_digest", _skill_text("period_digest", "덮어쓴 설명", "덮어쓴 본문"))
    _write(tmp_path, "extra_one", _skill_text("extra_one", "다른 스킬"))
    skills = load_skills(config)
    assert tuple(s.name for s in skills) == ("extra_one", "period_digest")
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
    assert tuple(s.name for s in load_skills(ConfigStore(tmp_path))) == ("period_digest",)


def test_parse_skill_reads_head_and_body() -> None:
    skill = parse_skill(_skill_text("abc", "설명 한 줄", "\n본문\n둘째 줄\n"), "abc")
    assert (skill.name, skill.description, skill.body) == ("abc", "설명 한 줄", "본문\n둘째 줄")
    with pytest.raises(ValueError):
        parse_skill(_skill_text("abc", ""), "abc")
