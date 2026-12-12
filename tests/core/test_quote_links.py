"""인용에서 복원한 메일의 적격 판정: 옛 쌍 나열 SQL과 새 도달 SQL의 결과 비교."""

from __future__ import annotations

import random
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mailmgr.app.assembly import open_store
from mailmgr.core.store.quote_links import (
    ELIGIBLE_MAIL_STATE,
    MAIL_STAMP,
    eligible_since,
    representative_carriers,
    restored_carried_since,
    restored_carriers,
    with_carrier_matches,
)

CUTOFF = "2026-01-01T00:00:00Z"
STATES = ("indexed", "record_only", "excluded", None)
DATES = ("2025-06-01T00:00:00Z", "2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z", "", None)

# 고치기 전 SQL(비교 기준선): 인용 행을 사슬 단계마다 다시 읽는다.
LEGACY_CARRIERS = """
restored_carrier(restored_id, carrier_id) AS (
    SELECT b.quoted_mail_id, b.mail_id FROM body_block b
    JOIN mail m ON m.id=b.mail_id AND m.is_restored=0
    JOIN mail r ON r.id=b.quoted_mail_id AND r.is_restored=1
    WHERE b.kind='quote'
    UNION
    SELECT b.quoted_mail_id, c.carrier_id FROM restored_carrier c
    JOIN body_block b ON b.mail_id=c.restored_id AND b.kind='quote'
    JOIN mail r ON r.id=b.quoted_mail_id AND r.is_restored=1
)
"""


def legacy_with_carrier_matches(matching: str) -> str:
    """고치기 전 SQL(비교 기준선): (복원 메일, 실제 메일) 쌍을 모두 만든 뒤 거른다."""
    return (
        f"WITH RECURSIVE {LEGACY_CARRIERS}, matching(id) AS MATERIALIZED ({matching})"  # noqa: S608
        " SELECT id FROM matching UNION"
        " SELECT c.restored_id FROM restored_carrier c"
        " JOIN matching m ON m.id=c.carrier_id"
        " JOIN mail_status s ON s.mail_id=c.restored_id"
        f" WHERE s.state IN {ELIGIBLE_MAIL_STATE}"
    )


def legacy_eligible_since(stamp: str) -> str:
    return legacy_with_carrier_matches(
        "SELECT m.id FROM mail m JOIN mail_status s ON s.mail_id=m.id"  # noqa: S608
        f" WHERE s.state IN {ELIGIBLE_MAIL_STATE} AND ({MAIL_STAMP}) >= {stamp}"
    )


def seed_random_quotes(conn: sqlite3.Connection, seed: int, count: int = 40) -> None:
    """실제·복원 메일이 섞이고 순환·자기 인용·실제 메일을 가리키는 인용까지 있는 무작위 저장소."""
    rng = random.Random(seed)  # noqa: S311 - 시험 자료
    for mid in range(1, count + 1):
        restored = rng.random() < 0.6
        conn.execute(
            "INSERT INTO mail(id,is_restored,subject,sender_address,sent_at,received_at,created_at)"
            " VALUES (?,?,?,?,?,?,'2026-06-01T00:00:00Z')",
            (
                mid,
                restored,
                f"제목 {mid}",
                f"u{mid % 5}@co.kr",
                rng.choice(DATES),
                None if restored else rng.choice(DATES),
            ),
        )
        if (state := rng.choices(STATES, (6, 2, 2, 1))[0]) is not None:
            conn.execute(
                "INSERT INTO triage_result(mail_id,state,decided_by,decided_at) VALUES (?,?,'rule','now')",
                (mid, state),
            )
    for mid in range(1, count + 1):
        for seq in range(rng.randrange(4)):
            conn.execute(
                "INSERT INTO body_block(mail_id,seq,kind,text_md,quoted_mail_id) VALUES (?,?,?,'글',?)",
                (mid, seq, rng.choice(("quote", "quote", "new")), rng.choice([None, *range(1, count + 1)])),
            )


@pytest.mark.parametrize("seed", range(12))
def test_carrier_matches_equal_legacy_pairs(tmp_path: Path, seed: int) -> None:
    with closing(open_store(tmp_path)) as store:
        with store.batch() as conn:
            seed_random_quotes(conn, seed)
        conn = store.writer

        def ids(sql: str, *args: object) -> list[int]:
            return sorted(int(row[0]) for row in conn.execute(sql, args))

        for cutoff in (CUTOFF, "2020-01-01T00:00:00Z", "2030-01-01T00:00:00Z"):
            assert ids(eligible_since("?"), cutoff) == ids(legacy_eligible_since("?"), cutoff)
        for matching in ("SELECT id FROM mail WHERE id%3=0", "SELECT id FROM mail WHERE 0"):
            assert ids(with_carrier_matches(matching)) == ids(legacy_with_carrier_matches(matching))

        carriers: dict[int, set[int]] = {}
        first: dict[int, int] = {}
        for restored, carrier in conn.execute(
            "WITH RECURSIVE "  # noqa: S608
            + LEGACY_CARRIERS
            + " SELECT c.restored_id,c.carrier_id FROM restored_carrier c JOIN mail m ON m.id=c.carrier_id"
            " ORDER BY NULLIF(m.sent_at,'') IS NULL,m.sent_at,m.id"
        ):
            carriers.setdefault(restored, set()).add(carrier)
            first.setdefault(restored, carrier)
        assert restored_carriers(conn) == carriers
        assert representative_carriers(conn) == first


def test_restored_carried_since_follows_chain_and_stops_at_real_mail(tmp_path: Path) -> None:
    """기간 안 실제 메일 → 복원 → 복원 사슬만 따라가고, 순환과 실제 메일에서 멈춘다."""
    with closing(open_store(tmp_path)) as store:
        with store.batch() as conn:
            for mid, restored, sent in (
                (1, 0, "2026-06-01T00:00:00Z"),
                (2, 0, "2025-06-01T00:00:00Z"),
                (10, 1, "2024-01-01T00:00:00Z"),
                (11, 1, "2024-01-01T00:00:00Z"),
                (12, 1, "2024-01-01T00:00:00Z"),
                (13, 1, "2024-01-01T00:00:00Z"),
            ):
                conn.execute(
                    "INSERT INTO mail(id,is_restored,sent_at,created_at) VALUES (?,?,?,'now')",
                    (mid, restored, sent),
                )
                conn.execute(
                    "INSERT INTO triage_result(mail_id,state,decided_by,decided_at)"
                    " VALUES (?,'indexed','rule','now')",
                    (mid,),
                )
            # 1 → 10 → 11 → 10(순환), 11 → 2(실제) → 12, 기간 밖 2만 13을 싣는다.
            for mid, seq, quoted in (
                (1, 0, 10),
                (10, 0, 11),
                (11, 0, 10),
                (11, 1, 2),
                (2, 0, 12),
                (2, 1, 13),
            ):
                conn.execute(
                    "INSERT INTO body_block(mail_id,seq,kind,text_md,quoted_mail_id)"
                    " VALUES (?,?,'quote','글',?)",
                    (mid, seq, quoted),
                )
        rows = store.writer.execute(restored_carried_since("?"), (CUTOFF,))
        assert sorted(row[0] for row in rows) == [10, 11]
