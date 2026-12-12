"""남은 메일 수(pending_pipeline·pending_pipeline_count)의 같음과 합성 회사 규모 속도 시험."""

from __future__ import annotations

import sqlite3
import statistics
import time
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from mailmgr.app.assembly import open_store
from mailmgr.app.build.waves import _scope, pending_pipeline, pending_pipeline_count
from mailmgr.core.store.quote_links import eligible_since
from mailmgr.features.attachments.office import office_pending
from mailmgr.features.attachments.service import extraction_pending
from mailmgr.features.ingestion.normalize import NORMALIZER_VERSION, normalization_pending
from mailmgr.features.ingestion.okf import FORMAT_VERSION, rendering_cleanup, rendering_pending
from mailmgr.features.search.service import indexing_cleanup, indexing_pending
from mailmgr.features.triage.service import triage_pending


def _legacy_scope(
    mail_ids: Sequence[int] | None = None, cutoff: str | None = None
) -> tuple[str, tuple[Any, ...]]:
    """고치기 전 SQL 조합(비교 기준선): m.id IN (eligible_since('?')) 중첩 형태."""
    normalize, triage, *downstream = [
        f()
        for f in (
            normalization_pending,
            triage_pending,
            extraction_pending,
            office_pending,
            rendering_pending,
            indexing_pending,
        )
    ]
    condition = "(" + normalize[0] + ") OR (" + triage[0] + ") OR (s.state!='excluded' AND ("
    condition += " OR ".join("(" + predicate + ")" for predicate, _ in downstream) + "))"
    cleanup = [rendering_cleanup(), indexing_cleanup()]
    condition += " OR (s.state='excluded' AND (" + " OR ".join("(" + p + ")" for p, _ in cleanup) + "))"
    sql = (
        " FROM mail m LEFT JOIN mail_status s ON s.mail_id=m.id"
        " WHERE (m.is_restored=0 OR s.state IN ('indexed','record_only')) AND (" + condition + ")"
    )
    args: tuple[Any, ...] = (
        *normalize[1],
        *triage[1],
        *(arg for _, values in [*downstream, *cleanup] for arg in values),
    )
    if cutoff is not None:
        sql += (
            " AND ((m.is_restored=0 AND COALESCE(NULLIF(m.received_at,''),m.sent_at)>=?)"
            " OR (m.is_restored=1 AND m.id IN (" + eligible_since("?") + ")))"
        )
        args = (*args, cutoff, cutoff)
    if mail_ids is not None:
        sql += " AND m.id IN (" + ",".join("?" for _ in mail_ids) + ")"
        args = (*args, *mail_ids)
    return sql, args


def _legacy_pending_pipeline(conn: sqlite3.Connection, limit: int, cutoff: str | None = None) -> list[int]:
    scope, args = _legacy_scope(cutoff=cutoff)
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT m.id" + scope + " ORDER BY COALESCE(m.received_at,m.sent_at) DESC,m.id DESC LIMIT ?",
            (*args, limit),
        )
    ]


def _legacy_pending_pipeline_count(
    conn: sqlite3.Connection, mail_ids: Sequence[int] | None = None, cutoff: str | None = None
) -> int:
    scope, args = _legacy_scope(mail_ids, cutoff)
    return int(conn.execute("SELECT COUNT(*)" + scope, args).fetchone()[0])


def _stage_versions() -> dict[str, str]:
    return {
        "triage.classify": str(triage_pending()[1][1]),
        "attachments.extract": str(extraction_pending()[1][2]),
        "attachments.office": str(office_pending()[1][1]),
        "ingestion.okf_render": str(FORMAT_VERSION),
        "search.index": str(indexing_pending()[1][1]),
    }


def _mark_done(conn: sqlite3.Connection, mail_ids: Sequence[int], *, indexed: bool = True) -> None:
    versions = _stage_versions()
    conn.executemany(
        "INSERT OR REPLACE INTO mail_body(mail_id,body_source,new_body_md,normalizer_version,signature_md)"
        " VALUES (?,'html','본문',?,'')",
        [(mid, NORMALIZER_VERSION) for mid in mail_ids],
    )
    if indexed:
        conn.executemany(
            "INSERT OR REPLACE INTO index_source(owner_kind,owner_key,input_hash,triage_state,"
            "embed_model,indexed_at) VALUES ('mail',?,'h','indexed','m','2026-06-01T00:00:00Z')",
            [(str(mid),) for mid in mail_ids],
        )
    for stage, ver in versions.items():
        conn.executemany(
            "INSERT OR REPLACE INTO job_mail_done(stage,mail_id,version,revision) VALUES (?,?,?,0)",
            [(stage, mid, ver) for mid in mail_ids],
        )


