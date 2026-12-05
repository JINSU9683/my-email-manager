"""`mailmgr debug quote-snapshot`·`quote-diff`: 인용 파서 기준선 만들기와 비교.

DB는 읽기 전용으로 연다. 요약 파일은 사용자가 고른 곳에만 쓰고 서버 로그에는 남기지 않는다.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from mailmgr.core.store import BlobStore
from mailmgr.core.store.db import connect
from mailmgr.features.ingestion.quote_snapshot import diff_snapshots, snapshot_mails

LABELS = {
    "fixed": "머리 항목을 새로 읽음",
    "broken": "머리 항목을 잃음",
    "mixed": "얻고 잃음",
    "quote_count": "인용 수가 바뀜",
    "header_other": "머리 값만 바뀜",
    "text_only": "조각 글만 바뀜",
    "error_fixed": "읽기 오류가 풀림",
    "error_new": "새 읽기 오류",
}


def snapshot_command(data_dir: Path, out: Path, *, with_text: bool = False) -> int:
    if not (data_dir / "mail.db").is_file():
        print("데이터베이스를 찾을 수 없습니다", file=sys.stderr)
        return 1
    conn = connect(data_dir / "mail.db", readonly=True)
    count = errors = 0
    try:
        with out.open("w", encoding="utf-8") as fh:
            for row in snapshot_mails(conn, BlobStore(data_dir / "blobs"), with_text=with_text):
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                count += 1
                errors += row["error"] is not None
                if count % 500 == 0:
                    print(f"{count}통", file=sys.stderr)
    finally:
        conn.close()
    print(f"메일 {count}통 · 읽기 오류 {errors}통 → {out}")
    return 0


def _load(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def diff_command(base: Path, new: Path, *, report: Path | None = None, show: int = 20) -> int:
    try:
        result = diff_snapshots(_load(base), _load(new))
    except (OSError, ValueError, KeyError):
        print("요약 파일을 읽을 수 없습니다", file=sys.stderr)
        return 1
    mails, quotes, failures = result["mails"], result["quotes"], result["failures"]
    print(
        f"메일 기준 {mails['base']} · 새 {mails['new']} · 공통 {mails['common']}"
        f" (기준에만 {mails['only_base']}, 새 쪽에만 {mails['only_new']})"
    )
    print(f"인용 {quotes['base']} → {quotes['new']}")
    for key, label in (
        ("total", "파싱 실패"),
        ("sender", "보낸 사람 없음"),
        ("sent", "보낸 시각 없음"),
        ("to", "받는 사람 없음"),
    ):
        print(f"{label} {failures['base'][key]} → {failures['new'][key]}")
    print(f"그대로 {result['unchanged']}")
    for kind, keys in result["changed"].items():
        if keys:
            more = f" 외 {len(keys) - show}" if len(keys) > show else ""
            print(f"{LABELS[kind]} {len(keys)}: {', '.join(keys[:show])}{more}")
    if report is not None:
        report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0
