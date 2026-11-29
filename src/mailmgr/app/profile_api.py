"""DB 쓰기 잠금 없이 사용자 프로필을 읽고 저장한다."""

from collections.abc import Callable
from contextlib import closing

from fastapi import APIRouter

from mailmgr.core.config.models import ProfileDocument
from mailmgr.core.config.profile import Profile, load_profile, save_profile
from mailmgr.core.store import Store
from mailmgr.features.triage.mailbox import owner_identity


def make_router(get_store: Callable[[], Store]) -> APIRouter:
    router = APIRouter(prefix="/api/settings/profile")

    @router.get("")
    def read() -> dict[str, object]:
        store = get_store()
        profile = load_profile(store.config)
        with closing(store.reader()) as conn:
            identity = owner_identity(conn, store.config)
        return {
            "names": profile.names,
            "addresses": profile.addresses,
            "work": profile.work,
            "detected_names": identity.detected_names,
            "detected_addresses": identity.detected_addresses,
        }

    @router.put("")
    def save(value: ProfileDocument) -> dict[str, object]:
        save_profile(get_store().config, Profile(tuple(value.names), tuple(value.addresses), value.work))
        return read()

    return router
