"""사용자 프로필의 파일 저장과 입력 한도."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import SettingsDocument
from mailmgr.core.config.profile import Profile, load_profile, save_profile


def test_profile_roundtrip_and_validation(tmp_path: Path) -> None:
    config = ConfigStore(tmp_path)
    assert load_profile(config) == Profile((), ())
    save_profile(config, Profile(("홍길동", "Hong"), ("Me@Example.test", "me@example.test")))
    assert load_profile(config) == Profile(("홍길동", "Hong"), ("me@example.test",))
    config.path("settings.yaml").write_text(
        "profile:\n  names: [다른 이름]\n  addresses: [OTHER@example.test]\n", encoding="utf-8"
    )
    assert load_profile(config) == Profile(("다른 이름",), ("other@example.test",))


def test_profile_work_is_one_normalized_sentence(tmp_path: Path) -> None:
    # 2026-11-29 사용자 결정: 주요 업무 한 문장(200자)을 직접 적는다. 비어 있으면 빈 글.
    config = ConfigStore(tmp_path)
    assert load_profile(config).work == ""
    save_profile(config, Profile(("홍길동",), ("me@x",), "  모터 제어 SW\n검증과 일정 관리  "))
    assert load_profile(config) == Profile(("홍길동",), ("me@x",), "모터 제어 SW 검증과 일정 관리")
    with pytest.raises(ValidationError):
        save_profile(config, Profile((), (), "가" * 201))


@pytest.mark.parametrize(
    "profile",
    [
        Profile(tuple(str(i) for i in range(11)), ()),
        Profile(("가" * 101,), ()),
        Profile((), tuple(f"u{i}@x" for i in range(21))),
        Profile((), ("bad-address",)),
        Profile((), ("a b@x",)),
        Profile((), ("a" * 253 + "@x",)),
    ],
)
def test_profile_rejects_invalid_values(tmp_path: Path, profile: Profile) -> None:
    with pytest.raises(ValidationError):
        save_profile(ConfigStore(tmp_path), profile)
    assert not (tmp_path / "settings.yaml").exists()


def test_qa_document_defaults_and_ranges() -> None:
    doc = SettingsDocument()
    assert doc.qa.max_calls == 20 and doc.qa.time_limit_s == 300  # 2026-11-29 기본 20회
    for value in ({"max_calls": 1}, {"max_calls": 21}, {"time_limit_s": 19}, {"time_limit_s": 601}):
        with pytest.raises(ValidationError):
            SettingsDocument.model_validate({"qa": value})