def _seed_mixed_fixture(conn: sqlite3.Connection) -> None:
    """실제·복원·인용 사슬·제외 정리 대상·빈 received_at 등 경계 사례를 한 저장소에 심는다."""
    mails = [
        # (id, is_restored, sent_at, received_at, captured, attempted)
        # 1: 시작일 전 실제 메일(미처리)
        (1, 0, "2025-11-01T00:00:00Z", "2025-11-01T01:00:00Z", 1, 0),
        # 2: 시작일 이후 실제 메일(미처리, 정상)
        (2, 0, "2026-02-01T00:00:00Z", "2026-02-01T01:00:00Z", 1, 0),
        # 3: received_at='' 이고 sent_at >= cutoff 인 실제 메일(미처리)
        (3, 0, "2026-03-01T00:00:00Z", "", 1, 0),
        # 4: received_at=NULL 이고 sent_at >= cutoff 인 실제 메일(완료, 복원 메일 10·11의 전달 메일)
        (4, 0, "2026-04-01T00:00:00Z", None, 1, 1),
        # 5: 시작일 전 실제 메일(완료, 복원 메일 12의 전달 메일)
        (5, 0, "2025-05-01T00:00:00Z", "2025-05-01T00:00:00Z", 1, 1),
        # 6: 제외 상태인데 index_source가 남아 정리 대상인 실제 메일(>= cutoff)
        (6, 0, "2026-05-01T00:00:00Z", "2026-05-01T00:00:00Z", 1, 1),
        # 7: 제외 상태인데 정리 끝난 실제 메일(>= cutoff)
        (7, 0, "2026-05-02T00:00:00Z", "2026-05-02T00:00:00Z", 1, 1),
        # 8: 제외 상태이고 정리 대상이지만 시작일 전 실제 메일
        (8, 0, "2025-06-01T00:00:00Z", "2025-06-01T00:00:00Z", 1, 1),
        # 9: 완료된 실제 메일(>= cutoff)
        (9, 0, "2026-06-01T00:00:00Z", "2026-06-01T00:00:00Z", 1, 1),
        # 10: 복원 메일(sent_at < cutoff, 실제 메일 4가 직접 인용, indexed, 미처리)
        (10, 1, "2024-01-01T00:00:00Z", None, 1, 1),
        # 11: 복원 메일(sent_at < cutoff, 복원 메일 10이 인용 -> 2단계 사슬, record_only, 미처리)
        (11, 1, "2023-01-01T00:00:00Z", None, 1, 1),
        # 12: 복원 메일(sent_at < cutoff, 시작일 전 실제 메일 5만 인용 -> 시작일 제외, indexed, 미처리)
        (12, 1, "2024-02-01T00:00:00Z", None, 1, 1),
        # 13: 복원 메일(sent_at >= cutoff 직접 충족, 전달 메일 없음, indexed, 미처리)
        (13, 1, "2026-04-15T00:00:00Z", None, 1, 1),
        # 14: 복원 메일(전달 메일 4가 인용하지만 excluded -> 대상 아님)
        (14, 1, "2024-03-01T00:00:00Z", None, 1, 1),
        # 15: 복원 메일(전달 메일 4가 인용하지만 triage 상태 없음 -> 대상 아님)
        (15, 1, "2024-04-01T00:00:00Z", None, 1, 1),
        # 16: 복원 메일(전달 메일 4가 인용, indexed, 이미 완료)
        (16, 1, "2024-05-01T00:00:00Z", None, 1, 1),
        # 17: 복원 메일(sent_at=NULL, 전달 메일 4가 인용, indexed, 미처리)
        (17, 1, None, None, 1, 1),
    ]
    conn.executemany(
        "INSERT INTO mail(id,is_restored,subject,sender_address,sent_at,received_at,created_at,"
        "captured_event_id,normalization_attempted_event_id)"
        " VALUES (?,?,?, 'a@co.kr', ?, ?, '2026-06-01T00:00:00Z', ?, ?)",
        [(m[0], m[1], f"제목 {m[0]}", m[2], m[3], m[4], m[5]) for m in mails],
    )
    # 인용 사슬: 4 -> 10 -> 11, 4 -> 14, 4 -> 15, 4 -> 16, 4 -> 17, 5 -> 12
    conn.executemany(
        "INSERT INTO body_block(mail_id,seq,kind,text_md,quoted_mail_id) VALUES (?,?, 'quote', '인용', ?)",
        [
            (4, 0, 10),
            (10, 0, 11),
            (4, 1, 14),
            (4, 2, 15),
            (4, 3, 16),
            (4, 4, 17),
            (5, 0, 12),
        ],
    )
    triage_states = [
        (4, "indexed"),
        (5, "indexed"),
        (6, "excluded"),
        (7, "excluded"),
        (8, "excluded"),
        (9, "indexed"),
        (10, "indexed"),
        (11, "record_only"),
        (12, "indexed"),
        (13, "indexed"),
        (14, "excluded"),
        (16, "indexed"),
        (17, "indexed"),
    ]
    conn.executemany(
        "INSERT INTO triage_result(mail_id,state,decided_by,decided_at)"
        " VALUES (?,?,'rule','2026-06-01T00:00:00Z')",
        triage_states,
    )
    _mark_done(conn, [4, 5, 9, 16], indexed=True)
    # 7: 제외 완료(index_source 없음)
    _mark_done(conn, [7], indexed=False)
    # 6·8: 제외됐지만 index_source가 남아 정리 대상
    _mark_done(conn, [6, 8], indexed=True)


