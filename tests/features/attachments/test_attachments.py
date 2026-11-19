from __future__ import annotations

import difflib
import json
import re
import sqlite3
from typing import Any

import pytest

from mailmgr.core.store import Store
from mailmgr.features.attachments.service import Extractor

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


@pytest.mark.slow
def test_document_text_matches_ground_truth(extracted_store: Store) -> None:
    gt = _gt()
    attached = {r[0] for r in _q(extracted_store, "SELECT DISTINCT blob_hash FROM attachment")}
    checked = 0
    for d in gt["documents"]:
        if d["sha256"] not in attached:
            continue
        if d["kind"] == "image":
            rows = _q(extracted_store, "SELECT status FROM image WHERE blob_hash = ?", (d["sha256"],))
            assert [r[0] for r in rows] == ["ok"], d["filename"]  # 이미지 첨부는 내용 이미지다
            continue
        row = _q(extracted_store, "SELECT * FROM attachment_text WHERE blob_hash = ?", (d["sha256"],))[0]
        if not d["has_text_layer"]:
            assert row["status"] == "no_text_layer", d["filename"]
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


@pytest.mark.slow
def test_decorative_images_match_ground_truth_roles(extracted_store: Store) -> None:
    roles: dict[str, set[str]] = {}
    for m in _gt()["messages"]:
        for img in m["images"]:
            roles.setdefault(img["sha256"], set()).add(img["role"])
    status = {r[0]: r[1] for r in _q(extracted_store, "SELECT blob_hash, is_decorative FROM image")}
    assert set(roles) <= set(status)
    for h, r in roles.items():
        assert len(r) == 1
        expected = int(r == {"signature_logo"})
        assert status[h] == expected, (h, r)
    assert sum(1 for r in roles.values() if r == {"signature_logo"}) == 6


@pytest.mark.slow
def test_excluded_mail_attachments_are_not_processed(extracted_store: Store) -> None:
    ex = Extractor(extracted_store.writer, extracted_store.blobs, lambda c, m: "excluded")
    assert ex.process_mail(1) == 0
