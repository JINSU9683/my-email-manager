"""명시한 프로필과 보낸 편지함의 자동 감지 신원을 함께 쓴다."""

from contextlib import closing
from pathlib import Path

from mailmgr.app.assembly import open_store
from mailmgr.core.config.profile import Profile, save_profile
from mailmgr.features.triage.mailbox import owner_identity
from mailmgr.features.triage.service import Triager


def test_owners_union_profile_and_detected(tmp_path: Path) -> None:
    with closing(open_store(tmp_path)) as store:
        conn = store.writer
        conn.execute("INSERT INTO source(id,kind,display_name) VALUES (1,'outlook','원천')")
        conn.execute("INSERT INTO folder(id,source_id,path,folder_key) VALUES (1,1,'보낸 편지함','sent')")
        conn.execute(
            "INSERT INTO mail(id,sender_name,sender_address,created_at) VALUES (1,'자동 이름','A@X','now')"
        )
        conn.execute(
            "INSERT INTO mail_copy(mail_id,source_id,folder_id,copy_key,match_basis,"
            "first_seen_at,last_seen_at)"
            " VALUES (1,1,1,'c','new','now','now')"
        )
        triager = Triager(conn, None, store.config)
        assert triager.owners() == {"a@x"}
        save_profile(store.config, Profile(("입력 이름",), ("b@x",)))
        assert triager.owners() == {"a@x", "b@x"}
        identity = owner_identity(conn, store.config)
        assert set(identity.names) == {"입력 이름", "자동 이름"}
        assert identity.detected_addresses == ("a@x",)
        assert identity.detected_names == ("자동 이름",)
        save_profile(store.config, Profile((), ()))
        assert triager.owners() == {"a@x"}
