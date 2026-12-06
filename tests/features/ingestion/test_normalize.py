from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import CORE_MIGRATIONS, Store
from mailmgr.features.attachments.schema import ATTACHMENTS_MIGRATIONS
from mailmgr.features.ingestion.domain.gold_eval import AppMail, body_without_signature, message_key, visible
from mailmgr.features.ingestion.gold_read import read_app_mails
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.schema import INGESTION_MIGRATIONS

from ..markdown_tables import tables
from .conftest import GROUND_TRUTH
from .sample_gold import GOLD_RELEASE, assert_matches_baseline, copy_release, ingest_pst

# 모든 시험이 공통 준비에서 합성 PST 전체를 적재한다.
pytestmark = pytest.mark.slow


def _q(store: Store, sql: str) -> int:
    return int(store.writer.execute(sql).fetchone()[0])


@pytest.fixture(scope="module")
def loaded(sample_pst: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Store]:
    store = Store(tmp_path_factory.mktemp("norm") / "data")
    store.migrate([*CORE_MIGRATIONS, *INGESTION_MIGRATIONS])
    ingest_pst(store, sample_pst)
    yield store
    store.close()


def test_sample_threads_and_bodies(loaded: Store) -> None:
    s = loaded
    assert _q(s, "SELECT COUNT(*) FROM job_failure") == 0
    assert (
        _q(s, "SELECT COUNT(*) FROM mail_body m JOIN mail ON mail.id = m.mail_id WHERE is_restored = 0")
        == 296
    )
    # 회신·전달 200통은 모두 부모를 가진다
    assert (
        _q(
            s,
            "SELECT COUNT(*) FROM thread_member tm JOIN mail m ON m.id = tm.mail_id"
            " WHERE m.is_restored = 0 AND tm.parent_mail_id IS NOT NULL",
        )
        == 200
    )
    assert _q(s, "SELECT COUNT(DISTINCT conversation_key) FROM thread") == 93
    assert _q(s, "SELECT COUNT(*) FROM mail_body WHERE new_body_md = ''") == 0


def test_quotes_link_to_originals_not_repeated(loaded: Store) -> None:
    s = loaded
    quotes = _q(s, "SELECT COUNT(*) FROM body_block WHERE kind = 'quote'")
    assert quotes == 476
    assert _q(s, "SELECT COUNT(*) FROM body_block WHERE kind = 'quote' AND quoted_mail_id IS NULL") == 0
    # 새 본문에는 인용 머리 블록이 남지 않는다
    assert _q(s, "SELECT COUNT(*) FROM mail_body WHERE new_body_md LIKE '%보낸 날짜:%'") == 0


def test_normalize_again_is_idempotent(loaded: Store) -> None:
    s = loaded
    snapshot = s.writer.execute(
        "SELECT mail_id, thread_id, parent_mail_id, depth FROM thread_member ORDER BY mail_id"
    ).fetchall()
    bodies = s.writer.execute("SELECT mail_id, new_body_md FROM mail_body ORDER BY mail_id").fetchall()
    with s.batch() as conn:
        conn.execute("DELETE FROM event_cursor")  # 이벤트를 처음부터 다시 받는다
    runner = JobRunner(s, {NORMALIZE: NormalizeJob(s.blobs)})
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE
    assert [
        tuple(r)
        for r in s.writer.execute(
            "SELECT mail_id, thread_id, parent_mail_id, depth FROM thread_member ORDER BY mail_id"
        )
    ] == [tuple(r) for r in snapshot]
    assert [
        tuple(r) for r in s.writer.execute("SELECT mail_id, new_body_md FROM mail_body ORDER BY mail_id")
    ] == [tuple(r) for r in bodies]


def _render(store: Store, root: Path) -> None:
    from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob

    with store.batch() as conn:
        conn.execute("DELETE FROM event_cursor WHERE subscriber = 'ingestion.okf'")
    runner = JobRunner(store, {OKF_RENDER: OkfRenderJob(root)})
    assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE


