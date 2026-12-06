"""최신 합성 PST 배포본을 가져와 판 29 기준선과 맞추는 시험 도우미."""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.ingestion.domain.gold_eval import AppMail, evaluate
from mailmgr.features.ingestion.normalize import NORMALIZE, NormalizeJob
from mailmgr.features.ingestion.pst_job import PST_CAPTURE, PstCaptureJob, register_pst

GOLD_RELEASE = Path(__file__).resolve().parents[3] / "pst_sample" / "2026-12-06_v1.3.3"


def copy_release(release: Path, target: Path) -> tuple[dict[str, Any], tuple[Path, ...]]:
    """정답이 가리키는 PST만 복사해서 base → recent 순으로 넘긴다."""
    if release == GOLD_RELEASE and not release.exists():
        pytest.skip(f"합성 샘플 배포본 없음 ({release.name})")
    gold_file = release / "ingest_gold_v3.json"
    assert gold_file.is_file(), "v1.3 이상 배포본의 ingest_gold_v3.json이 필요하다"
    gold = json.loads(gold_file.read_text("utf-8"))
    copies = []
    for key in ("base", "recent"):
        source = release / gold["psts"][key]
        assert source.is_file(), f"정답에 지정한 {key} PST 없음"
        copies.append(target / source.name)
        shutil.copyfile(source, copies[-1])
    return gold, tuple(copies)


def ingest_pst(store: Store, pst: Path) -> None:
    with store.batch() as conn:
        source_id = register_pst(conn, pst)
    cap = PstCaptureJob(store.blobs)
    try:
        runner = JobRunner(store, {PST_CAPTURE: cap, NORMALIZE: NormalizeJob(store.blobs)})
        assert runner.run(runner.submit(PST_CAPTURE, {"source_id": source_id})) == JobState.DONE
    finally:
        cap.close()
    assert runner.run(runner.submit(NORMALIZE)) == JobState.DONE


def assert_matches_baseline(gold: dict[str, Any], mails: Sequence[AppMail]) -> None:
    report = evaluate(gold, mails)
    assert report["unmatched"] == {"missing_mails": [], "extra_mails": []}
    items = report["items"]
    # v1.3.3 판 29 기준 보고서에서 확인한 (판정 수, 실패 수 상한).
    limits = {
        "signature": (1399, 0),
        "new_body": (1399, 0),
        "quote_link": (2832, 0),
        "restore": (93, 0),
        "subject": (1385, 0),
        "thread": (647, 0),
        "attachment": (1306, 1),
        "duplicate": (9, 0),
        "table": (668, 0),
        "thread_merge_cases": (10, 0),
        "parser_cases": (23, 0),
        "complex_threads": (1, 0),
    }
    for name, (total, max_failures) in limits.items():
        item = items[name]
        if gold["release"] == GOLD_RELEASE.name:
            assert item["total"] == total, name
        assert item["total"] > 0 and item["total"] - item["correct"] <= max_failures, (
            name,
            item["failure_kinds"],
        )
    thread = items["thread"]
    assert thread["parent_rate"] >= 0.9792
    assert thread["count_match_rate"] == thread["pair_precision"] == thread["pair_recall"] == 1.0
    assert items["table"]["cell_pass_rate"] >= 0.9742
    assert items["attachment"]["file_recall"] == 1.0
    restore = items["restore"]
    assert restore["extra_restored_count"] == restore["should_not_restore_count"] == 0
    # 이미지 역할을 판정하는 후속 작업은 실행하지 않는다. 이미지가 보존됐는지 확인한다.
    if gold["release"] == GOLD_RELEASE.name:
        assert items["image"]["total"] == 2509
    assert items["image"]["recall"] == 1.0