def _seed_company_scale(conn: sqlite3.Connection, *, all_done: bool) -> tuple[int, int]:
    """회사 PC 규모(실제 ~1909·복원 ~1846·인용 사슬)의 합성 저장소를 만든다."""
    real_n, rest_n = 1909, 1846
    conn.executemany(
        "INSERT INTO mail(id,is_restored,subject,sender_address,sent_at,received_at,created_at,"
        "captured_event_id,normalization_attempted_event_id)"
        " VALUES (?,0,?,?,?, ?, '2026-06-01T00:00:00Z', 1, 1)",
        [
            (
                i,
                f"실제 {i}",
                f"u{i % 50}@co.kr",
                "2025-06-01T00:00:00Z" if i <= 30 else "2026-06-01T00:00:00Z",
                "2025-06-01T00:00:00Z" if i <= 30 else "2026-06-01T00:00:00Z",
            )
            for i in range(1, real_n + 1)
        ],
    )
    conn.executemany(
        "INSERT INTO mail(id,is_restored,subject,sender_address,sent_at,received_at,created_at,"
        "captured_event_id,normalization_attempted_event_id)"
        " VALUES (?,1,?,?, '2025-01-01T00:00:00Z', NULL, '2026-06-01T00:00:00Z', 1, 1)",
        [(real_n + i, f"복원 {i}", f"u{i % 50}@co.kr") for i in range(1, rest_n + 1)],
    )
    # 20개 스레드 × 90통 인용 사슬(약 8만 건의 restored_carrier 쌍)
    blocks: list[tuple[int, int, str, str, int]] = []
    for thread_idx in range(20):
        for depth in range(90):
            rid = real_n + thread_idx * 90 + depth + 1
            mid = thread_idx * 95 + depth + 1
            blocks.append((mid, 0, "quote", "인용", rid))
            if depth > 0:
                blocks.append((rid, 0, "quote", "중첩", rid - 1))
    conn.executemany(
        "INSERT INTO body_block(mail_id,seq,kind,text_md,quoted_mail_id) VALUES (?,?,?,?,?)",
        blocks,
    )
    all_ids = list(range(1, real_n + rest_n + 1))
    conn.executemany(
        "INSERT INTO triage_result(mail_id,state,decided_by,decided_at)"
        " VALUES (?,'indexed','rule','2026-06-01T00:00:00Z')",
        [(mid,) for mid in all_ids],
    )
    done_ids = all_ids if all_done else all_ids[: real_n + 100]
    _mark_done(conn, done_ids, indexed=True)
    return real_n, rest_n


def test_pending_pipeline_matches_legacy_sql_across_fixtures(tmp_path: Path) -> None:
    """시작일 유무·복원 사슬·제외 정리·mail_ids·limit 조합에서 옛 SQL과 결과·순서가 똑같다."""
    with closing(open_store(tmp_path)) as store:
        with store.batch() as conn:
            _seed_mixed_fixture(conn)
        conn = store.writer
        cutoffs = [None, "2026-01-01T00:00:00Z", "2026-04-10T00:00:00Z", "2027-01-01T00:00:00Z"]
        mail_id_cases: list[Sequence[int] | None] = [
            None,
            [],
            [1, 2, 3, 6, 7, 8],
            [10, 11, 12, 13, 14, 15, 16, 17],
            [2, 6, 10, 11, 12, 13, 10],
        ]
        for cutoff in cutoffs:
            for mail_ids in mail_id_cases:
                expected = _legacy_pending_pipeline_count(conn, mail_ids, cutoff)
                actual = pending_pipeline_count(conn, mail_ids, cutoff)
                assert actual == expected, f"cutoff={cutoff}, mail_ids={mail_ids}"
            for limit in (0, 1, 2, 4, 10, 50):
                expected_ids = _legacy_pending_pipeline(conn, limit, cutoff)
                actual_ids = pending_pipeline(conn, limit, cutoff)
                assert actual_ids == expected_ids, f"cutoff={cutoff}, limit={limit}"


