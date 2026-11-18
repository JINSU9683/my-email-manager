"""MAILMGR_TEST_SCALE=1: 합성 5만 통에서 실제 API 응답 시간을 측정한다."""

import json
import os
from pathlib import Path
from time import perf_counter

import pytest

from features.viewer.test_mailbox import add_mail, mailbox, page  # noqa: F401

pytestmark = pytest.mark.skipif(os.environ.get("MAILMGR_TEST_SCALE") != "1", reason="대용량 측정 옵트인")


@pytest.mark.timing
def test_mailbox_50000(mailbox: tuple, tmp_path: Path) -> None:  # noqa: F811 - pytest 공유 fixture
    store, client = mailbox
    with store.batch() as conn:
        conn.execute("INSERT INTO source(id,kind,display_name) VALUES (1,'pst','합성')")
        conn.execute("INSERT INTO folder(id,source_id,path,folder_key) VALUES (1,1,'받은 편지함','in')")
        for mid in range(1, 50001):
            add_mail(
                store,
                mid,
                thread=(mid + 1) // 2,
                date=f"2026-11-{1 + (mid // 3600) % 10:02d}T{mid % 24:02d}:{mid % 60:02d}:00Z",
            )
            conn.execute(
                "INSERT INTO recipient(mail_id,seq,kind,name,address) VALUES (?,0,'to','나','me@test')",
                (mid,),
            )
            conn.execute(
                "INSERT INTO mail_copy(mail_id,source_id,folder_id,copy_key,match_basis,"
                "first_seen_at,last_seen_at) VALUES (?,1,1,?,'new','now','now')",
                (mid, str(mid)),
            )
    results = {}
    for view in ("thread", "mail"):
        started = perf_counter()
        first = page(client, view=view)
        results[f"{view}_first"] = perf_counter() - started
        started = perf_counter()
        page(client, view=view, folder=1, sender="a@", **{"from": "2026-11-05"})
        results[f"{view}_filter"] = perf_counter() - started
        started = perf_counter()
        second = page(client, view=view, cursor=first["next_cursor"])
        results[f"{view}_next"] = perf_counter() - started
        assert len(first["items"]) == len(second["items"]) == 50
    path = Path(os.environ.get("MAILMGR_MAILBOX_PERF_RESULT", str(tmp_path / "mailbox-perf.json")))
    path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(json.dumps(results), flush=True)
    for name, value in results.items():
        assert value < (0.5 if name.endswith("next") else 1.0), (name, value)