def test_okf_documents_are_deterministic_and_links_resolve(loaded: Store, tmp_path: Path) -> None:
    import re

    a, b = tmp_path / "a", tmp_path / "b"
    _render(loaded, a)
    _render(loaded, b)
    files_a = sorted(p.relative_to(a).as_posix() for p in a.rglob("*.md"))
    assert files_a == sorted(p.relative_to(b).as_posix() for p in b.rglob("*.md"))
    assert all((a / f).read_bytes() == (b / f).read_bytes() for f in files_a)
    assert (
        sum(1 for f in files_a if re.search(r"/m-\d{6}\.md$", f)) == 296 + 6
    )  # 원본이 메일함에 없는 인용 6개는 복원된 메일
    # 병합으로 흡수된 스레드 번호는 취소용으로 남지만 구성원이 없어 문서를 쓰지 않는다.
    assert sum(1 for f in files_a if re.search(r"^threads/t-\d{6}\.md$", f)) == _q(
        loaded, "SELECT COUNT(DISTINCT thread_id) FROM thread_member"
    )
    assert _q(loaded, "SELECT COUNT(*) FROM thread") - _q(
        loaded, "SELECT COUNT(DISTINCT thread_id) FROM thread_member"
    ) == _q(loaded, "SELECT COUNT(DISTINCT source_id) FROM thread_merge WHERE state = 'approved'")
    # 모든 상대 링크가 실제 파일을 가리킨다
    link = re.compile(r"\]\(([^)]+\.md)\)")
    for f in files_a:
        text = (a / f).read_text(encoding="utf-8")
        for target in link.findall(text):
            assert ((a / f).parent / target).resolve().exists(), (f, target)
        for target in re.findall(r'^(?:thread|parent): "([^"]+)"', text, re.M):
            assert ((a / f).parent / target).resolve().exists(), (f, target)
    # 인용 원본이 있으면 인용 내용 대신 링크만 있다
    doc = next(a.rglob("m-*.md"))
    assert "보낸 날짜:" not in "".join(p.read_text(encoding="utf-8") for p in a.rglob("m-*.md"))
    assert doc.read_text(encoding="utf-8").startswith("---\ntype: Mail\n")


def _ingest_gold(store: Store, release: Path, work: Path) -> tuple[dict[str, Any], list[AppMail]]:
    gold, psts = copy_release(release, work)
    store.migrate(ATTACHMENTS_MIGRATIONS)
    for pst in psts:
        ingest_pst(store, pst)
    assert _q(store, "SELECT COUNT(*) FROM job_failure") == 0
    return gold, read_app_mails(store.writer)


def test_matches_ingest_gold(store: Store, tmp_path: Path) -> None:
    gold, mails = _ingest_gold(store, GOLD_RELEASE, tmp_path)
    assert_matches_baseline(gold, mails)
    # Ingest eval은 정답 인용마다 링크를 잰다. 여분 인용과 끼워 넣은 답도 확인한다.
    by_key = {message_key(mail.message_id): mail for mail in mails if not mail.is_restored}
    inline_count = 0
    for original in gold["originals"]:
        if not original["in_pst"]:
            continue
        mail = by_key[message_key(original["message_id"])]
        assert len(mail.quotes) == len(original["quote_blocks"]), original["oid"]
        for reply in original["body"].get("inline_replies", []):
            assert visible(reply) in body_without_signature(mail), original["oid"]
            inline_count += 1
    assert inline_count == 6


def test_release_matches_ingest_gold(store: Store, tmp_path: Path) -> None:
    """MAILMGR_GT_RELEASE로 고른 배포본의 PST 사본을 가져와 기준선과 비교한다."""
    release = os.environ.get("MAILMGR_GT_RELEASE")
    if not release:
        pytest.skip("MAILMGR_GT_RELEASE 설정 시 실행")
    assert_matches_baseline(*_ingest_gold(store, Path(release), tmp_path))


