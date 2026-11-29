"""판단할 때마다 다시 읽는 사용자 이름·주소와 주요 업무."""

from dataclasses import dataclass

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import ProfileDocument


@dataclass(frozen=True)
class Profile:
    names: tuple[str, ...]
    addresses: tuple[str, ...]
    work: str = ""  # 주요 업무 한 문장


def load_profile(config: ConfigStore) -> Profile:
    value = ProfileDocument.model_validate(config.get("profile", {}))
    return Profile(tuple(value.names), tuple(value.addresses), value.work)


def save_profile(config: ConfigStore, profile: Profile) -> None:
    value = ProfileDocument(names=list(profile.names), addresses=list(profile.addresses), work=profile.work)
    config.set("profile", value.model_dump())
