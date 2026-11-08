from __future__ import annotations

import difflib
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from mailmgr.app.assembly import okf_blob_text
from mailmgr.core.jobs import JobRunner, JobState
from mailmgr.core.store import Store
from mailmgr.features.attachments.adapters.extract import extract
from mailmgr.features.attachments.domain.rules import INLINE_TEXT_LIMIT
from mailmgr.features.attachments.service import (
    ENRICH,
    SUMMARY_STAGE,
    VISION_STAGE,
    EnrichJob,
    Extractor,
    retry,
)
from mailmgr.features.ingestion.okf import OKF_RENDER, OkfRenderJob
from mailmgr.features.triage.service import current_state

from ..ingestion.conftest import GROUND_TRUTH
from ..markdown_tables import cells, tables

VISION_REPLY = "| 항목 | 값 |\n|---|---|\n| 캐리어 | 10kHz |\n설명: 시험용 가짜 이미지 설명이다."
_LINK_RE = re.compile(r"\]\(([^)]+\.md)\)")


def _gt() -> dict[str, Any]:
    if not GROUND_TRUTH.exists():
        pytest.skip("ground truth 없음")
    data: dict[str, Any] = json.loads(GROUND_TRUTH.read_text("utf-8"))
    return data


def _norm(s: str) -> str:
    s = re.sub(r"<!--.*?-->", "", s)
    s = re.sub(r"[|#*\-:]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _top_left_text(text: str, document: dict[str, Any]) -> str:
    """정답은 병합 시작 칸만 적는다. 명시된 병합 범위의 반복 값을 검증한 뒤 비교 표현을 맞춘다.

    일반 중복 값은 지우지 않으며, 텍스트 유사도 기준(0.94)은 그대로 둔다.
    """
    from openpyxl.utils.cell import range_boundaries  # type: ignore[import-untyped]

    grids = tables(text)
    covered: dict[int, set[tuple[int, int]]] = {}
    sheets = re.findall(r"^## (.+)$", text, re.M)
    for merge in document["merged_cells"]:
        if "sheet" in merge:
            index = sheets.index(merge["sheet"])
            x1, y1, x2, y2 = range_boundaries(merge["range"])
            x1, y1 = x1 - 1, y1 - 1
        else:
            index = merge["table"]
            x1, y1 = merge["col"], merge["row"]
            x2, y2 = x1 + merge["colspan"], y1 + merge["rowspan"]
        value = grids[index][y1][x1]
        assert value, (document["filename"], merge)
        for y in range(y1, y2):
            for x in range(x1, x2):
                assert grids[index][y][x] == value, (document["filename"], merge, y, x)
                if (y, x) != (y1, x1):
                    covered.setdefault(index, set()).add((y, x))
    lines = []
    table_index, row_index, in_table = -1, 0, False
    for line in text.splitlines():
        if not line.startswith("|"):
            in_table = False
            lines.append(line)
            continue
        if not in_table:
            table_index, row_index, in_table = table_index + 1, 0, True
        row = cells(line)
        if all(re.fullmatch(r":?-+:?", c) for c in row):
            lines.append(line)
            continue
        for y, x in covered.get(table_index, set()):
            if y == row_index:
                row[x] = ""
        lines.append("| " + " | ".join(row) + " |")
        row_index += 1
    return "\n".join(lines)


def _q(store: Store, sql: str, args: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    return store.writer.execute(sql, args).fetchall()


class FakeVision:
    def __init__(self, reply: str = VISION_REPLY, fail: bool = False) -> None:
        self.reply = reply
        self.fail = fail
        self.seen: list[str] = []

    def __call__(self, conn: sqlite3.Connection, png: bytes) -> tuple[str, int | None, str]:
        assert png[:8] == b"\x89PNG\r\n\x1a\n"  # 비전 모델에는 PNG로 바꿔 보낸다
        self.seen.append(hashlib.sha256(png).hexdigest())
        if self.fail:
            raise RuntimeError("비전 모델 연결 실패")
        return self.reply, None, "fake-vl"


def _summarize(conn: sqlite3.Connection, text: str) -> tuple[str, int | None, str]:
    return f"가짜 요약({len(text)}자)", None, "fake-sum"


def test_document_text_matches_ground_truth(extracted_store: Store) -> None:
    gt = _gt()
    attached = {r[0] for r in _q(extracted_store, "SELECT DISTINCT blob_hash FROM attachment")}
    checked = 0
    for d in gt["documents"]:
        if d["sha256"] not in attached:
            continue
        if d["kind"] == "image":
            rows = _q(extracted_store, "SELECT status FROM image_text WHERE blob_hash = ?", (d["sha256"],))
            assert [r[0] for r in rows] == ["pending"], d["filename"]  # 이미지 첨부는 내용 이미지다
            continue
        row = _q(extracted_store, "SELECT * FROM attachment_text WHERE blob_hash = ?", (d["sha256"],))[0]
        if not d["has_text_layer"]:
            assert row["status"] == "needs_vision", d["filename"]
            continue
        assert row["status"] == "done", (d["filename"], row["text_md"])
        comparable = _top_left_text(row["text_md"], d) if d["merged_cells"] else row["text_md"]
        ratio = difflib.SequenceMatcher(None, _norm(d["text"]), _norm(comparable), autojunk=False).ratio()
        assert ratio >= 0.94, (d["filename"], ratio)
        checked += 1
    assert checked >= 50


def test_merge_comparison_checks_filled_values_and_preserves_ordinary_duplicates() -> None:
    text = "## S\n\n| H | H |\n|---|---|\n| v | v |"
    document = {"filename": "a.xlsx", "merged_cells": [{"sheet": "S", "range": "A1:B1"}]}
    assert _top_left_text(text, document) == "## S\n\n| H |  |\n|---|---|\n| v | v |"
    with pytest.raises(AssertionError):
        _top_left_text(text.replace("| H | H |", "| H |  |"), document)


def test_decorative_images_match_ground_truth_roles(extracted_store: Store) -> None:
    roles: dict[str, set[str]] = {}
    for m in _gt()["messages"]:
        for img in m["images"]:
            roles.setdefault(img["sha256"], set()).add(img["role"])
    status = {r[0]: r[1] for r in _q(extracted_store, "SELECT blob_hash, status FROM image_text")}
    assert set(roles) <= set(status)
    for h, r in roles.items():
        assert len(r) == 1
        expected = "decorative" if r == {"signature_logo"} else "pending"
        assert status[h] == expected, (h, r)
    assert sum(1 for r in roles.values() if r == {"signature_logo"}) == 6


def _enrich(store: Store, **kw: Any) -> tuple[EnrichJob, JobState]:
    job = EnrichJob(store.blobs, current_state, **kw)
    runner = JobRunner(store, {ENRICH: job})
    return job, runner.run(runner.submit(ENRICH))


def _render(store: Store) -> Path:
    root = store.data_dir / "okf"
    runner = JobRunner(
        store, {OKF_RENDER: OkfRenderJob(root, triage_state=current_state, blob_text=okf_blob_text)}
    )
    assert runner.run(runner.submit(OKF_RENDER)) == JobState.DONE
    return root


def test_enrich_vision_once_per_hash_and_mail_markdown(extracted_store: Store) -> None:
    pending = {r[0] for r in _q(extracted_store, "SELECT blob_hash FROM image_text WHERE status = 'pending'")}
    scans = [
        r[0]
        for r in _q(extracted_store, "SELECT blob_hash FROM attachment_text WHERE status = 'needs_vision'")
    ]
    pages = sum(len(extract(extracted_store.blobs.read(h), "x.pdf", None).pages) for h in scans)
    vision, released = FakeVision(), []
    _, state = _enrich(
        extracted_store, vision=vision, summarize=_summarize, release=lambda c, s: released.append(s)
    )
    assert state == JobState.DONE
    assert _q(extracted_store, "SELECT COUNT(*) FROM job_failure")[0][0] == 0
    assert len(vision.seen) == len(pending) + pages  # 해시당 한 번, 장식 이미지는 보내지 않는다
    assert released == [VISION_STAGE, SUMMARY_STAGE]  # 단계가 바뀔 때와 끝날 때 모델을 내린다
    st = {r[0]: r[1] for r in _q(extracted_store, "SELECT status, COUNT(*) FROM image_text GROUP BY 1")}
    assert set(st) == {"done", "decorative"}
    scan_rows = _q(extracted_store, "SELECT * FROM attachment_text WHERE extractor = 'vlm'")
    assert len(scan_rows) == len(scans) and all(r["status"] == "done" for r in scan_rows)
    long_docs = _q(
        extracted_store,
        "SELECT t.blob_hash, s.summary FROM attachment_text t LEFT JOIN attachment_summary s"
        " ON s.blob_hash = t.blob_hash WHERE t.status = 'done' AND length(t.text_md) > ?",
        (INLINE_TEXT_LIMIT,),
    )
    assert long_docs and all(r["summary"] for r in long_docs)
    assert _q(extracted_store, "SELECT COUNT(*) FROM event WHERE type = 'attachment.text_ready'")[0][0] > 0

    # 다시 돌려도 할 일이 없다
    vision2 = FakeVision()
    _, state = _enrich(extracted_store, vision=vision2, summarize=_summarize)
    assert state == JobState.DONE and not vision2.seen

    root = _render(extracted_store)
    docs = {p: p.read_text("utf-8") for p in root.rglob("*.md")}
    mail_docs = [t for p, t in docs.items() if re.fullmatch(r"m-\d{6}", p.stem)]
    assert not any("[이미지: 텍스트화 대기]" in t for t in mail_docs)
    assert sum("> **[이미지 텍스트 · 자동 생성 · fake-vl]**" in t for t in mail_docs) > 20
    assert any("> 설명: 시험용 가짜 이미지 설명이다." in t for t in mail_docs)
    assert any("> **[요약 · 자동 생성 · fake-sum]**" in t for t in mail_docs)
    att_docs = [p for p in docs if re.fullmatch(r"m-\d{6}\.a\d+", p.stem)]
    assert len(att_docs) >= len(long_docs)
    assert all(docs[p].startswith("---\ntype: Attachment\n") for p in att_docs)
    # 짧은 첨부 텍스트는 메일 문서 안에 표로 들어간다(첨부 안의 제목은 낮춘다)
    assert any("  | 측정 항목 |" in t for t in mail_docs)
    assert not any(re.search(r"^  #{1,3} ", t, re.M) for t in mail_docs)
    # 모든 상대 링크가 실제 문서를 가리킨다
    for p, t in docs.items():
        for link in _LINK_RE.findall(t):
            assert (p.parent / link).resolve().exists(), (p, link)
    index = (root / "index.md").read_text("utf-8")
    n_mail = len(mail_docs)
    assert f"메일 {n_mail}통" in index


def test_vision_failure_is_recorded_and_retryable(extracted_store: Store) -> None:
    vision = FakeVision(fail=True)
    _, state = _enrich(extracted_store, vision=vision, summarize=None)
    assert state == JobState.DONE  # 실패한 항목을 다시 고르지 않으므로 끝난다
    n_pending = len(vision.seen)
    failed = [r[0] for r in _q(extracted_store, "SELECT blob_hash FROM image_text WHERE status = 'failed'")]
    assert failed and _q(extracted_store, "SELECT COUNT(*) FROM job_failure")[0][0] == n_pending
    root = _render(extracted_store)
    assert any("[이미지: 텍스트화하지 못함]" in p.read_text("utf-8") for p in root.rglob("m-*.md"))
    with extracted_store.batch() as conn:
        assert retry(conn, failed) == len(failed)
    assert len(_q(extracted_store, "SELECT 1 FROM image_text WHERE status = 'pending'")) == len(failed)


def test_refused_reply_is_kept_as_refused(extracted_store: Store) -> None:
    _enrich(extracted_store, vision=FakeVision("죄송하지만 이미지가 보이지 않습니다."), summarize=None)
    st = {r[0] for r in _q(extracted_store, "SELECT status FROM image_text")}
    assert st == {"refused", "decorative"}


def test_excluded_mail_attachments_are_not_processed(extracted_store: Store) -> None:
    conn = extracted_store.writer
    mid = _q(extracted_store, "SELECT mail_id FROM attachment WHERE is_inline = 0 LIMIT 1")[0][0]
    ex = Extractor(conn, extracted_store.blobs, lambda c, m: "excluded")
    assert ex.process_mail(mid) == 0
    # 제외된 메일만 쓰는 이미지는 비전 모델에 보내지 않는다
    vision = FakeVision()
    job = EnrichJob(extracted_store.blobs, lambda c, m: "excluded", vision, None)
    assert job.pending(conn, 10) == []