def _sample_bodies(store: Store) -> tuple[list[dict[str, object]], dict[str, str], dict[str, str]]:
    messages = json.loads(GROUND_TRUTH.read_text("utf-8"))["messages"]
    bodies, signatures = {}, {}
    for m in messages:
        row = store.writer.execute(
            "SELECT new_body_md, signature_md FROM mail_body b JOIN mail m ON m.id = b.mail_id"
            " WHERE lower(m.internet_message_id) = ?",
            (m["internet_message_id"].lower(),),
        ).fetchone()
        bodies[m["id"]], signatures[m["id"]] = row
    return messages, bodies, signatures


def test_sample_newsletter_and_rtf_tables_have_headers_and_rows(loaded: Store) -> None:
    _, bodies, _ = _sample_bodies(loaded)
    for key, expected in (
        ("N02-01-M01", ["Public fast chargers added in Europe (Feb)", "4,210"]),
        ("N02-02-M01", ["SiC 웨이퍼 6인치 평균가", "**▲ 3.1%**"]),
    ):
        body = bodies[key]
        grid = tables(body)
        assert len(grid) == 1
        assert grid[0][0] == expected
        assert len(grid[0]) == 3
        assert not body.startswith("|") and "| Numbers of the week" not in body
    assert tables(bodies["C01-M05"])[0] == [
        ["정정 항목", "이전 값", "최종 값"],
        ["유럽 4WD 항속형 배터리 최대 방전 전류", "420 A", "400 A"],
    ]
    assert tables(bodies["C02-M06"])


def test_all_sample_body_merge_regions_are_filled(loaded: Store) -> None:
    messages, bodies, _ = _sample_bodies(loaded)
    # 원본 표를 확인해 적은 병합 영역. 행·열 좌표는 머리 행을 포함하고 구분선은 제외한다.
    regions = {
        "P06-M02": [(1, 3, 0, 1, "CISPR 25 방사성 방출(RE)"), (4, 5, 0, 2, "합계(VAT 별도)")],
        "P06-M04": [(1, 3, 0, 1, "CISPR 25 방사성 방출(RE)"), (4, 5, 0, 2, "합계(VAT 별도)")],
        "D06-W12-M01": [(1, 2, 0, 3, "이번 주 관리 구간"), (2, 5, 0, 1, "YK4 EV")],
        "D06-W14-M01": [(1, 2, 0, 3, "공용 설비 협의 구간"), (2, 4, 0, 1, "YK4 HEV")],
        "D03-M05": [(1, 4, 0, 1, "2026-04-16(목)")],
        "D09-M02": [(0, 1, 4, 7, "차량 단계"), (2, 8, 0, 1, "YK4")]
        + [(0, 2, i, i + 1, v) for i, v in enumerate(["코드", "기관", "시장", "트림 / 배터리"])],
        "D05-M01": [(0, 2, 0, 1, "이름"), (0, 1, 1, 6, "5월 첫째 주")],
        "P04-M01": [(1, 3, 0, 1, "NW26-0302")],
        "D06-W18-M01": [(1, 2, 0, 3, "18주차 후속 관리"), (2, 5, 0, 1, "YK4")],
        "P02-M06": [(0, 2, 0, 1, "품목 / 사용량"), (0, 1, 1, 3, "1차 견적"), (0, 1, 3, 5, "2차 견적")],
        "P02-M08": [(0, 2, 0, 1, "HPM-1200S"), (0, 1, 1, 3, "1차 견적"), (0, 1, 3, 5, "2차 견적")],
        "C01-M09": [
            (0, 2, 0, 1, "구분"),
            (0, 2, 1, 2, "항목"),
            (0, 1, 2, 5, "내수"),
            (0, 1, 5, 7, "유럽"),
            (2, 4, 0, 1, "후륜 인버터"),
            (4, 5, 2, 7, "350"),
            (5, 6, 2, 5, "65"),
            (5, 6, 5, 7, "60"),
        ],
        "D12-M01": [(1, 3, 0, 1, "설계 근거"), (3, 5, 0, 1, "공정 근거"), (5, 7, 0, 1, "검증 근거")],
    }
    assert set(regions) == {
        m["id"] for m in messages if m["merged_new"]["colspan"] or m["merged_new"]["rowspan"]
    }
    for key, merges in regions.items():
        grid = tables(bodies[key])[0]
        for y1, y2, x1, x2, value in merges:
            for y in range(y1, y2):
                for x in range(x1, x2):
                    assert grid[y][x].replace("**", "") == value, (key, y, x, grid[y][x])


