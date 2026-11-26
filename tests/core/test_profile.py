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
    assert doc.qa.max_calls == 8 and doc.qa.time_limit_s == 300
    for value in ({"max_calls": 1}, {"max_calls": 21}, {"time_limit_s": 19}, {"time_limit_s": 601}):
        with pytest.raises(ValidationError):
            SettingsDocument.model_validate({"qa": value})