def test_scope_with_cutoff_does_not_nest_eligible_since(tmp_path: Path) -> None:
    """시작일 조건이 붙어도 본 조회 계획에 eligible_since 재귀 하위 조회가 중첩되지 않는다."""
    with closing(open_store(tmp_path)) as store:
        scope, args = _scope(cutoff="2026-01-01T00:00:00Z")
        details = [
            str(row["detail"]) for row in store.writer.execute("EXPLAIN QUERY PLAN SELECT m.id" + scope, args)
        ]
        assert not any("LIST SUBQUERY" in d or "restored_carrier" in d for d in details), details


@pytest.mark.timing
def test_pending_pipeline_count_company_scale_speed(tmp_path: Path) -> None:
    """합성 회사 규모 DB에서 시작일 포함 집계가 (시작일 없음 + eligible_since 단독) 합의 3배 이내다."""
    cutoff = "2026-01-01T00:00:00Z"

    def median_ms(fn: Any, repeat: int = 3) -> tuple[float, Any]:
        times: list[float] = []
        value: Any = None
        for _ in range(repeat):
            started = time.perf_counter()
            value = fn()
            times.append((time.perf_counter() - started) * 1000)
        return statistics.median(times), value

    eligible_count_sql = "SELECT COUNT(*) FROM (" + eligible_since("?") + ")"  # noqa: S608 - 고정 SQL

    # 1) 완료 상태(0건, 회사 PC 실측과 같은 상황)
    with closing(open_store(tmp_path / "done")) as store:
        with store.batch() as conn:
            real_n, _ = _seed_company_scale(conn, all_done=True)
        conn = store.writer
        t_no, n_no = median_ms(lambda: pending_pipeline_count(conn))
        t_el, _ = median_ms(lambda: int(conn.execute(eligible_count_sql, (cutoff,)).fetchone()[0]))
        t_full, n_full = median_ms(lambda: pending_pipeline_count(conn, cutoff=cutoff))
        wave_ids = list(range(real_n + 1, real_n + 201))
        t_wave, n_wave = median_ms(lambda: pending_pipeline_count(conn, wave_ids, cutoff=cutoff))
        assert n_no == 0 and n_full == 0 and n_wave == 0
        assert t_full <= 3.0 * (t_no + t_el), f"full={t_full:.1f}ms > 3*(no={t_no:.1f}+el={t_el:.1f})"
        # 복원 메일 미완료가 0건이면 eligible_since를 돌리지 않아 시작일 없음과 비슷하다.
        assert t_full <= max(2.5 * t_no, t_no + 25.0), f"full={t_full:.1f}ms, no={t_no:.1f}ms"
        assert t_wave <= max(2.5 * t_no, t_no + 25.0), f"wave={t_wave:.1f}ms, no={t_no:.1f}ms"

    # 2) 복원 메일 미완료가 많은 상태(물결 빌드 진행 중)
    with closing(open_store(tmp_path / "pending")) as store:
        with store.batch() as conn:
            _seed_company_scale(conn, all_done=False)
        conn = store.writer
        t_no, _ = median_ms(lambda: pending_pipeline_count(conn))
        t_el, _ = median_ms(lambda: int(conn.execute(eligible_count_sql, (cutoff,)).fetchone()[0]))
        t_full, n_full = median_ms(lambda: pending_pipeline_count(conn, cutoff=cutoff))
        assert n_full == _legacy_pending_pipeline_count(conn, cutoff=cutoff)
        assert n_full > 0
        assert t_full <= 3.0 * (t_no + t_el), f"full={t_full:.1f}ms > 3*(no={t_no:.1f}+el={t_el:.1f})"
        expected_ids = _legacy_pending_pipeline(conn, 200, cutoff=cutoff)
        assert pending_pipeline(conn, 200, cutoff=cutoff) == expected_ids
