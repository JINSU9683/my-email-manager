"""판단할 때마다 다시 읽는 사용자 이름과 주소."""

from dataclasses import dataclass

from mailmgr.core.config import ConfigStore
from mailmgr.core.config.models import ProfileDocument


@dataclass(frozen=True)
class Profile:
    names: tuple[str, ...]
    addresses: tuple[str, ...]


def load_profile(config: ConfigStore) -> Profile:
    value = ProfileDocument.model_validate(config.get("profile", {}))
    return Profile(tuple(value.names), tuple(value.addresses))


def save_profile(config: ConfigStore, profile: Profile) -> None:
    value = ProfileDocument(names=list(profile.names), addresses=list(profile.addresses))
    config.set("profile", value.model_dump())