def test_sample_signatures_meet_accuracy_limits(loaded: Store) -> None:
    messages, bodies, signatures = _sample_bodies(loaded)

    def key(text: str) -> str:
        text = re.sub(r"!\[[^]]*\]\([^)]*\)", "", text)
        return re.sub(r"[\s*_#>|`\\-]+", "", text)

    positive = [m for m in messages if m["signature_text"]]
    negative = [m for m in messages if not m["signature_text"]]
    missed = [m["id"] for m in positive if key(signatures[m["id"]]) != key(m["signature_text"])]
    false = [m["id"] for m in negative if signatures[m["id"]]]
    assert 1 - len(missed) / len(positive) >= 0.9, missed
    assert len(false) / len(negative) < 0.05, false
    assert all(not signatures[k] or signatures[k] in bodies[k] for k in signatures)


def test_normalize_job_logs_one_short_timing_line(loaded: Store, caplog: pytest.LogCaptureFixture) -> None:
    """메일 내용 없이 작업 시간을 옮겨 적기 쉬운 한 줄로 기록한다."""
    from mailmgr.app.log_formatter import SafeFormatter

    ids = [int(r[0]) for r in loaded.writer.execute("SELECT id FROM mail WHERE is_restored=0 ORDER BY id")]
    runner = JobRunner(loaded, {NORMALIZE: NormalizeJob(loaded.blobs, batch_size=100)})
    with caplog.at_level("INFO", logger="mailmgr.features.ingestion.normalize"):
        assert runner.run(runner.submit(NORMALIZE, {"reparse_mail_ids": ids})) == JobState.DONE
    lines = [r for r in caplog.records if getattr(r, "safe_event", None) == "normalize_timing"]
    assert len(lines) == 1  # 묶음(100통)마다가 아니라 작업 한 번에 한 줄
    timing = json.loads(SafeFormatter().format(lines[0]))["timing"]
    assert timing.startswith(f"정규화 {len(ids)}통 ")
    for part in (
        "읽기 ",
        "본문 ",
        "스레드 ",
        "인용 ",
        "저장 ",
        "기타 ",
        "머리조회 ",
        "비교 ",
        "재해석 ",
        "최장 #",
    ):
        assert part in timing, timing
    assert int(re.search(r"머리조회 (\d+)회", timing)[1]) > 0  # type: ignore[index]
    assert len(timing) < 200
    # 제목·주소 같은 메일 내용은 들어가지 않는다
    subjects = [r[0] for r in loaded.writer.execute("SELECT subject FROM mail WHERE subject != ''")]
    assert not any(s in timing for s in subjects if len(s) > 3)


def test_quote_original_lookup_uses_sender_index(loaded: Store) -> None:
    """인용 원본 찾기가 메일 표 전체를 훑지 않는다(1만 통이면 인용마다 전체 훑기)."""
    from mailmgr.features.ingestion.normalize import ORIGINAL_BY_ADDRESS

    plan = " ".join(
        str(r[3])
        for r in loaded.writer.execute(
            "EXPLAIN QUERY PLAN " + ORIGINAL_BY_ADDRESS, (1, "2026-01-01T00:00:00Z", 120, "a@example.test")
        )
    )
    assert "mail_sender_lower" in plan, plan
